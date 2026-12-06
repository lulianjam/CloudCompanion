"""Serve the local RTSP camera through a private MediaMTX WebRTC listener."""
from contextlib import ExitStack, contextmanager
import getpass
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from urllib.parse import quote

WHEP = "/api/video/whep"
SESSION = re.compile(r"/[a-fA-F0-9-]{36}")
RTSP_PROFILES = {"hd": "/cam1/h264", "sd": "/cam1/h264-1"}
DIAGNOSTICS = {
    "video_port_busy": "MediaMTX 的视频端口已被占用",
    "binary_failed": "MediaMTX 无法执行，请核对 OneCloud 的 ARM 架构和 Linux 版本",
    "media_config": "MediaMTX 拒绝了配置，请核对版本",
    "rtsp_auth": "小车拒绝了 RTSP 登录，请核对用户名和密码",
    "rtsp_offline": "OneCloud 无法连接小车的 RTSP 服务",
    "rtsp_path": "小车没有提供这个 RTSP 码流",
    "video_codec": "小车码流与浏览器 WebRTC 协商不兼容",
}


def media_error(line):
    """Recognize known errors without returning or printing the upstream log."""
    line = line.lower()
    if "address already in use" in line:
        return "video_port_busy"
    if "unknown field" in line or "cannot unmarshal" in line:
        return "media_config"
    if "incompatible" in line or "no supported codecs" in line or "no supported tracks" in line:
        return "video_codec"
    if "[rtsp source]" not in line:
        return None
    if "unauthorized" in line or "status code: 401" in line or "status code: 403" in line:
        return "rtsp_auth"
    if "not found" in line or "status code: 404" in line:
        return "rtsp_path"
    if any(item in line for item in ("timeout", "connection refused", "connection reset", "unreachable", "no route")):
        return "rtsp_offline"
    return None


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def rtsp_url(host, port, path, user="", password=""):
    credentials = f"{quote(user, safe='')}:{quote(password, safe='')}@" if user else ""
    return f"rtsp://{credentials}{host}:{port}{path}"


class Camera:
    def __init__(self, process, port, receive_audio, paths, default_profile):
        self.process = process
        self.port = port
        self.receive_audio = receive_audio
        self.paths = paths
        self.default_profile = default_profile
        self.sessions = {}
        self.sessions_lock = threading.Lock()
        self.listening = False
        self.last_error = (None, 0)
        self.path_errors = {}
        self.logs = threading.Thread(target=self.read_errors, daemon=True)
        self.logs.start()

    def read_errors(self):
        for line in self.process.stdout:
            line = line.decode("utf-8", errors="replace")
            code = media_error(line)
            if code:
                error = (code, time.monotonic())
                self.last_error = error
                match = re.search(r"\[path ([a-z0-9-]+)\]", line)
                if match:
                    self.path_errors[match[1].removesuffix("-raw")] = error

    def check_listener(self):
        if self.listening or self.process.poll() is not None:
            return
        try:
            with socket.create_connection(("127.0.0.1", self.port), timeout=0.15):
                self.listening = True
        except OSError:
            pass

    def wait_for_listener(self):
        deadline = time.monotonic() + 2
        while self.mode == "starting" and time.monotonic() < deadline:
            time.sleep(0.05)

    @property
    def mode(self):
        self.check_listener()
        if self.process.poll() is not None:
            return self.last_error[0] or "stopped"
        return "ready" if self.listening else "starting"

    @property
    def ready(self):
        return self.mode == "ready"

    def stream_error(self, status, profile=None):
        route = self.paths.get(profile or self.default_profile)
        code, seen = self.path_errors.get(route, (None, 0))
        if code and time.monotonic() - seen < 10:
            return code
        if status == 404:
            return "rtsp_no_stream"
        return {
            400: "video_codec",
            503: "media_bridge",
            504: "rtsp_no_stream",
        }.get(status, "video_source_or_connection")

    def request(self, method, path, body=None, *, profile=None):
        suffix = path[len(WHEP):]
        if method == "POST" and not suffix:
            name = self.paths.get(self.default_profile if profile is None else profile)
            if name is None:
                return 404, {}, b""
            upstream = f"/{name}/whep"
        elif method == "DELETE" and SESSION.fullmatch(suffix):
            with self.sessions_lock:
                upstream = self.sessions.pop(suffix, None)
            if upstream is None:
                return 404, {}, b""
        else:
            return 404, {}, b""
        conn = HTTPConnection("127.0.0.1", self.port, timeout=2 if method == "DELETE" else 12)
        headers = {"Content-Type": "application/sdp"} if body is not None else {}
        orphan = None
        try:
            conn.request(method, upstream, body=body, headers=headers)
            response = conn.getresponse()
            if method == "DELETE":
                return response.status, {}, b""
            if response.status != 201:
                return response.status, {}, b""
            location = response.getheader("Location", "")
            session = location[len(upstream):]
            if not location.startswith(upstream) or not SESSION.fullmatch(session):
                return 502, {}, b""
            orphan = session, location
            answer = response.read(65537)
            if len(answer) > 65536 or not answer.startswith(b"v=0"):
                return 502, {}, b""
            with self.sessions_lock:
                self.sessions[session] = location
            orphan = None
            return 201, {"Location": WHEP + session}, answer
        except (OSError, HTTPException):
            return 503, {}, b""
        finally:
            conn.close()
            if orphan is not None:
                session, location = orphan
                with self.sessions_lock:
                    self.sessions[session] = location
                self.request("DELETE", WHEP + session)


