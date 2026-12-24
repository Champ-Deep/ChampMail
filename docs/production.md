# Running it in production

Needs a Linux server of its own with Docker, a fixed IPv4 address, a DNS A record for its name (no AAAA record), and these ports:

| Direction | Port | For |
|---|---|---|
| In | 80, 443 | The API over HTTPS. Port 80 only gets the certificate and redirects. |
| Out | 443, 53 | Certificates, the client, Cloudflare, DNS checks, Microsoft and Google sign-in |
| Out | 465, 587, 993 | The mail servers of the connected mailboxes |

Caddy takes ports 80 and 443, so nothing else on the server can use them.

## Start

The commands on this page run in the repository and use this short name:

```sh
C="docker compose -f deploy/compose.yaml --env-file .env"
```

```sh
cp deploy/env.example .env && chmod 600 .env   # then fill it in
$C up -d --build --wait
curl https://<SITE>/readyz                     # {"status":"ok"}
```

It sends an email only when the client asks for one.

## Who can reach what

- Only Caddy is open to the internet. The database and Redis have no open port.
- `/api/v1` needs the API key and an address in `CLIENT_IPS`. Anyone else gets a 404.
- `/api/v1/events/internal` and `/api/v1/webhooks/inboxkit` are open to any address and check their own secret.
- `/readyz` is open, for an uptime check. It answers 503 while the database or Redis is down. The API's docs pages are closed.

After a change to `.env`, run the `up` command again.

## Backups

The `backup` service copies the database when it starts and then once a day, to `BACKUP_DIR` (`backups/`), and keeps 14 days.
`$C ps` shows it as unhealthy when the newest copy is older than 26 hours.

The copies are on the same server, so copy that folder to another place each day. They hold personal data.
Keep `EMAIL_ENCRYPTION_KEY` and `TRACKING_SECRET` in a third place: without the first, the mailbox logins in a backup cannot be read.

The folder must belong to root: `sudo chown root: backups`. Otherwise the log says "backup failed".

To put a copy back:

```sh
$C stop api worker backup
$C run --rm --no-deps -T --entrypoint sh backup /restore.sh <name>.dump && $C up -d --wait
```

A wrong name or a broken copy changes nothing: the command stops with an error, and `$C up -d --wait` goes on with the database as it was.
After a restore the old database stays beside the new one, under the name the command prints. Once someone has checked the result, remove it:
`$C exec postgres dropdb -U champmail <that name>`.

Emails sent after the copy was made are unknown to it. Before the client sends again, check that it does not ask for those a second time.

## Update

```sh
$C restart backup          # a fresh copy first
$C logs --tail 1 backup    # "saved", with the time of just now (UTC) in the name
git pull && $C up -d --build --wait
```

Database changes run when `api` starts. The API is away for a few seconds, and the client tries again.
