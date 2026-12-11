#!/usr/bin/env python3
"""CloudCompanion local remote. Requires Python 3.9+."""
import argparse
from collections import OrderedDict
from functools import partial
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
from pathlib import Path
import re
import shutil
import signal
import socket
import threading
import time
from urllib.parse import urlsplit

from camera import DIAGNOSTICS, WHEP, camera_from_args
from pairing import DEFAULT_DB, HOST, SESSION_SECONDS, Pairing
from viewers import Viewers
from protocol import FrameBuffer, PERIOD, decode, motion, speed
from version import __version__
from wifi_setup import WifiSetup

LEASE = 0.45
SOCKET_STEP = 0.05
STALE_STATUS = 3.0
CLIENT = re.compile(r"[a-f0-9]{32}")
SECURE_COOKIE = "__Host-cloudcar_session"
LAN_COOKIE = "cloudcar_session"
FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/remote.js": ("remote.js", "text/javascript; charset=utf-8"),
    "/video.js": ("video.js", "text/javascript; charset=utf-8"),
    "/wifi-setup": ("wifi-setup.html", "text/html; charset=utf-8"),
    "/wifi-setup.js": ("wifi-setup.js", "text/javascript; charset=utf-8"),
    "/app.webmanifest": ("app.webmanifest", "application/manifest+json"),
    "/app-icon-180.png": ("app-icon-180.png", "image/png"),
    "/app-icon-192.png": ("app-icon-192.png", "image/png"),
    "/app-icon-512.png": ("app-icon-512.png", "image/png"),
}
STATIC = Path(__file__).resolve().parent / "static"
CAMERA = {"up": 1, "down": 2}
NEUTRAL = {"drive": "stop", "camera": 0}
DRIVE_DIRECTIONS = ("forward", "reverse", "left", "right")
PRESS_ACTIONS = ("start", "hold", "release")
ACTIONS = PRESS_ACTIONS + ("camera_start", "camera_hold", "camera_release", "light", "stop", "wheel_trim")


