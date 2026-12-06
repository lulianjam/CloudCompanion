"""Install the official MediaMTX ARMv7 binary alongside the OneCloud app."""
import argparse
from hashlib import sha256
from pathlib import Path
import platform
import shutil
import sys
import tarfile
import tempfile
from urllib.request import urlopen

ASSET = "mediamtx_v1.21.4_linux_armv7.tar.gz"
URL = "https://github.com/bluenviron/mediamtx/releases/download/v1.21.4/" + ASSET
DIGEST = "48a067993e28e409478463dc71d2ee8a82511acebc4956f685ecfeda2b0bd9ae"
APP_DIR = Path(__file__).resolve().parent


def install(archive, destination, *, expected=DIGEST, member="mediamtx"):
    digest = sha256()
    with archive.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    if digest.hexdigest() != expected:
        raise ValueError("官方软件包的 SHA-256 校验失败")
    with tempfile.TemporaryDirectory(prefix=".mediamtx-", dir=destination.parent) as build:
        executable = Path(build) / destination.name
        with tarfile.open(archive, "r:gz") as bundle:
            with bundle.extractfile(member) as source, executable.open("wb") as target:
                shutil.copyfileobj(source, target)
        executable.chmod(0o755)
        executable.replace(destination)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, help="use an already downloaded official .tar.gz")
    args = parser.parse_args(argv)
    if platform.system() != "Linux" or platform.machine() not in ("armv7l", "armv7"):
        print("请在 ARMv7 Linux OneCloud 上运行此安装程序。", file=sys.stderr)
        return 1
    destination = APP_DIR / "mediamtx"
    try:
        with tempfile.TemporaryDirectory(prefix="cloudcar-download-") as folder:
            archive = args.archive
            if archive is None:
                local = APP_DIR / ASSET
                if local.is_file():
                    archive = local
                else:
                    archive = Path(folder) / ASSET
                    print("正在下载 MediaMTX ARMv7 官方包（约 31 MB）…", flush=True)
                    with urlopen(URL, timeout=20) as response, archive.open("wb") as out:
                        shutil.copyfileobj(response, out)
            install(archive, destination)
    except (OSError, ValueError, tarfile.TarError) as error:
        print(f"安装失败：{error}", file=sys.stderr)
        print(f"可在电脑上下载官方包并复制到盒子，再用 --archive 指定文件。\n{URL}", file=sys.stderr)
        return 1
    print(f"MediaMTX 已安装到 {destination}")
    print("用 ./mediamtx --version 检查这台盒子能否运行。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
