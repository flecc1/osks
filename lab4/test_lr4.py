"""Проверки ЛР4 с виртуальным временем. На Windows также проверяется Tk + loop://."""
import queue
import unittest
from collections import deque
from unittest.mock import Mock, patch

import sys
import types
from types import SimpleNamespace

try:
    import serial  # noqa: F401
    import tkinter  # noqa: F401
    real_ui = True
except ImportError:
    real_ui = False
    # Без tkinter/pyserial подставляем заглушки: окна здесь не нужны.
    tk = types.ModuleType("tkinter")
    st = types.ModuleType("tkinter.scrolledtext")
    st.ScrolledText = type("ScrolledText", (), {})
    tk.scrolledtext = st
    tk.messagebox = types.ModuleType("tkinter.messagebox")
    tk.ttk = types.ModuleType("tkinter.ttk")
    ser = types.ModuleType("serial")
    ser.SerialException = OSError
    ser.SerialTimeoutException = TimeoutError
    tools = types.ModuleType("serial.tools")
    tools.list_ports = types.ModuleType("serial.tools.list_ports")
    ser.tools = tools
    sys.modules.update({
        "tkinter": tk, "tkinter.scrolledtext": st,
        "tkinter.messagebox": tk.messagebox, "tkinter.ttk": tk.ttk,
        "serial": ser, "serial.tools": tools,
        "serial.tools.list_ports": tools.list_ports,
    })


import main_lr4 as m


