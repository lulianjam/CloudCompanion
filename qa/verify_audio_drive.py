"""Browser verification against a loopback-only simulated car and RTSP source."""
import argparse
import asyncio
from contextlib import ExitStack
from functools import partial
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
from socketserver import ThreadingTCPServer
import tempfile
import threading

from verify_pairing_end_to_end import (
    Car, Pairing, Request, Test, Viewers, Wire, active, free_port, motion,
    open_camera, sync_playwright, threaded, wait_for,
)
from aiortc import RTCConfiguration, RTCPeerConnection, RTCSessionDescription
from camera import WHEP
from playwright.sync_api import TimeoutError as BrowserTimeout


def run(args, browser):
    with tempfile.TemporaryDirectory(prefix="cloudcar-audio-qa-") as stage, ExitStack() as stack:
        fixture = Test(Path(stage), stack, args)
        rtsp, api, media = (free_port() for _ in range(3))
        source = fixture.config("source.json", json.dumps({
            "api": True, "apiAddress": f"127.0.0.1:{api}",
            "rtspAddress": f"127.0.0.1:{rtsp}", "rtspTransports": ["tcp"],
            "rtmp": False, "hls": False, "webrtc": False, "srt": False, "moq": False,
            "paths": {"fixture": {"source": "publisher"}, "fixture-sd": {"source": "publisher"}},
        }))
        fixture.process("source.log", [args.mediamtx, source])
        fixture.wait_for_port(api)
        url = f"rtsp://127.0.0.1:{rtsp}/fixture"
        def publish(name, size, target):
            cmd = [args.ffmpeg, "-hide_banner", "-loglevel", "error", "-re", "-f", "lavfi",
                   "-i", f"testsrc2=size={size}:rate=10"]
            if args.source_audio != "none":
                cmd += ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=8000",
                        "-c:a", args.source_audio, "-ac", "1"]
            fixture.process(name, cmd + [
                "-c:v", "libx264", "-threads", "1", "-preset", "ultrafast", "-tune", "zerolatency",
                "-profile:v", "baseline", "-g", "10", "-f", "rtsp", "-rtsp_transport", "tcp", target,
            ])

        publish("ffmpeg.log", "320x240", url)
        if args.dual_stream:
            publish("ffmpeg-sd.log", "160x120", url + "-sd")

        def readers(name="fixture"):
            conn = HTTPConnection("127.0.0.1", api, timeout=2)
            try:
                conn.request("GET", f"/v3/paths/get/{name}")
                response = conn.getresponse()
                data = json.loads(response.read())
                return len(data.get("readers") or []) if data.get("ready") else -1
            finally:
                conn.close()

        wait_for(lambda: readers() == 0, desc="idle fixture")
        if args.dual_stream:
            wait_for(lambda: readers("fixture-sd") == 0, desc="idle SD fixture")
        camera = stack.enter_context(open_camera(
            binary=args.mediamtx, source=url, transport="tcp", media_port=media,
            bind="127.0.0.1", public_host="127.0.0.1", audio=args.audio, ffmpeg=args.ffmpeg,
            default_profile="hd" if args.dual_stream else "configured",
            profiles={"sd": url + "-sd", "configured": url + "-missing"} if args.dual_stream else None,
        ))
        assert camera.ready, camera.mode
        if browser is None:
            asyncio.run(test_media(camera, readers, args.dual_stream))
            return
        wire = threaded(stack, ThreadingTCPServer(("127.0.0.1", 0), Wire))
        wire.daemon_threads = True
        wire.count, wire.open, wire.frames, wire.lock = 0, 0, [], threading.Lock()
        pairing = Pairing(Path(stage) / "pairing.sqlite3")
        car = Car("127.0.0.1", wire.server_address[1])
        viewers = Viewers(car, pairing, camera)
        car.thread.start()
        viewers.worker.start()
        stack.callback(viewers.close)
        stack.callback(car.close)
        server = threaded(stack, ThreadingHTTPServer(("127.0.0.1", 0), partial(
            Request, car=car, pairing=pairing, viewers=viewers, camera=camera,
        )))
        site = f"http://127.0.0.1:{server.server_port}"
        expect_audio = args.audio == "opus" and args.source_audio != "none" or (
            args.audio == "direct" and args.source_audio == "pcm_mulaw"
        )
        test_browser(browser, site, pairing, wire, readers, expect_audio, args.dual_stream)


