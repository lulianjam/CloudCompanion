"""Offline vectors and a loopback mock. Does not contact the car."""
import contextlib
import io
import socket
import threading
import unittest

from cloudcar import main
from protocol import FrameBuffer, decode, motion, speed

BATTERY = bytes.fromhex("01 55 92 07 01 50 00 00 00")
SPEED_ACK = bytes.fromhex("01 55 92 07 03 01 01 00 00")


class ProtocolTests(unittest.TestCase):
    def test_vectors(self):
        vectors = {
            "stop": "01 55 92 09 01 00 00 00 00 00 08",
            "forward": "01 55 92 09 01 01 00 01 00 00 08",
            "reverse": "01 55 92 09 01 02 00 02 00 00 08",
            "left": "01 55 92 09 01 02 00 01 00 00 0B",
            "right": "01 55 92 09 01 01 00 02 00 00 0B",
        }
        for direction, expected in vectors.items():
            self.assertEqual(motion(direction), bytes.fromhex(expected))
        self.assertEqual(speed(60, 80), bytes.fromhex("01 55 92 09 03 3C 50 1E 28 01 51"))
        self.assertEqual(decode(speed(61, 81))["right_half"], 40)
        with self.assertRaises(ValueError):
            speed(-1, 101)

    def test_stream_framing(self):
        tx = FrameBuffer(incoming=False)
        broken = motion("left")[:-1] + b"\x00"
        self.assertEqual(tx.feed(b"HTTP noise" + broken + b"\x01\x55"), [])
        self.assertEqual(tx.feed(motion("right")[2:] + motion("stop")),
                         [motion("right"), motion("stop")])
        rx = FrameBuffer(incoming=True)
        self.assertEqual(rx.feed(BATTERY[:5]), [])
        self.assertEqual([decode(frame)["kind"] for frame in rx.feed(BATTERY[5:] + SPEED_ACK)],
                         ["battery", "speed_ack"])

    def simulate(self, cli, status=BATTERY, ack=SPEED_ACK):
        received = []
        errors = []
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            listener.settimeout(4)

            def serve():
                try:
                    peer, _ = listener.accept()
                    with peer:
                        peer.settimeout(4)
                        reader = FrameBuffer(incoming=False)
                        while chunk := peer.recv(2048):
                            for frame in reader.feed(chunk):
                                received.append(frame)
                                reply = ack if frame[4] == 3 else status if frame == motion("stop") else None
                                if reply is not None:
                                    peer.sendall(reply[:4])
                                    peer.sendall(reply[4:])
                except OSError as error:
                    errors.append(error)

            worker = threading.Thread(target=serve)
            worker.start()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                result = main([cli[0], "127.0.0.1", "--port", str(listener.getsockname()[1]), *cli[1:]])
            worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertFalse(errors, errors)
        return result, received

    def test_probe_and_stop(self):
        for command in ("probe", "stop"):
            result, received = self.simulate([command])
            self.assertEqual(result, 0)
            self.assertEqual(received, [motion("stop")])

    def test_drive_sends_final_stop(self):
        result, received = self.simulate(["drive", "forward", "--seconds", "0.2"])
        self.assertEqual(result, 0)
        self.assertEqual(received[0], motion("stop"))
        self.assertEqual(received[1:-3], [motion("forward")])
        self.assertEqual(received[-3:], [motion("stop")] * 3)

    def test_speed_success_and_rejection(self):
        for ack, expected in ((SPEED_ACK, 0), (SPEED_ACK[:6] + bytes(3), 1)):
            result, received = self.simulate(["speed", "60", "80"], ack=ack)
            self.assertEqual(result, expected)
            self.assertEqual(received, [motion("stop"), speed(60, 80)])

    def test_drive_requires_binary_status(self):
        result, received = self.simulate(["drive", "left"], status=b"HTTP/1.1 400 Bad Request\r\n\r\n")
        self.assertEqual(result, 1)
        self.assertTrue(received)
        self.assertTrue(all(frame == motion("stop") for frame in received))


if __name__ == "__main__":
    unittest.main()
