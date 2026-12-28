import asyncio
import json
import os
import random
import re
import subprocess
import time
from typing import Any

import requests

from ..keywords_pool import BILIBILI_KEYWORDS, EXCLUDED_CONTENT_RE

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def parse_cookies(cookies_txt: str) -> tuple[str, dict[str, str], list[dict[str, Any]]]:
    pairs: list[str] = []
    kv: dict[str, str] = {}
    pw: list[dict[str, Any]] = []
    for raw in (cookies_txt or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) < 7:
            continue
        dom, _flag, path, sec, _exp, name, val = parts[:7]
        pairs.append(f"{name}={val}")
        kv[name] = val
        pw.append(
            {
                "name": name,
                "value": val,
                "domain": dom if dom.startswith(".") else f".{dom.lstrip('.')}",
                "path": path or "/",
                "secure": sec.upper() == "TRUE",
                "httpOnly": False,
                "sameSite": "Lax",
            }
        )
    return "; ".join(pairs), kv, pw


def _parse_dur(txt: Any) -> int:
    if isinstance(txt, (int, float)):
        return int(txt)
    parts = [int(p) for p in str(txt or "0:0").strip().split(":") if p.isdigit()]
    if len(parts) == 2:
        return parts[0] * 60 + parts[1]
    if len(parts) == 3:
        return parts[0] * 3600 + parts[1] * 60 + parts[2]
    return 0


def _parse_stat(val: Any) -> int:
    s = str(val or "0").strip()
    if s.endswith("万"):
        try:
            return int(float(s[:-1]) * 10000)
        except ValueError:
            return 0
    try:
        return int(float(s))
    except ValueError:
        return 0


def _strip_html(s: str) -> str:
    return re.sub(r"<[^>]+>", "", str(s or "")).strip()


def _norm_img(url: str) -> str:
    u = str(url or "").strip()
    if u.startswith("//"):
        return "https:" + u
    if u.startswith("http://"):
        return "https://" + u[7:]
    return u


def _has_chinese(text: str) -> bool:
    return bool(re.search(r"[\u4e00-\u9fff]", text or ""))


def _fetch_creator_profile_info(mid: str, hdr: dict[str, str]) -> dict[str, str]:
    try:
        r = requests.get(f"https://api.bilibili.com/x/web-interface/card?mid={mid}", headers=hdr, timeout=12).json()
        card = (r.get("data") or {}).get("card") or {}
        if card:
            return {
                "name": str(card.get("name") or "").strip(),
                "bio": str(card.get("sign") or "").strip(),
                "avatar_url": _norm_img(card.get("face") or ""),
            }
    except Exception:
        pass
    return {"name": "", "bio": "", "avatar_url": ""}


def _videos_layer1_playwright(mid: str, pw_cookies: list[dict[str, Any]]) -> list[dict[str, Any]]:
    from playwright.sync_api import sync_playwright
    from playwright_stealth import Stealth

    captured: list[dict[str, Any]] = []
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True, args=["--disable-blink-features=AutomationControlled"])
        ctx = b.new_context(user_agent=UA, locale="zh-CN", viewport={"width": 1366, "height": 800})
        if pw_cookies:
            ctx.add_cookies(pw_cookies)
        pg = ctx.new_page()
        Stealth().apply_stealth_sync(pg)

        def on_resp(resp: Any) -> None:
            if "/x/space/wbi/arc/search" in resp.url or "/x/space/arc/search" in resp.url:
                try:
                    vlist = (((resp.json().get("data") or {}).get("list") or {}).get("vlist")) or []
                    for v in vlist:
                        if v.get("bvid"):
                            captured.append(
                                {
                                    "id": str(v["bvid"]),
                                    "title": _strip_html(v.get("title") or ""),
                                    "description": str(v.get("description") or "").strip(),
                                    "url": f"https://www.bilibili.com/video/{v['bvid']}",
                                    "thumbnail": _norm_img(v.get("pic") or ""),
                                    "duration_sec": _parse_dur(v.get("length") or "0:0"),
                                    "views": _parse_stat(v.get("play")),
                                    "created_ts": int(v.get("created") or 0),
                                }
                            )
                except Exception:
                    pass

        pg.on("response", on_resp)
        try:
            pg.goto(f"https://space.bilibili.com/{mid}/video", wait_until="domcontentloaded", timeout=30000)
            pg.wait_for_timeout(4500)
        except Exception:
            pass
        b.close()
    return captured


