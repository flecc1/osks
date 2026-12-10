# ЛР3. Канальное кодирование. Вариант 2

## 1 Описание выполненной части работы

В составе бригады мной реализованы кодирование данных кадра кодом Хэмминга, проверка и исправление одиночных ошибок в принятых данных, применение эмуляции ошибки перед отправкой кадра и передача кадра через COM-порт.

Для реализации использовался язык программирования Python 3. Среда программирования — **[указать использованную IDE или редактор]**. Для работы с COM-портом использовалась библиотека `pyserial`.

## 1.1 Фрагменты кода программы

Многоточием обозначены неизменившиеся участки кода.

### Вспомогательные функции кода Хэмминга

```python
def is_power_of_two(x):
    return x > 0 and x & (x - 1) == 0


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
```

### Вычисление проверочных битов, кодирование и декодирование

```python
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
```

### Применение эмуляции ошибки, передача и обработка кадра

```python
class SerialApp:
    ...

    def apply_error_emulation(self, frame, bits):
        """ЛР3: если эмуляция разрешена - исказить кадр (с вероятностью
        20 %). Возвращает байты, которые реально уходят в линию."""
        if self.error_emulation.get():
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

    ...

    def write_characters(self, text):
        ...
        try:
            ...
            for frame in build_frames(data, mask):
                wire = self.apply_error_emulation(frame, bits)
                for byte in wire:
                    ...
                ...
            ...
        except (OSError, serial.SerialException, serial.SerialTimeoutException) as error:
            ...

    ...

    def handle_frame(self, frame):
        ...
        else:
            ...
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
```
