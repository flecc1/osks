# ЛР5. Методы взаимодействия в звене сети передачи данных. Вариант 2

## 1 Описание выполненной части работы

В составе бригады мной реализованы передача и приём сегментов TCP через COM-порт, эмуляция потери одного сегмента с вероятностью 20 % и перестановки двух сегментов с вероятностью 30 %. Добавлен повтор передачи по тайм-ауту. После разбора кадра сегмент передаётся TCP-процессу для упорядоченной выдачи данных.

Язык программирования — Python 3. Среда разработки — Codex Desktop. Для работы с последовательным портом использовалась библиотека pyserial, для интерфейса — tkinter. Сборка для Windows выполнена с помощью PyInstaller.

## 1.1 Фрагменты кода программы

Многоточием обозначены пропущенные части методов ЛР4. Новые методы приведены полностью.

### Передача строки в TCP

```python
def write_characters(self, text):
    ...
            if self.disabling or self.exiting:
                self.update_debug("TCP closing: input rejected")
                return False
            if self.tcp_enabled.get():
                self.tcp.mss = min(MAX_DATA_LEN, (1 << bits) - 1)
                if self.tcp.closing:
                    return False
                accepted = self.tcp.write(data)
                if accepted < len(data):
                    # История ввода неизменяема. Запоминаем только координаты,
                    # без второй копии сообщения и без ещё одного нажатия Enter.
                    start = self.input_text.index("insert linestart")
                    self.deferred_lines.append((start, accepted, len(data)))
                return True
    ...
```

### Пополнение буфера после подтверждения

```python
def confirm(self, count):
    self.chars_sent += count
    # ACK освободил место. Пополняем буфер до следующего вызова pump.
    while self.deferred_lines and self.tcp.tx_free:
        start, pos, size = self.deferred_lines[0]
        end = min(size, pos + self.tcp.tx_free)
        text = self.input_text.get(f"{start}+{pos}c", f"{start}+{end}c")
        pos += self.tcp.enqueue(text.encode(ENCODING, errors="replace"))
        if pos == size:
            self.deferred_lines.popleft()
        else:
            self.deferred_lines[0] = (start, pos, size)
            break
    self.update_debug(f"ACK: confirmed {count} bytes")
```

### Параметры и эмуляция СПД

```python
LOSS, SWAP = 0.20, 0.30
TX_BUFFER_SIZE = 179
RX_BUFFER_SIZE = 179
RTO = 5.0  # ожидание подтверждения до повтора, секунды
TIME_WAIT_SECONDS = 2.0  # отдельный таймер завершения соединения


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
```

### Одна попытка передачи

```python
def next_attempt(self, original):
        self.pending = original
        item = self.batch.pop(0)
        # В модели СПД известна потеря. Молчание пользователя потерей не является.
        if item is None or self.transmit(*item) is False:
            self.deadline = self.clock() + RTO
        else:
            self.deadline = None
            self.finish_if_ready()
```

### Запись в COM-порт

```python
def transmit_segment(self, seg, frame):
        self.tx_bits = self.serial_port.bytesize
        if not self.write_port(frame.wire):
            return False
        self.show_frame_status(frame)
        self.history.configure(state="normal")
        if self.history.index("end-1c") != "1.0":
            self.history.insert(tk.END, " ")
        self.history.insert(tk.END, seg.fields(byte_to_symbol))
        self.history.see(tk.END)
        self.history.configure(state="disabled")
        self.update_debug(f"TX {seg.debug_fields()}")
        return True
```

### Проверка таймера

```python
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
```

### Приём сегмента после разбора кадра

```python
def handle_frame(self, frame):
    ...
        if is_tcp(frame):
            seg = unpack_tcp(frame, self.serial_port.bytesize)
            if seg is not None:
                self.received_events.put(("segment", seg))
            return
    ...
```

### Обработка события в главном потоке

```python
def process_received_events(self):
    ...
            if event_type == "segment":
                if self.tcp_enabled.get() or self.tcp.state != "CLOSED":
                    self.update_debug(f"RX {value.debug_fields()}")
                    self.tcp.receive(value)
    ...
```
