"""Проверка кода Хэмминга и эмуляции ошибок ЛР3 без COM-портов.

Запуск (из папки lab3):  python test_lr3.py
Нужны те же библиотеки, что и для программы (pyserial). В exe не входит -
это отдельный скрипт для самопроверки, а не часть программы.
"""
import itertools
import queue
import random
import sys
import types
from types import SimpleNamespace

try:
    import serial  # noqa: F401
    import tkinter  # noqa: F401
except ImportError:
    # Без tkinter/pyserial подставляем заглушки: окна здесь не нужны.
    tk = types.ModuleType("tkinter")
    st = types.ModuleType("tkinter.scrolledtext")
    st.ScrolledText = type("ScrolledText", (), {})
    tk.scrolledtext = st
    tk.messagebox = types.ModuleType("tkinter.messagebox")
    tk.ttk = types.ModuleType("tkinter.ttk")
    ser = types.ModuleType("serial")
    tools = types.ModuleType("serial.tools")
    tools.list_ports = types.ModuleType("serial.tools.list_ports")
    ser.tools = tools
    sys.modules.update({
        "tkinter": tk, "tkinter.scrolledtext": st,
        "tkinter.messagebox": tk.messagebox, "tkinter.ttk": tk.ttk,
        "serial": ser, "serial.tools": tools,
        "serial.tools.list_ports": tools.list_ports,
    })

import main_lr3 as m  # noqa: E402

failed = 0


def check(name, ok, details=""):
    global failed
    print(("[OK]   " if ok else "[FAIL] ") + name + (f"  ({details})" if details else ""))
    if not ok:
        failed += 1


rnd = random.Random(2026)

# 1. Параметры кода
check("FCS: 11 проверочных битов, 2 байта", m.FCS_BITS == 11 and m.FCS_LEN == 2,
      f"FCS_BITS={m.FCS_BITS}, FCS_LEN={m.FCS_LEN}")
check("Проверочных битов при Data bits 5/6/7/8 = 8/9/10/11",
      [m.check_bits_for(b) for b in (5, 6, 7, 8)] == [8, 9, 10, 11])

# 2. Пример "f\n" - то же, что в отладочном окне программы
fcs = m.hamming_encode(b"f\n", 8)
check("FCS для 'f\\n' = 20 00", fcs == bytes([0x20, 0x00]), fcs.hex(" ").upper())

# 3. Одиночная ошибка в КАЖДОМ бите данных исправляется
for bits in (5, 6, 7, 8):
    mask = (1 << bits) - 1
    total = 0
    good = True
    for _ in range(20):
        n = rnd.randint(1, min(m.MAX_DATA_LEN, mask))
        data = bytes(rnd.randrange(256) & mask for _ in range(n))
        fcs = m.hamming_encode(data, bits)
        for i in range(n):
            for j in range(bits):
                bad = bytearray(data)
                bad[i] ^= 1 << j
                fixed, _msg, ok = m.hamming_decode(bytes(bad), fcs, bits)
                good &= ok and fixed == data
                total += 1
    check(f"Data bits {bits}: одиночная ошибка в данных исправлена", good,
          f"{total} вариантов")

# 4. Ошибка в самом FCS: данные не трогаются
data = b"Hello world\n"
fcs = m.hamming_encode(data, 8)
good = True
for k in range(m.FCS_BITS):
    bits_fcs = m.bytes_to_bits(fcs, 8)
    bits_fcs[k] ^= 1
    fixed, msg, ok = m.hamming_decode(data, m.bits_to_bytes(bits_fcs, 8, 2), 8)
    good &= ok and fixed == data and "FCS" in msg
check("Ошибка в проверочном бите FCS распознана, данные целы", good)

# 5. Двойная ошибка - НЕ гарантируется (у кода Хэмминга d = 3)
detected = miscorrected = 0
for i, j in itertools.combinations(range(len(data) * 8), 2):
    bad = bytearray(data)
    bad[i // 8] ^= 1 << (7 - i % 8)
    bad[j // 8] ^= 1 << (7 - j % 8)
    _fixed, _msg, ok = m.hamming_decode(bytes(bad), fcs, 8)
    if ok:
        miscorrected += 1
    else:
        detected += 1
print(f"[INFO] Двойные ошибки: обнаружено {detected}, "
      f"ошибочно 'исправлено' {miscorrected} - так и должно быть: код "
      "Хэмминга гарантированно исправляет только одну ошибку")

# 6. Полный путь: кадры -> стаффинг -> ошибка -> приём -> исправление
m.ERROR_PROBABILITY = 1.0  # ошибка в КАЖДОМ кадре
good = True
errors = 0
for bits in (5, 6, 7, 8):
    mask = (1 << bits) - 1
    for _ in range(100):
        # Текст из кусков, в т.ч. целый флаг, его начало и "почти флаг"
        # (одна ошибка превращает ',' в '-' и даёт ложный флаг).
        chunks = [b"abc", b"XYZ ", b"0123", b"450501-2", b"450501-",
                  b"450501,2", b"4505", b"\n"]
        data = b"".join(rnd.choice(chunks) for _ in range(rnd.randint(1, 80)))
        got = bytearray()
        events = queue.Queue()
        app = SimpleNamespace(received_events=events,
                              serial_port=SimpleNamespace(bytesize=bits),
                              deliver_data=got.extend)
        parser = m.FrameParser()
        for frame in m.build_frames(data, mask):
            good &= len(frame.wire) <= m.MAX_FRAME_LEN
            wire, _shown, error = m.emulate_error(frame, bits)
            errors += error is not None
            for byte in wire:
                done = parser.feed(byte, mask)
                if done is not None:
                    m.SerialApp.handle_frame(app, done)
        bad_events = [e for e in events.queue if e[0] != "debug"]
        good &= bytes(got) == bytes(b & mask for b in data) and not bad_events
check("Кадры с ошибкой в каждом кадре приняты без искажений", good,
      f"внесено ошибок: {errors}")

# 6а. Байты стаффинга не искажаются: текст с флагом внутри, 2000 попыток
m.ERROR_PROBABILITY = 1.0
frame = m.build_frames(b"ab450501-2cd\n", 255)[0]
protected = {frame.data_wire_pos[j] for j in frame.data_stuffed}
stuff_pos = {i for i, b in enumerate(frame.wire) if b == m.STUFF_BYTE}
good = len(frame.data_stuffed) == 7
for _ in range(2000):
    wire, _shown, _e = m.emulate_error(frame, 8)
    changed = {i for i in range(len(wire)) if wire[i] != frame.wire[i]}
    good &= len(changed) == 1 and not (changed & (protected | stuff_pos))
check("Байты '450501-' перед стаффингом и байт 0x1B не искажаются", good)

# 7. Вероятность ошибки ~20 %
m.ERROR_PROBABILITY = 0.20
frame = m.build_frames(b"x" * 50, 255)[0]
hits = sum(m.emulate_error(frame, 8)[2] is not None for _ in range(20000))
check("Вероятность ошибки около 20 %", 0.18 < hits / 20000 < 0.22,
      f"{hits / 200:.1f} %")

print()
print("ВСЁ В ПОРЯДКЕ" if not failed else f"ОШИБОК: {failed}")
