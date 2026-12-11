#!/usr/bin/env python3
"""
First-Source Gaming & Tech RSS Radar (v2.6)
Runs on GitHub Actions, polls 37 verified primary RSS/Atom + Bluesky feeds directly,
runs 2-pass Gemini Flash triage + full-article fact enrichment with 72h programmatic
and semantic deduplication + anti-stale-echo filtering, sends 5-hour upcoming event
reminders, and pushes zero-spam alerts to Telegram.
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
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

# ----------------------------- Configuration -----------------------------

LOCAL_OFFSET = timezone(timedelta(hours=int(os.getenv("LOCAL_UTC_OFFSET", "2"))))
SCHEDULER_OFFSET = timezone(timedelta(hours=int(os.getenv("SCHEDULER_UTC_OFFSET", "-4"))))

STATE_PATH = Path(__file__).resolve().parent / "state" / "seen.json"
EVENTS_PATH = Path(__file__).resolve().parent / "events.json"
MAX_SEEN_IDS = 4500
MAX_RECENT_ALERTS = 250
RECENT_ALERT_TTL_HOURS = 72
MAX_SEEN_TITLES = 1200
SEEN_TITLES_TTL_HOURS = 48
LATE_ECHO_HOURS = 3.5
LOOKBACK_HOURS = int(os.getenv("LOOKBACK_HOURS", "4"))
MAX_ITEMS_TO_LLM = 70
HTTP_TIMEOUT = 15
ARTICLE_TIMEOUT = 10
ARTICLE_MAX_BYTES = 350_000

USER_AGENT = "GamingRSSRadar/2.6 (contact@gaming-rss-radar.dev)"
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# Priority list of Gemini Flash models
GEMINI_MODELS = [
    os.getenv("GEMINI_MODEL", "gemini-3.5-flash"),
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
]

# Keywords used strictly to filter noisy universal streams (GitHub DMCA)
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
    "larian",
)

SEC_IMPORTANT_FORMS = ("8-K", "10-Q", "NT 10-Q", "10-K", "NT 10-K", "6-K")

DEAL_SPAM_MARKERS = (
    "amazon", "amzn.to", "best buy", "bestbuy", "walmart", "target.com",
    "ebay", "fanatical", "humble bundle", "newegg", "woot!", "costco",
    "gamestop", "gamebillet", "green man gaming", "buff.ly", "bit.ly",
    "#ad", "ad #", "aff link", "use code", "% off", "lowest price",
    "in stock", "restock", "up for preorder", "up for pre-order",
    "preorder live", "pre-order live", "sale on", "at nintendo store",
    "on nintendo store", "nintendo store", "playstation direct",
    "on us psn", "on psn", "on eshop",
    "wireless earbuds", "airpods", "4k blu-ray", "steelbook",
)

FEEDS: list[dict[str, Any]] = [
    # Tier 0: Direct Bluesky Insiders & Instant Mirrors (0-min delay, zero Cloudflare)
    {
        "name": "Bluesky: Jason Schreier",
        "url": "https://bsky.app/profile/jasonschreier.bsky.social/rss",
        "tier": 0,
        "is_bluesky": True,
    },
    {
        "name": "Bluesky: Shinobi602",
        "url": "https://bsky.app/profile/shinobi602.bsky.social/rss",
        "tier": 0,
        "is_bluesky": True,
    },
    {
        "name": "Bluesky: Gematsu",
        "url": "https://bsky.app/profile/gematsu.com/rss",
        "tier": 0,
        "is_bluesky": True,
    },
    {
        "name": "Bluesky: billbil-kun",
        "url": "https://bsky.app/profile/billbil-kun.bsky.social/rss",
        "tier": 0,
        "is_bluesky": True,
    },
    {
        "name": "Bluesky: Wario64",
        "url": "https://bsky.app/profile/wario64.bsky.social/rss",
        "tier": 0,
        "is_bluesky": True,
        "filter_mode": "no_deals",
    },
    {
        "name": "Bluesky: Tom Warren",
        "url": "https://bsky.app/profile/tomwarren.co.uk/rss",
        "tier": 1,
        "is_bluesky": True,
    },
    {
        "name": "Bluesky: Stephen Totilo",
        "url": "https://bsky.app/profile/stephentotilo.bsky.social/rss",
        "tier": 1,
        "is_bluesky": True,
    },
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
    # Tier 0: Key Official Studio / Hardware / Tech YouTube Channels (0-min XML RSS)
    {
        "name": "YouTube: Digital Foundry",
        "url": "https://www.youtube.com/feeds/videos.xml?channel_id=UC9PBzalIcEQCsiIkq36PyUA",
        "tier": 0,
        "is_youtube": True,
    },
    {
        "name": "YouTube: Rockstar Games",
        "url": "https://www.youtube.com/feeds/videos.xml?user=RockstarGames",
        "tier": 0,
        "is_youtube": True,
    },
    {
        "name": "YouTube: The Game Awards",
        "url": "https://www.youtube.com/feeds/videos.xml?channel_id=UC_0CVCfC_3iuHqmyClu59Uw",
        "tier": 0,
        "is_youtube": True,
    },
    {
        "name": "YouTube: Valve",
        "url": "https://www.youtube.com/feeds/videos.xml?user=Valve",
        "tier": 0,
        "is_youtube": True,
    },
    {
        "name": "YouTube: NVIDIA GeForce",
        "url": "https://www.youtube.com/feeds/videos.xml?channel_id=UCL-g3eGJi1omSDSz48AML-g",
        "tier": 0,
        "is_youtube": True,
    },
    {
        "name": "YouTube: FromSoftware",
        "url": "https://www.youtube.com/feeds/videos.xml?user=FromSoftwareInc",
        "tier": 0,
        "is_youtube": True,
    },
    {
        "name": "YouTube: CD PROJEKT RED",
        "url": "https://www.youtube.com/feeds/videos.xml?user=CDPRED",
        "tier": 0,
        "is_youtube": True,
    },
    {
        "name": "YouTube: Larian Studios",
        "url": "https://www.youtube.com/feeds/videos.xml?user=LarianStudios",
        "tier": 0,
        "is_youtube": True,
    },
    # Tier 1: Platform Official YouTube Channels & Direct Official Blogs
    {
        "name": "YouTube: PlayStation",
        "url": "https://www.youtube.com/feeds/videos.xml?channel_id=UC-2Y8dQb0S6DtpxNgAKoJKA",
        "tier": 1,
        "is_youtube": True,
    },
    {
        "name": "YouTube: Xbox",
        "url": "https://www.youtube.com/feeds/videos.xml?channel_id=UCjBp_7RuDBUYbd1LegWEJ8g",
        "tier": 1,
        "is_youtube": True,
    },
    {
        "name": "YouTube: Nintendo America",
        "url": "https://www.youtube.com/feeds/videos.xml?channel_id=UCGIY_O-8vW4rfX98KlMkvRg",
        "tier": 1,
        "is_youtube": True,
    },
    {
        "name": "YouTube: Capcom USA",
        "url": "https://www.youtube.com/feeds/videos.xml?user=CapcomUnityVideos",
        "tier": 1,
        "is_youtube": True,
    },
    {
        "name": "YouTube: Bethesda Softworks",
        "url": "https://www.youtube.com/feeds/videos.xml?user=BethesdaSoftworks",
        "tier": 1,
        "is_youtube": True,
    },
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
    # Tier 1: Fast Insiders, GTA 6, Leaks, Patches & Hardware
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
        "name": "MP1st",
        "url": "https://mp1st.com/feed",
        "tier": 1,
    },
    {
        "name": "DSOGaming",
        "url": "https://www.dsogaming.com/feed/",
        "tier": 1,
    },
    # Tier 2: Fast Backup Gaming & Industry Wires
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


# ----------------------------- Text Cleaning & HTML Extraction -----------------------------

class ArticleTextExtractor(HTMLParser):
    """Lightweight stdlib HTML -> main article text extractor."""

    SKIP_TAGS = {
        "script", "style", "noscript", "svg", "nav", "footer",
        "header", "aside", "form", "iframe", "button", "select",
    }
    BLOCK_TAGS = {"p", "h1", "h2", "h3", "h4", "li", "blockquote", "tr", "div", "section"}

    def __init__(self) -> None:
        super().__init__()
        self.skip_depth = 0
        self.in_article = False
        self.article_depth = 0
        self.article_chunks: list[str] = []
        self.all_chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in self.SKIP_TAGS:
            self.skip_depth += 1
            return
        if t == "article":
            self.in_article = True
            self.article_depth += 1
        if t in self.BLOCK_TAGS and self.skip_depth == 0:
            if self.in_article:
                self.article_chunks.append("\n")
            self.all_chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self.SKIP_TAGS and self.skip_depth > 0:
            self.skip_depth -= 1
            return
        if t == "article" and self.article_depth > 0:
            self.article_depth -= 1
            if self.article_depth == 0:
                self.in_article = False

    def handle_data(self, data: str) -> None:
        if self.skip_depth > 0:
            return
        txt = re.sub(r"\s+", " ", data).strip()
        if not txt:
            return
        if self.in_article:
            self.article_chunks.append(txt + " ")
        self.all_chunks.append(txt + " ")

    def get_text(self, max_chars: int = 3200) -> str:
        article_joined = "".join(self.article_chunks)
        raw = article_joined if len(article_joined) >= 350 else "".join(self.all_chunks)
        lines: list[str] = []
        seen_lines: set[str] = set()
        for line in raw.splitlines():
            clean = re.sub(r"\s+", " ", line).strip()
            if len(clean) < 28:
                continue
            low = clean.lower()
            if any(
                noise in low
                for noise in (
                    "cookie", "subscribe to", "sign up for", "privacy policy",
                    "all rights reserved", "read more:", "related:", "follow us on",
                    "leave a comment", "advertisement",
                )
            ):
                continue
            if clean in seen_lines:
                continue
            seen_lines.add(clean)
            lines.append(clean)
        return "\n".join(lines)[:max_chars]


def strip_tags(text: str) -> str:
    if not text:
        return ""
    text = html.unescape(text)
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", text, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"</p\s*>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", " ", text)
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.splitlines()]
    return "\n".join(ln for ln in lines if ln).strip()


def clean_rss_text(text: str) -> str:
    """Remove common WordPress / RSS boilerplate while keeping all factual content."""
    text = strip_tags(text)
    if not text:
        return ""
    # Strip MP1st / WordPress RSS preambles and footers
    text = re.sub(
        r"Having trouble viewing the text\? You can always read the original article here:.*?(?:\n|$)",
        "",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(
        r"The post .*? appeared first on .*?(?:\n|$)",
        "",
        text,
        flags=re.IGNORECASE,
    )
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def clean_youtube_description(raw: str) -> str:
    """Strip sponsor promo blocks, affiliate URLs, and social footers from YouTube descriptions."""
    text = strip_tags(raw)
    if not text:
        return ""
    kept: list[str] = []
    skip_sponsor_block = False
    for line in text.splitlines():
        low = line.lower().strip()
        if not low:
            skip_sponsor_block = False
            continue
        if any(
            marker in low
            for marker in (
                "thanks to ", "sponsored by", "black friday deals", "check out their",
                "use code ", "discount - http", "subscribe for more", "follow us on",
                "merch!", "store.", "patreon.com", "join this channel",
            )
        ):
            skip_sponsor_block = True
            continue
        # Lines that are pure affiliate product promo with links
        if skip_sponsor_block and ("http://" in low or "https://" in low or "% discount" in low or "% off" in low):
            continue
        skip_sponsor_block = False
        # Remove bare URLs inline to keep prose dense
        cleaned_line = re.sub(r"https?://\S+", "", line).strip(" -|")
        if len(cleaned_line) >= 12:
            kept.append(cleaned_line)
    result = "\n".join(kept).strip()
    return result or text


def fetch_article_text(url: str) -> str:
    """Best-effort fetch of main article body for Pass-2 fact enrichment."""
    if (
        not url
        or "youtube.com" in url
        or "youtu.be" in url
        or "bsky.app" in url
        or "github.com/github/dmca" in url
    ):
        return ""
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": BROWSER_UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=ARTICLE_TIMEOUT) as resp:
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if "html" not in ctype and "text" not in ctype:
                return ""
            raw = resp.read(ARTICLE_MAX_BYTES).decode("utf-8", errors="ignore")
        parser = ArticleTextExtractor()
        parser.feed(raw)
        extracted = parser.get_text(max_chars=3200)
        return extracted if len(extracted) >= 260 else ""
    except Exception:
        return ""


# ----------------------------- Utilities & State -----------------------------

def parse_dt(raw: str | None) -> datetime | None:
    if not raw:
        return None
    raw = raw.strip()
    try:
        dt = email.utils.parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        pass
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


TOPIC_STOPWORDS = {
    "the", "and", "for", "with", "from", "into", "over", "after", "ahead", "about",
    "that", "this", "these", "those", "have", "has", "had", "will", "would", "could",
    "should", "are", "was", "were", "been", "being", "its", "their", "your", "our",
    "new", "official", "officially", "game", "games", "gaming", "video", "watch",
    "trailer", "trailers", "teaser", "reveal", "revealed", "reveals", "announce",
    "announced", "announces", "announcement", "first", "look", "full", "gameplay",
    "story", "cinematic", "launch", "launches", "launching", "release", "releases",
    "releasing", "coming", "set", "gets", "get", "now", "out", "here", "all", "more",
    "awards", "award", "tga", "show", "showcase", "edition", "series", "animated",
    "anthology", "expansion", "remake", "remaster", "prequel", "sequel", "report",
    "reports", "reportedly", "says", "said", "per", "via", "confirm", "confirmed",
    "confirms", "details", "detailed", "features", "featuring", "shows", "showing",
    "xbox", "playstation", "ps5", "ps4", "pc", "steam", "switch", "nintendo",
    "2025", "2026", "2027", "2028", "2029", "january", "february", "march", "april",
    "may", "june", "july", "august", "september", "october", "november", "december",
    "spring", "summer", "fall", "autumn", "winter",
}

FRESH_UPDATE_CUES = (
    "clarif", "respond", "react", "apolog", "delay", "cancel", "shut down",
    "debunk", "deny", "denies", "not coming", "error", "mistake", "fake", "false",
    "patch", "hotfix", "fix", "ban", "sue", "lawsuit", "layoff", "million copies",
    "sales", "benchmark", "fps", "specs", "price", "boycott", "outage", "leak",
)

LATE_TRAILER_CUES = (
    "reveal trailer", "announcement trailer", "official trailer",
    "gameplay trailer", "launch trailer", "the game awards 2026 trailer",
    "game awards trailer", "teaser trailer", "story trailer",
)


def extract_topic_tokens(text: str) -> set[str]:
    """Extract specific entity/subject tokens (including sequel digits) for topic dedup."""
    if not text:
        return set()
    cleaned = re.sub(r"https?://\S+", " ", text.lower())
    cleaned = cleaned.replace("’", "'").replace("'s", " ")
    raw_tokens = re.findall(r"[a-z0-9]+", cleaned)
    tokens: set[str] = set()
    for tok in raw_tokens:
        if tok in TOPIC_STOPWORDS:
            continue
        if len(tok) == 1 and not tok.isdigit():
            continue
        tokens.add(tok)
    return tokens


def topics_match(tokens_a: set[str], tokens_b: set[str]) -> bool:
    """Return True if two token sets refer to the same core news subject without false positives."""
    if not tokens_a or not tokens_b:
        return False
    shared = tokens_a & tokens_b
    min_len = min(len(tokens_a), len(tokens_b))
    if len(shared) >= 3 and (len(shared) / min_len) >= 0.65:
        return True
    if len(shared) == 2 and min_len == 2:
        # Avoid matching bare sequel-only pairs like {"gta", "6"} unless both titles are literally just that
        non_digit = [t for t in shared if not t.isdigit()]
        if len(non_digit) >= 2 or any(len(t) >= 4 for t in shared):
            # Still guard against ultra-broad franchise+number pairs like ("gta", "6")
            if shared not in ({"gta", "6"}, {"gta", "vi"}, {"ps5", "pro"}, {"switch", "2"}):
                return True
    return False


def is_late_echo_of_seen_title(
    title: str,
    summary: str,
    item_dt: datetime,
    seen_titles: list[dict[str, Any]],
) -> tuple[bool, str | None]:
    """
    Detect delayed re-uploads or late media write-ups (e.g. Gematsu/Xbox posting a TGA reveal
    16 hours later with a fresh pubDate) by checking whether an earlier source already published
    the same subject at least LATE_ECHO_HOURS before this item's own timestamp.
    Genuine new developments (clarifications, delays, cancellations, specs, sales) are allowed through.
    """
    cand_tokens = extract_topic_tokens(title)
    if len(cand_tokens) < 2:
        return False, None
    low_full = f"{title} {summary[:260]}".lower()
    is_trailer_reupload = any(c in low_full for c in LATE_TRAILER_CUES)
    has_update_cue = (not is_trailer_reupload) and any(c in low_full for c in FRESH_UPDATE_CUES)
    if has_update_cue:
        return False, None

    for rec in seen_titles:
        first_dt = parse_dt(rec.get("first_seen_utc"))
        if first_dt is None:
            continue
        lag_hours = (item_dt - first_dt).total_seconds() / 3600.0
        if lag_hours < LATE_ECHO_HOURS:
            continue
        prev_tokens = set(rec.get("tokens", []))
        if topics_match(cand_tokens, prev_tokens):
            src = rec.get("source", "another feed")
            return True, f"already seen {lag_hours:.1f}h earlier on {src}"
    return False, None


def filter_duplicate_picks(
    picks: list[dict[str, Any]],
    items_by_id: dict[str, dict[str, Any]],
    recent_alerts: list[dict[str, str]],
) -> list[dict[str, Any]]:
    """Programmatic hard dedup guard after Pass-1 Triage (prevents LLM duplicate slips)."""
    existing_slugs: set[str] = set()
    existing_token_sets: list[set[str]] = []
    for r in recent_alerts:
        slug = str(r.get("topic", "")).strip().lower()
        if slug:
            existing_slugs.add(slug)
        toks = extract_topic_tokens(f"{r.get('summary', '')} {slug.replace('-', ' ')}")
        if toks:
            existing_token_sets.append(toks)

    accepted: list[dict[str, Any]] = []
    batch_slugs: set[str] = set()
    batch_token_sets: list[set[str]] = []

    for p in picks:
        item_id = str(p.get("id", "")).strip()
        if not item_id or item_id not in items_by_id:
            continue
        it = items_by_id[item_id]
        tier = str(p.get("tier", "HOT")).upper()
        slug = str(p.get("topic_slug", "")).strip().lower()
        cand_tokens = extract_topic_tokens(f"{it.get('title', '')} {slug.replace('-', ' ')}")

        # Always deduplicate within the same run batch
        if (slug and slug in batch_slugs) or any(topics_match(cand_tokens, bt) for bt in batch_token_sets):
            print(f"[INFO] Dedup dropped same-batch duplicate: {slug or it['title'][:60]}")
            continue

        # Block duplicates of anything already sent in last 72h (unless genuine UPDATE with fresh angle)
        slug_dup = bool(slug and slug in existing_slugs)
        title_dup = any(topics_match(cand_tokens, et) for et in existing_token_sets)
        if slug_dup or (title_dup and tier != "UPDATE"):
            print(f"[INFO] Dedup dropped already-sent topic ({slug}): {it['title'][:70]}")
            continue

        accepted.append(p)
        if slug:
            batch_slugs.add(slug)
        if cand_tokens:
            batch_token_sets.append(cand_tokens)

    return accepted


def load_state() -> tuple[dict[str, str], list[dict[str, str]], dict[str, str], list[dict[str, Any]]]:
    if not STATE_PATH.exists():
        return {}, [], {}, []
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        seen = data.get("seen", {})
        if not isinstance(seen, dict):
            seen = {}
        recent = data.get("recent_alerts", [])
        if not isinstance(recent, list):
            recent = []
        reminded = data.get("reminded_events", {})
        if not isinstance(reminded, dict):
            reminded = {}
        seen_titles = data.get("seen_titles", [])
        if not isinstance(seen_titles, list):
            seen_titles = []

        now_utc = datetime.now(timezone.utc)
        cutoff = now_utc - timedelta(hours=RECENT_ALERT_TTL_HOURS)
        fresh_recent: list[dict[str, str]] = []
        for rec in recent:
            if not isinstance(rec, dict):
                continue
            dt = parse_dt(rec.get("sent_utc"))
            if dt is None or dt >= cutoff:
                fresh_recent.append(rec)

        titles_cutoff = now_utc - timedelta(hours=SEEN_TITLES_TTL_HOURS)
        fresh_titles: list[dict[str, Any]] = []
        for rec in seen_titles:
            if not isinstance(rec, dict):
                continue
            dt = parse_dt(rec.get("first_seen_utc"))
            if dt is None or dt >= titles_cutoff:
                fresh_titles.append(rec)

        return seen, fresh_recent[-MAX_RECENT_ALERTS:], reminded, fresh_titles[-MAX_SEEN_TITLES:]
    except Exception as exc:
        print(f"[WARN] Failed to load state: {exc}")
        return {}, [], {}, []


def save_state(
    seen: dict[str, str],
    recent_alerts: list[dict[str, str]],
    reminded_events: dict[str, str] | None = None,
    seen_titles: list[dict[str, Any]] | None = None,
) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    seen_items = sorted(seen.items(), key=lambda kv: kv[1], reverse=True)[:MAX_SEEN_IDS]
    now_utc = datetime.now(timezone.utc)
    cutoff = now_utc - timedelta(hours=RECENT_ALERT_TTL_HOURS)
    pruned_recent: list[dict[str, str]] = []
    for rec in recent_alerts:
        dt = parse_dt(rec.get("sent_utc"))
        if dt is None or dt >= cutoff:
            pruned_recent.append(rec)
    pruned_recent = pruned_recent[-MAX_RECENT_ALERTS:]

    titles_cutoff = now_utc - timedelta(hours=SEEN_TITLES_TTL_HOURS)
    pruned_titles: list[dict[str, Any]] = []
    for rec in (seen_titles or []):
        if not isinstance(rec, dict):
            continue
        dt = parse_dt(rec.get("first_seen_utc"))
        if dt is None or dt >= titles_cutoff:
            pruned_titles.append(rec)
    pruned_titles = pruned_titles[-MAX_SEEN_TITLES:]

    payload = {
        "seen": dict(seen_items),
        "recent_alerts": pruned_recent,
        "reminded_events": dict(reminded_events or {}),
        "seen_titles": pruned_titles,
        "updated_utc": now_utc.isoformat(),
    }
    STATE_PATH.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


# ----------------------------- Upcoming Event Reminders -----------------------------

def load_events() -> list[dict[str, Any]]:
    if not EVENTS_PATH.exists():
        return []
    try:
        data = json.loads(EVENTS_PATH.read_text(encoding="utf-8"))
        events = data.get("events", [])
        return events if isinstance(events, list) else []
    except Exception as exc:
        print(f"[WARN] Failed to load events.json: {exc}")
        return []


def find_due_event_reminders(
    events: list[dict[str, Any]],
    reminded_events: dict[str, str],
    now_utc: datetime,
) -> list[tuple[dict[str, Any], datetime]]:
    """Return events whose 5-hour pre-post reminder window is active and not yet sent."""
    due: list[tuple[dict[str, Any], datetime]] = []
    for ev in events:
        if not isinstance(ev, dict):
            continue
        eid = str(ev.get("id", "")).strip()
        if not eid or eid in reminded_events:
            continue
        post_dt = parse_dt(ev.get("post_target_utc"))
        if post_dt is None:
            continue
        lead_hours = float(ev.get("remind_hours_before", 5))
        remind_at = post_dt - timedelta(hours=lead_hours)
        expire_at = post_dt + timedelta(hours=1)
        if remind_at <= now_utc <= expire_at:
            due.append((ev, post_dt))
    due.sort(key=lambda pair: pair[1])
    return due


def format_event_reminders(
    due_events: list[tuple[dict[str, Any], datetime]],
    now_utc: datetime,
    now_local: datetime,
    now_x: datetime,
) -> list[str]:
    header = (
        f"⏰ <b>НАПОМИНАНИЕ О СОБЫТИИ (подготовка поста)</b>\n"
        f"🕒 {now_local.strftime('%d.%m %H:%M')} (UTC+2) · {now_x.strftime('%I:%M %p').lstrip('0')} X\n"
    )
    blocks: list[str] = []
    for ev, post_dt in due_events:
        post_local = post_dt.astimezone(LOCAL_OFFSET)
        post_x = post_dt.astimezone(SCHEDULER_OFFSET)
        rem_sec = int((post_dt - now_utc).total_seconds())
        if rem_sec <= 0:
            countdown = "пора выкладывать прямо сейчас!"
        else:
            hrs, rem = divmod(rem_sec // 60, 60)
            countdown = f"~{hrs} ч {rem:02d} мин" if hrs > 0 else f"~{rem} мин"

        title = html.escape(str(ev.get("title_ru", "")).strip())
        angle = html.escape(str(ev.get("angle_ru", "")).strip())
        visual = html.escape(str(ev.get("visual_ru", "")).strip())
        url = str(ev.get("url", "")).strip()
        link_line = f'🔗 <a href="{html.escape(url, quote=True)}">Открыть источник</a>' if url else ""

        block = (
            f"\n📌 <b>{title}</b>\n"
            f"• <b>Когда пост:</b> {post_local.strftime('%d.%m %H:%M')} (UTC+2) · "
            f"<b>{post_x.strftime('%I:%M %p').lstrip('0')} X</b> (осталось {countdown})\n"
            f"• <b>Угол:</b> {angle}\n"
            f"• <b>Визуал:</b> {visual}"
            + (f"\n{link_line}" if link_line else "")
        )
        blocks.append(block)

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


# ----------------------------- Feed Fetcher -----------------------------

def fetch_single_feed(feed: dict[str, Any]) -> list[dict[str, Any]]:
    url = feed["url"]
    name = feed["name"]
    tier = feed.get("tier", 2)
    filter_mode = feed.get("filter_mode")
    is_youtube = bool(feed.get("is_youtube", False))

    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/atom+xml, application/rss+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
        },
    )
    raw_bytes = b""
    last_err: Exception | None = None
    for attempt in range(2):
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
                raw_bytes = resp.read()
            last_err = None
            break
        except Exception as exc:
            last_err = exc
            if attempt == 0:
                time.sleep(0.8)
    if last_err is not None:
        print(f"[WARN] Feed failed ({name}): {last_err}")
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
            summary_raw = ""
            content_raw = ""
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
                elif ctag == "summary" and not summary_raw:
                    summary_raw = "".join(child.itertext())
                elif ctag == "content" and not content_raw:
                    content_raw = "".join(child.itertext())
                elif ctag == "group":  # YouTube media:group
                    for sub in child:
                        if local_tag(sub.tag) == "description" and not content_raw:
                            content_raw = "".join(sub.itertext())
                elif ctag in ("published", "updated"):
                    if ctag == "published" or not pub_raw:
                        pub_raw = (child.text or "").strip()

            if is_youtube:
                if "/shorts/" in link.lower():
                    continue
                full_text = clean_youtube_description(content_raw or summary_raw)
            else:
                full_text = clean_rss_text(content_raw or summary_raw)

            if title:
                entries.append(
                    {
                        "source": name,
                        "tier": tier,
                        "title": title,
                        "link": link,
                        "summary": full_text[:650],
                        "full_text": full_text[:3400],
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
            desc_raw = ""
            encoded_raw = ""
            pub_raw = ""
            for child in item:
                ctag = local_tag(child.tag)
                if ctag == "title":
                    title = strip_tags("".join(child.itertext()))
                elif ctag == "link" and not link:
                    link = (child.text or "").strip()
                elif ctag == "description" and not desc_raw:
                    desc_raw = "".join(child.itertext())
                elif ctag == "encoded" and not encoded_raw:
                    encoded_raw = "".join(child.itertext())
                elif ctag in ("pubDate", "date", "published") and not pub_raw:
                    pub_raw = (child.text or "").strip()

            # Prefer full <content:encoded> over short <description> when richer
            clean_desc = clean_rss_text(desc_raw)
            clean_enc = clean_rss_text(encoded_raw)
            best_full = clean_enc if len(clean_enc) > len(clean_desc) else clean_desc
            # Bluesky RSS items have no <title> tag; synthesize one from the first line
            if not title and best_full:
                first_line = best_full.splitlines()[0].strip()
                title = first_line[:140]
            if title:
                entries.append(
                    {
                        "source": name,
                        "tier": tier,
                        "title": title,
                        "link": link,
                        "summary": best_full[:650],
                        "full_text": best_full[:3400],
                        "published_dt": parse_dt(pub_raw),
                    }
                )

    # Apply pre-filters for noisy universal streams (GitHub DMCA / SEC / retail deals)
    filtered: list[dict[str, Any]] = []
    for e in entries:
        haystack = f"{e['title']} {e['summary']} {e['link']}".lower()
        if filter_mode == "dmca":
            if not any(kw in haystack for kw in DMCA_KEYWORDS):
                continue
        elif filter_mode == "sec":
            if not any(form.lower() in e["title"].lower() for form in SEC_IMPORTANT_FORMS):
                continue
        elif filter_mode == "no_deals":
            if is_retail_deal_spam(haystack):
                continue
        filtered.append(e)

    return filtered


def is_retail_deal_spam(haystack_lower: str) -> bool:
    """Filter out retail discount/affiliate posts (e.g. Amazon deals on Wario64) while keeping real news."""
    if any(marker in haystack_lower for marker in DEAL_SPAM_MARKERS):
        return True
    # Pure price-drop pattern like "is $29.99" / "($19.99)" without major breaking news cues
    if re.search(r"\b(?:is|for)\s+\$\d+", haystack_lower) and not any(
        cue in haystack_lower
        for cue in ("gta", "rockstar", "switch 2", "ps5 pro", "valve", "steam", "nvidia", "leak", "announced", "trailer", "delay")
    ):
        return True
    return False


def collect_new_items(
    seen: dict[str, str],
    is_first_run: bool,
    seen_titles: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, str], dict[str, str], list[dict[str, Any]]]:
    """
    Returns:
      - candidate fresh items (up to MAX_ITEMS_TO_LLM)
      - baseline_seen (existing seen + stale/already-filtered/echo IDs)
      - fresh_id_map ({item_id: iso_timestamp} for candidate fresh items, committed only after successful processing)
      - updated_seen_titles (history of all observed topic tokens to catch 4h-48h late re-uploads/echoes)
    """
    now_utc = datetime.now(timezone.utc)
    cutoff_utc = now_utc - timedelta(hours=LOOKBACK_HOURS)
    new_items: list[dict[str, Any]] = []
    baseline_seen = dict(seen)
    fresh_id_map: dict[str, str] = {}
    seen_in_cycle: set[str] = set()
    updated_titles: list[dict[str, Any]] = list(seen_titles or [])
    skipped_echoes = 0

    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(fetch_single_feed, FEEDS))

    total_fetched = sum(len(r) for r in results)
    print(f"[INFO] Fetched {total_fetched} entries across {len(FEEDS)} primary feeds.")

    # Pre-seed updated_titles oldest-first from ALL fetched entries (including already-seen ones)
    # within SEEN_TITLES_TTL_HOURS so first_seen_utc always reflects the earliest source that broke a story.
    all_entries_flat: list[dict[str, Any]] = [item for feed_entries in results for item in feed_entries]
    titles_cutoff_utc = now_utc - timedelta(hours=SEEN_TITLES_TTL_HOURS)
    for item in sorted(
        all_entries_flat,
        key=lambda x: (x["published_dt"] or now_utc).timestamp(),
    ):
        pub_dt = item["published_dt"]
        if pub_dt is None or pub_dt < titles_cutoff_utc:
            continue
        toks = extract_topic_tokens(item["title"])
        if len(toks) < 2:
            continue
        if not any(topics_match(toks, set(r.get("tokens", []))) for r in updated_titles):
            updated_titles.append(
                {
                    "tokens": sorted(toks)[:12],
                    "source": item["source"][:40],
                    "first_seen_utc": pub_dt.isoformat(),
                }
            )

    for feed_entries in results:
        for item in feed_entries:
            item_id = make_item_id(item["source"], item["link"], item["title"])
            if item_id in baseline_seen or item_id in seen_in_cycle:
                continue
            seen_in_cycle.add(item_id)

            pub_dt = item["published_dt"]
            iso_ts = (pub_dt or now_utc).isoformat()

            # Stale items older than LOOKBACK_HOURS go straight into baseline_seen
            if pub_dt is not None and pub_dt < cutoff_utc:
                baseline_seen[item_id] = iso_ts
                continue

            # Drop delayed re-uploads / late write-ups of announcements already seen hours earlier
            is_echo, echo_reason = is_late_echo_of_seen_title(
                item["title"], item.get("summary", ""), (pub_dt or now_utc), updated_titles
            )
            if is_echo:
                baseline_seen[item_id] = iso_ts
                skipped_echoes += 1
                print(f"[INFO] Dropped stale echo ({echo_reason}): [{item['source']}] {item['title'][:80]}")
                continue

            dt_display = (pub_dt or now_utc).astimezone(LOCAL_OFFSET)
            item["id"] = item_id
            item["published_local"] = dt_display.strftime("%d.%m %H:%M")
            item["sort_ts"] = (pub_dt or now_utc).timestamp()
            fresh_id_map[item_id] = iso_ts
            new_items.append(item)

    if skipped_echoes:
        print(f"[INFO] Filtered {skipped_echoes} delayed echo/re-upload item(s) before triage.")

    # Sort: newest first within high priority so urgent breaking news never stalls behind old backlog
    new_items.sort(key=lambda x: (x["tier"], -x["sort_ts"]))
    selected_items = new_items[:MAX_ITEMS_TO_LLM]
    overflow_items = new_items[MAX_ITEMS_TO_LLM:]
    for ov in overflow_items:
        # Never let huge event bursts build a multi-hour backlog queue
        baseline_seen[ov["id"]] = fresh_id_map[ov["id"]]
    selected_id_map = {it["id"]: fresh_id_map[it["id"]] for it in selected_items}

    if is_first_run:
        print(f"[INFO] First run baseline seeded ({len(baseline_seen) + len(selected_id_map)} items). Picking freshest window.")

    return selected_items, baseline_seen, selected_id_map, updated_titles[-MAX_SEEN_TITLES:]


# ----------------------------- Gemini Two-Pass Pipeline -----------------------------

def call_gemini_json(
    api_key: str,
    prompt: str,
    label: str = "Gemini",
    preferred_model: str | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    payload = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.15,
            "responseMimeType": "application/json",
        },
    }
    body = json.dumps(payload).encode("utf-8")

    models = list(GEMINI_MODELS)
    if preferred_model and preferred_model in models:
        models.remove(preferred_model)
        models.insert(0, preferred_model)

    for model in models:
        endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        for attempt in range(2):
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
                with urllib.request.urlopen(req, timeout=30) as resp:
                    raw = json.loads(resp.read().decode("utf-8"))
                text = raw["candidates"][0]["content"]["parts"][0]["text"].strip()
                text = re.sub(r"^```(?:json)?\s*", "", text)
                text = re.sub(r"\s*```$", "", text)
                parsed = json.loads(text)
                if isinstance(parsed, dict):
                    print(f"[INFO] {label} via '{model}' succeeded.")
                    return parsed, model
            except urllib.error.HTTPError as exc:
                err_body = exc.read().decode("utf-8", errors="ignore")[:220].replace("\n", " ")
                print(f"[WARN] {label} '{model}' HTTP {exc.code}: {err_body}")
                # On 503 high-demand spikes, immediately fall over to the next healthy model
                if exc.code in (500, 502, 504) and attempt == 0:
                    time.sleep(1.5)
                    continue
                break
            except Exception as exc:
                print(f"[WARN] {label} '{model}' failed: {exc}")
                # On timeout, fail over directly to the next model instead of waiting another 30s
                break

    return None, None


def build_triage_prompt(
    items: list[dict[str, Any]], recent_alerts: list[dict[str, str]], is_first_run: bool
) -> str:
    compact = [
        {
            "id": it["id"],
            "source": it["source"],
            "tier": it["tier"],
            "time_local": it["published_local"],
            "title": it["title"],
            "summary": it["summary"],
        }
        for it in items
    ]
    now_local_str = datetime.now(timezone.utc).astimezone(LOCAL_OFFSET).strftime("%d.%m.%Y %H:%M (UTC+2)")
    already_sent = [
        f"{r.get('topic', '')}: {r.get('summary', '')}"
        for r in recent_alerts[-200:]
    ]
    max_picks = 4 if is_first_run else 5

    return f"""Ты — максимально жёсткий новостной редактор и охотник за инсайдами для англоязычного игрового X-аккаунта.
