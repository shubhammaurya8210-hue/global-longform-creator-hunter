import os
import random
import re
import time
import warnings
from datetime import datetime, timezone
from typing import Any

import requests
from bs4 import BeautifulSoup, XMLParsedAsHTMLWarning

from ..keywords_pool import EXCLUDED_CONTENT_RE, NICONICO_KEYWORDS

warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"
SNAP_URL = "https://snapshot.search.nicovideo.jp/api/v2/snapshot/video/contents/search"


def _has_japanese(text: str) -> bool:
    return bool(re.search(r"[\u3040-\u30ff\u4e00-\u9fff]", text or ""))


def _parse_iso_ts(s: str) -> int:
    if not s:
        return 0
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except Exception:
        return 0


def _fetch_nico_thumbinfo(sm_id: str) -> dict[str, str]:
    try:
        r = requests.get(f"https://ext.nicovideo.jp/api/getthumbinfo/{sm_id}", headers={"User-Agent": UA}, timeout=12)
        if r.status_code != 200:
            return {}
        soup = BeautifulSoup(r.text, "html.parser")
        nick = soup.find("user_nickname")
        icon = soup.find("user_icon_url")
        desc = soup.find("description")
        return {
            "name": nick.get_text(strip=True) if nick else "",
            "avatar_url": icon.get_text(strip=True) if icon else "",
            "desc": desc.get_text(" ", strip=True) if desc else "",
        }
    except Exception:
        return {}


def _fetch_nico_user_videos(uid: str) -> list[dict[str, Any]]:
    try:
        r = requests.get(
            f"https://nvapi.nicovideo.jp/v3/users/{uid}/videos",
            params={"sortKey": "registeredAt", "sortOrder": "desc", "pageSize": 12, "page": 1},
            headers={"User-Agent": UA, "X-Frontend-Id": "6", "X-Frontend-Version": "0"},
            timeout=15,
        )
        if r.status_code != 200:
            return []
        items = ((r.json().get("data") or {}).get("items")) or []
        out: list[dict[str, Any]] = []
        for it in items:
            v = it.get("essential") or it
            cid = str(v.get("id") or "").strip()
            if not cid:
                continue
            th = v.get("thumbnail") or {}
            thumb = str(th.get("largeUrl") or th.get("middleUrl") or th.get("url") or "").strip()
            cnt = v.get("count") or {}
            out.append(
                {
                    "id": cid,
                    "title": str(v.get("title") or "").strip(),
                    "description": str(v.get("shortDescription") or "").strip(),
                    "url": f"https://www.nicovideo.jp/watch/{cid}",
                    "thumbnail": thumb,
                    "duration_sec": int(v.get("duration") or 0),
                    "views": int(cnt.get("view") or 0),
                    "created_ts": _parse_iso_ts(str(v.get("registeredAt") or "")),
                }
            )
        out.sort(key=lambda x: x["created_ts"], reverse=True)
        return out
    except Exception:
        return []


from ..quality_filter import apply_hard_filters


