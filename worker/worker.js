/**
 * First-Source Gaming Radar v3.0 — Cloudflare Worker (Telegram Webhook)
 *
 * Instant (~5s) on-demand Russian gaming briefs & event calendar in Telegram
 * for $0/month on Cloudflare Workers Free Tier. Zero external dependencies.
 *
 * Reads live state directly from GitHub raw (`state/seen.json` + `events.json`)
 * written by `radar.py`, enforces Telegram secret token + single-owner chat lock,
 * ACKs Telegram immediately with 200 OK, and runs async work inside `ctx.waitUntil`.
 */

export const DEFAULT_GITHUB_RAW_BASE =
  "https://raw.githubusercontent.com/yourprettygood/gaming-rss-radar/main";
export const DEFAULT_LOCAL_UTC_OFFSET = 2; // Chisinau (UTC+2)
export const DEFAULT_SCHEDULER_UTC_OFFSET = -4; // X Scheduler (UTC-4)
export const DEFAULT_GEMINI_MODELS = [
  "gemini-3.5-flash",
  "gemini-3.5-flash-lite",
  "gemini-3.1-flash-lite",
];
export const TELEGRAM_MAX_LEN = 4000;

export const PERSISTENT_KEYBOARD = {
  keyboard: [[{ text: "📋 Бриф (16ч)" }, { text: "📅 Календарь" }]],
  resize_keyboard: true,
  is_persistent: true,
};

const TIER_PRIORITY = {
  RED: 60,
  UPDATE: 45,
  HOT: 35,
  T0: 25,
  "0": 25,
  T1: 15,
  "1": 15,
  T2: 5,
  "2": 5,
};

// ----------------------------- Security & Routing -----------------------------

/**
 * Constant-time UTF-8 string comparison to avoid timing leaks on webhook secret checks.
 */
function timingSafeEqualStr(a, b) {
  const enc = new TextEncoder();
  const bufA = enc.encode(String(a ?? ""));
  const bufB = enc.encode(String(b ?? ""));
  const maxLen = Math.max(bufA.length, bufB.length);
  let diff = bufA.length ^ bufB.length;
  for (let i = 0; i < maxLen; i += 1) {
    diff |= (bufA[i] ?? 0) ^ (bufB[i] ?? 0);
  }
  return diff === 0;
}

/**
 * Validates `X-Telegram-Bot-Api-Secret-Token` against `env.WEBHOOK_SECRET`.
 * If `WEBHOOK_SECRET` is unset/empty, verification passes.
 */
export function verifySecretToken(request, env) {
  const expected = String(env?.WEBHOOK_SECRET ?? "").trim();
  if (!expected) {
    return true;
  }
  const provided = request?.headers?.get?.("X-Telegram-Bot-Api-Secret-Token") ?? "";
  if (!provided) {
    return false;
  }
  return timingSafeEqualStr(provided, expected);
}

/**
 * Enforces strict single-owner chat lock against `env.TELEGRAM_CHAT_ID`.
 */
export function isAuthorizedChat(chatId, env) {
  const allowed = String(env?.TELEGRAM_CHAT_ID ?? "").trim();
  if (!allowed || chatId === undefined || chatId === null || chatId === "") {
    return false;
  }
  return String(chatId).trim() === allowed;
}

/**
 * Maps incoming Telegram message text to a command identifier:
 * "brief" | "calendar" | "start" | null
 */
export function routeCommand(rawText) {
  const text = String(rawText ?? "").trim();
  if (!text) return null;
  if (text === "📋 Бриф (16ч)" || /^\/brief(?:@\w+)?(?:\s|$)/i.test(text)) {
    return "brief";
  }
  if (text === "📅 Календарь" || /^\/calendar(?:@\w+)?(?:\s|$)/i.test(text)) {
    return "calendar";
  }
  if (/^\/(?:start|help)(?:@\w+)?(?:\s|$)/i.test(text)) {
    return "start";
  }
  return null;
}

// ----------------------------- Text, HTML & Time Helpers -----------------------------

