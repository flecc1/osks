"""Упрощённый TCP. Все переходы выполняются в одном цикле событий Tk."""
from dataclasses import dataclass
import random
import time

FIN, SYN, ACK = 1, 2, 16
LOSS, SWAP = 0.20, 0.30
TX_BUFFER_SIZE = 179  # один максимум сообщения, включая small и неподтверждённые данные
RX_BUFFER_SIZE = 179  # байты для сегментов, пришедших вне очереди
RTO = 5.0  # ожидание подтверждения до повтора, секунды
TIME_WAIT_SECONDS = 2.0  # отдельный таймер завершения соединения


@dataclass(frozen=True)
class Segment:
    sn: int
    an: int
    flags: int
    data: bytes = b""

    @property
    def end(self):
        return (self.sn + len(self.data) + bool(self.flags & (SYN | FIN))) % 256

    def fields(self, symbol):
        # History и Debug используют разные преобразования всех пяти полей.
        return (f"SN={symbol(self.sn)},AN={symbol(self.an)},"
                f"SYN={symbol(int(bool(self.flags & SYN)))},"
                f"ACK={symbol(int(bool(self.flags & ACK)))},"
                f"FIN={symbol(int(bool(self.flags & FIN)))}")

    def debug_fields(self):
        return f"{self.fields(str)} Flags={self.flags} DataLen={len(self.data)}"


def emulate_spd(batch, log, rng=random):
    """Переставляем два готовых кадра, потерю отмечаем на месте кадра."""
    items = list(batch)
    if len(items) >= 2 and rng.random() < SWAP:
        i, j = rng.sample(range(len(items)), 2)
        log(f"SPD swap SN={items[i][0].sn} <-> {items[j][0].sn}")
        items[i], items[j] = items[j], items[i]
    if items and rng.random() < LOSS:
        i = rng.randrange(len(items))
        log(f"SPD loss SN={items[i][0].sn}")
        items[i] = None
    return items


