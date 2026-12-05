# Gaming RSS Radar

Lightweight Python + GitHub Actions RSS aggregator that monitors primary gaming & hardware feeds, filters high-impact updates with Gemini Flash, and delivers concise Telegram alerts.

## Monitored Sources (21 Primary Feeds)
- **Direct / Official:** GitHub DMCA notices, SEC EDGAR filings (NVDA, TTWO), official YouTube RSS feeds (Digital Foundry, Rockstar Games, The Game Awards, PlayStation, Xbox, Nintendo), PlayStation Blog, Xbox Wire, Steam News.
- **Fast News & Hardware:** Gematsu, RockstarINTEL, Insider Gaming, VideoCardz, VGC, GamesIndustry.biz, Eurogamer, Push Square, Nintendo Life.

## Setup
Configure the following encrypted repository secrets under **Settings -> Secrets and variables -> Actions**:
- `GEMINI_API_KEY` — Google AI Studio API key
- `TELEGRAM_BOT_TOKEN` — Telegram bot token
- `TELEGRAM_CHAT_ID` — Target Telegram chat ID

Trigger manually via **Actions -> First-Source Gaming Radar -> Run workflow** or rely on the automated `schedule` trigger.