export function escapeHtml(text) {
  return String(text ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

export function stripHtml(text) {
  return String(text ?? "")
    .replace(/<[^>]+>/g, "")
    .replace(/&amp;/g, "&")
    .replace(/&lt;/g, "<")
    .replace(/&gt;/g, ">")
    .replace(/&quot;/g, '"')
    .replace(/&#39;/g, "'");
}

export function sanitizeHttpUrl(url) {
  const trimmed = String(url ?? "").trim();
  if (/^https?:\/\/\S+$/i.test(trimmed)) {
    return trimmed;
  }
  return "";
}

export function parseIsoDate(raw) {
  if (!raw) return null;
  if (raw instanceof Date) {
    return Number.isNaN(raw.getTime()) ? null : raw;
  }
  const parsed = new Date(String(raw).trim());
  return Number.isNaN(parsed.getTime()) ? null : parsed;
}

export function parseOffsetHours(value, fallback) {
  if (value === undefined || value === null || value === "") return fallback;
  const num = Number(value);
  return Number.isFinite(num) ? num : fallback;
}

function pad2(n) {
  return String(n).padStart(2, "0");
}

function getOffsetParts(date, offsetHours) {
  const shifted = new Date(date.getTime() + offsetHours * 3600_000);
  return {
    day: pad2(shifted.getUTCDate()),
    month: pad2(shifted.getUTCMonth() + 1),
    year: shifted.getUTCFullYear(),
    hours24: shifted.getUTCHours(),
    minutes: pad2(shifted.getUTCMinutes()),
  };
}

export function formatLocalTime(date, offsetHours = DEFAULT_LOCAL_UTC_OFFSET) {
  const p = getOffsetParts(date, offsetHours);
  const sign = offsetHours >= 0 ? "+" : "";
  return `${p.day}.${p.month} ${pad2(p.hours24)}:${p.minutes} (UTC${sign}${offsetHours})`;
}

export function formatSchedulerTime(
  date,
  offsetHours = DEFAULT_SCHEDULER_UTC_OFFSET,
  referenceLocalDateParts = null,
) {
  const p = getOffsetParts(date, offsetHours);
  const ampm = p.hours24 >= 12 ? "PM" : "AM";
  const hour12 = p.hours24 % 12 || 12;
  const timeStr = `${hour12}:${p.minutes} ${ampm}`;
  if (
    referenceLocalDateParts &&
    (p.day !== referenceLocalDateParts.day || p.month !== referenceLocalDateParts.month)
  ) {
    return `${p.day}.${p.month} ${timeStr} X`;
  }
  return `${timeStr} X`;
}

export function formatCountdownRu(targetDate, nowDate) {
  const diffSec = Math.round((targetDate.getTime() - nowDate.getTime()) / 1000);
  if (diffSec <= 0) {
    return "прямо сейчас!";
  }
  const totalMin = Math.max(1, Math.floor(diffSec / 60));
  const days = Math.floor(totalMin / 1440);
  const hours = Math.floor((totalMin % 1440) / 60);
  const mins = totalMin % 60;
  if (days > 0) {
    return hours > 0 ? `через ${days} д ${hours} ч` : `через ${days} д`;
  }
  if (hours > 0) {
    return mins > 0 ? `через ~${hours} ч ${pad2(mins)} мин` : `через ~${hours} ч`;
  }
  return `через ~${mins} мин`;
}

function truncateText(text, maxChars) {
  const clean = String(text ?? "").replace(/\s+/g, " ").trim();
  if (clean.length <= maxChars) return clean;
  return `${clean.slice(0, Math.max(0, maxChars - 1)).trimEnd()}…`;
}

// ----------------------------- Events & Calendar -----------------------------

/**
 * Extracts and chronologically sorts upcoming events from `events.json`.
 * Keeps events starting within the last 30 min ("live now") up to `maxAheadHours` (if specified).
 */
export function filterUpcomingEvents(eventsData, nowDate = new Date(), maxAheadHours = null) {
  const rawList = Array.isArray(eventsData)
    ? eventsData
    : Array.isArray(eventsData?.events)
      ? eventsData.events
      : [];
  const nowMs = nowDate.getTime();
  const minMs = nowMs - 30 * 60_000;
  const maxMs = maxAheadHours !== null ? nowMs + maxAheadHours * 3600_000 : Infinity;

  const upcoming = [];
  for (const ev of rawList) {
    if (!ev || typeof ev !== "object") continue;
    const targetDate = parseIsoDate(ev.post_target_utc);
    if (!targetDate) continue;
    const tMs = targetDate.getTime();
    if (tMs < minMs || tMs > maxMs) continue;
    upcoming.push({ ...ev, targetDate });
  }

  upcoming.sort((a, b) => a.targetDate.getTime() - b.targetDate.getTime());
  return upcoming;
}

/**
 * Formats the full upcoming gaming events calendar in Russian HTML
 * with Chisinau (UTC+2) + X scheduler (UTC-4, AM/PM) times, countdown, and angle.
 */
export function formatCalendarMessage(eventsData, nowDate = new Date(), options = {}) {
  const localOffset = parseOffsetHours(options.localOffset, DEFAULT_LOCAL_UTC_OFFSET);
  const schedulerOffset = parseOffsetHours(options.schedulerOffset, DEFAULT_SCHEDULER_UTC_OFFSET);
  const nowLocalStr = formatLocalTime(nowDate, localOffset);
  const nowXStr = formatSchedulerTime(nowDate, schedulerOffset);

  const header =
    `📅 <b>Календарь игровых событий</b>\n` +
    `🕒 ${escapeHtml(nowLocalStr)} · ${escapeHtml(nowXStr)}`;

  const upcoming = filterUpcomingEvents(eventsData, nowDate, null);
  if (upcoming.length === 0) {
    return `${header}\n\nБлижайших запланированных событий пока нет.`;
  }

  const parts = [header];
  let currentLen = header.length;

  for (let i = 0; i < upcoming.length; i += 1) {
    const ev = upcoming[i];
    const localParts = getOffsetParts(ev.targetDate, localOffset);
    const evLocalStr = formatLocalTime(ev.targetDate, localOffset);
    const evXStr = formatSchedulerTime(ev.targetDate, schedulerOffset, localParts);
    const countdown = formatCountdownRu(ev.targetDate, nowDate);

    const title = escapeHtml(truncateText(ev.title_ru || ev.id || "Событие", 140));
    const angle = escapeHtml(truncateText(ev.angle_ru || "", 260));
    const url = sanitizeHttpUrl(ev.url);

    const lines = [
      `<b>${i + 1}. ${title}</b>`,
      `🕒 ${escapeHtml(evLocalStr)} · <b>${escapeHtml(evXStr)}</b> (${escapeHtml(countdown)})`,
    ];
    if (angle) {
      lines.push(`• <b>Угол:</b> ${angle}`);
    }
    if (url) {
      lines.push(`🔗 <a href="${escapeHtml(url)}">Источник</a>`);
    }

    const block = `\n\n${lines.join("\n")}`;
    const remaining = upcoming.length - i;
    if (currentLen + block.length + 60 > TELEGRAM_MAX_LEN) {
      parts.push(`\n\n<i>… и ещё ${remaining} событий в events.json</i>`);
      break;
    }
    parts.push(block);
    currentLen += block.length;
  }

  return parts.join("");
}

// ----------------------------- Brief Pool Filtering -----------------------------

function normalizeKey(str) {
  return String(str ?? "")
    .toLowerCase()
    .replace(/https?:\/\/(?:www\.)?/g, "")
    .replace(/\/+$/, "")
    .replace(/\s+/g, " ")
    .trim();
}

function scoreCandidate(cand) {
  let score = 0;
  if (cand.is_alert) score += 100;
  const tierKey = String(cand.tier ?? "").toUpperCase();
  score += TIER_PRIORITY[tierKey] ?? 0;

  const eng = cand.engagement && typeof cand.engagement === "object" ? cand.engagement : {};
  const likes = Number(eng.likes) || 0;
  const reposts = Number(eng.reposts) || 0;
  const replies = Number(eng.replies) || 0;
  const bskySignal = likes + reposts * 2 + replies;
  if (bskySignal > 0) {
    score += Math.min(20, Math.log10(bskySignal + 1) * 7);
  }
  const velocity = Number(eng.velocity) || 0;
  const redditScore = Number(eng.score) || 0;
  const comments = Number(eng.comments) || 0;
  const redditSignal = velocity * 2 + redditScore / 50 + comments / 20;
  if (redditSignal > 0) {
    score += Math.min(20, redditSignal);
  }
  return score;
}

/**
 * Merges `brief_pool` and `recent_alerts` from `state/seen.json`, deduplicates,
 * filters to the last 16 hours (automatically expanding to 24h when sparse),
 * and ranks highest-signal entries first.
 */
export function filterBriefCandidates(seenState, nowDate = new Date(), options = {}) {
  const primaryHours = options.primaryHours ?? 16;
  const fallbackHours = options.fallbackHours ?? 24;
  const minPrimaryCount = options.minPrimaryCount ?? 5;
  const maxCandidates = options.maxCandidates ?? 40;

  const nowMs = nowDate.getTime();
  const maxFutureMs = nowMs + 10 * 60_000;

  const rawPool = Array.isArray(seenState?.brief_pool) ? seenState.brief_pool : [];
  const rawRecent = Array.isArray(seenState?.recent_alerts) ? seenState.recent_alerts : [];

  const merged = [];
  const seenUrls = new Set();
  const seenIds = new Set();
  const seenTitles = new Set();

  const tryAdd = (entry) => {
    const dt = parseIsoDate(entry.published_utc);
    if (!dt) return;
    const publishedMs = dt.getTime();
    if (publishedMs > maxFutureMs) return;

    const title = truncateText(entry.title || "", 180);
    const summary = truncateText(entry.summary || "", 420);
    if (!title && !summary) return;

    const url = sanitizeHttpUrl(entry.url);
    const urlKey = url ? normalizeKey(url) : "";
    const idKey = entry.id ? normalizeKey(entry.id) : "";
    const topicKey = entry.topic ? normalizeKey(entry.topic) : "";
    const titleKey = normalizeKey(title || summary).slice(0, 90);

    if (
      (urlKey && seenUrls.has(urlKey)) ||
      (idKey && seenIds.has(idKey)) ||
      (topicKey && seenIds.has(topicKey)) ||
      (titleKey && seenTitles.has(titleKey))
    ) {
      return;
    }

    if (urlKey) seenUrls.add(urlKey);
    if (idKey) seenIds.add(idKey);
    if (topicKey) seenIds.add(topicKey);
    if (titleKey) seenTitles.add(titleKey);

    merged.push({
      id: String(entry.id || idKey || titleKey.slice(0, 20)),
      title: title || truncateText(summary, 140),
      source: String(entry.source || "Gaming Radar").trim(),
      url,
      summary,
      published_utc: dt.toISOString(),
      publishedMs,
      tier: String(entry.tier ?? "T2").toUpperCase(),
      is_alert: Boolean(entry.is_alert),
      is_reddit: Boolean(entry.is_reddit),
      engagement:
        entry.engagement && typeof entry.engagement === "object" ? entry.engagement : {},
      verification_ru: String(entry.verification_ru ?? "").trim(),
    });
  };

  // Prefer brief_pool entries first (richer schema: url, engagement, verification_ru, summary)
  for (const item of rawPool) {
    if (!item || typeof item !== "object") continue;
    tryAdd({
      id: item.id,
      topic: item.topic || item.topic_slug || "",
      title: item.title,
      source: item.source,
      url: item.url,
      summary: item.summary,
      published_utc: item.published_utc,
      tier: item.tier ?? (item.is_alert ? "HOT" : "T1"),
      is_alert: Boolean(item.is_alert),
      is_reddit: Boolean(item.is_reddit),
      engagement: item.engagement,
      verification_ru: item.verification_ru,
    });
  }

  // Merge recent_alerts not already represented in brief_pool
  for (const rec of rawRecent) {
    if (!rec || typeof rec !== "object") continue;
    const src = String(rec.source || "Radar Alert");
    tryAdd({
      id: rec.topic || rec.summary,
      topic: rec.topic || "",
      title: rec.summary || rec.topic,
      source: src,
      url: rec.url || "",
      summary: rec.summary || "",
      published_utc: rec.sent_utc,
      tier: rec.tier || "HOT",
      is_alert: true,
      is_reddit: src.toLowerCase().startsWith("reddit"),
      engagement: {},
      verification_ru: "",
    });
  }

  const primaryCutoff = nowMs - primaryHours * 3600_000;
  const fallbackCutoff = nowMs - fallbackHours * 3600_000;

  const withinPrimary = merged.filter((c) => c.publishedMs >= primaryCutoff);
  const withinFallback = merged.filter((c) => c.publishedMs >= fallbackCutoff);

  let selected = withinPrimary;
  let windowHours = primaryHours;
  if (withinPrimary.length < minPrimaryCount && withinFallback.length > withinPrimary.length) {
    selected = withinFallback;
    windowHours = fallbackHours;
  }

  selected.sort((a, b) => {
    const scoreDiff = scoreCandidate(b) - scoreCandidate(a);
    if (scoreDiff !== 0) return scoreDiff;
    return b.publishedMs - a.publishedMs;
  });

  return {
    items: selected.slice(0, maxCandidates),
    windowHours,
    totalPoolCount: merged.length,
    updatedUtc: String(seenState?.updated_utc ?? "").trim(),
  };
}

// ----------------------------- Gemini Brief Pipeline -----------------------------

export function buildBriefPrompt(candidates, upcomingEvents = [], options = {}) {
  const windowHours = options.windowHours ?? 16;
  const localOffset = parseOffsetHours(options.localOffset, DEFAULT_LOCAL_UTC_OFFSET);
  const nowDate = options.nowDate instanceof Date ? options.nowDate : new Date();
  const nowLocalStr = formatLocalTime(nowDate, localOffset);

  const compactItems = candidates.map((c) => {
    const out = {
      title: c.title,
      source: c.source,
      url: c.url,
      summary: c.summary,
      published_utc: c.published_utc,
      tier: c.tier,
      is_alert: c.is_alert,
    };
    if (c.is_reddit) out.is_reddit = true;
    if (c.verification_ru) out.verification_ru = c.verification_ru;
    if (c.engagement && Object.keys(c.engagement).length > 0) {
      out.engagement = c.engagement;
    }
    return out;
  });

  const eventsNote =
    upcomingEvents.length > 0
      ? `\nПримечание: ближайшие события календаря (48ч) будут добавлены отдельным блоком автоматически — в массив "stories" включай ТОЛЬКО реальные новости из списка кандидатов ниже.`
      : "";

  return `Ты — жёсткий редактор игрового и техно-радара для X (Twitter).
ТЕКУЩЕЕ ВРЕМЯ: ${nowLocalStr}.
ЗАДАЧА: собери ОДИН плотный, ёмкий бриф за последние ${windowHours} часов — выбери Топ-5–7 самых громких и РАЗНЫХ историй из списка ниже (если уникальных сильных новостей меньше 5 — верни ровно столько, сколько есть, без воды).

ПРАВИЛА:
1. Главные приоритеты: GTA 6 / Rockstar, железо и техноразборы (Digital Foundry, PS5 Pro, Switch 2, NVIDIA, Valve), крупные анонсы/трейлеры AAA-студий, большие сливы (помечай «Слух:» или «Утечка:», если не подтверждено), скандалы, рекорды продаж, закрытия/увольнения.
2. ОБЪЕДИНЯЙ дубли одной и той же новости с разных источников в ОДИН пункт и бери лучшую ссылку первоисточника.
3. СТРОГИЙ ФАКТЧЕК: не выдумывай факты, цифры, даты или ссылки. Копируй "url" и "source" ТОЧНО из выбранного кандидата (если url пустой — оставь "").
4. Пиши на живом, чётком русском: короткий заголовок + 1–2 плотных фактических предложения.${eventsNote}

ФОРМАТ ОТВЕТА — строго валидный JSON без markdown-пояснений:
{
  "stories": [
    {
      "headline_ru": "Короткий хлёсткий заголовок на русском (до 105 символов)",
      "summary_ru": "1-2 плотных предложения с конкретными фактами, именами и цифрами строго из входа.",
      "source": "Точное название источника из входа",
      "url": "Точная ссылка url из входа",
      "tag_ru": "Опционально: '🚨 Срочно' | '⚠️ Слух' | '✅ Подтверждено' | ''"
    }
  ]
}

КАНДИДАТЫ ЗА ПОСЛЕДНИЕ ${windowHours} ЧАСОВ:
${JSON.stringify(compactItems)}`;
}

export function parseGeminiJsonText(rawText) {
  const cleaned = String(rawText ?? "")
    .trim()
    .replace(/^```(?:json)?\s*/i, "")
    .replace(/\s*```$/i, "")
    .trim();
  if (!cleaned) return null;

  try {
    return JSON.parse(cleaned);
  } catch {
    const start = cleaned.indexOf("{");
    const end = cleaned.lastIndexOf("}");
    if (start !== -1 && end > start) {
      try {
        return JSON.parse(cleaned.slice(start, end + 1));
      } catch {
        return null;
      }
    }
    return null;
  }
}

export function getGeminiModelOrder(env) {
  const preferred = String(env?.GEMINI_MODEL ?? "").trim();
  const models = [];
  if (preferred) models.push(preferred);
  for (const m of DEFAULT_GEMINI_MODELS) {
    if (!models.includes(m)) models.push(m);
  }
  return models;
}

/**
 * Calls Gemini Flash with automatic model failover:
 * `gemini-3.5-flash` -> `gemini-3.5-flash-lite` -> `gemini-3.1-flash-lite`.
 */
export async function callGeminiBrief(apiKey, prompt, env = {}, deps = {}) {
  const key = String(apiKey ?? "").trim();
  if (!key) {
    return { stories: null, model: null, errors: ["GEMINI_API_KEY missing"] };
  }

  const fetchImpl = deps.fetchImpl ?? globalThis.fetch;
  const timeoutMs = deps.timeoutMs ?? 12_000;
  const models = getGeminiModelOrder(env);
  const errors = [];

  const requestBody = JSON.stringify({
    contents: [{ role: "user", parts: [{ text: prompt }] }],
    generationConfig: {
      temperature: 0.2,
      responseMimeType: "application/json",
    },
  });

  for (const model of models) {
    const endpoint = `https://generativelanguage.googleapis.com/v1beta/models/${encodeURIComponent(model)}:generateContent`;
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeoutMs);
    try {
      const resp = await fetchImpl(endpoint, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "x-goog-api-key": key,
        },
        body: requestBody,
        signal: controller.signal,
      });

      if (!resp.ok) {
        const errBody = (await resp.text().catch(() => "")).slice(0, 180).replace(/\s+/g, " ");
        errors.push(`${model}: HTTP ${resp.status} ${errBody}`);
        continue;
      }

      const data = await resp.json();
      const parts = data?.candidates?.[0]?.content?.parts;
      const text = Array.isArray(parts)
        ? parts.map((p) => (typeof p?.text === "string" ? p.text : "")).join("\n").trim()
        : "";
      const parsed = parseGeminiJsonText(text);
      const stories = Array.isArray(parsed?.stories)
        ? parsed.stories.filter((s) => s && typeof s === "object" && (s.headline_ru || s.summary_ru))
        : [];
      if (stories.length > 0) {
        return { stories: stories.slice(0, 7), model, errors };
      }
      errors.push(`${model}: empty or invalid JSON stories`);
    } catch (err) {
      errors.push(`${model}: ${err?.name === "AbortError" ? "timeout" : String(err?.message || err)}`);
    } finally {
      clearTimeout(timer);
    }
  }

  return { stories: null, model: null, errors };
}