def scout_niconico_creators(
    checked_keys: set[str],
    cursor_idx: int = 0,
    round_idx: int = 0,
    keywords_per_run: int = 4,
    max_candidates: int = 10,
    min_duration_sec: int = 120,
    skipped_out: dict[str, dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], int, int]:
    """Scout active native Japanese long-form Niconico creators with deep offset pagination."""
    min_u30 = int(os.environ.get("MIN_UPLOADS_LAST_30D", "5"))
    min_views = int(os.environ.get("MIN_AVG_VIEWS", "15000"))
    seed_uids: dict[str, dict[str, Any]] = {}
    n_kw = len(NICONICO_KEYWORDS)
    cutoff_45d = int(time.time()) - 45 * 86400
    cutoff_30d_iso = datetime.fromtimestamp(int(time.time()) - 30 * 86400, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")
    offset = (round_idx * 40) % 240

    for step in range(keywords_per_run):
        kw, niche = NICONICO_KEYWORDS[(cursor_idx + step) % n_kw]
        for sort_key, lim in (("-startTime", 60), ("-viewCounter", 40)):
            try:
                q_params: dict[str, Any] = {
                    "q": kw,
                    "targets": "title,tags",
                    "fields": "contentId,title,userId,viewCounter,lengthSeconds,startTime,thumbnailUrl",
                    "filters[lengthSeconds][gte]": min_duration_sec,
                    "_sort": sort_key,
                    "_offset": offset,
                    "_limit": lim,
                }
                if sort_key == "-startTime":
                    q_params["filters[startTime][gte]"] = cutoff_30d_iso
                r = requests.get(
                    SNAP_URL,
                    params=q_params,
                    headers={"User-Agent": "GlobalCreatorHunter/1.0"},
                    timeout=15,
                )
                if r.status_code != 200:
                    continue
                min_seed_views = 100 if sort_key == "-startTime" else 1000
                for v in r.json().get("data") or []:
                    uid = str(v.get("userId") or "").strip()
                    title = str(v.get("title") or "").strip()
                    cid = str(v.get("contentId") or "").strip()
                    views = int(v.get("viewCounter") or 0)
                    sts = _parse_iso_ts(str(v.get("startTime") or ""))
                    if not uid or not cid or f"niconico:{uid}" in checked_keys or views < min_seed_views:
                        continue
                    if EXCLUDED_CONTENT_RE.search(title) or not _has_japanese(title):
                        continue
                    is_rec = int(sts >= cutoff_45d)
                    prev = seed_uids.get(uid)
                    if not prev or (is_rec, views) > (prev["is_recent"], prev["seed_views"]):
                        seed_uids[uid] = {
                            "uid": uid,
                            "seed_cid": cid,
                            "niche": niche,
                            "is_recent": is_rec,
                            "seed_views": views,
                        }
            except Exception as exc:
                print(f"[warn] [niconico] search error ({kw}): {exc}", flush=True)
            time.sleep(random.uniform(0.7, 1.3))

    sorted_seeds = sorted(seed_uids.values(), key=lambda x: (x["is_recent"], x["seed_views"]), reverse=True)
    candidates: list[dict[str, Any]] = []
    pre_skipped = 0
    for meta in sorted_seeds[:36]:
        if len(candidates) >= max_candidates:
            break
        uid = meta["uid"]
        ckey = f"niconico:{uid}"
        vids = _fetch_nico_user_videos(uid)
        ok_stats, st_reason = apply_hard_filters(
            {"name": "", "bio": "", "platform": "niconico", "videos": vids},
            min_duration_sec=min_duration_sec,
            min_uploads_30d=min_u30,
            min_avg_views=min_views,
        )
        if not ok_stats:
            pre_skipped += 1
            if skipped_out is not None and vids:
                skipped_out[ckey] = {"status": "REJECTED_FILTER", "reason": st_reason.get("reason", "prefilter")}
            time.sleep(random.uniform(0.4, 0.8))
            continue
        info = _fetch_nico_thumbinfo(vids[0]["id"])
        name = info.get("name") or f"NicoUser_{uid}"
        if not all(_has_japanese(v["title"]) for v in vids[:3]):
            if skipped_out is not None:
                skipped_out[ckey] = {"status": "REJECTED_FILTER", "reason": "non-japanese titles"}
            continue
        candidates.append(
            {
                "platform": "niconico",
                "platform_label": "🇯🇵 Niconico",
                "uid": uid,
                "creator_key": ckey,
                "name": name,
                "bio": info.get("desc") or "",
                "avatar_url": info.get("avatar_url") or vids[0]["thumbnail"],
                "profile_url": f"https://www.nicovideo.jp/user/{uid}/video",
                "niche": meta["niche"],
                "videos": vids[:10],
            }
        )
        time.sleep(random.uniform(0.6, 1.2))

    raw_next = cursor_idx + keywords_per_run
    next_cursor = raw_next % n_kw
    next_round = (round_idx + (1 if raw_next >= n_kw else 0)) % 12
    print(f"[niconico_scout] Returning {len(candidates)} qualified creators (seeds={len(seed_uids)}, pre_skipped={pre_skipped}, next_cursor={next_cursor}, round={next_round}).", flush=True)
    return candidates, next_cursor, next_round