class Car:
    def __init__(self, host, port):
        self.address = (host, port)
        self.lock = threading.Lock()
        self.closed = threading.Event()
        self.awake = threading.Event()
        self.ready = False
        self.epoch = 0
        self.pressed = {}
        self.neutral_pending = set()
        self.light = False
        self.light_revision = 0
        self.sequences = OrderedDict()
        self.battery = self.charging = None
        self.received_at = 0
        self.trim = None
        self.trim_sent = False
        self.trim_result = "unknown"
        self.trim_reconnect = False
        self.wheels = None
        self.thread = threading.Thread(target=self.run, name="car-tcp", daemon=True)

    def reset_press(self, channel):
        if self.pressed.pop(channel, None) is not None:
            self.neutral_pending.add(channel)

    def clear_motion(self):
        self.neutral_pending.update(NEUTRAL)
        self.pressed.clear()

    def release_client(self, client):
        with self.lock:
            if self.trim and self.trim[0] == client:
                self.finish_trim("cancelled")
            for channel, (owner, _, _) in tuple(self.pressed.items()):
                if owner == client:
                    self.reset_press(channel)

    def disconnect(self):
        with self.lock:
            if self.trim:
                self.finish_trim("disconnected")
            self.trim_reconnect = False
            self.wheels = None
            self.ready = False
            self.epoch += 1
            self.sequences.clear()
            self.clear_motion()
            self.battery = self.charging = None

    def expire(self, now):
        if self.trim and now >= self.trim[3]:
            self.finish_trim("timeout")
        for channel, (_, _, until) in tuple(self.pressed.items()):
            if now >= until:
                self.reset_press(channel)

    def busy_for(self, client):
        return bool(self.trim) or any(owner != client for owner, _, _ in self.pressed.values())

    def finish_trim(self, result):
        if result == "success":
            self.wheels = {"left": self.trim[1], "right": self.trim[2]}
        self.trim = None
        self.trim_sent = False
        self.trim_result = result
        if result in ("cancelled", "timeout"):
            # Drain any delayed acknowledgement by retiring this TCP connection.
            self.trim_reconnect = True
            self.ready = False
            self.epoch += 1
            self.sequences.clear()
        self.clear_motion()

    def status(self, client):
        with self.lock:
            now = time.monotonic()
            self.expire(now)
            stale = now - self.received_at > STALE_STATUS
            return {
                "version": __version__,
                "wheel_trim": {"pending": self.trim is not None, "result": self.trim_result,
                               "confirmed": self.wheels},
                "ready": self.ready,
                "epoch": self.epoch,
                "busy": self.busy_for(client),
                "battery": None if stale else self.battery,
                "charging": None if stale else self.charging,
                "light": self.light,
                "light_revision": self.light_revision,
                "car": f"{self.address[0]}:{self.address[1]}",
            }

    def command(self, client, epoch, sequence, action, direction):
        now = time.monotonic()
        with self.lock:
            self.expire(now)
            # A paired tab can stop both motors even with an outdated epoch.
            if action == "stop":
                if self.trim:
                    self.finish_trim("cancelled")
                self.clear_motion()
                self.epoch += 1
                self.sequences.clear()
                return None
            if not self.ready or self.closed.is_set() or epoch != self.epoch:
                return "connection_changed"
            channel, command = ("light", action) if action == "light" else (
                ("camera", action[7:]) if action.startswith("camera_") else ("drive", action))
            key = (client, channel)
            if sequence <= self.sequences.get(key, -1):
                return "stale_command"
            if len(self.sequences) >= 384 and key not in self.sequences:
                self.clear_motion()
                self.epoch += 1
                self.sequences.clear()
                return "connection_changed"
            self.sequences[key] = sequence
            if action == "wheel_trim":
                if self.busy_for(client):
                    return "busy"
                self.clear_motion()
                self.epoch += 1
                self.sequences.clear()
                self.trim = (client, direction["left"], direction["right"], now + 10)
                self.trim_sent = False
                self.trim_result = "pending"
                self.wheels = None
                return None
            owner, value, _ = self.pressed.get(channel, (None, None, 0))
            if command == "release":
                if owner == client:
                    self.reset_press(channel)
                return None
            if self.busy_for(client):
                return "busy"
            if channel == "light":
                if self.light != direction:
                    self.light = direction
                    self.light_revision += 1
                return None
            value_next = CAMERA[direction] if channel == "camera" else direction
            if command == "hold" and (owner != client or value_next != value):
                return "press_expired"
            self.pressed[channel] = (client, value_next, now + LEASE)
            return None

    def value(self, channel):
        default = NEUTRAL[channel]
        if channel in self.neutral_pending:
            return default
        return self.pressed.get(channel, (None, default, 0))[1]

    def stream(self, sock):
        reader = FrameBuffer(incoming=True)
        sock.settimeout(SOCKET_STEP)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        verified = False
        started = time.monotonic()
        next_send = 0
        last = None
        try:
            while not self.closed.is_set() and self.awake.is_set():
                now = time.monotonic()
                if not verified and now - started >= 2:
                    return
                with self.lock:
                    self.expire(now)
                    if self.trim_reconnect:
                        return
                    drive, camera = (self.value("drive"), self.value("camera")) if verified else ("stop", 0)
                    frame = motion(drive, camera=camera, light=int(self.light))
                    if self.neutral_pending or frame != last or now >= next_send:
                        if verified and self.trim and not self.neutral_pending:
                            sock.sendall(speed(self.trim[1], self.trim[2]))
                            self.trim_sent = True
                        else:
                            sock.sendall(frame)
                        self.neutral_pending.clear()
                        last = frame
                        next_send = now + PERIOD
                try:
                    chunk = sock.recv(4096)
                except socket.timeout:
                    continue
                if not chunk:
                    return
                for frame in reader.feed(chunk):
                    if frame[4] == 3:
                        result = decode(frame)
                        with self.lock:
                            if self.trim and self.trim_sent and result["kind"] == "speed_ack":
                                self.finish_trim("success" if result["success"] else "rejected")
                        continue
                    if frame[4] != 1:
                        continue
                    result = decode(frame)
                    with self.lock:
                        self.battery = result["battery"]
                        self.charging = result["charging"]
                        self.received_at = time.monotonic()
                        self.ready = verified = True
        finally:
            try:
                with self.lock:
                    sock.sendall(motion("stop", light=int(self.light)))
            except OSError:
                pass

    def run(self):
        while not self.closed.is_set():
            if not self.awake.wait(0.2) or self.closed.is_set():
                continue
            try:
                with socket.create_connection(self.address, timeout=1) as sock:
                    self.stream(sock)
            except OSError:
                pass
            finally:
                self.disconnect()
            self.closed.wait(0.8)

    def close(self):
        self.closed.set()
        self.thread.join(2.5)


