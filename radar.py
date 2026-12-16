#!/usr/bin/env python3
"""
First-Source Gaming & Tech RSS Radar (v3.0)
Runs on GitHub Actions, polls 45 verified primary RSS/Atom + Bluesky AppView + Reddit feeds,
runs 2-pass Gemini Flash triage + full-article enrichment (with Jina Reader 403 fallback) +
Gemini Search Grounding fact-check gate for RED/Reddit picks, self-maintains events.json,
persists a 24h brief_pool and ETag/Last-Modified cache, and pushes text-only zero-spam
alerts with a persistent keyboard to Telegram.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import email.utils
import hashlib
import html
import json
import os
import re
import sys
import threading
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
MAX_BRIEF_POOL = 80
BRIEF_POOL_TTL_HOURS = 24
MAX_FEED_CACHE = 120
MAX_EVENTS = 25
EVENTS_EXPIRE_HOURS = 48
EVENTS_SYNC_INTERVAL_HOURS = 24
LATE_ECHO_HOURS = 3.5
LOOKBACK_HOURS = int(os.getenv("LOOKBACK_HOURS", "4"))
MAX_ITEMS_TO_LLM = 85
HTTP_TIMEOUT = 15
ARTICLE_TIMEOUT = 10
ARTICLE_MAX_BYTES = 350_000
JINA_TIMEOUT = 12
JINA_MAX_BYTES = 180_000
REDDIT_TIMEOUT = 10
REDDIT_MAX_PER_SUB = 8

USER_AGENT = "GamingRSSRadar/3.0 (contact@gaming-rss-radar.dev)"
REDDIT_USER_AGENT = "python:gaming-rss-radar:v3.0 (by /u/gaming_rss_radar)"
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

TELEGRAM_REPLY_KEYBOARD: dict[str, Any] = {
    "keyboard": [[{"text": "📋 Бриф (16ч)"}, {"text": "📅 Календарь"}]],
    "resize_keyboard": True,
    "is_persistent": True,
}

REDDIT_NOISE_FLAIRS = {
    "meme",
    "memes",
    "fan art",
    "fanart",
    "fan-art",
    "cosplay",
    "humor",
    "humour",
    "shitpost",
    "shitposting",
    "question",
    "questions",
    "screenshot",
    "screenshots",
    "screenshot/video",
    "photo mode",
    "fluff",
    "satire",
    "joke",
    "tech support",
    "support",
    "help",
    "build",
    "battlestation",
    "box pic",
    "setup",
    "art",
    "artwork",
    "collection",
}

REDDIT_PRIORITY_FLAIRS = {
    "leak",
    "leaks",
    "rumor",
    "rumour",
    "rumors",
    "rumours",
    "grain of salt",
    "news",
    "psa",
    "datamine",
    "data mine",
    "official",
    "official news",
    "breaking",
    "confirmed",
    "insider",
    "trailer",
    "announcement",
    "patch",
    "update",
    "info",
    "benchmark",
    "speculation",
}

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
    # Tier 0: Direct Bluesky Insiders & Instant Mirrors (AppView JSON API + RSS fallback)
    {
        "name": "Bluesky: Jason Schreier",
        "url": "https://bsky.app/profile/jasonschreier.bsky.social/rss",
        "bsky_handle": "jasonschreier.bsky.social",
        "tier": 0,
        "is_bluesky": True,
    },
    {
        "name": "Bluesky: Shinobi602",
        "url": "https://bsky.app/profile/shinobi602.bsky.social/rss",
        "bsky_handle": "shinobi602.bsky.social",
        "tier": 0,
        "is_bluesky": True,
    },
    {
        "name": "Bluesky: Gematsu",
        "url": "https://bsky.app/profile/gematsu.com/rss",
        "bsky_handle": "gematsu.com",
        "tier": 0,
        "is_bluesky": True,
    },
    {
        "name": "Bluesky: billbil-kun",
        "url": "https://bsky.app/profile/billbil-kun.bsky.social/rss",
        "bsky_handle": "billbil-kun.bsky.social",
        "tier": 0,
        "is_bluesky": True,
    },
    {
        "name": "Bluesky: Wario64",
        "url": "https://bsky.app/profile/wario64.bsky.social/rss",
        "bsky_handle": "wario64.bsky.social",
        "tier": 0,
        "is_bluesky": True,
        "filter_mode": "no_deals",
    },
    {
        "name": "Bluesky: Tom Warren",
        "url": "https://bsky.app/profile/tomwarren.co.uk/rss",
        "bsky_handle": "tomwarren.co.uk",
        "tier": 1,
        "is_bluesky": True,
    },
    {
        "name": "Bluesky: Stephen Totilo",
        "url": "https://bsky.app/profile/stephentotilo.bsky.social/rss",
        "bsky_handle": "stephentotilo.bsky.social",
        "tier": 1,
        "is_bluesky": True,
    },
    # Tier 1/2: Reddit Leaks & Velocity Radar (resilient cascade + Arctic Shift fallback)
    {
        "name": "Reddit: r/GamingLeaksAndRumours",
        "url": "https://www.reddit.com/r/GamingLeaksAndRumours/hot.rss",
        "subreddit": "GamingLeaksAndRumours",
        "tier": 1,
        "is_reddit": True,
    },
    {
        "name": "Reddit: r/GTA6",
        "url": "https://www.reddit.com/r/GTA6/hot.rss",
        "subreddit": "GTA6",
        "tier": 1,
        "is_reddit": True,
    },
    {
        "name": "Reddit: r/Games",
        "url": "https://www.reddit.com/r/Games/hot.rss",
        "subreddit": "Games",
        "tier": 1,
        "is_reddit": True,
    },
    {
        "name": "Reddit: r/PS5",
        "url": "https://www.reddit.com/r/PS5/hot.rss",
        "subreddit": "PS5",
        "tier": 1,
        "is_reddit": True,
    },
    {
        "name": "Reddit: r/pcmasterrace",
        "url": "https://www.reddit.com/r/pcmasterrace/hot.rss",
        "subreddit": "pcmasterrace",
        "tier": 2,
        "is_reddit": True,
    },
    {
        "name": "Reddit: r/nvidia",
        "url": "https://www.reddit.com/r/nvidia/hot.rss",
        "subreddit": "nvidia",
        "tier": 1,
        "is_reddit": True,
    },
    {
        "name": "Reddit: r/NintendoSwitch2",
        "url": "https://www.reddit.com/r/NintendoSwitch2/hot.rss",
        "subreddit": "NintendoSwitch2",
        "tier": 1,
        "is_reddit": True,
    },
    {
        "name": "Reddit: r/XboxSeriesX",
        "url": "https://www.reddit.com/r/XboxSeriesX/hot.rss",
        "subreddit": "XboxSeriesX",
        "tier": 2,
        "is_reddit": True,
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


def clean_jina_text(raw: str, max_chars: int = 3200) -> str:
    """Clean Jina Reader text/markdown output into dense factual article prose."""
    if not raw:
        return ""
    text = raw
    # Strip standard Jina preamble up to 'Markdown Content:' when present
    marker = "Markdown Content:"
    if marker in text[:800]:
        text = text.split(marker, 1)[1]
    # Remove markdown images and simplify markdown links [label](url) -> label
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
    lines: list[str] = []
    seen_lines: set[str] = set()
    for line in text.splitlines():
        clean = re.sub(r"^[#>*\-\s]+", "", line).strip()
        clean = re.sub(r"\s+", " ", clean)
        if len(clean) < 24:
            continue
        low = clean.lower()
        if any(
            low.startswith(prefix)
            for prefix in ("title:", "url source:", "published time:", "warning:")
        ):
            continue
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


def fetch_via_jina_reader(url: str) -> str:
    """403/Cloudflare bypass fallback via free Jina Reader (r.jina.ai)."""
    if not url or not url.startswith(("http://", "https://")):
        return ""
    jina_url = f"https://r.jina.ai/{url}"
    req = urllib.request.Request(
        jina_url,
        headers={
            "User-Agent": BROWSER_UA,
            "Accept": "text/plain",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=JINA_TIMEOUT) as resp:
            raw = resp.read(JINA_MAX_BYTES).decode("utf-8", errors="ignore")
        cleaned = clean_jina_text(raw, max_chars=3200)
        return cleaned if len(cleaned) >= 260 else ""
    except Exception as exc:
        print(f"[WARN] Jina Reader fallback failed ({url[:70]}): {exc}")
        return ""


def fetch_article_text(url: str) -> str:
    """Best-effort fetch of main article body for Pass-2 enrichment, with Jina 403 fallback."""
    if (
        not url
        or not url.startswith(("http://", "https://"))
        or "youtube.com" in url
        or "youtu.be" in url
        or "bsky.app" in url
        or "github.com/github/dmca" in url
        or "reddit.com" in url
        or "redd.it" in url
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
    extracted = ""
    try:
        with urllib.request.urlopen(req, timeout=ARTICLE_TIMEOUT) as resp:
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if ctype and "html" not in ctype and "text" not in ctype:
                return ""
            raw = resp.read(ARTICLE_MAX_BYTES).decode("utf-8", errors="ignore")
            parser = ArticleTextExtractor()
            parser.feed(raw)
            extracted = parser.get_text(max_chars=3200)
    except Exception:
        extracted = ""

    if len(extracted) >= 260:
        return extracted

    # Fallback to Jina Reader when direct fetch fails (403/Cloudflare) or yields <260 chars
    jina_text = fetch_via_jina_reader(url)
    return jina_text if len(jina_text) >= 260 else ""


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


def _prune_brief_pool(
    brief_pool: list[dict[str, Any]],
    now_utc: datetime,
) -> list[dict[str, Any]]:
    cutoff = now_utc - timedelta(hours=BRIEF_POOL_TTL_HOURS)
    fresh: list[dict[str, Any]] = []
    for rec in brief_pool:
        if not isinstance(rec, dict):
            continue
        dt = parse_dt(rec.get("published_utc"))
        if dt is None or dt >= cutoff:
            fresh.append(rec)
    fresh.sort(
        key=lambda r: (
            0 if r.get("is_alert") else 1,
            -(parse_dt(r.get("published_utc")) or now_utc).timestamp(),
        )
    )
    trimmed = fresh[:MAX_BRIEF_POOL]
    trimmed.sort(
        key=lambda r: (parse_dt(r.get("published_utc")) or now_utc).timestamp(),
        reverse=True,
    )
    return trimmed


def _sanitize_feed_cache(raw_cache: Any) -> dict[str, dict[str, str]]:
    if not isinstance(raw_cache, dict):
        return {}
    clean: dict[str, dict[str, str]] = {}
    for url, entry in raw_cache.items():
        if not isinstance(url, str) or not isinstance(entry, dict):
            continue
        etag = str(entry.get("etag", "")).strip()
        last_mod = str(entry.get("last_modified", "")).strip()
        if etag or last_mod:
            rec: dict[str, str] = {}
            if etag:
                rec["etag"] = etag[:200]
            if last_mod:
                rec["last_modified"] = last_mod[:120]
            clean[url] = rec
        if len(clean) >= MAX_FEED_CACHE:
            break
    return clean


def load_full_state() -> dict[str, Any]:
    empty: dict[str, Any] = {
        "seen": {},
        "recent_alerts": [],
        "reminded_events": {},
        "seen_titles": [],
        "brief_pool": [],
        "feed_cache": {},
        "last_events_sync_utc": "",
    }
    if not STATE_PATH.exists():
        return empty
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
        raw_pool = data.get("brief_pool", [])
        if not isinstance(raw_pool, list):
            raw_pool = []
        feed_cache = _sanitize_feed_cache(data.get("feed_cache", {}))
        last_events_sync_utc = str(data.get("last_events_sync_utc", "") or "").strip()

        now_utc = datetime.now(timezone.utc)
        cutoff = now_utc - timedelta(hours=RECENT_ALERT_TTL_HOURS)
        fresh_recent: list[dict[str, Any]] = []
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

        fresh_pool = _prune_brief_pool(raw_pool, now_utc)

        return {
            "seen": seen,
            "recent_alerts": fresh_recent[-MAX_RECENT_ALERTS:],
            "reminded_events": reminded,
            "seen_titles": fresh_titles[-MAX_SEEN_TITLES:],
            "brief_pool": fresh_pool,
            "feed_cache": feed_cache,
            "last_events_sync_utc": last_events_sync_utc,
        }
    except Exception as exc:
        print(f"[WARN] Failed to load state: {exc}")
        return empty


def load_state() -> tuple[dict[str, str], list[dict[str, str]], dict[str, str], list[dict[str, Any]]]:
    st = load_full_state()
    return st["seen"], st["recent_alerts"], st["reminded_events"], st["seen_titles"]


def save_state(
    seen: dict[str, str],
    recent_alerts: list[dict[str, Any]],
    reminded_events: dict[str, str] | None = None,
    seen_titles: list[dict[str, Any]] | None = None,
    brief_pool: list[dict[str, Any]] | None = None,
    feed_cache: dict[str, dict[str, str]] | None = None,
    last_events_sync_utc: str | None = None,
) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    seen_items = sorted(seen.items(), key=lambda kv: kv[1], reverse=True)[:MAX_SEEN_IDS]
    now_utc = datetime.now(timezone.utc)
    cutoff = now_utc - timedelta(hours=RECENT_ALERT_TTL_HOURS)
    pruned_recent: list[dict[str, Any]] = []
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

    pruned_pool = _prune_brief_pool(list(brief_pool or []), now_utc)
    clean_cache = _sanitize_feed_cache(feed_cache or {})

    payload = {
        "seen": dict(seen_items),
        "recent_alerts": pruned_recent,
        "reminded_events": dict(reminded_events or {}),
        "seen_titles": pruned_titles,
        "brief_pool": pruned_pool,
        "feed_cache": clean_cache,
        "last_events_sync_utc": str(last_events_sync_utc or "").strip(),
        "updated_utc": now_utc.isoformat(),
    }
    STATE_PATH.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _brief_item_signal_rank(rec: dict[str, Any]) -> tuple[int, float]:
    """Lower rank number = higher priority when trimming brief_pool to MAX_BRIEF_POOL."""
    if rec.get("is_alert"):
        tier = str(rec.get("tier", "HOT")).upper()
        tier_rank = {"RED": 0, "UPDATE": 1, "HOT": 2}.get(tier, 2)
        return (tier_rank, 1e9)
    tier_str = str(rec.get("tier", "T2")).upper()
    base = {"T0": 3, "T1": 4, "T2": 5}.get(tier_str, 5)
    eng = rec.get("engagement") if isinstance(rec.get("engagement"), dict) else {}
    eng_score = float(eng.get("velocity", 0) or 0) * 2.0 + float(eng.get("score", 0) or 0) * 0.2
    eng_score += float(eng.get("likes", 0) or 0) * 0.5 + float(eng.get("reposts", 0) or 0) * 1.5
    return (base, eng_score)


def update_brief_pool(
    existing_pool: list[dict[str, Any]],
    sent_alerts: list[dict[str, Any]],
    fresh_items: list[dict[str, Any]],
    now_utc: datetime,
    engagement_by_url: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """
    Maintain a rolling 24h brief_pool (max 80 entries) combining all sent alerts
    and top high-signal fresh RSS/Bluesky/Reddit items for instant on-demand briefs.
    """
    cutoff = now_utc - timedelta(hours=BRIEF_POOL_TTL_HOURS)
    eng_lookup = engagement_by_url or {}
    by_key: dict[str, dict[str, Any]] = {}

    def _norm_key(url: str, fallback_id: str) -> str:
        u = url.strip().lower().rstrip("/")
        return u if u else fallback_id.strip().lower()

    def _upsert(entry: dict[str, Any]) -> None:
        pub_dt = parse_dt(entry.get("published_utc"))
        if pub_dt is not None and pub_dt < cutoff:
            return
        key = _norm_key(str(entry.get("url", "")), str(entry.get("id", "")))
        if not key:
            return
        prev = by_key.get(key)
        if prev is None:
            by_key[key] = entry
        elif entry.get("is_alert") and not prev.get("is_alert"):
            by_key[key] = entry
        elif entry.get("is_alert") == prev.get("is_alert"):
            prev_dt = parse_dt(prev.get("published_utc")) or cutoff
            curr_dt = pub_dt or now_utc
            if curr_dt >= prev_dt:
                by_key[key] = entry

    for old in existing_pool:
        if isinstance(old, dict):
            _upsert(dict(old))

    # Add top fresh items first (sent alerts added after will upgrade any matching URL)
    for it in fresh_items:
        pub_dt = it.get("published_dt")
        if pub_dt is not None and pub_dt < cutoff:
            continue
        url = str(it.get("link", "")).strip()
        src = str(it.get("source", "")).strip()
        is_red = bool(it.get("is_reddit", False)) or src.startswith("Reddit:")
        item_id = str(it.get("id") or make_item_id(src, url, str(it.get("title", ""))))
        tier_num = it.get("tier", 2)
        eng = it.get("engagement") if isinstance(it.get("engagement"), dict) else {}
        entry = {
            "id": item_id,
            "title": str(it.get("title", "")).strip()[:180],
            "source": src[:60],
            "url": url,
            "summary": str(it.get("summary", "")).strip()[:420],
            "published_utc": (pub_dt or now_utc).isoformat(),
            "tier": f"T{tier_num}",
            "is_alert": False,
            "is_reddit": is_red,
            "engagement": dict(eng),
        }
        _upsert(entry)

    # Add all sent alerts (always prioritized over raw feed entries)
    for al in sent_alerts:
        url = str(al.get("url", "")).strip()
        src = str(al.get("source", "")).strip()
        is_red = bool(al.get("is_reddit", False)) or src.startswith("Reddit:")
        slug = str(al.get("topic_slug", "")).strip() or make_item_id(src, url, str(al.get("headline_ru", "")))
        eng = dict(eng_lookup.get(url, {})) if url in eng_lookup else {}
        entry = {
            "id": slug[:80],
            "title": str(al.get("headline_ru", al.get("topic_en", ""))).strip()[:180],
            "source": src[:60],
            "url": url,
            "summary": str(al.get("facts_ru", "")).strip()[:420],
            "published_utc": now_utc.isoformat(),
            "tier": str(al.get("tier", "HOT")).upper(),
            "is_alert": True,
            "is_reddit": is_red,
            "engagement": eng,
        }
        ver = str(al.get("verification_ru", "")).strip()
        if ver:
            entry["verification_ru"] = ver[:160]
        _upsert(entry)

    merged = list(by_key.values())
    # Keep top MAX_BRIEF_POOL by priority signal (all alerts first, then top raw items by tier + engagement + recency)
    merged.sort(
        key=lambda r: (
            _brief_item_signal_rank(r)[0],
            -_brief_item_signal_rank(r)[1],
            -(parse_dt(r.get("published_utc")) or now_utc).timestamp(),
        )
    )
    kept = merged[:MAX_BRIEF_POOL]
    kept.sort(
        key=lambda r: (parse_dt(r.get("published_utc")) or now_utc).timestamp(),
        reverse=True,
    )
    return kept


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


def save_events(events: list[dict[str, Any]], now_utc: datetime | None = None) -> None:
    EVENTS_PATH.parent.mkdir(parents=True, exist_ok=True)
    ts = (now_utc or datetime.now(timezone.utc)).isoformat()
    payload = {
        "events": events,
        "updated_utc": ts,
    }
    EVENTS_PATH.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def should_sync_events(
    last_events_sync_utc: str,
    now_utc: datetime,
    force: bool = False,
) -> bool:
    if force:
        return True
    last_dt = parse_dt(last_events_sync_utc)
    if last_dt is None:
        return True
    return (now_utc - last_dt) >= timedelta(hours=EVENTS_SYNC_INTERVAL_HOURS)


def _event_topic_tokens(ev: dict[str, Any]) -> set[str]:
    text = f"{ev.get('id', '')} {ev.get('title_ru', '')}".lower().replace("-", " ")
    raw = re.findall(r"[a-zа-яё0-9]+", text)
    stop = TOPIC_STOPWORDS | {
        "релиз", "выход", "старт", "запуск", "на", "в", "и", "по", "для", "от",
        "года", "год", "новый", "новая", "новые", "игры", "игра", "игр",
    }
    return {t for t in raw if t not in stop and (len(t) > 1 or t.isdigit())}


def _normalize_event_id(raw_id: str, title_ru: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (raw_id or "").lower()).strip("-")
    if len(slug) >= 4:
        return slug[:64]
    ascii_part = re.sub(r"[^a-z0-9]+", "-", (title_ru or "").lower()).strip("-")
    if len(ascii_part) >= 4:
        return ascii_part[:64]
    return "ev-" + hashlib.sha256((title_ru or raw_id).encode("utf-8")).hexdigest()[:12]


def prune_and_merge_events(
    existing_events: list[dict[str, Any]],
    candidate_events: list[dict[str, Any]],
    now_utc: datetime,
    max_events: int = MAX_EVENTS,
) -> list[dict[str, Any]]:
    """
    Prune events older than 48h past post_target_utc, validate candidate ISO UTC timestamps
    and schema (forcing remind_hours_before=5), dedup by id and topic similarity, and cap at max_events.
    """
    expire_cutoff = now_utc - timedelta(hours=EVENTS_EXPIRE_HOURS)
    future_horizon = now_utc + timedelta(days=75)
    cand_min_dt = now_utc - timedelta(hours=1)

    kept: list[tuple[datetime, dict[str, Any], set[str]]] = []
    seen_ids: set[str] = set()

    def _sanitize_event(ev: dict[str, Any], is_candidate: bool) -> tuple[datetime, dict[str, Any]] | None:
        if not isinstance(ev, dict):
            return None
        title_ru = str(ev.get("title_ru", "")).strip()
        if not title_ru:
            return None
        post_dt = parse_dt(ev.get("post_target_utc"))
        if post_dt is None:
            return None
        if post_dt < expire_cutoff:
            return None
        if is_candidate and (post_dt < cand_min_dt or post_dt > future_horizon):
            return None
        eid = _normalize_event_id(str(ev.get("id", "")), title_ru)
        url = str(ev.get("url", "")).strip()
        if url and not url.startswith(("http://", "https://")):
            url = ""
        clean_ev = {
            "id": eid,
            "title_ru": title_ru[:180],
            "post_target_utc": post_dt.astimezone(timezone.utc).isoformat(),
            "remind_hours_before": 5,
            "angle_ru": str(ev.get("angle_ru", "")).strip()[:400] or "Ключевое игровое/тех-событие дня — подготовь оперативный пост.",
            "visual_ru": str(ev.get("visual_ru", "")).strip()[:220] or "Официальный арт, скрин анонса или Quote Post",
            "url": url,
        }
        return post_dt, clean_ev

    for ev in existing_events:
        res = _sanitize_event(ev, is_candidate=False)
        if res is None:
            continue
        post_dt, clean_ev = res
        if clean_ev["id"] in seen_ids:
            continue
        seen_ids.add(clean_ev["id"])
        kept.append((post_dt, clean_ev, _event_topic_tokens(clean_ev)))

    for cand in candidate_events:
        res = _sanitize_event(cand, is_candidate=True)
        if res is None:
            continue
        post_dt, clean_ev = res
        if clean_ev["id"] in seen_ids:
            continue
        cand_toks = _event_topic_tokens(clean_ev)
        is_topic_dup = False
        for ex_dt, _, ex_toks in kept:
            if abs((post_dt - ex_dt).total_seconds()) <= 7 * 86400 and topics_match(cand_toks, ex_toks):
                is_topic_dup = True
                break
        if is_topic_dup:
            continue
        seen_ids.add(clean_ev["id"])
        kept.append((post_dt, clean_ev, cand_toks))

    kept.sort(key=lambda tup: tup[0])
    return [ev for _, ev, _ in kept[:max_events]]


def get_upcoming_events_within(
    events: list[dict[str, Any]],
    now_utc: datetime,
    hours: float = 48.0,
) -> list[tuple[dict[str, Any], datetime]]:
    upcoming: list[tuple[dict[str, Any], datetime]] = []
    min_dt = now_utc - timedelta(hours=1)
    max_dt = now_utc + timedelta(hours=hours)
    for ev in events:
        if not isinstance(ev, dict):
            continue
        post_dt = parse_dt(ev.get("post_target_utc"))
        if post_dt is None:
            continue
        if min_dt <= post_dt <= max_dt:
            upcoming.append((ev, post_dt))
    upcoming.sort(key=lambda pair: pair[1])
    return upcoming


def format_countdown_ru(target_dt: datetime, now_utc: datetime) -> str:
    rem_sec = int((target_dt - now_utc).total_seconds())
    if rem_sec <= 0:
        return "прямо сейчас!"
    days, rem = divmod(rem_sec, 86400)
    hrs, rem_m = divmod(rem // 60, 60)
    if days > 0:
        return f"через {days} д {hrs} ч"
    if hrs > 0:
        return f"через {hrs} ч {rem_m:02d} мин"
    return f"через {rem_m} мин"


def _safe_http_url(raw: Any) -> str:
    url = str(raw or "").strip()
    return url if url.startswith(("http://", "https://")) else ""


def format_calendar_message(
    events: list[dict[str, Any]],
    now_utc: datetime,
    max_events: int = 12,
) -> str:
    now_local = now_utc.astimezone(LOCAL_OFFSET)
    now_x = now_utc.astimezone(SCHEDULER_OFFSET)
    header = (
        f"📅 <b>Календарь игровых и тех-событий</b>\n"
        f"🕒 {now_local.strftime('%d.%m.%Y %H:%M')} (UTC+2) · {now_x.strftime('%I:%M %p').lstrip('0')} X\n"
    )
    upcoming: list[tuple[dict[str, Any], datetime]] = []
    min_dt = now_utc - timedelta(hours=1)
    for ev in events:
        if not isinstance(ev, dict):
            continue
        post_dt = parse_dt(ev.get("post_target_utc"))
        if post_dt is not None and post_dt >= min_dt:
            upcoming.append((ev, post_dt))
    upcoming.sort(key=lambda pair: pair[1])

    if not upcoming:
        return (header + "\nПока нет запланированных ближайших событий в <code>events.json</code>.").strip()

    lines = [header]
    for idx, (ev, post_dt) in enumerate(upcoming[:max_events], 1):
        post_local = post_dt.astimezone(LOCAL_OFFSET)
        post_x = post_dt.astimezone(SCHEDULER_OFFSET)
        countdown = format_countdown_ru(post_dt, now_utc)
        title = html.escape(str(ev.get("title_ru", "")).strip())
        angle = html.escape(str(ev.get("angle_ru", "")).strip())
        url = _safe_http_url(ev.get("url"))
        link_str = f' · <a href="{html.escape(url, quote=True)}">Источник</a>' if url else ""
        block = (
            f"\n<b>{idx}. {title}</b>\n"
            f"🕒 {post_local.strftime('%d.%m.%Y %H:%M')} (UTC+2) · "
            f"<b>{post_x.strftime('%I:%M %p').lstrip('0')} X</b> ({countdown}){link_str}\n"
            f"💡 {angle}"
        )
        if sum(len(x) for x in lines) + len(block) + 4 > 3850:
            break
        lines.append(block)
    return "\n".join(lines).strip()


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
        url = _safe_http_url(ev.get("url"))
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

def _cache_get_headers(
    url: str,
    feed_cache: dict[str, dict[str, str]] | None,
    cache_lock: threading.Lock | None,
) -> dict[str, str]:
    if feed_cache is None:
        return {}
    if cache_lock is not None:
        with cache_lock:
            entry = dict(feed_cache.get(url, {}))
    else:
        entry = dict(feed_cache.get(url, {}))
    hdrs: dict[str, str] = {}
    if entry.get("etag"):
        hdrs["If-None-Match"] = entry["etag"]
    if entry.get("last_modified"):
        hdrs["If-Modified-Since"] = entry["last_modified"]
    return hdrs


def _cache_store_headers(
    url: str,
    resp_headers: Any,
    feed_cache: dict[str, dict[str, str]] | None,
    cache_lock: threading.Lock | None,
) -> None:
    if feed_cache is None or resp_headers is None:
        return
    etag = (resp_headers.get("ETag") or "").strip()
    last_mod = (resp_headers.get("Last-Modified") or "").strip()
    if not etag and not last_mod:
        return
    rec: dict[str, str] = {}
    if etag:
        rec["etag"] = etag[:200]
    if last_mod:
        rec["last_modified"] = last_mod[:120]
    if cache_lock is not None:
        with cache_lock:
            feed_cache[url] = rec
    else:
        feed_cache[url] = rec


# ---- Bluesky AppView JSON API (+ RSS Fallback) ----

def extract_bluesky_handle(feed: dict[str, Any]) -> str:
    handle = str(feed.get("bsky_handle", "")).strip()
    if handle:
        return handle
    m = re.search(r"bsky\.app/profile/([^/]+)", str(feed.get("url", "")))
    return m.group(1).strip() if m else ""


def extract_bluesky_embed_context(embed: dict[str, Any] | None) -> tuple[str, str]:
    """
    Extract quoted post text (record / recordWithMedia) and external link card context
    from a Bluesky AppView embed object. Text-only (ignores images).
    Returns (extra_context_text, external_url).
    """
    if not isinstance(embed, dict):
        return "", ""

    parts: list[str] = []
    external_url = ""

    def _extract_view_record(rec_obj: Any) -> None:
        if not isinstance(rec_obj, dict):
            return
        # recordWithMedia wraps another embed.record layer: embed.record.record
        inner = rec_obj.get("record")
        if isinstance(inner, dict) and ("value" in inner or "author" in inner or "$type" in inner):
            _extract_view_record(inner)
            return
        val = rec_obj.get("value") if isinstance(rec_obj.get("value"), dict) else rec_obj
        q_text = str(val.get("text", "")).strip() if isinstance(val, dict) else ""
        author = rec_obj.get("author") if isinstance(rec_obj.get("author"), dict) else {}
        q_handle = str(author.get("handle") or author.get("displayName") or "").strip()
        if q_text:
            prefix = f"[Quoted @{q_handle}]: " if q_handle else "[Quoted post]: "
            parts.append(prefix + q_text)

    def _extract_external(ext_obj: Any) -> None:
        nonlocal external_url
        if not isinstance(ext_obj, dict):
            return
        uri = str(ext_obj.get("uri", "")).strip()
        etitle = str(ext_obj.get("title", "")).strip()
        edesc = str(ext_obj.get("description", "")).strip()
        if uri and not external_url:
            external_url = uri
        card_bits = [b for b in (etitle, edesc, uri) if b]
        if card_bits:
            parts.append("[Link]: " + " — ".join(card_bits[:2]) + (f" ({uri})" if uri else ""))

    if "record" in embed:
        _extract_view_record(embed.get("record"))
    if "external" in embed:
        _extract_external(embed.get("external"))
    media = embed.get("media")
    if isinstance(media, dict) and "external" in media:
        _extract_external(media.get("external"))

    return "\n".join(parts).strip(), external_url


def parse_bluesky_appview_feed(
    data: dict[str, Any],
    feed_name: str,
    tier: int,
    filter_mode: str | None = None,
) -> list[dict[str, Any]]:
    """Parse app.bsky.feed.getAuthorFeed JSON response into normalized radar entries."""
    feed_items = data.get("feed")
    if not isinstance(feed_items, list):
        return []

    entries: list[dict[str, Any]] = []
    for raw_item in feed_items:
        if not isinstance(raw_item, dict):
            continue
        post = raw_item.get("post")
        if not isinstance(post, dict):
            continue
        record = post.get("record")
        if not isinstance(record, dict):
            continue

        author = post.get("author") if isinstance(post.get("author"), dict) else {}
        author_handle = str(author.get("handle", "")).strip()
        uri = str(post.get("uri", "")).strip()
        rkey = uri.rsplit("/", 1)[-1] if "/" in uri else ""
        link = f"https://bsky.app/profile/{author_handle}/post/{rkey}" if (author_handle and rkey) else ""

        main_text = str(record.get("text", "")).strip()
        embed_text, ext_url = extract_bluesky_embed_context(post.get("embed"))
        if not embed_text and isinstance(record.get("embed"), dict):
            embed_text, ext_url = extract_bluesky_embed_context(record.get("embed"))

        likes = int(post.get("likeCount") or 0)
        reposts = int(post.get("repostCount") or 0)
        replies = int(post.get("replyCount") or 0)

        reason = raw_item.get("reason")
        is_repost = isinstance(reason, dict) and "repost" in str(reason.get("$type", "")).lower()

        body_sections = [s for s in (main_text, embed_text) if s]
        if not body_sections:
            continue
        combined_text = "\n".join(body_sections).strip()

        first_line = (main_text or embed_text).splitlines()[0].strip()
        if is_repost and author_handle:
            title = f"[Repost @{author_handle}] {first_line}"[:140]
        else:
            title = first_line[:140]

        eng_line = f"[Bluesky engagement: {likes} likes, {reposts} reposts, {replies} replies]"
        summary_text = f"{combined_text}\n{eng_line}".strip()
        full_text = f"{combined_text}\n{eng_line}".strip()

        pub_raw = str(record.get("createdAt") or post.get("indexedAt") or "").strip()

        haystack = f"{title} {combined_text} {link} {ext_url}".lower()
        if filter_mode == "no_deals" and is_retail_deal_spam(haystack):
            continue

        entry: dict[str, Any] = {
            "source": feed_name,
            "tier": tier,
            "title": title,
            "link": link,
            "summary": summary_text[:650],
            "full_text": full_text[:3400],
            "published_dt": parse_dt(pub_raw),
            "is_bluesky": True,
            "is_reddit": False,
            "engagement": {
                "likes": likes,
                "reposts": reposts,
                "replies": replies,
            },
        }
        if ext_url:
            entry["external_url"] = ext_url
        entries.append(entry)

    return entries


def fetch_bluesky_feed(
    feed: dict[str, Any],
    feed_cache: dict[str, dict[str, str]] | None = None,
    cache_lock: threading.Lock | None = None,
) -> list[dict[str, Any]]:
    """Fetch Bluesky feed via public AppView JSON API with automatic RSS fallback."""
    handle = extract_bluesky_handle(feed)
    name = feed["name"]
    tier = feed.get("tier", 1)
    filter_mode = feed.get("filter_mode")

    if handle:
        api_url = (
            "https://public.api.bsky.app/xrpc/app.bsky.feed.getAuthorFeed?"
            + urllib.parse.urlencode({"actor": handle, "limit": 15, "filter": "posts_no_replies"})
        )
        req = urllib.request.Request(
            api_url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="ignore"))
            if isinstance(data, dict) and isinstance(data.get("feed"), list):
                return parse_bluesky_appview_feed(data, name, tier, filter_mode)
        except Exception as exc:
            print(f"[WARN] Bluesky AppView failed ({name}), falling back to RSS: {exc}")

    return fetch_xml_feed(feed, feed_cache=feed_cache, cache_lock=cache_lock)


# ---- Reddit Leaks & Velocity Radar (Resilient Cascade + Arctic Shift) ----

def _flair_segments(text: str) -> list[str]:
    cleaned = re.sub(r"[^\w\s/\-|,]+", " ", (text or "").lower())
    segs: list[str] = []
    for part in re.split(r"[/|,\-]+", cleaned):
        p = re.sub(r"\s+", " ", part).strip()
        if p:
            segs.append(p)
    full = re.sub(r"\s+", " ", cleaned).strip()
    if full and full not in segs:
        segs.append(full)
    return segs


def is_reddit_noise_post(title: str, flair: str = "") -> bool:
    """Filter out low-effort memes, fan art, cosplay, humor, shitposts, questions, screenshots."""
    for seg in _flair_segments(flair):
        if seg in REDDIT_NOISE_FLAIRS:
            return True
    for tag in re.findall(r"\[([^\]]{2,32})\]", (title or "").lower()):
        for seg in _flair_segments(tag):
            if seg in REDDIT_NOISE_FLAIRS:
                return True
    return False


def has_reddit_priority_flair(title: str, flair: str = "") -> bool:
    """Return True if flair or bracketed tag marks Leak/Rumor/Grain of Salt/News/PSA/Datamine/Official."""
    for seg in _flair_segments(flair):
        if seg in REDDIT_PRIORITY_FLAIRS:
            return True
    for tag in re.findall(r"\[([^\]]{2,32})\]", (title or "").lower()):
        for seg in _flair_segments(tag):
            if seg in REDDIT_PRIORITY_FLAIRS:
                return True
    return False


def compute_reddit_velocity(
    score: int,
    published_dt: datetime | None,
    now_utc: datetime,
) -> float:
    """Compute upvotes-per-hour velocity (clamped to min 15-min age to avoid division spikes)."""
    if published_dt is None:
        return round(float(max(score, 0)), 1)
    age_hours = max((now_utc - published_dt).total_seconds() / 3600.0, 0.25)
    return round(max(score, 0) / age_hours, 1)


def parse_reddit_json_posts(
    posts: list[dict[str, Any]],
    subreddit: str,
    tier: int,
    now_utc: datetime | None = None,
    is_arctic_shift: bool = False,
) -> list[dict[str, Any]]:
    """Normalize, filter, and velocity-rank Reddit posts from old.reddit JSON or Arctic Shift API."""
    now = now_utc or datetime.now(timezone.utc)
    source_name = f"Reddit: r/{subreddit}"
    sub_low = subreddit.lower()
    is_leak_sub = sub_low in ("gamingleaksandrumours", "gta6")

    ranked: list[tuple[int, float, int, float, dict[str, Any]]] = []
    for raw in posts:
        if not isinstance(raw, dict):
            continue
        p = raw.get("data") if isinstance(raw.get("data"), dict) else raw
        if not isinstance(p, dict):
            continue
        if p.get("stickied") or p.get("removed_by_category"):
            continue

        title = strip_tags(str(p.get("title", "")).strip())
        if not title:
            continue
        selftext = str(p.get("selftext", "") or "").strip()
        if selftext.lower() in ("[removed]", "[deleted]"):
            continue

        flair = str(p.get("link_flair_text") or "").strip()
        if is_reddit_noise_post(title, flair):
            continue

        created_raw = p.get("created_utc")
        pub_dt: datetime | None = None
        if isinstance(created_raw, (int, float)) and created_raw > 0:
            pub_dt = datetime.fromtimestamp(float(created_raw), tz=timezone.utc)
        elif isinstance(created_raw, str):
            pub_dt = parse_dt(created_raw)

        score = int(p.get("score") or 0)
        num_comments = int(p.get("num_comments") or 0)
        velocity = compute_reddit_velocity(score, pub_dt, now)
        priority_flair = has_reddit_priority_flair(title, flair)

        age_hours = (now - pub_dt).total_seconds() / 3600.0 if pub_dt else 1.0
        cold_arctic_fresh = is_arctic_shift and score <= 2 and num_comments == 0 and age_hours <= 1.5

        passes_signal = (
            priority_flair
            or velocity >= 20.0
            or score >= 60
            or num_comments >= 25
            or (is_leak_sub and (score >= 10 or num_comments >= 6))
            or (cold_arctic_fresh and is_leak_sub)
        )
        if not passes_signal:
            continue

        permalink = str(p.get("permalink") or "").strip()
        if permalink and permalink.startswith("/"):
            reddit_link = f"https://www.reddit.com{permalink}"
        elif permalink.startswith(("http://", "https://")):
            reddit_link = permalink
        else:
            pid = str(p.get("id", "")).strip()
            reddit_link = f"https://www.reddit.com/r/{subreddit}/comments/{pid}/" if pid else ""

        ext_url = str(p.get("url") or "").strip()
        is_self = bool(p.get("is_self", False))
        if is_self or not ext_url.startswith(("http://", "https://")) or "reddit.com" in ext_url or "redd.it" in ext_url:
            ext_url = ""

        meta_bits: list[str] = []
        if flair:
            meta_bits.append(f"Flair: {flair}")
        meta_bits.append(f"{score} upvotes, {num_comments} comments, {velocity}/hr")
        meta_prefix = "[" + " | ".join(meta_bits) + "]"

        body_clean = clean_rss_text(selftext) if selftext else ""
        if ext_url:
            body_clean = (f"External link: {ext_url}\n{body_clean}").strip()
        full_body = f"{meta_prefix}\n{body_clean}".strip() if body_clean else meta_prefix

        entry: dict[str, Any] = {
            "source": source_name,
            "tier": tier,
            "title": title[:180],
            "link": reddit_link,
            "summary": full_body[:650],
            "full_text": full_body[:3400],
            "published_dt": pub_dt,
            "is_reddit": True,
            "flair": flair,
            "engagement": {
                "score": score,
                "comments": num_comments,
                "velocity": velocity,
            },
        }
        if ext_url:
            entry["external_url"] = ext_url

        pub_ts = pub_dt.timestamp() if pub_dt else now.timestamp()
        ranked.append((0 if priority_flair else 1, -velocity, -score, -pub_ts, entry))

    ranked.sort(key=lambda tup: (tup[0], tup[1], tup[2], tup[3]))
    return [tup[4] for tup in ranked[:REDDIT_MAX_PER_SUB]]


def parse_reddit_rss_entries(
    xml_bytes: bytes,
    subreddit: str,
    tier: int,
) -> list[dict[str, Any]]:
    """Parse Reddit Atom/RSS XML bytes with anti-noise flair filtering."""
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        return []

    source_name = f"Reddit: r/{subreddit}"
    ranked: list[tuple[int, float, dict[str, Any]]] = []
    seen_links: set[str] = set()

    for entry in root:
        if local_tag(entry.tag) != "entry":
            continue
        title = ""
        link = ""
        content_raw = ""
        pub_raw = ""
        flair = ""
        for child in entry:
            ctag = local_tag(child.tag)
            if ctag == "title":
                title = strip_tags("".join(child.itertext()))
            elif ctag == "link":
                href = child.attrib.get("href", "")
                if href and not link:
                    link = href
            elif ctag in ("content", "summary") and not content_raw:
                content_raw = "".join(child.itertext())
            elif ctag in ("published", "updated"):
                if ctag == "published" or not pub_raw:
                    pub_raw = (child.text or "").strip()
            elif ctag == "category":
                label = (child.attrib.get("label") or child.attrib.get("term") or "").strip()
                if label and label.lower() != subreddit.lower() and not flair:
                    flair = label

        if not title or link in seen_links:
            continue
        if is_reddit_noise_post(title, flair):
            continue
        seen_links.add(link)

        clean_body = clean_rss_text(content_raw)
        clean_body = re.sub(r"\s*submitted by\s+/u/\S+\s*\[link\]\s*\[comments\]", "", clean_body, flags=re.IGNORECASE).strip()
        prefix = f"[Flair: {flair}] " if flair else ""
        full_body = f"{prefix}{clean_body}".strip()
        pub_dt = parse_dt(pub_raw)
        priority_flair = has_reddit_priority_flair(title, flair)

        item = {
            "source": source_name,
            "tier": tier,
            "title": title[:180],
            "link": link,
            "summary": full_body[:650],
            "full_text": full_body[:3400],
            "published_dt": pub_dt,
            "is_reddit": True,
            "flair": flair,
            "engagement": {},
        }
        pub_ts = pub_dt.timestamp() if pub_dt else 0.0
        ranked.append((0 if priority_flair else 1, -pub_ts, item))

    ranked.sort(key=lambda tup: (tup[0], tup[1]))
    return [tup[2] for tup in ranked[:REDDIT_MAX_PER_SUB]]


def _fetch_reddit_old_json(subreddit: str, tier: int, now_utc: datetime) -> list[dict[str, Any]] | None:
    url = f"https://old.reddit.com/r/{subreddit}/hot.json?limit=25&raw_json=1"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": REDDIT_USER_AGENT,
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=REDDIT_TIMEOUT) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
        children = data.get("data", {}).get("children")
        if isinstance(children, list):
            return parse_reddit_json_posts(children, subreddit, tier, now_utc=now_utc, is_arctic_shift=False)
    except Exception:
        return None
    return None


def _fetch_reddit_rss(
    subreddit: str,
    tier: int,
    feed_cache: dict[str, dict[str, str]] | None = None,
    cache_lock: threading.Lock | None = None,
) -> tuple[list[dict[str, Any]] | None, bool]:
    """Try Reddit hot.rss and new.rss. Returns (entries_or_None, all_not_modified)."""
    rss_urls = (
        f"https://www.reddit.com/r/{subreddit}/hot.rss",
        f"https://www.reddit.com/r/{subreddit}/new.rss",
    )
    combined: list[dict[str, Any]] = []
    seen_links: set[str] = set()
    any_ok = False
    not_modified_count = 0

    for rss_url in rss_urls:
        hdrs = {
            "User-Agent": REDDIT_USER_AGENT,
            "Accept": "application/atom+xml, application/rss+xml, application/xml;q=0.9, */*;q=0.8",
        }
        hdrs.update(_cache_get_headers(rss_url, feed_cache, cache_lock))
        req = urllib.request.Request(rss_url, headers=hdrs)
        try:
            with urllib.request.urlopen(req, timeout=REDDIT_TIMEOUT) as resp:
                _cache_store_headers(rss_url, resp.headers, feed_cache, cache_lock)
                raw_bytes = resp.read()
            any_ok = True
            for it in parse_reddit_rss_entries(raw_bytes, subreddit, tier):
                if it["link"] not in seen_links:
                    seen_links.add(it["link"])
                    combined.append(it)
        except urllib.error.HTTPError as exc:
            if exc.code == 304:
                not_modified_count += 1
                continue
            # Fail fast on 403/429 so we move cleanly to Arctic Shift fallback
            if exc.code in (403, 429):
                break
        except Exception:
            continue

    if not any_ok and not_modified_count > 0:
        return [], True
    if any_ok:
        return combined[:REDDIT_MAX_PER_SUB], False
    return None, False


_ARCTIC_SHIFT_SEM = threading.Semaphore(1)


def _fetch_reddit_arctic_shift(subreddit: str, tier: int, now_utc: datetime) -> list[dict[str, Any]] | None:
    window_hours_list = (48, 12)
    for attempt, win_hours in enumerate(window_hours_list):
        after_ts = int(now_utc.timestamp()) - win_hours * 3600
        url = (
            "https://arctic-shift.photon-reddit.com/api/posts/search?"
            + urllib.parse.urlencode(
                {"subreddit": subreddit, "limit": 25, "sort": "desc", "after": after_ts}
            )
        )
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": REDDIT_USER_AGENT,
                "Accept": "application/json",
            },
        )
        try:
            with _ARCTIC_SHIFT_SEM:
                with urllib.request.urlopen(req, timeout=REDDIT_TIMEOUT) as resp:
                    payload = json.loads(resp.read().decode("utf-8", errors="ignore"))
                time.sleep(0.2)
            posts = payload.get("data") if isinstance(payload, dict) else payload
            if isinstance(posts, list):
                return parse_reddit_json_posts(posts, subreddit, tier, now_utc=now_utc, is_arctic_shift=True)
            return None
        except urllib.error.HTTPError as exc:
            if exc.code in (422, 429, 500, 502, 503, 504) and attempt == 0:
                time.sleep(1.5)
                continue
            print(f"[WARN] Reddit Arctic Shift fallback failed (r/{subreddit}): {exc}")
            return None
        except Exception as exc:
            if attempt == 0:
                time.sleep(1.0)
                continue
            print(f"[WARN] Reddit Arctic Shift fallback failed (r/{subreddit}): {exc}")
            return None
    return None


def fetch_reddit_feed(
    feed: dict[str, Any],
    feed_cache: dict[str, dict[str, str]] | None = None,
    cache_lock: threading.Lock | None = None,
) -> list[dict[str, Any]]:
    """
    Resilient 3-stage Reddit fetch cascade:
      1. old.reddit.com/r/<sub>/hot.json (rich score/comments/flair)
      2. www.reddit.com/r/<sub>/hot.rss + /new.rss (with ETag/304 cache)
      3. Arctic Shift free public API (datacenter-IP-proof fallback)
    """
    subreddit = str(feed.get("subreddit", "")).strip()
    if not subreddit:
        m = re.search(r"/r/([^/]+)", str(feed.get("url", "")))
        subreddit = m.group(1) if m else ""
    if not subreddit:
        return []

    tier = feed.get("tier", 1)
    now_utc = datetime.now(timezone.utc)

    # Stage 1: old.reddit.com JSON (best signal: live score + velocity + flair)
    old_items = _fetch_reddit_old_json(subreddit, tier, now_utc)
    if old_items is not None:
        return old_items

    # Stage 2: www.reddit.com RSS (/hot.rss + /new.rss)
    rss_items, not_modified = _fetch_reddit_rss(subreddit, tier, feed_cache=feed_cache, cache_lock=cache_lock)
    if not_modified:
        return []
    if rss_items is not None:
        return rss_items

    # Stage 3: Free public Arctic Shift API fallback
    arctic_items = _fetch_reddit_arctic_shift(subreddit, tier, now_utc)
    if arctic_items is not None:
        return arctic_items

    print(f"[WARN] All Reddit cascade stages failed (r/{subreddit}).")
    return []


# ---- Standard XML (RSS/Atom) Feed Fetcher with Conditional ETag/Last-Modified Cache ----

def fetch_xml_feed(
    feed: dict[str, Any],
    feed_cache: dict[str, dict[str, str]] | None = None,
    cache_lock: threading.Lock | None = None,
) -> list[dict[str, Any]]:
    url = feed["url"]
    name = feed["name"]
    tier = feed.get("tier", 2)
    filter_mode = feed.get("filter_mode")
    is_youtube = bool(feed.get("is_youtube", False))
    is_bluesky = bool(feed.get("is_bluesky", False))

    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/atom+xml, application/rss+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
    }
    headers.update(_cache_get_headers(url, feed_cache, cache_lock))

    req = urllib.request.Request(url, headers=headers)
    raw_bytes = b""
    last_err: Exception | None = None
    for attempt in range(2):
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
                _cache_store_headers(url, resp.headers, feed_cache, cache_lock)
                raw_bytes = resp.read()
            last_err = None
            break
        except urllib.error.HTTPError as exc:
            if exc.code == 304:
                return []
            last_err = exc
            if attempt == 0 and exc.code >= 500:
                time.sleep(0.8)
            else:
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
                        "is_reddit": False,
                        "engagement": {},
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
                        "is_bluesky": is_bluesky,
                        "is_reddit": False,
                        "engagement": {},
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


def fetch_single_feed(
    feed: dict[str, Any],
    feed_cache: dict[str, dict[str, str]] | None = None,
    cache_lock: threading.Lock | None = None,
) -> list[dict[str, Any]]:
    if feed.get("is_reddit"):
        return fetch_reddit_feed(feed, feed_cache=feed_cache, cache_lock=cache_lock)
    if feed.get("is_bluesky"):
        return fetch_bluesky_feed(feed, feed_cache=feed_cache, cache_lock=cache_lock)
    return fetch_xml_feed(feed, feed_cache=feed_cache, cache_lock=cache_lock)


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
    feed_cache: dict[str, dict[str, str]] | None = None,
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
    cache_lock = threading.Lock()

    def _fetch_one(feed: dict[str, Any]) -> list[dict[str, Any]]:
        return fetch_single_feed(feed, feed_cache=feed_cache, cache_lock=cache_lock)

    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(_fetch_one, FEEDS))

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


# ----------------------------- Gemini Two-Pass + Grounding Pipeline -----------------------------

def extract_json_object(text: str) -> dict[str, Any] | None:
    """Robustly extract the first valid JSON object dict from raw or prose-wrapped LLM output."""
    if not text:
        return None
    cleaned = text.strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass

    # Fallback: scan for embedded fenced JSON blocks or balanced {...} objects
    decoder = json.JSONDecoder()
    for idx, ch in enumerate(text):
        if ch != "{":
            continue
        try:
            obj, _ = decoder.raw_decode(text, idx)
            if isinstance(obj, dict):
                return obj
        except Exception:
            continue
    return None


def _extract_gemini_response_text(raw: dict[str, Any]) -> str:
    candidates = raw.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        return ""
    content = candidates[0].get("content", {})
    parts = content.get("parts") if isinstance(content, dict) else None
    if not isinstance(parts, list):
        return ""
    chunks = [str(p.get("text", "")) for p in parts if isinstance(p, dict) and p.get("text")]
    return "\n".join(chunks).strip()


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
                text = _extract_gemini_response_text(raw)
                parsed = extract_json_object(text)
                if isinstance(parsed, dict):
                    print(f"[INFO] {label} via '{model}' succeeded.")
                    return parsed, model
            except urllib.error.HTTPError as exc:
                err_body = exc.read().decode("utf-8", errors="ignore")[:220].replace("\n", " ")
                print(f"[WARN] {label} '{model}' HTTP {exc.code}: {err_body}")
                if exc.code == 400 and "api key" in err_body.lower():
                    return None, None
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


GOOGLE_NEWS_TIMEOUT = 10


def fetch_google_news_rss(query: str, max_items: int = 8) -> list[dict[str, str]]:
    """
    100% free, zero-quota live web news search via Google News RSS (stdlib only).
    Returns normalized list of {title, source, source_url, published_utc, link}.
    """
    clean_q = re.sub(r"\s+", " ", (query or "")).strip()
    if not clean_q:
        return []
    url = (
        "https://news.google.com/rss/search?"
        + urllib.parse.urlencode({"q": clean_q, "hl": "en-US", "gl": "US", "ceid": "US:en"})
    )
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/rss+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=GOOGLE_NEWS_TIMEOUT) as resp:
            raw_bytes = resp.read(250_000)
        root = ET.fromstring(raw_bytes)
    except Exception as exc:
        print(f"[WARN] Google News RSS search failed ({clean_q[:50]}): {exc}")
        return []

    results: list[dict[str, str]] = []
    seen_titles: set[str] = set()
    channel = root.find("channel")
    nodes = channel if channel is not None else root
    for item in nodes:
        if local_tag(item.tag) != "item":
            continue
        title = ""
        link = ""
        pub_raw = ""
        source_name = ""
        source_url = ""
        for child in item:
            ctag = local_tag(child.tag)
            if ctag == "title":
                title = strip_tags("".join(child.itertext()))
            elif ctag == "link" and not link:
                link = (child.text or "").strip()
            elif ctag in ("pubDate", "date", "published") and not pub_raw:
                pub_raw = (child.text or "").strip()
            elif ctag == "source":
                source_name = strip_tags("".join(child.itertext()))
                source_url = (child.attrib.get("url") or "").strip()
        if not title:
            continue
        norm_t = title.lower()
        if norm_t in seen_titles:
            continue
        seen_titles.add(norm_t)
        pub_dt = parse_dt(pub_raw)
        results.append(
            {
                "title": title[:180],
                "source": source_name[:60],
                "source_url": _safe_http_url(source_url),
                "published_utc": pub_dt.isoformat() if pub_dt else "",
                "link": _safe_http_url(link),
            }
        )
        if len(results) >= max_items:
            break
    return results


def build_fact_check_search_query(title: str) -> str:
    """Build a crisp Google News search query from a pick headline."""
    cleaned = re.sub(r"https?://\S+", " ", title or "")
    cleaned = re.sub(r"\[[^\]]{1,32}\]", " ", cleaned)
    cleaned = re.sub(r"[^\w\s:'\-]", " ", cleaned)
    words = [w for w in cleaned.split() if len(w) > 1 or w.isdigit()]
    return " ".join(words[:11]).strip()


def call_gemini_grounded_json(
    api_key: str,
    prompt: str,
    label: str = "Gemini Grounded",
    preferred_model: str | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """
    Call Gemini API with Google Search Grounding enabled (`tools: [{"google_search": {}}]`).
    CRITICAL: Deliberately omits `responseMimeType: "application/json"` to avoid Gemini v1beta 400 errors;
    instructs strict JSON in prompt and extracts JSON robustly via extract_json_object().
    """
    payload = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "tools": [{"google_search": {}}],
        "generationConfig": {
            "temperature": 0.1,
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
                with urllib.request.urlopen(req, timeout=35) as resp:
                    raw = json.loads(resp.read().decode("utf-8"))
                text = _extract_gemini_response_text(raw)
                parsed = extract_json_object(text)
                if isinstance(parsed, dict):
                    print(f"[INFO] {label} via '{model}' succeeded.")
                    return parsed, model
                print(f"[WARN] {label} '{model}' returned non-JSON grounded output.")
                break
            except urllib.error.HTTPError as exc:
                err_body = exc.read().decode("utf-8", errors="ignore")[:220].replace("\n", " ")
                print(f"[WARN] {label} '{model}' HTTP {exc.code}: {err_body}")
                if exc.code == 400 and "api key" in err_body.lower():
                    return None, None
                if exc.code in (500, 502, 504) and attempt == 0:
                    time.sleep(1.5)
                    continue
                break
            except Exception as exc:
                print(f"[WARN] {label} '{model}' failed: {exc}")
                break

    return None, None


def build_fact_check_prompt(ep: dict[str, Any], now_utc: datetime) -> str:
    now_str = now_utc.strftime("%Y-%m-%d %H:%M UTC")
    return f"""You are a strict gaming & tech fact-checker using Google Search.
