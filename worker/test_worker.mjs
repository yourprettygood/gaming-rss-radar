import test from "node:test";
import assert from "node:assert/strict";

import worker, {
  PERSISTENT_KEYBOARD,
  DEFAULT_GEMINI_MODELS,
  TELEGRAM_MAX_LEN,
  verifySecretToken,
  isAuthorizedChat,
  routeCommand,
  escapeHtml,
  filterUpcomingEvents,
  formatCalendarMessage,
  filterBriefCandidates,
  buildBriefPrompt,
  formatBriefMessage,
  formatEmptyBriefMessage,
  callGeminiBrief,
  sendTelegramMessage,
  handleUpdate,
} from "./worker.js";

const FIXED_NOW = new Date("2026-12-16T18:00:00Z");

const BASE_ENV = {
  GITHUB_RAW_BASE: "https://raw.githubusercontent.com/yourprettygood/gaming-rss-radar/main",
  LOCAL_UTC_OFFSET: "2",
  SCHEDULER_UTC_OFFSET: "-4",
  GEMINI_MODEL: "gemini-3.5-flash",
  TELEGRAM_BOT_TOKEN: "test-bot-token-000",
  TELEGRAM_CHAT_ID: "123456789",
  GEMINI_API_KEY: "test-gemini-key-000",
  WEBHOOK_SECRET: "super-secret-token-xyz",
};

function makeWebhookRequest(body, { method = "POST", secret = BASE_ENV.WEBHOOK_SECRET, rawBody = null } = {}) {
  const headers = new Headers({ "content-type": "application/json" });
  if (secret !== null && secret !== undefined) {
    headers.set("X-Telegram-Bot-Api-Secret-Token", secret);
  }
  return new Request("https://gaming-rss-radar-bot.example.workers.dev/", {
    method,
    headers,
    body: method === "GET" ? undefined : rawBody !== null ? rawBody : JSON.stringify(body),
  });
}

function makeUpdate(text, chatId = 123456789) {
  return {
    update_id: 9001,
    message: {
      message_id: 42,
      chat: { id: chatId, type: "private" },
      text,
    },
  };
}

function jsonResponse(payload, status = 200) {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { "content-type": "application/json" },
  });
}

function withMockedGlobalFetch(mockFn, testBody) {
  const originalFetch = globalThis.fetch;
  globalThis.fetch = mockFn;
  return Promise.resolve()
    .then(testBody)
    .finally(() => {
      globalThis.fetch = originalFetch;
    });
}

function makeSampleEvents(now = FIXED_NOW) {
  const t = (hours) => new Date(now.getTime() + hours * 3600_000).toISOString();
  return {
    events: [
      {
        id: "expired-event",
        title_ru: "Старое событие (прошло 5 часов назад)",
        post_target_utc: t(-5),
        remind_hours_before: 5,
        angle_ru: "Не должно показываться",
        visual_ru: "None",
        url: "https://example.com/old",
      },
      {
        id: "later-event",
        title_ru: "Nintendo eShop Anti-eSlop Rules <2027>",
        post_target_utc: t(72),
        remind_hours_before: 5,
        angle_ru: "Новые правила против AI-слопа & клонов в eShop",
        visual_ru: "Скрин правил Nintendo",
        url: "https://nintendo.com/policy?a=1&b=2",
      },
      {
        id: "soon-event",
        title_ru: "GTA 6 Patch 1.05 & <Script> Stress Test",
        post_target_utc: t(8),
        remind_hours_before: 5,
        angle_ru: "Сравнение 60 FPS на PS5 Pro vs базовой PS5",
        visual_ru: "DF frame-time graph",
        url: "https://rockstargames.com/newswire?p=1&ref=tg",
      },
      {
        id: "xss-url-event",
        title_ru: "Bad URL Event",
        post_target_utc: t(20),
        remind_hours_before: 5,
        angle_ru: "Проверяем санитайзер URL",
        visual_ru: "None",
        url: "javascript:alert(1)",
      },
    ],
    updated_utc: now.toISOString(),
  };
}