class Request(BaseHTTPRequestHandler):
    server_version = "CloudCompanion/" + __version__
    timeout = 2

    def __init__(self, *args, car, pairing, viewers, camera=None, video_mode="disabled",
                 public_origin=None, wifi_setup=None, **kwargs):
        self.car, self.pairing, self.viewers = car, pairing, viewers
        self.camera, self.video_mode = camera, video_mode
        self.public_origin = public_origin
        self.wifi_setup = wifi_setup
        super().__init__(*args, **kwargs)

    def log_message(self, *_args):
        return

    def send_payload(self, code, payload, mime, headers=None):
        self.send_response(code)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; media-src 'self' blob:; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        try:
            self.end_headers()
            self.wfile.write(payload)
        except ConnectionError:
            pass

    def reply(self, code, value, headers=None):
        self.send_payload(code, json.dumps(value).encode(), "application/json", headers)

    def site(self):
        host = self.headers.get("Host", "").lower()
        if not HOST.fullmatch(host):
            return None
        if self.public_origin and host == urlsplit(self.public_origin).netloc:
            return self.public_origin
        return "http://" + host

    def browser(self, *, write=False):
        site = self.site()
        client = self.headers.get("X-Car-Client", "")
        if (not site or not CLIENT.fullmatch(client)
                or (write and self.headers.get("Origin") != site)):
            self.reply(403, {"error": "forbidden"})
            return None
        return site, client

    def authorize(self, *, write=False):
        browser = self.browser(write=write)
        if not browser:
            return None
        site, client = browser
        cookies = SimpleCookie()
        try:
            cookies.load(self.headers.get("Cookie", ""))
        except CookieError:
            pass
        cookie = cookies.get(SECURE_COOKIE if site.startswith("https:") else LAN_COOKIE)
        device = self.pairing.session(cookie.value, site) if cookie else None
        if not device:
            self.reply(403, {"error": "key_required"})
            return None
        return device, client

    def read_json(self, max_length=512):
        size = int(self.headers.get("Content-Length", "0"))
        if not 1 <= size <= max_length or self.headers.get_content_type() != "application/json":
            raise ValueError
        data = json.loads(self.rfile.read(size))
        if not isinstance(data, dict):
            raise ValueError
        return data

    def pair(self):
        browser = self.browser(write=True)
        if not browser:
            return
        site, _ = browser
        try:
            code = self.read_json()["code"]
            if not isinstance(code, str):
                raise ValueError
        except (ValueError, KeyError, OSError):
            return self.reply(400, {"error": "bad_request"})
        agent = self.headers.get("User-Agent", "")
        label = next((name for name in ("iPhone", "iPad", "Android", "Macintosh", "Windows", "Linux")
                      if name in agent), "浏览器")
        error, session = self.pairing.redeem(code, site, label)
        if error:
            return self.reply(429 if error == "pairing_rate" else 403, {"error": error})
        secure = site.startswith("https:")
        cookie = SECURE_COOKIE if secure else LAN_COOKIE
        value = f"{cookie}={session}; Path=/; Max-Age={SESSION_SECONDS}; HttpOnly; SameSite=Strict"
        if secure:
            value += "; Secure"
        self.reply(200, {"paired": True}, {"Set-Cookie": value})

    def do_GET(self):
        if self.path == "/api/version":
            self.reply(200, {"version": __version__})
        elif self.path in FILES:
            filename, mime = FILES[self.path]
            self.send_payload(200, (STATIC / filename).read_bytes(), mime)
        elif self.path == "/api/wifi-setup":
            if self.allow_wifi_setup(write=False):
                self.reply(200, self.wifi_setup.status())
        elif self.path == "/api/video":
            if self.authorize():
                self.reply(200, {
                    "mode": self.camera.mode if self.camera else self.video_mode,
                    "audio": self.camera.receive_audio if self.camera else False,
                    "profiles": list(self.camera.paths) if self.camera else [],
                    "default_profile": self.camera.default_profile if self.camera else None,
                })
        else:
            self.reply(404, {"error": "not_found"})

    def video_request(self, key):
        if self.camera is None or not self.camera.ready:
            mode = self.camera.mode if self.camera is not None else self.video_mode
            return self.reply(503, {"error": mode})
        profile = self.headers.get("X-Car-Stream")
        if profile is not None and profile not in self.camera.paths:
            return self.reply(400, {"error": "invalid_profile"})
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 1 <= size <= 65536 or self.headers.get_content_type() != "application/sdp":
                raise ValueError
            offer = self.rfile.read(size)
            if not offer.startswith(b"v=0"):
                raise ValueError
        except (ValueError, OSError):
            return self.reply(400, {"error": "invalid_offer"})
        tab = self.viewers.reserve_video(key)
        if not tab:
            return self.reply(409, {"error": "inactive"})
        code, headers, payload = self.camera.request("POST", WHEP, offer, profile=profile)
        attached = self.viewers.finish_video(key, tab, headers.get("Location", ""))
        if code == 201 and attached:
            self.send_payload(code, payload, "application/sdp", headers)
        elif code == 201:
            self.reply(409, {"error": "inactive"})
        else:
            error = self.camera.stream_error(code, profile)
            print("视频 " + DIAGNOSTICS.get(error, error), flush=True)
            self.reply(code, {"error": error})

    def do_DELETE(self):
        if not self.path.startswith(WHEP + "/"):
            return self.reply(404, {"error": "not_found"})
        key = self.authorize(write=True)
        if key:
            if self.viewers.close_video(key, self.path):
                self.send_payload(204, b"", "application/sdp")
            else:
                self.reply(404, {"error": "not_found"})

    def presence(self, key):
        try:
            data = self.read_json()
            active, sequence = data["active"], data["seq"]
            if type(active) is not bool or type(sequence) is not int or not 0 <= sequence < 2**53:
                raise ValueError
        except (ValueError, KeyError, OSError):
            return self.reply(400, {"error": "bad_request"})
        error = self.viewers.update(key, sequence, active)
        self.reply(409 if error else 200, {"error": error} if error else self.car.status(key))

    def allow_wifi_setup(self, *, write):
        if not self.authorize(write=write):
            return False
        if not self.public_origin or self.site() != self.public_origin:
            self.reply(403, {"error": "https_required"})
            return False
        if self.wifi_setup is None:
            self.reply(404, {"error": "setup_disabled"})
            return False
        return True

    def do_POST(self):
        if self.path == "/api/wifi-setup":
            if not self.allow_wifi_setup(write=True):
                return
            try:
                data = self.read_json(max_length=4096)
                if data.get("reset_confirmed") is not True:
                    raise ValueError
                started = self.wifi_setup.start(data["password"], data.get("device", ""))
            except (KeyError, ValueError, OSError):
                return self.reply(400, {"error": "bad_request"})
            return self.reply(202 if started else 409, self.wifi_setup.status())
        if self.path == "/api/pair":
            return self.pair()
        if self.path not in (WHEP, "/api/control", "/api/presence"):
            return self.reply(404, {"error": "not_found"})
        key = self.authorize(write=True)
        if not key:
            return
        if self.path == WHEP:
            return self.video_request(key)
        if self.path == "/api/presence":
            return self.presence(key)
        try:
            data = self.read_json()
            epoch, sequence, action = (data[k] for k in ("epoch", "seq", "action"))
            direction = data.get("direction")
            if (type(epoch) is not int or not 0 <= epoch < 2**53
                or type(sequence) is not int or not 0 <= sequence < 2**53
                or action not in ACTIONS
                or (action in ("start", "hold") and direction not in DRIVE_DIRECTIONS)
                or (action in ("camera_start", "camera_hold") and direction not in ("up", "down"))
                or (action == "light" and type(direction) is not bool)):
                raise ValueError
            if action == "wheel_trim" and (
                not isinstance(direction, dict) or set(direction) != {"left", "right"}
                or any(type(value) is not int or not 0 <= value <= 100 for value in direction.values())
            ):
                raise ValueError
        except (ValueError, KeyError, TypeError, OSError):
            return self.reply(400, {"error": "bad_request"})
        error = self.viewers.command(key, epoch, sequence, action, direction)
        status = self.car.status(key)
        if error:
            status["error"] = error
        self.reply(409 if error else 200, status)


