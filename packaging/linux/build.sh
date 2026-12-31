#!/bin/sh
# Build the imgstrip .deb and .rpm for the machine this runs on (x86-64 or arm64) into dist/.
#
# The packages carry their own Python and libraries under /opt/imgstrip, because distributions do not ship the
# versions imgstrip needs.  Needs curl, sha256sum, tar and nfpm (set NFPM=/path/to/nfpm if it is not on PATH).
set -eu
umask 022

# The bundled interpreter: https://github.com/astral-sh/python-build-standalone
# To update it, change these four lines; the checksums are in the release's SHA256SUMS.
PY_VERSION=3.13.18
PY_RELEASE=20261215
PY_SHA_X86_64=ff74eb4cbfedf13968cb04545b4626bbcd1c05bf976f7dbaa625cb5143ef44b7
PY_SHA_AARCH64=6ba18019c976442543df14609e3c8d32943a85dff417900cea3fc9290a61748d
PY_MIRROR=${PY_MIRROR:-https://github.com/astral-sh/python-build-standalone/releases/download}

# The oldest glibc the packages run on; nfpm.yaml declares the same number.  c2pa-python sets it: its library needs
# 2.34 although the wheel is tagged manylinux_2_28, which is why the finished tree is checked below.
GLIBC_MINOR=34

case $(uname -m) in
    x86_64) machine=x86_64 arch=amd64 sha=$PY_SHA_X86_64 ;;
    aarch64 | arm64) machine=aarch64 arch=arm64 sha=$PY_SHA_AARCH64 ;;
    *) echo "unsupported machine: $(uname -m)" >&2; exit 1 ;;
esac

here=$(cd "$(dirname "$0")" && pwd)
root=$(cd "$here/../.." && pwd)
work=${root:?}/build/linux-$arch
cache=$root/build/cache
dist=$root/dist
stage=$work/stage
nfpm=${NFPM:-nfpm}
command -v "$nfpm" >/dev/null || { echo "nfpm not found: see packaging/linux/README.md" >&2; exit 1; }
version=$(sed -n 's/^__version__ = "\(.*\)"$/\1/p' "$root/src/imgstrip/__init__.py")

rm -rf "${work:?}"
mkdir -p "$stage/opt/imgstrip" "$work/source" "$work/wheel" "$cache" "$dist"
# An earlier version left here would be picked up by test-install.sh along with, or instead of, the new one.
rm -f "$dist"/imgstrip_*_"$arch".deb "$dist"/imgstrip-*."$machine".rpm

tarball=cpython-$PY_VERSION+$PY_RELEASE-$machine-unknown-linux-gnu-install_only_stripped.tar.gz
# Only a complete, checked download gets the final name, so an interrupted one is not taken for the real file next time.
if ! echo "$sha  $cache/$tarball" | sha256sum -c - 2>/dev/null; then
    curl -fsSL -o "$cache/$tarball.part" "$PY_MIRROR/$PY_RELEASE/$tarball"
    echo "$sha  $cache/$tarball.part" | sha256sum -c -
    mv "$cache/$tarball.part" "$cache/$tarball"
fi
tar -xzf "$cache/$tarball" -C "$stage/opt/imgstrip" --no-same-owner

home=$stage/opt/imgstrip/python
python=$home/bin/python3
minor=${PY_VERSION%.*}
lib=$home/lib/python$minor
site=$lib/site-packages

# Only wheels that run on the oldest supported glibc, whatever the build machine has.
platforms="--platform manylinux2014_$machine"
n=$GLIBC_MINOR
while [ "$n" -ge 17 ]; do
    platforms="$platforms --platform manylinux_2_${n}_$machine"
    n=$((n - 1))
done
# shellcheck disable=SC2086  # one word per --platform option
"$python" -I -B -m pip install --no-compile --require-hashes --only-binary=:all: --target "$site" \
    $platforms -r "$here/requirements.lock"

# Build from a copy, so that nothing left in the checkout's build/ directory can end up in the wheel.
cp -R "$root/pyproject.toml" "$root/README.md" "$root/LICENSE" "$root/src" "$work/source/"
find "$work/source" \( -name __pycache__ -o -name '*.egg-info' \) -prune -exec rm -rf {} +
"$python" -I -B -m pip wheel --no-deps --wheel-dir "$work/wheel" "$work/source"
"$python" -I -B -m pip install --no-compile --no-deps --target "$site" --upgrade "$work"/wheel/imgstrip-*.whl

# Leave out what imgstrip never uses: pip, the Tk GUI toolkit, headers, the helper programs, and the shared libpython
# (the interpreter has it built in).
"$python" -I -B -m pip uninstall --yes pip
rm -rf "${site:?}/bin" "${home:?}/include" "${home:?}/share" \
    "${lib:?}/ensurepip" "${lib:?}/idlelib" "${lib:?}/tkinter" "${lib:?}/turtledemo" "${lib:?}"/config-* \
    "${lib:?}"/lib-dynload/_tkinter* "${home:?}"/lib/libtcl* "${home:?}"/lib/libtk* \
    "${home:?}"/lib/tcl* "${home:?}"/lib/tk* "${home:?}"/lib/itcl* "${home:?}"/lib/thread* "${home:?}"/lib/pkgconfig \
    "${home:?}"/lib/libpython*
find "${home:?}/bin" -mindepth 1 ! -name python ! -name python3 ! -name "python$minor" -delete
# These record where on the build machine the wheel came from.
find "${site:?}" -name direct_url.json -delete

# -B above keeps the build from leaving bytecode that names the staging directory.
# /opt is read-only to users, so compile now; unchecked-hash pyc files stay valid whatever the file times say.
"$python" -I -B -m compileall -q -f -j 0 --invalidation-mode unchecked-hash -s "$stage" -p / "$home/lib"
chmod -R u+rwX,go+rX,go-w "${stage:?}"

if grep -rqF "$work" "$stage"; then
    echo "the build directory leaked into the package:" >&2
    grep -rlF "$work" "$stage" >&2
    exit 1
fi
newest=$(find "$stage" -type f \( -name '*.so*' -o -name "python$minor" \) -exec cat {} + |
    grep -aoE 'GLIBC_2\.[0-9]+' | sort -uV | tail -n 1)
echo "newest glibc symbol in the package: $newest (limit GLIBC_2.$GLIBC_MINOR)"
[ "${newest#GLIBC_2.}" -le "$GLIBC_MINOR" ] || exit 1

cp "$here/nfpm.yaml" "$here/imgstrip" "$here/imgstrip-web" "$here/imgstrip-web.desktop" "$here/postrm" "$work/"
cp "$root/src/imgstrip/web/static/favicon.svg" "$work/imgstrip.svg"
cat "$here/copyright" "$root/LICENSE" >"$work/copyright"

cd "$work"
for format in deb rpm; do
    VERSION=$version ARCH=$arch "$nfpm" package --config nfpm.yaml --packager "$format" --target "$dist/"
done