function makeSampleSeenState(now = FIXED_NOW) {
  const ago = (hours) => new Date(now.getTime() - hours * 3600_000).toISOString();
  return {
    seen: { abc123: ago(1) },
    updated_utc: ago(0.25),
    brief_pool: [
      {
        id: "alert-gta6-pc",
        title: "GTA 6 PC build spotted in Rockstar Launcher",
        source: "Bluesky: Jason Schreier",
        url: "https://bsky.app/profile/jasonschreier.bsky.social/post/111",
        summary: "Multiple sources confirm Rockstar is testing PC builds internally ahead of Q4 announcement.",
        published_utc: ago(2),
        tier: "RED",
        is_alert: true,
        is_reddit: false,
        engagement: { likes: 4200, reposts: 1100, replies: 310 },
        verification_ru: "✅ Подтверждено (2 источника)",
      },
      {
        id: "reddit-switch2-clock",
        title: "Switch 2 GPU docked clock leak from devkit firmware",
        source: "Reddit: r/GamingLeaksAndRumours",
        url: "https://www.reddit.com/r/GamingLeaksAndRumours/comments/xyz/switch2",
        summary: "Datamined firmware shows 1007 MHz docked clock and 12GB LPDDR5X.",
        published_utc: ago(4),
        tier: "HOT",
        is_alert: true,
        is_reddit: true,
        engagement: { score: 1850, comments: 420, velocity: 210.5 },
        verification_ru: "⚠️ Слух (1 источник)",
      },
      {
        id: "rss-df-rtx",
        title: "Digital Foundry tests DLSS 4.5 frame pacing on RTX 5080",
        source: "YouTube: Digital Foundry",
        url: "https://www.youtube.com/watch?v=df12345",
        summary: "Frame time variance drops 28% at 4K Ultra with new optical flow model.",
        published_utc: ago(6),
        tier: "T0",
        is_alert: false,
        is_reddit: false,
        engagement: {},
      },
      {
        id: "rss-valve-deck",
        title: "Valve pushes SteamOS 3.8 beta with HDR calibration",
        source: "Steam News",
        url: "https://store.steampowered.com/news/app/1675200/view/1",
        summary: "Adds native HDR tone-mapping controls and lowers input latency by 4ms.",
        published_utc: ago(9),
        tier: "T1",
        is_alert: false,
        is_reddit: false,
        engagement: {},
      },
      {
        id: "rss-ps5-update",
        title: "PS5 firmware 26.12 adds PSSR toggle per game",
        source: "PlayStation Blog",
        url: "https://blog.playstation.com/2026/12/16/ps5-update/",
        summary: "Players can now override PSSR scaling version in system settings.",
        published_utc: ago(11),
        tier: "T1",
        is_alert: false,
        is_reddit: false,
        engagement: {},
      },
      {
        id: "old-20h-item",
        title: "Older 20h news item (fallback window only)",
        source: "VGC",
        url: "https://www.videogameschronicle.com/news/old-20h/",
        summary: "Should only appear when 16h window is sparse.",
        published_utc: ago(20),
        tier: "T2",
        is_alert: false,
        is_reddit: false,
        engagement: {},
      },
      {
        id: "stale-30h-item",
        title: "Stale 30h item should be excluded",
        source: "Eurogamer",
        url: "https://www.eurogamer.net/stale-30h",
        summary: "Older than 24h.",
        published_utc: ago(30),
        tier: "RED",
        is_alert: true,
        is_reddit: false,
        engagement: {},
      },
    ],
    recent_alerts: [
      // Duplicate by URL of alert-gta6-pc — must NOT duplicate
      {
        topic: "gta6-pc-launcher",
        summary: "GTA 6 PC build spotted in Rockstar Launcher",
        source: "Bluesky: Jason Schreier",
        url: "https://bsky.app/profile/jasonschreier.bsky.social/post/111",
        tier: "RED",
        sent_utc: ago(2),
      },
      // Unique alert only in recent_alerts — must be merged in
      {
        topic: "sony-studio-acquisition",
        summary: "Sony acquires FromSoftware parent Kadokawa stake",
        source: "VGC",
        url: "https://www.videogameschronicle.com/news/sony-kadokawa/",
        tier: "UPDATE",
        sent_utc: ago(5),
      },
    ],
  };
}

// ----------------------------- Security & HTTP Tests -----------------------------

