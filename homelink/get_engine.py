"""Runs while the app is being built: fetch llama.cpp's own release and keep only the parts HomeLink uses."""
import hashlib
import io
import os
import platform
import re
import sys
import tarfile
import time
import urllib.request

TARGET = "/usr/local/lib/homelink-ai"
BUILD = "b13710"
FILES = {  # sha256 of the official release files
    "x86_64": ("x64", "6ba5cdcfdaba4168a839c376a87619314eaa0fa2722d8e2653572556d8387c1c"),
    "aarch64": ("arm64", "e589a316a56925268b60adb13f9516f9f0a1d737b3175d5050fd1c925c70b8d8"),
}
KEEP = re.compile(r"llama-server|LICENSE.*|lib(ggml|ggml-base|ggml-cpu-[a-z0-9._]+|llama|llama-common|llama-server-impl|mtmd)\.so(\.[0-9.]+)?")


def main() -> None:
    name, digest = FILES[platform.machine()]
    url = f"https://github.com/ggml-org/llama.cpp/releases/download/{BUILD}/llama-{BUILD}-bin-ubuntu-{name}.tar.gz"
    data = b""
    for turn in range(6):
        try:
            with urllib.request.urlopen(url, timeout=60) as reply:
                data = reply.read()
            break
        except OSError as err:
            if turn == 5:
                sys.exit(f"The AI engine couldn't be downloaded: {err}")
            time.sleep(5 * (turn + 1))
    if hashlib.sha256(data).hexdigest() != digest:
        sys.exit("The AI engine isn't the file HomeLink expects. Nothing was installed.")
    os.makedirs(TARGET, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        for member in tar.getmembers():
            member.name = os.path.basename(member.name)
            if (member.isfile() or member.issym()) and KEEP.fullmatch(member.name):
                tar.extract(member, TARGET, filter="data")
    print("AI engine", BUILD, "is in place")


if __name__ == "__main__":
    main()