def test_browser(browser, site, pairing, wire, readers, expect_audio, dual_stream):
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    context.add_init_script("""{
      const Peer = window.RTCPeerConnection;
      window.testPeers = [];
      window.RTCPeerConnection = class extends Peer {
        constructor(config) { super(config); window.testPeers.push(this); }
      };
    }""")
    page = context.new_page()
    page.goto(site)
    page.locator("#pairing").wait_for()
    assert page.evaluate("""async () => (await fetch('/api/video/whep', {
      method:'POST', headers:{'X-Car-Client':'0'.repeat(32), 'Content-Type':'application/sdp'},
      body:'v=0'
    })).status""") == 403
    assert active(wire) == readers() == 0
    manifest = page.request.get(f"{site}/app.webmanifest")
    assert manifest.ok and manifest.json()["display"] == "standalone"
    assert manifest.json()["start_url"] == "/"
    page.locator("#pairing-link").fill(pairing.invite(site))
    page.locator("#pairing-form button").click()
    page.locator('#status[data-state="ready"]').wait_for()
    wait_playing(page, expect_audio)
    assert page.locator("#video-actions-desktop .video-actions").is_visible()
    wait_for(lambda: readers() == 1, desc="one on-demand RTSP reader")
    sound = page.locator("#video-sound")
    assert page.locator("video").evaluate("(v) => v.muted")
    if expect_audio:
        assert sound.get_attribute("aria-label") == "开启音频"
        page.wait_for_function("""async () => {
          for (const stat of (await testPeers.at(-1).getStats()).values()) {
            if (stat.type === 'inbound-rtp' && stat.kind === 'audio' && stat.packetsReceived > 10) return true;
          }
          return false;
        }""")
        sound.click()
        page.wait_for_function("() => !document.querySelector('video').muted && !document.querySelector('video').paused")
        assert sound.get_attribute("aria-pressed") == "true"
        assert sound.get_attribute("aria-label") == "静音"
        sound.click()
        assert page.locator("video").evaluate("(v) => v.muted")
    else:
        assert sound.is_disabled()

    def frame(direction):
        wait_for(lambda: wire.frames[-1:] == [motion(direction)], sec=2, desc=direction)

    for key, direction in [("ArrowUp", "forward"), ("a", "left"), ("s", "reverse"), ("d", "right")]:
        page.keyboard.down(key)
        frame(direction)
        page.keyboard.up(key)
        frame("stop")
    page.keyboard.down("w")
    frame("forward")
    page.keyboard.press("Space")
    frame("stop")
    page.keyboard.up("w")

    mobile = browser.new_context(viewport={"width": 390, "height": 844},
                                 has_touch=True, is_mobile=True, device_scale_factor=3)
    mobile.add_cookies(context.cookies())
    phone = mobile.new_page()
    phone.goto(site)
    phone.locator('#status[data-state="ready"]').wait_for()
    wait_playing(phone, expect_audio)
    assert phone.locator("#video-actions-mobile .video-actions").is_visible()
    assert phone.locator(".picture").bounding_box()["height"] >= 250
    assert phone.locator("video").evaluate("(v) => v.muted")
    assert phone.locator("main").evaluate("(main) => getComputedStyle(main).userSelect") == "none"
    assert phone.locator(".forward").evaluate("(key) => getComputedStyle(key).touchAction") == "none"
    assert not phone.locator(".picture").evaluate("""picture => picture.dispatchEvent(
        new Event('contextmenu', {bubbles: true, cancelable: true})
    )""")
    if dual_stream:
        verify_quality(page, phone, readers, expect_audio)
    page.close()
    assert readers() == active(wire) == 1
    assert phone.locator(".camera").bounding_box()["y"] < phone.locator(".driver").bounding_box()["y"]
    touch = mobile.new_cdp_session(phone)

    def touch_start(selector):
        phone.wait_for_function("""selector => {
          const button = document.querySelector(selector);
          if (!button || button.disabled) return false;
          const box = button.getBoundingClientRect();
          return button.contains(document.elementFromPoint(
            box.x + box.width / 2, box.y + box.height / 2
          ));
        }""", arg=selector, timeout=5000)
        box = phone.locator(selector).bounding_box()
        touch.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [
            {"x": box["x"] + box["width"] / 2, "y": box["y"] + box["height"] / 2},
        ]})

    touch_start(".forward")
    frame("forward")
    touch.send("Input.dispatchTouchEvent", {"type": "touchCancel", "touchPoints": []})
    frame("stop")
    touch_start(".forward")
    frame("forward")
    phone.set_viewport_size({"width": 844, "height": 390})
    frame("stop")
    touch.send("Input.dispatchTouchEvent", {"type": "touchCancel", "touchPoints": []})
    boxes = [phone.locator(selector).bounding_box() for selector in (".driver", ".camera", ".accessories", "#stop")]
    assert boxes[0]["x"] < boxes[1]["x"] < boxes[2]["x"]
    pad = phone.locator(".pad").bounding_box()
    assert 390 / 2 < pad["y"] + pad["height"] / 2 < 390 * 0.65
    assert pad["y"] + pad["height"] <= 390
    assert phone.locator(".picture").bounding_box()["height"] >= 388
    assert phone.locator("#driver-telemetry #status").is_visible()
    assert phone.locator("#driver-telemetry #battery").is_visible()
    tools = phone.locator("#video-actions-mobile .video-actions").bounding_box()
    assert tools["y"] + tools["height"] <= boxes[3]["y"]
    assert boxes[3]["x"] >= boxes[2]["x"] and boxes[3]["y"] + boxes[3]["height"] <= 390
    assert phone.evaluate("document.documentElement.scrollWidth === innerWidth")
    phone.set_viewport_size({"width": 667, "height": 320})
    assert phone.locator(".picture").bounding_box()["height"] >= 318
    tools = phone.locator("#video-actions-mobile .video-actions").bounding_box()
    stop = phone.locator("#stop").bounding_box()
    assert tools["y"] + tools["height"] <= stop["y"], (tools, stop)
    assert phone.locator(".pad").bounding_box()["y"] + phone.locator(".pad").bounding_box()["height"] < 320
    phone.set_viewport_size({"width": 844, "height": 390})

    touch_start(".forward")
    frame("forward")
    visibility(phone, True)
    touch.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
    frame("stop")
    wait_for(lambda: readers() == active(wire) == 0, sec=10, desc="background cleanup")
    visibility(phone, False)
    phone.locator('#status[data-state="ready"]').wait_for()
    wait_playing(phone, expect_audio)
    touch_start(".forward")
    frame("forward")
    mobile.set_offline(True)
    frame("stop")
    wait_for(lambda: readers() == active(wire) == 0, sec=20, desc="offline cleanup")
    touch.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
    mobile.set_offline(False)
    phone.locator('#status[data-state="ready"]').wait_for()
    wait_playing(phone, expect_audio)
    frame("stop")
    phone.locator("#video-toggle").click()
    wait_for(lambda: readers() == 0, sec=8, desc="last WHEP viewer paused")
    assert active(wire) == 1
    phone.locator("#video-toggle").click()
    wait_playing(phone, expect_audio)
    phone.close()
    # Browser process or tab closure may skip the presence update.
    wait_for(lambda: readers() == active(wire) == 0, sec=18, desc="last viewer cleanup")
    mobile.close()
    context.close()