test("GET healthcheck returns 200 JSON and non-POST/GET returns 405", async () => {
  const getResp = await worker.fetch(
    new Request("https://example.workers.dev/", { method: "GET" }),
    BASE_ENV,
    { waitUntil() {} },
  );
  assert.equal(getResp.status, 200);
  const body = await getResp.json();
  assert.equal(body.ok, true);
  assert.equal(body.version, "3.0");

  const putResp = await worker.fetch(
    new Request("https://example.workers.dev/", { method: "PUT" }),
    BASE_ENV,
    { waitUntil() {} },
  );
  assert.equal(putResp.status, 405);
});

test("invalid or missing WEBHOOK_SECRET returns 403 and triggers no outbound calls", async () => {
  let fetchCalled = false;
  let waitUntilCalled = false;

  await withMockedGlobalFetch(
    async () => {
      fetchCalled = true;
      return jsonResponse({ ok: true });
    },
    async () => {
      const badReq = makeWebhookRequest(makeUpdate("/start"), { secret: "wrong-secret" });
      const res1 = await worker.fetch(badReq, BASE_ENV, {
        waitUntil() {
          waitUntilCalled = true;
        },
      });
      assert.equal(res1.status, 403);

      const missingReq = makeWebhookRequest(makeUpdate("/start"), { secret: null });
      const res2 = await worker.fetch(missingReq, BASE_ENV, {
        waitUntil() {
          waitUntilCalled = true;
        },
      });
      assert.equal(res2.status, 403);
    },
  );

  assert.equal(fetchCalled, false);
  assert.equal(waitUntilCalled, false);
  assert.equal(verifySecretToken(makeWebhookRequest({}, { secret: null }), { WEBHOOK_SECRET: "" }), true);
});

test("malformed JSON body returns 400", async () => {
  const badJsonReq = makeWebhookRequest(null, { rawBody: "{not-json" });
  const res = await worker.fetch(badJsonReq, BASE_ENV, { waitUntil() {} });
  assert.equal(res.status, 400);
});

test("unauthorized chat_id silently returns 200 OK without calling waitUntil or Telegram", async () => {
  let fetchCalled = false;
  let waitUntilCalled = false;

  await withMockedGlobalFetch(
    async () => {
      fetchCalled = true;
      return jsonResponse({ ok: true });
    },
    async () => {
      const req = makeWebhookRequest(makeUpdate("📋 Бриф (16ч)", 999999999));
      const res = await worker.fetch(req, BASE_ENV, {
        waitUntil() {
          waitUntilCalled = true;
        },
      });
      assert.equal(res.status, 200);
      assert.equal(await res.text(), "OK");
    },
  );

  assert.equal(fetchCalled, false);
  assert.equal(waitUntilCalled, false);
  assert.equal(isAuthorizedChat("123456789", { TELEGRAM_CHAT_ID: "" }), false);
  assert.equal(isAuthorizedChat(123456789, BASE_ENV), true);
  assert.equal(isAuthorizedChat("123456789", BASE_ENV), true);
});

test("POST webhook returns immediate 200 OK via ctx.waitUntil before async Gemini/Telegram completes", async () => {
  let releaseSlowFetch;
  const slowGate = new Promise((resolve) => {
    releaseSlowFetch = resolve;
  });
  const bgPromises = [];
  const sentMessages = [];

  await withMockedGlobalFetch(
    async (url, init) => {
      const u = String(url);
      if (u.includes("/sendChatAction")) {
        return jsonResponse({ ok: true });
      }
      if (u.includes("/state/seen.json")) {
        await slowGate;
        return jsonResponse(makeSampleSeenState(new Date()));
      }
      if (u.includes("/events.json")) {
        return jsonResponse(makeSampleEvents(new Date()));
      }
      if (u.includes("generativelanguage.googleapis.com")) {
        return jsonResponse({
          candidates: [
            {
              content: {
                parts: [
                  {
                    text: JSON.stringify({
                      stories: [
                        {
                          headline_ru: "GTA 6 на ПК засветилась в лаунчере",
                          summary_ru: "Rockstar тестирует ПК-билд внутри студии.",
                          source: "Bluesky: Jason Schreier",
                          url: "https://bsky.app/profile/jasonschreier.bsky.social/post/111",
                          tag_ru: "✅ Подтверждено",
                        },
                      ],
                    }),
                  },
                ],
              },
            },
          ],
        });
      }
      if (u.includes("/sendMessage")) {
        sentMessages.push(JSON.parse(init.body));
        return jsonResponse({ ok: true });
      }
      throw new Error(`Unexpected fetch: ${u}`);
    },
    async () => {
      const req = makeWebhookRequest(makeUpdate("📋 Бриф (16ч)"));
      const resp = await worker.fetch(req, BASE_ENV, {
        waitUntil(p) {
          bgPromises.push(p);
        },
      });
      // Response must arrive immediately while slowGate is still unresolved!
      assert.equal(resp.status, 200);
      assert.equal(await resp.text(), "OK");
      assert.equal(bgPromises.length, 1);
      assert.equal(sentMessages.length, 0);

      releaseSlowFetch();
      await Promise.all(bgPromises);
      assert.equal(sentMessages.length, 1);
      assert.deepEqual(sentMessages[0].reply_markup, PERSISTENT_KEYBOARD);
    },
  );
});

