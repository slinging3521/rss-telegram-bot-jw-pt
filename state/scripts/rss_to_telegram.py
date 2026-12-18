import html
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin

import feedparser
import requests

STATE_PATH = Path("state/seen.json")
MAX_SEEN_IDS = 1000
MAX_CAPTION_LEN = 1024
MAX_MESSAGE_LEN = 4096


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


def is_image_url(url: str) -> bool:
    clean = url.split("?", 1)[0].lower()
    return clean.endswith((".jpg", ".jpeg", ".png", ".webp", ".gif"))


def extract_image_url(entry: dict) -> str | None:
    base_url = (entry.get("link") or "").strip()

    # 1. media:content / media:thumbnail
    for key in ("media_content", "media_thumbnail"):
        items = entry.get(key) or []
        if isinstance(items, dict):
            items = [items]
        for item in items:
            url = (item.get("url") or "").strip()
            mime = (item.get("type") or "").lower()
            if url and (mime.startswith("image/") or is_image_url(url)):
                return urljoin(base_url, url) if base_url else url

    # 2. enclosures (ex.: WordPress / RSS)
    for enc in entry.get("enclosures") or []:
        url = (enc.get("href") or enc.get("url") or "").strip()
        mime = (enc.get("type") or "").lower()
        if url and (mime.startswith("image/") or is_image_url(url)):
            return urljoin(base_url, url) if base_url else url

    # 3. links com rel="enclosure" ou tipo imagem
    for link_obj in entry.get("links") or []:
        url = (link_obj.get("href") or "").strip()
        mime = (link_obj.get("type") or "").lower()
        rel = (link_obj.get("rel") or "").lower()
        if url and (mime.startswith("image/") or (rel == "enclosure" and is_image_url(url))):
            return urljoin(base_url, url) if base_url else url

    # 4. Campos diretos comuns
    for key in ("image", "featured_image", "thumbnail"):
        val = entry.get(key)
        if isinstance(val, str) and val.strip():
            return urljoin(base_url, val.strip()) if base_url else val.strip()
        if isinstance(val, dict) and (val.get("href") or val.get("url")):
            url = (val.get("href") or val.get("url")).strip()
            return urljoin(base_url, url) if base_url else url

    # 5. Primeiro <img src="..."> no HTML do artigo/resumo
    blobs = []
    for content_item in entry.get("content") or []:
        if isinstance(content_item, dict) and content_item.get("value"):
            blobs.append(content_item["value"])
    for key in ("summary", "description"):
        if entry.get(key):
            blobs.append(str(entry[key]))

    img_re = re.compile(r'<img[^>]+src=["\']([^"\']+)["\']', re.IGNORECASE)
    for blob in blobs:
        match = img_re.search(blob)
        if match:
            url = html.unescape(match.group(1)).strip()
            if url and not url.startswith("data:"):
                return urljoin(base_url, url) if base_url else url

    return None


def clean_summary(entry: dict, limit: int = 240) -> str:
    raw = entry.get("summary") or entry.get("description") or ""
    text = re.sub(r"<[^>]+>", " ", raw)
    text = html.unescape(re.sub(r"\s+", " ", text)).strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def build_text(feed_title: str, title: str, link: str, summary: str, limit: int) -> str:
    header = [f"<b>{html.escape(feed_title)}</b>"]
    link_line = f'<a href="{html.escape(link)}">{title}</a>' if link else title
    header.append(link_line)

    if not summary:
        return "\n".join(header)[:limit]

    base_len = len("\n".join(header)) + 2  # "\n\n"
    remaining = limit - base_len
    if remaining <= 20:
        return "\n".join(header)[:limit]

    escaped_summary = html.escape(summary)
    if len(escaped_summary) > remaining:
        escaped_summary = escaped_summary[: remaining - 1].rstrip() + "…"

    return ("\n".join(header) + "\n\n" + escaped_summary)[:limit]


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
        raise RuntimeError(f"Telegram sendMessage error: {data}")


def send_telegram_photo(token: str, chat_id: str, photo_url: str, caption: str) -> bool:
    url = f"https://api.telegram.org/bot{token}/sendPhoto"
    payload = {
        "chat_id": chat_id,
        "photo": photo_url,
        "caption": caption,
        "parse_mode": "HTML",
    }
    try:
        resp = requests.post(url, json=payload, timeout=25)
        resp.raise_for_status()
        data = resp.json()
        if data.get("ok"):
            return True
        print(f"Aviso: sendPhoto falhou ({data}); usando sendMessage.")
        return False
    except Exception as exc:
        print(f"Aviso: erro no sendPhoto para {photo_url}: {exc}; usando sendMessage.")
        return False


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
        summary = clean_summary(entry, limit=240)
        image_url = extract_image_url(entry)

        sent = False
        if image_url:
            caption = build_text(feed_title, title, link, summary, MAX_CAPTION_LEN)
            sent = send_telegram_photo(token, chat_id, image_url, caption)

        if not sent:
            message = build_text(feed_title, title, link, summary, MAX_MESSAGE_LEN)
            send_telegram_message(token, chat_id, message)

        seen_list.append(eid)
        seen_set.add(eid)
        time.sleep(0.6)

    save_seen_ids(seen_list)
    print(f"Publicados {len(to_publish)} de {len(new_entries)} itens novos.")


if __name__ == "__main__":
    main()