export function buildFallbackStories(candidates, limit = 6) {
  return candidates.slice(0, limit).map((c) => {
    let tag = c.verification_ru || "";
    if (!tag && c.tier === "RED") tag = "🚨 Срочно";
    else if (!tag && c.is_reddit) tag = "⚠️ Reddit";
    return {
      headline_ru: truncateText(c.title, 110),
      summary_ru: truncateText(c.summary || "Подробности в первоисточнике.", 240),
      source: c.source || "Первоисточник",
      url: c.url || "",
      tag_ru: tag,
    };
  });
}

function formatUpcomingEventsBlock(upcomingEvents, nowDate, localOffset, schedulerOffset) {
  if (!upcomingEvents || upcomingEvents.length === 0) return "";
  const lines = ["\n\n📅 <b>Ближайшие события (48ч):</b>"];
  for (const ev of upcomingEvents.slice(0, 5)) {
    const localParts = getOffsetParts(ev.targetDate, localOffset);
    const localStr = formatLocalTime(ev.targetDate, localOffset);
    const xStr = formatSchedulerTime(ev.targetDate, schedulerOffset, localParts);
    const countdown = formatCountdownRu(ev.targetDate, nowDate);
    const title = escapeHtml(truncateText(ev.title_ru || ev.id || "Событие", 100));
    const url = sanitizeHttpUrl(ev.url);
    const linkPart = url ? ` · <a href="${escapeHtml(url)}">линк</a>` : "";
    lines.push(
      `• <b>${title}</b> — ${escapeHtml(localStr)} · <b>${escapeHtml(xStr)}</b> (${escapeHtml(countdown)})${linkPart}`,
    );
  }
  return lines.join("\n");
}

