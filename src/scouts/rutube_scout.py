import random
import re
import time
from datetime import datetime, timezone
from typing import Any

import requests

from ..keywords_pool import EXCLUDED_CONTENT_RE, RUTUBE_KEYWORDS

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def _has_russian(text: str) -> bool:
    return bool(re.search(r"[А-Яа-яЁё]", text or ""))


def _parse_iso_ts(s: str) -> int:
    if not s:
        return 0
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except Exception:
        return 0


def _fetch_rutube_person_videos(author_id: str, hdr: dict[str, str]) -> list[dict[str, Any]]:
    try:
        resp = requests.get(
            f"https://rutube.ru/api/video/person/{author_id}/",
            params={"format": "json", "page": 1},
            headers=hdr,
            timeout=15,
        )
        if resp.status_code != 200:
            return []
        r = resp.json()
        out: list[dict[str, Any]] = []
        for v in r.get("results") or []:
            vid = str(v.get("id") or "").strip()
            if not vid:
                continue
            out.append(
                {
                    "id": vid,
                    "title": str(v.get("title") or "").strip(),
                    "description": str(v.get("description") or "").strip(),
                    "url": str(v.get("video_url") or f"https://rutube.ru/video/{vid}/"),
                    "thumbnail": str(v.get("thumbnail_url") or "").strip(),
                    "duration_sec": int(v.get("duration") or 0),
                    "views": int(v.get("hits") or 0),
                    "created_ts": _parse_iso_ts(str(v.get("created_ts") or "")),
                }
            )
        out.sort(key=lambda x: x["created_ts"], reverse=True)
        return out
    except Exception:
        return []


def _fetch_rutube_profile(author_id: str, hdr: dict[str, str]) -> dict[str, str]:
    try:
        r = requests.get(f"https://rutube.ru/api/profile/user/{author_id}/?format=json", headers=hdr, timeout=12)
        if r.status_code == 200:
            d = r.json()
            return {
                "name": str(d.get("name") or "").strip(),
                "bio": str(d.get("description") or "").strip(),
                "avatar_url": str(d.get("avatar_url") or "").strip(),
            }
    except Exception:
        pass
    return {"name": "", "bio": "", "avatar_url": ""}


def scout_rutube_creators(
    checked_keys: set[str],
    cursor_idx: int = 0,
    keywords_per_run: int = 3,
    max_candidates: int = 16,
    min_duration_sec: int = 120,
) -> tuple[list[dict[str, Any]], int]:
    """Scout native Russian long-form Rutube creators with clear diagnostic logging."""
    hdr = {
        "User-Agent": UA,
        "Referer": "https://rutube.ru/",
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
    }
    seed_authors: dict[str, dict[str, Any]] = {}
    n_kw = len(RUTUBE_KEYWORDS)
    cutoff_45d = int(time.time()) - 45 * 86400

    for step in range(keywords_per_run):
        kw, niche = RUTUBE_KEYWORDS[(cursor_idx + step) % n_kw]
        for page in (1, 2):
            try:
                resp = requests.get(
                    "https://rutube.ru/api/search/video/",
                    params={"query": kw, "format": "json", "page": page},
                    headers=hdr,
                    timeout=18,
                )
                if resp.status_code != 200:
                    print(f"[warn] [rutube] HTTP {resp.status_code} ({kw} p={page}): {resp.text[:100]}", flush=True)
                    break
                res = (resp.json() or {}).get("results") or []
                if not res:
                    print(f"[info] [rutube] 0 results ({kw} p={page})", flush=True)
                    break
                for v in res:
                    au = v.get("author") or {}
                    aid = str(au.get("id") or "").strip()
                    aname = str(au.get("name") or "").strip()
                    title = str(v.get("title") or "").strip()
                    dur = int(v.get("duration") or 0)
                    hits = int(v.get("hits") or 0)
                    cts = _parse_iso_ts(str(v.get("created_ts") or ""))
                    if not aid or f"rutube:{aid}" in checked_keys or dur < min_duration_sec or hits < 2000:
                        continue
                    if EXCLUDED_CONTENT_RE.search(title) or not _has_russian(title):
                        continue
                    is_rec = int(cts >= cutoff_45d)
                    prev = seed_authors.get(aid)
                    if not prev or (is_rec, hits) > (prev["is_recent"], prev["seed_hits"]):
                        seed_authors[aid] = {
                            "uid": aid,
                            "name": aname,
                            "avatar_url": str(au.get("avatar_url") or "").strip(),
                            "niche": niche,
                            "is_recent": is_rec,
                            "seed_hits": hits,
                        }
            except Exception as exc:
                print(f"[warn] [rutube] search error ({kw} p={page}): {exc}", flush=True)
            time.sleep(random.uniform(2.0, 3.2))

    sorted_seeds = sorted(seed_authors.values(), key=lambda x: (x["is_recent"], x["seed_hits"]), reverse=True)
    candidates: list[dict[str, Any]] = []
    for meta in sorted_seeds[: max_candidates * 2]:
        if len(candidates) >= max_candidates:
            break
        aid = meta["uid"]
        vids = _fetch_rutube_person_videos(aid, hdr)
        if len(vids) < 5:
            continue
        prof = _fetch_rutube_profile(aid, hdr)
        name = prof["name"] or meta["name"]
        bio = prof["bio"]
        avatar = prof["avatar_url"] or meta["avatar_url"]
        # Require Russian video titles (creators may use Latin channel handles)
        if sum(1 for v in vids[:5] if _has_russian(v["title"])) < 3:
            continue
        candidates.append(
            {
                "platform": "rutube",
                "platform_label": "🇷🇺 Rutube",
                "uid": aid,
                "creator_key": f"rutube:{aid}",
                "name": name,
                "bio": bio,
                "avatar_url": avatar,
                "profile_url": f"https://rutube.ru/channel/{aid}/videos/",
                "niche": meta["niche"],
                "videos": vids[:10],
            }
        )
        time.sleep(random.uniform(1.0, 2.0))

    next_cursor = (cursor_idx + keywords_per_run) % n_kw
    print(f"[rutube_scout] Returning {len(candidates)} native creators (seeds={len(seed_authors)}, next_cursor={next_cursor}).", flush=True)
    return candidates, next_cursor
