"""Regression checks for wheel settings on the existing control connection."""
import socket
import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "apps/CloudCompanion-OneCloud_audio"))
from cloudcar_web import Car
from protocol import FrameBuffer, motion, speed


class WheelTrimTests(unittest.TestCase):
    def test_neutral_settings_ack_and_no_motion_replay(self):
        car = Car("127.0.0.1", 1)
        owner = ("device", "page")
        car.awake.set()
        left, right = socket.socketpair()
        frames = FrameBuffer(incoming=False)
        right.settimeout(2)
        worker = threading.Thread(target=car.stream, args=(left,))
        worker.start()

        def receive():
            while True:
                packets = frames.feed(right.recv(4096))
                if packets:
                    return packets

        try:
            self.assertEqual(receive()[0], motion("stop"))
            right.sendall(bytes.fromhex("01559207013C01003B"))
            until = time.monotonic() + 2
            while not car.status(owner)["ready"] and time.monotonic() < until:
                time.sleep(.01)
            self.assertIsNone(car.command(owner, car.epoch, 1, "start", "forward"))
            self.assertIsNone(car.command(owner, car.epoch, 2, "wheel_trim", {"left": 70, "right": 68}))
            seen = []
            while speed(70, 68) not in seen:
                seen.extend(receive())
            self.assertIn(motion("stop"), seen)
            self.assertTrue(car.status(owner)["wheel_trim"]["pending"])
            self.assertEqual(car.command(owner, car.epoch, 3, "start", "forward"), "busy")
            right.sendall(bytes.fromhex("015592070301010000"))
            until = time.monotonic() + 2
            while car.status(owner)["wheel_trim"]["pending"] and time.monotonic() < until:
                time.sleep(.01)
            state = car.status(owner)["wheel_trim"]
            self.assertEqual(state["result"], "success")
            self.assertEqual(state["confirmed"], {"left": 70, "right": 68})
            self.assertEqual(car.value("drive"), "stop")
            self.assertIsNone(car.command(owner, car.epoch, 4, "wheel_trim", {"left": 68, "right": 70}))
            seen = []
            while speed(68, 70) not in seen:
                seen.extend(receive())
            right.sendall(bytes.fromhex("015592070301000000"))
            until = time.monotonic() + 2
            while car.status(owner)["wheel_trim"]["pending"] and time.monotonic() < until:
                time.sleep(.01)
            self.assertEqual(car.status(owner)["wheel_trim"]["result"], "rejected")
            self.assertIsNone(car.status(owner)["wheel_trim"]["confirmed"])
        finally:
            car.closed.set()
            worker.join(2)
            left.close()
            right.close()

    def test_cancel_timeout_disconnect_and_exclusion(self):
        car = Car("127.0.0.1", 1)
        car.ready = True
        owner = ("device", "page")
        other = ("other", "page")
        self.assertIsNone(car.command(other, car.epoch, 1, "start", "forward"))
        self.assertEqual(car.command(owner, car.epoch, 1, "wheel_trim", {"left": 60, "right": 60}), "busy")
        car.command(owner, car.epoch, 2, "stop", None)
        for result in ("cancelled", "timeout", "disconnected"):
            car.ready = True
            self.assertIsNone(car.command(owner, car.epoch, 3, "wheel_trim", {"left": 60, "right": 60}))
            if result == "cancelled":
                car.release_client(owner)
            elif result == "timeout":
                car.expire(time.monotonic() + 11)
            else:
                car.disconnect()
            self.assertEqual(car.status(owner)["wheel_trim"]["result"], result)
            self.assertIsNone(car.trim)
            self.assertEqual(car.value("drive"), "stop")
            if result != "disconnected":
                self.assertFalse(car.ready)
                self.assertTrue(car.trim_reconnect)
            car.disconnect()


if __name__ == "__main__":
    unittest.main()
