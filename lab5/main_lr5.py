import time
from collections import deque
from tcp_lr5 import ACK, FIN, SYN, Segment, Tcp
import queue
import random  # ЛР3: эмуляция ошибок
import threading
import tkinter as tk
from tkinter import messagebox, scrolledtext, ttk

import serial
from serial.tools import list_ports

# Однобайтовая кодировка: 1 символ = 1 байт, т.е. данные действительно
# передаются "посимвольно" как сырой поток. (UTF-8 не подходит: кириллица
# занимает 2 байта, а при Data bits < 8 старшие биты байта теряются.)
ENCODING = "cp1251"


# =====================================================================
# ЛР4, вариант 2: CSMA/CD поверх неизменённых кадров ЛР3.
# Каждая попытка передаёт исходный байт. Приёмник видит все повторы.
CHANNEL_BUSY_PROBABILITY = 0.20
COLLISION_PROBABILITY = 0.30
# Окно = 2 * условное время распространения (100 мс).
# 200 мс выбраны для визуально заметной задержки, а не для скорости UART.
COLLISION_WINDOW_MS = 200
SLOT_TIME_MS = COLLISION_WINDOW_MS + 10  # слот больше окна, как в лекции
MAX_ATTEMPTS = 16  # предел попыток для одного байта
MAX_BACKOFF_EXPONENT = 10  # ограничиваем рост диапазона после 10 коллизий


# ЛР2. Пакетная передача данных (вариант 2, группа 450501)
# Всё, что ниже до класса AppendOnlyText, - НОВЫЙ код ЛР2.
# =====================================================================

# Флаг начала кадра - восемь символов: "45050" + последняя цифра номера
# группы (1) + "-" + номер варианта (2)  ->  "450501-2".
GROUP_LAST_DIGIT = "1"
VARIANT_NUMBER = "2"
FLAG = ("45050" + GROUP_LAST_DIGIT + "-" + VARIANT_NUMBER).encode(ENCODING)

# Вариант 2: максимальная длина кадра (все поля, после стаффинга) - 200 байт.
MAX_FRAME_LEN = 200

# ---- Структура кадра (порядок полей на линии - слева направо) --------
#
#   | Flag | DestAddr | SrcAddr | DataLen |   Data    | Reserved |
#   |<--------------- заголовок ---------->|  данные   | концевик |
#      8 Б      1 Б       1 Б       1 Б     1...179 Б     10 Б
#
# ЛР3: поля FCS в кадре ЛР2 не было, поэтому под FCS отдана часть
# зарезервированных байтов (2 из 10). Длина кадра и поля Data не изменились:
#
#   | Flag | DestAddr | SrcAddr | DataLen |   Data    | FCS | Reserved |
#      8 Б      1 Б       1 Б       1 Б     1...179 Б   2 Б     8 Б
#
# Шесть полей: флаг, данные, три служебных (DestAddr, SrcAddr, DataLen) и
# десять зарезервированных байтов в конце. В кадре есть ВСЕ поля.
#
# Flag     - флаг начала кадра "450501-2": по нему приёмник находит начало.
# DestAddr - адрес станции-получателя (1 байт), пока 0. Пример использования:
#            0x01 - ПК-1, 0x02 - ПК-2; станция, чей адрес не совпал,
#            игнорирует кадр (а 0xFF можно сделать широковещательным).
# SrcAddr  - адрес станции-отправителя (1 байт), пока 0. Пример
#            использования: приёмник по нему понимает, от кого пришло
#            сообщение, и может подписать его в окне вывода или ответить.
# DataLen  - длина поля Data в байтах (до стаффинга), 1 байт (0...255).
#            Используется: приёмник по нему понимает, где кончается кадр.
# Data     - полезная нагрузка: порция введённой строки (1...179 байт).
# Reserved - 10 зарезервированных байтов, пока 0. Пример использования:
#            контрольная сумма CRC-16 (проверка целостности кадра), номер
#            кадра в сообщении и признак последнего кадра (для сборки
#            фрагментов), версия протокола, приоритет.
DEST_LEN = 1
SRC_LEN = 1
DATA_LEN_LEN = 1
FCS_LEN = 2                   # ЛР3: FCS (код Хэмминга), расчёт - ниже
RESERVED_LEN = 10 - FCS_LEN   # ЛР3: было 10, 2 байта отданы под FCS
# Названия полей (язык интерфейса - английский). Без пробелов внутри,
# т.к. в окне состояния поля разделяются пробелами.
# ЛР3: добавлено поле FCS.
FIELD_NAMES = ("Flag", "DestAddr", "SrcAddr", "DataLen", "Data", "FCS", "Reserved")

HEAD_LEN = DEST_LEN + SRC_LEN + DATA_LEN_LEN  # поля между флагом и данными
TAIL_LEN = FCS_LEN + RESERVED_LEN       # поля после данных (ЛР3: + FCS)
# Максимум данных в одном кадре без учёта стаффинга: 200 - 8 - 3 - 10 = 179
MAX_DATA_LEN = MAX_FRAME_LEN - len(FLAG) - HEAD_LEN - TAIL_LEN


# =====================================================================
# ЛР3. Канальное кодирование (вариант 2): код Хэмминга + эмуляция ошибок
# =====================================================================

# Вариант 2: вероятность ошибки 20 %.
ERROR_PROBABILITY = 0.20


def is_power_of_two(x):
    return x > 0 and x & (x - 1) == 0


def hamming_check_bits(k):
    """Число проверочных битов r кода Хэмминга для k информационных битов.

    Длина кодового слова n = k + r, а r бит синдрома должны различать
    n позиций ошибки + 1 случай "ошибки нет":  2^r >= k + r + 1.
    Берётся минимальное r, удовлетворяющее неравенству.
    """
    r = 1
    while (1 << r) < k + r + 1:
        r += 1
    return r


# ---- Расчёт длины поля FCS ------------------------------------------
# Код применяется только к полю Data. Максимальная длина Data (см. выше):
#   MAX_DATA_LEN = 200 - 8 - 3 - 10 = 179 байт  ->  k = 179 * 8 = 1432 бита.
# Нужно минимальное r, при котором 2^r >= k + r + 1:
#   r = 10:  2^10 = 1024 <  1432 + 10 + 1 = 1443  - мало;
#   r = 11:  2^11 = 2048 >= 1432 + 11 + 1 = 1444  - подходит.
# Значит, проверочных битов 11, код Хэмминга (1443, 1432) - укороченный
# код (2047, 2036). 11 бит "округляем" до байтов: ceil(11 / 8) = 2 байта.
# FCS = 2 байта во ВСЕХ кадрах, независимо от длины поля Data (у коротких
# кадров старшие проверочные биты просто равны 0).
# Код Хэмминга (расстояние d = 3) исправляет одиночную ошибку (t = 1,
# d >= 2t + 1) - как и требуется в задании.
FCS_BITS = hamming_check_bits(MAX_DATA_LEN * 8)          # = 11
assert (FCS_BITS + 7) // 8 == FCS_LEN, "FCS_LEN не соответствует расчёту"
#
# При Data bits < 8 по линии идут только младшие bits битов байта, а длина
# Data ограничена mask (см. build_frames). Кодируются только реально
# передаваемые биты, расчёт тот же:
#   7 бит: k = 127 * 7 = 889 -> r = 10, в FCS помещается 2 * 7 = 14 бит;
#   6 бит: k =  63 * 6 = 378 -> r =  9, в FCS помещается 2 * 6 = 12 бит;
#   5 бит: k =  31 * 5 = 155 -> r =  8, в FCS помещается 2 * 5 = 10 бит.
# Т.е. 2 байта FCS хватает при любом значении Data bits.


