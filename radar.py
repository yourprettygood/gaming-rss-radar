#!/usr/bin/env python3
"""
First-Source Gaming & Tech RSS Radar
Runs on GitHub Actions, polls 21 primary RSS/Atom feeds directly,
filters breaking news via Gemini Flash, and pushes concise alerts to Telegram.
"""

from __future__ import annotations

import concurrent.futures
import email.utils
import hashlib
import html
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

# ----------------------------- Configuration -----------------------------

LOCAL_OFFSET = timezone(timedelta(hours=int(os.getenv("LOCAL_UTC_OFFSET", "2"))))
SCHEDULER_OFFSET = timezone(timedelta(hours=int(os.getenv("SCHEDULER_UTC_OFFSET", "-4"))))

STATE_PATH = Path(__file__).resolve().parent / "state" / "seen.json"
MAX_SEEN_IDS = 2500
LOOKBACK_HOURS = int(os.getenv("LOOKBACK_HOURS", "12"))
MAX_ITEMS_TO_LLM = 45
HTTP_TIMEOUT = 15
USER_AGENT = "GamingRSSRadar/1.0 (contact@gaming-rss-radar.dev)"

# Priority list of Gemini Flash models
GEMINI_MODELS = [
    os.getenv("GEMINI_MODEL", "gemini-3.5-flash"),
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
]

# Keywords used strictly to filter noisy universal streams (GitHub DMCA / SEC)
DMCA_KEYWORDS = (
    "take-two",
    "rockstar",
    "grand theft auto",
    "gta",
    "nintendo",
    "sony",
    "playstation",
    "microsoft",
    "xbox",
    "valve",
    "steam",
    "capcom",
    "fromsoftware",
    "electronic arts",
    "activision",
    "blizzard",
    "ubisoft",
    "cd projekt",
    "sega",
    "square enix",
    "epic games",
    "nvidia",
    "bethesda",
    "zenimax",
    "konami",
    "bandai namco",
    "pokemon",
    "riot games",
)

SEC_IMPORTANT_FORMS = ("8-K", "10-Q", "NT 10-Q", "10-K", "NT 10-K", "6-K")

FEEDS: list[dict[str, Any]] = [
    # Tier 0: Ultra-early primary sources (before gaming media)
    {
        "name": "GitHub DMCA",
        "url": "https://github.com/github/dmca/commits/master.atom",
        "tier": 0,
        "filter_mode": "dmca",
    },
    {
        "name": "SEC EDGAR (NVIDIA)",
        "url": "https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK=0001045810&type=&dateb=&owner=include&count=10&output=atom",
        "tier": 0,
        "filter_mode": "sec",
    },
    {
        "name": "SEC EDGAR (Take-Two)",
        "url": "https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK=0000946581&type=&dateb=&owner=include&count=10&output=atom",
        "tier": 0,
        "filter_mode": "sec",
    },
    # Tier 0/1: Official YouTube Channels (0-min delay via XML RSS)
    {
        "name": "YouTube: Digital Foundry",
        "url": "https://www.youtube.com/feeds/videos.xml?channel_id=UC9PBzalIcEQCsiIkq36PyUA",
        "tier": 0,
    },
    {
        "name": "YouTube: Rockstar Games",
        "url": "https://www.youtube.com/feeds/videos.xml?user=RockstarGames",
        "tier": 0,
    },
    {
        "name": "YouTube: The Game Awards",
        "url": "https://www.youtube.com/feeds/videos.xml?channel_id=UC_0CVCfC_3iuHqmyClu59Uw",
        "tier": 0,
    },
    {
        "name": "YouTube: PlayStation",
        "url": "https://www.youtube.com/feeds/videos.xml?channel_id=UC-2Y8dQb0S6DtpxNgAKoJKA",
        "tier": 1,
    },
    {
        "name": "YouTube: Xbox",
        "url": "https://www.youtube.com/feeds/videos.xml?channel_id=UCjBp_7RuDBUYbd1LegWEJ8g",
        "tier": 1,
    },
    {
        "name": "YouTube: Nintendo America",
        "url": "https://www.youtube.com/feeds/videos.xml?channel_id=UCGIY_O-8vW4rfX98KlMkvRg",
        "tier": 1,
    },
    # Tier 1: Direct Official Blogs & Press Wires
    {
        "name": "PlayStation Blog",
        "url": "https://blog.playstation.com/feed/",
        "tier": 1,
    },
    {
        "name": "Xbox Wire",
        "url": "https://news.xbox.com/en-us/feed/",
        "tier": 1,
    },
    {
        "name": "Steam News",
        "url": "https://store.steampowered.com/feeds/news.xml",
        "tier": 1,
    },
    {
        "name": "Gematsu",
        "url": "https://www.gematsu.com/feed",
        "tier": 1,
    },
    # Tier 1/2: Fast Insiders, GTA 6, Hardware & Industry
    {
        "name": "RockstarINTEL",
        "url": "https://rockstarintel.com/feed/",
        "tier": 1,
    },
    {
        "name": "Insider Gaming",
        "url": "https://insider-gaming.com/feed/",
        "tier": 1,
    },
    {
        "name": "VideoCardz",
        "url": "https://videocardz.com/rss-feed",
        "tier": 1,
    },
    {
        "name": "VGC",
        "url": "https://www.videogameschronicle.com/feed/",
        "tier": 2,
    },
    {
        "name": "GamesIndustry.biz",
        "url": "https://www.gamesindustry.biz/feed/news",
        "tier": 2,
    },
    {
        "name": "Eurogamer",
        "url": "https://www.eurogamer.net/feed/news",
        "tier": 2,
    },
    {
        "name": "Push Square",
        "url": "https://www.pushsquare.com/feeds/latest",
        "tier": 2,
    },
    {
        "name": "Nintendo Life",
        "url": "https://www.nintendolife.com/feeds/latest",
        "tier": 2,
    },
]