ТЕКУЩЕЕ ВРЕМЯ: {now_local_str}.
Задача (ЭТАП 1 — ОТБОР): просмотри свежие записи из первоисточников и выбери ТОЛЬКО настоящие бомбы и сильные вирусные инфоповоды, которые реально случились СЕЙЧАС и способны взорвать игровой X (Twitter).

ГЛАВНЫЕ ПРИОРИТЕТЫ (высший балл):
1. GTA 6 / Rockstar Games (патчи, баги, глитчи, ПК-порт, DMCA Take-Two, GTA 6 Online, разборы, сливы, рекорды, актёры).
2. Технические и консольные споры / железо (Digital Foundry, PS5 Pro, PS Portal, Switch 2 FPS/графика, NVIDIA / RTX / DLSS / суды / скандалы, железо Valve).
3. Крупнейшие события индустрии: громкие анонсы/трейлеры топ-студий (FromSoftware, CDPR, Larian, Valve, Sony, Xbox, Nintendo, Capcom, Bethesda), The Game Awards, крупные сливы, скандалы с ценами/дисками/закрытиями/увольнениями/покупками студий, рекорды Steam.

ЖЁСТКО ОТСЕИВАЙ (НИКОГДА не выбирай):
- ЗАПОЗДАЛЫЕ ПЕРЕЗАЛИВЫ И ПЕРЕСКАЗЫ: если на YouTube (Xbox / PlayStation) или Bluesky (Gematsu) с опозданием на 6–24 часа перезалили трейлер с уже прошедшего шоу (например, The Game Awards / Summer Game Fest) или написали догоняющую заметку про вчерашний анонс — НИКОГДА не бери это как «СРОЧНО»! Бери ТОЛЬКО реально свежие события последних 1–3 часов!
- Мелкие/нишевые инди (cozy games, неизвестные пиксель-арт проекты), обычные даты выхода мелких игр, ежедневные головоломки, гайды ("Where to find...", "How to..."), списки скидок/распродаж, ресток уже вышедших консолей/игр и ссылки на магазины (Nintendo Store, Amazon, Best Buy, buff.ly — НИКОГДА не принимай ресток в магазине за новый анонс!), мелкий киберспорт, рекламу мерча, опросы сайтов ("Poll: ..."), минорные утилиты/драйверы без громкой фичи.
- Если в списке НЕТ реально жёстких, СВЕЖИХ инфоповодов — верни строго {{"picks": []}}. Лучше промолчать, чем слать старьё или проходняк!

