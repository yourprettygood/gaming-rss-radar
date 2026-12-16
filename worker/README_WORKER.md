# First-Source Gaming Radar v3.0 — Cloudflare Worker (Telegram Bot Webhook)

Instant (~3–5 sec) on-demand Russian gaming briefs and event calendar directly in Telegram for **$0/month** on Cloudflare Workers Free Tier (100,000 requests/day).

## What It Does
- **Zero dependencies** — single pure ES module (`worker.js`), no build step or npm runtime packages.
- **Persistent pinned buttons** in Telegram (`📋 Бриф (16ч)` and `📅 Календарь`):
  - `📋 Бриф (16ч)` or `/brief` — sends `typing...`, fetches fresh `state/seen.json` + `events.json` from GitHub raw (`?t=<now>`), selects the last 16h candidates (expanding to 24h if sparse), summarizes Top 5–7 distinct stories via Gemini Flash (`gemini-3.5-flash` -> `gemini-3.5-flash-lite` -> `gemini-3.1-flash-lite`) with graceful no-AI fallback, and appends any upcoming events within 48h in one clean Russian HTML message.
  - `📅 Календарь` or `/calendar` — fetches `events.json`, sorts upcoming events chronologically, formats Chisinau (`UTC+2`) + X Scheduler (`UTC-4`, `AM/PM`) timestamps + Russian countdown + content angle in `<1` second.
  - `/start` or `/help` — shows a quick welcome and re-pins the persistent keyboard.
- **Security & reliability:**
  - Validates `X-Telegram-Bot-Api-Secret-Token` against `WEBHOOK_SECRET` (constant-time compare, returns `403 Forbidden` on mismatch).
  - Strictly locks responses to `TELEGRAM_CHAT_ID` (silently returns `200 OK` to all other chats/users without calling `ctx.waitUntil`).
  - Returns `200 OK` to Telegram immediately and executes fetches + Gemini inside `ctx.waitUntil(...)` so Telegram never retries slow AI responses.

---

## Option 1: 1-Click GitHub Actions Deploy (Recommended — Zero Secret Re-Entry!)

Because `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, and `GEMINI_API_KEY` are **already saved** in your GitHub repository secrets, you do **not** need to re-enter them or install anything locally!

### Step 1: Create a Cloudflare API Token (30 seconds)
1. Open [Cloudflare API Tokens](https://dash.cloudflare.com/profile/api-tokens) -> **Create Token**.
2. Choose the **"Edit Cloudflare Workers"** template -> **Continue to summary** -> **Create Token** -> copy the token.

### Step 2: Add `CLOUDFLARE_API_TOKEN` to GitHub Secrets
1. Open your repo **Settings -> Secrets and variables -> Actions -> New repository secret**.
2. Name: `CLOUDFLARE_API_TOKEN`, Value: paste your token -> **Add secret**.
   *(Optional: if your Cloudflare user belongs to multiple accounts, also add `CLOUDFLARE_ACCOUNT_ID`. Optional `WEBHOOK_SECRET` can also be added, or left unset to auto-generate a strong random secret on deploy.)*

### Step 3: Run the Workflow
1. Open **Actions -> Deploy Telegram Worker (Cloudflare) -> Run workflow** (or run `gh workflow run deploy-worker.yml`).
2. The workflow automatically:
   - Runs `node --test worker/test_worker.mjs`
   - Deploys `worker/` via `wrangler deploy` and auto-detects the live `https://gaming-rss-radar-bot.<subdomain>.workers.dev` URL
   - Uploads `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `GEMINI_API_KEY`, and `WEBHOOK_SECRET` securely via stdin (`wrangler secret put`, never printed)
   - Verifies Worker `GET /` health, registers Telegram `setWebhook` (with `secret_token`), and confirms via `getWebhookInfo`

Then open your bot in Telegram, send `/start`, and tap **`📅 Календарь`** or **`📋 Бриф (16ч)`**!

---

## Option 2: Local CLI Deploy (2 Minutes)

Prerequisites: Node.js 18+ and a free Cloudflare account.

### 1. Authenticate Wrangler with Cloudflare
```powershell
cd d:\twttr\cloud_radar\worker
npx wrangler login
npx wrangler whoami
```
*(A browser tab will open — sign in to Cloudflare and approve Wrangler.)*

### 2. Deploy the Worker
```powershell
npx wrangler deploy
```
Copy the deployed `workers.dev` URL printed by Wrangler, e.g.:
`https://gaming-rss-radar-bot.<your-subdomain>.workers.dev`

