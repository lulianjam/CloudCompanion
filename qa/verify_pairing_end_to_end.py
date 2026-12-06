import argparse
import contextlib
import asyncio
import base64
import functools
import http.client
import http.server
import json
import os
from pathlib import Path
import re
import secrets
import socket
import socketserver
import ssl
import subprocess
import sys
import tempfile
import threading
import time

from aiortc import RTCConfiguration, RTCPeerConnection, RTCSessionDescription
from aiortc.rtcrtpsender import RTCRtpSender
from playwright.sync_api import sync_playwright

root = Path(__file__).resolve().parents[1]
app = root/'apps/CloudCompanion-OneCloud_audio'
sys.path.insert(0,str(app))
from camera import free_port, open_camera
from cloudcar_web import Car, Request
from pairing import Pairing, INVITE_SECONDS, digest
from protocol import FrameBuffer, motion
from viewers import Viewers

class Wire(socketserver.BaseRequestHandler):
    def handle(self):
        server = self.server
        with server.lock:
            server.count += 1
            server.open += 1
        reader = FrameBuffer(incoming=False)
        try:
            while data := self.request.recv(4096):
                for packet in reader.feed(data):
                    with server.lock:
                        server.frames.append(packet)
                    self.request.sendall(bytes.fromhex('01559207013C01003B'))
        except OSError:
            pass
        finally:
            with server.lock:
                server.open -= 1

def threaded(stack, server):
    stack.enter_context(server)
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()
    stack.callback(th.join, 2)
    stack.callback(server.shutdown)
    return server

def active(server):
    with server.lock:
        return server.open

def wait_for(f, sec=8, desc='condition'):
    until=time.monotonic()+sec
    while time.monotonic() < until:
        if f():
            return
        time.sleep(.05)
    raise AssertionError(f'timed out waiting for {desc}')