# ----------------------------- Utilities -----------------------------

def strip_tags(text: str) -> str:
    if not text:
        return ""
    text = html.unescape(text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def parse_dt(raw: str | None) -> datetime | None:
    if not raw:
        return None
    raw = raw.strip()
    # RFC 2822 (RSS pubDate)
    try:
        dt = email.utils.parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        pass
    # ISO 8601 (Atom updated/published)
    try:
        iso = raw.replace("Z", "+00:00")
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def make_item_id(source: str, link: str, title: str) -> str:
    basis = (link or f"{source}:{title}").strip().lower()
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()[:20]


def local_tag(tag: str) -> str:
    return tag.split("}", 1)[-1] if "}" in tag else tag


def load_state() -> dict[str, str]:
    if not STATE_PATH.exists():
        return {}
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        seen = data.get("seen", {})
        if isinstance(seen, dict):
            return seen
    except Exception as exc:
        print(f"[WARN] Failed to load state: {exc}")
    return {}


def save_state(seen: dict[str, str]) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    # Keep newest MAX_SEEN_IDS entries sorted by timestamp
    items = sorted(seen.items(), key=lambda kv: kv[1], reverse=True)[:MAX_SEEN_IDS]
    payload = {"seen": dict(items), "updated_utc": datetime.now(timezone.utc).isoformat()}
    STATE_PATH.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


# ----------------------------- Feed Fetcher -----------------------------

def fetch_single_feed(feed: dict[str, Any]) -> list[dict[str, Any]]:
    url = feed["url"]
    name = feed["name"]
    tier = feed.get("tier", 2)
    filter_mode = feed.get("filter_mode")

    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/atom+xml, application/rss+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            raw_bytes = resp.read()
    except Exception as exc:
        print(f"[WARN] Feed failed ({name}): {exc}")
        return []

    try:
        root = ET.fromstring(raw_bytes)
    except ET.ParseError as exc:
        print(f"[WARN] XML parse error ({name}): {exc}")
        return []

    entries: list[dict[str, Any]] = []
    root_name = local_tag(root.tag).lower()

    if root_name == "feed":  # Atom (GitHub, YouTube, SEC)
        for entry in root:
            if local_tag(entry.tag) != "entry":
                continue
            title = ""
            link = ""
            summary = ""
            pub_raw = ""
            for child in entry:
                ctag = local_tag(child.tag)
                if ctag == "title":
                    title = strip_tags("".join(child.itertext()))
                elif ctag == "link":
                    href = child.attrib.get("href", "")
                    rel = child.attrib.get("rel", "alternate")
                    if href and (rel == "alternate" or not link):
                        link = href
                elif ctag in ("summary", "content") and not summary:
                    summary = strip_tags("".join(child.itertext()))
                elif ctag == "group":  # YouTube media:group
                    for sub in child:
                        if local_tag(sub.tag) == "description" and not summary:
                            summary = strip_tags("".join(sub.itertext()))
                elif ctag in ("published", "updated"):
                    if ctag == "published" or not pub_raw:
                        pub_raw = (child.text or "").strip()
            if title:
                entries.append(
                    {
                        "source": name,
                        "tier": tier,
                        "title": title,
                        "link": link,
                        "summary": summary[:420],
                        "published_dt": parse_dt(pub_raw),
                    }
                )
    else:  # RSS 2.0 / RDF
        channel = root.find("channel")
        nodes = channel if channel is not None else root
        for item in nodes:
            if local_tag(item.tag) != "item":
                continue
            title = ""
            link = ""
            summary = ""
            pub_raw = ""
            for child in item:
                ctag = local_tag(child.tag)
                if ctag == "title":
                    title = strip_tags("".join(child.itertext()))
                elif ctag == "link" and not link:
                    link = (child.text or "").strip()
                elif ctag in ("description", "encoded") and not summary:
                    summary = strip_tags("".join(child.itertext()))
                elif ctag in ("pubDate", "date", "published") and not pub_raw:
                    pub_raw = (child.text or "").strip()
            if title:
                entries.append(
                    {
                        "source": name,
                        "tier": tier,
                        "title": title,
                        "link": link,
                        "summary": summary[:420],
                        "published_dt": parse_dt(pub_raw),
                    }
                )

    # Apply pre-filters for noisy universal feeds (GitHub DMCA / SEC)
    filtered: list[dict[str, Any]] = []
    for e in entries:
        haystack = f"{e['title']} {e['summary']} {e['link']}".lower()
        if filter_mode == "dmca":
            if not any(kw in haystack for kw in DMCA_KEYWORDS):
                continue
        elif filter_mode == "sec":
            if not any(form.lower() in e["title"].lower() for form in SEC_IMPORTANT_FORMS):
                continue
        filtered.append(e)

    return filtered


def collect_new_items(seen: dict[str, str], is_first_run: bool) -> tuple[list[dict[str, Any]], dict[str, str]]:
    now_utc = datetime.now(timezone.utc)
    cutoff_utc = now_utc - timedelta(hours=LOOKBACK_HOURS)
    new_items: list[dict[str, Any]] = []
    updated_seen = dict(seen)

    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
        results = list(pool.map(fetch_single_feed, FEEDS))

    total_fetched = sum(len(r) for r in results)
    print(f"[INFO] Fetched {total_fetched} entries across {len(FEEDS)} primary feeds.")

    for feed_entries in results:
        for item in feed_entries:
            item_id = make_item_id(item["source"], item["link"], item["title"])
            if item_id in updated_seen:
                continue

            pub_dt = item["published_dt"]
            # Mark everything seen immediately so old items never trigger later
            updated_seen[item_id] = (pub_dt or now_utc).isoformat()

            # Skip stale items older than LOOKBACK_HOURS
            if pub_dt is not None and pub_dt < cutoff_utc:
                continue

            # Add formatted local timestamp
            dt_display = (pub_dt or now_utc).astimezone(LOCAL_OFFSET)
            item["id"] = item_id
            item["published_local"] = dt_display.strftime("%d.%m %H:%M")
            item["sort_ts"] = (pub_dt or now_utc).timestamp()
            new_items.append(item)

    # Sort: Tier 0 first, then newest first
    new_items.sort(key=lambda x: (x["tier"], -x["sort_ts"]))

    if is_first_run:
        print(f"[INFO] First run baseline seeded ({len(updated_seen)} items). Picking freshest window for test digest.")

    return new_items[:MAX_ITEMS_TO_LLM], updated_seen


# ----------------------------- Gemini Filter -----------------------------

def build_prompt(items: list[dict[str, Any]], is_first_run: bool) -> str:
    compact = [
        {
            "source": it["source"],
            "tier": it["tier"],
            "time_local": it["published_local"],
            "title": it["title"],
            "summary": it["summary"],
            "url": it["link"],
        }
        for it in items
    ]

    max_alerts = 4 if is_first_run else 5
    return f"""Ты — жёсткий новостной редактор и охотник за инсайдами для англоязычного игрового X-аккаунта.
Твоя задача: просмотреть свежие записи из первоисточников (GitHub DMCA, SEC, YouTube Digital Foundry / Rockstar / TGA, PlayStation Blog, Xbox Wire, Insider Gaming, VideoCardz, Gematsu и др.) и выбрать ТОЛЬКО те новости, которые реально могут взорвать игровой X (Twitter).

ГЛАВНЫЕ ПРИОРИТЕТЫ:
1. GTA 6 / Rockstar Games (патчи, баги, глитчи, ПК-порты, DMCA, рекорды, сливы, онлайн).
2. Технические и консольные споры / железо (Digital Foundry, PS5 Pro, Switch 2 FPS/разрешение, NVIDIA / RTX / суды / скандалы).
3. Громкие сливы, анонсы, The Game Awards, крупные трейлеры, скандалы с ценами/дисками/микротранзакциями, увольнения/покупки студий, рекорды Steam/Valve.

ЖЁСТКО ОТСЕИВАЙ (НИКОГДА не включай в alerts):
- Ежедневные головоломки (NYT Connections, Wordle), обычные гайды ("how to find X"), списки скидок/распродаж, мелкий киберспорт, мелкие патчи нишевых инди, рекламу мерча/аксессуаров без громкого инфоповода, пустые перепечатки.
- Если в списке НЕТ реально сильных инфоповодов — верни строго {{"alerts": []}}. Лучше промолчать, чем слать спам!

ПРАВИЛА ОТВЕТА:
- Верни ТОЛЬКО валидный JSON строго такого формата (без markdown-обёртки и лишнего текста):
{{
  "alerts": [
    {{
      "tier": "RED" или "HOT",
      "headline_ru": "Короткий хлёсткий заголовок на русском (до 110 символов)",
      "facts_ru": "2-3 плотных предложения на русском со всеми точными фактами, цифрами и цитатами СТРОГО из входных данных (ничего не выдумывай!). Если это слух/утечка — явно пометь.",
      "angle_ru": "1 острый угол захода для поста в X (под реплаи, холивар, закладки или иронию; БЕЗ готового английского твита!)",
      "visual_ru": "Короткая идея визуала или Quote Post",
      "source": "Название источника",
      "time_local": "ДД.ММ ЧЧ:ММ",
      "url": "Точная ссылка из входных данных"
    }}
  ]
}}
- Выбери максимум {max_alerts} самых сильных и разных новостей (объединяй дубли одной и той же новости с разных сайтов в один алерт, выбирая лучший первоисточник!).
- "RED" ставь ТОЛЬКО для реальных бомб (срочный DMCA Take-Two/Nintendo, новый патч/слив GTA 6, крупный разбор Digital Foundry, громкий анонс/трейлер, обвал/суд NVIDIA, покупка/закрытие крупной студии).

СВЕЖИЕ ЗАПИСИ ИЗ ПЕРВОИСТОЧНИКОВ:
{json.dumps(compact, ensure_ascii=False)}
"""


def call_gemini(api_key: str, prompt: str) -> dict[str, Any] | None:
    payload = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.2,
            "responseMimeType": "application/json",
        },
    }
    body = json.dumps(payload).encode("utf-8")

    for model in GEMINI_MODELS:
        endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        req = urllib.request.Request(
            endpoint,
            data=body,
            headers={
                "Content-Type": "application/json",
                "User-Agent": USER_AGENT,
                "x-goog-api-key": api_key,
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=45) as resp:
                raw = json.loads(resp.read().decode("utf-8"))
            text = raw["candidates"][0]["content"]["parts"][0]["text"].strip()
            # Clean optional ```json fences just in case
            text = re.sub(r"^```(?:json)?\s*", "", text)
            text = re.sub(r"\s*```$", "", text)
            parsed = json.loads(text)
            if isinstance(parsed, dict) and isinstance(parsed.get("alerts"), list):
                print(f"[INFO] Gemini model '{model}' succeeded ({len(parsed['alerts'])} alerts).")
                return parsed
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="ignore")[:220].replace("\n", " ")
            print(f"[WARN] Gemini '{model}' HTTP {exc.code}: {err_body}")
        except Exception as exc:
            print(f"[WARN] Gemini '{model}' failed: {exc}")

    return None


