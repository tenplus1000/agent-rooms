#!/bin/sh
# First install only. The working directory will hold the state and the key.
set -eu
umask 077
src=$(CDPATH='' cd "$(dirname "$0")/../.." && pwd -P)
home=$(pwd -P)
case "$home/" in "$src/"*) echo 'Choose a private directory outside the source tree.' >&2; exit 2;; esac
case "$home" in *[!a-zA-Z0-9_./-]*) echo 'Choose a simple absolute path.' >&2; exit 2;; esac
case "${1-}" in ''|*[!a-z0-9_-]*|[-_]*|agent-rooms) echo 'Usage: install.sh NEW_PROJECT PORT USER_ID DISPLAY_NAME' >&2; exit 2;; esac
case "${2-}" in ''|*[!0-9]*|0*) exit 2;; esac
[ "$2" -gt 1024 ] && [ "$2" -lt 65536 ] && [ "$2" != 8775 ] && [ "$2" != 8776 ] || exit 2
case "${3-}" in ''|*[!a-z0-9_.-]*) echo 'Use a lowercase user ID.' >&2; exit 2;; esac
[ -n "${4-}" ] || exit 2
[ -z "$(ls -A)" ] && [ "$(stat -c %a .)" = 700 ] && [ "$(stat -c %u .)" = "$(id -u)" ] || {
    echo 'Expected an empty directory owned by you with mode 700.' >&2
    exit 1
}
case "${DOCKER_CONFIG-}" in ''|/*) ;; *) echo 'Use an absolute DOCKER_CONFIG.' >&2; exit 2;; esac
docker compose version >/dev/null
containers=$(docker ps -aq --filter "label=com.docker.compose.project=$1")
networks=$(docker network ls -q --filter "label=com.docker.compose.project=$1")
images=$(docker image ls -q "$1-core:latest")
[ -z "$containers$networks$images" ] || { echo 'Project already exists.' >&2; exit 1; }
uid=$(id -u)
gid=$(id -g)
if [ "$uid" = 0 ]; then uid=65534; gid=65534; fi
mkdir -m 700 data
if [ "$(id -u)" = 0 ]; then chown "$uid:$gid" data; fi
python3 - "$home" "$uid" "$gid" "$2" "$3" "$4" "$src" "$1" <<'PY'
import os
import shlex
import sys

home, uid, gid, port, user, name, src, project = sys.argv[1:]
with open("cloud.env", "x") as f:
    for k, v in zip(("HOME","UID","GID","PORT","USER","NAME","LANG","TZ","OWNER"),
                    [home, uid, gid, port, user, name] + [os.getenv("CLOUD_"+k,"") for k in ("LANG","TZ","OWNER")]):
        if any(c in v for c in "'\\\r\n\0"):
            sys.exit("Unsupported configuration character")
        print(f"CLOUD_{k}='{v}'", file=f)
with open("compose", "x") as f:
    print("#!/bin/sh\nset -eu", file=f)
    print("cd", shlex.quote(home), file=f)
    if os.getenv("DOCKER_CONFIG"):
        print("export DOCKER_CONFIG=" + shlex.quote(os.environ["DOCKER_CONFIG"]), file=f)
    print("unset CLOUD_HOME CLOUD_UID CLOUD_GID CLOUD_PORT CLOUD_USER CLOUD_NAME CLOUD_LANG CLOUD_TZ CLOUD_OWNER", file=f)
    config = os.path.join(src, "contrib/cloud-core/compose.yaml")
    print("exec docker compose -p", shlex.quote(project), "--env-file cloud.env -f", shlex.quote(config), '"$@"', file=f)
PY
chmod 700 compose
./compose up -d --build --wait --wait-timeout 90
./compose exec -T core python -m rooms.cli key user --user --out /tmp/cloud-user.key
docker cp "$(./compose ps -q core):/tmp/cloud-user.key" ./user.key
chmod 600 user.key
./compose exec -T core rm /tmp/cloud-user.key
echo "Remote API on 127.0.0.1:$2. Protect $home/user.key. Set up tailnet HTTPS separately."
