import random
import re
import time
from datetime import datetime, timezone
from typing import Any

import requests
from bs4 import BeautifulSoup

from ..keywords_pool import EXCLUDED_CONTENT_RE, NICONICO_KEYWORDS

UA = "GlobalLongformCreatorHunter/1.0 (+https://github.com)"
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
            SNAP_URL,
            params={
                "q": "",
                "targets": "title",
                "fields": "contentId,title,description,userId,viewCounter,lengthSeconds,startTime,thumbnailUrl",
                "filters[userId][0]": uid,
                "_sort": "-startTime",
                "_limit": 12,
            },
            headers={"User-Agent": UA},
            timeout=15,
        )
        if r.status_code != 200:
            return []
        out: list[dict[str, Any]] = []
        for v in r.json().get("data") or []:
            cid = str(v.get("contentId") or "").strip()
            if not cid:
                continue
            out.append(
                {
                    "id": cid,
                    "title": str(v.get("title") or "").strip(),
                    "description": str(v.get("description") or "").strip(),
                    "url": f"https://www.nicovideo.jp/watch/{cid}",
                    "thumbnail": str(v.get("thumbnailUrl") or "").strip(),
                    "duration_sec": int(v.get("lengthSeconds") or 0),
                    "views": int(v.get("viewCounter") or 0),
                    "created_ts": _parse_iso_ts(str(v.get("startTime") or "")),
                }
            )
        out.sort(key=lambda x: x["created_ts"], reverse=True)
        return out
    except Exception:
        return []


def scout_niconico_creators(
    checked_keys: set[str],
    cursor_idx: int = 0,
    keywords_per_run: int = 2,
    max_candidates: int = 10,
    min_duration_sec: int = 120,
) -> tuple[list[dict[str, Any]], int]:
    """Scout native Japanese long-form Niconico creators via Snapshot Search v2."""
    seed_uids: dict[str, dict[str, str]] = {}
    n_kw = len(NICONICO_KEYWORDS)

    for step in range(keywords_per_run):
        kw, niche = NICONICO_KEYWORDS[(cursor_idx + step) % n_kw]
        for sort_key in ("-startTime", "-viewCounter"):
            try:
                r = requests.get(
                    SNAP_URL,
                    params={
                        "q": kw,
                        "targets": "title,tags",
                        "fields": "contentId,title,userId,viewCounter,lengthSeconds,startTime,thumbnailUrl",
                        "filters[lengthSeconds][gte]": min_duration_sec,
                        "_sort": sort_key,
                        "_limit": 25,
                    },
                    headers={"User-Agent": UA},
                    timeout=15,
                )
                if r.status_code != 200:
                    continue
                for v in r.json().get("data") or []:
                    uid = str(v.get("userId") or "").strip()
                    title = str(v.get("title") or "").strip()
                    cid = str(v.get("contentId") or "").strip()
                    if not uid or not cid or f"niconico:{uid}" in checked_keys:
                        continue
                    if EXCLUDED_CONTENT_RE.search(title) or not _has_japanese(title):
                        continue
                    if uid not in seed_uids:
                        seed_uids[uid] = {"uid": uid, "seed_cid": cid, "niche": niche}
            except Exception as exc:
                print(f"[warn] [niconico] search error ({kw}): {exc}", flush=True)
            time.sleep(random.uniform(1.0, 2.0))

    candidates: list[dict[str, Any]] = []
    for uid, meta in list(seed_uids.items())[: max_candidates * 2]:
        if len(candidates) >= max_candidates:
            break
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
        time.sleep(random.uniform(1.0, 2.0))

    next_cursor = (cursor_idx + keywords_per_run) % n_kw
    print(f"[niconico_scout] Returning {len(candidates)} native creators (next_cursor={next_cursor}).", flush=True)
    return candidates, next_cursor
