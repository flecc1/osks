"""Два процесса Tk и два последовательных порта через socat. Физические порты не используются."""
import multiprocessing
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch


def station(port, pipe):
    import main_lr5 as m
    root = m.tk.Tk()
    root.withdraw()
    app = m.SerialApp(root)
    root.protocol("WM_DELETE_WINDOW", app.on_closing)
    app.port_combobox["values"] = [port]
    app.port_combobox.current(0)
    app.select_port()
    app.connect_button.invoke()

    def action():
        if pipe.poll():
            op, value = pipe.recv()
            if op == "tcp":
                app.tcp_button.invoke()
            elif op == "spd":
                app.spd_button.invoke()
            elif op == "send":
                app.input_text.insert("end", value)
                app.send_line(None)
                app.input_text.insert("end", "\n")
            elif op == "close":
                app.on_closing()
                if not app.running:
                    return
            elif op == "stop":
                app.finish_close()
                return
            elif op == "history":
                pipe.send(app.history.get("1.0", "end-1c"))
            elif op == "status":
                pipe.send((app.tcp.state, app.output_text.get("1.0", "end-1c"),
                           app.debug_text.get("1.0", "end"), app.chars_sent))
        root.after(10, action)

    # В этой проверке первое событие СПД — перестановка без потери,
    # затем потеря короткого сообщения. В программе генератор не меняется.
    with patch("tcp_lr5.random.random", side_effect=[0.1, 0.9, 0.1]):
        pipe.send(app.serial_port.is_open)
        root.after(10, action)
        root.mainloop()