CURRENT DATE/TIME: {now_str}.

Verify the claim below using Google Search:
- Source: {ep.get('source', '')}
- Tier: {ep.get('tier', '')}
- Title: {ep.get('title', '')}
- URL: {ep.get('url', '')}
- Text excerpt: {str(ep.get('full_text', ''))[:1600]}

CHECK CAREFULLY:
1. Has this leak/claim ALREADY been officially debunked, proven fake/hoax/satire/AI-generated, or is it an OLD recycled story from weeks/months/years ago being reposted as breaking news? If YES -> verdict MUST be "DROP".
2. Is it confirmed by official studio/platform sources or multiple reputable outlets? -> verdict = "CONFIRMED".
3. Is it a genuine fresh rumor/leak from 1 source with no debunking so far? -> verdict = "UNVERIFIED_RUMOR".

OUTPUT STRICTLY ONE VALID JSON OBJECT (no markdown commentary outside JSON):
{{
  "verdict": "CONFIRMED" | "UNVERIFIED_RUMOR" | "DROP",
  "reason_en": "concise 1-sentence reason",
  "verification_ru": "✅ Подтверждено (кратко кем)" | "⚠️ Слух (1 источник)" | "🔎 Первоисточник: <название>",
  "corrected_facts": "any crucial primary facts/dates/numbers or clarifications found via Search (or empty string)",
  "primary_url": "direct primary/official URL if found and better than Reddit/secondary link, else empty string"
}}
"""


def build_fact_check_rss_prompt(
    ep: dict[str, Any],
    news_hits: list[dict[str, str]],
    debunk_hits: list[dict[str, str]],
    local_corroboration: list[dict[str, str]],
    now_utc: datetime,
) -> str:
    now_str = now_utc.strftime("%Y-%m-%d %H:%M UTC")
    return f"""You are a strict gaming & tech fact-checker verifying a claim using live Google News search results and local radar feeds.
