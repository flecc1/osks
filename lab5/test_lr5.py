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

import random
import main_lr5 as m
from tcp_lr5 import Tcp, Segment, SYN, ACK, FIN, RTO, emulate_spd


def decode(frame, bits=8):
    parser = m.FrameParser()
    raw = None
    for byte in frame.wire:
        assert raw is None
        raw = parser.feed(byte, (1 << bits) - 1)
    assert raw is not None
    return m.unpack_tcp(raw, bits)


class Link(unittest.TestCase):
    def setUp(self):
        random.seed(45)
        self.now = 0
        self.wire = deque()
        self.output = [bytearray(), bytearray()]
        self.logs = []
        self.count = [0, 0]
        self.a, self.b = map(self.station, (0, 1))

    def station(self, i):
        def tx(seg, frame):
            self.assertLessEqual(len(frame.wire), 200)
            self.assertEqual(decode(frame), seg)
            self.wire.append((i, seg))

        def confirmed(n):
            self.count[i] += n

        return Tcp(lambda seg: m.pack_tcp(seg, 8), tx, self.output[i].extend,
                   confirmed, self.logs.append, lambda: self.now)

    def step(self):
        i, seg = self.wire.popleft()
        (self.b if i == 0 else self.a).receive(seg)
        return seg

    def drain(self):
        for _ in range(500):
            if self.wire:
                self.step()
            elif any(t.pending and t.deadline is not None for t in (self.a, self.b)):
                self.now += RTO + 0.1
                self.a.tick()
                self.b.tick()
            else:
                return
        self.fail(self.logs[-10:])

    def test_symbolic_handshake_retry(self):
        with patch("tcp_lr5.random.randrange", side_effect=[73, 118]):
            self.a.write(b"x")
            self.assertEqual(self.step(), Segment(73, 0, SYN))
            reply = self.step()
        self.assertEqual(reply, Segment(118, 74, SYN | ACK))
        self.assertEqual(self.step(), Segment(73, 119, ACK))
        self.assertEqual(self.step(), Segment(74, 119, ACK, b"x"))
        pending = self.a.pending
        self.a.receive(reply)
        self.assertEqual(self.step(), Segment(73, 119, ACK))
        self.assertIs(self.a.pending, pending)
        self.assertEqual(self.output[1], b"x")

    def test_handshake_nagle_close(self):
        with patch("tcp_lr5.random.randrange", side_effect=[255, 40]):
            self.a.write(b'a')
            self.assertEqual(self.step(), Segment(255, 0, SYN))
            self.assertEqual(self.step(), Segment(40, 0, SYN | ACK))
            self.assertEqual(self.step(), Segment(255, 41, ACK))
        self.a.write(b'b')
        self.a.write(b'c')
        self.assertEqual(self.a.small, b"bc")
        self.assertEqual(len(self.wire), 1)
        self.assertEqual(self.step().data, b'a')
        self.assertEqual(self.b.an, 1)
        self.assertFalse(self.wire)
        self.b.write(b"reply")
        self.assertEqual(self.step().an, 1)
        self.assertEqual(self.step().data, b'bc')
        self.drain()
        self.a.close()
        self.assertEqual([self.step().flags for _ in range(4)],
                         [FIN, ACK, FIN, ACK])
        self.now += 3
        self.a.tick()
        self.b.tick()
        self.assertEqual((self.a.state, self.b.state), ("CLOSED", "CLOSED"))

    def test_nagle_full_block(self):
        self.a.mss = 90
        self.a.write(b"a")
        for _ in range(3):
            self.step()
        self.a.write(b"b"*91)
        self.assertEqual(self.a.small, b"b")
        self.assertEqual(len(self.a.buffer), 91)
        self.assertEqual(len(self.wire), 1)
        self.drain()
        for _ in range(2):
            self.b.write(b"reply")
            self.drain()
        self.assertEqual(self.output[1], b"a"+b"b"*91)

    def test_fin_without_ack(self):
        for queued in (False, True):
            self.setUp()
            self.a.write(b"hello")
            self.drain()
            if queued:
                self.a.write(b"next")
            self.b.close()
            self.assertEqual(self.step().flags, FIN)
            self.assertEqual(self.count[0], 0)
            self.assertEqual(self.step().flags, ACK)
            if not queued:
                self.assertEqual(self.step().flags, FIN)
                self.assertEqual(self.step().flags, ACK)
                self.assertFalse(self.wire)
            self.drain()
            self.assertEqual(self.output[1], b"hellonext" if queued else b"hello")
            self.assertEqual(self.count[0], len(self.output[1]))
            self.assertEqual((self.a.state, self.b.state), ("TIME_WAIT",)*2)

    def test_reorder(self):
        self.a.spd = True
        with patch('tcp_lr5.random.random', side_effect=[0.29, 0.21]):
            self.a.write(b'a'*90 + b'b'*40)
            for _ in range(3):
                self.step()
            second = self.step()
            self.assertEqual(second.data, b'b'*40)
            self.assertFalse(self.output[1])
            self.assertEqual(self.step().an, self.a.sn)
            self.step()
            self.assertFalse(self.wire)
            self.b.write(b"reply")
            self.assertEqual(self.step().an, second.end)
        self.assertEqual(self.output[1], b'a'*90 + b'b'*40)
        self.assertEqual(self.count[0], 130)

    def test_timeout_and_duplicate(self):
        self.a.spd = True
        with patch('tcp_lr5.random.random', return_value=0.19):
            self.a.write(b'abc')
            for _ in range(3):
                self.step()
        self.assertFalse(self.wire)
        self.now = 4.999
        self.a.tick()
        self.assertFalse(self.wire)
        self.now = 5.0
        self.a.tick()
        first = self.step()
        self.assertFalse(self.wire)
        self.b.receive(first)  # дубликат
        self.drain()
        self.assertEqual(self.output[1], b'abc')
        self.assertEqual(self.count[0], 3)

    def test_close_after_loss_or_reorder(self):
        for swap in (False, True):
            for loss in (0, 1, None):
                self.setUp()
                self.a.spd = True
                draws = [0.1 if swap else 0.9, 0.1 if loss is not None else 0.9]
                with patch("tcp_lr5.random.random", side_effect=draws), \
                     patch("tcp_lr5.random.randrange", side_effect=[9, 50, loss]):
                    data = b"A"*90 + b"B"*40
                    self.a.write(data)
                    self.drain()
                    if len(self.output[1]) < len(data):
                        self.b.write(b"ok")
                        self.drain()
                    self.a.close()
                    self.drain()
                    self.assertEqual(self.output[1], data)
                    self.assertEqual(self.count[0], len(data))
                    self.assertEqual((self.a.state, self.b.state), ("TIME_WAIT",)*2)

    def test_pendulum(self):
        for early in (True, False):
            self.setUp()
            self.a.write(b"Hello\n")
            if not early:
                self.drain()
            self.a.write(b"How are you?\n")
            self.drain()
            self.now += 60
            self.a.tick()
            self.b.tick()
            self.assertFalse(self.wire)
            self.assertEqual(self.output, [b"", b"Hello\n"])
            self.b.write(b"Hi\n")
            self.drain()
            self.assertEqual(self.output, [b"Hi\n", b"Hello\nHow are you?\n"])

    def test_tx_limit_includes_nagle_and_unacked(self):
        self.assertEqual(self.a.write(b"a"), 1)
        self.drain()
        self.assertEqual(self.a.write(b"b"*177), 177)
        self.assertEqual(self.a.tx_free, 1)
        self.assertEqual(self.a.write(b"cd"), 1)
        self.assertEqual(self.a.write(b"d"), 0)
        self.assertEqual(self.a.buffer + self.a.small, b"a" + b"b"*177 + b"c")
        self.b.write(b"ok")
        self.drain()
        self.assertEqual(self.a.tx_free, 1)

    def test_rx_limit_preserves_expected_number(self):
        self.a.write(b"start")
        self.drain()
        start = self.b.an
        # Искусственная перегрузка вне обычной пары эмулятора.
        for offset in (1, 2, 3):
            self.b.receive(Segment((start+offset)%256, self.b.sn, ACK, b"x"*179))
        self.assertEqual(sum(len(s.data) for s in self.b.received.values()), 179)
        self.assertEqual(self.b.an, start)
        self.assertEqual(self.wire[-1][1].an, start)
        self.assertEqual(self.output[1], b"start")

    def test_many(self):
        for seed in range(30):
            self.setUp()
            random.seed(seed)
            self.a.spd = self.b.spd = True
            msg = b'450501-' * 48 + bytes(range(256)) * 4
            for station, data in ((self.a, msg), (self.b, msg[::-1])):
                # Остаток хранит приложение, как в окне ввода.
                waiting = bytearray(data[station.write(data):])
                def refill(n, tcp=station, tail=waiting, confirm=station.confirmed):
                    confirm(n)
                    del tail[:tcp.enqueue(tail)]
                    self.assertGreaterEqual(tcp.tx_free, 0)
                station.confirmed = refill
            self.drain()
            # Разная длина сегментов требует дополнительных ходов.
            for _ in range(40):
                if len(self.output[0]) >= len(msg) and len(self.output[1]) >= len(msg):
                    break
                if self.b.my_turn and not self.b.buffer:
                    self.b.write(b"+")
                elif self.a.my_turn and not self.a.buffer:
                    self.a.write(b"+")
                else:
                    break
                self.drain()
            self.assertEqual(self.output[0][:len(msg)], msg[::-1], seed)
            self.assertEqual(self.output[1][:len(msg)], msg, seed)
            self.a.close()
            self.drain()
            self.assertEqual(self.count, list(map(len, reversed(self.output))))

    def test_unchanged_sent_skips_redraw(self):
        app = m.SerialApp.__new__(m.SerialApp)
        app.status_text = Mock()
        app.status_text.get.return_value = "Sent: 0 characters"
        app.show_status("Sent: 0 characters")
        app.status_text.delete.assert_not_called()
        app.status_text.insert.assert_not_called()
        app.show_status("Sent: 6 characters")
        app.status_text.insert.assert_called_once_with("1.0", "Sent: 6 characters")

    def test_fields(self):
        for flags, expected in [(SYN, "SYN=1,ACK=0,FIN=0"),
                                (SYN | ACK, "SYN=1,ACK=1,FIN=0"),
                                (ACK, "SYN=0,ACK=1,FIN=0"),
                                (FIN, "SYN=0,ACK=0,FIN=1")]:
            seg = Segment(65, 0, flags)
            self.assertEqual(seg.fields(m.byte_to_symbol), "SN=A,AN=?,SYN=?,ACK=?,FIN=?")
            self.assertEqual(seg.debug_fields(),
                             f"SN=65,AN=0,{expected} Flags={flags} DataLen=0")

    def test_uart(self):
        for bits in range(5, 9):
            seg = Segment(255, 199, ACK, b'450501-' * 30)
            part, frame = m.pack_tcp(seg, bits)
            self.assertLessEqual(len(frame.wire), 200)
            read = decode(frame, bits)
            self.assertEqual((read.sn, read.an), (255, 199))
            self.assertEqual(read.data, bytes(b & ((1 << bits)-1) for b in part.data))

    @unittest.skipUnless(real_ui, "Tk and pyserial required")
    def test_input_refill_on_ack(self):
        root = m.tk.Tk()
        root.withdraw()
        app = m.SerialApp(root)
        self.addCleanup(app.finish_close)
        app.serial_port = Mock(bytesize=8)
        app.serial_port.write.side_effect = len
        app.tcp_button.invoke()
        for line in ("Ю"*179, "ещё"):
            app.input_text.insert("end", line)
            app.send_line(None)
            app.input_text.insert("end", "\n")
        self.assertEqual(app.tcp.tx_free, 0)
        self.assertEqual(len(app.deferred_lines), 2)
        app.tcp.receive(Segment(88, app.tcp.pending[0].end, SYN | ACK))
        app.tcp.receive(Segment(89, app.tcp.pending[0].end, ACK, b"ok"))
        self.assertFalse(app.deferred_lines)
        self.assertEqual(app.tcp.buffer, ("\nещё\n").encode(m.ENCODING))

    @unittest.skipUnless(real_ui, "Tk and pyserial required")
    def test_controls(self):
        root = m.tk.Tk()
        app = m.SerialApp(root)
        self.assertNotIn("CSMA/CD:", app.status_text.get("1.0", "end"))
        self.assertEqual(app.status_text.get("6.0", "6.end"), "Collisions: ")
        app.tcp_button.invoke()
        self.assertTrue(all(b.instate(["disabled"]) for b in app.legacy_buttons))
        app.serial_port = Mock(bytesize=8)
        app.serial_port.write.side_effect = len
        for seg in (Segment(65, 0, SYN), Segment(66, 67, ACK)):
            app.transmit_segment(*app.pack_segment(seg))
        self.assertEqual(app.history.get("1.0", "end-1c"),
                         "SN=A,AN=?,SYN=?,ACK=?,FIN=? SN=B,AN=C,SYN=?,ACK=?,FIN=?")
        app.spd_button.invoke()
        self.assertTrue(app.tcp.spd)
        app.tcp_button.invoke()
        app.tcp_tick()
        self.assertTrue(app.access_emulation.get())
        app.on_closing()


if __name__ == "__main__":
    unittest.main()