/**
 * Formats ONE crisp Russian HTML brief message with numbered Top 5-7 stories
 * plus any upcoming events within 48h.
 */
export function formatBriefMessage(stories, upcomingEvents = [], nowDate = new Date(), options = {}) {
  const windowHours = options.windowHours ?? 16;
  const localOffset = parseOffsetHours(options.localOffset, DEFAULT_LOCAL_UTC_OFFSET);
  const schedulerOffset = parseOffsetHours(options.schedulerOffset, DEFAULT_SCHEDULER_UTC_OFFSET);
  const fallbackMode = Boolean(options.fallbackMode);

  const nowLocalStr = formatLocalTime(nowDate, localOffset);
  const nowXStr = formatSchedulerTime(nowDate, schedulerOffset);

  const validStories = Array.isArray(stories) ? stories.slice(0, 7) : [];
  const headerLines = [
    `📋 <b>Бриф за ${escapeHtml(windowHours)}ч — Топ-${validStories.length}</b>`,
    `🕒 ${escapeHtml(nowLocalStr)} · ${escapeHtml(nowXStr)}`,
  ];
  if (fallbackMode) {
    headerLines.push("<i>⚡ Резервный режим (Gemini временно недоступен)</i>");
  }
  const header = headerLines.join("\n");

  const eventsBlock = formatUpcomingEventsBlock(
    upcomingEvents,
    nowDate,
    localOffset,
    schedulerOffset,
  );

  // Reserve budget for header + 48h events block so everything stays in ONE Telegram message
  const maxStoriesBudget = Math.max(800, TELEGRAM_MAX_LEN - header.length - eventsBlock.length);

  const renderStoryBlocks = (summaryMaxLen) =>
    validStories.map((st, idx) => {
      const headline = escapeHtml(truncateText(st.headline_ru || st.title || "Новость", 115));
      const summary = escapeHtml(truncateText(st.summary_ru || st.summary || "", summaryMaxLen));
      const source = escapeHtml(truncateText(st.source || "Источник", 60));
      const url = sanitizeHttpUrl(st.url);
      const tag = escapeHtml(truncateText(st.tag_ru || "", 60));
      const tagSuffix = tag ? ` · ${tag}` : "";
      const linkLine = url
        ? `🔗 <a href="${escapeHtml(url)}">${source}</a>${tagSuffix}`
        : `📌 ${source}${tagSuffix}`;

      const lines = [`<b>${idx + 1}. ${headline}</b>`];
      if (summary) lines.push(summary);
      lines.push(linkLine);
      return lines.join("\n");
    });

  let summaryCap = 280;
  let storyBody = renderStoryBlocks(summaryCap).join("\n\n");
  while (storyBody.length + 2 > maxStoriesBudget && summaryCap > 100) {
    summaryCap -= 40;
    storyBody = renderStoryBlocks(summaryCap).join("\n\n");
  }

  let message = `${header}\n\n${storyBody}${eventsBlock}`;
  if (message.length > TELEGRAM_MAX_LEN) {
    // Drop overflow stories gracefully from the end without breaking HTML tags
    const kept = [];
    let len = header.length + eventsBlock.length;
    for (const blk of renderStoryBlocks(140)) {
      if (len + blk.length + 2 > TELEGRAM_MAX_LEN) break;
      kept.push(blk);
      len += blk.length + 2;
    }
    message = `${header}\n\n${kept.join("\n\n")}${eventsBlock}`;
  }

  return message;
}