def private_address(text):
    try:
        address = ipaddress.IPv4Address(text)
    except ValueError as error:
        raise argparse.ArgumentTypeError("请输入小车的 IPv4 地址") from error
    if not address.is_private or address.is_unspecified or address.is_loopback:
        raise argparse.ArgumentTypeError("请输入小车的局域网地址")
    return str(address)


def web_address(car_host):
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect((car_host, 80))
            return sock.getsockname()[0]
    except OSError:
        return None


def public_url(text):
    try:
        parsed = urlsplit(text)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.path not in ("", "/")
                or parsed.username is not None or parsed.query or parsed.fragment
                or parsed.port == 0
                or not re.fullmatch(r"[a-zA-Z0-9.-]+", parsed.hostname)):
            raise ValueError
    except ValueError as error:
        raise argparse.ArgumentTypeError("公网地址请填写 https://car.example.com 或 https://car.example.com:8443") from error
    return parsed


def https_origin(url):
    if url is None:
        return None
    port = "" if url.port in (None, 443) else f":{url.port}"
    return f"https://{url.hostname}{port}"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", action="version", version="CloudCompanion " + __version__)
    parser.add_argument("--car", type=private_address, default="192.168.1.100")
    parser.add_argument("--car-port", type=int, default=80)
    parser.add_argument("--port", type=int, default=8080, help="browser port")
    parser.add_argument("--bind", default="0.0.0.0", help="web listener address")
    parser.add_argument("--public-url", type=public_url, help="public HTTPS origin for FRP")
    parser.add_argument("--wifi-setup-ip", type=private_address,
                        help="OneCloud LAN IPv4 used to send EasyConfig packets")
    parser.add_argument("--state", type=Path, default=DEFAULT_DB, help="pairing database path")
    parser.add_argument("--no-video", action="store_true")
    parser.add_argument("--audio", choices=("direct", "off", "opus"), default="direct",
                        help="camera sound mode: pass through, video only, or on-demand Opus")
    parser.add_argument("--video-port", type=int, default=8189, help="WebRTC media port (UDP/TCP)")
    parser.add_argument("--rtsp-port", type=int, default=554)
    parser.add_argument("--rtsp-path", default="/cam1/h264")
    parser.add_argument("--rtsp-user", default="admin")
    parser.add_argument("--rtsp-no-auth", action="store_true", help="skip RTSP password prompt")
    parser.add_argument("--rtsp-transport", choices=("automatic", "tcp", "udp"), default="automatic")
    args = parser.parse_args()
    if not all(1 <= port <= 65535 for port in (args.car_port, args.port, args.video_port, args.rtsp_port)):
        parser.error("端口范围为 1–65535")
    if not args.rtsp_path.startswith("/") or args.rtsp_path.startswith("//"):
        parser.error("RTSP 路径需要形如 /cam1/h264")
    openssl = shutil.which("openssl") if args.wifi_setup_ip else None
    if args.wifi_setup_ip and (not args.public_url or not openssl):
        parser.error("启用 Wi-Fi 配网需要 --public-url 和 openssl")
    wifi_setup = WifiSetup(args.wifi_setup_ip, openssl) if args.wifi_setup_ip else None
    try:
        with camera_from_args(args) as (camera, mode):
            serve(args, camera, mode, wifi_setup)
    except (KeyboardInterrupt, EOFError):
        return


