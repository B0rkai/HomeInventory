# Live deployment on borkai-server

The live app (users see it as **Spájz**) is one Docker container: the API, which also
serves the built web client. Phones reach it as the Tailscale Service `svc:spajz`,
`https://spajz.tail61796b.ts.net`. The dev servers are separate; see `dev/README.md`.

| What | Where |
|---|---|
| Live checkout (built from GitHub, detached at the deployed commit) | `~/homeinventory-live` |
| Database | `~/.local/share/homeinventory/homeinventory.db` |
| Push key (VAPID, made on first use) | `~/.local/share/homeinventory/vapid-private.pem` |
| Backups (other disk) | `/mnt/storage/backups/homeinventory/` |
| Container port (tailnet, behind `tailscale serve`) | `127.0.0.1:8100` |
| Admin pages on the home LAN (HTTPS, Admin's password) | `https://192.168.1.100:8243` |
| The LAN's TLS certificate and home CA (shared with the server's other LAN apps) | `~/.config/lan-tls/` |

## Deploy

Only pushed commits deploy. From any checkout:

```bash
deploy/deploy.sh            # origin/main
deploy/deploy.sh <ref>      # e.g. a tag, or an older commit to roll back to
```

It checks out the commit in `~/homeinventory-live`, builds the image, backs the
database up (`...-pre-deploy.db`), starts the new container, which migrates the
database on start, and waits for it to report healthy.

Rolling back code is `deploy/deploy.sh <older commit>`; rolling back a migration
also needs the matching pre-deploy backup restored (below), since migrations
only go forward here.

## First-time setup (done once)

```bash
mkdir -p /mnt/storage/backups/homeinventory
deploy/deploy.sh
tailscale serve --service=svc:spajz --https=443 http://127.0.0.1:8100
systemctl --user link ~/homeinventory-live/deploy/homeinventory-backup.{service,timer}
systemctl --user enable --now homeinventory-backup.timer
```

The container restarts on its own after a reboot (`restart: unless-stopped`).

## Admin pages

The desktop admin pages are on the LAN at `https://192.168.1.100:8243` (set by
`HOMEINVENTORY_LAN_ADDRESS` in `deploy.sh`; the address needs a DHCP reservation, or
the containers can't start). The old `http://192.168.1.100:8200` redirects there.
A second container, `lan` (Caddy, `Caddyfile`), serves them over HTTPS with the LAN's
own certificate from `~/.config/lan-tls/` (`HOMEINVENTORY_LAN_TLS`), which names the
address and `borkai-server`; the app's admin port itself is reachable only from it.
A browser trusts the certificate once the home CA there, `ca.crt`, is installed on
its machine (the one Persely uses, so a desktop that opens Persely without a warning
already has it). A new certificate takes effect after `docker restart homeinventory-lan-1`. Requests there act only as the Admin user, who logs in
with a password. Set or change it (this logs every browser out):

```bash
docker exec -it homeinventory-app-1 python -m homeinventory.admin
```

Over the tailnet the same pages are at `https://spajz.tail61796b.ts.net/#/admin`, as
oneself.

## Backups

Daily at 03:40 (and before every deploy) `backup.sh` takes an online SQLite backup,
checks its integrity and keeps the newest 60. By hand: `deploy/backup.sh`.
It also copies the push key next to the backups (`vapid-private.pem`); restore it
with the database, or every phone has to turn notifications on again.

Restore (stops the app for a moment):

```bash
cd ~/homeinventory-live
docker stop homeinventory-app-1
cp /mnt/storage/backups/homeinventory/<backup>.db ~/.local/share/homeinventory/homeinventory.db
rm -f ~/.local/share/homeinventory/homeinventory.db-{wal,shm}
deploy/deploy.sh <commit that matches the backup's schema>
```

## Look around

```bash
docker ps --filter name=homeinventory-app-1
docker logs -f homeinventory-app-1
git -C ~/homeinventory-live log -1 --oneline     # the deployed commit
systemctl --user list-timers homeinventory-backup.timer
```