def check_bits_for(bits):
    """Число проверочных битов при текущем Data bits (8 бит -> 11)."""
    mask = (1 << bits) - 1
    return hamming_check_bits(min(MAX_DATA_LEN, mask) * bits)


def bytes_to_bits(data, bits):
    """Байты -> список битов; от каждого байта младшие bits битов,
    старший бит первым (так, как число записывается на бумаге)."""
    out = []
    for byte in data:
        for j in range(bits - 1, -1, -1):
            out.append((byte >> j) & 1)
    return out


def bits_to_bytes(bit_list, bits, length):
    """Список битов -> length байтов по bits бит (недостающие биты = 0)."""
    bit_list = list(bit_list) + [0] * (length * bits - len(bit_list))
    out = bytearray()
    for i in range(length):
        value = 0
        for bit in bit_list[i * bits:(i + 1) * bits]:
            value = (value << 1) | bit
        out.append(value)
    return bytes(out)


def hamming_positions(k):
    """Номера позиций (с 1) информационных битов в кодовом слове.

    Как "на бумаге": позиции 1, 2, 4, 8, ... (степени двойки) заняты
    проверочными битами, остальные по порядку - информационными:
        позиция: 1  2  3  4  5  6  7  8  9 ...
        бит    : p1 p2 d1 p4 d2 d3 d4 p8 d5 ...
    """
    positions = []
    pos = 1
    while len(positions) < k:
        if not is_power_of_two(pos):
            positions.append(pos)
        pos += 1
    return positions


def hamming_parity(data_bits, r):
    """Вычислить r проверочных битов.

    Проверочный бит p(2^i) = XOR всех информационных битов, в номере
    позиции которых i-й разряд равен 1. Это строки проверочной матрицы H:
    столбец H с номером j - двоичная запись числа j (см. лекцию 4.2.4.1).
    """
    positions = hamming_positions(len(data_bits))
    parity = []
    for i in range(r):
        p = 0
        for pos, bit in zip(positions, data_bits):
            if pos & (1 << i):
                p ^= bit
        parity.append(p)
    return parity


def hamming_encode(data, bits):
    """Передатчик: данные кадра -> содержимое поля FCS (FCS_LEN байтов)."""
    r = check_bits_for(bits)
    parity = hamming_parity(bytes_to_bits(data, bits), r)
    return bits_to_bytes(parity, bits, FCS_LEN)


def hamming_decode(data, fcs, bits):
    """Приёмник: проверить и при необходимости исправить данные кадра.

    Синдром S = H * c^T: заново считаем проверочные биты по принятым
    данным и сравниваем (XOR) с принятыми из FCS.
      S = 0                         - ошибок нет;
      S = номер позиции данных      - ошибка в этом бите, инвертируем его;
      S = степень двойки (1,2,4...) - ошибка в самом проверочном бите;
      иное S (позиции нет в слове)  - обнаружена множественная ошибка.
    Возвращает (данные, сообщение, ok).
    """
    r = check_bits_for(bits)
    data_bits = bytes_to_bits(data, bits)
    received = bytes_to_bits(fcs, bits)[:r]
    computed = hamming_parity(data_bits, r)
    syndrome = 0
    for i in range(r):
        if received[i] != computed[i]:
            syndrome |= 1 << i

    if syndrome == 0:
        return data, "no errors", True
    positions = hamming_positions(len(data_bits))
    if syndrome in positions:
        index = positions.index(syndrome)
        data_bits[index] ^= 1
        fixed = bits_to_bytes(data_bits, bits, len(data))
        byte_no, bit_no = index // bits, bits - 1 - index % bits
        return fixed, (
            f"syndrome {syndrome}: corrected data byte {byte_no}, bit {bit_no} "
            f"('{byte_to_symbol(data[byte_no])}' -> "
            f"'{byte_to_symbol(fixed[byte_no])}')"
        ), True
    if is_power_of_two(syndrome):
        return data, f"syndrome {syndrome}: error in FCS check bit, data OK", True
    return data, f"syndrome {syndrome}: multiple error detected", False


def emulate_error(frame, bits):
    """Эмуляция ошибки непосредственно перед передачей.

    С вероятностью ERROR_PROBABILITY инвертируется один случайный бит
    (из bits передаваемых) в одном случайном байте поля Data кадра, уже
    прошедшего стаффинг.

    Не искажаются байты, участвующие в стаффинге: вставленный байт 0x1B
    и байты данных "450501-", после которых он вставлен. Ошибка в них
    ломает не данные, а разбиение на кадры (приёмник не находит/находит
    лишний стаффинг) - от этого код Хэмминга, защищающий только поле Data,
    помочь не может. По той же причине ошибка не должна образовать в
    данных ложный флаг - это проверяется разбором искажённого кадра.
    Возвращает (байты для линии, поля для окна состояния, описание|None).
    """
    wire = bytearray(frame.wire)
    shown = [(values, set()) for values, _marked in frame.after]
    if random.random() >= ERROR_PROBABILITY:
        return bytes(wire), shown, None

    # Кандидаты: (номер байта данных, номер бита), кроме байтов стаффинга.
    candidates = [
        (byte_no, bit_no)
        for byte_no in range(len(frame.data_wire_pos))
        if byte_no not in frame.data_stuffed
        for bit_no in range(bits)
    ]
    random.shuffle(candidates)  # случайный порядок = случайный выбор
    for byte_no, bit_no in candidates:
        pos = frame.data_wire_pos[byte_no]                # где байт в линии
        test = bytearray(wire)
        test[pos] ^= 1 << bit_no
        if same_framing(frame.wire, test, bits):
            break
    else:
        return bytes(wire), shown, None  # исказить нечего (данные = флаг)
    old = wire[pos]
    wire[pos] ^= 1 << bit_no

    # То же изменение - в отображаемом поле Data (после стаффинга).
    data_values, _marked = shown[4]
    index = pos - frame.data_wire_start
    changed = bytearray(data_values)
    changed[index] = wire[pos]
    shown[4] = (bytes(changed), {index})
    return bytes(wire), shown, (
        f"data byte {byte_no}, bit {bit_no} "
        f"('{byte_to_symbol(old)}' -> '{byte_to_symbol(wire[pos])}')"
    )


def same_framing(clean, corrupted, bits):
    """Приёмник выделит из искажённых байтов кадр той же длины, что и из
    исходных (ошибка не создала ложный флаг и не сломала стаффинг)."""
    mask = (1 << bits) - 1
    results = []
    for wire in (clean, corrupted):
        parser = FrameParser()
        frames = [f for f in (parser.feed(b, mask) for b in wire) if f is not None]
        results.append([len(f) for f in frames])
    return results[0] == results[1]


FLAG_PREFIX = FLAG[:-1]
STUFF_BYTE = 0x1B

