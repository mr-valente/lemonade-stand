#!/usr/bin/env bash
set -euo pipefail

: "${XDG_RUNTIME_DIR:=/run/lemonade}"
export XDG_RUNTIME_DIR

mkdir -p "$XDG_RUNTIME_DIR"
chmod 700 "$XDG_RUNTIME_DIR"

# Container backends run on the host's Docker daemon.
if [[ -S /var/run/docker.sock ]]; then
    # A backend outlives a Lemonade that was killed rather than stopped, and
    # keeps its model in memory. Nothing from a previous run is still wanted.
    port=${LEMONADE_PORT:-$(jq -r '.port // empty' "$HOME/.cache/lemonade/config.json" 2>/dev/null || true)}
    stale="name=lemonade-${port:-13305}-"
    docker ps -aq --filter label=ai.lemonade --filter "$stale" | xargs -r docker rm -f >/dev/null || true
    docker network ls -q --filter label=ai.lemonade --filter "$stale" | xargs -r docker network rm >/dev/null || true

    preflight --quiet || true
else
    echo "Container backends are off: /var/run/docker.sock is not mounted."
fi

# Lemonade takes its address and port from config.json, not the environment.
# This image's tools and health check follow LEMONADE_PORT, so when these
# variables are set, hand them to the server too and keep everything agreed.
if [[ ${1##*/} == lemond ]]; then
    if [[ -n ${LEMONADE_PORT:-} ]]; then set -- "$@" --port "$LEMONADE_PORT"; fi
    if [[ -n ${LEMONADE_HOST:-} ]]; then set -- "$@" --host "$LEMONADE_HOST"; fi

    # Zest, the upscaling page, runs beside the server and is restarted if it
    # ever exits, unless it could not start at all (status 78: its port is
    # taken). ZEST_PORT=off leaves it out.
    case ${ZEST_PORT:-13306} in
        0 | off | no | false) ;;
        *) (while true; do
            zest && status=0 || status=$?
            if [[ $status == 78 ]]; then break; fi
            echo "zest: exited with status $status; restarting in 5 seconds"
            sleep 5
        done) & ;;
    esac
fi

exec "$@"