export function formatEmptyBriefMessage(upcomingEvents = [], nowDate = new Date(), options = {}) {
  const localOffset = parseOffsetHours(options.localOffset, DEFAULT_LOCAL_UTC_OFFSET);
  const schedulerOffset = parseOffsetHours(options.schedulerOffset, DEFAULT_SCHEDULER_UTC_OFFSET);
  const updatedUtc = options.updatedUtc ? parseIsoDate(options.updatedUtc) : null;

  const nowLocalStr = formatLocalTime(nowDate, localOffset);
  const nowXStr = formatSchedulerTime(nowDate, schedulerOffset);
  const lastSyncLine = updatedUtc
    ? `\n🔄 Последний скан радара: ${escapeHtml(formatLocalTime(updatedUtc, localOffset))}`
    : "";

  const eventsBlock = formatUpcomingEventsBlock(
    upcomingEvents,
    nowDate,
    localOffset,
    schedulerOffset,
  );

  return (
    `📋 <b>Бриф за 16ч</b>\n` +
    `🕒 ${escapeHtml(nowLocalStr)} · ${escapeHtml(nowXStr)}\n\n` +
    `За последние 16–24 часа в базе радара пока нет свежих записей для сводки. ` +
    `Как только пройдёт следующий цикл сканирования (каждые 15 минут), бриф заполнится автоматически.` +
    `${lastSyncLine}${eventsBlock}`
  );
}