УЖЕ ОТПРАВЛЕННЫЕ ТЕМЫ ЗА ПОСЛЕДНИЕ 72 ЧАСА (СТРОГО НЕ ДУБЛИРОВАТЬ, даже если ту же новость перепечатал другой сайт или перезалил другой YouTube-канал! Повторно бери ТОЛЬКО если появился реально крупный новый поворот/опровержение/официальный ответ — тогда ставь tier="UPDATE"):
{json.dumps(already_sent, ensure_ascii=False)}

ФОРМАТ ОТВЕТА — строго валидный JSON без лишнего текста:
{{
  "picks": [
    {{
      "id": "точный id из входных данных",
      "tier": "RED" | "HOT" | "UPDATE",
      "topic_slug": "short-english-kebab-slug-for-dedup"
    }}
  ]
}}
- Выбери максимум {max_picks} самых сильных и РАЗНЫХ новостей (объединяй дубли одной темы с разных сайтов в 1 лучший первоисточник).
- "RED" ставь ТОЛЬКО для срочных бомб (DMCA Take-Two/Nintendo, свежий разбор DF, крупный патч/слив GTA 6, трейлер/анонс ААА-уровня, крупный суд/обвал NVIDIA, закрытие/покупка крупной студии).

СВЕЖИЕ ЗАПИСИ:
{json.dumps(compact, ensure_ascii=False)}
"""


def build_brief_prompt(enriched_picks: list[dict[str, Any]]) -> str:
    return f"""Ты — точный новостной редактор для англоязычного игрового X-аккаунта.