class Test:
    def __init__(self, path, stack, args):
        self.path, self.stack, self.args = path, stack, args

    def process(self,name,cmd,env=None):
        output = self.stack.enter_context((self.path/name).open('w'))
        child = subprocess.Popen(cmd,env=env,stdout=output,stderr=subprocess.STDOUT)
        def stop():
            if child.poll() is None:
                child.terminate()
                child.wait(timeout=5)
        self.stack.callback(stop)
        return child

    def wait_for_port(self, port):
        def check():
            with contextlib.suppress(OSError), socket.create_connection(('127.0.0.1',port),timeout=.15):
                return True
        wait_for(check)

    def config(self,name,value):
        f=self.path/name
        f.write_text(value)
        return f

    def run(self):
        stage,stack=self.path,self.stack
        wire=threaded(stack,socketserver.ThreadingTCPServer(('127.0.0.1',0),Wire))
        wire.daemon_threads=True
        wire.count,wire.open,wire.frames,wire.lock=0,0,[],threading.Lock()
        media,camera_port,camera_api,frp_port,vis_port,tls_port=[free_port() for _ in range(6)]
        vps_ip = self.args.host_ip
        if not vps_ip:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as discover:
                discover.connect(('192.0.2.1', 9))  # Determine the local bind address; no packet is sent.
                vps_ip = discover.getsockname()[0]
        public=f'https://{vps_ip}:{tls_port}'
        binary=self.args.mediamtx
        src=self.config('source.json',json.dumps({'api': True,'apiAddress':f'127.0.0.1:{camera_api}','rtspAddress':f'127.0.0.1:{camera_port}','rtspTransports':['tcp'],'rtmp':False,'hls':False,'webrtc':False,'srt':False,'moq':False,'paths':{'fixture':{'source':'publisher'}}}))
        self.process('source.log',[binary,src])
        self.wait_for_port(camera_api)
        rtsp=f'rtsp://127.0.0.1:{camera_port}/fixture'
        fixture = [self.args.ffmpeg, '-hide_banner', '-loglevel', 'error', '-re', '-f', 'lavfi',
                   '-i', 'testsrc2=size=320x240:rate=10']
        if self.args.with_audio:
            fixture += ['-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=8000',
                        '-c:a', 'pcm_mulaw', '-ac', '1']
        self.process('ffmpeg.log', fixture + [
            '-c:v', 'libx264', '-threads', '1', '-preset', 'ultrafast', '-tune', 'zerolatency',
            '-profile:v', 'baseline', '-g', '10', '-f', 'rtsp', '-rtsp_transport', 'tcp', rtsp,
        ])
        def readers():
            conn=http.client.HTTPConnection('127.0.0.1',camera_api,timeout=2)
            try:
                conn.request('GET','/v3/paths/get/fixture')
                rsp=conn.getresponse()
                data=json.loads(rsp.read())
                return len(data.get('readers') or []) if rsp.status==200 and data.get('ready') else -1
            finally:
                conn.close()
        wait_for(lambda: readers()==0,sec=6,desc='RTSP publisher')
        camera=stack.enter_context(open_camera(binary=binary,source=rtsp,transport='tcp',media_port=media,bind='127.0.0.2',public_host=vps_ip))
        assert camera.ready
        db=stage/'pair.sqlite'
        pairing=Pairing(db)
        car=Car('127.0.0.1',wire.server_address[1])
        viewers=Viewers(car,pairing,camera)
        car.thread.start()
        viewers.worker.start()
        stack.callback(viewers.close)
        stack.callback(car.close)
        handler=functools.partial(Request,car=car,pairing=pairing,viewers=viewers,camera=camera,public_origin=public)
        app_srv=threaded(stack,http.server.ThreadingHTTPServer(('127.0.0.1',0),handler))

        frp=self.args.frp_dir
        base=f'auth.method = "token"\nauth.token = "test-secret"\n'
        self.process('frps.log',[frp/('frps.exe' if os.name == 'nt' else 'frps'),'-c',self.config('frps.toml',f'bindPort = {frp_port}\nproxyBindAddr = "{vps_ip}"\n'+base)])
        self.wait_for_port(frp_port)
        env=dict(os.environ,HTTP_PROXY='',http_proxy='')
        common=f'serverAddr = "127.0.0.1"\nserverPort = {frp_port}\nloginFailExit = false\n'+base
        edge=self.config('edge.toml',common+f'''[[proxies]]
name = "car-web"
type = "stcp"
secretKey = "qa-key"
localIP = "127.0.0.1"
localPort = {app_srv.server_port}
[[proxies]]
name = "car-video"
type = "udp"
localIP = "127.0.0.2"
localPort = {media}
remotePort = {media}
''')
        visitor=self.config('visitor.toml',common+f'''[[visitors]]
name = "car-visitor"
type = "stcp"
serverName = "car-web"
secretKey = "qa-key"
bindAddr = "127.0.0.1"
bindPort = {vis_port}
''')
        self.process('edge.log',[frp/('frpc.exe' if os.name == 'nt' else 'frpc'),'-c',edge],env)
        self.process('visitor.log',[frp/('frpc.exe' if os.name == 'nt' else 'frpc'),'-c',visitor],env)
        self.wait_for_port(vis_port)
        caddy=self.args.caddy
        hashed=subprocess.check_output([caddy,'hash-password','--plaintext','fixture-pass'],text=True).strip()
        conf=self.config('Caddyfile',f'''{{
    admin off
    auto_https disable_redirects
    skip_install_trust
    default_sni {vps_ip}
    servers {{
        protocols h1 h2
    }}
}}
{public} {{
    tls internal
    basic_auth {{
        owner {hashed}
    }}
    reverse_proxy 127.0.0.1:{vis_port}
}}
''')
        self.process('caddy.log',[caddy,'run','--config',conf],dict(os.environ,XDG_DATA_HOME=str(stage/'data'),XDG_CONFIG_HOME=str(stage/'config')))
        cert=stage/'data/caddy/pki/authorities/local/root.crt'
        wait_for(cert.exists)
        ca=ssl.create_default_context(cafile=str(cert))
        def unauthenticated():
            conn=http.client.HTTPSConnection(vps_ip,tls_port,context=ca,timeout=1)
            try:
                conn.request('GET','/')
                return conn.getresponse().status==401
            except OSError:
                return False
            finally:
                conn.close()
        wait_for(unauthenticated,desc='TLS and Caddy Basic authentication')
        assert wire.count == 0 and readers() == 0

        loop = asyncio.new_event_loop()
        thread = threading.Thread(target=loop.run_forever,daemon=True)
        thread.start()
        stack.callback(loop.close)
        stack.callback(thread.join,4)
        stack.callback(loop.call_soon_threadsafe,loop.stop)

        async def receive(tab, cookie):
            peer=RTCPeerConnection(RTCConfiguration(iceServers=[]))
            tracks = {}
            peer.on('track', lambda track: tracks.update({track.kind: track}))
            transceiver=peer.addTransceiver('video',direction='recvonly')
            transceiver.setCodecPreferences([c for c in RTCRtpSender.getCapabilities('video').codecs if c.mimeType=='video/H264'])
            if self.args.with_audio:
                audio = peer.addTransceiver('audio', direction='recvonly')
                audio.setCodecPreferences(
                    [codec for codec in RTCRtpSender.getCapabilities('audio').codecs
                     if codec.mimeType == 'audio/PCMU']
                )
            try:
                await peer.setLocalDescription(await peer.createOffer())
                def exchange():
                    conn=http.client.HTTPSConnection(vps_ip,tls_port,context=ca,timeout=12)
                    credentials='Basic '+base64.b64encode(b'owner:fixture-pass').decode()
                    try:
                        conn.request('POST','/api/video/whep',peer.localDescription.sdp,{
                            'Cookie':f"{cookie['name']}={cookie['value']}",'Authorization':credentials,
                            'Origin':public, 'X-Car-Client':tab,'Content-Type':'application/sdp'})
                        resp=conn.getresponse()
                        raw=resp.read().decode()
                        assert resp.status==201,(resp.status,raw)
                        return raw
                    finally:
                        conn.close()
                answer=await asyncio.to_thread(exchange)
                candidate_lines=[l for l in answer.splitlines() if l.startswith('a=candidate:')]
                assert any(f' {vps_ip} ' in l and ' udp ' in l for l in candidate_lines),candidate_lines
                forwarded='\r\n'.join(l for l in answer.splitlines()
                    if not l.startswith('a=candidate:') or (f' {vps_ip} ' in l and ' udp ' in l))+'\r\n'
                await peer.setRemoteDescription(RTCSessionDescription(sdp=forwarded,type='answer'))
                first=await asyncio.wait_for(tracks['video'].recv(),10)
                second=await asyncio.wait_for(tracks['video'].recv(),3)
                assert (first.width,first.height)==(320,240) and second.pts>first.pts
                if self.args.with_audio:
                    samples = await asyncio.wait_for(tracks['audio'].recv(), 3)
                    assert samples.samples > 0 and samples.sample_rate == 8000
                return peer
            except BaseException:
                await peer.close()
                raise

        def open_video(page, context):
            tab=page.evaluate('() => client')
            cookie,=context.cookies()
            peer=asyncio.run_coroutine_threadsafe(receive(tab,cookie),loop).result(timeout=20)
            stack.callback(lambda: asyncio.run_coroutine_threadsafe(peer.close(),loop).result(timeout=3))
            return peer

        def chromium_context(browser):
            # Chromium drives the web UI; aiortc separately receives real media through FRP UDP.
            context = browser.new_context(ignore_https_errors=True,http_credentials={'username':'owner','password':'fixture-pass'})
            context.route('**/api/video/whep',lambda handle: handle.abort())
            return context

        with sync_playwright() as p, p.chromium.launch(executable_path=self.args.chromium,args=['--no-sandbox','--no-proxy-server','--disable-features=WebRtcHideLocalIpsWithMdns,LocalNetworkAccessChecks,LocalNetworkAccessChecksWebRTC','--autoplay-policy=no-user-gesture-required']) as browser:
            first=chromium_context(browser)
            page=first.new_page()
            page.on('pageerror',lambda e: print(f'pageerror: {e}',flush=True))
            page.goto(public)
            page.get_by_text('请扫描 OneCloud 终端上的配对二维码。').wait_for()
            assert wire.count==0 and readers()==0 and page.locator('#console').is_hidden()
            assert page.evaluate("""async url => (await fetch(url,{method:'POST',headers:{'X-Car-Client':'0'.repeat(32),'Content-Type':'application/json'},body:'{}'})).status""",'/api/control')==403

            invite=pairing.invite(public)
            page.goto(invite)
            page.get_by_text('小车已连接', exact=True).wait_for()
            assert page.url==public+'/'
            cookie, = first.cookies()
            assert cookie['httpOnly'] and cookie['secure'] and cookie['sameSite']=='Strict'
            open_video(page,first)
            wait_for(lambda: readers()==1,desc='on-demand H264 RTSP')
            count=wire.count
            button=page.get_by_role('button',name='前进')
            button.hover()
            page.mouse.down()
            wait_for(lambda: motion('forward') in wire.frames,desc='forward wire frame')
            page.mouse.up()
            wait_for(lambda: wire.frames[-1:]==[motion('stop')],desc='release stop')
            assert wire.count==count
            page.reload()
            page.get_by_text('小车已连接', exact=True).wait_for()
            assert page.url==public+'/'

            other=chromium_context(browser)
            page2=other.new_page()
            page2.goto(invite)
            page2.get_by_text('二维码已用过、已过期或网址不匹配',exact=False).wait_for()
            page2.goto(pairing.invite(public))
            page2.get_by_text('小车已连接', exact=True).wait_for()
            assert len(Pairing(db).devices()) == 2
            open_video(page2,other)
            page.close()
            assert active(wire)==1

            # Simulate the foreground visibility transition, retaining the page for a resume check.
            page2.evaluate("""() => {
                Object.defineProperty(document, 'hidden', {configurable:true, value:true});
                document.dispatchEvent(new Event('visibilitychange'));
            }""")
            wait_for(lambda: active(wire)==0,sec=4,desc='last page suspended')
            assert wire.frames[-1] == motion('stop')
            wait_for(lambda: readers()==0,sec=10,desc='RTSP stopped after last page left')
            page2.evaluate("""() => {
                Object.defineProperty(document,'hidden',{configurable:true,value:false});
                document.dispatchEvent(new Event('visibilitychange'));
            }""")
            page2.get_by_text('小车已连接',exact=True).wait_for()
            wait_for(lambda: active(wire)==1,desc='resume')
            open_video(page2,other)
            wait_for(lambda: readers()==1,sec=18,desc='RTSP restored')
            # Offline drops all page requests. Server expiry must still clean up.
            button=page2.get_by_role('button',name='前进')
            button.hover()
            page2.mouse.down()
            wait_for(lambda: wire.frames[-1:]==[motion('forward')],desc='drive before network loss')
            other.set_offline(True)
            wait_for(lambda: wire.frames[-1:]==[motion('stop')],sec=1.2,desc='motion lease after network loss')
            wait_for(lambda: active(wire)==0,sec=12,desc='presence expiry after lost network')
            wait_for(lambda: readers()==0,sec=12,desc='RTSP stops after network loss')
            page2.mouse.up()
            other.set_offline(False)
            page2.get_by_text('小车已连接',exact=True).wait_for()
            wait_for(lambda: active(wire)==1,desc='reconnect after network restoration')
            device=Pairing(db).session(cookie['value'],public)
            current=next(row[0] for row in Pairing(db).devices() if row[0]!=device)
            assert Pairing(db).revoke(current)
            page2.get_by_text('请扫描 OneCloud 终端上的配对二维码。').wait_for()
            wait_for(lambda: active(wire)==0,sec=4,desc='device revocation')
            assert Pairing(db).session(cookie['value'],public)==device
            page=first.new_page()
            page.goto(public)
            page.get_by_text('小车已连接',exact=True).wait_for()
            first.close()
            other.close()

        now=int(time.time())
        key=pairing.invite(public).split('#',1)[1]
        with pairing.connection() as sql:
            sql.execute('UPDATE invites SET expires=? WHERE secret=?',(now-1,digest(key)))
        assert pairing.redeem(key,public,'test')[0]=='invite_invalid'
        for _ in range(12):
            pairing.redeem(secrets.token_urlsafe(24),public,'test')
        assert pairing.redeem(secrets.token_urlsafe(24),public,'test')[0]=='pairing_rate'
        print('PASS: HTTPS, FRP 0.52.3 STCP/UDP, Chromium pairing, replay/expiry/rate limits, actual H264, drive/stop, lock/resume, timeout, and revocation.',flush=True)
        if self.args.with_audio:
            print('PASS: G.711 PCMU audio frames through FRP UDP.', flush=True)

def main():
    parser = argparse.ArgumentParser(description="Exercise the pairing baseline using a synthetic car and RTSP stream.")
    parser.add_argument("--mediamtx", default="mediamtx")
    parser.add_argument("--caddy", default="caddy")
    parser.add_argument("--frp-dir", required=True, type=lambda value: Path(value).resolve())
    parser.add_argument("--ffmpeg", default="ffmpeg")
    parser.add_argument("--with-audio", action="store_true", help="include G.711 PCMU in the RTSP fixture")
    parser.add_argument("--chromium", help="Local Chromium executable, defaults to Playwright Chromium")
    parser.add_argument("--host-ip", help="Non-loopback IPv4 address of this test machine")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="cloudcar-pairing-qa-") as temp, contextlib.ExitStack() as stack:
        path = Path(temp)
        try:
            Test(path, stack, args).run()
        except Exception:
            for log in sorted(path.glob("*.log")):
                print(log.name, log.read_text()[-4300:])
            raise


if __name__ == "__main__":
    main()
