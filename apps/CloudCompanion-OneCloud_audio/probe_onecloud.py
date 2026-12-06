"""Check local control and RTSP reachability without moving the car."""
import argparse
import re
import socket
import sys

from cloudcar import lan_address, main as control_cli, port_number


def rtsp_status(host, port, path):
    address = f"rtsp://{host}:{port}{path}"
    request = f"OPTIONS {address} RTSP/1.0\r\nCSeq: 1\r\nUser-Agent: CloudCompanion\r\n\r\n"
    with socket.create_connection((host, port), timeout=2) as conn:
        conn.sendall(request.encode("ascii"))
        with conn.makefile("rb") as reply:
            line = reply.readline(1024)
    status = re.match(rb"RTSP/\d\.\d ([1-5][0-9]{2})(?: |\r?\n)", line)
    if not status:
        raise ValueError("TCP 已连接，但没有收到可识别的 RTSP 状态")
    return int(status[1])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("host", type=lan_address, nargs="?", default="192.168.1.100")
    parser.add_argument("--control-port", type=port_number, default=80)
    parser.add_argument("--rtsp-port", type=port_number, default=554)
    parser.add_argument("--rtsp-path", default="/cam1/h264")
    args = parser.parse_args(argv)
    if (not args.rtsp_path.startswith("/") or args.rtsp_path.startswith("//") or
        not args.rtsp_path.isascii() or any(x.isspace() for x in args.rtsp_path)):
        parser.error("RTSP 路径需要形如 /cam1/h264")
    print(f"控制 TCP {args.host}:{args.control_port}，发送停止帧并等待状态", flush=True)
    control = control_cli(["probe", args.host, "--port", str(args.control_port)])
    print(f"视频 RTSP {args.host}:{args.rtsp_port}{args.rtsp_path}", flush=True)
    try:
        status = rtsp_status(args.host, args.rtsp_port, args.rtsp_path)
    except (OSError, ValueError) as error:
        print(f"RTSP 预检失败：{error}", file=sys.stderr)
        return 1
    if status == 401:
        print("RTSP 401，服务可达，播放时用小车的 RTSP 凭据登录。")
    elif 200 <= status < 300:
        print(f"RTSP {status}，服务可达，实际画面以网页播放测试为准。")
    else:
        print(f"RTSP 返回 {status}，可达但请核对码流或服务状态。")
        return 1
    return control


if __name__ == "__main__":
    raise SystemExit(main())