def serve(args, camera, video_mode, wifi_setup=None):
    print("CloudCompanion " + __version__, flush=True)
    car = Car(args.car, args.car_port)
    pairing = Pairing(args.state)
    viewers = Viewers(car, pairing, camera)
    origin = https_origin(args.public_url)
    handler = partial(Request, car=car, pairing=pairing, viewers=viewers, camera=camera, video_mode=video_mode,
                      public_origin=origin, wifi_setup=wifi_setup)
    with ThreadingHTTPServer((args.bind, args.port), handler) as server:
        local_host = "127.0.0.1" if args.bind == "0.0.0.0" else args.bind
        print(f"本机      http://{local_host}:{args.port}/", flush=True)
        if args.bind == "0.0.0.0":
            lan_host = web_address(args.car)
            if lan_host and not lan_host.startswith("127."):
                print(f"局域网    http://{lan_host}:{args.port}/", flush=True)
        if origin:
            print(f"公网浏览器 {origin}/", flush=True)
        print("首次配对请用 cloudcar_pair.py new 生成二维码。按 Ctrl+C 退出。", flush=True)

        def terminate(_signum, _frame):
            raise KeyboardInterrupt

        signal.signal(signal.SIGTERM, terminate)
        car.thread.start()
        viewers.worker.start()
        try:
            server.serve_forever(poll_interval=0.1)
        except KeyboardInterrupt:
            pass
        finally:
            car.close()
            viewers.close()


if __name__ == "__main__":
    main()
