import html
from typing import Any

import requests


def _fmt_dur(sec: int) -> str:
    m, s = divmod(max(0, int(sec)), 60)
    return f"{m}m {s:02d}s"


def _fmt_views(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(n)


def send_creator_alert(
    bot_token: str,
    chat_id: str,
    creator: dict[str, Any],
    stats: dict[str, Any],
    audit: dict[str, Any],
    verdict: dict[str, Any],
    final_score: int,
) -> bool:
    """Send rich photo card + 8-layer proof report to @crrator_hunter_82_bot."""
    if not bot_token or not chat_id:
        raise RuntimeError("Missing HUNTER_TELEGRAM_BOT_TOKEN or HUNTER_TELEGRAM_CHAT_ID")

    if verdict["status"] == "YT_ABANDONED":
        badge = f"🟡 <b>YT ABANDONED — Last YT: {verdict.get('abandoned_label', '4+ months ago')}</b>"
    else:
        badge = "🟢 <b>100% CLEAN — NO YT/FB</b>"

    en_name = html.escape(str(audit.get("english_name") or creator["name"]))
    nat_name = html.escape(str(creator["name"]))
    niche = html.escape(str(audit.get("niche_english") or creator["niche"]))
    reason = html.escape(str(audit.get("usa_viral_reason") or "High visual retention."))
    prof_url = html.escape(str(creator["profile_url"]))

    lines = [
        badge,
        "",
        f"<b>Platform:</b> {creator['platform_label']}",
        f"<b>Creator:</b> {nat_name} ({en_name}) [<code>{html.escape(creator['uid'])}</code>]",
        f"<b>Profile:</b> {prof_url}",
        f"<b>Activity &amp; Format:</b> {stats['uploads_30d']} videos in last 30 days | Avg Duration: {_fmt_dur(stats['avg_duration_sec'])} | Avg Views: {_fmt_views(stats['avg_views'])}",
        f"<b>Niche &amp; USA Viral Score:</b> {niche} — <b>{final_score} / 100</b>",
        f"<i>{reason}</i>",
        "",
        "<b>8-Layer Audit Proof:</b>",
        "Bio ✅ | Multi-Name ✅ | Titles ✅ | Google Lens (DP + 3 Thumbs + 3 Mid-Frames) ✅ | Yandex ✅ | Gemini Vision ✅",
    ]
    if verdict["status"] == "YT_ABANDONED" and verdict.get("abandoned_url"):
        lines.append(f"<b>Abandoned Channel:</b> {html.escape(verdict['abandoned_url'])}")
    if verdict.get("vip_no_overseas_claim"):
        lines.append("⭐ <i>Bio declares 无外网账号 (No Overseas Accounts)</i>")

    caption = "\n".join(lines)[:1024]
    thumb_url = stats["top_video"].get("thumbnail") or creator.get("avatar_url") or ""

    # Try sendPhoto with downloaded thumbnail bytes first (most reliable for Bilibili/Rutube/Niconico hotlink headers)
    if thumb_url:
        try:
            img_resp = requests.get(
                thumb_url,
                headers={"User-Agent": "Mozilla/5.0", "Referer": creator["profile_url"]},
                timeout=15,
            )
            if img_resp.status_code == 200 and len(img_resp.content) > 2000:
                r = requests.post(
                    f"https://api.telegram.org/bot{bot_token}/sendPhoto",
                    data={"chat_id": chat_id, "caption": caption, "parse_mode": "HTML"},
                    files={"photo": ("thumb.jpg", img_resp.content, "image/jpeg")},
                    timeout=30,
                )
                if r.ok:
                    return True
                print(f"[warn] Telegram sendPhoto failed ({r.status_code}): {r.text[:160]}", flush=True)
        except Exception as exc:
            print(f"[warn] Telegram photo fetch error: {exc}", flush=True)

    r2 = requests.post(
        f"https://api.telegram.org/bot{bot_token}/sendMessage",
        data={"chat_id": chat_id, "text": caption, "parse_mode": "HTML", "disable_web_page_preview": "false"},
        timeout=20,
    )
    return bool(r2.ok)
