# Self-host the friends relay

Run just the relay on a Linux VPS. Each installation has its own owner, invite tree, queue and credentials. Only the owner sets this up: friends paste an invitation under Personal → Friends in their own rooms and connect to this relay. No service is provided for people who clone this repository. The client is an isolated **test station** with simulated agent availability and a deterministic draft generator. It never opens your regular agent sessions.

## Deploy

Use a fresh host with Docker Engine and the [Compose plugin](https://docs.docker.com/compose/install/linux/). Point a dedicated public DNS name at it. Allow inbound TCP ports 80 and 443 and leave them free for [Caddy HTTPS](https://caddyserver.com/docs/automatic-https). From the repository root replace the example domain and run

```sh
./contrib/friends-relay/deploy.sh relay.example.org
```

The command creates a private owner key once and starts a separate Compose project named `rooms-friends`. The Python queue listens only on loopback inside the containers' shared network namespace. Caddy publishes only the HTTPS API at `POST /v1`. It needs outbound access to obtain and renew certificates. Verify with `FRIENDS_DOMAIN=relay.example.org docker compose -f contrib/friends-relay/compose.yaml ps` and the corresponding `logs https`. A GET on the root returns 404. The script starting containers does not imply DNS or certificate issuance succeeded.

Protect `contrib/friends-relay/owner.key`. Transfer a copy privately to the owner's workstation with mode 0600. Never send it to friends. Back up this key and `contrib/friends-relay/state/` together with the service stopped. Re-running the command retains them. To stop use `FRIENDS_DOMAIN=relay.example.org docker compose -f contrib/friends-relay/compose.yaml down`. Keep the certificate volume. Do not bind a second service to the same ports.

## Connect your own rooms

Only the relay owner does this. Before the core first starts with Friends, put two files in `friends/` inside the rooms data folder (`data/` by default): `owner.key`, a copy of the relay's owner key with mode 0600, and `config.json`:

```json
{"name": "Alice", "origin": "https://relay.example.org"}
```

Restart the core, open Personal → Friends, choose your contact assistant and press 邀請朋友. Send the link privately. Your friend pastes it under Personal → Friends in their own rooms and needs neither file.

## Try it

- Local loopback demo on Linux with Python 3.11+, cryptography 40+, libsodium and libseccomp2: `python3 -m rooms.friends.lab`. Use only the two printed local URLs and keys. Nothing connects to a cloud relay.
- Run just the relay tests on Linux or macOS with Python 3.11+ and SQLite: `python3 -m unittest tests.test_friends_relay`. No Docker or external packages needed. The isolated draft worker needs Linux seccomp. If unavailable, letters stay in the inbox.
- For a separate test station on each Linux computer use the same trusted HTTPS origin and a new private folder. Start these in the respective repository roots. Only the owner adds the key file argument.

```sh
python3 -m rooms.friends.station --origin https://relay.example.org --name Alice --data ~/.friends-test --owner-file ~/owner.key
python3 -m rooms.friends.station --origin https://relay.example.org --name Bob --data ~/.friends-test
```

Each station serves its own page at `http://127.0.0.1:18781/friends`. Open the printed address and enter the **local** key. The host chooses 邀請朋友, copies the one-use link and sends it privately. The guest opens it on the computer running their station, accepts, then both compare codes over a trusted channel. The link points at the guest's loopback page. It cannot change the relay origin. Keep the same folder on restart. Losing it requires a new pairing. Station names and the invitation tree are visible to the relay owner. The owner can inspect 中繼使用名單 and revoke a member, including descendants by default. Revocation prevents further relay access but cannot remove already delivered copies.

Treat this as a small private pilot. Put resource and request limits at the network edge before inviting others. It has no public account signup, automatic key recovery or production agent integration.

## Private tailnet

This alternative uses Linux host networking. The relay binds only to host loopback on port 18786. Tailscale Serve forwards HTTPS on a separate tailnet port. Both clients need access to this endpoint. Leave public ports and firewall rules unchanged.

On a tailnet host with Docker Compose, first check `tailscale serve status`, listening sockets and existing Compose projects. Use a new private directory and an unused project name and ports. For a fresh install, run these commands as root from the repository root. Stop on any error.

```sh
(
  set -eu
  umask 077
  mkdir /opt/rooms-friends-relay
  cp rooms/friends/relay.py /opt/rooms-friends-relay/
  cp contrib/friends-relay/compose.tailnet.yaml /opt/rooms-friends-relay/compose.yaml
  cd /opt/rooms-friends-relay
  mkdir state
  python3 -c 'import secrets; open("owner.key", "x").write(secrets.token_hex(32))'
  docker compose up -d
  test "$(curl -sS -o /dev/null -w '%{http_code}' -H 'Content-Type: application/json' -d '{}' http://127.0.0.1:18786/v1)" = 403
  tailscale serve --bg --https=8443 http://127.0.0.1:18786
  tailscale serve status
)
```

Set the HTTPS origin including port 8443 in the owner's `friends/config.json`. Invited cores take it from the invitation. Keep `owner.key` private (root, 0600). A member needs an invitation and its own local credential. Never put the owner key in a link, command argument or log. Keep the original key with its database for recovery.

To stop only this installation, verify the mapping and run the following. The key and state directory remain intact.

```sh
cd /opt/rooms-friends-relay
tailscale serve --https=8443 off
docker compose down
```