// ----------------------------- Command Routing & /start -----------------------------

test("routeCommand handles persistent buttons, slash commands with bot suffix, and ignores noise", () => {
  assert.equal(routeCommand("📋 Бриф (16ч)"), "brief");
  assert.equal(routeCommand("/brief"), "brief");
  assert.equal(routeCommand("/brief@GamingRadarBot"), "brief");
  assert.equal(routeCommand("📅 Календарь"), "calendar");
  assert.equal(routeCommand("/calendar@GamingRadarBot"), "calendar");
  assert.equal(routeCommand("/start"), "start");
  assert.equal(routeCommand("/help"), "start");
  assert.equal(routeCommand("random chat text"), null);
  assert.equal(routeCommand(""), null);
});

test("/start webhook sends Russian welcome with persistent keyboard", async () => {
  const sent = [];
  const bg = [];

  await withMockedGlobalFetch(
    async (url, init) => {
      assert.match(String(url), /\/bot.*\/sendMessage$/);
      sent.push(JSON.parse(init.body));
      return jsonResponse({ ok: true });
    },
    async () => {
      const resp = await worker.fetch(makeWebhookRequest(makeUpdate("/start")), BASE_ENV, {
        waitUntil(p) {
          bg.push(p);
        },
      });
      assert.equal(resp.status, 200);
      await Promise.all(bg);
    },
  );

  assert.equal(sent.length, 1);
  assert.equal(sent[0].chat_id, 123456789);
  assert.equal(sent[0].parse_mode, "HTML");
  assert.equal(sent[0].disable_web_page_preview, true);
  assert.deepEqual(sent[0].reply_markup, PERSISTENT_KEYBOARD);
  assert.match(sent[0].text, /📋 Бриф \(16ч\)/);
  assert.match(sent[0].text, /📅 Календарь/);
});

// ----------------------------- Calendar Handler -----------------------------

test("📅 Календарь fetches events.json, sorts chronologically, escapes HTML, and formats UTC+2 + UTC-4 X times", async () => {
  const calls = [];
  const sent = [];

  const mockFetch = async (url, init) => {
    const u = String(url);
    calls.push(u);
    if (u.includes("/events.json?t=")) {
      return jsonResponse(makeSampleEvents(FIXED_NOW));
    }
    if (u.includes("/sendMessage")) {
      sent.push(JSON.parse(init.body));
      return jsonResponse({ ok: true });
    }
    throw new Error(`Unexpected URL: ${u}`);
  };

  const res = await handleUpdate(makeUpdate("📅 Календарь"), BASE_ENV, {
    fetchImpl: mockFetch,
    nowDate: FIXED_NOW,
  });

  assert.equal(res.handled, true);
  assert.equal(res.command, "calendar");
  assert.ok(calls.some((u) => u.includes("/events.json?t=")));
  assert.equal(sent.length, 1);

  const msg = sent[0].text;
  assert.deepEqual(sent[0].reply_markup, PERSISTENT_KEYBOARD);
  // Expired event filtered out
  assert.doesNotMatch(msg, /Старое событие/);
  // Chronological ordering: 8h event before 20h before 72h
  const idxSoon = msg.indexOf("GTA 6 Patch 1.05");
  const idxBadUrl = msg.indexOf("Bad URL Event");
  const idxLater = msg.indexOf("Nintendo eShop");
  assert.ok(idxSoon > 0 && idxBadUrl > idxSoon && idxLater > idxBadUrl);
  // HTML escaping & javascript: URL blocked
  assert.doesNotMatch(msg, /<Script>/);
  assert.match(msg, /&lt;Script&gt;/);
  assert.match(msg, /&amp;b=2/);
  assert.doesNotMatch(msg, /javascript:/i);
  // Timezone formatting: FIXED_NOW + 8h = 2026-12-17T02:00:00Z -> 04:00 (UTC+2) and 16.12 10:00 PM X (UTC-4)
  assert.match(msg, /17\.12 04:00 \(UTC\+2\)/);
  assert.match(msg, /16\.12 10:00 PM X/);
  assert.match(msg, /через ~8 ч/);
});

