import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .quality_filter import apply_hard_filters, gemini_human_ypp_audit
from .scorer import score_creator_usa_potential
from .scouts.bilibili_scout import scout_bilibili_creators
from .scouts.niconico_scout import scout_niconico_creators
from .scouts.rutube_scout import scout_rutube_creators
from .telegram_notifier import send_creator_alert
from .verifier_8layer import verify_creator_8layer

# Balanced daily targets across 12 alerts/day (~5 Bilibili, ~4 Rutube, ~3 Niconico)
DAILY_PLATFORM_TARGETS = {"bilibili": 5, "rutube": 4, "niconico": 3}


def _load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main() -> int:
    root = Path(__file__).resolve().parent.parent
    state_dir = root / "state"
    checked_path = state_dir / "checked_creators.json"
    quota_path = state_dir / "daily_quota.json"
    cursor_path = state_dir / "keyword_cursor.json"

    bot_token = os.environ.get("HUNTER_TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("HUNTER_TELEGRAM_CHAT_ID", "5873244906").strip()
    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip() or None
    cookies_txt = os.environ.get("BILIBILI_COOKIES_TXT", "").strip()

    max_daily = int(os.environ.get("MAX_DAILY_ALERTS", "12") or "12")
    max_per_run = int(os.environ.get("MAX_PER_RUN", "2") or "2")
    min_dur = int(os.environ.get("MIN_DURATION_SEC", "120") or "120")
    min_30d = int(os.environ.get("MIN_UPLOADS_LAST_30D", "5") or "5")
    min_views = int(os.environ.get("MIN_AVG_VIEWS", "15000") or "15000")

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    quota = _load_json(quota_path, {"date": today, "sent_total": 0, "sent_by_platform": {"bilibili": 0, "rutube": 0, "niconico": 0}})
    if quota.get("date") != today:
        quota = {"date": today, "sent_total": 0, "sent_by_platform": {"bilibili": 0, "rutube": 0, "niconico": 0}}

    remaining_today = max(0, max_daily - int(quota.get("sent_total") or 0))
    if remaining_today <= 0:
        print(f"[main] Daily cap reached ({quota['sent_total']}/{max_daily}) for {today}. Exiting cleanly.", flush=True)
        return 0

    target_this_run = min(max_per_run, remaining_today)
    checked_data = _load_json(checked_path, {"checked": {}})
    checked_map: dict[str, Any] = checked_data.get("checked") or {}
    checked_keys = set(checked_map.keys())
    cursor = _load_json(
        cursor_path,
        {"bilibili_idx": 0, "bilibili_round": 0, "rutube_idx": 0, "rutube_round": 0, "niconico_idx": 0, "niconico_round": 0},
    )

    # Order platforms prioritizing those furthest below their daily target share
    sent_by_plat = quota.get("sent_by_platform") or {"bilibili": 0, "rutube": 0, "niconico": 0}
    plat_order = sorted(
        ("bilibili", "rutube", "niconico"),
        key=lambda p: (sent_by_plat.get(p, 0) / max(1, DAILY_PLATFORM_TARGETS[p])),
    )

    pool: list[dict[str, Any]] = []
    skipped_pre: dict[str, dict[str, Any]] = {}
    if "bilibili" in plat_order:
        try:
            b_cands, b_next, b_round = scout_bilibili_creators(
                cookies_txt,
                checked_keys,
                cursor_idx=int(cursor.get("bilibili_idx") or 0),
                round_idx=int(cursor.get("bilibili_round") or 0),
                min_duration_sec=min_dur,
                skipped_out=skipped_pre,
            )
            cursor["bilibili_idx"] = b_next
            cursor["bilibili_round"] = b_round
            pool.extend(b_cands)
        except Exception as exc:
            print(f"[warn] [bilibili_scout] isolated failure (continuing other platforms): {exc}", flush=True)
    if "rutube" in plat_order:
        try:
            r_cands, r_next, r_round = scout_rutube_creators(
                checked_keys,
                cursor_idx=int(cursor.get("rutube_idx") or 0),
                round_idx=int(cursor.get("rutube_round") or 0),
                min_duration_sec=min_dur,
                skipped_out=skipped_pre,
            )
            cursor["rutube_idx"] = r_next
            cursor["rutube_round"] = r_round
            pool.extend(r_cands)
        except Exception as exc:
            print(f"[warn] [rutube_scout] isolated failure (continuing other platforms): {exc}", flush=True)
    if "niconico" in plat_order:
        try:
            n_cands, n_next, n_round = scout_niconico_creators(
                checked_keys,
                cursor_idx=int(cursor.get("niconico_idx") or 0),
                round_idx=int(cursor.get("niconico_round") or 0),
                min_duration_sec=min_dur,
                skipped_out=skipped_pre,
            )
            cursor["niconico_idx"] = n_next
            cursor["niconico_round"] = n_round
            pool.extend(n_cands)
        except Exception as exc:
            print(f"[warn] [niconico_scout] isolated failure (continuing other platforms): {exc}", flush=True)

    for sk, sv in skipped_pre.items():
        if sk not in checked_map:
            checked_map[sk] = {**sv, "ts": today}

    # Interleave candidates by prioritized platform order
    by_plat: dict[str, list[dict[str, Any]]] = {p: [] for p in plat_order}
    for c in pool:
        by_plat.setdefault(c["platform"], []).append(c)

    ordered_pool: list[dict[str, Any]] = []
    while any(by_plat.values()):
        for p in plat_order:
            if by_plat[p]:
                ordered_pool.append(by_plat[p].pop(0))

    print(f"[main] Evaluating {len(ordered_pool)} scouted candidates (target alerts this run={target_this_run}, pre_skipped_cached={len(skipped_pre)})...", flush=True)

    approved_alerts: list[dict[str, Any]] = []
    for creator in ordered_pool:
        if len(approved_alerts) >= target_this_run * 2:
            break
        ckey = creator["creator_key"]
        passed_hard, stats = apply_hard_filters(creator, min_duration_sec=min_dur, min_uploads_30d=min_30d, min_avg_views=min_views)
        if not passed_hard:
            checked_map[ckey] = {"status": "REJECTED_FILTER", "reason": stats.get("reason"), "ts": today}
            continue

        passed_ai, audit = gemini_human_ypp_audit(creator, gemini_key)
        if not passed_ai:
            if audit.get("transient_error"):
                print(f"[warn] [main] Transient AI audit skip (will retry next run): {creator['name']} ({ckey})", flush=True)
            else:
                checked_map[ckey] = {"status": "REJECTED_AI_AUDIT", "score": audit.get("usa_adaptability_score"), "ts": today}
            continue

        print(f"[main] Passed quality + Gemini Vision ({audit.get('usa_adaptability_score')}/100): {creator['name']} ({ckey}) -> running 8-Layer Verifier...", flush=True)
        verdict = verify_creator_8layer(creator, stats, audit, gemini_key, cookies_txt)
        if verdict["status"] == "REJECTED_ACTIVE_YT_FB":
            checked_map[ckey] = {"status": "REJECTED_ACTIVE_YT_FB", "matched": verdict.get("matched_urls"), "ts": today}
            continue

        final_score = score_creator_usa_potential(creator, stats, audit, verdict)
        if final_score < 84:
            checked_map[ckey] = {"status": "REJECTED_SCORE_UNDER_85", "score": final_score, "ts": today}
            continue

        approved_alerts.append(
            {
                "creator": creator,
                "stats": stats,
                "audit": audit,
                "verdict": verdict,
                "score": final_score,
            }
        )
        checked_map[ckey] = {"status": f"APPROVED_{verdict['status']}", "score": final_score, "ts": today}

    approved_alerts.sort(key=lambda x: x["score"], reverse=True)
    sent_now = 0
    for item in approved_alerts[:target_this_run]:
        ok = send_creator_alert(
            bot_token=bot_token,
            chat_id=chat_id,
            creator=item["creator"],
            stats=item["stats"],
            audit=item["audit"],
            verdict=item["verdict"],
            final_score=item["score"],
        )
        if ok:
            plat = item["creator"]["platform"]
            quota["sent_total"] = int(quota.get("sent_total") or 0) + 1
            quota["sent_by_platform"][plat] = int((quota.get("sent_by_platform") or {}).get(plat) or 0) + 1
            sent_now += 1
            print(f"[ok] Sent Telegram alert #{sent_now}: {item['creator']['name']} ({item['score']}/100, {item['verdict']['status']})", flush=True)

    checked_data["checked"] = checked_map
    _save_json(checked_path, checked_data)
    _save_json(quota_path, quota)
    _save_json(cursor_path, cursor)
    print(f"[main] Run finished cleanly: sent={sent_now}, today_total={quota['sent_total']}/{max_daily}, total_checked={len(checked_map)}.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
