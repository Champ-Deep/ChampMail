# Mailboxes their owner already has

`POST /api/v1/mailboxes` (X-API-Key) connects a mailbox that InboxKit did not make.

| Field | Meaning |
|---|---|
| `brand_id`, `email` | The brand that may send from it. One domain belongs to one brand. |
| `smtp_host`, `smtp_port` | 587 (STARTTLS) or 465 (TLS). |
| `imap_host`, `imap_port` | 993. Bounces are read from this inbox. |
| `username`, `password` | One login for both servers. The password is encrypted at rest and never returned. |
| `cap` | Emails a day, 1 to 200, default 5. A caller that warms mailboxes up raises it with `PATCH`. |

- The first mailbox of a domain needs proof that the brand controls the domain. Without it the answer is 422
  `domain_unproven` with `record`: a TXT record (`name`, `value`) to add to the domain's DNS. Then send the same request
  again. Later mailboxes of that domain and new passwords need no record.
- ChampMail signs in to both servers next. If either refuses, nothing is stored.
- Sending the same address again replaces its login. It also ends a pause that a wrong password caused, and no other pause.
- 201 returns the mailbox as in `GET /mailboxes`, plus `domain_id`.
- 422 codes: `public_domain`, `domain_unproven`, `smtp_login_failed`, `smtp_unreachable`, `imap_login_failed`, `imap_unreachable`.
- 409 codes: `domain_taken`, `domain_retired`, `mailbox_exists`. 503 `dns_unavailable`: the domain's DNS did not answer.

## Sign in with Microsoft or Google

The owner signs in at Microsoft or Google instead of typing a password here. ChampMail stores what gets it new access
tokens, encrypted, and the owner can take that back at the provider at any time.

1. `GET /api/v1/mailboxes/sign-in` lists the providers that are set up.
2. `POST /api/v1/mailboxes/sign-in` with `provider`, `brand_id`, `email`, `cap` and `redirect_uri` makes the same checks as
   above and answers `url` and `ticket`. Send the person to `url`, and keep `ticket` in the browser that goes there.
3. The provider sends them back to `redirect_uri` with `code` and `state`. `POST /api/v1/mailboxes/sign-in/finish` with
   those two, `ticket` and `brand_id` connects the mailbox and answers like `POST /mailboxes`. A ticket is good for 15 minutes.

More 422 codes: `sign_in_expired` (start again), `smtp_switched_off` (an administrator switches on Authenticated SMTP for the
mailbox in the Microsoft 365 admin center), `smtp_no_passwords` (Microsoft wants its own sign-in). `sign_in_unavailable`: 422 if the
provider is not set up, 503 if it does not answer.

`POST /api/v1/mailboxes/{id}/imap-login` with `brand_id` gives the brand's own app the IMAP server and an access token, so
that it can read answers there. The token ends within the hour. It works only for a mailbox connected this way: a stored
password is never given out. `GET /api/v1/mailboxes` names the provider in `sign_in`, or null.

If the provider ends a sign-in, the mailbox is paused with `imap_auth_failed` until its owner signs in again. An outage of the
provider or a client secret that ran out pauses nothing: sends wait and the log says why.

**Setting it up.** Register an app once at each provider, with the client's return page as its redirect address
and set the client id and secret:

| Provider | Where | Permissions | Settings |
|---|---|---|---|
| Microsoft | Entra admin center, App registrations, "Accounts in any organizational directory", platform Web | Office 365 Exchange Online, delegated: `SMTP.Send`, `IMAP.AccessAsUser.All`; and `offline_access` | `MICROSOFT_CLIENT_ID`, `MICROSOFT_CLIENT_SECRET` |
| Google | Google Cloud console, OAuth client of type Web application | `https://mail.google.com/` | `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` |

Google calls that permission restricted: an app for people outside your own Workspace needs its verification and a security
assessment each year. Google mailboxes also connect with an app password, without any of this. Microsoft starts to refuse
passwords for sending at the end of January 2027, so its mailboxes need the sign-in.

## Taking a domain away

`POST /api/v1/domains/{id}/release` with a `reason` is for the operator: it takes a domain and its mailboxes away from a
brand, so another brand that proves the domain can connect it. History stays, the stored logins are erased.

The same call clears a domain order that InboxKit never confirmed (`status` is `unconfirmed`, or `ordering` for more than
ten minutes). Such an order may be paid, so the domain cannot be ordered again until someone has looked in InboxKit and
released it. If the order did go through, InboxKit's next event about the domain clears the state by itself; the DNS
records that an order normally creates in Cloudflare are then still missing and have to be added by hand.

Hosts must be public and must hold a valid certificate for their name. This is checked at connect time, before each
send and before each inbox read, and the connection goes to the address that was checked. A server that answers too
slowly is cut off. `ALLOW_PRIVATE_MAIL_HOSTS=true` lifts it for a local test stack, and production
refuses to start with it.

A bounce or delivery report counts only when it arrives in the mailbox that sent the message.

# What became of a send

`GET /api/v1/send/outcome?key=<idempotency key>` answers `state`: `none`, `sending`, `sent`, `failed` or `unknown`, for a
caller that lost the answer to `POST /send`. `sent` comes with the original answer in `response`. It never sends anything.

# Follow-ups in the same thread

`POST /api/v1/send` takes `in_reply_to`: the `message_id` an earlier send returned. It sets `In-Reply-To` and
`References`, so mail apps show the follow-up under the first message.