// ----------------------------- Brief Pool Filtering & Brief Handler -----------------------------

test("filterBriefCandidates merges brief_pool + recent_alerts, deduplicates, and expands 16h -> 24h when sparse", () => {
  const state = makeSampleSeenState(FIXED_NOW);
  const fullRes = filterBriefCandidates(state, FIXED_NOW);
  // 5 brief_pool items within 16h + 1 unique recent_alert within 16h = 6 items -> stays at 16h window
  assert.equal(fullRes.windowHours, 16);
  assert.equal(fullRes.items.length, 6);
  // Top ranked should be RED alert with high engagement
  assert.equal(fullRes.items[0].id, "alert-gta6-pc");
  // Stale 30h excluded, duplicate recent_alert URL excluded, 20h excluded from 16h window
  assert.ok(!fullRes.items.some((x) => x.id === "stale-30h-item"));
  assert.ok(!fullRes.items.some((x) => x.id === "old-20h-item"));

  // Sparse 16h (<5 items) triggers 24h fallback
  const sparseState = {
    updated_utc: FIXED_NOW.toISOString(),
    brief_pool: [state.brief_pool[0], state.brief_pool[5], state.brief_pool[6]],
    recent_alerts: [],
  };
  const sparseRes = filterBriefCandidates(sparseState, FIXED_NOW);
  assert.equal(sparseRes.windowHours, 24);
  assert.equal(sparseRes.items.length, 2);
  assert.ok(sparseRes.items.some((x) => x.id === "old-20h-item"));
  assert.ok(!sparseRes.items.some((x) => x.id === "stale-30h-item"));
});

