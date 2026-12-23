#!/bin/sh
set -eu
cd "$(dirname "$0")"
case "${1:-}" in
    ''|*[!A-Za-z0-9.-]*|.*|*..*|*.) echo "Usage: $0 relay.example.org" >&2; exit 2 ;;
esac
export FRIENDS_DOMAIN="$1"
docker compose version >/dev/null
umask 077
mkdir -p state
if [ ! -e owner.key ]; then
    if [ -e state/relay.db ]; then
        echo 'Restore the original owner.key for this database.' >&2
        exit 1
    fi
    (set -C; od -An -N32 -tx1 /dev/urandom | tr -d ' \n' > owner.key)
fi
test "$(wc -c < owner.key)" -eq 64
chmod 600 owner.key
chmod 700 state
docker compose up -d
printf '%s\n' 'Store owner.key securely. Never send it to guests.'
