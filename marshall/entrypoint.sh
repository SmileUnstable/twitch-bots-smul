#!/bin/sh
set -eu

mkdir -p /data
if [ ! -f /data/commands.json ]; then
  cp /defaults/commands.json /data/commands.json
fi
if [ ! -f /data/gad-grades.json ]; then
  cp /defaults/gad-grades.json /data/gad-grades.json
fi

exec "$@"