CURRENT DATE/TIME: {now_str}.

CLAIM TO VERIFY:
- Source: {ep.get('source', '')}
- Tier: {ep.get('tier', '')}
- Title: {ep.get('title', '')}
- URL: {ep.get('url', '')}
- Text excerpt: {str(ep.get('full_text', ''))[:1500]}

LIVE GOOGLE NEWS SEARCH RESULTS (corroboration & dates):
{json.dumps(news_hits[:8], ensure_ascii=False)}

LIVE GOOGLE NEWS DEBUNK/HOAX SEARCH RESULTS:
{json.dumps(debunk_hits[:4], ensure_ascii=False)}

LOCAL RADAR FEED CORROBORATION (last 24h):
{json.dumps(local_corroboration[:6], ensure_ascii=False)}

VERIFICATION RULES:
1. If live search results show this claim/leak was officially debunked, proven fake/hoax/satire/AI-generated, or is an OLD recycled story from weeks/months/years ago -> verdict MUST be "DROP".
2. If corroborated by an official studio/platform announcement OR 2+ reputable gaming/tech outlets (Bloomberg, Reuters, IGN, Eurogamer, VGC, Gematsu, Digital Foundry, Insider Gaming, VideoCardz, official blogs) in the live search/local results -> verdict = "CONFIRMED" and name the corroborating outlet(s) concisely in verification_ru (e.g. "✅ Подтверждено (Bloomberg, Eurogamer)").
3. If only 1 source / unconfirmed leak with no debunking found -> verdict = "UNVERIFIED_RUMOR" with verification_ru = "⚠️ Слух (1 источник)" or "🔎 Первоисточник: <source>".
4. Do NOT output news.google.com redirect URLs as primary_url; leave primary_url empty unless a clean direct publisher/official URL is present.