def stuff_bytes(payload, mask):

    prefix = [b & mask for b in FLAG_PREFIX]
    n = len(prefix)
    out = bytearray()
    src_to_out = []
    hits = set()
    inserted = set()
    tail = []
    for i, byte in enumerate(payload):
        src_to_out.append(len(out))
        out.append(byte)
        tail.append(byte & mask)
        tail = tail[-n:]
        if tail == prefix:
            hits.update(range(i - n + 1, i + 1))
            inserted.add(len(out))
            out.append(STUFF_BYTE)
            tail = []
    return bytes(out), src_to_out, hits, inserted


class Frame:
    """Один кадр: что было до стаффинга, что стало после, и байты линии."""

    def __init__(self, before, after, wire, data_len):
        self.before = before      # [(bytes, marked_idx_set)] x 5 (без Reserved)
        self.after = after        # то же после стаффинга
        self.wire = wire          # байты, реально уходящие в линию
        self.data_len = data_len  # длина поля Data (без стаффинга)


def build_frame(data, mask, tcp=None):
    """Собрать кадр с данными data и записать его длину в DataLen."""
    fields = [
        FLAG,
        bytes(DEST_LEN),      # DestAddr  - пока 0
        bytes(SRC_LEN),       # SrcAddr   - пока 0
        len(data).to_bytes(DATA_LEN_LEN, "big"),  # DataLen
        data,                 # Data      - реальные данные
        # ЛР3: FCS заполняется ДО стаффинга (стаффинг - ниже, по всему кадру)
        hamming_encode(data, mask.bit_length()),  # FCS - код Хэмминга
        bytes(RESERVED_LEN),  # Reserved  - всегда 0
    ]
    if tcp is not None:
        fields[-1] = tcp
    # Стаффингу подвергается всё после флага (сам флаг не трогаем).
    payload = b"".join(fields[1:])
    out, src_to_out, hits, inserted = stuff_bytes(payload, mask)

    before = [(FLAG, set())]
    after = [(FLAG, set())]
    offset = 0
    for field in fields[1:]:
        start, end = offset, offset + len(field)
        offset = end
        out_start = src_to_out[start] if start < len(payload) else len(out)
        out_end = src_to_out[end] if end < len(payload) else len(out)
        before.append((
            field,
            {i - start for i in hits if start <= i < end},
        ))
        after.append((
            out[out_start:out_end],
            {i - out_start for i in inserted if out_start <= i < out_end},
        ))
    # Reserved (последнее поле) на экран не выводится.
    # ЛР3: выводится на одно поле больше - добавилось FCS ([:5] -> [:6]).
    frame = Frame(before[:6], after[:6], FLAG + out, len(data))
    # ЛР3: где в линии стоит поле Data и его исходные байты (без вставок
    # стаффинга) - нужно для эмуляции ошибки.
    data_start = HEAD_LEN  # в payload (кадр без флага) Data идёт после заголовка
    frame.data_wire_start = len(FLAG) + src_to_out[data_start]
    frame.data_wire_pos = [
        len(FLAG) + src_to_out[data_start + j] for j in range(len(data))
    ]
    # ЛР3: номера байтов данных, после которых сработал стаффинг (их не портим).
    frame.data_stuffed = {
        i - data_start for i in hits if data_start <= i < data_start + len(data)
    }
    return frame


def build_frames(data, mask):
    """Разбить сообщение на кадры так, чтобы каждый был <= MAX_FRAME_LEN."""
    frames = []
    pos = 0
    # При Data bits < 8 UART отбрасывает старшие биты, в том числе у DataLen,
    # поэтому длина данных кадра не должна превышать mask (31 при 5 битах).
    limit = min(MAX_DATA_LEN, mask)
    while pos < len(data):
        size = min(limit, len(data) - pos)
        while True:
            frame = build_frame(data[pos:pos + size], mask)
            # Стаффинг может удлинить кадр - тогда уменьшаем порцию данных.
            if len(frame.wire) <= MAX_FRAME_LEN or size == 1:
                break
            size -= 1
        frames.append(frame)
        pos += size
    return frames


# ЛР5. В 8-битном режиме пять последних байтов остаются нулевыми.
# Для узкого UART сохраняем старшие разряды номеров отдельно.
def tcp_header(seg, bits):
    mask = (1 << bits) - 1
    return bytes((seg.sn & mask, seg.an & mask, seg.flags,
                  seg.sn >> bits, seg.an >> bits, 0, 0, 0))


def is_tcp(frame):
    return (len(frame) >= HEAD_LEN + TAIL_LEN and
            frame[-6] in (SYN, SYN | ACK, ACK, FIN | ACK) and
            frame[-3:] == bytes(3))


def pack_tcp(seg, bits):
    mask = (1 << bits) - 1
    size = min(len(seg.data), MAX_DATA_LEN, mask)
    header = tcp_header(seg, bits)
    while True:
        part = Segment(seg.sn, seg.an, seg.flags, seg.data[:size])
        frame = build_frame(part.data, mask, header)
        if len(frame.wire) <= MAX_FRAME_LEN:
            return part, frame
        size -= 1


def unpack_tcp(frame, bits):
    if not is_tcp(frame) or len(frame) != HEAD_LEN + frame[2] + TAIL_LEN:
        return None
    sn, an, flags, hi_sn, hi_an = frame[-8:-3]
    if max(hi_sn, hi_an) >= 1 << (8 - bits):
        return None
    data, _, ok = hamming_decode(frame[HEAD_LEN:-TAIL_LEN], frame[-TAIL_LEN:-8], bits)
    if ok and (not data or flags == ACK):
        return Segment(sn | hi_sn << bits, an | hi_an << bits, flags, data)


