# ChampMail

A self-hosted service that sends email for another application, through mailboxes you own, and keeps an eye on the domains they send from.

It has an HTTP API and no screens of its own. Your application decides who gets which email. ChampMail picks the mailbox, keeps to its limits, sends, and reports back what happened.

## What it does

- **Sends** through your mailboxes over SMTP, each with its own daily limit and a pause between emails. An idempotency key keeps a repeated request from sending twice.
- **Connects mailboxes** with a password, or by signing in with Microsoft or Google. A domain has to be proven first, with a DNS record. It can also order domains and mailboxes from InboxKit, which costs money and needs your own contact details.
- **Reads bounces and delivery reports** in the mailbox that sent the email.
- **Checks domains every day**: SPF, DKIM, DMARC, blocklists, bounce rate, DMARC reports and, if set up, Google Postmaster Tools.
- **Tracks opens, clicks and opt-outs**, with an optional Cloudflare Worker on the sending domain (`edge/`).
- **Tells your application** about each event. It keeps trying for about half a day, and stops at once if the application answers that the event itself is wrong.

## Run it on your machine

You need Docker.

```sh
cp .env.example .env
sed -i.bak "s/^EMAIL_ENCRYPTION_KEY=.*/EMAIL_ENCRYPTION_KEY=$(openssl rand -hex 32)/; s/^TRACKING_SECRET=.*/TRACKING_SECRET=$(openssl rand -hex 32)/" .env
docker compose up -d --build --wait
curl http://localhost:8010/healthz
```

The API's docs are at http://localhost:8010/docs. **A mailbox you connect sends real email, also from your machine.** The bundled Mailpit, a mail server that only collects, is there for the tests. The second line makes the two keys it needs to start. While `CHAMPMAIL_API_KEY` is empty, the API asks for no key, so set one before anyone else can reach it.

For a server, follow [docs/production.md](docs/production.md).

## Tests

They need Python 3.12, PostgreSQL and Redis.

```sh
cd backend
pip install -r requirements-dev.txt
export TEST_DATABASE_URL=postgresql+psycopg://user:password@localhost:5432/champmail_test
export DATABASE_URL=$TEST_DATABASE_URL REDIS_URL=redis://localhost:6379/0
pytest
```

Tests that need a database are skipped without `TEST_DATABASE_URL`, and those that need a mail server without its address. `.github/workflows/ci.yml` lists every setting. The Worker has its own tests: `pnpm test` in `edge/`.

## Read more

- [Your own mailboxes](docs/own-mailboxes.md), and signing in with Microsoft or Google
- [How a send is claimed and limited](docs/send-dispatch.md)
- [Events to your application](docs/outbound-events.md)
- [Test sends while a domain is paused](docs/canary.md)
- [DMARC reports](docs/dmarc.md)
- [The tracking Worker](edge/README.md)