OUTPUT STRICTLY VALID JSON:
{{
  "verdict": "CONFIRMED" | "UNVERIFIED_RUMOR" | "DROP",
  "reason_en": "concise 1-sentence reason",
  "verification_ru": "✅ Подтверждено (кратко кем)" | "⚠️ Слух (1 источник)" | "🔎 Первоисточник: <название>",
  "corrected_facts": "any crucial primary facts/dates/clarifications from the live headlines (or empty string)",
  "primary_url": "direct publisher/official URL (NEVER news.google.com), or empty string"
}}
"""


def _find_local_corroboration(
    ep: dict[str, Any],
    context_items: list[dict[str, Any]] | None,
) -> list[dict[str, str]]:
    if not context_items:
        return []
    cand_toks = extract_topic_tokens(str(ep.get("title", "")))
    if len(cand_toks) < 2:
        return []
    own_url = str(ep.get("url", "")).strip().lower().rstrip("/")
    own_source = str(ep.get("source", "")).strip().lower()
    matches: list[dict[str, str]] = []
    for item in context_items:
        if not isinstance(item, dict):
            continue
        u = str(item.get("url") or item.get("link") or "").strip()
        src = str(item.get("source", "")).strip()
        if (u and u.lower().rstrip("/") == own_url) or (src.lower() == own_source):
            continue
        title = str(item.get("title") or item.get("summary") or "").strip()
        toks = extract_topic_tokens(title)
        if topics_match(cand_toks, toks):
            matches.append(
                {
                    "title": title[:160],
                    "source": src[:60],
                    "published_utc": str(item.get("published_utc") or item.get("sent_utc") or ""),
                    "url": _safe_http_url(u),
                }
            )
        if len(matches) >= 6:
            break
    return matches


def fact_check_enriched_picks(
    api_key: str,
    enriched_picks: list[dict[str, Any]],
    now_utc: datetime,
    preferred_model: str | None = None,
    context_items: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """
    Auto Fact-Check Gate for RED picks and ALL Reddit picks.
    1. Primary: Gemini Google Search Grounding (`call_gemini_grounded_json`).
    2. Free zero-quota fallback when grounding hits 429/error: live Google News RSS search
       (corroboration + debunk check) + local brief_pool/recent context -> standard `call_gemini_json`.
    Drops debunked/fake/old recycled claims silently; attaches Russian verification_ru
    and corrected primary facts/URL otherwise. Falls back gracefully on total API outage.
    """
    if not enriched_picks:
        return []
    if not api_key:
        return list(enriched_picks)

    passed: list[dict[str, Any]] = []
    for ep in enriched_picks:
        is_red = str(ep.get("tier", "")).upper() == "RED"
        is_reddit = bool(ep.get("is_reddit", False)) or str(ep.get("source", "")).startswith("Reddit:")
        if not (is_red or is_reddit):
            passed.append(ep)
            continue

        slug_short = str(ep.get("topic_slug", ""))[:30]
        prompt = build_fact_check_prompt(ep, now_utc)
        res, _ = call_gemini_grounded_json(
            api_key,
            prompt,
            label=f"Gemini Fact-Check ({slug_short})",
            preferred_model=preferred_model,
        )

        # Free live Google News RSS + standard JSON Gemini fallback when grounding 429s/fails
        if not isinstance(res, dict):
            query = build_fact_check_search_query(str(ep.get("title", "")))
            news_hits = fetch_google_news_rss(query, max_items=8) if query else []
            debunk_hits = (
                fetch_google_news_rss(f"{query} fake OR debunked OR hoax", max_items=4)
                if query
                else []
            )
            local_corr = _find_local_corroboration(ep, context_items)
            rss_prompt = build_fact_check_rss_prompt(ep, news_hits, debunk_hits, local_corr, now_utc)
            res, _ = call_gemini_json(
                api_key,
                rss_prompt,
                label=f"Gemini Fact-Check RSS ({slug_short})",
                preferred_model=preferred_model,
            )

        if not isinstance(res, dict):
            print(f"[WARN] Fact-check unavailable for '{ep.get('title', '')[:60]}' — passing through safely.")
            passed.append(ep)
            continue

        verdict = str(res.get("verdict", "")).strip().upper()
        reason = str(res.get("reason_en", "")).strip()
        if verdict == "DROP":
            print(
                f"[INFO] Fact-check gate DROPPED debunked/fake/old item "
                f"[{ep.get('source', '')}] {ep.get('title', '')[:75]} — {reason}"
            )
            continue

        updated = dict(ep)
        ver_ru = str(res.get("verification_ru", "")).strip()
        if not ver_ru:
            ver_ru = "✅ Подтверждено" if verdict == "CONFIRMED" else "⚠️ Слух (1 источник)"
        updated["verification_ru"] = ver_ru[:160]

        corrected = str(res.get("corrected_facts", "")).strip()
        primary_url = _safe_http_url(res.get("primary_url"))
        if "news.google.com" in primary_url.lower():
            primary_url = ""
        extra_bits: list[str] = []
        if corrected:
            extra_bits.append(f"[Fact-Check Verified Context]: {corrected}")
        if primary_url and primary_url != updated.get("url"):
            updated["primary_url"] = primary_url
            extra_bits.append(f"[Verified Primary URL]: {primary_url}")
        if extra_bits:
            updated["full_text"] = (updated.get("full_text", "") + "\n" + "\n".join(extra_bits)).strip()[:3400]

        passed.append(updated)

    return passed


def build_events_sync_prompt(
    existing_events: list[dict[str, Any]],
    recent_alerts: list[dict[str, Any]],
    now_utc: datetime,
) -> str:
    now_str = now_utc.strftime("%Y-%m-%d %H:%M UTC")
    horizon_end = (now_utc + timedelta(days=60)).strftime("%Y-%m-%d")
    existing_compact = [
        {"id": ev.get("id"), "title_ru": ev.get("title_ru"), "post_target_utc": ev.get("post_target_utc")}
        for ev in existing_events
    ]
    alerts_compact = [
        f"{r.get('topic', '')}: {r.get('summary', '')}"
        for r in recent_alerts[-40:]
    ]
    return f"""You are a strictly selective gaming & tech calendar editor with Google Search.