# ----------------------------- Telegram Sender -----------------------------

def format_telegram_messages(alerts: list[dict[str, Any]], now_local: datetime, now_x: datetime) -> list[str]:
    header = (
        f"🛰 <b>First-Source Gaming Radar</b>\n"
        f"🕒 {now_local.strftime('%d.%m %H:%M')} (UTC+2) · {now_x.strftime('%I:%M %p').lstrip('0')} X\n"
    )
    blocks: list[str] = []
    for a in alerts:
        badge = "🚨 <b>СРОЧНО</b>" if str(a.get("tier", "")).upper() == "RED" else "🔥 <b>ГОРЯЧО</b>"
        headline = html.escape(str(a.get("headline_ru", "")).strip())
        facts = html.escape(str(a.get("facts_ru", "")).strip())
        angle = html.escape(str(a.get("angle_ru", "")).strip())
        visual = html.escape(str(a.get("visual_ru", "")).strip())
        source = html.escape(str(a.get("source", "")).strip())
        pub_t = html.escape(str(a.get("time_local", "")).strip())
        url = str(a.get("url", "")).strip()
        link_line = f'🔗 <a href="{html.escape(url, quote=True)}">{source}</a> ({pub_t})' if url else f"📌 {source} ({pub_t})"

        block = (
            f"\n{badge} — <b>{headline}</b>\n"
            f"• <b>Факты:</b> {facts}\n"
            f"• <b>Угол:</b> {angle}\n"
            f"• <b>Визуал:</b> {visual}\n"
            f"{link_line}"
        )
        blocks.append(block)

    # Split cleanly under Telegram's 4096-char limit
    messages: list[str] = []
    current = header
    for blk in blocks:
        if len(current) + len(blk) + 2 > 3850:
            messages.append(current.strip())
            current = blk.lstrip()
        else:
            current += "\n" + blk
    if current.strip():
        messages.append(current.strip())
    return messages