class FrameParser:
    """Приёмная сторона: распознавание кадров и де-стаффинг (побайтно).

    После флага граница кадра определяется DataLen, а не следующим флагом
    или паузой в линии.
    """

    def __init__(self):
        self.in_frame = False      # уже видели флаг, идёт приём кадра
        self.frame = bytearray()   # содержимое кадра после флага
        self.tail = []             # последние байты (для поиска "450501-")
        self.after_prefix = False  # только что получили "450501-"
        self.expected_len = None   # длина кадра после флага, из DataLen
        self.aborted_frames = 0    # ЛР4: оборванные после коллизий кадры

    def _start_frame(self):
        self.in_frame = True
        self.frame = bytearray()
        self.tail = []
        self.after_prefix = False
        self.expected_len = None

    def _finish_frame(self):
        finished = bytes(self.frame)
        self.in_frame = False
        self.frame = bytearray()
        # tail не сбрасывается: если кадр был оборван и "доеден" началом
        # следующего флага, этот флаг всё равно будет распознан.
        self.after_prefix = False
        self.expected_len = None
        return finished

    def feed(self, byte, mask):
        """Принять байт. Вернёт завершённый кадр (bytes без флага) либо None."""
        flag = [b & mask for b in FLAG]
        prefix = flag[:-1]
        n = len(prefix)
        byte &= mask

        if self.after_prefix:
            self.after_prefix = False
            self.tail = []
            if byte == flag[-1]:
                # Флаг внутри незавершённого кадра означает рассинхронизацию:
                # отбрасываем неполный кадр и начинаем новый.
                # ЛР4: при исчерпании попыток передатчик обрывает кадр.
                # Очередной целый флаг начинает новый кадр.
                if self.in_frame:
                    self.aborted_frames += 1
                self._start_frame()
                return None
            if byte == STUFF_BYTE & mask:
                # Стаффинг-байт: молча удаляем (де-стаффинг).
                if self.in_frame and self.expected_len == len(self.frame):
                    return self._finish_frame()
                return None
            # Любой другой байт после "450501-" передатчик не посылает -
            # это сбой в линии; байт обрабатывается как обычный (ниже),
            # чтобы не пропустить начало следующего флага.

        if self.in_frame:
            self.frame.append(byte)
            if len(self.frame) == HEAD_LEN:
                data_len = int.from_bytes(
                    self.frame[DEST_LEN + SRC_LEN:HEAD_LEN], "big"
                )
                self.expected_len = HEAD_LEN + data_len + TAIL_LEN
                # Невозможная для данного формата длина: передаём кадр
                # обработчику сразу, чтобы он сообщил об ошибке, и ищем
                # следующий флаг.
                if data_len > MAX_DATA_LEN:
                    return self._finish_frame()
        self.tail.append(byte)
        self.tail = self.tail[-n:]
        if self.tail == prefix:
            self.after_prefix = True

        if (
            self.in_frame
            and self.expected_len is not None
            and len(self.frame) == self.expected_len
            and not self.after_prefix
        ):
            if is_tcp(self.frame):
                return self._finish_frame()
            # Повтор внутри строки сдвигает её конец и FCS. При сдвиге
            # ждём нулевой резерв, но не больше предела попыток на кадр.
            declared = self.frame[DEST_LEN + SRC_LEN]
            newline = self.frame.find(b"\n", HEAD_LEN)
            shifted_end = False
            if newline >= len(self.frame) - TAIL_LEN:
                # Перевод строки может быть и обычным байтом FCS.
                # Проверяем исходную границу до поиска сдвинутого хвоста.
                body = self.frame[HEAD_LEN:HEAD_LEN + declared]
                check = self.frame[HEAD_LEN + declared:HEAD_LEN + declared + FCS_LEN]
                observed = self.frame[HEAD_LEN:newline]
                shifted_end = (any(a == b for a, b in zip(observed, observed[1:]))
                               and hamming_encode(body, mask.bit_length()) != check)
            if (declared > 0
                    and (any(self.frame[-RESERVED_LEN:]) or shifted_end)
                    and len(self.frame) < MAX_FRAME_LEN * MAX_ATTEMPTS):
                self.expected_len += 1
                return None
            return self._finish_frame()
        return None

    def flush(self):
        """Сбросить неполный кадр; пауза в линии границей кадра не является."""
        self.in_frame = False
        self.frame = bytearray()
        self.tail = []
        self.after_prefix = False
        self.expected_len = None
        return None


def byte_to_symbol(byte):
    """Формат вывода варианта 2: символ; непечатные символы -> '?'."""
    try:
        char = bytes([byte]).decode(ENCODING)
    except UnicodeDecodeError:
        return "?"
    return char if char.isprintable() else "?"


class AppendOnlyText(scrolledtext.ScrolledText):
    """Input with a fixed end cursor and deletion within the current line."""

    def __init__(self, master, **kwargs):
        super().__init__(master, **kwargs)
        self._original_command = self._w + "_original"
        self.tk.call("rename", self._w, self._original_command)
        self.tk.createcommand(self._w, self._dispatch)
        self.bind("<BackSpace>", self._backspace)
        self.bind("<Delete>", self._backspace)

    def _backspace(self, _event=None):
        # Never remove the newline separating the current input from history.
        if self.tk.call(self._original_command, "get", "end-2c", "end-1c") not in ("", "\n"):
            self.tk.call(self._original_command, "delete", "end-2c", "end-1c")
            self.tk.call(self._original_command, "mark", "set", "insert", "end-1c")
            self.tk.call(self._original_command, "see", "end")
        return "break"

    def _dispatch(self, *args):
        command = args[0]
        if command in ("delete", "replace"):
            return ""
        if command == "edit" and len(args) > 1 and args[1] in ("undo", "redo"):
            return ""
        if command == "tag" and len(args) > 2 and args[1:3] == ("add", "sel"):
            return ""
        if command == "mark" and len(args) > 2:
            if args[1:3] == ("set", "insert"):
                args = ("mark", "set", "insert", "end-1c")
            elif args[1] == "unset" and "insert" in args[2:]:
                return ""
            elif args[1:3] == ("gravity", "insert") and len(args) > 3:
                return ""
        if command == "insert":
            args = ("insert", "end-1c", *args[2:])

        result = self.tk.call(self._original_command, *args)
        if command == "insert":
            self.tk.call(self._original_command, "mark", "set", "insert", "end-1c")
            self.tk.call(self._original_command, "see", "end")
        return result

    def destroy(self):
        try:
            super().destroy()
        finally:
            self.tk.deletecommand(self._w)