CURRENT UTC DATE: {now_str}.
WINDOW: {now_utc.strftime('%Y-%m-%d')} to {horizon_end} (next 30-60 days).

Using Google Search AND the recent radar alerts below, find ONLY HIGH-IMPACT, VERIFIED upcoming gaming/tech dates in the next 30-60 days that are NOT already in EXISTING EVENTS:
ALLOWED CATEGORIES ONLY:
- Major AAA / flagship studio releases or huge expansions (e.g. Rockstar/GTA, Nintendo 1st-party, Sony/PlayStation Studios, Xbox/Bethesda/Activision, FromSoftware, CDPR, Capcom, Valve, Larian, Square Enix, EA, Ubisoft, Sega/RGG)
- Official platform or industry showcases (Nintendo Direct, PlayStation State of Play, Xbox Developer_Direct / Showcase, CES, NVIDIA GTC, Summer Game Fest, The Game Awards)
- Major hardware launches, flagship platform policy/storefront effective dates (Steam, Nintendo eShop, PlayStation, Xbox, NVIDIA), or major industry court hearings / SEC earnings milestones.

STRICTLY FORBIDDEN (NEVER INCLUDE):
- Obscure, small, or niche indie releases, minor arcade/cozy/pixel games, unknown AA ports, minor DLCs, or routine Game Pass/PS Plus monthly catalog rotations.
- Unverified rumors or vague release windows without an exact confirmed calendar date.
ONLY include events with a REAL, VERIFIED exact date that truly deserve a 5-hour Telegram alarm! If NONE qualify, return strictly {{"events": []}}.

