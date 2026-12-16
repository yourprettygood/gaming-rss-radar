#!/usr/bin/env python3
"""Unit tests for First-Source Gaming & Tech RSS Radar (v3.0)."""

from __future__ import annotations

import ast
import io
import json
import sys
import tempfile
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import radar


class _FakeHTTPResponse:
    """Minimal context-manager mock for urllib.request.urlopen responses."""

    def __init__(self, body: bytes | str, headers: dict[str, str] | None = None, status: int = 200) -> None:
        self._body = body.encode("utf-8") if isinstance(body, str) else body
        self.headers = headers or {}
        self.status = status

    def read(self, n: int = -1) -> bytes:
        return self._body if n < 0 else self._body[:n]

    def __enter__(self) -> "_FakeHTTPResponse":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False


def _http_error(url: str, code: int, msg: str = "Error", body: bytes = b"") -> urllib.error.HTTPError:
    return urllib.error.HTTPError(url, code, msg, {}, io.BytesIO(body))


class TestRadarHelpers(unittest.TestCase):
    def test_youtube_sponsor_stripping_keeps_real_description(self) -> None:
        raw = (
            "Thanks to MSI for sponsoring this video. You can check out their Black Friday Deals here:\n"
            "MPG 491CQPX QD-OLED - 32% discount - https://msi.gm/S750A39D\n"
            "MAG 272URDF E16 - 37% discount - https://msi.gm/S7A848D7\n\n"
            "Grand Theft Auto 6's biggest open world upgrade over its predecessor is its vast array "
            "of richly detailed interiors - there's far more to explore compared to GTA 5.\n\n"
            "Subscribe for more Digital Foundry: http://bit.ly/DFSubscribe"
        )
        cleaned = radar.clean_youtube_description(raw)
        self.assertNotIn("MSI", cleaned)
        self.assertNotIn("Black Friday", cleaned)
        self.assertNotIn("Subscribe for more", cleaned)
        self.assertIn("richly detailed interiors", cleaned)

    def test_rss_boilerplate_stripping(self) -> None:
        raw = (
            "<p>Having trouble viewing the text? You can always read the original article here: "
            "<a href='https://mp1st.com/news/test'>Test</a></p>"
            "<p>Rockstar pushed patch 1.004 with major fixes.</p>"
            "<p>The post Test appeared first on Insider Gaming.</p>"
        )
        cleaned = radar.clean_rss_text(raw)
        self.assertNotIn("Having trouble viewing", cleaned)
        self.assertNotIn("appeared first on", cleaned)
        self.assertIn("Rockstar pushed patch 1.004", cleaned)

    def test_article_html_extractor_prefers_article_tag(self) -> None:
        sample_html = (
            "<html><head><script>var bad = 1;</script><style>.x{}</style></head>"
            "<body><nav>Home News Reviews</nav>"
            "<article><h1>DLSSG v0.4.3 Benchmarks</h1>"
            "<p>" + ("On RTX 3080 Ti at 4K, GPU time drops from 16.6 ms to 11.7 ms with INT8. " * 6) + "</p>"
            "<p>Cookie policy settings here</p></article>"
            "<footer>All rights reserved 2026</footer></body></html>"
        )
        parser = radar.ArticleTextExtractor()
        parser.feed(sample_html)
        text = parser.get_text()
        self.assertIn("16.6 ms to 11.7 ms", text)
        self.assertNotIn("var bad", text)
        self.assertNotIn("Cookie policy", text)
        self.assertNotIn("All rights reserved", text)

    def test_telegram_escaping_and_chunking(self) -> None:
        alerts = [
            {
                "tier": "RED" if i == 0 else ("UPDATE" if i == 1 else "HOT"),
                "headline_ru": f"Test <script> & alert #{i}",
                "facts_ru": "Fact block " + ("x" * 900),
                "angle_ru": "Angle <test> & more",
                "visual_ru": "Screenshot",
                "verification_ru": "✅ Подтверждено (2 источника)" if i == 0 else "",
                "primary_url": "https://rockstargames.com/newswire?p=1&s=2" if i == 0 else "",
                "source": "Digital Foundry",
                "time_local": "05.12 19:00",
                "url": "https://example.com/a?x=1&y=2",
            }
            for i in range(6)
        ]
        now_utc = datetime(2026, 12, 5, 18, 0, tzinfo=timezone.utc)
        msgs = radar.format_telegram_messages(
            alerts,
            now_utc.astimezone(radar.LOCAL_OFFSET),
            now_utc.astimezone(radar.SCHEDULER_OFFSET),
        )
        self.assertGreaterEqual(len(msgs), 2)
        for m in msgs:
            self.assertLessEqual(len(m), 3900)
            self.assertNotIn("<script>", m)
        self.assertIn("🚨 <b>СРОЧНО</b>", msgs[0])
        self.assertIn("🔄 <b>АПДЕЙТ</b>", msgs[0])
        self.assertIn("• <b>Проверка:</b> ✅ Подтверждено (2 источника)", msgs[0])
        self.assertIn("Первоисточник", msgs[0])
        self.assertIn("&amp;y=2", msgs[0])

    def test_state_prunes_old_recent_alerts(self) -> None:
        orig_path = radar.STATE_PATH
        try:
            with tempfile.TemporaryDirectory() as td:
                radar.STATE_PATH = Path(td) / "seen.json"
                now = datetime.now(timezone.utc)
                old = now - timedelta(hours=96)
                recent = [
                    {"topic": "old-topic", "summary": "Old", "source": "VGC", "sent_utc": old.isoformat()},
                    {"topic": "fresh-topic", "summary": "Fresh", "source": "DF", "sent_utc": now.isoformat()},
                ]
                radar.save_state({"abc": now.isoformat()}, recent, {"ev-1": now.isoformat()}, [])
                seen, loaded_recent, reminded, _ = radar.load_state()
                self.assertIn("abc", seen)
                topics = [r["topic"] for r in loaded_recent]
                self.assertEqual(topics, ["fresh-topic"])
                self.assertIn("ev-1", reminded)
                raw = json.loads(radar.STATE_PATH.read_text(encoding="utf-8"))
                self.assertEqual(len(raw["recent_alerts"]), 1)
                self.assertIn("ev-1", raw["reminded_events"])
        finally:
            radar.STATE_PATH = orig_path

    def test_make_item_id_stable_and_case_insensitive(self) -> None:
        id1 = radar.make_item_id("VGC", "https://Example.com/News/1 ", "Title")
        id2 = radar.make_item_id("VGC", "https://example.com/news/1", "Different")
        self.assertEqual(id1, id2)
        self.assertEqual(len(id1), 20)

    def test_bluesky_date_and_deal_filter(self) -> None:
        dt = radar.parse_dt("05 Dec 2026 17:56 +0000")
        self.assertIsNotNone(dt)
        self.assertEqual(dt.hour, 17)
        self.assertEqual(dt.minute, 56)
        self.assertTrue(
            radar.is_retail_deal_spam("apple airpods 5 wireless earbuds is $89 on amazon https://amzn.to/abc")
        )
        self.assertTrue(
            radar.is_retail_deal_spam(
                "nintendo switch 2 – the legend of zelda – 40th anniversary edition at nintendo store buff.ly/wguwdaa"
            )
        )
        self.assertFalse(
            radar.is_retail_deal_spam("a new look at resident evil veronica will premiere at the game awards")
        )
        self.assertFalse(
            radar.is_retail_deal_spam("gta 6 online rumored standalone price is $40 per new leak")
        )

    def test_five_hour_event_reminder_window_and_formatting(self) -> None:
        events = [
            {
                "id": "tga-r3",
                "title_ru": "TGA Players' Voice Round 3 <Final>",
                "post_target_utc": "2026-12-07T17:00:00+00:00",
                "remind_hours_before": 5,
                "angle_ru": "GTA 6 vs everyone",
                "visual_ru": "Screenshot",
                "url": "https://thegameawards.com/brackets?a=1&b=2",
            }
        ]
        t_early = datetime(2026, 12, 7, 11, 0, tzinfo=timezone.utc)
        self.assertEqual(radar.find_due_event_reminders(events, {}, t_early), [])

        t_exact = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
        due = radar.find_due_event_reminders(events, {}, t_exact)
        self.assertEqual(len(due), 1)
        msgs = radar.format_event_reminders(
            due,
            t_exact,
            t_exact.astimezone(radar.LOCAL_OFFSET),
            t_exact.astimezone(radar.SCHEDULER_OFFSET),
        )
        self.assertEqual(len(msgs), 1)
        self.assertIn("НАПОМИНАНИЕ О СОБЫТИИ", msgs[0])
        self.assertIn("1:00 PM X", msgs[0])
        self.assertIn("~5 ч 00 мин", msgs[0])
        self.assertNotIn("<Final>", msgs[0])
        self.assertIn("&amp;b=2", msgs[0])

        self.assertEqual(radar.find_due_event_reminders(events, {"tga-r3": t_exact.isoformat()}, t_exact), [])

        t_late = datetime(2026, 12, 7, 19, 0, tzinfo=timezone.utc)
        self.assertEqual(radar.find_due_event_reminders(events, {}, t_late), [])

    def test_real_events_json_valid(self) -> None:
        loaded = radar.load_events()
        self.assertGreaterEqual(len(loaded), 5)
        min_valid_dt = datetime(2026, 12, 16, 0, 0, tzinfo=timezone.utc)
        for ev in loaded:
            self.assertTrue(ev.get("id"))
            dt = radar.parse_dt(ev.get("post_target_utc"))
            self.assertIsNotNone(dt)
            self.assertGreaterEqual(dt, min_valid_dt, f"Expired event found in events.json: {ev.get('id')}")
            self.assertEqual(ev.get("remind_hours_before"), 5)
            self.assertTrue(str(ev.get("url", "")).startswith(("http://", "https://")))

    def test_late_echo_and_programmatic_dedup_guards(self) -> None:
        now = datetime(2026, 12, 11, 20, 0, tzinfo=timezone.utc)
        seen_titles = [
            {
                "tokens": sorted(radar.extract_topic_tokens("Metro 2039 cinematic trailer revealed at The Game Awards")),
                "source": "YouTube: Xbox",
                "first_seen_utc": (now - timedelta(hours=17)).isoformat(),
            },
            {
                "tokens": sorted(radar.extract_topic_tokens("Forza Horizon 6 Will Launch on PS5 Alongside Its First Expansion, Racers Paradise")),
                "source": "Push Square",
                "first_seen_utc": (now - timedelta(hours=16)).isoformat(),
            },
            {
                "tokens": sorted(radar.extract_topic_tokens("Star Wars Knights of the Old Republic Remake re-revealed")),
                "source": "Bluesky: Shinobi602",
                "first_seen_utc": (now - timedelta(hours=14)).isoformat(),
            },
        ]
        echo_metro, _ = radar.is_late_echo_of_seen_title("METRO 2039 - The Game Awards 2026 trailer", "", now, seen_titles)
        echo_forza, _ = radar.is_late_echo_of_seen_title("Forza Horizon 6 expansion 'Racers Paradise' announced", "", now, seen_titles)
        self.assertTrue(echo_metro)
        self.assertTrue(echo_forza)

        self_dt = now - timedelta(hours=3.9)
        self_titles = [
            {
                "tokens": sorted(radar.extract_topic_tokens("GIGABYTE teases AORUS Z990I PRO motherboard")),
                "source": "VideoCardz",
                "first_seen_utc": self_dt.isoformat(),
            }
        ]
        self_echo, _ = radar.is_late_echo_of_seen_title(
            "GIGABYTE teases AORUS Z990I PRO motherboard", "", self_dt, self_titles
        )
        self.assertFalse(self_echo)

        echo_kotor_upd, _ = radar.is_late_echo_of_seen_title(
            "Saber clarifies KOTOR Remake Game Pass inclusion was an error", "", now, seen_titles
        )
        self.assertFalse(echo_kotor_upd)

        t_goty = radar.extract_topic_tokens("GTA 6 wins Game of the Year at The Game Awards")
        t_mod = radar.extract_topic_tokens("Modders get GTA Vice City and iOS 27 running in GTA 6")
        self.assertFalse(radar.topics_match(t_goty, t_mod))

        recent_alerts = [
            {
                "topic": "kotor-remake-game-pass-clarification",
                "summary": "Saber clarifies KOTOR remake Game Pass inclusion was likely an error",
                "source": "Bluesky: Tom Warren",
                "sent_utc": (now - timedelta(minutes=30)).isoformat(),
            },
            {
                "topic": "cyberpunk-night-city-stories-netflix",
                "summary": "Netflix announces Cyberpunk Night City Stories anthology series",
                "source": "Push Square",
                "sent_utc": (now - timedelta(hours=16)).isoformat(),
            },
        ]
        items_by_id = {
            "id1": {"id": "id1", "title": "KOTOR Remake not coming to Game Pass day one"},
            "id2": {"id": "id2", "title": "Cyberpunk: Night City Stories animated anthology series announced"},
            "id3": {"id": "id3", "title": "Intel Core Ultra 9 4970K BFC spotted on Geekbench with 144MB cache"},
        }
        picks = [
            {"id": "id1", "tier": "RED", "topic_slug": "kotor-remake-game-pass-clarification"},
            {"id": "id2", "tier": "HOT", "topic_slug": "cyberpunk-night-city-stories-animated-anthology"},
            {"id": "id3", "tier": "HOT", "topic_slug": "intel-4970k-bfc-144mb-cache"},
        ]
        filtered = radar.filter_duplicate_picks(picks, items_by_id, recent_alerts)
        self.assertEqual([p["id"] for p in filtered], ["id3"])