export function formatStartMessage() {
  return (
    `🛰 <b>First-Source Gaming Radar v3.0</b>\n\n` +
    `Кнопки закреплены внизу экрана:\n` +
    `• <b>📋 Бриф (16ч)</b> (или /brief) — главные новости за 16 часов + события на 48ч\n` +
    `• <b>📅 Календарь</b> (или /calendar) — расписание всех ближайших игровых событий (UTC+2 и X)`
  );
}

// ----------------------------- Remote Fetch & Telegram API -----------------------------

async function fetchJsonWithTimeout(url, timeoutMs = 10_000, fetchImpl = globalThis.fetch) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const resp = await fetchImpl(url, {
      method: "GET",
      headers: {
        "User-Agent": "GamingRSSRadarWorker/3.0",
        "Cache-Control": "no-cache",
      },
      signal: controller.signal,
    });
    if (!resp.ok) {
      throw new Error(`HTTP ${resp.status} fetching ${url}`);
    }
    return await resp.json();
  } finally {
    clearTimeout(timer);
  }
}

export async function sendTelegramChatAction(token, chatId, action = "typing", deps = {}) {
  const botToken = String(token ?? "").trim();
  if (!botToken) return false;
  const fetchImpl = deps.fetchImpl ?? globalThis.fetch;
  try {
    const resp = await fetchImpl(`https://api.telegram.org/bot${botToken}/sendChatAction`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ chat_id: chatId, action }),
    });
    return Boolean(resp.ok);
  } catch {
    return false;
  }
}