EXISTING EVENTS (do not duplicate):
{json.dumps(existing_compact, ensure_ascii=False)}

RECENT ALERTS CONTEXT:
{json.dumps(alerts_compact, ensure_ascii=False)}

OUTPUT STRICTLY ONE VALID JSON OBJECT (no commentary outside JSON):
{{
  "events": [
    {{
      "id": "short-english-kebab-case-id",
      "title_ru": "Короткий заголовок события на русском",
      "post_target_utc": "YYYY-MM-DDTHH:MM:00+00:00",
      "remind_hours_before": 5,
      "angle_ru": "1-2 предложения: почему это важно для игрового X-аккаунта и какой угол поста взять",
      "visual_ru": "Идея визуала / Quote Post",
      "url": "https://official-or-verified-source-url"
    }}
  ]
}}
If no new major verified dates qualify, return {{"events": []}}.
"""


def fetch_upcoming_events_web_news(now_utc: datetime) -> list[dict[str, str]]:
    """Fetch live Google News RSS headlines for upcoming 30-60 day gaming/tech dates."""
    next_month_dt = now_utc + timedelta(days=25)
    after_month_dt = now_utc + timedelta(days=52)
    m1 = next_month_dt.strftime("%B %Y")
    m2 = after_month_dt.strftime("%B %Y")
    y1 = next_month_dt.strftime("%Y")

    queries = [
        f"video game release date {m1}",
        f"Nintendo Direct OR State of Play OR Xbox Developer Direct {y1}",
        f"PS5 OR Switch 2 OR Steam OR NVIDIA release date {m1}",
        f"major game launch OR showcase {m2}" if m2 != m1 else f"CES OR gaming showcase OR Steam sale {y1}",
    ]
    combined: list[dict[str, str]] = []
    seen_titles: set[str] = set()
    for q in queries:
        for hit in fetch_google_news_rss(q, max_items=7):
            norm = hit["title"].lower()
            if norm in seen_titles:
                continue
            seen_titles.add(norm)
            combined.append(hit)
    return combined[:28]


def build_events_sync_rss_prompt(
    existing_events: list[dict[str, Any]],
    recent_alerts: list[dict[str, Any]],
    brief_pool: list[dict[str, Any]],
    web_news_hits: list[dict[str, str]],
    now_utc: datetime,
) -> str:
    now_str = now_utc.strftime("%Y-%m-%d %H:%M UTC")
    horizon_end = (now_utc + timedelta(days=60)).strftime("%Y-%m-%d")
    existing_compact = [
        {"id": ev.get("id"), "title_ru": ev.get("title_ru"), "post_target_utc": ev.get("post_target_utc")}
        for ev in existing_events
    ]
    alerts_compact = [
        f"{r.get('topic', '')}: {r.get('summary', '')}"
        for r in recent_alerts[-40:]
    ]
    pool_compact = [
        {
            "title": p.get("title", ""),
            "source": p.get("source", ""),
            "summary": str(p.get("summary", ""))[:220],
            "url": p.get("url", ""),
        }
        for p in (brief_pool or [])[:35]
    ]
    return f"""You are a strictly selective gaming & tech calendar editor.
CURRENT UTC DATE: {now_str}.
TARGET WINDOW: {now_utc.strftime('%Y-%m-%d')} to {horizon_end} (next 30-60 days ONLY).

Review the LIVE GOOGLE NEWS HEADLINES, RECENT ALERTS, and BRIEF POOL below.
Extract ONLY HIGH-IMPACT gaming/tech events that truly justify a 5-hour Telegram alarm:
ALLOWED CATEGORIES ONLY:
- Major AAA / flagship studio releases or huge expansions (Rockstar/GTA, Nintendo 1st-party, Sony/PlayStation Studios, Xbox/Bethesda/Activision, FromSoftware, CDPR, Capcom, Valve, Larian, Square Enix, EA, Ubisoft, Sega/RGG)
- Official platform or industry showcases (Nintendo Direct, PlayStation State of Play, Xbox Developer_Direct / Showcase, CES, NVIDIA GTC, Summer Game Fest, The Game Awards)
- Major hardware launches, major platform policy/storefront dates (Steam, Nintendo eShop, PlayStation, Xbox, NVIDIA), or major legal/court hearings / SEC earnings milestones.

STRICTLY FORBIDDEN (NEVER INCLUDE):
- Small, obscure, or niche indie game releases, unknown arcade/cozy/pixel titles, minor ports, minor DLCs, or routine Game Pass/PS Plus monthly lists!

HARD VALIDATION RULES:
1. Must have an EXPLICIT, CONCRETE calendar date (exact day + month + year) stated in the inputs below AND fall strictly within {now_utc.strftime('%Y-%m-%d')} .. {horizon_end}.
2. Must NOT already be covered in EXISTING EVENTS (do not duplicate!).
3. NEVER invent or guess dates! Skip vague windows like "early 2027" or "coming soon".
4. For url: use a direct publisher/official URL (e.g. source_url or brief_pool url), NEVER news.google.com redirect links!
5. If NO major flagship/showcase/hardware/policy/legal event qualifies, return strictly {{"events": []}}.

EXISTING EVENTS (do not duplicate):
{json.dumps(existing_compact, ensure_ascii=False)}

LIVE GOOGLE NEWS HEADLINES:
{json.dumps(web_news_hits[:28], ensure_ascii=False)}

RECENT ALERTS:
{json.dumps(alerts_compact, ensure_ascii=False)}

BRIEF POOL (last 24h):
{json.dumps(pool_compact, ensure_ascii=False)}