class SerialApp:
    def __init__(self, root):
        self.root = root
        self.root.title("SerialLink (LR4)")

        self.serial_port = None
        self.running = True
        self.chars_sent = 0
        self.send_queue = queue.Queue()
        self.transmitting = False
        self.tx_after_id = None
        self.received_events = queue.Queue()
        self.selected_port = ""
        self.selected_data_bits = "8"
        self.port_locked = False
        # Ошибка приёма показывается пользователю не чаще одного раза
        # на принимаемую строку (флаг сбрасывается при приёме '\n').
        self.line_error_shown = False

        self.create_widgets()
        self.init_tcp()
        self.show_status("Sent: 0 characters")
        self.init_frame_status()  # ЛР2: имена полей кадра в окне состояния
        self.init_error_status()  # ЛР3: строка "после эмуляции ошибки"
        self.status_text.configure(state="normal")
        self.status_text.insert(tk.END, "\nCollisions: ")
        self.status_text.configure(state="disabled")
        self.refresh_ports()
        self.root.after(50, self.process_received_events)
        self.root.after(500, self.update_status)

    def create_widgets(self):
        # Input window
        input_frame = ttk.Frame(self.root)
        input_frame.pack(fill=tk.BOTH, expand=True)
        ttk.Label(input_frame, text="Input window").pack(side=tk.TOP)
        self.input_text = AppendOnlyText(
            input_frame, height=6, wrap=tk.CHAR
        )
        self.input_text.pack(fill=tk.BOTH, expand=True)

        # Send a line after Enter is pressed (Variant 2 behavior)
        self.input_text.bind("<Return>", self.send_line)

        # Output window
        output_frame = ttk.Frame(self.root)
        output_frame.pack(fill=tk.BOTH, expand=True)
        ttk.Label(output_frame, text="Output window").pack(side=tk.TOP)
        self.output_text = scrolledtext.ScrolledText(
            output_frame, height=6, wrap=tk.CHAR, state="disabled"
        )
        self.output_text.pack(fill=tk.BOTH, expand=True)

        # Control window: exactly two controls — port and Data bits parameter
        control_frame = ttk.LabelFrame(
            self.root, text="Control window", padding=5
        )
        control_frame.pack(fill=tk.X, padx=5, pady=5)

        port_frame = ttk.Frame(control_frame)
        port_frame.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=5)
        ttk.Label(port_frame, text="COM port:").pack()
        self.port_value_frame = ttk.Frame(port_frame)
        self.port_value_frame.pack(fill=tk.X)
        self.port_combobox = ttk.Combobox(
            self.port_value_frame, state="readonly"
        )
        self.port_combobox.pack(fill=tk.X)
        self.port_combobox.bind(
            "<<ComboboxSelected>>", self.select_port
        )
        self.connect_button = ttk.Button(
            port_frame,
            text="Open",
            command=self.try_connect,
        )
        self.connect_button.pack(fill=tk.X, pady=(5, 0))

        parameter_frame = ttk.Frame(control_frame)
        parameter_frame.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=5)
        ttk.Label(parameter_frame, text="Data bits:").pack()

        # Data bits configuration
        data_bits_values = ("5", "6", "7", "8")
        self.parameter_combobox = ttk.Combobox(
            parameter_frame,
            values=data_bits_values,
            state="readonly",
        )
        # Set default to "8"
        self.parameter_combobox.current(data_bits_values.index("8"))
        self.parameter_combobox.pack(fill=tk.X)
        self.parameter_combobox.bind(
            "<<ComboboxSelected>>", self.select_data_bits
        )

        # ЛР3: разрешение/запрещение эмуляции ошибок
        error_frame = ttk.Frame(control_frame)
        error_frame.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=5)
        ttk.Label(error_frame, text="Errors:").pack()
        self.error_emulation = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            error_frame,
            text=f"Emulate ({ERROR_PROBABILITY:.0%})",
            variable=self.error_emulation,
            command=self.toggle_error_emulation,
            takefocus=False,
        ).pack()

        # ЛР4: только требуемое условием дополнение окна управления.
        access_frame = ttk.Frame(control_frame)
        access_frame.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=5)
        ttk.Label(access_frame, text="CSMA/CD:").pack()
        self.access_emulation = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            access_frame, text="Emulate", variable=self.access_emulation,
            command=self.redirect_to_input, takefocus=False,
        ).pack()

        self.controls = control_frame
        self.legacy_buttons = [button for group in (error_frame, access_frame)
                               for button in group.winfo_children()
                               if isinstance(button, ttk.Checkbutton)]
        # Status window
        status_frame = ttk.Frame(self.root)
        status_frame.pack(fill=tk.X, pady=5)
        ttk.Label(status_frame, text="Status window").pack(side=tk.TOP)

        # ЛР2: окно состояния дополнено - стало выше, добавлена прокрутка
        # и тег подчёркивания для значений, изменённых стаффингом.
        self.status_text = tk.Text(
            status_frame, height=8, wrap=tk.CHAR, state="disabled"
        )
        status_scroll = ttk.Scrollbar(
            status_frame, command=self.status_text.yview
        )
        self.status_text.configure(yscrollcommand=status_scroll.set)
        status_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.status_text.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.status_text.tag_configure("stuffed", underline=True)
        # ЛР3: байт, искажённый эмуляцией ошибки, тоже подчёркивается.
        self.status_text.tag_configure("corrupted", underline=True)

        # Optional debug window
        debug_frame = ttk.Frame(self.root)
        self.debug_panel = debug_frame
        debug_frame.pack(fill=tk.BOTH, expand=True)
        ttk.Label(debug_frame, text="Debug window").pack(side=tk.TOP)
        self.debug_text = scrolledtext.ScrolledText(
            debug_frame, height=6, state="disabled"
        )
        self.debug_text.pack(fill=tk.BOTH, expand=True)

        for widget in (self.output_text, self.status_text, self.debug_text):
            widget.configure(takefocus=False)
            widget.bind("<FocusIn>", self.redirect_to_input)
            widget.bind("<Button-1>", self.redirect_to_input)
            widget.bind("<B1-Motion>", lambda _event: "break")
            widget.bind("<Double-Button-1>", self.redirect_to_input)
            widget.bind("<Triple-Button-1>", self.redirect_to_input)
            widget.bind("<Button-2>", self.redirect_to_input)
            widget.bind("<Button-3>", self.redirect_to_input)

        self.root.after_idle(self.input_text.focus_set)

    def redirect_to_input(self, _event=None):
        self.input_text.focus_set()
        return "break"

    def refresh_ports(self):
        ports = [port.device for port in list_ports.comports()]
        self.port_combobox["values"] = ports
        if not ports:
            self.update_debug("No COM ports found")
        else:
            # Show the first port as a suggested value.  It is only opened
            # after the user presses the Open button.
            self.port_combobox.current(0)
            self.selected_port = ports[0]

    def select_port(self, _event=None):
        value = self.port_combobox.get()
        if not value:
            return

        self.selected_port = value

    def select_data_bits(self, _event=None):
        value = self.parameter_combobox.get()
        if self.transmitting:
            self.parameter_combobox.set(self.selected_data_bits)
            self.update_debug("Wait for transmission to finish before changing data bits")
            return
        self.selected_data_bits = value

        serial_port = self.serial_port
        if serial_port is None or not serial_port.is_open:
            return

        try:
            serial_port.bytesize = int(value)
            self.update_debug(f"Data bits: {value}")
        except (OSError, ValueError, serial.SerialException) as error:
            self.update_debug(f"Settings error: {error}")
            messagebox.showerror("SerialLink", f"Settings error: {error}")

    @staticmethod
    def replace_with_locked_value(combobox, value):
        parent = combobox.master
        combobox.destroy()
        label = tk.Label(
            parent,
            text=value,
            anchor="w",
            background="#d9d9d9",
            foreground="#666666",
            relief=tk.SUNKEN,
            borderwidth=1,
            padx=4,
        )
        label.pack(fill=tk.X)
        return label

    def try_connect(self, _event=None):
        port = self.selected_port
        parameter_value = self.selected_data_bits
        if not port or not parameter_value:
            messagebox.showerror("SerialLink", "Select a COM port first")
            return

        # UART 16550: фиксированные параметры, выбирается только Data bits.
        #   baudrate  : 9600 (фиксировано; допустимы 50...115200 и др.)
        #   bytesize  : 5 / 6 / 7 / 8  (ВЫБИРАЕТСЯ пользователем)
        #   parity    : NONE / EVEN / ODD / MARK / SPACE  -> NONE
        #   stopbits  : 1 / 1.5 / 2                       -> 1
        #   xonxoff, rtscts, dsrdtr : программное/аппаратное управление
        #               потоком (True/False)              -> все False
        settings = {
            "baudrate": 9600,
            "bytesize": int(parameter_value),
            "parity": serial.PARITY_NONE,
            "stopbits": serial.STOPBITS_ONE,
            "timeout": 0.1,
            "write_timeout": 1,
            "xonxoff": False,
            "rtscts": False,
            "dsrdtr": False,
            "inter_byte_timeout": None,
        }

        try:
            new_port = serial.Serial(port=port, **settings)
        except (OSError, ValueError, serial.SerialException) as error:
            self.update_debug(f"Connection error: {error}")
            messagebox.showerror("SerialLink", f"Connection error: {error}")
            return

        self.serial_port = new_port

        # Порт фиксируется только после УСПЕШНОГО открытия,
        # иначе при ошибке выбрать другой порт было бы нельзя.
        if not self.port_locked:
            self.port_value_label = self.replace_with_locked_value(
                self.port_combobox, port
            )
            self.port_locked = True

        # Кнопка становится неактивной (ttk не подсвечивает disabled-кнопку).
        self.connect_button.state(["disabled"])
        self.update_debug(f"Port {port} opened, data bits: {parameter_value}")

        threading.Thread(
            target=self.read_serial, args=(new_port,), daemon=True
        ).start()
        self.input_text.focus_set()

    def send_line(self, _event):
        line = self.input_text.get("insert linestart", "insert lineend") + "\n"
        self.write_characters(line)
        return None

    def write_characters(self, text):
        serial_port = self.serial_port
        if serial_port is None or not serial_port.is_open:
            messagebox.showerror(
                "SerialLink", "Open a COM port before sending"
            )
            return False

        try:
            data = text.encode(ENCODING, errors="replace")
            bits = serial_port.bytesize
            # Что не помещается в выбранную длину байта, UART отбрасывает
            # аппаратно (старшие биты). Это только отладочное сообщение.
            lost = [b for b in data if b >> bits]
            if lost:
                self.update_debug(
                    f"Warning: {len(lost)} char(s) do not fit in {bits} data bits"
                )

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
            # ЛР2: строка режется на кадры (<= 200 байт), в каждом кадре -
            # байт-стаффинг; в линию уходят байты кадра.
            mask = (1 << bits) - 1
            # Все строки идут через одну очередь и один автомат Tk.after.
            # Поток приёма остаётся как в ЛР3; параллельных передатчиков нет.
            self.send_queue.put((build_frames(data, mask), bits, text,
                                 self.access_emulation.get(),
                                 self.error_emulation.get()))
            if not self.transmitting:
                self.start_next_message()
            return True
        except (OSError, serial.SerialException, serial.SerialTimeoutException) as error:
            self.received_events.put(("error", f"Send error: {error}"))
            return False

    # ----------------------------- ЛР4 ---------------------------------

    def schedule_transmission(self, delay, callback):
        # Не используем sleep/update: интерфейс работает, повторный Enter
        # лишь ставит следующую строку в очередь, не запускает второй автомат.
        self.tx_after_id = self.root.after(delay, callback)

    def start_next_message(self):
        try:
            (self.tx_frames, self.tx_bits, self.tx_text,
             self.tx_access, self.tx_errors) = self.send_queue.get_nowait()
        except queue.Empty:
            self.transmitting = False
            return
        self.transmitting = True
        self.tx_frame_index = 0
        self.start_next_frame()

    def start_next_frame(self):
        if self.tx_frame_index == len(self.tx_frames):
            self.update_debug(f"Sent: {self.tx_text!r}")
            self.start_next_message()
            return
        self.tx_frame = self.tx_frames[self.tx_frame_index]
        # Эмуляция ошибок ЛР3 выполняется один раз на кадр: повторы байта
        # после коллизии не должны заново изменять его данные или FCS.
        self.tx_wire = self.apply_error_emulation(
            self.tx_frame, self.tx_bits, enabled=self.tx_errors
        )
        self.show_frame_status(self.tx_frame)
        self.status_text.configure(state="normal")
        self.status_text.delete("6.0", "6.end")
        self.status_text.insert("6.0", "Collisions: ")
        self.status_text.configure(state="disabled")
        self.tx_byte_index = 0
        self.tx_attempt = 0
        self.schedule_transmission(0, self.sense_channel)

    def sense_channel(self):
        if not self.running:
            return
        if self.tx_byte_index == len(self.tx_wire):
            self.chars_sent += self.tx_frame.data_len
            self.update_debug(
                f"Frame sent: {len(self.tx_wire)} bytes "
                f"(data {self.tx_frame.data_len})"
            )
            self.tx_frame_index += 1
            self.start_next_frame()
            return
        if self.tx_access and random.random() < CHANNEL_BUSY_PROBABILITY:
            self.schedule_transmission(SLOT_TIME_MS, self.sense_channel)
            return
        self.begin_attempt()

    def begin_attempt(self):
        # До проверки коллизии отправляем ровно один байт кадра ЛР3.
        data = self.tx_wire[self.tx_byte_index:self.tx_byte_index + 1]
        if not self.write_port(data):
            return
        if not self.tx_access:
            self.commit_byte()
            return
        # Байт уже отправлен. Проверка коллизии выполняется после окна.
        self.schedule_transmission(COLLISION_WINDOW_MS, self.detect_collision)

    def detect_collision(self):
        if random.random() >= COLLISION_PROBABILITY:
            self.commit_byte()
            return
        self.tx_attempt += 1
        self.status_text.configure(state="normal")
        self.status_text.insert("6.end", "* ")
        self.status_text.see("6.end")
        self.status_text.configure(state="disabled")
        if self.tx_attempt >= MAX_ATTEMPTS:
            self.fail_transmission(f"{MAX_ATTEMPTS} collisions for one byte; frame aborted")
            return
        self.backoff()

    def backoff(self):
        # После n коллизий выбираем один из 2^k слотов, начиная с нуля.
        exponent = min(self.tx_attempt, MAX_BACKOFF_EXPONENT)
        slots = random.randrange(1 << exponent)
        delay = slots * SLOT_TIME_MS
        self.update_debug(
            f"Collision: byte {self.tx_byte_index}, attempt {self.tx_attempt}; "
            f"r={slots}, k={exponent}, delay={delay} ms"
        )
        self.schedule_transmission(delay, self.sense_channel)

    def write_port(self, data):
        try:
            port = self.serial_port
            if port is None or not port.is_open:
                raise serial.SerialException("COM port closed")
            if port.bytesize != self.tx_bits:
                raise serial.SerialException("Data bits changed during transmission")
            written = port.write(data)
            if written != len(data):
                raise serial.SerialTimeoutException("Incomplete write")
        except (OSError, serial.SerialException) as error:
            self.fail_transmission(str(error))
            return False
        return True

    def commit_byte(self):
        # Попытка успешна, можно перейти к следующему байту.
        self.tx_byte_index += 1
        self.tx_attempt = 0  # коллизии относятся к отдельному байту
        self.schedule_transmission(0, self.sense_channel)

    def fail_transmission(self, message):
        self.update_debug(f"Send error: {message}; remaining message dropped")
        # Приёмник ищет очередной целый флаг ЛР3.
        self.schedule_transmission(0, self.start_next_message)

    def read_serial(self, serial_port):
        parser = FrameParser()
        while self.running and serial_port.is_open:
            try:
                data = serial_port.read(serial_port.in_waiting or 1)
                mask = (1 << serial_port.bytesize) - 1
                for byte in data:
                    self.received_events.put(("debug", f"RX 0x{byte:02X} {byte_to_symbol(byte)!r}"))
                    aborted = parser.aborted_frames
                    frame = parser.feed(byte, mask)
                    if parser.aborted_frames != aborted:
                        self.received_events.put(("debug", "Incomplete frame discarded at next flag"))
                    if frame is not None:
                        self.handle_frame(frame)
            except (OSError, serial.SerialException) as error:
                if self.running and self.serial_port is serial_port:
                    self.received_events.put(("error", f"Receive error: {error}"))
                break

    def handle_frame(self, frame):
        """ЛР2: проверить принятый кадр (без флага) и вывести его данные."""
        if len(frame) < HEAD_LEN + TAIL_LEN:
            self.received_events.put((
                "frame_error",
                f"Bad frame: too short ({len(frame) + len(FLAG)} bytes), dropped",
            ))
            return

        data_len = int.from_bytes(
            frame[DEST_LEN + SRC_LEN:HEAD_LEN], "big"
        )
        expected_len = HEAD_LEN + data_len + TAIL_LEN
        if is_tcp(frame):
            seg = unpack_tcp(frame, self.serial_port.bytesize)
            if seg is not None:
                self.received_events.put(("segment", seg))
            return
        if data_len == 0:
            self.received_events.put(("debug", "RX: empty or shifted header discarded"))
            return
        if data_len > MAX_DATA_LEN:
            self.received_events.put((
                "frame_error",
                f"Bad frame: DataLen {data_len} exceeds {MAX_DATA_LEN}, dropped",
            ))
        elif len(frame) > expected_len and not any(frame[-RESERVED_LEN:]):
            # Без признаков результата можно показать лишь наблюдаемую
            # строку. Не выдаём её за проверенные кодом Хэмминга данные.
            body = frame[HEAD_LEN:-TAIL_LEN]
            end = body.find(b"\n") + 1
            if (end > data_len
                    and sum(a == b for a, b in zip(body[:end], body[1:end])) >= end - data_len):
                self.received_events.put(("debug", "RX: shifted frame, unverified data with repeats"))
                self.deliver_data(body[:end])
            else:
                self.received_events.put(("debug", "RX: shifted frame discarded"))
        elif len(frame) != expected_len:
            self.received_events.put((
                "frame_error",
                f"Bad frame: DataLen is {data_len}, but frame has "
                f"{len(frame) - HEAD_LEN - TAIL_LEN} data byte(s), dropped",
            ))
        elif any(frame[-RESERVED_LEN:]):
            # При обрыве за 1–7 байтов до конца часть следующего флага
            # может заполнить хвост. В ЛР3 все восемь байтов резерва нулевые.
            self.received_events.put((
                "frame_error", "Incomplete or damaged frame: invalid reserved bytes",
            ))
        else:
            data = frame[HEAD_LEN:HEAD_LEN + data_len]
            self.received_events.put((
                "debug",
                f"Frame received: {len(frame) + len(FLAG)} bytes, data {len(data)}",
            ))
            # ЛР3: проверка и исправление данных кодом Хэмминга (поле FCS).
            fcs = frame[HEAD_LEN + data_len:HEAD_LEN + data_len + FCS_LEN]
            bits = self.serial_port.bytesize
            data, message, ok = hamming_decode(data, fcs, bits)
            if not ok:
                self.received_events.put((
                    "frame_error", f"Bad frame: Hamming {message}, dropped"
                ))
                return
            self.received_events.put(("debug", f"Hamming: {message}"))
            self.deliver_data(data)

    def deliver_data(self, data):
        """Данные кадра - в окно вывода (посимвольно, как в ЛР1)."""
        for byte in data:
            try:
                text = bytes([byte]).decode(ENCODING)
            except UnicodeDecodeError:
                self.received_events.put(
                    ("decode_error", f"Decode error: invalid byte 0x{byte:02x}")
                )
                text = "?"
            self.received_events.put(("data", text))

    def show_error_once_per_line(self, message):
        """Показать окно ошибки не более одного раза на принимаемую строку."""
        if self.line_error_shown:
            return
        self.line_error_shown = True
        messagebox.showerror("SerialLink", message)

    def process_received_events(self):
        while True:
            try:
                event_type, value = self.received_events.get_nowait()
            except queue.Empty:
                break

            if event_type == "segment":
                if self.tcp_enabled.get() or self.tcp.state != "CLOSED":
                    self.update_debug(f"RX {value.debug_fields()}")
                    self.tcp.receive(value)
            elif event_type == "data":
                self.output_text.configure(state="normal")
                self.output_text.insert(tk.END, value)
                self.output_text.see(tk.END)
                self.output_text.configure(state="disabled")
                self.update_debug(f"Received: {value!r}")
                if "\n" in value:
                    # Строка закончилась — следующая ошибка снова будет показана.
                    self.line_error_shown = False
            elif event_type in ("decode_error", "frame_error"):
                self.update_debug(value)
                self.show_error_once_per_line(value)
            elif event_type == "debug":
                self.update_debug(value)
            else:
                self.update_debug(value)
                messagebox.showerror("SerialLink", value)

        if self.running:
            self.root.after(50, self.process_received_events)

    def update_status(self):
        self.show_status(f"Sent: {self.chars_sent} characters")
        if self.running:
            self.root.after(500, self.update_status)

    def show_status(self, message):
        if self.status_text.get("1.0", "1.end") == message:
            return
        self.status_text.configure(state="normal")
        # ЛР2: заменяется только 1-я строка, остальные (поля кадра) остаются.
        self.status_text.delete("1.0", "1.end")
        self.status_text.insert("1.0", message)
        self.status_text.configure(state="disabled")

    def init_frame_status(self):
        """ЛР2: один раз вывести названия полей кадра (строка 2)."""
        self.status_text.configure(state="normal")
        # Строки 1-4: Sent / названия полей / кадр до стаффинга / кадр после.
        # Строки 3 и 4 создаются сразу пустыми и дальше только перезаполняются.
        self.status_text.insert(tk.END, "\n" + " ".join(FIELD_NAMES) + "\n\n")
        self.status_text.configure(state="disabled")

    def show_frame_status(self, frame):
        """ЛР2: последний переданный кадр - до стаффинга (строка 3) и
        после (строка 4). Только значения полей (без Reserved): поля через
        пробел, значения через запятую, формат - символы (непечатные -> '?').
        Изменённые стаффингом значения подчёркнуты."""
        self.status_text.configure(state="normal")
        # Каждая строка очищается и заполняется отдельно (перенос строки
        # не трогаем: delete(..., END) в Tk удаляет и предыдущий перенос).
        for line_no, fields in ((3, frame.before), (4, frame.after)):
            self.status_text.delete(f"{line_no}.0", f"{line_no}.end")
            for field_no, (values, marked) in enumerate(fields):
                if field_no:
                    self.status_text.insert(f"{line_no}.end", " ")
                for i, byte in enumerate(values):
                    if i:
                        self.status_text.insert(f"{line_no}.end", ",")
                    self.status_text.insert(
                        f"{line_no}.end",
                        byte_to_symbol(byte),
                        "stuffed" if i in marked else "",
                    )
        self.status_text.configure(state="disabled")
        self.status_text.update_idletasks()

    # ----------------------------- ЛР3 ---------------------------------

    def toggle_error_emulation(self):
        """ЛР3: флажок в окне управления - разрешить/запретить ошибки."""
        state = "enabled" if self.error_emulation.get() else "disabled"
        self.update_debug(f"Error emulation {state}")
        self.input_text.focus_set()

    def apply_error_emulation(self, frame, bits, enabled=None):
        """ЛР3: если эмуляция разрешена - исказить кадр (с вероятностью
        20 %). Возвращает байты, которые реально уходят в линию."""
        if enabled is None:
            enabled = self.error_emulation.get()
        if enabled:
            wire, shown, error = emulate_error(frame, bits)
        else:
            wire, shown, error = frame.wire, frame.after, None
            shown = [(values, set()) for values, _marked in shown]
        self.show_error_status(shown)
        fcs = frame.before[5][0]
        self.update_debug(
            f"FCS (Hamming, {check_bits_for(bits)} check bits): "
            + " ".join(f"{b:02X}" for b in fcs)
        )
        if error:
            self.update_debug(f"Error emulated: {error}")
        return wire

    def init_error_status(self):
        """ЛР3: добавить в окно состояния 5-ю строку - кадр после эмуляции
        ошибки (строки 1-4 остаются как в ЛР2)."""
        self.status_text.configure(state="normal")
        self.status_text.insert(tk.END, "\n")
        self.status_text.configure(state="disabled")

    def show_error_status(self, fields):
        """ЛР3: строка 5 - кадр после эмуляции ошибки (в том же формате,
        что строки 3 и 4). Искажённый байт подчёркнут."""
        self.status_text.configure(state="normal")
        self.status_text.delete("5.0", "5.end")
        for field_no, (values, marked) in enumerate(fields):
            if field_no:
                self.status_text.insert("5.end", " ")
            for i, byte in enumerate(values):
                if i:
                    self.status_text.insert("5.end", ",")
                self.status_text.insert(
                    "5.end",
                    byte_to_symbol(byte),
                    "corrupted" if i in marked else "",
                )
        self.status_text.configure(state="disabled")
        self.status_text.update_idletasks()

    def update_debug(self, message):
        self.debug_text.configure(state="normal")
        self.debug_text.insert(tk.END, message + "\n")
        self.debug_text.see(tk.END)
        self.debug_text.configure(state="disabled")

    # ЛР5. Все изменения виджетов и TCP выполняет главный поток.
    def init_tcp(self):
        self.root.title("SerialLink (LR5)")
        self.deferred_lines = deque()
        self.tcp = Tcp(self.pack_segment, self.transmit_segment,
                       self.deliver_data, self.confirm, self.update_debug)
        self.tcp_enabled = tk.BooleanVar(value=False)
        self.spd_enabled = tk.BooleanVar(value=False)
        self.disabling = self.exiting = False
        panel = ttk.Frame(self.controls)
        panel.pack(side=tk.LEFT, padx=4)
        self.tcp_button = ttk.Checkbutton(panel, text="TCP", variable=self.tcp_enabled,
                                          command=self.toggle_tcp)
        self.tcp_button.pack()
        self.spd_button = ttk.Checkbutton(panel, text="SPD", variable=self.spd_enabled,
                                          command=self.toggle_spd, state="disabled")
        self.spd_button.pack()
        self.connection = ttk.LabelFrame(self.root, text="TCP: off")
        self.connection.pack(fill=tk.X, before=self.debug_panel)
        self.history = scrolledtext.ScrolledText(self.connection, height=3,
                                                  wrap=tk.CHAR, state="disabled")
        self.history.pack(fill=tk.X)
        self.root.after(50, self.tcp_tick)

    def toggle_spd(self):
        self.tcp.spd = self.spd_enabled.get()
        self.redirect_to_input()

    def toggle_tcp(self):
        if self.tcp_enabled.get():
            if self.transmitting or not self.send_queue.empty():
                self.tcp_enabled.set(False)
                self.update_debug("Wait for LR4 transmission to finish")
                return
            self.saved_modes = self.error_emulation.get(), self.access_emulation.get()
            self.error_emulation.set(False)
            self.access_emulation.set(False)
            for button in self.legacy_buttons:
                button.state(["disabled"])
            self.parameter_combobox.state(["disabled"])
            self.spd_button.state(["!disabled"])
        else:
            self.disabling = True
            self.tcp_button.state(["disabled"])
            self.spd_button.state(["disabled"])
            self.tcp.close()
            if self.tcp.state == "CLOSED":
                self.deferred_lines.clear()  # отмена незавершённого рукопожатия
        self.redirect_to_input()

    def tcp_tick(self):
        self.tcp.tick()
        if self.disabling and self.tcp.state == "CLOSED":
            self.disabling = False
            self.tcp_button.state(["!disabled"])
            self.parameter_combobox.state(["!disabled"])
            for button in self.legacy_buttons:
                button.state(["!disabled"])
            self.error_emulation.set(self.saved_modes[0])
            self.access_emulation.set(self.saved_modes[1])
            self.spd_enabled.set(False)
            self.tcp.spd = False
        if self.exiting and (self.tcp.state == "CLOSED" or time.monotonic() > self.exit_at):
            self.finish_close()
            return
        state = self.tcp.state if self.tcp_enabled.get() or self.disabling else "off"
        if state == "ESTABLISHED":
            turn = "Your turn" if self.tcp.my_turn else "Waiting for reply"
            waiting = self.tcp.outstanding
            queued = len(self.tcp.buffer) + len(self.tcp.small) - waiting
            queued += sum(size - pos for _, pos, size in self.deferred_lines)
            state += f" | {turn} | Queued: {queued} B | Unacked: {waiting} B"
        title = f"TCP: {state} | TX history"
        if self.connection.cget("text") != title:
            self.connection.configure(text=title)
        self.root.after(50, self.tcp_tick)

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

    def pack_segment(self, seg):
        return pack_tcp(seg, self.serial_port.bytesize)

    def transmit_segment(self, seg, frame):
        self.tx_bits = self.serial_port.bytesize
        if not self.write_port(frame.wire):
            return False
        self.show_frame_status(frame)
        self.history.configure(state="normal")
        closing = not seg.data and (seg.flags & FIN or
                                     (seg.flags == ACK and self.tcp.peer_fin))
        if self.history.index("end-1c") != "1.0":
            self.history.insert(tk.END, "\n" if closing else " ")
        if closing:
            self.history.insert(tk.END, "[FIN+ACK] " if seg.flags & FIN else "[ACK] ")
        self.history.insert(tk.END, seg.fields(byte_to_symbol))
        self.history.see(tk.END)
        self.history.configure(state="disabled")
        self.update_debug(f"TX {seg.debug_fields()}")
        return True

    def on_closing(self):
        if self.tcp.state == "CLOSED":
            self.finish_close()
        elif not self.exiting:
            self.exiting = True
            self.exit_at = time.monotonic() + 6
            self.tcp.close()
        else:
            self.finish_close()

    def finish_close(self):
        self.running = False
        if self.tx_after_id is not None:
            self.root.after_cancel(self.tx_after_id)
        if self.serial_port is not None and self.serial_port.is_open:
            try:
                self.serial_port.close()
            except (OSError, serial.SerialException):
                pass
        self.root.destroy()


if __name__ == "__main__":
    root = tk.Tk()
    app = SerialApp(root)
    root.protocol("WM_DELETE_WINDOW", app.on_closing)
    root.minsize(400, 650)
    root.mainloop()
