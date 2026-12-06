#!/usr/bin/env python3
"""Generate pairing QR codes and manage paired browsers on OneCloud."""
import argparse
from datetime import datetime
from pathlib import Path
import sys

from pairing import DEFAULT_DB, INVITE_SECONDS, Pairing, origin


def print_qr(value):
    from qrcode import QRCode

    qr = QRCode(border=4)
    qr.add_data(value)
    pixels = qr.get_matrix()
    if len(pixels) % 2:
        pixels.append([False] * len(pixels))
    shades = (" ", "▀", "▄", "█")
    for upper, lower in zip(pixels[::2], pixels[1::2]):
        line = "".join(shades[top + 2 * bottom] for top, bottom in zip(upper, lower))
        print(f"\x1b[30;47m{line}\x1b[0m")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, default=DEFAULT_DB)
    commands = parser.add_subparsers(dest="command", required=True)
    new = commands.add_parser("new", help="生成一次性配对二维码")
    new.add_argument("url", type=origin)
    new.add_argument("--text-only", action="store_true", help="终端无法显示二维码时只显示链接")
    commands.add_parser("list", help="列出已配对浏览器")
    revoke = commands.add_parser("revoke", help="撤销指定浏览器")
    revoke.add_argument("device")
    args = parser.parse_args()
    pairing = Pairing(args.state)
    if args.command == "new":
        url = pairing.invite(args.url)
        print(f"用手机相机扫描。二维码可用一次，{INVITE_SECONDS // 60} 分钟后过期。")
        if not args.text_only:
            print_qr(url)
        print(url)
    elif args.command == "list":
        for device, label, site, paired, expires in pairing.devices():
            paired_at = datetime.fromtimestamp(paired).strftime("%Y-%m-%d %H:%M")
            expires_at = datetime.fromtimestamp(expires).strftime("%Y-%m-%d %H:%M")
            print(f"{device}  {label}  {site}  配对 {paired_at}  到期 {expires_at}")
    elif not pairing.revoke(args.device):
        sys.exit("找不到这个设备编号。")
    else:
        print("配对已撤销。")


if __name__ == "__main__":
    main()