test("📋 Бриф (16ч) sends typing, fails over Gemini models, formats single HTML brief with 48h events", async () => {
  const actions = [];
  const geminiModelsTried = [];
  const sent = [];

  const mockFetch = async (url, init) => {
    const u = String(url);
    if (u.includes("/sendChatAction")) {
      actions.push(JSON.parse(init.body));
      return jsonResponse({ ok: true });
    }
    if (u.includes("/state/seen.json?t=")) {
      return jsonResponse(makeSampleSeenState(FIXED_NOW));
    }
    if (u.includes("/events.json?t=")) {
      return jsonResponse(makeSampleEvents(FIXED_NOW));
    }
    if (u.includes("generativelanguage.googleapis.com")) {
      // Ensure API key is in header, NOT query string
      assert.ok(!u.includes("key="));
      assert.equal(init.headers["x-goog-api-key"], BASE_ENV.GEMINI_API_KEY);
      const match = u.match(/models\/([^:]+):generateContent/);
      const model = decodeURIComponent(match[1]);
      geminiModelsTried.push(model);
      if (model === "gemini-3.5-flash") {
        return new Response("503 Overloaded", { status: 503 });
      }
      return jsonResponse({
        candidates: [
          {
            content: {
              parts: [
                {
                  text: JSON.stringify({
                    stories: [
                      {
                        headline_ru: "ПК-билд GTA 6 заметили в Rockstar Launcher <test>",
                        summary_ru: "Инсайдеры подтверждают внутреннее тестирование ПК-версии & движка.",
                        source: "Bluesky: Jason Schreier",
                        url: "https://bsky.app/profile/jasonschreier.bsky.social/post/111?x=1&y=2",
                        tag_ru: "✅ Подтверждено",
                      },
                      {
                        headline_ru: "Утечка частот GPU Nintendo Switch 2",
                        summary_ru: "В прошивке девкита нашли 1007 МГц в доке и 12 ГБ LPDDR5X.",
                        source: "Reddit: r/GamingLeaksAndRumours",
                        url: "https://www.reddit.com/r/GamingLeaksAndRumours/comments/xyz/switch2",
                        tag_ru: "⚠️ Слух",
                      },
                    ],
                  }),
                },
              ],
            },
          },
        ],
      });
    }
    if (u.includes("/sendMessage")) {
      sent.push(JSON.parse(init.body));
      return jsonResponse({ ok: true });
    }
    throw new Error(`Unexpected URL: ${u}`);
  };

  const res = await handleUpdate(makeUpdate("📋 Бриф (16ч)"), BASE_ENV, {
    fetchImpl: mockFetch,
    nowDate: FIXED_NOW,
  });

  assert.equal(res.handled, true);
  assert.equal(res.command, "brief");
  assert.equal(res.fallbackMode, false);
  assert.equal(res.model, "gemini-3.5-flash-lite");
  assert.deepEqual(geminiModelsTried, ["gemini-3.5-flash", "gemini-3.5-flash-lite"]);
  assert.equal(actions.length, 1);
  assert.equal(actions[0].action, "typing");
  assert.equal(sent.length, 1);

  const msg = sent[0].text;
  assert.ok(msg.length <= TELEGRAM_MAX_LEN);
  assert.deepEqual(sent[0].reply_markup, PERSISTENT_KEYBOARD);
  assert.match(msg, /📋 <b>Бриф за 16ч — Топ-2<\/b>/);
  assert.match(msg, /<b>1\. ПК-билд GTA 6/);
  assert.match(msg, /&lt;test&gt;/);
  assert.match(msg, /&amp;y=2/);
  assert.match(msg, /<b>2\. Утечка частот GPU Nintendo Switch 2<\/b>/);
  // 48h events included (8h + 20h), 72h event NOT included
  assert.match(msg, /Ближайшие события \(48ч\)/);
  assert.match(msg, /GTA 6 Patch 1\.05/);
  assert.doesNotMatch(msg, /Nintendo eShop Anti-eSlop/);
});

test("📋 Бриф (16ч) gracefully falls back when all Gemini models fail", async () => {
  const geminiModelsTried = [];
  const sent = [];

  const mockFetch = async (url, init) => {
    const u = String(url);
    if (u.includes("/sendChatAction")) return jsonResponse({ ok: true });
    if (u.includes("/state/seen.json?t=")) return jsonResponse(makeSampleSeenState(FIXED_NOW));
    if (u.includes("/events.json?t=")) return jsonResponse(makeSampleEvents(FIXED_NOW));
    if (u.includes("generativelanguage.googleapis.com")) {
      const match = u.match(/models\/([^:]+):generateContent/);
      geminiModelsTried.push(decodeURIComponent(match[1]));
      return new Response("Quota exceeded", { status: 429 });
    }
    if (u.includes("/sendMessage")) {
      sent.push(JSON.parse(init.body));
      return jsonResponse({ ok: true });
    }
    throw new Error(`Unexpected URL: ${u}`);
  };

  const res = await handleUpdate(makeUpdate("/brief"), BASE_ENV, {
    fetchImpl: mockFetch,
    nowDate: FIXED_NOW,
  });

  assert.equal(res.handled, true);
  assert.equal(res.fallbackMode, true);
  assert.deepEqual(geminiModelsTried, DEFAULT_GEMINI_MODELS);
  assert.equal(sent.length, 1);
  assert.match(sent[0].text, /Резервный режим/);
  assert.match(sent[0].text, /GTA 6 PC build spotted/);
  assert.deepEqual(sent[0].reply_markup, PERSISTENT_KEYBOARD);
});