def send_telegram(token: str, chat_id: str, text: str) -> None:
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = json.dumps(
        {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        res = json.loads(resp.read().decode("utf-8"))
        if not res.get("ok"):
            raise RuntimeError(f"Telegram API error: {res}")


# ----------------------------- Main -----------------------------

def main() -> int:
    dry_run = os.getenv("DRY_RUN", "0") == "1"
    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    tg_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    tg_chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()

    seen = load_state()
    is_first_run = len(seen) == 0

    new_items, updated_seen = collect_new_items(seen, is_first_run)
    print(f"[INFO] Candidate fresh items after dedup: {len(new_items)}")

    alerts: list[dict[str, Any]] = []
    if new_items:
        if gemini_key:
            prompt = build_prompt(new_items, is_first_run)
            parsed = call_gemini(gemini_key, prompt)
            if parsed is not None:
                alerts = parsed.get("alerts", [])
            else:
                # Safe fallback: only pass through Tier 0 critical feeds if Gemini is temporarily unavailable
                print("[WARN] Falling back to Tier-0 direct alerts because Gemini failed.")
                for it in new_items:
                    if it["tier"] == 0:
                        alerts.append(
                            {
                                "tier": "RED",
                                "headline_ru": it["title"],
                                "facts_ru": it["summary"] or "Новая запись в критическом первоисточнике.",
                                "angle_ru": "Проверь первоисточник — сработал прямой триггер Tier-0.",
                                "visual_ru": "Скрин первоисточника / Quote Post",
                                "source": it["source"],
                                "time_local": it["published_local"],
                                "url": it["link"],
                            }
                        )
        else:
            print("[WARN] GEMINI_API_KEY not set — passing Tier-0 items only.")
            for it in new_items:
                if it["tier"] == 0:
                    alerts.append(
                        {
                            "tier": "HOT",
                            "headline_ru": it["title"],
                            "facts_ru": it["summary"] or "Новая запись в первоисточнике.",
                            "angle_ru": "Прямой алерт без AI-фильтра.",
                            "visual_ru": "Скрин первоисточника",
                            "source": it["source"],
                            "time_local": it["published_local"],
                            "url": it["link"],
                        }
                    )

    now_utc = datetime.now(timezone.utc)
    now_local = now_utc.astimezone(LOCAL_OFFSET)
    now_x = now_utc.astimezone(SCHEDULER_OFFSET)

    if alerts:
        messages = format_telegram_messages(alerts, now_local, now_x)
        if dry_run:
            print("\n" + "=" * 60)
            print("DRY RUN — TELEGRAM OUTPUT PREVIEW:")
            print("=" * 60)
            for msg in messages:
                print(msg)
                print("-" * 40)
        else:
            if not tg_token or not tg_chat_id:
                print("[ERROR] TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID missing!", file=sys.stderr)
                return 1
            for msg in messages:
                send_telegram(tg_token, tg_chat_id, msg)
            print(f"[INFO] Sent {len(messages)} Telegram message(s) with {len(alerts)} alert(s).")
    else:
        print("[INFO] No high-impact breaking news this cycle — staying silent.")

    if not dry_run:
        save_state(updated_seen)
        print(f"[INFO] Saved state ({len(updated_seen)} tracked IDs).")
    else:
        print("[INFO] DRY_RUN=1 — state/seen.json was not modified.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
