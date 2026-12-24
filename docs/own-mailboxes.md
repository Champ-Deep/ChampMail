# Mailboxes their owner already has

`POST /api/v1/mailboxes` (X-API-Key) connects a mailbox that InboxKit did not make.

| Field | Meaning |
|---|---|
| `brand_id`, `email` | The brand that may send from it. One domain belongs to one brand. |
| `smtp_host`, `smtp_port` | 587 (STARTTLS) or 465 (TLS). |
| `imap_host`, `imap_port` | 993. Bounces are read from this inbox. |
| `username`, `password` | One login for both servers. The password is encrypted at rest and never returned. |
| `cap` | Emails a day, 1 to 200, default 5. A caller that warms mailboxes up raises it with `PATCH`. |

- ChampMail signs in to both servers first. If either refuses, nothing is stored.
- Sending the same address again replaces its login. It also ends a pause that a wrong password caused, and no other pause.
- 201 returns the mailbox as in `GET /mailboxes`, plus `domain_id`.
- 422 codes: `public_domain`, `smtp_login_failed`, `smtp_unreachable`, `imap_login_failed`, `imap_unreachable`.
- 409 codes: `domain_taken`, `domain_retired`, `mailbox_exists`.

Hosts must be public and must hold a valid certificate for their name. This is checked at connect time, before each
send and before each inbox read. `ALLOW_PRIVATE_MAIL_HOSTS=true` lifts it for a local test stack, and production
refuses to start with it.

ChampMail does not prove that the caller owns the domain. It proves that the mailbox accepts the login.

# Follow-ups in the same thread

`POST /api/v1/send` takes `in_reply_to`: the `message_id` an earlier send returned. It sets `In-Reply-To` and
`References`, so mail apps show the follow-up under the first message.