OUTPUT STRICTLY VALID JSON:
{{
  "events": [
    {{
      "id": "short-english-kebab-case-id",
      "title_ru": "Короткий заголовок события на русском",
      "post_target_utc": "YYYY-MM-DDTHH:MM:00+00:00",
      "remind_hours_before": 5,
      "angle_ru": "1-2 предложения: почему это важно для игрового X-аккаунта и какой угол поста взять",
      "visual_ru": "Идея визуала / Quote Post",
      "url": "https://official-or-publisher-url"
    }}
  ]
}}
If no new major concrete dated events qualify, return {{"events": []}}.
"""


def sync_events_calendar(
    api_key: str,
    existing_events: list[dict[str, Any]],
    recent_alerts: list[dict[str, Any]],
    now_utc: datetime,
    dry_run: bool = False,
    preferred_model: str | None = None,
    brief_pool: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], bool, bool]:
    """
    Prune expired events (>48h past post_target_utc), discover new verified upcoming
    30-60 day dates via grounded Gemini Search (with 100% free Google News RSS +
    brief_pool/recent_alerts + standard call_gemini_json fallback when grounding 429s),
    validate/dedup/cap at 25, and persist events.json.
    Returns (merged_events, events_changed, sync_ok).
    """
    candidates: list[dict[str, Any]] = []
    sync_ok = bool(api_key)

    if api_key:
        prompt = build_events_sync_prompt(existing_events, recent_alerts, now_utc)
        res, _ = call_gemini_grounded_json(
            api_key,
            prompt,
            label="Gemini Events Calendar Sync",
            preferred_model=preferred_model,
        )
        if isinstance(res, dict) and isinstance(res.get("events"), list):
            candidates = res["events"]
        else:
            print("[INFO] Grounded events sync unavailable — falling back to Google News RSS + standard Gemini JSON.")
            web_hits = fetch_upcoming_events_web_news(now_utc)
            rss_prompt = build_events_sync_rss_prompt(
                existing_events,
                recent_alerts,
                list(brief_pool or []),
                web_hits,
                now_utc,
            )
            res_fb, _ = call_gemini_json(
                api_key,
                rss_prompt,
                label="Gemini Events Calendar Sync (RSS Fallback)",
                preferred_model=preferred_model,
            )
            if isinstance(res_fb, dict) and isinstance(res_fb.get("events"), list):
                candidates = [
                    {
                        **ev,
                        "url": "" if "news.google.com" in str(ev.get("url", "")).lower() else ev.get("url", ""),
                    }
                    for ev in res_fb["events"]
                    if isinstance(ev, dict)
                ]
                sync_ok = True
            else:
                sync_ok = False
                print("[WARN] Events sync Gemini grounding and RSS fallback both failed — keeping pruned existing events.")

    merged = prune_and_merge_events(existing_events, candidates, now_utc, max_events=MAX_EVENTS)
    changed = merged != existing_events
    if changed and not dry_run:
        save_events(merged, now_utc)
        print(f"[INFO] Updated events.json ({len(existing_events)} -> {len(merged)} event(s)).")
    elif changed and dry_run:
        print(f"[INFO] DRY_RUN=1 — events.json would update ({len(existing_events)} -> {len(merged)} event(s)).")
    return merged, changed, sync_ok


# ----------------------------- On-Demand Brief Generator -----------------------------

def filter_brief_pool(
    brief_pool: list[dict[str, Any]],
    recent_alerts: list[dict[str, Any]],
    now_utc: datetime,
    hours: int = 16,
    fallback_hours: int = 24,
) -> tuple[list[dict[str, Any]], int]:
    """Filter brief_pool + recent_alerts to last 16h (widening to 24h if <3 entries)."""

    def _collect_window(win_hours: int) -> list[dict[str, Any]]:
        cutoff = now_utc - timedelta(hours=win_hours)
        items: list[dict[str, Any]] = []
        seen_urls: set[str] = set()
        seen_topics: set[str] = set()

        for entry in brief_pool:
            if not isinstance(entry, dict):
                continue
            dt = parse_dt(entry.get("published_utc"))
            if dt is not None and dt < cutoff:
                continue
            u = str(entry.get("url", "")).strip().lower().rstrip("/")
            if u:
                seen_urls.add(u)
            eid = str(entry.get("id", "")).strip().lower()
            if eid:
                seen_topics.add(eid)
            items.append(entry)

        for rec in recent_alerts:
            if not isinstance(rec, dict):
                continue
            dt = parse_dt(rec.get("sent_utc"))
            if dt is None or dt < cutoff:
                continue
            topic = str(rec.get("topic", "")).strip().lower()
            url = str(rec.get("url", "")).strip()
            u_norm = url.lower().rstrip("/")
            if (u_norm and u_norm in seen_urls) or (topic and topic in seen_topics):
                continue
            items.append(
                {
                    "id": topic or make_item_id(str(rec.get("source", "")), url, str(rec.get("summary", ""))),
                    "title": str(rec.get("summary", "")).strip()[:180],
                    "source": str(rec.get("source", "")).strip()[:60],
                    "url": url,
                    "summary": str(rec.get("summary", "")).strip()[:420],
                    "published_utc": dt.isoformat(),
                    "tier": str(rec.get("tier", "HOT")).upper(),
                    "is_alert": True,
                    "is_reddit": str(rec.get("source", "")).startswith("Reddit:"),
                    "engagement": {},
                }
            )

        items.sort(
            key=lambda r: (
                _brief_item_signal_rank(r)[0],
                -_brief_item_signal_rank(r)[1],
                -(parse_dt(r.get("published_utc")) or now_utc).timestamp(),
            )
        )
        return items

    primary = _collect_window(hours)
    if len(primary) >= 3 or fallback_hours <= hours:
        return primary, hours
    widened = _collect_window(fallback_hours)
    return (widened, fallback_hours) if len(widened) > len(primary) else (primary, hours)


def build_ondemand_brief_prompt(
    candidates: list[dict[str, Any]],
    now_utc: datetime,
    window_hours: int,
) -> str:
    now_local_str = now_utc.astimezone(LOCAL_OFFSET).strftime("%d.%m.%Y %H:%M (UTC+2)")
    compact = [
        {
            "title": c.get("title", ""),
            "source": c.get("source", ""),
            "tier": c.get("tier", ""),
            "is_alert": bool(c.get("is_alert", False)),
            "is_reddit": bool(c.get("is_reddit", False)),
            "published_utc": c.get("published_utc", ""),
            "summary": str(c.get("summary", ""))[:320],
            "url": c.get("url", ""),
        }
        for c in candidates[:50]
    ]
    return f"""Ты — редактор игрового и тех-радара для Telegram.
ТЕКУЩЕЕ ВРЕМЯ: {now_local_str}.
Задача: собери ОДИН плотный русский дайджест главных игровых и тех-событий за последние {window_hours} часов.

ПРАВИЛА:
1. Выбери Топ 5–7 САМЫХ ВАЖНЫХ и РАЗНЫХ тем (объединяй дубли одной новости с разных источников в 1 пункт с лучшим первоисточником).
2. Приоритет: отправленные алерты (is_alert=true), GTA 6 / Rockstar, крупные релизы/анонсы/сливы, консоли (PS5 Pro / Switch 2 / Xbox), железо (NVIDIA / Valve / Digital Foundry), крупные скандалы/патчи.
3. Отбрасывай скидки, мелкий мусор и домыслы — пиши ТОЛЬКО факты строго из входных записей!
4. На каждый пункт: короткий хлёсткий заголовок на русском + 1–2 плотных фактических предложения на русском + точное название источника и точная ссылка url из входа.

ФОРМАТ ОТВЕТА — строго валидный JSON:
{{
  "items": [
    {{
      "headline_ru": "Короткий заголовок (до 105 символов)",
      "summary_ru": "1-2 фактических предложения на русском строго по источнику.",
      "source": "Точный source из входа",
      "url": "Точный url из входа"
    }}
  ]
}}

