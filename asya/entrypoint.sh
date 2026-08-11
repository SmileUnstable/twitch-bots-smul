#!/bin/sh
set -eu

mkdir -p /data
if [ ! -f /data/commands.json ]; then
  cp /defaults/commands.json /data/commands.json
fi

exec "$@"
