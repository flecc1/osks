"""Сценарии защиты ЛР5. Запуск из lab5: python -m unittest -v test_defense."""
import unittest
from unittest.mock import patch, Mock

import test_lr5 as lab
from tcp_lr5 import ACK, FIN, SYN, RTO, Segment, emulate_spd


class Defense(unittest.TestCase):
    def setUp(self):
        self.link = lab.Link()
        self.link.setUp()

    def test_01_first_sender_and_buffer(self):
        """00:00–00:27. Роли определяются первым Enter с любой стороны."""
        for index in (0, 1):
            with self.subTest(client=index):
                link = self.link
                link.setUp()
                client, server = (link.a, link.b) if index == 0 else (link.b, link.a)
                self.assertEqual((client.state, server.state), ("CLOSED", "CLOSED"))
                with patch("tcp_lr5.random.randrange", side_effect=[201, 88]) as rng:
                    client.write(b"HELLO\n")
                    self.assertEqual(client.buffer, b"HELLO\n")
                    self.assertEqual(link.wire[0][0], index)
                    self.assertEqual(link.step(), Segment(201, 0, SYN))
                    self.assertEqual((client.state, server.state), ("SYN_SENT", "SYN_RCVD"))
                    self.assertEqual(rng.call_count, 2)
                    self.assertTrue(all(c.args == (256,) for c in rng.call_args_list))
                    link.drain()
                self.assertEqual(client.outstanding, 6)
                self.assertEqual(link.output[1-index], b"HELLO\n")
                self.assertFalse(link.output[index])

    def test_02_capacity(self):
        """00:15–00:27. Границы кадра, заголовок, стаффинг и очередь СПД."""
        for data in (b"A"*180, b"450501-"*26):
            seg, frame = lab.m.pack_tcp(Segment(9, 40, ACK, data), 8)
            self.assertEqual(lab.decode(frame), seg)
            self.assertEqual(frame.wire[-8:], bytes([9, 40, 16, 0, 0, 0, 0, 0]))
            self.assertLessEqual(len(frame.wire), 200)
            if data.startswith(b"A"):
                self.assertEqual((len(seg.data), len(frame.wire)), (179, 200))
            else:
                self.assertLess(len(seg.data), 179)
        link = self.link
        link.a.spd = True
        with patch("tcp_lr5.random.random", return_value=0.9):
            self.assertEqual(link.a.write(b"x"*600), 179)
            for _ in range(3):
                link.step()
        self.assertEqual(len(link.a.buffer), 179)
        self.assertEqual([len(x[0].data) for x in [link.a.pending, *link.a.batch]], [90, 89])
        self.assertEqual(len(link.wire), 1)

    def test_03_silent_peer_and_retry(self):
        """00:27–00:49. Нет ответа на SYN. Повтор с тем же номером."""
        link = self.link
        link.a.write(b"HELLO\n")
        _, syn = link.wire.popleft()
        link.now = RTO - 0.01
        link.a.tick()
        self.assertFalse(link.wire)
        self.assertEqual(link.a.state, "SYN_SENT")
        self.assertEqual(link.output, [b"", b""])
        link.now = RTO
        link.a.tick()
        self.assertEqual(link.step(), syn)
        link.drain()
        self.assertEqual(link.output, [b"", b"HELLO\n"])
        self.assertEqual(link.a.state, "ESTABLISHED")

    def test_04_numbers_data_fin_reopen(self):
        """00:49–01:36. Полная трасса с точными SN, AN, флагами и данными."""
        link = self.link

        def expect(sender, sn, an, flags, payload=b""):
            self.assertEqual(link.wire[0][0], sender)
            self.assertEqual(link.step(), Segment(sn, an, flags, payload))

        with patch("tcp_lr5.random.randrange", side_effect=[100, 50]):
            link.a.write(b"HELLO\n")
            expect(0, 100, 0, SYN)
            expect(1, 50, 101, SYN | ACK)
            expect(0, 100, 51, ACK)
        expect(0, 101, 51, ACK, b"HELLO\n")
        self.assertFalse(link.wire)
        link.b.write(b"OK\n")
        expect(1, 51, 107, ACK, b"OK\n")
        self.assertFalse(link.wire)
        self.assertEqual(link.count, [6, 0])
        self.assertEqual(link.output, [b"OK\n", b"HELLO\n"])
        link.now += 120
        link.a.tick()
        link.b.tick()
        self.assertEqual((link.a.state, link.b.state), ("ESTABLISHED",)*2)
        self.assertFalse(link.wire)
        link.b.close()
        expect(1, 54, 107, FIN | ACK)
        expect(0, 107, 55, ACK)
        self.assertFalse(link.wire)
        link.a.close()
        expect(0, 107, 55, FIN | ACK)
        expect(1, 55, 108, ACK)
        self.assertEqual((link.a.state, link.b.state), ("TIME_WAIT",)*2)
        link.now += 2*RTO
        link.a.tick()
        link.b.tick()
        self.assertEqual((link.a.state, link.b.state), ("CLOSED",)*2)
        link.b.write(b"again")
        link.drain()
        self.assertEqual(link.output[0], b"OK\nagain")

    def test_04b_close_with_queue_waits_for_peer(self):
        """Снятие TCP при непустой очереди ждёт передачи хода."""
        link = self.link
        link.a.write(b"hello")
        link.drain()
        link.a.write(b"later")
        link.a.close()
        link.now += 60
        link.a.tick()
        self.assertTrue(link.a.closing)
        self.assertEqual(link.a.state, "ESTABLISHED")
        self.assertEqual(link.a.small, b"later")
        self.assertFalse(link.wire)
        link.b.write(b"ok")
        link.drain()
        link.b.close()
        link.drain()
        self.assertEqual(link.output, [b"ok", b"hellolater"])
        self.assertEqual((link.a.state, link.b.state), ("TIME_WAIT",)*2)

    def test_05_swap_and_loss_boundaries(self):
        """01:36–01:52. Независимые пороги 30% и 20%, выбор потерянного."""
        pair = [(Segment(sn, 0, ACK, b"x"), None) for sn in (10, 11)]
        for swap in (0.29999, 0.30):
            for loss in (0.19999, 0.20):
                for i in (0, 1):
                    rng = Mock()
                    rng.random.side_effect = [swap, loss]
                    rng.sample.return_value = [0, 1]
                    rng.randrange.return_value = i
                    expected = pair[::-1] if swap < 0.30 else pair.copy()
                    if loss < 0.20:
                        expected[i] = None
                    self.assertEqual(emulate_spd(pair, self.link.logs.append, rng), expected)

    def test_06_reorder_buffer_and_cumulative_ack(self):
        """01:36–01:45. До заполнения пропуска Output пуст, затем AN=140."""
        link = self.link
        link.a.spd = True
        data = b"A"*90 + b"B"*40
        with patch("tcp_lr5.random.randrange", side_effect=[9, 50]), \
                patch("tcp_lr5.random.random", side_effect=[0.1, 0.8]):
            link.a.write(data)
            for _ in range(3):
                link.step()
        self.assertEqual(link.step().sn, 100)
        self.assertEqual(link.b.received[100].data, data[90:])
        self.assertFalse(link.output[1])
        self.assertEqual(link.step().an, 10)
        self.assertEqual(link.step().sn, 10)
        self.assertFalse(link.b.received)
        self.assertFalse(link.wire)
        link.b.write(b"ok")
        self.assertEqual(link.step().an, 140)
        self.assertEqual(link.output[1], data)
        self.assertEqual(link.count[0], 130)

    def test_07_loss_retry_and_nagle(self):
        """01:45–конец. Потеря, таймер, Нейгл и маятник."""
        link = self.link
        link.a.spd = True
        with patch("tcp_lr5.random.random", return_value=0.1):
            link.a.write(b"first")
            for _ in range(3):
                link.step()
        self.assertFalse(link.wire)
        original = link.a.pending[0]
        link.a.write(b"x")
        link.a.write(b"y")
        self.assertEqual(link.a.small, b"xy")
        link.now = RTO
        link.a.tick()
        self.assertEqual(link.step(), original)
        self.assertFalse(link.wire)
        self.assertEqual(link.output[1], b"first")
        link.a.spd = False
        link.b.write(b"reply")
        link.step()
        self.assertEqual(link.step().data, b"xy")
        link.drain()
        self.assertEqual(link.output, [b"reply", b"firstxy"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