test("📋 Бриф (16ч) returns friendly status message on empty brief_pool without calling Gemini", async () => {
  let geminiCalled = false;
  const sent = [];

  const mockFetch = async (url, init) => {
    const u = String(url);
    if (u.includes("/sendChatAction")) return jsonResponse({ ok: true });
    if (u.includes("/state/seen.json?t=")) {
      return jsonResponse({
        seen: {},
        brief_pool: [],
        recent_alerts: [],
        updated_utc: FIXED_NOW.toISOString(),
      });
    }
    if (u.includes("/events.json?t=")) return jsonResponse(makeSampleEvents(FIXED_NOW));
    if (u.includes("generativelanguage.googleapis.com")) {
      geminiCalled = true;
      return jsonResponse({});
    }
    if (u.includes("/sendMessage")) {
      sent.push(JSON.parse(init.body));
      return jsonResponse({ ok: true });
    }
    throw new Error(`Unexpected URL: ${u}`);
  };

  const res = await handleUpdate(makeUpdate("📋 Бриф (16ч)"), BASE_ENV, {
    fetchImpl: mockFetch,
    nowDate: FIXED_NOW,
  });

  assert.equal(res.handled, true);
  assert.equal(res.empty, true);
  assert.equal(geminiCalled, false);
  assert.equal(sent.length, 1);
  assert.match(sent[0].text, /пока нет свежих записей/);
  assert.match(sent[0].text, /Последний скан радара/);
  assert.match(sent[0].text, /GTA 6 Patch 1\.05/);
  assert.deepEqual(sent[0].reply_markup, PERSISTENT_KEYBOARD);
});

test("sendTelegramMessage retries plain text on HTTP 400 HTML error while keeping PERSISTENT_KEYBOARD", async () => {
  const payloads = [];
  const mockFetch = async (_url, init) => {
    const parsed = JSON.parse(init.body);
    payloads.push(parsed);
    if (payloads.length === 1) {
      return new Response("Bad Request: can't parse entities", { status: 400 });
    }
    return jsonResponse({ ok: true, result: { message_id: 77 } });
  };

  const res = await sendTelegramMessage(
    "token-123",
    123456789,
    "<b>Broken &amp; HTML</b>",
    {},
    { fetchImpl: mockFetch },
  );

  assert.equal(res.ok, true);
  assert.equal(payloads.length, 2);
  assert.equal(payloads[0].parse_mode, "HTML");
  assert.equal(payloads[1].parse_mode, undefined);
  assert.equal(payloads[1].text, "Broken & HTML");
  assert.deepEqual(payloads[1].reply_markup, PERSISTENT_KEYBOARD);
});

test("formatBriefMessage keeps output within TELEGRAM_MAX_LEN even with very long stories", () => {
  const longStories = Array.from({ length: 7 }, (_, i) => ({
    headline_ru: `Очень длинный заголовок новости #${i + 1} ` + "А".repeat(120),
    summary_ru: `Подробное описание новости #${i + 1} ` + "Факт ".repeat(150),
    source: "Digital Foundry",
    url: `https://example.com/story/${i + 1}?a=1&b=2`,
    tag_ru: "🚨 Срочно",
  }));
  const upcoming = filterUpcomingEvents(makeSampleEvents(FIXED_NOW), FIXED_NOW, 48);
  const msg = formatBriefMessage(longStories, upcoming, FIXED_NOW, { windowHours: 16 });
  assert.ok(msg.length <= TELEGRAM_MAX_LEN, `Expected <= ${TELEGRAM_MAX_LEN}, got ${msg.length}`);
  assert.match(msg, /Ближайшие события \(48ч\)/);
  assert.equal(escapeHtml(`<a>&"'`), "&lt;a&gt;&amp;&quot;&#39;");
  assert.ok(formatEmptyBriefMessage([], FIXED_NOW).includes("Бриф за 16ч"));
  assert.ok(formatCalendarMessage({ events: [] }, FIXED_NOW).includes("пока нет"));
  assert.ok(buildBriefPrompt(filterBriefCandidates(makeSampleSeenState(FIXED_NOW), FIXED_NOW).items).includes("stories"));
});

test("callGeminiBrief handles missing key cleanly", async () => {
  const res = await callGeminiBrief("", "prompt", BASE_ENV);
  assert.equal(res.stories, null);
  assert.equal(res.model, null);
  assert.ok(res.errors.length > 0);
});