def _videos_layer2_bili_cli(mid: str) -> list[dict[str, Any]]:
    proc = subprocess.run(["bili", "user-videos", mid, "--max", "10", "--json"], capture_output=True, text=True, timeout=25)
    if proc.returncode != 0 or not proc.stdout.strip():
        return []
    data = json.loads(proc.stdout)
    items = data.get("data") if isinstance(data, dict) else data
    if isinstance(items, dict):
        items = items.get("vlist") or items.get("videos") or []
    out: list[dict[str, Any]] = []
    for v in items or []:
        bvid = str(v.get("bvid") or "")
        if not bvid:
            continue
        out.append(
            {
                "id": bvid,
                "title": _strip_html(v.get("title") or ""),
                "description": str(v.get("description") or "").strip(),
                "url": f"https://www.bilibili.com/video/{bvid}",
                "thumbnail": _norm_img(v.get("pic") or ""),
                "duration_sec": _parse_dur(v.get("length") or v.get("duration") or 0),
                "views": _parse_stat(v.get("play")),
                "created_ts": int(v.get("created") or 0),
            }
        )
    return out


def _videos_layer3_api(mid: str, hdr: dict[str, str], kv: dict[str, str]) -> list[dict[str, Any]]:
    try:
        from bilibili_api import Credential, user

        cred = Credential(sessdata=kv.get("SESSDATA", ""), bili_jct=kv.get("bili_jct", ""), buvid3=kv.get("buvid3", "")) if kv.get("SESSDATA") else None
        u = user.User(uid=int(mid), credential=cred)
        res = asyncio.run(u.get_videos(pn=1, ps=12))
        vlist = ((res.get("list") or {}).get("vlist")) or []
        out = []
        for v in vlist:
            bvid = str(v.get("bvid") or "")
            if bvid:
                out.append(
                    {
                        "id": bvid,
                        "title": _strip_html(v.get("title") or ""),
                        "description": str(v.get("description") or "").strip(),
                        "url": f"https://www.bilibili.com/video/{bvid}",
                        "thumbnail": _norm_img(v.get("pic") or ""),
                        "duration_sec": _parse_dur(v.get("length") or "0:0"),
                        "views": _parse_stat(v.get("play")),
                        "created_ts": int(v.get("created") or 0),
                    }
                )
        if out:
            return out
    except Exception:
        pass

    out = []
    seen: set[str] = set()
    offset = ""
    for _ in range(2):
        u = f"https://api.bilibili.com/x/polymer/web-dynamic/v1/feed/space?host_mid={mid}" + (f"&offset={offset}" if offset else "")
        try:
            r = requests.get(u, headers={**hdr, "Referer": f"https://space.bilibili.com/{mid}/dynamic"}, timeout=15).json()
            if r.get("code") != 0:
                break
            d = r.get("data") or {}
            for it in d.get("items") or []:
                mods = it.get("modules") or {}
                pub_ts = int(((mods.get("module_author") or {}).get("pub_ts")) or 0)
                arc = (((mods.get("module_dynamic") or {}).get("major") or {}).get("archive")) or {}
                bvid = str(arc.get("bvid") or "")
                if not bvid or bvid in seen:
                    continue
                seen.add(bvid)
                stat = arc.get("stat") or {}
                out.append(
                    {
                        "id": bvid,
                        "title": _strip_html(arc.get("title") or ""),
                        "description": str(arc.get("desc") or "").strip(),
                        "url": f"https://www.bilibili.com/video/{bvid}",
                        "thumbnail": _norm_img(arc.get("cover") or ""),
                        "duration_sec": _parse_dur(arc.get("duration_text") or "0:0"),
                        "views": _parse_stat(stat.get("play")),
                        "created_ts": pub_ts,
                    }
                )
            if not d.get("has_more") or not d.get("offset"):
                break
            offset = str(d["offset"])
        except Exception:
            break
    return out


def fetch_creator_videos_3layer(mid: str, hdr: dict[str, str], kv: dict[str, str], pw_cookies: list[dict[str, Any]]) -> list[dict[str, Any]]:
    vids = _videos_layer3_api(mid, hdr, kv)
    if not vids:
        try:
            vids = _videos_layer2_bili_cli(mid)
        except Exception:
            vids = []
    if not vids:
        vids = _videos_layer1_playwright(mid, pw_cookies)
    vids.sort(key=lambda x: x["created_ts"], reverse=True)
    return vids


from ..quality_filter import apply_hard_filters