Задача (ЭТАП 2 — ФИНАЛЬНАЯ КАРТОЧКА): на основе ПОЛНЫХ проверенных текстов выбранных первоисточников оформи короткие, хлёсткие русские карточки для Telegram.

КРИТИЧЕСКИЕ ПРАВИЛА ФАКТЧЕКИНГА (НАРУШАТЬ ЗАПРЕЩЕНО):
1. НИЧЕГО НЕ ВЫДУМЫВАЙ и НЕ ДОДУМЫВАЙ сверх входного текста! Если в тексте не упоминаются просадки FPS на PS5 — не пиши про них.
2. Извлекай МАКСИМУМ КОНКРЕТИКИ из полного текста: точные имена актёров/разработчиков/аналитиков, реальные цифры бенчмарков (FPS, ms, % — и если заголовок преувеличивает по сравнению с реальными тестами в тексте, укажи реальные цифры!), названия студий, патчей, игр и точные цитаты.
3. Если это слух или утечка — явно пометь словом «Слух:» или «Утечка:».
4. Поле "angle_ru" — только 1 острый угол захода для поста в X на русском (под реплаи, закладки, холивар или иронию). БЕЗ готового английского твита!

ФОРМАТ ОТВЕТА — строго валидный JSON:
{{
  "alerts": [
    {{
      "tier": "RED" | "HOT" | "UPDATE",
      "topic_slug": "точный topic_slug из входа",
      "topic_en": "Short neutral 6-10 word English topic summary for dedup log",
      "headline_ru": "Короткий хлёсткий заголовок на русском (до 110 символов)",
      "facts_ru": "2-3 плотных предложения на русском со всеми точными фактами, именами и цифрами СТРОГО из входного текста.",
      "angle_ru": "1 конкретный угол подачи для X (без готового английского твита)",
      "visual_ru": "Конкретная идея визуала или Quote Post",
      "source": "Точное название источника из входа",
      "time_local": "Точное time_local из входа",
      "url": "Точная ссылка url из входа"
    }}
  ]
}}

