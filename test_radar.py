#!/usr/bin/env python3
"""Unit tests for First-Source Gaming & Tech RSS Radar (v2)."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import radar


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
        # 6 hours before -> too early
        t_early = datetime(2026, 12, 7, 11, 0, tzinfo=timezone.utc)
        self.assertEqual(radar.find_due_event_reminders(events, {}, t_early), [])

        # Exactly 5 hours before -> fires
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

        # Already reminded -> never duplicates
        self.assertEqual(radar.find_due_event_reminders(events, {"tga-r3": t_exact.isoformat()}, t_exact), [])

        # 2 hours after post target -> expired
        t_late = datetime(2026, 12, 7, 19, 0, tzinfo=timezone.utc)
        self.assertEqual(radar.find_due_event_reminders(events, {}, t_late), [])

    def test_real_events_json_valid(self) -> None:
        loaded = radar.load_events()
        self.assertGreaterEqual(len(loaded), 5)
        for ev in loaded:
            self.assertTrue(ev.get("id"))
            self.assertIsNotNone(radar.parse_dt(ev.get("post_target_utc")))
            self.assertEqual(ev.get("remind_hours_before"), 5)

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
        # 16-17h late Gematsu echoes must be caught & dropped
        echo_metro, _ = radar.is_late_echo_of_seen_title("METRO 2039 - The Game Awards 2026 trailer", "", now, seen_titles)
        echo_forza, _ = radar.is_late_echo_of_seen_title("Forza Horizon 6 expansion 'Racers Paradise' announced", "", now, seen_titles)
        self.assertTrue(echo_metro)
        self.assertTrue(echo_forza)

        # An original item published 3.9h ago must NOT self-match itself when checked against its own timestamp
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

        # Genuine new clarification update about KOTOR Game Pass must NOT be dropped as an echo
        echo_kotor_upd, _ = radar.is_late_echo_of_seen_title(
            "Saber clarifies KOTOR Remake Game Pass inclusion was an error", "", now, seen_titles
        )
        self.assertFalse(echo_kotor_upd)

        # Different GTA 6 stories must NOT collide with each other
        t_goty = radar.extract_topic_tokens("GTA 6 wins Game of the Year at The Game Awards")
        t_mod = radar.extract_topic_tokens("Modders get GTA Vice City and iOS 27 running in GTA 6")
        self.assertFalse(radar.topics_match(t_goty, t_mod))

        # Hard programmatic dedup after Pass-1 blocks exact slug repeats & semantic repeats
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


if __name__ == "__main__":
    unittest.main()