class AccessTests(unittest.TestCase):
    def setUp(self):
        app = self.app = m.SerialApp.__new__(m.SerialApp)
        app.running = True
        app.transmitting = False
        app.chars_sent = 0
        app.send_queue = queue.Queue()
        app.received_events = queue.Queue()
        app.serial_port = Mock(is_open=True, bytesize=8)
        app.serial_port.write.side_effect = len
        app.access_emulation = Mock()
        app.access_emulation.get.return_value = True
        app.error_emulation = Mock()
        app.error_emulation.get.return_value = False
        app.status_text = Mock()
        app.show_frame_status = Mock()
        app.show_error_status = Mock()
        app.update_debug = Mock()
        self.steps = deque()
        app.schedule_transmission = lambda ms, fn: self.steps.append((ms, fn))

    def drain(self):
        times = []
        while self.steps:
            delay, callback = self.steps.popleft()
            times.append(delay)
            self.assertLess(len(times), 5000)
            callback()
        return times

    def wire(self):
        return b''.join(call.args[0] for call in self.app.serial_port.write.call_args_list)

    def receive(self, wire, bits=8):
        receiver = m.FrameParser()
        self.app.serial_port.bytesize = bits
        got = bytearray()
        self.app.deliver_data = got.extend
        for byte in wire:
            frame = receiver.feed(byte, (1 << bits) - 1)
            if frame is not None:
                self.app.handle_frame(frame)
        return bytes(got)

    def test_busy_retry_and_queue(self):
        app = self.app
        app.write_characters('A')
        app.write_characters('B')
        draws = [0.19, 0.20, 0.29, 0.8, 0.1] + [0.3] * 100
        with patch.object(m.random, 'random', side_effect=draws), \
                patch.object(m.random, 'randrange', side_effect=[1, 3]) as slots:
            times = self.drain()
        self.assertEqual(times[:6], [0, 210, 200, 210, 200, 630])
        self.assertEqual([c.args[0] for c in slots.call_args_list], [2, 4])
        self.assertTrue(self.wire().startswith(b'44' + m.FLAG))
        self.assertEqual(self.receive(self.wire()), b'AB')
        self.assertEqual(app.chars_sent, 2)
        self.assertFalse(any("CSMA/CD:" in c.args[1] for c in app.status_text.insert.call_args_list))
        self.assertEqual(sum(c.args == ('6.end', '* ') for c in app.status_text.insert.call_args_list), 2)

    def test_limit_and_recovery(self):
        self.app.write_characters('X')
        self.app.access_emulation.get.return_value = False
        self.app.write_characters('Y')
        with patch.object(m.random, 'random', side_effect=[0.8, 0.1] * 16), \
                patch.object(m.random, 'randrange', return_value=0) as slots:
            self.drain()
        self.assertEqual(slots.call_count, 15)
        self.assertEqual(slots.call_args.args, (1024,))
        self.assertTrue(self.wire().startswith(b'4' * 16 + m.FLAG))
        self.assertEqual(self.receive(self.wire()), b'Y')


    def test_serial_reader_split_attempts(self):
        app = self.app
        app.write_characters('A\x01B')
        with patch.object(m.random, 'random', side_effect=[0.9, 0.1] + [0.9] * 60), \
                patch.object(m.random, 'randrange', return_value=0):
            self.drain()
        port = app.serial_port
        port.in_waiting = 0
        chunks = deque([self.wire()[:2], b'', self.wire()[2:5], b''])
        chunks.extend(bytes([x]) for x in self.wire()[5:])

        def read(size):
            if not chunks:
                port.is_open = False
                return b''
            return chunks.popleft()

        port.read.side_effect = read
        app.read_serial(port)
        events = list(app.received_events.queue)
        self.assertEqual(''.join(v for t, v in events if t == 'data'), 'A\x01B')
        self.assertEqual(sum(v.startswith("RX 0x34 ") for _, v in events), 2)

    def test_write_before_window_and_repeated_letters(self):
        self.app.write_characters('ABBBC\n')
        # 11 байтов заголовка и A успешны, затем две коллизии на B.
        draws = [0.9, 0.9] * 12 + [0.9, 0.1] * 2 + [0.9, 0.9] * 20
        with patch.object(m.random, 'random', side_effect=draws) as draw, \
                patch.object(m.random, 'randrange', return_value=0):
            self.steps.popleft()[1]()
            self.assertEqual(self.wire(), b'4')
            self.assertEqual(draw.call_count, 1)  # пока только прослушивание
            self.assertEqual(self.steps[0][0], 200)
            self.drain()
        self.assertIn(b'ABBBBBC', self.wire())
        self.assertEqual(self.receive(self.wire()), b'ABBBBBC\n')

    def test_single_data_retry(self):
        frame = m.build_frame(b'HELLO\n', 255)
        wire = frame.wire.replace(b'HELLO', b'HEELLO')
        self.assertEqual(self.receive(wire), b'HEELLO\n')

    def test_control_values_and_multiple_frames(self):
        self.app.access_emulation.get.return_value = False
        for bits in range(5, 9):
            self.app.serial_port.write.reset_mock()
            self.app.serial_port.bytesize = bits
            data = bytes(range(128)) * 2 + b'450501-2'
            self.app.write_characters(data.decode('ascii'))
            self.assertEqual(set(self.drain()), {0})
            mask = (1 << bits) - 1
            self.assertEqual(self.wire(), b''.join(f.wire for f in m.build_frames(data, mask)))
            self.assertEqual(self.receive(self.wire(), bits), bytes(x & mask for x in data))

    def test_collision_inside_flag_then_recovery(self):
        self.app.write_characters('ABC\n')
        self.app.write_characters('OK\n')
        with patch.object(m.random, 'random', side_effect=[0.9, 0.9, 0.9, 0.1] + [0.9] * 120), \
                patch.object(m.random, 'randrange', return_value=0):
            self.drain()
        self.assertTrue(self.wire().startswith(b'4550501-2'))
        self.assertEqual(self.receive(self.wire()), b'OK\n')

    def test_failed_write_stops_frame(self):
        self.app.serial_port.write.side_effect = [0]
        self.app.access_emulation.get.return_value = False
        self.app.write_characters('X')
        self.drain()
        self.assertEqual(self.app.tx_byte_index, 0)
        self.assertFalse(self.app.transmitting)

    def test_truncated_frame(self):
        for bits in range(5, 9):
            mask = (1 << bits) - 1
            self.app.serial_port.bytesize = bits
            old = m.build_frames(b'abc450501-2def', mask)[0].wire
            new = m.build_frames(b'OK', mask)[0].wire
            for cut in range(len(old)):
                parser = m.FrameParser()
                got = bytearray()
                self.app.deliver_data = got.extend
                for byte in old[:cut] + new:
                    frame = parser.feed(byte, mask)
                    if frame is not None:
                        self.app.handle_frame(frame)
                self.assertEqual(got, bytes(b & mask for b in b'OK'), (bits, cut))

    @unittest.skipUnless(real_ui and sys.platform == 'win32', 'Windows Tk + pyserial')
    def test_window_and_serial(self):
        root = m.tk.Tk()
        app = m.SerialApp(root)
        self.addCleanup(app.on_closing)
        self.assertNotIn("CSMA/CD:", app.status_text.get("1.0", "end"))
        self.assertEqual(app.status_text.get("6.0", "6.end"), "Collisions: ")
        app.serial_port = m.serial.serial_for_url('loop://', timeout=0.1)
        app.access_emulation.set(False)
        app.write_characters('Привет 450501-2\n')
        root.update()
        parser = m.FrameParser()
        for byte in app.serial_port.read(app.serial_port.in_waiting):
            frame = parser.feed(byte, 255)
            if frame is not None:
                app.handle_frame(frame)
        app.process_received_events()
        self.assertEqual(app.output_text.get('1.0', 'end-1c'), 'Привет 450501-2\n')


if __name__ == '__main__':
    unittest.main(verbosity=2)
