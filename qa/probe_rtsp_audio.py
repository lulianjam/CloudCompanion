"""Print stream metadata for the two camera paths without logging URLs or stderr."""
import argparse
import getpass
import json
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "apps/CloudCompanion-OneCloud_audio"))
from camera import rtsp_url
from cloudcar_web import private_address


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--car", required=True, type=private_address)
    parser.add_argument("--port", type=int, default=554)
    parser.add_argument("--user", default="admin")
    parser.add_argument("--no-auth", action="store_true")
    parser.add_argument("--ffprobe", default="ffprobe")
    args = parser.parse_args()
    password = "" if args.no_auth else getpass.getpass("RTSP password: ")
    all_ok = True
    for path in ("/cam1/h264", "/cam1/h264-1"):
        url = rtsp_url(args.car, args.port, path, args.user if password else "", password)
        try:
            result = subprocess.run(
                [args.ffprobe, "-v", "error", "-rtsp_transport", "tcp", "-of", "json",
                 "-show_entries", "stream=codec_type,codec_name,sample_rate,channels", url],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                timeout=10, check=True,
            )
            print(path, json.dumps(json.loads(result.stdout)["streams"]))
        except subprocess.TimeoutExpired:
            print(path, "timeout")
            all_ok = False
        except (OSError, subprocess.CalledProcessError, ValueError, KeyError):
            print(path, "probe failed")
            all_ok = False
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