export async function sendTelegramMessage(token, chatId, htmlText, options = {}, deps = {}) {
  const botToken = String(token ?? "").trim();
  if (!botToken) {
    throw new Error("TELEGRAM_BOT_TOKEN is not configured");
  }
  const fetchImpl = deps.fetchImpl ?? globalThis.fetch;
  const endpoint = `https://api.telegram.org/bot${botToken}/sendMessage`;
  const replyMarkup = options.replyMarkup ?? PERSISTENT_KEYBOARD;

  const htmlPayload = {
    chat_id: chatId,
    text: htmlText,
    parse_mode: "HTML",
    disable_web_page_preview: true,
    reply_markup: replyMarkup,
  };

  const resp = await fetchImpl(endpoint, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(htmlPayload),
  });

  if (resp.ok) {
    const data = await resp.json().catch(() => ({ ok: true }));
    if (data?.ok !== false) return data;
  }

  // Fallback to plain text if Telegram rejects HTML markup (HTTP 400)
  if (resp.status === 400) {
    const plainPayload = {
      chat_id: chatId,
      text: stripHtml(htmlText).slice(0, TELEGRAM_MAX_LEN),
      disable_web_page_preview: true,
      reply_markup: replyMarkup,
    };
    const retryResp = await fetchImpl(endpoint, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(plainPayload),
    });
    if (retryResp.ok) {
      return await retryResp.json().catch(() => ({ ok: true }));
    }
    throw new Error(`Telegram sendMessage plain fallback failed with HTTP ${retryResp.status}`);
  }

  throw new Error(`Telegram sendMessage failed with HTTP ${resp.status}`);
}

// ----------------------------- Update Orchestrator -----------------------------

/**
 * Processes a single Telegram webhook Update object asynchronously.
 * Safe to invoke inside `ctx.waitUntil(...)` or directly from unit tests.
 */