ВЫБРАННЫЕ НОВОСТИ С ПОЛНЫМ ТЕКСТОМ ПЕРВОИСТОЧНИКОВ:
{json.dumps(enriched_picks, ensure_ascii=False)}
"""


def enrich_picked_items(picks: list[dict[str, Any]], items_by_id: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    selected: list[tuple[dict[str, Any], dict[str, Any]]] = []
    seen_ids: set[str] = set()
    for p in picks:
        item_id = str(p.get("id", "")).strip()
        if not item_id or item_id in seen_ids or item_id not in items_by_id:
            continue
        seen_ids.add(item_id)
        selected.append((p, items_by_id[item_id]))

    def _enrich_one(pair: tuple[dict[str, Any], dict[str, Any]]) -> dict[str, Any]:
        pick, it = pair
        body_text = it.get("full_text") or it.get("summary") or ""
        # If RSS body is thin (< 750 chars), try fetching the full article HTML
        if len(body_text) < 750 and it.get("link"):
            fetched = fetch_article_text(it["link"])
            if len(fetched) > len(body_text):
                body_text = fetched
                print(f"[INFO] Enriched full article ({len(fetched)} chars) from {it['source']}.")
        return {
            "tier": str(pick.get("tier", "HOT")).upper(),
            "topic_slug": str(pick.get("topic_slug", it["id"])).strip()[:80],
            "source": it["source"],
            "time_local": it["published_local"],
            "url": it["link"],
            "title": it["title"],
            "full_text": body_text[:3400],
        }

    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
        return list(pool.map(_enrich_one, selected))


# ----------------------------- Telegram Sender -----------------------------

def format_telegram_messages(alerts: list[dict[str, Any]], now_local: datetime, now_x: datetime) -> list[str]:
    header = (
        f"🛰 <b>First-Source Gaming Radar</b>\n"
        f"🕒 {now_local.strftime('%d.%m %H:%M')} (UTC+2) · {now_x.strftime('%I:%M %p').lstrip('0')} X\n"
    )
    badge_map = {
        "RED": "🚨 <b>СРОЧНО</b>",
        "UPDATE": "🔄 <b>АПДЕЙТ</b>",
        "HOT": "🔥 <b>ГОРЯЧО</b>",
    }
    blocks: list[str] = []
    for a in alerts:
        tier_key = str(a.get("tier", "HOT")).upper()
        badge = badge_map.get(tier_key, "🔥 <b>ГОРЯЧО</b>")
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
    for parse_mode in ("HTML", None):
        payload_dict: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text if parse_mode == "HTML" else strip_tags(text),
            "disable_web_page_preview": True,
        }
        if parse_mode:
            payload_dict["parse_mode"] = parse_mode
        payload = json.dumps(payload_dict).encode("utf-8")

        for attempt in range(3):
            req = urllib.request.Request(
                url,
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=20) as resp:
                    res = json.loads(resp.read().decode("utf-8"))
                    if res.get("ok"):
                        return
                    raise RuntimeError(f"Telegram API error: {res}")
            except urllib.error.HTTPError as exc:
                err_txt = exc.read().decode("utf-8", errors="ignore")[:200]
                if exc.code == 400 and parse_mode == "HTML":
                    print(f"[WARN] Telegram HTML rejected (400), retrying plain text: {err_txt}")
                    break
                if exc.code in (429, 500, 502, 503, 504) and attempt < 2:
                    time.sleep(2.0 * (attempt + 1))
                    continue
                raise RuntimeError(f"Telegram HTTP {exc.code}: {err_txt}") from exc
            except Exception as exc:
                if attempt < 2:
                    time.sleep(2.0 * (attempt + 1))
                    continue
                raise exc


# ----------------------------- Main -----------------------------

def main() -> int:
    dry_run = os.getenv("DRY_RUN", "0") == "1"
    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    tg_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    tg_chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()

    seen, recent_alerts, reminded_events, seen_titles = load_state()
    is_first_run = len(seen) == 0

    now_utc_start = datetime.now(timezone.utc)
    events = load_events()
    due_events = find_due_event_reminders(events, reminded_events, now_utc_start)
    updated_reminded = dict(reminded_events)
    if due_events:
        rem_msgs = format_event_reminders(
            due_events,
            now_utc_start,
            now_utc_start.astimezone(LOCAL_OFFSET),
            now_utc_start.astimezone(SCHEDULER_OFFSET),
        )
        if dry_run:
            print("\n" + "=" * 60)
            print("DRY RUN — EVENT REMINDER PREVIEW:")
            print("=" * 60)
            for msg in rem_msgs:
                print(msg)
                print("-" * 40)
        else:
            if not tg_token or not tg_chat_id:
                print("[ERROR] TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID missing for event reminder!", file=sys.stderr)
                return 1
            for msg in rem_msgs:
                send_telegram(tg_token, tg_chat_id, msg)
            for ev, _ in due_events:
                updated_reminded[str(ev["id"])] = now_utc_start.isoformat()
            print(f"[INFO] Sent {len(rem_msgs)} event reminder message(s) for {len(due_events)} event(s).")

    new_items, baseline_seen, fresh_id_map, updated_seen_titles = collect_new_items(
        seen, is_first_run, seen_titles
    )
    print(f"[INFO] Candidate fresh items after dedup: {len(new_items)}")

    alerts: list[dict[str, Any]] = []
    gemini_processed_ok = False
    fallback_sent_ids: set[str] = set()

    if new_items:
        if gemini_key:
            triage_prompt = build_triage_prompt(new_items, recent_alerts, is_first_run)
            triage_res, working_model = call_gemini_json(gemini_key, triage_prompt, label="Gemini Pass-1 Triage")
            if triage_res is not None and isinstance(triage_res.get("picks"), list):
                gemini_processed_ok = True
                raw_picks = triage_res["picks"]
                items_by_id = {it["id"]: it for it in new_items}
                picks = filter_duplicate_picks(raw_picks, items_by_id, recent_alerts)
                print(f"[INFO] Pass-1 selected {len(raw_picks)} item(s); {len(picks)} passed hard dedup.")
                if picks:
                    enriched = enrich_picked_items(picks, items_by_id)
                    if enriched:
                        brief_prompt = build_brief_prompt(enriched)
                        brief_res, _ = call_gemini_json(
                            gemini_key,
                            brief_prompt,
                            label="Gemini Pass-2 Enrich",
                            preferred_model=working_model,
                        )
                        if brief_res is not None and isinstance(brief_res.get("alerts"), list):
                            enriched_by_url = {ep["url"]: ep for ep in enriched}
                            for al in brief_res["alerts"]:
                                if not str(al.get("facts_ru", "")).strip():
                                    ep_match = enriched_by_url.get(str(al.get("url", "")).strip())
                                    al["facts_ru"] = (
                                        (ep_match["full_text"][:320] if ep_match else "")
                                        or str(al.get("headline_ru", ""))
                                        or "Подробности в первоисточнике."
                                    )
                            alerts = brief_res["alerts"]
                        else:
                            print("[WARN] Pass-2 failed — falling back to direct enriched summary.")
                            for ep in enriched:
                                alerts.append(
                                    {
                                        "tier": ep["tier"],
                                        "topic_slug": ep["topic_slug"],
                                        "topic_en": ep["title"][:90],
                                        "headline_ru": ep["title"],
                                        "facts_ru": ep["full_text"][:360] or "Новая запись в первоисточнике.",
                                        "angle_ru": "Проверь первоисточник напрямую.",
                                        "visual_ru": "Скрин первоисточника / Quote Post",
                                        "source": ep["source"],
                                        "time_local": ep["time_local"],
                                        "url": ep["url"],
                                    }
                                )
            else:
                print("[WARN] Gemini unavailable — falling back to Tier-0 direct alerts only; deferring Tier 1/2.")
                for it in new_items:
                    if it["tier"] == 0:
                        fallback_sent_ids.add(it["id"])
                        alerts.append(
                            {
                                "tier": "RED",
                                "topic_slug": it["id"],
                                "topic_en": it["title"][:90],
                                "headline_ru": it["title"],
                                "facts_ru": it["summary"] or "Новая запись в критическом первоисточнике.",
                                "angle_ru": "Сработал прямой триггер Tier-0 (Gemini временно недоступна).",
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
                    fallback_sent_ids.add(it["id"])
                    alerts.append(
                        {
                            "tier": "HOT",
                            "topic_slug": it["id"],
                            "topic_en": it["title"][:90],
                            "headline_ru": it["title"],
                            "facts_ru": it["summary"] or "Новая запись в первоисточнике.",
                            "angle_ru": "Прямой алерт без AI-фильтра.",
                            "visual_ru": "Скрин первоисточника",
                            "source": it["source"],
                            "time_local": it["published_local"],
                            "url": it["link"],
                        }
                    )
    else:
        gemini_processed_ok = True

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

    # Build final updated state safely
    final_seen = dict(baseline_seen)
    if gemini_processed_ok:
        final_seen.update(fresh_id_map)
    else:
        # Preserve unprocessed Tier-1/2 items for the next cycle if Gemini had an outage
        for fid in fallback_sent_ids:
            if fid in fresh_id_map:
                final_seen[fid] = fresh_id_map[fid]

    updated_recent = list(recent_alerts)
    for a in alerts:
        updated_recent.append(
            {
                "topic": str(a.get("topic_slug", ""))[:80],
                "summary": str(a.get("topic_en", a.get("headline_ru", "")))[:120],
                "source": str(a.get("source", ""))[:50],
                "sent_utc": now_utc.isoformat(),
            }
        )

    state_changed = (
        (final_seen != seen)
        or (len(updated_recent) != len(recent_alerts))
        or (updated_reminded != reminded_events)
        or (updated_seen_titles != seen_titles)
    )
    if not dry_run:
        if state_changed:
            save_state(final_seen, updated_recent, updated_reminded, updated_seen_titles)
            print(
                f"[INFO] Saved state ({len(final_seen)} tracked IDs, "
                f"{len(updated_recent)} recent topics, {len(updated_seen_titles)} seen titles, "
                f"{len(updated_reminded)} reminded events)."
            )
        else:
            print(f"[INFO] State unchanged ({len(final_seen)} tracked IDs) — skipping disk write/commit.")
    else:
        print("[INFO] DRY_RUN=1 — state/seen.json was not modified.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