def verify_quality(desktop, phone, readers, expect_audio):
    def resolution(page, width, height):
        page.wait_for_function("""size => {
          const video = document.querySelector('video');
          return video.videoWidth === size[0] && video.videoHeight === size[1] && !video.paused
            && document.querySelector('#video-resolution').textContent === size.join('×');
        }""", arg=[width, height], timeout=30000)

    select = phone.locator("#video-quality")
    assert select.input_value() == "hd"
    assert phone.evaluate("""async () => (await fetch('/api/video/whep', {
        method:'POST', headers:{'X-Car-Client':client, 'X-Car-Stream':'unknown', 'Content-Type':'application/sdp'},
        body:'v=0'
    })).status""") == 400
    select.select_option("sd")
    resolution(phone, 160, 120)
    resolution(desktop, 320, 240)
    wait_for(lambda: readers() == readers("fixture-sd") == 1, desc="both streams in use")
    assert phone.locator("video").evaluate("(v) => v.muted")
    phone.reload()
    resolution(phone, 160, 120)
    select.select_option("configured")
    phone.wait_for_function("""() => document.querySelector('#video-state').textContent.includes('已恢复标清')""",
                            timeout=30000)
    resolution(phone, 160, 120)
    assert select.input_value() == "sd"
    assert phone.evaluate("localStorage.getItem('cloudcar-video-profile')") == "sd"

    phone.locator("#video-toggle").click()
    wait_for(lambda: readers("fixture-sd") == 0, sec=9, desc="SD releases on pause")
    select.select_option("hd")
    assert phone.locator("video").evaluate("(v) => v.srcObject === null")
    assert phone.evaluate("localStorage.getItem('cloudcar-video-profile')") == "sd"
    assert readers() == 1 and readers("fixture-sd") == 0
    phone.locator("#video-toggle").click()
    wait_playing(phone, expect_audio)
    assert select.input_value() == "hd"
    phone.evaluate("localStorage.setItem('cloudcar-video-profile', 'configured')")
    phone.reload()
    phone.wait_for_function("""() => document.querySelector('#video-state').textContent.includes('已恢复高清')""",
                            timeout=30000)
    wait_playing(phone, expect_audio)


