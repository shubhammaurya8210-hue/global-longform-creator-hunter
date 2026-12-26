# Global Long-Form Creator Hunter (`Bilibili` + `Rutube` + `Niconico`) -> `@crrator_hunter_82_bot`

100% Cloud-Native (GitHub Actions, **0% Laptop Storage**) multi-platform creator discovery and 8-layer YT/FB verification system.

## Schedule & Controls
- Runs automatically every **3 hours** (`0 */3 * * *`) via `.github/workflows/creator_hunter.yml`.
- Daily cap: **`MAX_DAILY_ALERTS = 12`** (balanced ~5 Bilibili, ~4 Rutube, ~3 Niconico), max **`2`** alerts per run, strictly scoring **`>= 85/100`**.
- **1-Click Stop (after 3–4 day hunt):** Go to **Actions -> Global Long-Form Creator Hunter -> `...` menu -> Disable workflow**.

## Required GitHub Secrets
- `HUNTER_TELEGRAM_BOT_TOKEN` (for `@crrator_hunter_82_bot`)
- `HUNTER_TELEGRAM_CHAT_ID` (`5873244906`)
- `GEMINI_API_KEY`
- `BILIBILI_COOKIES_TXT`
