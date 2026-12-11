#!/bin/sh
set -eu

DOWNLOAD_DIR="${LMD_DOWNLOAD_DIR:-/data/downloads}"
mkdir -p "$DOWNLOAD_DIR" /data/work /data/thumbnails

if [ "$(id -u)" = "0" ]; then
  chown lightmedia:lightmedia /data
  chown lightmedia:lightmedia "$DOWNLOAD_DIR" /data/work /data/thumbnails
  exec gosu lightmedia:lightmedia "$@"
fi

exec "$@"