class Tcp:
    def __init__(self, pack, transmit, deliver, confirmed, log, clock=time.monotonic,
                 mss=179):
        self.pack = pack  # Segment -> (фактический Segment, кадр)
        self.transmit = transmit
        self.deliver = deliver
        self.confirmed = confirmed
        self.log = log
        self.clock = clock
        self.spd = False
        self.state = "CLOSED"
        self.mss = mss
        self.small = bytearray()
        self.buffer = bytearray()
        self.received = {}
        self.batch = []
        self.pending = None
        self.deadline = None
        self.fin_bytes = 0
        self.closing = self.peer_fin = False
        self.open_ack = None
        self.sn = self.an = 0
        self.my_turn = False
        self.first_size = None

    @property
    def tx_free(self):
        return TX_BUFFER_SIZE - len(self.buffer) - len(self.small)

    def enqueue(self, data):
        """Принять только свободную часть. Остаток хранит источник данных."""
        count = min(self.tx_free, len(data))
        self.small.extend(data[:count])
        return count

    def write(self, data):
        if self.closing or not data:
            return 0
        accepted = self.enqueue(data)
        if not accepted:
            return 0
        self.nagle()
        if self.state == "CLOSED":
            # Не объединяем первый Enter с вводом во время рукопожатия.
            self.first_size = accepted
            self.my_turn = True
            self.start("SYN_SENT", SYN)
        else:
            self.pump()
        return accepted

    def start(self, state, flags):
        self.state = state
        self.open_ack = None
        self.sn = random.randrange(256)
        self.send_control(flags)

    def send_control(self, flags):
        item = self.pack(Segment(self.sn, self.an, flags))
        if flags & (SYN | FIN):
            self.pending = item
            self.deadline = self.clock() + RTO
        self.transmit(*item)

    def nagle(self):
        # Пока есть неподтверждённые данные, допускаем в очередь
        # сегментации только полные блоки. Остаток ждёт ACK.
        size = len(self.small)
        if self.pending and self.pending[0].data:
            size -= size % self.mss
        self.buffer.extend(self.small[:size])
        del self.small[:size]
        if self.small:
            self.log(f"Nagle: {len(self.small)} bytes waiting for ACK")

    def pump(self):
        if self.state not in ("ESTABLISHED", "CLOSE_WAIT") or self.pending:
            return False
        # Маятник: даже готовый полный блок ждёт ответа на предыдущий.
        self.nagle()
        if not self.buffer:
            if self.closing:
                self.state = "LAST_ACK" if self.peer_fin else "FIN_WAIT_1"
                self.send_control(FIN)
                return True
            return False

        # ACK освобождает буфер. Ход возвращают только принятые данные.
        if not self.my_turn and not self.peer_fin:
            return False
        self.my_turn = False
        if self.batch:
            # Второй кадр пары ждал ответа. Обновляем AN перед отправкой.
            second = self.pack(Segment(self.sn, self.an, ACK, self.second[0].data))
            if self.batch[0] is not None:
                self.batch[0] = second
            self.next_attempt(second)
            return True

        available = self.first_size or len(self.buffer)
        limit = min(self.mss, available)
        # Для перестановки в пределах одного буфера нужны две части.
        if self.spd:
            limit = min(limit, (TX_BUFFER_SIZE + 1) // 2)
        self.first_size = None
        first = self.pack(Segment(self.sn, self.an, ACK, bytes(self.buffer[:limit])))
        batch = [first]
        size = len(first[0].data)
        if self.spd and available > size:
            tail = bytes(self.buffer[size:available])
            batch.append(self.pack(Segment(first[0].end, self.an, ACK, tail)))
        self.second = batch[1] if len(batch) == 2 else None
        self.pair_end = batch[-1][0].end
        self.batch = emulate_spd(batch, self.log) if self.spd else batch
        self.swapped = self.second is not None and self.batch[0] is self.second
        if self.batch[0] is None and self.batch[-1] is first:
            # При потере опередившего блока таймер вернёт первый по порядку.
            # Второй останется в буфере до передачи хода.
            self.batch[1] = self.second
        self.next_attempt(first)
        return True

    def next_attempt(self, original):
        self.pending = original
        item = self.batch.pop(0)
        # В модели СПД известна потеря. Молчание пользователя потерей не является.
        if item is None or self.transmit(*item) is False:
            self.deadline = self.clock() + RTO
        else:
            self.deadline = None
            self.finish_if_ready()

    @property
    def outstanding(self):
        if not self.pending or not self.pending[0].data:
            return self.fin_bytes
        if self.swapped and not self.batch:
            return (self.pair_end - self.sn) % 256
        return len(self.pending[0].data)

    def finish_if_ready(self):
        # FIN следует за уже переданными байтами. Его ACK подтвердит и их.
        if (not self.closing or self.state not in ("ESTABLISHED", "CLOSE_WAIT")
                or not self.pending or self.deadline is not None
                or self.batch or self.small):
            return
        end = self.pair_end if self.swapped else self.pending[0].end
        if len(self.buffer) != (end - self.sn) % 256:
            return
        self.fin_bytes = len(self.buffer)
        self.sn = end
        self.state = "LAST_ACK" if self.peer_fin else "FIN_WAIT_1"
        self.send_control(FIN)

    def tick(self):
        if self.pending and self.deadline is not None and self.clock() >= self.deadline:
            seg, frame = self.pending
            self.log(f"Timeout: retry SN={seg.sn}")
            self.deadline = self.clock() + RTO
            if self.transmit(seg, frame) is not False and seg.data:
                self.deadline = None
                self.finish_if_ready()
        if self.state == "TIME_WAIT" and self.clock() >= self.deadline:
            self.state = "CLOSED"
            self.closing = self.peer_fin = False
            self.an = 0
            self.received.clear()
            self.my_turn = False
            self.first_size = None

    def acknowledge(self, number):
        if not self.pending:
            return
        first = self.pending[0]
        if first.data:
            count = (number - self.sn) % 256
            if count == 0 and self.batch and self.swapped:
                # После перестановки пришёл ACK прежней границы.
                self.next_attempt(self.pending)
                return
            if number != first.end and not (self.swapped and number == self.pair_end):
                return
            del self.buffer[:count]
            self.confirmed(count)
            if self.swapped or number != first.end:
                self.batch.clear()
        elif number != first.end:
            return
        elif first.flags & SYN:
            self.state = "ESTABLISHED"
        elif self.state == "FIN_WAIT_1":
            self.state = "FIN_WAIT_2"
        elif self.state in ("LAST_ACK", "CLOSING"):
            self.time_wait()
        if first.flags & FIN and self.fin_bytes:
            del self.buffer[:self.fin_bytes]
            self.confirmed(self.fin_bytes)
            self.fin_bytes = 0
        self.sn = number
        self.pending = None

    def receive(self, seg):
        if seg.flags & SYN:
            if self.state == "CLOSED" and seg.flags == SYN:
                self.an = seg.end
                self.start("SYN_RCVD", SYN | ACK)
            elif self.state in ("SYN_SENT", "SYN_RCVD"):
                if seg.flags == SYN:
                    # Одновременное открытие: первым передаёт меньший ISN.
                    if self.state == "SYN_SENT" and self.sn == seg.sn:
                        self.sn = (self.sn + random.randrange(1, 256)) % 256
                        self.send_control(SYN)
                        return
                    self.my_turn = self.sn < seg.sn
                    self.an = seg.end
                    self.state = "SYN_RCVD"
                    self.send_control(SYN | ACK)
                elif seg.an == self.pending[0].end:
                    self.an = seg.end
                    # Учебный вариант: третий ACK повторяет SN исходного SYN.
                    self.open_ack = Segment(self.pending[0].sn, self.an, ACK)
                    self.acknowledge(seg.an)
                    self.transmit(*self.pack(self.open_ack))
                    self.pump()
            elif seg.flags == SYN | ACK and self.state == "ESTABLISHED":
                if self.open_ack and seg.end == self.open_ack.an and seg.an == (self.open_ack.sn + 1) % 256:
                    self.transmit(*self.pack(self.open_ack))
                else:
                    self.send_control(ACK)
            return
        if self.state in ("CLOSED", "SYN_SENT") or seg.flags not in (ACK, FIN):
            return
        if seg.flags == ACK:
            self.acknowledge(seg.an)
        if self.state == "SYN_RCVD":
            return
        distance = 0
        if seg.data and not self.peer_fin:
            distance = (seg.sn - self.an) % 256
            if distance == 0:
                self.my_turn = True
                self.deliver(seg.data)
                self.an = seg.end
                if self.an in self.received:
                    saved = self.received.pop(self.an)
                    self.deliver(saved.data)
                    self.an = saved.end
                self.received.clear()
            elif distance + len(seg.data) <= 255:
                # Ожидаемые байты выдаются сразу, даже когда буфер полон.
                used = sum(len(part.data) for part in self.received.values())
                if seg.sn not in self.received and used + len(seg.data) <= RX_BUFFER_SIZE:
                    self.received[seg.sn] = seg
                    self.log(f"RX buffered SN={seg.sn}, expected {self.an}")
                # При нехватке места AN остаётся прежним. Отправитель
                # сохраняет неподтверждённый хвост до следующего хода.
            else:
                self.log(f"RX duplicate SN={seg.sn}")
        if seg.flags & FIN:
            if seg.sn == self.an and not self.peer_fin:
                self.an = seg.end
                self.peer_fin = self.closing = True
                if self.state == "FIN_WAIT_2":
                    self.time_wait()
                elif self.state == "FIN_WAIT_1":
                    self.state = "CLOSING"
                else:
                    self.state = "CLOSE_WAIT"
            if self.pending and self.pending[0].data:
                # FIN не подтверждает данные. ACK отправляем с очередным SN.
                end = self.pair_end if self.swapped and not self.batch else self.pending[0].end
                self.transmit(*self.pack(Segment(end, self.an, ACK)))
                self.finish_if_ready()
                if self.state == "CLOSE_WAIT" and self.deadline is None:
                    # При наличии очереди запрашиваем ACK повтором до её отправки.
                    self.transmit(*self.pending)
            else:
                self.send_control(ACK)
        # Обычный ACK уйдёт с ответным текстом. При пропуске нужен прежний
        # AN немедленно. После FIN ответных данных может больше не быть.
        if seg.data and (distance != 0 or self.state.startswith("FIN_WAIT")):
            self.send_control(ACK)
        self.pump()

    def time_wait(self):
        self.state = "TIME_WAIT"
        self.deadline = self.clock() + TIME_WAIT_SECONDS

    def close(self):
        if self.state in ("SYN_SENT", "SYN_RCVD"):
            self.my_turn = False
            self.first_size = None
            self.log("Handshake cancelled; queued data discarded")
            self.buffer.clear()
            self.small.clear()
            self.pending = None
            self.state = "CLOSED"
            self.an = 0
        elif self.state != "CLOSED":
            self.closing = True
            self.pump()
            self.finish_if_ready()
