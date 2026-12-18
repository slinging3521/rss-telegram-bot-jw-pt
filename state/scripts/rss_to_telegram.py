import html
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path

import feedparser
import requests

STATE_PATH = Path("state/seen.json")
MAX_SEEN_IDS = 1000


def load_seen_ids() -> list[str]:
    if not STATE_PATH.exists():
        return []
    data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    if isinstance(data, list):
        return [str(x) for x in data]
    return [str(x) for x in data.get("seen", [])]


def save_seen_ids(seen_ids: list[str]) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    trimmed = seen_ids[-MAX_SEEN_IDS:]
    STATE_PATH.write_text(
        json.dumps({"seen": trimmed}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def parse_feed_urls(raw: str) -> list[str]:
    parts = re.split(r"[\n,]+", raw)
    return [u.strip() for u in parts if u.strip()]


def parse_min_date(raw: str) -> datetime | None:
    raw = raw.strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def entry_datetime(entry: dict) -> datetime | None:
    struct = entry.get("published_parsed") or entry.get("updated_parsed")
    if not struct:
        return None
    return datetime(*struct[:6], tzinfo=timezone.utc)


def entry_id(entry: dict, feed_url: str) -> str:
    raw_id = (
        entry.get("id")
        or entry.get("guid")
        or entry.get("link")
        or f"{entry.get('title', '')}|{entry.get('published', '')}"
    )
    return f"{feed_url}::{raw_id}"


def clean_summary(entry: dict, limit: int = 240) -> str:
    raw = entry.get("summary") or entry.get("description") or ""
    text = re.sub(r"<[^>]+>", " ", raw)
    text = html.unescape(re.sub(r"\s+", " ", text)).strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def send_telegram_message(token: str, chat_id: str, text: str) -> None:
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": False,
    }
    resp = requests.post(url, json=payload, timeout=20)
    resp.raise_for_status()
    data = resp.json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegram API error: {data}")


def main() -> None:
    feed_urls_raw = os.environ.get("FEED_URLS", "")
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    max_per_run = int(os.environ.get("MAX_ITEMS_PER_RUN", "5"))
    min_published_at = parse_min_date(os.environ.get("MIN_PUBLISHED_AT", ""))

    if not feed_urls_raw or not token or not chat_id:
        raise SystemExit("Defina FEED_URLS, TELEGRAM_BOT_TOKEN e TELEGRAM_CHAT_ID.")

    feed_urls = parse_feed_urls(feed_urls_raw)
    seen_list = load_seen_ids()
    seen_set = set(seen_list)

    new_entries: list[tuple[str, str, dict]] = []

    for feed_url in feed_urls:
        parsed = feedparser.parse(feed_url)
        feed_title = html.unescape(parsed.feed.get("title", "Feed"))
        entries = list(reversed(parsed.entries))
        for entry in entries:
            eid = entry_id(entry, feed_url)
            if eid in seen_set:
                continue

            if min_published_at is not None:
                pub_dt = entry_datetime(entry)
                if pub_dt is not None and pub_dt <= min_published_at:
                    continue

            new_entries.append((eid, feed_title, entry))

    if not new_entries:
        print("Nenhum item novo encontrado após a data de corte.")
        return

    to_publish = new_entries[:max_per_run]

    for eid, feed_title, entry in to_publish:
        title = html.escape(html.unescape(entry.get("title", "Sem título").strip()))
        link = (entry.get("link") or "").strip()
        summary = clean_summary(entry)

        lines = [
            f"<b>{html.escape(feed_title)}</b>",
            f'<a href="{html.escape(link)}">{title}</a>' if link else title,
        ]
        if summary:
            lines.append("")
            lines.append(html.escape(summary))

        message = "\n".join(lines)[:4096]
        send_telegram_message(token, chat_id, message)

        seen_list.append(eid)
        seen_set.add(eid)
        time.sleep(0.6)

    save_seen_ids(seen_list)
    print(f"Publicados {len(to_publish)} de {len(new_entries)} itens novos.")


if __name__ == "__main__":
    main()
