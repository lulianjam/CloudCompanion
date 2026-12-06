"""OneCloud sender for the original EasyConfig Wi-Fi provisioning protocol."""
import ipaddress
import itertools
import socket
import subprocess
import threading
import time

KEY = bytes((52, 42, 7, 44, 28, 57, 60, 86, 32, 44, 9, 47, 27, 96, 54, 49))
INTERVAL = 0.010
WINDOW = 60


def encrypted_password(password, openssl):
    if not password:
        return bytes(16)
    padded = password + bytes(-len(password) % 16)
    return subprocess.run(
        [openssl, "enc", "-aes-128-ecb", "-nosalt", "-nopad", "-K", KEY.hex()],
        input=padded, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        check=True, timeout=3,
    ).stdout


def packets(ciphertext):
    for size in (20, 2, 20, 2):
        yield ("228.4.5.6", 12345), bytes(size)
    for offset in range(0, len(ciphertext), 2):
        address = f"228.{offset // 2 + 1}.{ciphertext[offset]}.{ciphertext[offset + 1]}"
        yield (address, 12345), bytes(150)
    yield (address, 12345), bytes(30)


def discovery_result(packet, sender):
    if len(packet) < 44 or packet[42] != len(packet) - 43 or packet[42] > 127:
        return None
    address = ipaddress.IPv4Address(packet[32:36])
    if str(address) != sender or not address.is_private or address.is_loopback:
        return None
    try:
        identifier = packet[43:].decode("utf-8")
    except UnicodeError:
        return None
    if not identifier.isprintable():
        return None
    return {"ip": str(address), "device": identifier}


def provision(source_ip, password, openssl, expected_id):
    sequence = tuple(packets(encrypted_password(password, openssl)))
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as multicast, \
            socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as discovery:
        multicast.bind((source_ip, 25001))
        multicast.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(source_ip))
        multicast.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)
        discovery.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        discovery.bind(("", 25000))
        now = time.monotonic()
        next_discovery = now + len(sequence) * INTERVAL
        deadline = now + WINDOW
        for address, payload in itertools.cycle(sequence):
            now = time.monotonic()
            if now >= deadline:
                return None
            multicast.sendto(payload, address)
            if now >= next_discovery:
                discovery.sendto(b"@LT_EASY_DEVICE@", ("255.255.255.255", 55555))
                next_discovery = now + 1
            until = min(deadline, time.monotonic() + INTERVAL)
            while (remaining := until - time.monotonic()) > 0:
                discovery.settimeout(remaining)
                try:
                    packet, sender = discovery.recvfrom(1200)
                except socket.timeout:
                    break
                result = discovery_result(packet, sender[0])
                if result and (not expected_id or result["device"] == expected_id):
                    return result


class WifiSetup:
    def __init__(self, source_ip, openssl):
        self.source_ip = source_ip
        self.openssl = openssl
        self.lock = threading.Lock()
        self.state = {"state": "idle"}

    def status(self):
        with self.lock:
            return self.state.copy()

    def start(self, password, expected_id):
        if not isinstance(password, str) or not isinstance(expected_id, str) or len(expected_id) > 127:
            raise ValueError
        password = password.encode("utf-8")
        if len(password) > 128:
            raise ValueError
        with self.lock:
            if self.state["state"] == "running":
                return False
            self.state = {"state": "running"}
            threading.Thread(target=self.run, args=(password, expected_id), daemon=True).start()
        return True

    def run(self, password, expected_id):
        try:
            result = provision(self.source_ip, password, self.openssl, expected_id)
            state = {"state": "discovered", **result} if result else {"state": "timeout"}
        except (OSError, subprocess.SubprocessError):
            state = {"state": "error"}
        with self.lock:
            self.state = state