def scout_bilibili_creators(
    cookies_txt: str,
    checked_keys: set[str],
    cursor_idx: int = 0,
    round_idx: int = 0,
    keywords_per_run: int = 4,
    max_candidates: int = 10,
    min_duration_sec: int = 120,
    skipped_out: dict[str, dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], int, int]:
    """Scout rising mid-tier (12k-250k) & bookmarked active Bilibili creators across rotating pages."""
    min_u30 = int(os.environ.get("MIN_UPLOADS_LAST_30D", "5"))
    min_views = int(os.environ.get("MIN_AVG_VIEWS", "15000"))
    ck_hdr, kv, pw_cookies = parse_cookies(cookies_txt)
    hdr = {"User-Agent": UA, "Referer": "https://search.bilibili.com/"}
    if ck_hdr:
        hdr["Cookie"] = ck_hdr

    cutoff_45d = int(time.time()) - 45 * 86400
    seed_mids: dict[str, dict[str, Any]] = {}
    n_kw = len(BILIBILI_KEYWORDS)
    p1 = 1 + (round_idx * 2) % 8
    pages = (p1, p1 + 1)
    orders = ("stow", "click") if (round_idx % 2 == 0) else ("totalrank", "pubdate")

    for step in range(keywords_per_run):
        kw, niche = BILIBILI_KEYWORDS[(cursor_idx + step) % n_kw]
        for order in orders:
            for page in pages:
                try:
                    r = requests.get(
                        "https://api.bilibili.com/x/web-interface/search/type",
                        params={"search_type": "video", "keyword": kw, "order": order, "duration": 0, "page": page},
                        headers=hdr,
                        timeout=15,
                    ).json()
                    if r.get("code") == -412:
                        print("[warn] [bilibili] HTTP 412 rate-limit hint; sleeping 10s...", flush=True)
                        time.sleep(10)
                        continue
                    if r.get("code") != 0:
                        continue
                    for item in (r.get("data") or {}).get("result") or []:
                        mid = str(item.get("mid") or "").strip()
                        author = _strip_html(item.get("author") or "")
                        title = _strip_html(item.get("title") or "")
                        dur = _parse_dur(item.get("duration") or "0:0")
                        play = _parse_stat(item.get("play"))
                        pub = int(item.get("pubdate") or 0)
                        if not mid or f"bilibili:{mid}" in checked_keys or dur < min_duration_sec or play < 5000:
                            continue
                        if EXCLUDED_CONTENT_RE.search(title) or not _has_chinese(title):
                            continue
                        is_rec = int(pub >= cutoff_45d)
                        is_mid_gem = int(12000 <= play <= 250000)
                        prev = seed_mids.get(mid)
                        if not prev or (is_rec, is_mid_gem, play) > (prev["is_recent"], prev["is_mid_gem"], prev["seed_play"]):
                            seed_mids[mid] = {
                                "mid": mid,
                                "name": author,
                                "niche": niche,
                                "is_recent": is_rec,
                                "is_mid_gem": is_mid_gem,
                                "seed_play": play,
                            }
                except Exception as exc:
                    print(f"[warn] [bilibili] search error ({kw}): {exc}", flush=True)
                time.sleep(random.uniform(3.5, 5.5))

    sorted_seeds = sorted(seed_mids.values(), key=lambda x: (x["is_recent"], x["is_mid_gem"], x["seed_play"]), reverse=True)
    candidates: list[dict[str, Any]] = []
    pre_skipped = 0
    for meta in sorted_seeds[:36]:
        if len(candidates) >= max_candidates:
            break
        mid = meta["mid"]
        ckey = f"bilibili:{mid}"
        vids = fetch_creator_videos_3layer(mid, hdr, kv, pw_cookies)
        ok_stats, st_reason = apply_hard_filters(
            {"name": meta["name"], "bio": "", "platform": "bilibili", "videos": vids},
            min_duration_sec=min_duration_sec,
            min_uploads_30d=min_u30,
            min_avg_views=min_views,
        )
        if not ok_stats:
            pre_skipped += 1
            if skipped_out is not None and vids:
                skipped_out[ckey] = {"status": "REJECTED_FILTER", "reason": st_reason.get("reason", "prefilter")}
            time.sleep(random.uniform(1.8, 3.0))
            continue
        prof = _fetch_creator_profile_info(mid, hdr)
        name = prof["name"] or meta["name"]
        bio = prof["bio"]
        if not (_has_chinese(name) or _has_chinese(bio)) or not all(_has_chinese(v["title"]) for v in vids[:3]):
            if skipped_out is not None:
                skipped_out[ckey] = {"status": "REJECTED_FILTER", "reason": "non-native titles/profile"}
            continue
        candidates.append(
            {
                "platform": "bilibili",
                "platform_label": "🇨🇳 Bilibili",
                "uid": mid,
                "creator_key": ckey,
                "name": name,
                "bio": bio,
                "avatar_url": prof["avatar_url"],
                "profile_url": f"https://space.bilibili.com/{mid}/video",
                "niche": meta["niche"],
                "videos": vids[:10],
            }
        )
        time.sleep(random.uniform(3.0, 4.8))

    raw_next = cursor_idx + keywords_per_run
    next_cursor = raw_next % n_kw
    next_round = (round_idx + (1 if raw_next >= n_kw else 0)) % 12
    print(f"[bilibili_scout] Returning {len(candidates)} qualified creators (seeds={len(seed_mids)}, pre_skipped={pre_skipped}, next_cursor={next_cursor}, round={next_round}).", flush=True)
    return candidates, next_cursor, next_round