export async function handleUpdate(update, env = {}, deps = {}) {
  const message = update?.message;
  const chatId = message?.chat?.id;
  if (!isAuthorizedChat(chatId, env)) {
    return { handled: false, reason: "unauthorized_chat" };
  }

  const command = routeCommand(message?.text);
  if (!command) {
    return { handled: false, reason: "ignored_text" };
  }

  const fetchImpl = deps.fetchImpl ?? globalThis.fetch;
  const nowDate = deps.nowDate instanceof Date ? deps.nowDate : new Date();
  const rawBase = String(env?.GITHUB_RAW_BASE || DEFAULT_GITHUB_RAW_BASE).replace(/\/+$/, "");
  const localOffset = parseOffsetHours(env?.LOCAL_UTC_OFFSET, DEFAULT_LOCAL_UTC_OFFSET);
  const schedulerOffset = parseOffsetHours(env?.SCHEDULER_UTC_OFFSET, DEFAULT_SCHEDULER_UTC_OFFSET);
  const tgToken = env?.TELEGRAM_BOT_TOKEN;

  if (command === "start") {
    const reply = formatStartMessage();
    await sendTelegramMessage(tgToken, chatId, reply, {}, { fetchImpl });
    return { handled: true, command: "start", text: reply };
  }

  if (command === "calendar") {
    const cacheBust = nowDate.getTime();
    try {
      const eventsData = await fetchJsonWithTimeout(
        `${rawBase}/events.json?t=${cacheBust}`,
        8_000,
        fetchImpl,
      );
      const reply = formatCalendarMessage(eventsData, nowDate, { localOffset, schedulerOffset });
      await sendTelegramMessage(tgToken, chatId, reply, {}, { fetchImpl });
      return { handled: true, command: "calendar", text: reply };
    } catch {
      const errReply =
        "⚠️ Не удалось загрузить <code>events.json</code> с GitHub. Попробуй через минуту.";
      await sendTelegramMessage(tgToken, chatId, errReply, {}, { fetchImpl });
      return { handled: true, command: "calendar", error: "events_fetch_failed", text: errReply };
    }
  }

  // command === "brief"
  const cacheBust = nowDate.getTime();

  const [, seenResult, eventsResult] = await Promise.allSettled([
    sendTelegramChatAction(tgToken, chatId, "typing", { fetchImpl }),
    fetchJsonWithTimeout(`${rawBase}/state/seen.json?t=${cacheBust}`, 10_000, fetchImpl),
    fetchJsonWithTimeout(`${rawBase}/events.json?t=${cacheBust}`, 8_000, fetchImpl),
  ]);

  if (seenResult.status !== "fulfilled") {
    const errReply =
      "⚠️ Не удалось загрузить базу новостей (<code>state/seen.json</code>) с GitHub. Попробуй через минуту.";
    await sendTelegramMessage(tgToken, chatId, errReply, {}, { fetchImpl });
    return { handled: true, command: "brief", error: "state_fetch_failed", text: errReply };
  }

  const seenState = seenResult.value;
  const eventsData = eventsResult.status === "fulfilled" ? eventsResult.value : { events: [] };
  const upcoming48h = filterUpcomingEvents(eventsData, nowDate, 48);

  const { items: candidates, windowHours, updatedUtc } = filterBriefCandidates(
    seenState,
    nowDate,
  );

  if (candidates.length === 0) {
    const emptyReply = formatEmptyBriefMessage(upcoming48h, nowDate, {
      localOffset,
      schedulerOffset,
      updatedUtc,
    });
    await sendTelegramMessage(tgToken, chatId, emptyReply, {}, { fetchImpl });
    return { handled: true, command: "brief", empty: true, text: emptyReply };
  }

  const prompt = buildBriefPrompt(candidates, upcoming48h, {
    windowHours,
    localOffset,
    nowDate,
  });

  const geminiRes = await callGeminiBrief(env?.GEMINI_API_KEY, prompt, env, {
    fetchImpl,
    timeoutMs: deps.geminiTimeoutMs ?? 12_000,
  });

  const fallbackMode = !geminiRes.stories;
  const finalStories = geminiRes.stories ?? buildFallbackStories(candidates, 6);

  const briefReply = formatBriefMessage(finalStories, upcoming48h, nowDate, {
    windowHours,
    localOffset,
    schedulerOffset,
    fallbackMode,
  });

  await sendTelegramMessage(tgToken, chatId, briefReply, {}, { fetchImpl });
  return {
    handled: true,
    command: "brief",
    windowHours,
    model: geminiRes.model,
    fallbackMode,
    text: briefReply,
  };
}

// ----------------------------- Cloudflare Worker Entrypoint -----------------------------

export default {
  async fetch(request, env, ctx) {
    const method = request.method.toUpperCase();

    if (method === "GET") {
      return new Response(
        JSON.stringify({ ok: true, service: "gaming-rss-radar-bot", version: "3.0" }),
        {
          status: 200,
          headers: { "content-type": "application/json; charset=utf-8" },
        },
      );
    }

    if (method !== "POST") {
      return new Response("Method Not Allowed", { status: 405 });
    }

    if (!verifySecretToken(request, env)) {
      return new Response("Forbidden", { status: 403 });
    }

    let update;
    try {
      update = await request.json();
    } catch {
      return new Response("Bad Request", { status: 400 });
    }

    const chatId = update?.message?.chat?.id;
    if (!isAuthorizedChat(chatId, env)) {
      return new Response("OK", { status: 200 });
    }

    const work = handleUpdate(update, env).catch((err) => {
      console.error("Worker handleUpdate error:", err?.message || err);
    });

    if (ctx && typeof ctx.waitUntil === "function") {
      ctx.waitUntil(work);
    } else {
      await work;
    }

    return new Response("OK", { status: 200 });
  },
};
