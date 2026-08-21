#!/usr/bin/env bash
set -euo pipefail

test -x /server/valheim_server.x86_64
mkdir -p /data

export DOORSTOP_ENABLED=1
export DOORSTOP_TARGET_ASSEMBLY=/server/BepInEx/core/BepInEx.Preloader.dll
export LD_LIBRARY_PATH="/server/doorstop_libs:/server/linux64:${LD_LIBRARY_PATH:-}"
export LD_PRELOAD="libdoorstop_x64.so${LD_PRELOAD:+:$LD_PRELOAD}"
export SteamAppId=892970
export LANG=C.UTF-8
export LC_ALL=C.UTF-8

args=(
  -nographics
  -batchmode
  -name "$VALHEIM_SERVER_NAME"
  -port "$VALHEIM_PORT"
  -world "$VALHEIM_WORLD_NAME"
  -password "$VALHEIM_SERVER_PASSWORD"
  -public "$VALHEIM_PUBLIC"
  -savedir /data
)

if [[ "${VALHEIM_CROSSPLAY,,}" == "true" ]]; then
  args+=(-crossplay)
fi

exec /server/valheim_server.x86_64 "${args[@]}"