КАНДИДАТЫ ЗА {window_hours} ЧАСОВ:
{json.dumps(compact, ensure_ascii=False)}
"""


def format_ondemand_brief_html(
    brief_items: list[dict[str, Any]],
    upcoming_48h: list[tuple[dict[str, Any], datetime]],
    now_utc: datetime,
    window_hours: int,
) -> str:
    now_local = now_utc.astimezone(LOCAL_OFFSET)
    now_x = now_utc.astimezone(SCHEDULER_OFFSET)
    header = (
        f"📋 <b>Игровой Бриф ({window_hours}ч)</b>\n"
        f"🕒 {now_local.strftime('%d.%m.%Y %H:%M')} (UTC+2) · {now_x.strftime('%I:%M %p').lstrip('0')} X\n"
    )
    parts: list[str] = [header]

    if not brief_items:
        parts.append("\nЗа последние часы в пуле пока нет крупных новостей — радар продолжает мониторинг.")
    else:
        for idx, item in enumerate(brief_items[:7], 1):
            hl = html.escape(str(item.get("headline_ru", item.get("title", ""))).strip())
            sm = html.escape(str(item.get("summary_ru", item.get("summary", ""))).strip())
            src = html.escape(str(item.get("source", "Источник")).strip())
            url = _safe_http_url(item.get("url"))
            link = f'<a href="{html.escape(url, quote=True)}">{src}</a>' if url else src
            block = f"\n<b>{idx}. {hl}</b>\n{sm}\n🔗 {link}"
            if sum(len(p) for p in parts) + len(block) + 450 > 3850:
                break
            parts.append(block)

    if upcoming_48h:
        ev_lines = ["\n\n📅 <b>Ближайшие события (48ч):</b>"]
        for ev, post_dt in upcoming_48h[:5]:
            post_local = post_dt.astimezone(LOCAL_OFFSET)
            post_x = post_dt.astimezone(SCHEDULER_OFFSET)
            countdown = format_countdown_ru(post_dt, now_utc)
            etitle = html.escape(str(ev.get("title_ru", "")).strip())
            url = _safe_http_url(ev.get("url"))
            link_part = f' · <a href="{html.escape(url, quote=True)}">Источник</a>' if url else ""
            ev_lines.append(
                f"• <b>{etitle}</b> — {post_local.strftime('%d.%m %H:%M')} (UTC+2) / "
                f"{post_x.strftime('%I:%M %p').lstrip('0')} X ({countdown}){link_part}"
            )
        ev_block = "\n".join(ev_lines)
        if sum(len(p) for p in parts) + len(ev_block) <= 3950:
            parts.append(ev_block)

    return "\n".join(parts).strip()


def format_ondemand_brief_fallback(
    candidates: list[dict[str, Any]],
    upcoming_48h: list[tuple[dict[str, Any], datetime]],
    now_utc: datetime,
    window_hours: int,
) -> str:
    """Deterministic fallback brief when GEMINI_API_KEY is unset or Gemini fails."""
    picked: list[dict[str, Any]] = []
    seen_toks: list[set[str]] = []
    for cand in candidates:
        title = str(cand.get("title", "")).strip()
        if not title:
            continue
        toks = extract_topic_tokens(title)
        if toks and any(topics_match(toks, prev) for prev in seen_toks):
            continue
        if toks:
            seen_toks.append(toks)
        summary = str(cand.get("summary", "")).strip()
        summary = re.sub(r"\[(?:Bluesky engagement|Flair):[^\]]*\]", "", summary).strip()
        picked.append(
            {
                "headline_ru": title[:115],
                "summary_ru": (summary[:220] if summary else "Подробности в первоисточнике."),
                "source": str(cand.get("source", "Источник")).strip(),
                "url": str(cand.get("url", "")).strip(),
            }
        )
        if len(picked) >= 7:
            break
    return format_ondemand_brief_html(picked, upcoming_48h, now_utc, window_hours)


def generate_ondemand_brief(
    api_key: str,
    brief_pool: list[dict[str, Any]],
    recent_alerts: list[dict[str, Any]],
    events: list[dict[str, Any]],
    now_utc: datetime,
    live_fallback: bool = True,
) -> str:
    """Generate ONE crisp Russian HTML message with Top 5-7 last-16h stories + next 48h events."""
    candidates, window_hours = filter_brief_pool(brief_pool, recent_alerts, now_utc, hours=16, fallback_hours=24)

    # On cold state (e.g., first local v3.0 test before cron populates brief_pool), gather live 16h items in-memory
    if not candidates and live_fallback:
        print("[INFO] brief_pool empty for last 24h — fetching live feeds for on-demand brief.")
        with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
            results = list(pool.map(lambda f: fetch_single_feed(f, feed_cache=None), FEEDS))
        live_items = [it for batch in results for it in batch]
        temp_pool = update_brief_pool([], [], live_items, now_utc)
        candidates, window_hours = filter_brief_pool(temp_pool, recent_alerts, now_utc, hours=16, fallback_hours=24)

    upcoming_48h = get_upcoming_events_within(events, now_utc, hours=48.0)

    if not candidates:
        return format_ondemand_brief_html([], upcoming_48h, now_utc, window_hours)

    if api_key:
        prompt = build_ondemand_brief_prompt(candidates, now_utc, window_hours)
        res, _ = call_gemini_json(api_key, prompt, label="Gemini On-Demand Brief")
        if isinstance(res, dict) and isinstance(res.get("items"), list) and res["items"]:
            return format_ondemand_brief_html(res["items"], upcoming_48h, now_utc, window_hours)
        print("[WARN] Gemini on-demand brief failed — using deterministic fallback.")

    return format_ondemand_brief_fallback(candidates, upcoming_48h, now_utc, window_hours)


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
3. Если это слух или утечка — явно пометь словом «Слух:» или «Утечка:». Если во входе есть поле "verification_ru" или блок "[Fact-Check Verified Context]", обязательно учти проверенные факты и сохрани поле "verification_ru" в ответе!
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
      "verification_ru": "Короткая строка проверки из входа (если есть во входе, иначе пустая строка)",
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
        # Prefer external article URL for Reddit/Bluesky link posts, else item link
        target_fetch_url = str(it.get("external_url") or it.get("link") or "").strip()
        if len(body_text) < 750 and target_fetch_url:
            fetched = fetch_article_text(target_fetch_url)
            if fetched:
                if it.get("is_reddit") or it.get("is_bluesky"):
                    body_text = f"{body_text}\n[Linked Article]:\n{fetched}".strip()
                elif len(fetched) > len(body_text):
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
            "is_reddit": bool(it.get("is_reddit", False)) or str(it.get("source", "")).startswith("Reddit:"),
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
        verification = html.escape(str(a.get("verification_ru", "")).strip())
        source = html.escape(str(a.get("source", "")).strip())
        pub_t = html.escape(str(a.get("time_local", "")).strip())
        url = _safe_http_url(a.get("url"))
        primary_url = _safe_http_url(a.get("primary_url"))
        link_line = f'🔗 <a href="{html.escape(url, quote=True)}">{source}</a> ({pub_t})' if url else f"📌 {source} ({pub_t})"
        if primary_url and primary_url != url:
            link_line += f' · <a href="{html.escape(primary_url, quote=True)}">Первоисточник</a>'

        ver_line = f"• <b>Проверка:</b> {verification}\n" if verification else ""
        block = (
            f"\n{badge} — <b>{headline}</b>\n"
            f"{ver_line}"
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
            "reply_markup": TELEGRAM_REPLY_KEYBOARD,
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

def parse_cli_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="First-Source Gaming & Tech RSS Radar (v3.0)")
    parser.add_argument(
        "--brief",
        action="store_true",
        help="Generate and print/send Top 5-7 Russian brief for the last 16h + next 48h events",
    )
    parser.add_argument(
        "--calendar",
        action="store_true",
        help="Format and print/send upcoming gaming/tech calendar from events.json",
    )
    parser.add_argument(
        "--update-events",
        action="store_true",
        help="Force prune + grounded Gemini Search sync of events.json",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_cli_args(argv)
    dry_run = os.getenv("DRY_RUN", "0") == "1"
    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    tg_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    tg_chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()

    state = load_full_state()
    seen: dict[str, str] = state["seen"]
    recent_alerts: list[dict[str, Any]] = state["recent_alerts"]
    reminded_events: dict[str, str] = state["reminded_events"]
    seen_titles: list[dict[str, Any]] = state["seen_titles"]
    brief_pool: list[dict[str, Any]] = state["brief_pool"]
    feed_cache: dict[str, dict[str, str]] = state["feed_cache"]
    last_events_sync_utc: str = state["last_events_sync_utc"]

    now_utc_start = datetime.now(timezone.utc)
    events = load_events()

    # ---- Mode 1: --calendar ----
    if args.calendar:
        cal_msg = format_calendar_message(events, now_utc_start)
        if dry_run:
            print("\n" + "=" * 60)
            print("DRY RUN — CALENDAR PREVIEW:")
            print("=" * 60)
            print(cal_msg)
        else:
            if not tg_token or not tg_chat_id:
                print("[ERROR] TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID missing for --calendar!", file=sys.stderr)
                return 1
            send_telegram(tg_token, tg_chat_id, cal_msg)
            print("[INFO] Sent calendar message to Telegram.")
        return 0

    # ---- Mode 2: --brief ----
    if args.brief:
        brief_msg = generate_ondemand_brief(
            gemini_key,
            brief_pool,
            recent_alerts,
            events,
            now_utc_start,
            live_fallback=True,
        )
        if dry_run:
            print("\n" + "=" * 60)
            print("DRY RUN — ON-DEMAND BRIEF PREVIEW:")
            print("=" * 60)
            print(brief_msg)
        else:
            if not tg_token or not tg_chat_id:
                print("[ERROR] TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID missing for --brief!", file=sys.stderr)
                return 1
            send_telegram(tg_token, tg_chat_id, brief_msg)
            print("[INFO] Sent on-demand brief message to Telegram.")
        return 0

    # ---- Mode 3: --update-events ----
    if args.update_events:
        merged_events, events_changed, sync_ok = sync_events_calendar(
            gemini_key,
            events,
            recent_alerts,
            now_utc_start,
            dry_run=dry_run,
            brief_pool=brief_pool,
        )
        if dry_run:
            print("\n" + "=" * 60)
            print(f"DRY RUN — EVENTS SYNC PREVIEW ({len(merged_events)} upcoming event(s), changed={events_changed}):")
            print("=" * 60)
            print(format_calendar_message(merged_events, now_utc_start))
        elif sync_ok:
            save_state(
                seen,
                recent_alerts,
                reminded_events,
                seen_titles,
                brief_pool=brief_pool,
                feed_cache=feed_cache,
                last_events_sync_utc=now_utc_start.isoformat(),
            )
            print(f"[INFO] Completed --update-events ({len(merged_events)} upcoming event(s)).")
        return 0

    # ---- Default Mode: Full Radar Scan Cycle ----
    is_first_run = len(seen) == 0

    # Periodic self-updating events.json maintenance (once every 24h)
    updated_last_events_sync_utc = last_events_sync_utc
    if should_sync_events(last_events_sync_utc, now_utc_start, force=False):
        events, _, sync_ok = sync_events_calendar(
            gemini_key,
            events,
            recent_alerts,
            now_utc_start,
            dry_run=dry_run,
            brief_pool=brief_pool,
        )
        if sync_ok and not dry_run:
            updated_last_events_sync_utc = now_utc_start.isoformat()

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

    updated_feed_cache: dict[str, dict[str, str]] = {k: dict(v) for k, v in feed_cache.items()}
    new_items, baseline_seen, fresh_id_map, updated_seen_titles = collect_new_items(
        seen,
        is_first_run,
        seen_titles,
        feed_cache=updated_feed_cache,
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
                        # Auto Fact-Check Gate (Gemini Grounding + free Google News RSS fallback) for RED + Reddit picks
                        verified_enriched = fact_check_enriched_picks(
                            gemini_key,
                            enriched,
                            now_utc_start,
                            preferred_model=working_model,
                            context_items=brief_pool + recent_alerts[-30:],
                        )
                        if verified_enriched:
                            brief_prompt = build_brief_prompt(verified_enriched)
                            brief_res, _ = call_gemini_json(
                                gemini_key,
                                brief_prompt,
                                label="Gemini Pass-2 Enrich",
                                preferred_model=working_model,
                            )
                            if brief_res is not None and isinstance(brief_res.get("alerts"), list):
                                enriched_by_url = {ep["url"]: ep for ep in verified_enriched}
                                enriched_by_slug = {ep["topic_slug"]: ep for ep in verified_enriched}
                                for al in brief_res["alerts"]:
                                    ep_match = (
                                        enriched_by_url.get(str(al.get("url", "")).strip())
                                        or enriched_by_slug.get(str(al.get("topic_slug", "")).strip())
                                    )
                                    if not str(al.get("facts_ru", "")).strip():
                                        al["facts_ru"] = (
                                            (ep_match["full_text"][:320] if ep_match else "")
                                            or str(al.get("headline_ru", ""))
                                            or "Подробности в первоисточнике."
                                        )
                                    if ep_match:
                                        if not str(al.get("verification_ru", "")).strip() and ep_match.get("verification_ru"):
                                            al["verification_ru"] = ep_match["verification_ru"]
                                        if ep_match.get("primary_url") and not al.get("primary_url"):
                                            al["primary_url"] = ep_match["primary_url"]
                                        al["is_reddit"] = bool(ep_match.get("is_reddit", False))
                                alerts = brief_res["alerts"]
                            else:
                                print("[WARN] Pass-2 failed — falling back to direct enriched summary.")
                                for ep in verified_enriched:
                                    alerts.append(
                                        {
                                            "tier": ep["tier"],
                                            "topic_slug": ep["topic_slug"],
                                            "topic_en": ep["title"][:90],
                                            "headline_ru": ep["title"],
                                            "facts_ru": ep["full_text"][:360] or "Новая запись в первоисточнике.",
                                            "angle_ru": "Проверь первоисточник напрямую.",
                                            "visual_ru": "Скрин первоисточника / Quote Post",
                                            "verification_ru": ep.get("verification_ru", ""),
                                            "primary_url": ep.get("primary_url", ""),
                                            "source": ep["source"],
                                            "time_local": ep["time_local"],
                                            "url": ep["url"],
                                            "is_reddit": bool(ep.get("is_reddit", False)),
                                        }
                                    )
            else:
                print("[WARN] Gemini unavailable — falling back to Tier-0 direct alerts only; deferring Tier 1/2.")
                for it in new_items:
                    if it["tier"] == 0 and not it.get("is_reddit"):
                        fallback_sent_ids.add(it["id"])
                        clean_fact = re.sub(r"\[(?:Bluesky engagement|Flair):[^\]]*\]", "", it["summary"] or "").strip()
                        alerts.append(
                            {
                                "tier": "RED",
                                "topic_slug": it["id"],
                                "topic_en": it["title"][:90],
                                "headline_ru": it["title"],
                                "facts_ru": clean_fact or "Новая запись в критическом первоисточнике.",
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
                if it["tier"] == 0 and not it.get("is_reddit"):
                    fallback_sent_ids.add(it["id"])
                    clean_fact = re.sub(r"\[(?:Bluesky engagement|Flair):[^\]]*\]", "", it["summary"] or "").strip()
                    alerts.append(
                        {
                            "tier": "HOT",
                            "topic_slug": it["id"],
                            "topic_en": it["title"][:90],
                            "headline_ru": it["title"],
                            "facts_ru": clean_fact or "Новая запись в первоисточнике.",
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
        rec_entry: dict[str, Any] = {
            "topic": str(a.get("topic_slug", ""))[:80],
            "summary": str(a.get("topic_en", a.get("headline_ru", "")))[:120],
            "source": str(a.get("source", ""))[:50],
            "sent_utc": now_utc.isoformat(),
        }
        if a.get("url"):
            rec_entry["url"] = str(a.get("url", ""))[:300]
        if a.get("tier"):
            rec_entry["tier"] = str(a.get("tier", "HOT")).upper()
        updated_recent.append(rec_entry)

    engagement_by_url = {
        str(it.get("link", "")).strip(): dict(it.get("engagement") or {})
        for it in new_items
        if it.get("link") and it.get("engagement")
    }
    updated_brief_pool = update_brief_pool(
        brief_pool,
        alerts,
        new_items,
        now_utc,
        engagement_by_url=engagement_by_url,
    )

    state_changed = (
        (final_seen != seen)
        or (len(updated_recent) != len(recent_alerts))
        or (updated_reminded != reminded_events)
        or (updated_seen_titles != seen_titles)
        or (updated_brief_pool != brief_pool)
        or (updated_feed_cache != feed_cache)
        or (updated_last_events_sync_utc != last_events_sync_utc)
    )
    if not dry_run:
        if state_changed:
            save_state(
                final_seen,
                updated_recent,
                updated_reminded,
                updated_seen_titles,
                brief_pool=updated_brief_pool,
                feed_cache=updated_feed_cache,
                last_events_sync_utc=updated_last_events_sync_utc,
            )
            print(
                f"[INFO] Saved state ({len(final_seen)} tracked IDs, "
                f"{len(updated_recent)} recent topics, {len(updated_brief_pool)} brief pool items, "
                f"{len(updated_feed_cache)} cached feeds, {len(updated_seen_titles)} seen titles, "
                f"{len(updated_reminded)} reminded events)."
            )
        else:
            print(f"[INFO] State unchanged ({len(final_seen)} tracked IDs) — skipping disk write/commit.")
    else:
        print(
            f"[INFO] DRY_RUN=1 — state/seen.json was not modified "
            f"(would keep {len(updated_brief_pool)} brief pool items, {len(updated_feed_cache)} cached feeds)."
        )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
