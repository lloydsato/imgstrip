#!/bin/sh
# Rewrite requirements.lock: the exact libraries, with hashes, that go into the .deb and .rpm.
# Needs uv. Versions already in the lock are kept; pass --upgrade to move to the newest ones.
set -eu
cd "$(dirname "$0")/../.."
uv pip compile pyproject.toml --extra c2pa --extra record --generate-hashes --universal --python-version 3.13 \
    --custom-compile-command packaging/linux/lock.sh -o packaging/linux/requirements.lock "$@"
