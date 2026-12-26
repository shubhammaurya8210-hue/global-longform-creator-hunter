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


def scout_niconico_creators(
    checked_keys: set[str],
    cursor_idx: int = 0,
    keywords_per_run: int = 3,
    max_candidates: int = 14,
    min_duration_sec: int = 120,
) -> tuple[list[dict[str, Any]], int]:
    """Scout native Japanese long-form Niconico creators prioritizing active (<45d) high-view uploaders."""
    seed_uids: dict[str, dict[str, Any]] = {}
    n_kw = len(NICONICO_KEYWORDS)
    cutoff_45d = int(time.time()) - 45 * 86400

    for step in range(keywords_per_run):
        kw, niche = NICONICO_KEYWORDS[(cursor_idx + step) % n_kw]
        for sort_key, lim in (("-startTime", 50), ("-viewCounter", 25)):
            try:
                r = requests.get(
                    SNAP_URL,
                    params={
                        "q": kw,
                        "targets": "title,tags",
                        "fields": "contentId,title,userId,viewCounter,lengthSeconds,startTime,thumbnailUrl",
                        "filters[lengthSeconds][gte]": min_duration_sec,
                        "_sort": sort_key,
                        "_limit": lim,
                    },
                    headers={"User-Agent": "GlobalCreatorHunter/1.0"},
                    timeout=15,
                )
                if r.status_code != 200:
                    continue
                for v in r.json().get("data") or []:
                    uid = str(v.get("userId") or "").strip()
                    title = str(v.get("title") or "").strip()
                    cid = str(v.get("contentId") or "").strip()
                    views = int(v.get("viewCounter") or 0)
                    sts = _parse_iso_ts(str(v.get("startTime") or ""))
                    if not uid or not cid or f"niconico:{uid}" in checked_keys:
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
            time.sleep(random.uniform(0.9, 1.6))

    # Prioritize creators active in last 45d first so recent 30d uploaders aren't buried behind old viral hits
    sorted_seeds = sorted(seed_uids.values(), key=lambda x: (x["is_recent"], x["seed_views"]), reverse=True)
    candidates: list[dict[str, Any]] = []
    for meta in sorted_seeds[: max_candidates * 2]:
        if len(candidates) >= max_candidates:
            break
        uid = meta["uid"]
        vids = _fetch_nico_user_videos(uid)
        if len(vids) < 5:
            continue
        info = _fetch_nico_thumbinfo(vids[0]["id"])
        name = info.get("name") or f"NicoUser_{uid}"
        if not all(_has_japanese(v["title"]) for v in vids[:3]):
            continue
        candidates.append(
            {
                "platform": "niconico",
                "platform_label": "🇯🇵 Niconico",
                "uid": uid,
                "creator_key": f"niconico:{uid}",
                "name": name,
                "bio": info.get("desc") or "",
                "avatar_url": info.get("avatar_url") or vids[0]["thumbnail"],
                "profile_url": f"https://www.nicovideo.jp/user/{uid}/video",
                "niche": meta["niche"],
                "videos": vids[:10],
            }
        )
        time.sleep(random.uniform(0.7, 1.4))

    next_cursor = (cursor_idx + keywords_per_run) % n_kw
    print(f"[niconico_scout] Returning {len(candidates)} native creators (next_cursor={next_cursor}).", flush=True)
    return candidates, next_cursor
