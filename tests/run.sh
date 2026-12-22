#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
umask 077
exec env -i PATH=/usr/bin:/bin TMPDIR="${TMPDIR:-$PWD}" /usr/bin/python3 -I -B tests/isolated.py
