#!/bin/sh
# Install the package from a directory into a throw-away container, use it as an ordinary user, and remove it again.
#   docker run --rm -v "$PWD/dist:/dist:ro" -v "$PWD/packaging/linux:/t:ro" debian:bookworm sh /t/test-install.sh /dist
set -eu
python=/opt/imgstrip/python/bin/python3

use() {
    echo "running as uid $(id -u)"
    imgstrip --version
    imgstrip-web --version
    imgstrip --self-test
    # The optional parts are in the package too; importing c2pa loads its native library.
    "$python" -I -c 'import c2pa, cryptography'

    "$python" -I -c '
import pillow_heif
from PIL import Image

pillow_heif.register_heif_opener()
exif = Image.Exif()
exif[0x010F] = "SecretCam"
for name in ("a.jpg", "b.heic"):
    Image.new("RGB", (64, 48), (10, 120, 200)).save(name, exif=exif)
'
    mkdir out
    for file in a.jpg b.heic; do
        status=0
        imgstrip --require-sandbox --check "$file" || status=$?
        [ "$status" -eq 3 ] || { echo "expected metadata to be found in $file, got exit $status" >&2; exit 1; }
        imgstrip --require-sandbox -o out "$file"
    done
    imgstrip --require-sandbox --check out/*

    # Every library comes with its licence, in its own directory or in the copyright file.
    "$python" -I -c '
from importlib.metadata import distributions

notes = open("/usr/share/doc/imgstrip/copyright", encoding="utf-8").read()
missing = [
    d.name
    for d in distributions()
    if not any("licen" in str(f).lower() or "copying" in str(f).lower() for f in d.files or ())
    and f"* {d.name} (" not in notes
]
if missing:
    raise SystemExit(f"no licence in the package for: {missing}")
'

    # The web app starts and serves its page.
    imgstrip-web --no-browser --port 8765 >web.log 2>&1 &
    server=$!
    "$python" -I -c '
import re, time, urllib.request

for _ in range(100):
    time.sleep(0.2)
    link = re.search(r"http://127\.0\.0\.1:\d+/", open("web.log").read())  # another port if 8765 is taken
    if link:
        print("web app:", urllib.request.urlopen(link[0], timeout=5).status)
        break
else:
    raise SystemExit("the web app did not start")
'
    kill "$server"
    wait "$server" || true
}

if [ "$1" = --use ]; then
    use
    exit
fi

dist=$1
case $(uname -m) in x86_64) deb=amd64 rpm=x86_64 ;; *) deb=arm64 rpm=aarch64 ;; esac
if command -v apt-get >/dev/null; then
    apt-get update -qq
    apt-get install -y -qq --no-install-recommends "$dist"/imgstrip_*_"$deb".deb >/dev/null
else
    dnf install -y -q --setopt=install_weak_deps=False "$dist"/imgstrip-*."$rpm".rpm
fi

home=$(mktemp -d)
chown 1000:1000 "$home"
# Not every image has su or setpriv, so the bundled Python drops root.
(cd "$home" && HOME=$home "$python" -I -c '
import os, sys

os.setgroups([])
os.setgid(1000)
os.setuid(1000)
os.execvp("sh", ["sh", sys.argv[1], "--use"])
' "$0")

if command -v apt-get >/dev/null; then
    apt-get remove -y -qq imgstrip >/dev/null
else
    dnf remove -y -q imgstrip
fi
if [ -e /opt/imgstrip ]; then
    echo "files left behind in /opt/imgstrip:" >&2
    find /opt/imgstrip | head >&2
    exit 1
fi
[ -d /opt ] || { echo "removing the package removed /opt too" >&2; exit 1; }
echo "PASS"