### 3. Generate a Webhook Secret & Upload Encrypted Secrets
Generate a strong random `WEBHOOK_SECRET` (save it for step 4):
```powershell
$WEBHOOK_SECRET = -join ((48..57) + (65..90) + (97..122) | Get-Random -Count 32 | ForEach-Object {[char]$_})
Write-Host "Use this secret in wrangler AND setWebhook (do not commit):"
$WEBHOOK_SECRET
```

Upload all 4 required encrypted secrets to Cloudflare Workers (paste each value when prompted — never commit secrets to git):
```powershell
npx wrangler secret put TELEGRAM_BOT_TOKEN
npx wrangler secret put TELEGRAM_CHAT_ID
npx wrangler secret put GEMINI_API_KEY
npx wrangler secret put WEBHOOK_SECRET
```

### 4. Register & Verify the Telegram Webhook
Replace `<BOT_TOKEN>`, `<YOUR_WORKER_URL>`, and `<WEBHOOK_SECRET>` and run in PowerShell:
```powershell
$BOT_TOKEN = "<BOT_TOKEN>"
$WORKER_URL = "https://gaming-rss-radar-bot.<your-subdomain>.workers.dev"
$WEBHOOK_SECRET = "<WEBHOOK_SECRET>"

$body = @{
    url = $WORKER_URL
    secret_token = $WEBHOOK_SECRET
    allowed_updates = @("message")
    drop_pending_updates = $true
} | ConvertTo-Json

Invoke-RestMethod -Method Post `
    -Uri "https://api.telegram.org/bot$BOT_TOKEN/setWebhook" `
    -ContentType "application/json" `
    -Body $body

# Verify Worker health + Telegram webhook registration
Invoke-RestMethod -Method Get -Uri $WORKER_URL
Invoke-RestMethod -Method Get -Uri "https://api.telegram.org/bot$BOT_TOKEN/getWebhookInfo"
```

---

## Option 3: Dashboard-Only Deploy (No CLI Needed)

1. Open [Cloudflare Dashboard](https://dash.cloudflare.com/) -> **Workers & Pages** -> **Create** -> **Create Worker**.
2. Name it `gaming-rss-radar-bot`, click **Deploy**, then **Edit Code**, paste the full contents of `worker.js`, and click **Deploy**.
3. Go to **Settings -> Variables and Secrets** and add:
   - Plaintext Variables:
     - `GITHUB_RAW_BASE` = `https://raw.githubusercontent.com/yourprettygood/gaming-rss-radar/main`
     - `LOCAL_UTC_OFFSET` = `2`
     - `SCHEDULER_UTC_OFFSET` = `-4`
     - `GEMINI_MODEL` = `gemini-3.5-flash`
   - Encrypted Secrets (Type: **Secret**):
     - `TELEGRAM_BOT_TOKEN`
     - `TELEGRAM_CHAT_ID`
     - `GEMINI_API_KEY`
     - `WEBHOOK_SECRET` (random 32+ char alphanumeric string)
4. Run step 4 of Option 2 above (`setWebhook` with `url` and `secret_token`) to connect Telegram to your new `workers.dev` URL.

---

## Local Verification & Unit Tests

Dry-run Cloudflare bundle validation (no Cloudflare login needed):
```powershell
cd d:\twttr\cloud_radar\worker
npx wrangler deploy --dry-run
```

Run automated Node.js unit tests (built-in `node:test`, zero dependencies):
```powershell
cd d:\twttr\cloud_radar\worker
node --test test_worker.mjs
```