async def test_media(camera, readers, dual_stream):
    def hook_running():
        result = subprocess.run(
            ["ps", "-o", "pid=", "--ppid", str(camera.process.pid)],
            capture_output=True, text=True,
        )
        return bool(result.stdout.strip())

    assert not hook_running()
    sessions = []
    try:
        for profile, width, height in [(None, 320, 240),
                                       ("sd", 160, 120) if dual_stream else (None, 320, 240)]:
            peer = RTCPeerConnection(RTCConfiguration(iceServers=[]))
            session = [peer, None]
            sessions.append(session)
            tracks = {}
            peer.on("track", lambda track, target=tracks: target.update({track.kind: track}))
            for kind in ("video", "audio"):
                peer.addTransceiver(kind, direction="recvonly")
            await peer.setLocalDescription(await peer.createOffer())
            status, headers, payload = await asyncio.to_thread(
                camera.request, "POST", WHEP, peer.localDescription.sdp.encode(), profile=profile,
            )
            assert status == 201, (status, camera.stream_error(status))
            session[1] = headers["Location"]
            sdp = payload.decode()
            assert "opus/48000" in sdp and "H264/90000" in sdp
            await peer.setRemoteDescription(RTCSessionDescription(type="answer", sdp=sdp))
            video, audio = await asyncio.wait_for(asyncio.gather(
                tracks["video"].recv(), tracks["audio"].recv(),
            ), timeout=10)
            assert (video.width, video.height) == (width, height)
            assert audio.samples > 0
        assert readers() == 1 and hook_running()
        if dual_stream:
            assert readers("fixture-sd") == 1
        first, path = sessions.pop(0)
        try:
            assert camera.request("DELETE", path)[0] < 300
            if dual_stream:
                await asyncio.to_thread(wait_for, lambda: readers() == 0, 9, "primary released")
                assert readers("fixture-sd") == 1, "secondary stopped with primary"
            else:
                await asyncio.sleep(6)
                assert readers() == 1, "second viewer lost its shared upstream"
        finally:
            await first.close()
    finally:
        for peer, path in sessions:
            if path:
                camera.request("DELETE", path)
            await peer.close()
    wait_for(lambda: readers() == 0 and not hook_running() and (
        not dual_stream or readers("fixture-sd") == 0
    ), sec=9,
             desc="Opus hook and upstream released")


def visibility(page, hidden):
    page.evaluate("""hidden => {
      Object.defineProperty(document, 'hidden', {configurable: true, value: hidden});
      document.dispatchEvent(new Event('visibilitychange'));
    }""", hidden)


def wait_playing(page, expect_audio):
    try:
        page.wait_for_function("""audio => {
          const video = document.querySelector('video');
          const sound = document.querySelector('#video-sound');
          return video.videoWidth === 320 && !video.paused &&
            video.srcObject?.getVideoTracks().length === 1 &&
            video.srcObject.getAudioTracks().length === Number(audio) &&
            sound.disabled === !audio;
        }""", arg=expect_audio, timeout=25000)
    except BrowserTimeout:
        state = page.evaluate(r"""() => {
          const video = document.querySelector('video');
          const peer = testPeers.at(-1);
          return {
            width: video.videoWidth, paused: video.paused, state: peer?.connectionState,
            tracks: video.srcObject?.getTracks().map(t => [t.kind, t.muted]),
            directions: peer?.getTransceivers().map(t => [t.receiver.track.kind, t.currentDirection]),
            label: document.querySelector('#video-state').textContent,
            media: peer?.remoteDescription?.sdp.split(/\r?\n/).filter(
              line => /^(m=|a=(send|recv|inactive|msid|ssrc))/.test(line))
          };
        }""")
        raise AssertionError(f"Unexpected WHEP playback state: {state}") from None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mediamtx", default="mediamtx")
    parser.add_argument("--ffmpeg", default="ffmpeg")
    parser.add_argument("--chromium")
    parser.add_argument("--source-audio", choices=("none", "pcm_mulaw", "aac"), default="pcm_mulaw")
    parser.add_argument("--audio", choices=("direct", "off", "opus"), default="direct")
    parser.add_argument("--peer-only", action="store_true",
                        help="verify the AAC-to-Opus WHEP path with aiortc on Linux")
    parser.add_argument("--dual-stream", action="store_true",
                        help="exercise profile selection, persistence and rollback")
    args = parser.parse_args()
    if args.audio == "opus" and os.name != "posix":
        parser.error("run Opus hook verification on Linux")
    if args.peer_only:
        if (args.source_audio, args.audio) != ("aac", "opus"):
            parser.error("--peer-only requires --source-audio aac --audio opus")
        run(args, None)
        detail = "two independent profiles" if args.dual_stream else "two readers sharing a profile"
        print(f"PASS aiortc: AAC to Opus, H.264, {detail}, last-viewer cleanup")
        return
    with sync_playwright() as playwright, playwright.chromium.launch(
        executable_path=args.chromium, args=["--no-proxy-server"],
    ) as browser:
        run(args, browser)
        print(f"PASS Chromium {browser.version}, 1440x900 / 390x844 / 844x390 / 667x320, "
              f"source={args.source_audio}, mode={args.audio}, dual_stream={args.dual_stream}")


if __name__ == "__main__":
    main()
