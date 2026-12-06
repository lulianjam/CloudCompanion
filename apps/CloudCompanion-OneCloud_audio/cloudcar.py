#!/usr/bin/env python3
"""CLI for a confirmed LAN control endpoint, with offline frame generation."""
import argparse
import ipaddress
import json
import signal
import socket
import sys
import time

from protocol import DIRECTIONS, FrameBuffer, PERIOD, decode, motion, speed

LAN_NETWORKS = tuple(map(ipaddress.ip_network, (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8",
    "169.254.0.0/16",
)))


def lan_address(value):
    try:
        address = ipaddress.IPv4Address(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from error
    if not any(address in network for network in LAN_NETWORKS):
        raise argparse.ArgumentTypeError("enter a private or loopback IPv4 address")
    return str(address)


def port_number(value):
    port = int(value)
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("port must be 1–65535")
    return port


def drive_time(value):
    seconds = float(value)
    if not 0.2 <= seconds <= 5.0:
        raise argparse.ArgumentTypeError("duration must be 0.2–5.0 seconds")
    return seconds


def wheel_setting(value):
    setting = int(value)
    if not 0 <= setting <= 100:
        raise argparse.ArgumentTypeError("wheel setting must be 0–100")
    return setting


def wait_frames(sock, reader, deadline):
    while (remaining := deadline - time.monotonic()) > 0:
        sock.settimeout(remaining)
        try:
            chunk = sock.recv(4096)
        except socket.timeout:
            return
        if not chunk:
            raise ConnectionError("control endpoint closed the TCP connection")
        yield from reader.feed(chunk)


def cycle(sock, reader, payload, deadline):
    sock.settimeout(PERIOD)
    sock.sendall(payload)
    return wait_frames(sock, reader, min(deadline, time.monotonic() + PERIOD))


def wait_for_response(sock, reader, payload, kind, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for frame in cycle(sock, reader, payload, deadline):
            result = decode(frame)
            if result["kind"] == kind:
                return result
    raise TimeoutError(f"no valid {kind} response after {timeout:g} seconds")


def move(sock, reader, direction, duration):
    try:
        deadline = time.monotonic() + duration
        payload = motion(direction)
        while time.monotonic() < deadline:
            for _ in cycle(sock, reader, payload, deadline):
                pass
    finally:
        # A lost socket can prevent delivery. Time bounds do not imply a firmware watchdog.
        deadline = time.monotonic() + 3 * PERIOD
        try:
            for _ in range(3):
                for _ in cycle(sock, reader, motion("stop"), deadline):
                    pass
        except OSError as error:
            print(f"stop delivery unconfirmed: {error}", file=sys.stderr)
            raise


def run_network(args):
    with socket.create_connection((args.host, args.port), timeout=2) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        reader = FrameBuffer(incoming=True)
        if args.command in ("probe", "stop"):
            # A stop attempt is sent even if the endpoint gives no status response.
            status = wait_for_response(sock, reader, motion("stop"), "battery", 2)
            print(json.dumps(status))
            return 0
        wait_for_response(sock, reader, motion("stop"), "battery", 2)
        if args.command == "drive":
            move(sock, reader, args.direction, args.seconds)
            print("motion interval completed, neutral frames sent")
            return 0
        acknowledgement = wait_for_response(
            sock, reader, speed(args.left, args.right), "speed_ack", 10
        )
        print(json.dumps(acknowledgement))
        return 0 if acknowledgement["success"] else 1


def arguments(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    emit = commands.add_parser("emit", help="generate a motion frame offline")
    emit.add_argument("direction", choices=DIRECTIONS)
    emit_speed = commands.add_parser("emit-speed", help="generate a wheel setting offline")
    for name in ("probe", "stop", "drive", "speed"):
        command = commands.add_parser(name)
        command.add_argument("host", type=lan_address)
        command.add_argument("--port", type=port_number, default=80)
        if name == "drive":
            command.add_argument("direction", choices=("forward", "reverse", "left", "right"))
            command.add_argument("--seconds", type=drive_time, default=0.4)
        if name == "speed":
            command.add_argument("left", type=wheel_setting)
            command.add_argument("right", type=wheel_setting)
    emit_speed.add_argument("left", type=wheel_setting)
    emit_speed.add_argument("right", type=wheel_setting)
    return parser.parse_args(argv)


def terminate(_signum, _frame):
    raise KeyboardInterrupt


def main(argv=None):
    args = arguments(argv)
    if args.command == "emit":
        print(motion(args.direction).hex(" ").upper())
        return 0
    if args.command == "emit-speed":
        print(speed(args.left, args.right).hex(" ").upper())
        return 0
    try:
        return run_network(args)
    except OSError as error:
        print(f"{args.host}:{args.port}: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, terminate)
    sys.exit(main())
