# mail2tg

Small SMTP server that forwards incoming mail to Telegram chats via a bot.

Each mail becomes one Telegram message: the subject in bold, followed by the body as plain text (HTML mails are converted to text, subjects are cut at 256 characters and the whole message at Telegram's 4096 character limit). Attachments are ignored.

## Setup

1. Create a bot with [@BotFather](https://t.me/BotFather) (`/newbot`) and note the token.
2. Make sure the bot can write to the target chat:
   - private chat: send the bot any message first
   - group: add the bot to the group
   - channel: add the bot as admin
3. Find the chat ID: send a message in the chat, then

   ```bash
   curl -s "https://api.telegram.org/bot<TOKEN>/getUpdates"
   ```

   and look for `"chat":{"id":...}`. Users have positive IDs, groups negative ones, supergroups and channels start with `-100`.

## Configuration

The config is YAML, embedded in the compose file (see [Running](#running)) or as a separate file. Routing is done by the recipient address (case-insensitive).

```yaml
routes:
  alerts@office.lan: "-1005555555555"
  "@office.lan": "-1001111111111"
  alerts: "-1001234567890"
  backups: "-1009876543210"
  me: "123456789"
default: "123456789"
```

- A route key is a full address (`alerts@office.lan`), a domain (`"@office.lan"`, any address at that domain) or a local part (`alerts`, that name at any domain).
- The most specific match wins: full address, then domain, then local part, then `default`. Above, `alerts@office.lan` goes to `-1005555555555`, `backups@office.lan` to `-1001111111111`, `alerts@home.lan` to `-1001234567890`.
- `default` (optional) is where mail to any other recipient goes. Without `default`, unknown recipients are rejected with `550 No route for recipient`.
- A mail to several recipients that map to the same chat is only sent once.
- Quote chat IDs, domain keys (YAML does not allow an unquoted key starting with `@`) and route names that YAML would read as booleans (`"no"`, `"yes"`, `"on"`, `"off"`). An invalid config makes the container exit on startup with an error in the log (with `restart: unless-stopped` it keeps restarting until fixed).

## Running

`compose.yaml` (see [`compose.example.yaml`](compose.example.yaml)), with the config inline:

```yaml
services:
  mail2tg:
    image: ghcr.io/ubasgezer/mail2tg:latest
    container_name: mail2tg
    restart: unless-stopped
    ports:
      - "8025:8025"
    environment:
      TELEGRAM_BOT_TOKEN: ${TELEGRAM_BOT_TOKEN:?set TELEGRAM_BOT_TOKEN in .env}
    configs:
      - source: mail2tg
        target: /etc/mail2tg.yaml

configs:
  mail2tg:
    content: |
      routes:
        alerts: "-1001234567890"
        me: "123456789"
      default: "123456789"
```

Put the token in a `.env` file next to `compose.yaml`:

```
TELEGRAM_BOT_TOKEN=123456:ABC-...
```

Then run `docker compose up -d`. Inline `content` needs Docker Compose 2.23.1 or newer. Compose interpolates variables in it, so a literal `$` has to be written as `$$`. The config is read on startup; after changing it, run `docker compose up -d --force-recreate`.

To keep the config in a separate file instead, copy [`config.example.yaml`](config.example.yaml) to `mail2tg.yaml`, replace the service's `configs:` with a mount and drop the top-level `configs:` block:

```yaml
    volumes:
      - ./mail2tg.yaml:/etc/mail2tg.yaml:ro
```

The container runs as uid 10001, so the file must be world-readable. If it does not exist, Docker creates an empty directory in its place and the container fails to start.

On startup `docker compose logs mail2tg` shows `listening on 0.0.0.0:8025, routes=[...], default=True|False`.

Point your senders at `<host>:8025`, no TLS, no auth.

### Environment

| Variable | Default | |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | - | Required |
| `MAIL2TG_CONFIG` | `/etc/mail2tg.yaml` | Config path |
| `MAIL2TG_HOST` | `0.0.0.0` | Listen address |
| `MAIL2TG_PORT` | `8025` | Listen port |
| `MAIL2TG_MAX_SIZE` | `10485760` | Max mail size in bytes |
| `TELEGRAM_API_BASE` | `https://api.telegram.org` | Telegram API URL, e.g. for a local Bot API server or a fake for testing |

## Delivery and errors

Network errors, rate limits and 5xx responses from Telegram are tried up to 4 times in total with backoff (honoring `retry_after` on rate limits). Other 4xx errors are not retried. The SMTP reply tells the sender what happened:

| Reply | Meaning |
|---|---|
| `250` | Sent to all chats |
| `451` | Telegram unreachable or temporary error, the sender should retry later |
| `550` | No route for the recipient and no `default` |
| `554` | Telegram rejected the message (wrong chat ID, bot not in chat, ...) or the mail could not be parsed |

The sender waits for the reply until Telegram has answered. Normally that is well under a second, but with Telegram unreachable or rate limiting it can take a few minutes; senders with short SMTP timeouts may give up earlier.

SMTP has a single reply per mail, so for a mail routed to several chats one failing chat fails the whole mail. On a `451` the sender retries, and the chats that already got the message get it again.

## Logs

Every accepted mail produces one line in `docker compose logs mail2tg`:

```
2026-12-24 10:00:00,123 INFO mail2tg: from=nas@example.com to=['alerts@example.com'] subject='Disk warning' result=sent
2026-12-24 10:05:00,456 WARNING mail2tg: from=nas@example.com to=['alerts@example.com'] subject='Disk warning' result=failed:-1001234567890(temporary)
```

Each failed Telegram attempt is logged as a warning with Telegram's error message (e.g. `chat not found`), rejected recipients as `rejected from=... to=...: no route`, and mails that cannot be parsed as `parse failed from=... to=...` with a traceback.

## Testing

Send a test mail:

```bash
swaks --server localhost:8025 --to me@example.com --header "Subject: Test" --body "hello"
```

or without swaks, from inside the running container:

```bash
docker compose exec mail2tg python -c '
import smtplib
from email.message import EmailMessage
m = EmailMessage()
m["From"] = "test@example.com"; m["To"] = "me@example.com"; m["Subject"] = "Test"
m.set_content("hello")
with smtplib.SMTP("localhost", 8025) as s: s.send_message(m)
'
```

Check `docker compose logs mail2tg` for `result=sent` or the Telegram error (see [Logs](#logs)).
