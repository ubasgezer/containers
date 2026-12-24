import asyncio
import email
import html
import logging
import os
import re
import signal
from email import policy
from html.parser import HTMLParser

import httpx
import yaml
from aiosmtpd.smtp import SMTP

CONFIG_PATH = os.environ.get("MAIL2TG_CONFIG", "/etc/mail2tg.yaml")
LISTEN_HOST = os.environ.get("MAIL2TG_HOST", "0.0.0.0")
LISTEN_PORT = int(os.environ.get("MAIL2TG_PORT", "8025"))
MAX_SIZE = int(os.environ.get("MAIL2TG_MAX_SIZE", str(10 * 1024 * 1024)))
API_BASE = os.environ.get("TELEGRAM_API_BASE", "https://api.telegram.org").rstrip("/")
TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TG_LIMIT = 4096
SUBJECT_LIMIT = 256
ATTEMPTS = 4
OK, TEMPORARY, PERMANENT = "ok", "temporary", "permanent"

log = logging.getLogger("mail2tg")


def redact(text):
    return text.replace(TOKEN, "***") if TOKEN else text


def utf16_len(text):
    return len(text.encode("utf-16-le")) // 2


class TextExtractor(HTMLParser):
    BREAKS = {"br", "p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "table", "ul", "ol"}
    HIDDEN = {"script", "style", "title"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.skip = 0
        self.link = None

    def handle_starttag(self, tag, attrs):
        if tag in self.HIDDEN:
            self.skip += 1
        elif tag in self.BREAKS:
            self.parts.append("\n")
        elif tag in ("td", "th"):
            self.parts.append(" ")
        elif tag == "a":
            href = (dict(attrs).get("href") or "").strip()
            self.link = (href, len(self.parts)) if href.lower().startswith(("http://", "https://")) else None

    def handle_endtag(self, tag):
        if tag in self.HIDDEN:
            self.skip = max(0, self.skip - 1)
        elif tag in self.BREAKS:
            self.parts.append("\n")
        elif tag == "a" and self.link:
            href, start = self.link
            self.link = None
            if href not in "".join(self.parts[start:]):
                self.parts.append(f" ({href})")

    def handle_startendtag(self, tag, attrs):
        if tag == "br":
            self.parts.append("\n")
        else:
            super().handle_startendtag(tag, attrs)

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(re.sub(r"\s+", " ", data))


def html_to_text(markup):
    parser = TextExtractor()
    parser.feed(markup)
    parser.close()
    text = "".join(parser.parts)
    text = re.sub(r" +", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def part_text(part):
    if part.get_content_charset() in (None, "us-ascii", "ascii"):
        try:
            return (part.get_payload(decode=True) or b"").decode("utf-8")
        except UnicodeDecodeError:
            pass
    try:
        return part.get_content()
    except (LookupError, UnicodeError, AssertionError):
        payload = part.get_payload(decode=True) or b""
        charset = part.get_content_charset() or "utf-8"
        try:
            return payload.decode(charset, "replace")
        except LookupError:
            return payload.decode("utf-8", "replace")


def parse_message(raw):
    msg = email.message_from_bytes(raw, policy=policy.default)
    try:
        subject = str(msg.get("subject", "") or "")
    except Exception:
        subject = ""
    subject = " ".join(subject.split()) or "(no subject)"
    body = ""
    part = msg.get_body(preferencelist=("plain", "html"))
    if part is not None:
        body = part_text(part)
        if part.get_content_subtype() == "html":
            body = html_to_text(body)
    return subject, body.strip()


def format_message(subject, body):
    if len(subject) > SUBJECT_LIMIT:
        subject = subject[: SUBJECT_LIMIT - 1] + "…"
    head = f"<b>{html.escape(subject)}</b>"
    if not body:
        return head
    head += "\n"
    text = html.escape(body)
    budget = TG_LIMIT - utf16_len(head)
    if utf16_len(text) <= budget:
        return head + text
    budget -= 1
    cut = text[:budget]
    while (excess := utf16_len(cut) - budget) > 0:
        cut = cut[: -((excess + 1) // 2)]
    amp = cut.rfind("&")
    if amp != -1 and ";" not in cut[amp:]:
        cut = cut[:amp]
    return head + cut + "…"


def is_id(value):
    return isinstance(value, (str, int)) and not isinstance(value, bool) and str(value).strip() != ""


def load_config(path):
    with open(path, encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    routes = (data.get("routes") or {}) if isinstance(data, dict) else None
    if not isinstance(routes, dict):
        raise SystemExit(f"{path}: expected a mapping with 'routes' and optional 'default'")
    for key, chat in routes.items():
        if not is_id(key) or not is_id(chat):
            raise SystemExit(f"{path}: invalid route {key!r}: {chat!r} (quote keys like no/yes/on/off and chat ids)")
    default = data.get("default")
    if default is not None and not is_id(default):
        raise SystemExit(f"{path}: invalid default {default!r} (quote chat ids)")
    return {str(k).lower(): str(v) for k, v in routes.items()}, str(default) if default is not None else None


class Handler:
    def __init__(self, client, routes, default):
        self.client = client
        self.routes = routes
        self.default = default

    def chat_for(self, address):
        address = address.lower()
        local, at, domain = address.rpartition("@")
        keys = (address, f"@{domain}", local) if at else (address,)
        for key in keys:
            if key and key in self.routes:
                return self.routes[key]
        return self.default

    async def handle_RCPT(self, server, session, envelope, address, rcpt_options):
        if self.chat_for(address) is None:
            log.warning("rejected from=%s to=%s: no route", envelope.mail_from, address)
            return "550 5.1.1 No route for recipient"
        envelope.rcpt_tos.append(address)
        return "250 OK"

    async def handle_DATA(self, server, session, envelope):
        try:
            subject, body = parse_message(envelope.original_content or envelope.content)
        except Exception as e:
            log.exception("parse failed from=%s to=%s", envelope.mail_from, envelope.rcpt_tos)
            return f"554 5.6.0 Unparseable message: {type(e).__name__}"
        text = format_message(subject, body)
        chats = list(dict.fromkeys(self.chat_for(a) for a in envelope.rcpt_tos))
        results = await asyncio.gather(*(self.send(chat, text) for chat in chats))
        failed = {chat: r for chat, r in zip(chats, results) if r != OK}
        status = "failed:" + ",".join(f"{c}({r})" for c, r in failed.items()) if failed else "sent"
        log.log(logging.WARNING if failed else logging.INFO, "from=%s to=%s subject=%r result=%s", envelope.mail_from, envelope.rcpt_tos, subject, status)
        if TEMPORARY in failed.values():
            return "451 4.3.0 Telegram delivery failed, try again later"
        if failed:
            return "554 5.0.0 Telegram rejected the message"
        return "250 OK"

    async def send(self, chat_id, text):
        url = f"{API_BASE}/bot{TOKEN}/sendMessage"
        payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML", "link_preview_options": {"is_disabled": True}}
        delay = 2.0
        for attempt in range(1, ATTEMPTS + 1):
            try:
                resp = await self.client.post(url, json=payload)
            except httpx.HTTPError as e:
                log.warning("chat=%s attempt=%d network error: %s", chat_id, attempt, redact(f"{type(e).__name__}: {e}"))
            else:
                if resp.status_code == 200:
                    return OK
                try:
                    data = resp.json()
                except ValueError:
                    data = None
                if not isinstance(data, dict):
                    data = {}
                desc = redact(str(data.get("description", resp.text[:200])))
                log.warning("chat=%s attempt=%d status=%d %s", chat_id, attempt, resp.status_code, desc)
                if resp.status_code == 429:
                    params = data.get("parameters")
                    retry_after = params.get("retry_after", delay) if isinstance(params, dict) else delay
                    if attempt < ATTEMPTS:
                        try:
                            await asyncio.sleep(min(float(retry_after), 60.0))
                        except (TypeError, ValueError):
                            await asyncio.sleep(delay)
                    continue
                if resp.status_code < 500:
                    return PERMANENT
            if attempt < ATTEMPTS:
                await asyncio.sleep(delay)
                delay *= 2
        return TEMPORARY


async def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("mail.log").setLevel(logging.WARNING)
    if not TOKEN:
        raise SystemExit("TELEGRAM_BOT_TOKEN is not set")
    routes, default = load_config(CONFIG_PATH)
    SMTP.line_length_limit = 2**16
    async with httpx.AsyncClient(timeout=httpx.Timeout(15.0)) as client:
        handler = Handler(client, routes, default)
        loop = asyncio.get_running_loop()
        server = await loop.create_server(
            lambda: SMTP(handler, data_size_limit=MAX_SIZE, enable_SMTPUTF8=True, hostname="mail2tg"),
            host=LISTEN_HOST,
            port=LISTEN_PORT,
        )
        log.info("listening on %s:%d, routes=%s, default=%s", LISTEN_HOST, LISTEN_PORT, sorted(routes), default is not None)
        stop = asyncio.Event()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop.set)
        await stop.wait()
        server.close()


if __name__ == "__main__":
    asyncio.run(main())