class TestRadarV3Features(unittest.TestCase):
    # ---- Static Safety & Architectural Constraints ----

    def test_stdlib_only_and_no_sendphoto_or_viral_badges(self) -> None:
        src_path = Path(radar.__file__)
        source = src_path.read_text(encoding="utf-8")
        self.assertNotIn("sendPhoto", source)
        self.assertNotIn("sendMediaGroup", source)

        tree = ast.parse(source)
        stdlib_names = set(sys.stdlib_module_names) | {"__future__"}
        imported_roots: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported_roots.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported_roots.add(node.module.split(".")[0])
        non_stdlib = imported_roots - stdlib_names
        self.assertEqual(non_stdlib, set(), f"Non-stdlib imports found: {non_stdlib}")

        # Verify all 8 required subreddits + 7 Bluesky feeds exist in FEEDS
        reddit_subs = {f.get("subreddit") for f in radar.FEEDS if f.get("is_reddit")}
        expected_subs = {
            "GamingLeaksAndRumours", "GTA6", "Games", "PS5",
            "pcmasterrace", "nvidia", "NintendoSwitch2", "XboxSeriesX",
        }
        self.assertEqual(reddit_subs, expected_subs)
        bsky_feeds = [f for f in radar.FEEDS if f.get("is_bluesky")]
        self.assertEqual(len(bsky_feeds), 7)

    # ---- Feature 1: Reddit Cascade + Velocity + Anti-Meme Flair Filtering ----

    def test_reddit_flair_filtering_and_velocity(self) -> None:
        for noise_flair in ("Meme", "Fan Art", "Cosplay", "Humor", "Shitpost", "Question", "Screenshot"):
            self.assertTrue(radar.is_reddit_noise_post("Some post", noise_flair), noise_flair)
        self.assertTrue(radar.is_reddit_noise_post("[Meme] When GTA 6 gets delayed", ""))
        self.assertTrue(radar.is_reddit_noise_post("[Screenshot] My Switch 2 setup", "Discussion"))
        self.assertFalse(radar.is_reddit_noise_post("GTA 6 PC build spotted", "Leak"))

        for prio in ("Leak", "Rumor", "Grain of Salt", "News", "PSA", "Datamine", "Official"):
            self.assertTrue(radar.has_reddit_priority_flair("Post title", prio), prio)
        self.assertTrue(radar.has_reddit_priority_flair("[Leak] New Valve headset specs", ""))
        self.assertFalse(radar.has_reddit_priority_flair("Random discussion", "Discussion"))

        now = datetime(2026, 12, 16, 18, 0, tzinfo=timezone.utc)
        # Clamps <15 min age to 0.25h (100 upvotes at 5 min -> 400.0/hr, not 1200/hr)
        self.assertEqual(radar.compute_reddit_velocity(100, now - timedelta(minutes=5), now), 400.0)
        self.assertEqual(radar.compute_reddit_velocity(120, now - timedelta(hours=2), now), 60.0)

    def test_parse_reddit_json_posts_filtering_and_ranking(self) -> None:
        now = datetime(2026, 12, 16, 18, 0, tzinfo=timezone.utc)
        ts_1h = (now - timedelta(hours=1)).timestamp()
        raw_posts = [
            # Filtered: stickied
            {"data": {"id": "p1", "title": "Weekly thread", "stickied": True, "score": 500, "created_utc": ts_1h}},
            # Filtered: noise flair
            {"data": {"id": "p2", "title": "Funny GTA meme", "link_flair_text": "Meme", "score": 5000, "created_utc": ts_1h}},
            # Filtered: removed selftext
            {"data": {"id": "p3", "title": "Deleted leak", "link_flair_text": "Leak", "selftext": "[removed]", "score": 300, "created_utc": ts_1h}},
            # Filtered: low signal without priority flair on non-leak sub
            {"data": {"id": "p4", "title": "Just bought a PS5", "link_flair_text": "Discussion", "score": 3, "num_comments": 1, "created_utc": ts_1h}},
            # Kept: high velocity without priority flair
            {
                "data": {
                    "id": "p5",
                    "title": "PS5 Pro PSSR 2.0 firmware live now",
                    "link_flair_text": "Discussion",
                    "score": 180,
                    "num_comments": 95,
                    "created_utc": ts_1h,
                    "permalink": "/r/PS5/comments/p5/ps5_pro_pssr/",
                    "url": "https://blog.playstation.com/pssr2",
                    "is_self": False,
                }
            },
            # Kept & ranked #1: priority flair
            {
                "data": {
                    "id": "p6",
                    "title": "New Sony handheld codename leaked in SDK",
                    "link_flair_text": "Leak",
                    "score": 45,
                    "num_comments": 20,
                    "created_utc": ts_1h,
                    "permalink": "/r/PS5/comments/p6/sony_handheld/",
                    "selftext": "Detailed SDK string references 16GB unified memory.",
                    "is_self": True,
                }
            },
        ]
        parsed = radar.parse_reddit_json_posts(raw_posts, "PS5", tier=1, now_utc=now)
        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed[0]["source"], "Reddit: r/PS5")
        self.assertTrue(parsed[0]["is_reddit"])
        # Priority flair ranked before non-priority high-velocity post
        self.assertIn("Sony handheld", parsed[0]["title"])
        self.assertEqual(parsed[0]["engagement"]["velocity"], 45.0)
        self.assertNotIn("external_url", parsed[0])
        # Second item keeps external article URL
        self.assertIn("PS5 Pro PSSR 2.0", parsed[1]["title"])
        self.assertEqual(parsed[1]["external_url"], "https://blog.playstation.com/pssr2")

    def test_reddit_cascade_falls_back_to_arctic_shift_on_403_and_respects_304(self) -> None:
        now_ts = int(datetime.now(timezone.utc).timestamp()) - 1800
        arctic_payload = json.dumps({
            "data": [
                {
                    "id": "arc1",
                    "title": "GTA 6 Online beta files discovered in launcher",
                    "link_flair_text": "Datamine",
                    "score": 85,
                    "num_comments": 40,
                    "created_utc": now_ts,
                    "permalink": "/r/GTA6/comments/arc1/gta6_online/",
                    "selftext": "New strings found in Rockstar Launcher manifest.",
                    "is_self": True,
                }
            ]
        })

        seen_urls: list[str] = []

        def fake_urlopen(req, timeout=10):
            url = req.full_url
            seen_urls.append(url)
            if "old.reddit.com" in url:
                raise _http_error(url, 403, "Blocked")
            if "www.reddit.com" in url:
                raise _http_error(url, 429, "Rate Limited")
            if "arctic-shift.photon-reddit.com" in url:
                return _FakeHTTPResponse(arctic_payload)
            raise AssertionError(f"Unexpected URL: {url}")

        feed = {"name": "Reddit: r/GTA6", "subreddit": "GTA6", "tier": 1, "is_reddit": True}
        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            items = radar.fetch_reddit_feed(feed)

        self.assertEqual(len(items), 1)
        self.assertTrue(items[0]["is_reddit"])
        self.assertEqual(items[0]["source"], "Reddit: r/GTA6")
        self.assertIn("GTA 6 Online beta", items[0]["title"])
        self.assertTrue(any("old.reddit.com" in u for u in seen_urls))
        self.assertTrue(any("www.reddit.com" in u for u in seen_urls))
        self.assertTrue(any("arctic-shift.photon-reddit.com" in u for u in seen_urls))

        # Test Stage 2 HTTP 304 short-circuit (must NOT fall through to Arctic Shift)
        arctic_hit = False

        def fake_urlopen_304(req, timeout=10):
            nonlocal arctic_hit
            url = req.full_url
            if "old.reddit.com" in url:
                raise _http_error(url, 403, "Blocked")
            if "www.reddit.com" in url:
                raise _http_error(url, 304, "Not Modified")
            if "arctic-shift" in url:
                arctic_hit = True
            raise AssertionError(f"Unexpected URL: {url}")

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen_304):
            res_304 = radar.fetch_reddit_feed(feed, feed_cache={"https://www.reddit.com/r/GTA6/hot.rss": {"etag": '"e1"'}})
        self.assertEqual(res_304, [])
        self.assertFalse(arctic_hit)

    def test_parse_reddit_rss_entries_filters_noise_and_extracts_flair(self) -> None:
        xml_bytes = b"""<?xml version="1.0" encoding="UTF-8"?>
        <feed xmlns="http://www.w3.org/2005/Atom">
          <entry>
            <title>Hilarious GTA meme</title>
            <link href="https://www.reddit.com/r/GTA6/comments/1/meme/"/>
            <category term="Meme" label="Meme"/>
            <content type="html">&lt;p&gt;Lol&lt;/p&gt;</content>
            <updated>2026-12-16T17:00:00+00:00</updated>
          </entry>
          <entry>
            <title>Rockstar registers new GTA 6 domain</title>
            <link href="https://www.reddit.com/r/GTA6/comments/2/domain/"/>
            <category term="News" label="News"/>
            <content type="html">&lt;p&gt;Domain registered today. submitted by /u/alice [link] [comments]&lt;/p&gt;</content>
            <updated>2026-12-16T17:30:00+00:00</updated>
          </entry>
        </feed>"""
        parsed = radar.parse_reddit_rss_entries(xml_bytes, "GTA6", tier=1)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["flair"], "News")
        self.assertTrue(parsed[0]["is_reddit"])
        self.assertNotIn("submitted by", parsed[0]["summary"])

    # ---- Feature 2: Bluesky AppView JSON + Quote Posts + RSS Fallback ----

    def test_bluesky_appview_quote_post_and_record_with_media_and_engagement(self) -> None:
        payload = {
            "feed": [
                {
                    "post": {
                        "uri": "at://did:plc:abc/app.bsky.feed.post/3ktest1",
                        "author": {"handle": "jasonschreier.bsky.social"},
                        "likeCount": 1450,
                        "repostCount": 420,
                        "replyCount": 95,
                        "record": {
                            "text": "Confirmed: Rockstar delayed GTA 6 PC build testing to spring.",
                            "createdAt": "2026-12-16T17:20:00Z",
                        },
                        "embed": {
                            "$type": "app.bsky.embed.recordWithMedia#view",
                            "record": {
                                "record": {
                                    "$type": "app.bsky.embed.record#viewRecord",
                                    "author": {"handle": "rockstargames.com"},
                                    "value": {"text": "Official update on GTA 6 roadmap coming next week."},
                                }
                            },
                            "media": {
                                "$type": "app.bsky.embed.external#view",
                                "external": {
                                    "uri": "https://www.bloomberg.com/news/gta6-pc",
                                    "title": "Rockstar GTA 6 PC Update",
                                    "description": "Inside sources share schedule details.",
                                },
                            },
                        },
                    }
                },
                {
                    # Should be filtered when filter_mode="no_deals"
                    "post": {
                        "uri": "at://did:plc:abc/app.bsky.feed.post/3kdeal",
                        "author": {"handle": "wario64.bsky.social"},
                        "likeCount": 10,
                        "repostCount": 2,
                        "replyCount": 1,
                        "record": {
                            "text": "PS5 DualSense controller is $49 on Amazon https://amzn.to/deal",
                            "createdAt": "2026-12-16T17:10:00Z",
                        },
                    }
                },
            ]
        }
        items = radar.parse_bluesky_appview_feed(payload, "Bluesky: Jason Schreier", tier=0, filter_mode="no_deals")
        self.assertEqual(len(items), 1)
        it = items[0]
        self.assertTrue(it["is_bluesky"])
        self.assertFalse(it["is_reddit"])
        self.assertEqual(it["link"], "https://bsky.app/profile/jasonschreier.bsky.social/post/3ktest1")
        self.assertIn("[Quoted @rockstargames.com]: Official update on GTA 6 roadmap", it["full_text"])
        self.assertIn("[Bluesky engagement: 1450 likes, 420 reposts, 95 replies]", it["summary"])
        self.assertEqual(it["engagement"], {"likes": 1450, "reposts": 420, "replies": 95})
        self.assertEqual(it["external_url"], "https://www.bloomberg.com/news/gta6-pc")

    def test_bluesky_falls_back_to_rss_when_appview_fails(self) -> None:
        rss_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel><item>
          <description>Breaking: Valve announces Steam Deck 2 devkits shipping</description>
          <link>https://bsky.app/profile/shinobi602.bsky.social/post/3krss1</link>
          <pubDate>Wed, 16 Dec 2026 17:00:00 +0000</pubDate>
        </item></channel></rss>"""

        def fake_urlopen(req, timeout=15):
            if "public.api.bsky.app" in req.full_url:
                raise _http_error(req.full_url, 503, "Service Unavailable")
            if "bsky.app/profile/shinobi602.bsky.social/rss" in req.full_url:
                return _FakeHTTPResponse(rss_xml)
            raise AssertionError(f"Unexpected URL: {req.full_url}")

        feed = {
            "name": "Bluesky: Shinobi602",
            "url": "https://bsky.app/profile/shinobi602.bsky.social/rss",
            "bsky_handle": "shinobi602.bsky.social",
            "tier": 0,
            "is_bluesky": True,
        }
        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            items = radar.fetch_bluesky_feed(feed)
        self.assertEqual(len(items), 1)
        self.assertIn("Steam Deck 2 devkits", items[0]["title"])
        self.assertTrue(items[0]["is_bluesky"])

    # ---- Feature 3: Jina Reader 403 Fallback ----

    def test_fetch_article_text_falls_back_to_jina_reader_on_403_and_short_body(self) -> None:
        jina_body = (
            "Title: Exclusive RTX 5090 Ti Benchmarks\n"
            "URL Source: https://example-tech.com/rtx\n\n"
            "Markdown Content:\n"
            "![Banner](https://example-tech.com/img.png)\n"
            "## Key Performance Findings\n"
            + ("Testing shows a 24% frame-time reduction at 4K native with ray tracing enabled across 12 AAA titles. " * 5)
            + "\nCookie policy settings\n"
        )
        captured_jina_headers: dict[str, str] = {}

        def fake_urlopen_403(req, timeout=10):
            if req.full_url.startswith("https://r.jina.ai/"):
                captured_jina_headers.update(dict(req.header_items()))
                return _FakeHTTPResponse(jina_body, headers={"Content-Type": "text/plain"})
            raise _http_error(req.full_url, 403, "Cloudflare Forbidden")

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen_403):
            text = radar.fetch_article_text("https://example-tech.com/rtx")

        self.assertIn("24% frame-time reduction", text)
        self.assertNotIn("Banner", text)
        self.assertNotIn("Cookie policy", text)
        self.assertEqual(captured_jina_headers.get("Accept"), "text/plain")

        # Also falls back when direct HTML yields <260 chars (e.g. JS-only Cloudflare shell)
        def fake_urlopen_short(req, timeout=10):
            if req.full_url.startswith("https://r.jina.ai/"):
                return _FakeHTTPResponse(jina_body, headers={"Content-Type": "text/plain"})
            return _FakeHTTPResponse("<html><body><p>Just a moment...</p></body></html>", headers={"Content-Type": "text/html"})

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen_short):
            text2 = radar.fetch_article_text("https://example-tech.com/rtx-js")
        self.assertIn("24% frame-time reduction", text2)

        # Skips blocked hosts completely
        self.assertEqual(radar.fetch_article_text("https://www.youtube.com/watch?v=123"), "")
        self.assertEqual(radar.fetch_article_text("https://www.reddit.com/r/GTA6/comments/1/x/"), "")

        # Regression: HTTP 200 non-HTML/non-text Content-Type (e.g. image/jpeg) must NOT hit Jina Reader
        jina_called_for_image = False

        def fake_urlopen_img(req, timeout=10):
            nonlocal jina_called_for_image
            if req.full_url.startswith("https://r.jina.ai/"):
                jina_called_for_image = True
                return _FakeHTTPResponse(jina_body, headers={"Content-Type": "text/plain"})
            return _FakeHTTPResponse(b"\xff\xd8\xff\xe0", headers={"Content-Type": "image/jpeg"})

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen_img):
            img_res = radar.fetch_article_text("https://i.imgur.com/sample.jpg")
        self.assertEqual(img_res, "")
        self.assertFalse(jina_called_for_image)

    # ---- Feature 4: Gemini Search Grounding Fact-Check Gate ----

    def test_extract_json_object_and_grounded_request_payload_no_response_mime_type(self) -> None:
        raw_prose = 'Here is the verified result:\n```json\n{"verdict": "CONFIRMED", "verification_ru": "✅ Подтверждено"}\n```\nHope this helps.'
        parsed = radar.extract_json_object(raw_prose)
        self.assertEqual(parsed, {"verdict": "CONFIRMED", "verification_ru": "✅ Подтверждено"})

        captured_payload: dict = {}

        def fake_urlopen(req, timeout=35):
            captured_payload.update(json.loads(req.data.decode("utf-8")))
            resp_obj = {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {"text": 'Result: {"verdict": "CONFIRMED", "verification_ru": "✅ Подтверждено"}'}
                            ]
                        }
                    }
                ]
            }
            return _FakeHTTPResponse(json.dumps(resp_obj))

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            res, model = radar.call_gemini_grounded_json("fake-key", "Verify claim")

        self.assertEqual(res["verdict"], "CONFIRMED")
        self.assertIsNotNone(model)
        self.assertEqual(captured_payload.get("tools"), [{"google_search": {}}])
        self.assertNotIn("responseMimeType", captured_payload.get("generationConfig", {}))

    def test_fact_check_gate_runs_only_on_red_and_reddit_and_drops_debunked(self) -> None:
        now = datetime(2026, 12, 16, 18, 0, tzinfo=timezone.utc)
        enriched = [
            {
                "tier": "HOT",
                "topic_slug": "hot-rss-item",
                "source": "VideoCardz",
                "title": "Normal GPU driver release",
                "url": "https://videocardz.com/driver",
                "full_text": "Standard driver release notes.",
                "is_reddit": False,
            },
            {
                "tier": "RED",
                "topic_slug": "fake-gta-delay",
                "source": "Insider Gaming",
                "title": "Fake hoax GTA 6 canceled",
                "url": "https://insider-gaming.com/hoax",
                "full_text": "Claimed cancellation.",
                "is_reddit": False,
            },
            {
                "tier": "HOT",
                "topic_slug": "reddit-switch2-leak",
                "source": "Reddit: r/GamingLeaksAndRumours",
                "title": "Switch 2 clock speeds leaked",
                "url": "https://www.reddit.com/r/GamingLeaksAndRumours/comments/1/s2/",
                "full_text": "1007 MHz docked.",
                "is_reddit": True,
            },
        ]
        called_labels: list[str] = []

        def fake_grounded(api_key, prompt, label="", preferred_model=None):
            called_labels.append(label)
            if "fake-gta-delay" in label:
                return ({"verdict": "DROP", "reason_en": "Proven April Fools hoax"}, "gemini-3.5-flash")
            return (
                {
                    "verdict": "CONFIRMED",
                    "reason_en": "Corroborated by Digital Foundry",
                    "verification_ru": "✅ Подтверждено (Digital Foundry)",
                    "corrected_facts": "Docked GPU runs at 1007 MHz; handheld at 561 MHz.",
                    "primary_url": "https://www.eurogamer.net/digitalfoundry-switch2",
                },
                "gemini-3.5-flash",
            )

        with mock.patch.object(radar, "call_gemini_grounded_json", side_effect=fake_grounded):
            out = radar.fact_check_enriched_picks("fake-key", enriched, now)

        # Must NOT have fact-checked the non-Reddit HOT item
        self.assertEqual(len(called_labels), 2)
        self.assertTrue(all("hot-rss-item" not in lbl for lbl in called_labels))
        # Fake RED item dropped; HOT RSS + verified Reddit kept
        self.assertEqual([x["topic_slug"] for x in out], ["hot-rss-item", "reddit-switch2-leak"])
        self.assertEqual(out[1]["verification_ru"], "✅ Подтверждено (Digital Foundry)")
        self.assertEqual(out[1]["primary_url"], "https://www.eurogamer.net/digitalfoundry-switch2")
        self.assertIn("[Fact-Check Verified Context]: Docked GPU runs at 1007 MHz", out[1]["full_text"])

        # Graceful fallback when BOTH Grounding and RSS standard-JSON fallback fail -> passes through safely
        with (
            mock.patch.object(radar, "call_gemini_grounded_json", return_value=(None, None)),
            mock.patch.object(radar, "fetch_google_news_rss", return_value=[]),
            mock.patch.object(radar, "call_gemini_json", return_value=(None, None)),
        ):
            fallback_out = radar.fact_check_enriched_picks("fake-key", enriched, now)
        self.assertEqual(len(fallback_out), 3)

    def test_google_news_rss_parser_and_fact_check_rss_fallback(self) -> None:
        sample_rss = b"""<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel>
          <item>
            <title>Rockstar confirms GTA 6 PC build - Bloomberg</title>
            <link>https://news.google.com/rss/articles/CBMi123</link>
            <pubDate>Wed, 16 Dec 2026 17:30:00 GMT</pubDate>
            <source url="https://www.bloomberg.com">Bloomberg</source>
          </item>
          <item>
            <title>Rockstar confirms GTA 6 PC build - Bloomberg</title>
            <link>https://news.google.com/rss/articles/CBMiDUP</link>
            <pubDate>Wed, 16 Dec 2026 17:30:00 GMT</pubDate>
            <source url="https://www.bloomberg.com">Bloomberg</source>
          </item>
          <item>
            <title>GTA 6 PC build corroborated by Eurogamer</title>
            <link>https://news.google.com/rss/articles/CBMi456</link>
            <pubDate>Wed, 16 Dec 2026 17:45:00 GMT</pubDate>
            <source url="https://www.eurogamer.net">Eurogamer</source>
          </item>
        </channel></rss>"""

        with mock.patch("urllib.request.urlopen", return_value=_FakeHTTPResponse(sample_rss)):
            hits = radar.fetch_google_news_rss("GTA 6 PC build", max_items=5)
        self.assertEqual(len(hits), 2)
        self.assertEqual(hits[0]["source"], "Bloomberg")
        self.assertEqual(hits[0]["source_url"], "https://www.bloomberg.com")
        self.assertTrue(hits[0]["published_utc"].startswith("2026-12-16T17:30:00"))

        q = radar.build_fact_check_search_query("[Leak] Rockstar confirms GTA 6 PC build https://x.com/foo")
        self.assertNotIn("[Leak]", q)
        self.assertNotIn("https://", q)
        self.assertIn("Rockstar confirms GTA 6 PC build", q)

        # Simulate grounded 429 -> Google News RSS + local corroboration -> standard call_gemini_json
        now = datetime(2026, 12, 16, 18, 0, tzinfo=timezone.utc)
        enriched = [
            {
                "tier": "RED",
                "topic_slug": "gta6-pc-build",
                "source": "Reddit: r/GTA6",
                "title": "Rockstar confirms GTA 6 PC build testing",
                "url": "https://www.reddit.com/r/GTA6/comments/1/pc/",
                "full_text": "Internal launcher strings mention PC build.",
                "is_reddit": True,
            },
            {
                "tier": "RED",
                "topic_slug": "fake-half-life-3-hoax",
                "source": "Reddit: r/GamingLeaksAndRumours",
                "title": "Half-Life 3 cancelled forever hoax",
                "url": "https://www.reddit.com/r/GamingLeaksAndRumours/comments/2/hl3/",
                "full_text": "Claimed cancellation.",
                "is_reddit": True,
            },
        ]
        context_items = [
            # Same source -> must be ignored by _find_local_corroboration
            {
                "title": "Rockstar confirms GTA 6 PC build testing",
                "source": "Reddit: r/GTA6",
                "url": "https://www.reddit.com/r/GTA6/comments/1/pc/",
                "published_utc": now.isoformat(),
            },
            # Different corroborating source -> must be included
            {
                "title": "Rockstar confirms GTA 6 PC build testing internally",
                "source": "Bluesky: Jason Schreier",
                "url": "https://bsky.app/profile/jasonschreier.bsky.social/post/555",
                "published_utc": now.isoformat(),
            },
        ]
        rss_queries_seen: list[str] = []
        prompts_seen: list[str] = []

        def fake_gnews(query, max_items=8):
            rss_queries_seen.append(query)
            return hits[:max_items]

        def fake_std_gemini(api_key, prompt, label="", preferred_model=None):
            prompts_seen.append(prompt)
            if "fake-half-life-3-hoax" in label:
                return ({"verdict": "DROP", "reason_en": "Debunked hoax in Google News"}, "gemini-3.5-flash-lite")
            return (
                {
                    "verdict": "CONFIRMED",
                    "reason_en": "Corroborated by Bloomberg and Jason Schreier",
                    "verification_ru": "✅ Подтверждено (Bloomberg, Jason Schreier)",
                    "corrected_facts": "PC build confirmed in internal QA.",
                    "primary_url": "https://news.google.com/rss/articles/redirect-must-be-stripped",
                },
                "gemini-3.5-flash-lite",
            )

        with (
            mock.patch.object(radar, "call_gemini_grounded_json", return_value=(None, None)),
            mock.patch.object(radar, "fetch_google_news_rss", side_effect=fake_gnews),
            mock.patch.object(radar, "call_gemini_json", side_effect=fake_std_gemini),
        ):
            res = radar.fact_check_enriched_picks("fake-key", enriched, now, context_items=context_items)

        self.assertEqual([x["topic_slug"] for x in res], ["gta6-pc-build"])
        self.assertEqual(res[0]["verification_ru"], "✅ Подтверждено (Bloomberg, Jason Schreier)")
        # news.google.com redirect must be stripped from primary_url
        self.assertNotIn("primary_url", res[0])
        # Both primary query and debunk query ran for each pick
        self.assertTrue(any("fake OR debunked OR hoax" in q for q in rss_queries_seen))
        # Local corroboration from Jason Schreier injected into prompt
        self.assertIn("Bluesky: Jason Schreier", prompts_seen[0])

    def test_sync_events_calendar_rss_fallback_and_grounded_models_policy(self) -> None:
        now = datetime(2026, 12, 16, 18, 0, tzinfo=timezone.utc)
        existing = [
            {
                "id": "existing-ev",
                "title_ru": "Существующее событие",
                "post_target_utc": (now + timedelta(days=5)).isoformat(),
                "remind_hours_before": 5,
                "angle_ru": "Angle",
                "visual_ru": "Visual",
                "url": "https://example.com/ev",
            }
        ]
        brief_pool = [
            {
                "title": "PlayStation State of Play scheduled for January 15, 2027",
                "source": "PlayStation Blog",
                "summary": "Sony officially confirmed a 40-minute showcase.",
                "url": "https://blog.playstation.com/state-of-play-jan-2027/",
            }
        ]
        web_hits = [
            {
                "title": "PlayStation State of Play set for January 15, 2027 - IGN",
                "source": "IGN",
                "source_url": "https://www.ign.com",
                "published_utc": now.isoformat(),
                "link": "https://news.google.com/rss/articles/CBMiSOP",
            }
        ]
        fallback_response = {
            "events": [
                {
                    "id": "playstation-state-of-play-jan-2027",
                    "title_ru": "PlayStation State of Play (40 минут показов)",
                    "post_target_utc": (now + timedelta(days=30)).isoformat(),
                    "remind_hours_before": 5,
                    "angle_ru": "Новый 40-минутный показ PS5 и PS5 Pro",
                    "visual_ru": "Постер State of Play",
                    "url": "https://news.google.com/rss/articles/should-strip",
                }
            ]
        }

        # Prompts must explicitly forbid small/obscure indie releases
        p_grounded = radar.build_events_sync_prompt(existing, [], now)
        p_rss = radar.build_events_sync_rss_prompt(existing, [], brief_pool, web_hits, now)
        self.assertIn("STRICTLY FORBIDDEN", p_grounded)
        self.assertIn("indie", p_grounded.lower())
        self.assertIn("STRICTLY FORBIDDEN", p_rss)
        self.assertIn("indie", p_rss.lower())

        with (
            mock.patch.object(radar, "call_gemini_grounded_json", return_value=(None, None)),
            mock.patch.object(radar, "fetch_upcoming_events_web_news", return_value=web_hits),
            mock.patch.object(radar, "call_gemini_json", return_value=(fallback_response, "gemini-3.5-flash-lite")),
        ):
            merged, changed, sync_ok = radar.sync_events_calendar(
                "fake-key", existing, [], now, dry_run=True, brief_pool=brief_pool
            )

        self.assertTrue(sync_ok)
        self.assertTrue(changed)
        self.assertEqual(len(merged), 2)
        added = [e for e in merged if e["id"] == "playstation-state-of-play-jan-2027"][0]
        self.assertEqual(added["remind_hours_before"], 5)
        self.assertEqual(added["url"], "")

        # When BOTH grounded and RSS fallback fail -> sync_ok must be False
        with (
            mock.patch.object(radar, "call_gemini_grounded_json", return_value=(None, None)),
            mock.patch.object(radar, "fetch_upcoming_events_web_news", return_value=[]),
            mock.patch.object(radar, "call_gemini_json", return_value=(None, None)),
        ):
            _, _, sync_ok_fail = radar.sync_events_calendar("fake-key", existing, [], now, dry_run=True)
        self.assertFalse(sync_ok_fail)

        # Verify call_gemini_grounded_json tries ONLY GEMINI_MODELS (no deprecated gemini-2.5-flash 404)
        models_tried: list[str] = []

        def fake_all_429(req, timeout=35):
            models_tried.append(req.full_url)
            raise _http_error(req.full_url, 429, "Quota exceeded", b"RESOURCE_EXHAUSTED")

        with mock.patch("urllib.request.urlopen", side_effect=fake_all_429):
            g_res, g_model = radar.call_gemini_grounded_json("fake-key", "test")
        self.assertIsNone(g_res)
        self.assertIsNone(g_model)
        self.assertEqual(len(models_tried), len(radar.GEMINI_MODELS))
        self.assertTrue(all("gemini-2.5-flash" not in u for u in models_tried))

        fast_fail_calls = 0

        def fake_bad_key(req, timeout=35):
            nonlocal fast_fail_calls
            fast_fail_calls += 1
            raise _http_error(req.full_url, 400, "Bad Request", b'{"error": {"message": "API key not valid"}}')

        with mock.patch("urllib.request.urlopen", side_effect=fake_bad_key):
            bad_res, bad_model = radar.call_gemini_grounded_json("bad-key", "test")
        self.assertIsNone(bad_res)
        self.assertIsNone(bad_model)
        self.assertEqual(fast_fail_calls, 1)

    # ---- Feature 5: Self-Updating events.json Prune / Dedup / Validation ----

    def test_events_prune_dedup_validation_and_sync_interval(self) -> None:
        now = datetime(2026, 12, 16, 18, 0, tzinfo=timezone.utc)
        existing = [
            {
                "id": "expired-old-event",
                "title_ru": "Старое событие (72ч назад)",
                "post_target_utc": (now - timedelta(hours=72)).isoformat(),
                "remind_hours_before": 5,
                "angle_ru": "Old",
                "visual_ru": "Old",
                "url": "https://example.com/old",
            },
            {
                "id": "nintendo-eshop-anti-slop",
                "title_ru": "Новые анти-slop правила Nintendo eShop",
                "post_target_utc": (now + timedelta(days=20)).isoformat(),
                "remind_hours_before": 3,  # Must be normalized to 5
                "angle_ru": "Rules",
                "visual_ru": "Card",
                "url": "https://nintendo.com/rules",
            },
        ]
        candidates = [
            # Duplicate by topic within 7 days -> dropped
            {
                "id": "eshop-anti-slop-dup",
                "title_ru": "Анти-slop правила Nintendo eShop вступают в силу",
                "post_target_utc": (now + timedelta(days=21)).isoformat(),
                "remind_hours_before": 5,
                "angle_ru": "Dup",
                "visual_ru": "Dup",
                "url": "https://example.com/dup",
            },
            # Invalid date -> dropped
            {
                "id": "bad-date",
                "title_ru": "Bad Date Event",
                "post_target_utc": "not-a-timestamp",
                "remind_hours_before": 5,
            },
            # Too far in future (>75 days) -> dropped
            {
                "id": "far-future",
                "title_ru": "GTA 7 Release",
                "post_target_utc": (now + timedelta(days=120)).isoformat(),
                "remind_hours_before": 5,
            },
            # Valid new event with bad non-http URL -> kept, URL sanitized to ""
            {
                "id": "xbox-dev-direct-2027",
                "title_ru": "Xbox Developer Direct 2027",
                "post_target_utc": (now + timedelta(days=10)).isoformat(),
                "remind_hours_before": 12,
                "angle_ru": "Showcase",
                "visual_ru": "Stream",
                "url": "javascript:alert(1)",
            },
        ]
        merged = radar.prune_and_merge_events(existing, candidates, now, max_events=25)
        self.assertEqual([e["id"] for e in merged], ["xbox-dev-direct-2027", "nintendo-eshop-anti-slop"])
        for ev in merged:
            self.assertEqual(ev["remind_hours_before"], 5)
        self.assertEqual(merged[0]["url"], "")

        # Cap at max_events
        many = [
            {
                "id": f"unique-event-{i}-alpha-{i * 17}",
                "title_ru": f"Unique Release Alpha{i} Beta{i * 3}",
                "post_target_utc": (now + timedelta(days=1, hours=i)).isoformat(),
                "remind_hours_before": 5,
                "url": f"https://example.com/{i}",
            }
            for i in range(35)
        ]
        capped = radar.prune_and_merge_events([], many, now, max_events=25)
        self.assertEqual(len(capped), 25)

        # 24h sync interval check
        self.assertTrue(radar.should_sync_events("", now))
        self.assertFalse(radar.should_sync_events((now - timedelta(hours=12)).isoformat(), now))
        self.assertTrue(radar.should_sync_events((now - timedelta(hours=25)).isoformat(), now))
        self.assertTrue(radar.should_sync_events((now - timedelta(hours=1)).isoformat(), now, force=True))

        # Regression: sync_events_calendar without api_key returns sync_ok=False while still pruning expired events
        merged_nokey, changed_nokey, sync_ok_nokey = radar.sync_events_calendar(
            "", existing, [], now, dry_run=True
        )
        self.assertFalse(sync_ok_nokey)
        self.assertTrue(changed_nokey)
        self.assertEqual([e["id"] for e in merged_nokey], ["nintendo-eshop-anti-slop"])

        # Regression: Arctic Shift HTTP 422 retries with narrower 12h `after` window
        arctic_urls: list[str] = []
        now_ts = int(now.timestamp()) - 1800

        def fake_arctic_422(req, timeout=10):
            arctic_urls.append(req.full_url)
            if len(arctic_urls) == 1:
                raise _http_error(req.full_url, 422, "Unprocessable Entity")
            return _FakeHTTPResponse(
                json.dumps(
                    {
                        "data": [
                            {
                                "id": "pcmr1",
                                "title": "NVIDIA RTX 5090 driver hotfix benchmark",
                                "link_flair_text": "News",
                                "score": 200,
                                "num_comments": 50,
                                "created_utc": now_ts,
                                "permalink": "/r/pcmasterrace/comments/pcmr1/rtx/",
                                "is_self": True,
                            }
                        ]
                    }
                )
            )

        with mock.patch("urllib.request.urlopen", side_effect=fake_arctic_422), mock.patch("time.sleep"):
            retried = radar._fetch_reddit_arctic_shift("pcmasterrace", 2, now)
        self.assertIsNotNone(retried)
        self.assertEqual(len(retried), 1)
        self.assertEqual(len(arctic_urls), 2)
        self.assertIn(f"after={int(now.timestamp()) - 48 * 3600}", arctic_urls[0])
        self.assertIn(f"after={int(now.timestamp()) - 12 * 3600}", arctic_urls[1])

    # ---- Feature 6: brief_pool 24h Persistence & Schema Alignment ----

    def test_brief_pool_24h_persistence_and_worker_schema_alignment(self) -> None:
        now = datetime.now(timezone.utc)
        existing_pool = [
            {
                "id": "stale-26h",
                "title": "Expired entry",
                "source": "VGC",
                "url": "https://example.com/stale",
                "summary": "Too old",
                "published_utc": (now - timedelta(hours=26)).isoformat(),
                "tier": "T2",
                "is_alert": False,
                "is_reddit": False,
                "engagement": {},
            },
            {
                "id": "raw-to-upgrade",
                "title": "Raw title before alert",
                "source": "Reddit: r/GTA6",
                "url": "https://www.reddit.com/r/GTA6/comments/abc/gta6/",
                "summary": "Raw summary",
                "published_utc": (now - timedelta(hours=2)).isoformat(),
                "tier": "T1",
                "is_alert": False,
                "is_reddit": True,
                "engagement": {"score": 500, "comments": 120, "velocity": 250.0},
            },
        ]
        fresh_items = [
            {
                "id": "bsky-fresh",
                "title": "Schreier confirms studio closure",
                "source": "Bluesky: Jason Schreier",
                "link": "https://bsky.app/profile/jasonschreier.bsky.social/post/999",
                "summary": "Multiple sources confirm closure.",
                "published_dt": now - timedelta(hours=1),
                "tier": 0,
                "is_reddit": False,
                "engagement": {"likes": 900, "reposts": 300, "replies": 40},
            }
        ]
        sent_alerts = [
            {
                "tier": "RED",
                "topic_slug": "gta6-pc-confirmed",
                "headline_ru": "GTA 6 на ПК подтверждена",
                "facts_ru": "Rockstar обновила лаунчер с упоминанием ПК-билда.",
                "source": "Reddit: r/GTA6",
                "url": "https://www.reddit.com/r/GTA6/comments/abc/gta6/",
                "verification_ru": "✅ Подтверждено",
                "is_reddit": True,
            }
        ]
        eng_map = {
            "https://www.reddit.com/r/GTA6/comments/abc/gta6/": {"score": 500, "comments": 120, "velocity": 250.0}
        }
        updated = radar.update_brief_pool(existing_pool, sent_alerts, fresh_items, now, engagement_by_url=eng_map)
        self.assertEqual(len(updated), 2)
        by_url = {e["url"]: e for e in updated}
        self.assertNotIn("https://example.com/stale", by_url)

        upgraded = by_url["https://www.reddit.com/r/GTA6/comments/abc/gta6/"]
        self.assertTrue(upgraded["is_alert"])
        self.assertTrue(upgraded["is_reddit"])
        self.assertEqual(upgraded["tier"], "RED")
        self.assertEqual(upgraded["verification_ru"], "✅ Подтверждено")
        self.assertEqual(upgraded["engagement"]["velocity"], 250.0)
        # Verify exact #5 schema keys expected by worker/worker.js
        required_keys = {"id", "title", "source", "url", "summary", "published_utc", "tier", "is_alert", "is_reddit", "engagement"}
        for rec in updated:
            self.assertTrue(required_keys.issubset(rec.keys()))

        # Persist and reload via save_state / load_full_state
        orig_path = radar.STATE_PATH
        try:
            with tempfile.TemporaryDirectory() as td:
                radar.STATE_PATH = Path(td) / "seen.json"
                radar.save_state(
                    {"k1": now.isoformat()},
                    [],
                    {},
                    [],
                    brief_pool=updated,
                    feed_cache={"https://example.com/feed": {"etag": '"v1"', "last_modified": "Wed, 16 Dec 2026 17:00:00 GMT"}},
                    last_events_sync_utc=now.isoformat(),
                )
                loaded = radar.load_full_state()
                self.assertEqual(len(loaded["brief_pool"]), 2)
                self.assertEqual(loaded["feed_cache"]["https://example.com/feed"]["etag"], '"v1"')
                self.assertEqual(loaded["last_events_sync_utc"], now.isoformat())
        finally:
            radar.STATE_PATH = orig_path

    # ---- Feature 7: ETag / Last-Modified Conditional Caching & HTTP 304 ----

    def test_xml_feed_etag_last_modified_and_304_cache(self) -> None:
        feed = {"name": "VideoCardz", "url": "https://videocardz.com/rss-feed", "tier": 1}
        rss_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel><item>
          <title>RTX 5080 Super specs leak</title>
          <link>https://videocardz.com/newz/rtx-5080-super</link>
          <description>24GB GDDR7 confirmed.</description>
          <pubDate>Wed, 16 Dec 2026 17:00:00 +0000</pubDate>
        </item></channel></rss>"""

        feed_cache: dict[str, dict[str, str]] = {}
        request_headers_seen: list[dict[str, str]] = []

        def fake_urlopen(req, timeout=15):
            hdrs = {k.lower(): v for k, v in req.header_items()}
            request_headers_seen.append(hdrs)
            if len(request_headers_seen) == 1:
                return _FakeHTTPResponse(
                    rss_xml,
                    headers={"ETag": '"vc-etag-42"', "Last-Modified": "Wed, 16 Dec 2026 17:05:00 GMT"},
                )
            raise _http_error(req.full_url, 304, "Not Modified")

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            first = radar.fetch_xml_feed(feed, feed_cache=feed_cache)
            second = radar.fetch_xml_feed(feed, feed_cache=feed_cache)

        self.assertEqual(len(first), 1)
        self.assertEqual(feed_cache[feed["url"]]["etag"], '"vc-etag-42"')
        self.assertEqual(feed_cache[feed["url"]]["last_modified"], "Wed, 16 Dec 2026 17:05:00 GMT")
        self.assertEqual(request_headers_seen[1].get("if-none-match"), '"vc-etag-42"')
        self.assertEqual(request_headers_seen[1].get("if-modified-since"), "Wed, 16 Dec 2026 17:05:00 GMT")
        self.assertEqual(second, [])

    # ---- Feature 8: Persistent Telegram Keyboard Payload ----

    def test_send_telegram_attaches_persistent_keyboard_and_retries_plain_on_400(self) -> None:
        sent_payloads: list[dict] = []

        def fake_urlopen(req, timeout=20):
            self.assertTrue(req.full_url.endswith("/sendMessage"))
            body = json.loads(req.data.decode("utf-8"))
            sent_payloads.append(body)
            if len(sent_payloads) == 1:
                raise _http_error(req.full_url, 400, "Bad Request", b"can't parse entities")
            return _FakeHTTPResponse(json.dumps({"ok": True}))

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            radar.send_telegram("bot-tok", "12345", "<b>Alert &amp; test</b>")

        self.assertEqual(len(sent_payloads), 2)
        expected_kb = {
            "keyboard": [[{"text": "📋 Бриф (16ч)"}, {"text": "📅 Календарь"}]],
            "resize_keyboard": True,
            "is_persistent": True,
        }
        self.assertEqual(sent_payloads[0]["parse_mode"], "HTML")
        self.assertEqual(sent_payloads[0]["reply_markup"], expected_kb)
        self.assertNotIn("parse_mode", sent_payloads[1])
        self.assertEqual(sent_payloads[1]["text"], "Alert & test")
        self.assertEqual(sent_payloads[1]["reply_markup"], expected_kb)

    # ---- Feature 9: --brief / --calendar Formatting & CLI Flags ----

    def test_cli_flags_brief_and_calendar_formatting(self) -> None:
        args_b = radar.parse_cli_args(["--brief"])
        self.assertTrue(args_b.brief)
        self.assertFalse(args_b.calendar)
        self.assertFalse(args_b.update_events)

        args_c = radar.parse_cli_args(["--calendar"])
        self.assertTrue(args_c.calendar)

        args_u = radar.parse_cli_args(["--update-events"])
        self.assertTrue(args_u.update_events)

        now = datetime(2026, 12, 16, 18, 0, tzinfo=timezone.utc)
        events = [
            {
                "id": "past-ev",
                "title_ru": "Прошедшее событие",
                "post_target_utc": (now - timedelta(hours=5)).isoformat(),
                "angle_ru": "Past",
                "url": "https://example.com/past",
            },
            {
                "id": "soon-ev",
                "title_ru": "Steam Winter Sale <2026>",
                "post_target_utc": (now + timedelta(hours=10)).isoformat(),
                "angle_ru": "Скидки & Steam Awards",
                "url": "https://store.steampowered.com/steamawards?a=1&b=2",
            },
        ]
        cal = radar.format_calendar_message(events, now)
        self.assertIn("Календарь игровых и тех-событий", cal)
        self.assertNotIn("Прошедшее событие", cal)
        self.assertIn("Steam Winter Sale &lt;2026&gt;", cal)
        self.assertIn("&amp;b=2", cal)
        self.assertIn("UTC+2", cal)
        self.assertIn("X</b>", cal)

        # Sparse 16h pool widens to 24h
        pool = [
            {
                "id": "i1",
                "title": "Story 1 <tag>",
                "source": "Bluesky: Jason Schreier",
                "url": "https://bsky.app/profile/j/post/1",
                "summary": "Fact 1 & details [Bluesky engagement: 100 likes]",
                "published_utc": (now - timedelta(hours=2)).isoformat(),
                "tier": "RED",
                "is_alert": True,
                "is_reddit": False,
                "engagement": {},
            },
            {
                "id": "i2",
                "title": "Story 2 older 20h",
                "source": "VGC",
                "url": "https://vgc.com/story2",
                "summary": "Fact 2 details.",
                "published_utc": (now - timedelta(hours=20)).isoformat(),
                "tier": "T1",
                "is_alert": False,
                "is_reddit": False,
                "engagement": {},
            },
        ]
        cands, win_h = radar.filter_brief_pool(pool, [], now, hours=16, fallback_hours=24)
        self.assertEqual(win_h, 24)
        self.assertEqual(len(cands), 2)

        upcoming_48h = radar.get_upcoming_events_within(events, now, hours=48.0)
        brief_html = radar.format_ondemand_brief_fallback(cands, upcoming_48h, now, win_h)
        self.assertIn("Игровой Бриф (24ч)", brief_html)
        self.assertIn("<b>1. Story 1 &lt;tag&gt;</b>", brief_html)
        self.assertNotIn("[Bluesky engagement:", brief_html)
        self.assertIn("Ближайшие события (48ч)", brief_html)
        self.assertLessEqual(len(brief_html), 4000)


if __name__ == "__main__":
    unittest.main()