@unittest.skipUnless(shutil.which("socat"), "Нужны socat, Tk, pyserial и графический сеанс")
class Stations(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ports = [str(Path(tmp.name) / side) for side in "AB"]
        bridge = subprocess.Popen(["socat", *["pty,raw,echo=0,link="+p for p in ports]])
        self.addCleanup(bridge.wait, 5)
        self.addCleanup(bridge.terminate)
        deadline = time.monotonic() + 5
        while not all(Path(p).exists() for p in ports):
            self.assertLess(time.monotonic(), deadline, "Не созданы виртуальные порты")
            time.sleep(0.02)
        ctx = multiprocessing.get_context("spawn")
        self.peers = []
        for port in ports:
            pipe, child = ctx.Pipe()
            proc = ctx.Process(target=station, args=(port, child))
            proc.start()
            child.close()
            self.addCleanup(self.stop, proc, pipe)
            self.peers.append((proc, pipe))
            self.assertTrue(pipe.poll(10) and pipe.recv(), "Порт не открылся")

    @staticmethod
    def stop(proc, pipe):
        if proc.is_alive():
            try:
                pipe.send(("stop", None))
            except OSError:
                pass
            proc.join(2)
            if proc.is_alive():
                proc.terminate()
                proc.join(2)
        pipe.close()

    def command(self, i, op, text=None):
        self.peers[i][1].send((op, text))

    def wait_for(self, i, predicate):
        pipe = self.peers[i][1]
        deadline = time.monotonic() + 6
        while True:
            self.command(i, "status")
            self.assertTrue(pipe.poll(3), "Нет ответа от окна")
            state, out, debug, sent = pipe.recv()
            if predicate(state, out, debug, sent):
                return state, out, debug, sent
            self.assertLess(time.monotonic(), deadline, (state, out, debug[-600:], sent))
            time.sleep(0.04)

    def test_close_history(self):
        def history(i):
            self.command(i, "history")
            pipe = self.peers[i][1]
            self.assertTrue(pipe.poll(5))
            return pipe.recv()

        for i in (0, 1):
            self.command(i, "tcp")
        self.command(0, "send", "Hello")
        self.wait_for(1, lambda s,o,d,n: o == "Hello\n")
        before = [history(i) for i in (0, 1)]
        self.command(0, "tcp")
        for i, state in enumerate(("FIN_WAIT_2", "CLOSE_WAIT")):
            self.wait_for(i, lambda s,o,d,n: s == state)
            self.assertEqual(history(i)[len(before[i]):].count("SN="), 1)
        self.command(1, "tcp")
        for i in (0, 1):
            _, _, debug, _ = self.wait_for(i, lambda s,o,d,n: s == "CLOSED")
            entries = history(i)[len(before[i]):]
            self.assertEqual(entries.count(" SN="), 2)
            self.assertNotIn("[", entries)
            self.assertNotIn("\n", entries)
            tx = [line for line in debug.splitlines() if line.startswith("TX ")][-2:]
            self.assertEqual([int(line.split("Flags=")[1].split()[0]) for line in tx],
                             [16, 17] if i else [17, 16])

    def test_ack_and_payload_turn(self):
        """кс51 и кс52. До первого Enter TCP включён на обеих станциях."""
        for i in (0, 1):
            self.command(i, "tcp")
            self.wait_for(i, lambda s,o,d,n: s == "CLOSED" and "TX SN=" not in d)
        self.command(0, "send", "Привет")
        self.wait_for(0, lambda s,o,d,n: s == "ESTABLISHED" and n == 0 and not o)
        _, _, debug, _ = self.wait_for(1, lambda s,o,d,n: o == "Привет\n" and n == 0)
        tx = [line for line in debug.splitlines() if line.startswith("TX SN=")]
        self.assertEqual(len(tx), 1)
        self.assertIn("SYN=1,ACK=1,FIN=0 Flags=18 DataLen=0", tx[0])
        self.command(0, "send", "Как дела?")
        time.sleep(5.3)
        self.wait_for(1, lambda s,o,d,n: o == "Привет\n")
        self.command(1, "send", "OK")
        _, _, debug, _ = self.wait_for(0, lambda s,o,d,n: n == 7 and o == "OK\n")
        trace = [line for line in debug.splitlines() if line.startswith(("TX SN=", "RX SN="))]
        self.assertEqual(len(trace), 6, trace)
        self.assertTrue(trace[4].startswith("RX SN="))
        self.assertIn("Flags=16 DataLen=3", trace[4])
        self.assertTrue(trace[5].startswith("TX SN="))
        self.assertIn("Flags=16 DataLen=10", trace[5])
        self.wait_for(1, lambda s,o,d,n: o == "Привет\nКак дела?\n" and n == 3)

    def test_disabled_then_enable_close_window(self):
        """Сервер без TCP, повтор SYN, маятник и закрытие окна сервера."""
        self.command(0, "tcp")
        self.command(0, "send", "Привет")
        self.wait_for(0, lambda s,o,d,n: s == "SYN_SENT" and "Timeout: retry" in d)
        self.wait_for(1, lambda s,o,d,n: s == "CLOSED" and not o)
        self.command(1, "tcp")
        self.wait_for(0, lambda s,o,d,n: s == "ESTABLISHED" and n == 0)
        self.command(0, "send", "Как дела?")
        time.sleep(1.2)
        self.wait_for(1, lambda s,o,d,n: o == "Привет\n" and n == 0)
        self.command(1, "send", "OK")
        self.wait_for(1, lambda s,o,d,n: o == "Привет\nКак дела?\n")
        self.wait_for(0, lambda s,o,d,n: o == "OK\n" and n == 7)
        self.command(1, "close")
        self.wait_for(0, lambda s,o,d,n: s == "CLOSE_WAIT")
        self.command(0, "tcp")
        self.wait_for(0, lambda s,o,d,n: s == "CLOSED" and d.count("Flags=17 ") == 2)
        server = self.peers[1][0]
        server.join(4)
        self.assertEqual(server.exitcode, 0)
        self.assertTrue(self.peers[0][0].is_alive())

    def test_peer_crash_without_fin(self):
        """Аварийный выход тестового сервера без FIN не закрывает клиента."""
        for i in (0, 1):
            self.command(i, "tcp")
        self.command(0, "send", "A")
        self.wait_for(1, lambda s,o,d,n: o == "A\n")
        server = self.peers[1][0]
        server.terminate()
        server.join(3)
        self.assertFalse(server.is_alive())
        time.sleep(2.2)
        self.wait_for(0, lambda s,o,d,n: s == "ESTABLISHED" and "Flags=17 " not in d)

    def test_input_overflow(self):
        """Больше двух буферов, ещё две строки и Enter на точной границе."""
        for i in (0, 1):
            self.command(i, "tcp")
        lines = ["Я"*1432, "вторая", "третья"]
        expected = "".join(line + "\n" for line in lines)
        for line in lines:
            self.command(0, "send", line)
        for end in range(179, len(expected), 179):
            self.wait_for(1, lambda s,o,d,n: o == expected[:end])
            self.command(1, "send", "OK")
        self.wait_for(1, lambda s,o,d,n: o == expected)
        self.command(1, "tcp")
        self.wait_for(0, lambda s,o,d,n: s == "CLOSE_WAIT")
        self.command(0, "tcp")
        self.wait_for(0, lambda s,o,d,n: s == "CLOSED" and n == len(expected))

    def test_spd_and_switch_off(self):
        """Перестановка, потеря, повтор, отключение TCP без выхода из программы."""
        for i in (0, 1):
            self.command(i, "tcp")
        self.command(0, "spd")
        msg = "A"*90 + "B"*39
        self.command(0, "send", msg)
        self.wait_for(1, lambda s,o,d,n: o == msg+"\n" and "RX buffered" in d)
        self.wait_for(0, lambda s,o,d,n: "SPD swap" in d and n == 0)
        self.command(1, "send", "OK")
        self.wait_for(0, lambda s,o,d,n: o == "OK\n")
        self.command(0, "send", "test")
        self.wait_for(0, lambda s,o,d,n: "SPD loss" in d and "Timeout: retry" in d and n == 130)
        self.wait_for(1, lambda s,o,d,n: o == msg+"\ntest\n")
        self.command(0, "tcp")
        self.wait_for(1, lambda s,o,d,n: s == "CLOSE_WAIT")
        self.command(1, "tcp")
        for i in (0, 1):
            self.wait_for(i, lambda s,o,d,n: s == "CLOSED" and d.count("Flags=17 ") == 2)
            self.assertTrue(self.peers[i][0].is_alive())


if __name__ == "__main__":
    unittest.main(verbosity=2)
