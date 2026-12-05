# Gaming RSS Radar

Lightweight Python + GitHub Actions RSS aggregator that monitors primary gaming & hardware feeds, filters high-impact updates with Gemini Flash, and delivers concise Telegram alerts.

## Monitored Sources (30 Primary Feeds)
- **Tier 0 (Direct / Official):** GitHub DMCA notices, SEC EDGAR filings (NVDA, TTWO), official YouTube RSS feeds (Digital Foundry, Rockstar Games, The Game Awards, Valve, NVIDIA GeForce, FromSoftware, CD PROJEKT RED, Larian Studios).
- **Tier 1 (Platforms, Studios & Fast Insiders):** YouTube (PlayStation, Xbox, Nintendo America, Capcom USA, Bethesda Softworks), PlayStation Blog, Xbox Wire, Steam News, Gematsu, RockstarINTEL, Insider Gaming, VideoCardz, MP1st, DSOGaming.
- **Tier 2 (Backup News & Industry):** VGC, GamesIndustry.biz, Eurogamer, Push Square, Nintendo Life.

## Architecture
- **Zero external dependencies** (Python 3.11+ standard library only).
- **Two-pass Gemini Flash pipeline:** strict triage pass -> full-article / cleaned-description enrichment -> fact-grounded Russian Telegram alerts.
- **48h semantic deduplication:** remembers recently alerted topics in `state/seen.json` so reprints from other outlets don't spam Telegram (only genuine major updates pass through as `[UPDATE]`).

## Setup
Configure the following encrypted repository secrets under **Settings -> Secrets and variables -> Actions**:
- `GEMINI_API_KEY` — Google AI Studio API key
- `TELEGRAM_BOT_TOKEN` — Telegram bot token
- `TELEGRAM_CHAT_ID` — Target Telegram chat ID

Trigger manually via **Actions -> First-Source Gaming Radar -> Run workflow** or rely on the automated `schedule` trigger.