@contextmanager
def open_camera(*, binary, source, transport, media_port, bind, public_host=None,
                audio="direct", ffmpeg=None, profiles=None, default_profile="configured"):
    """Keep camera credentials off the command line and out of terminal output."""
    port = free_port()
    sources = {**(profiles or {}), default_profile: source}
    paths = {key: "car" if key == default_profile else f"car-{key}" for key in sources}
    config = {
        "logLevel": "error",
        "rtsp": False,
        "rtmp": False,
        "hls": False,
        "srt": False,
        "moq": False,
        "webrtc": True,
        "webrtcAddress": f"127.0.0.1:{port}",
        "webrtcLocalUDPAddress": f"{bind}:{media_port}",
        "webrtcLocalTCPAddress": f"{bind}:{media_port}",
        "paths": {
            paths[key]: {
                "source": url,
                "sourceOnDemand": True,
                "sourceOnDemandStartTimeout": "6s",
                "sourceOnDemandCloseAfter": "5s",
                "rtspTransport": transport,
            } for key, url in sources.items()
        },
    }
    if public_host:
        config["webrtcAdditionalHosts"] = [public_host]
    if audio == "opus":
        if not ffmpeg:
            raise ValueError("Opus mode requires FFmpeg")
        rtsp_port = free_port()
        while rtsp_port in (port, media_port):
            rtsp_port = free_port()
        local_rtsp = f"rtsp://127.0.0.1:{rtsp_port}"
        config.update(rtsp=True, rtspAddress=f"127.0.0.1:{rtsp_port}", rtspTransports=["tcp"])
        for name in paths.values():
            raw = config["paths"][name]
            raw_name = f"{name}-raw"
            raw["sourceOnDemandCloseAfter"] = "1s"
            config["paths"][raw_name] = raw
            config["paths"][name] = {
                "source": "publisher",
                "runOnDemand": shlex.join([
                    ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error",
                    "-rtsp_transport", "tcp", "-analyzeduration", "1000000",
                    "-i", f"{local_rtsp}/{raw_name}", "-map", "0:v:0", "-map", "0:a:0?",
                    "-c:v", "copy", "-c:a", "libopus", "-ac", "1", "-b:a", "32k",
                    "-f", "rtsp", "-rtsp_transport", "tcp", f"{local_rtsp}/{name}",
                ]),
                "runOnDemandStartTimeout": "10s",
                "runOnDemandCloseAfter": "5s",
            }
    with tempfile.TemporaryDirectory(prefix="cloudcar-video-") as directory:
        path = Path(directory) / "mediamtx.yml"
        path.write_text(json.dumps(config), encoding="utf-8")
        path.chmod(0o600)
        # MediaMTX's RTSP errors can include upstream URLs containing credentials.
        with subprocess.Popen([binary, str(path)], stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT) as process:
            try:
                camera = Camera(process, port, audio != "off", paths, default_profile)
                camera.wait_for_listener()
                yield camera
            finally:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(2)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
                camera.logs.join(timeout=0.3)


@contextmanager
def camera_from_args(args):
    if args.no_video:
        yield None, "disabled"
        return
    local_binary = Path(__file__).resolve().with_name("mediamtx")
    binary = (str(local_binary) if local_binary.is_file() and os.access(local_binary, os.X_OK)
              else shutil.which("mediamtx"))
    if not binary:
        print("未找到 MediaMTX。运行 python3 install_mediamtx.py，安装后重启即可看视频。", flush=True)
        yield None, "missing"
        return
    ffmpeg = None
    if args.audio == "opus":
        ffmpeg = shutil.which("ffmpeg") if os.name == "posix" else None
        if not ffmpeg:
            print("Opus 模式需要 Linux 和带 libopus 的 FFmpeg。请改用 --audio direct 或 --audio off。", flush=True)
            yield None, "audio_config"
            return
    password = "" if args.rtsp_no_auth else getpass.getpass(
        f"小车 RTSP 密码 [{args.rtsp_user}]（无密码直接回车）: "
    )
    source = rtsp_url(args.car, args.rtsp_port, args.rtsp_path,
                      args.rtsp_user if password else "", password)
    default_profile = next((key for key, path in RTSP_PROFILES.items()
                            if path == args.rtsp_path), "configured")
    profiles = {
        key: rtsp_url(args.car, args.rtsp_port, path, args.rtsp_user if password else "", password)
        for key, path in RTSP_PROFILES.items()
    }
    print(f"视频来源 rtsp://{args.car}:{args.rtsp_port}{args.rtsp_path}  "
          f"WebRTC 媒体端口 {args.video_port}", flush=True)
    with ExitStack() as stack:
        try:
            camera = stack.enter_context(open_camera(
                binary=binary, source=source, transport=args.rtsp_transport,
                media_port=args.video_port, bind=args.bind,
                public_host=args.public_url.hostname if args.public_url else None,
                audio=args.audio, ffmpeg=ffmpeg, profiles=profiles,
                default_profile=default_profile))
        except OSError:
            print(DIAGNOSTICS["binary_failed"], flush=True)
            yield None, "binary_failed"
            return
        mode = camera.mode
        if mode != "ready":
            print("视频 " + DIAGNOSTICS.get(mode, "MediaMTX 尚未启动"), flush=True)
        yield camera, mode
