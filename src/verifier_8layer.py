import base64
import json
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests
from ddgs import DDGS
from playwright.sync_api import Page, sync_playwright
from playwright_stealth import Stealth

from .quality_filter import _fetch_img_b64, call_gemini
from .scouts.bilibili_scout import parse_cookies

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
SOCIAL_DOMAINS = ("youtube.com", "youtu.be", "facebook.com", "fb.watch", "fb.com")
IGNORE_PATHS = (
    "facebook.com/google",
    "facebook.com/yandex",
    "youtube.com/google",
    "youtube.com/@google",
    "youtube.com/yandex",
    "youtube.com/user/yandex",
)
BIO_HANDLE_RE = re.compile(
    r"(youtube\.com|youtu\.be|facebook\.com|fb\.watch|instagram\.com|tiktok\.com|\byt\b[:：\s]|油管|脸书)",
    re.IGNORECASE,
)


def _extract_social_urls(raw_urls: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for u in raw_urls:
        if not u:
            continue
        if "/url?" in u:
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(u).query)
            if qs.get("q"):
                u = qs["q"][0]
        low = u.lower()
        if any(d in low for d in SOCIAL_DOMAINS) and not any(ig in low for ig in IGNORE_PATHS):
            clean = u.split("&ved=")[0].split("&usg=")[0].strip()
            if clean not in seen:
                seen.add(clean)
                out.append(clean)
    return out


# ---------------- LAYER 1: Bio, Banner & Last-5-Videos Description Audit ----------------
def _layer1_bio_audit(creator: dict[str, Any]) -> tuple[list[dict[str, Any]], bool]:
    vip_claim = "无外网账号" in (creator.get("bio") or "")
    candidates: list[dict[str, Any]] = []
    texts = [creator.get("bio") or "", *[v.get("description") or "" for v in (creator.get("videos") or [])[:5]]]
    joined = "\n".join(texts)

    urls = re.findall(r"https?://[^\s\u4e00-\u9fff\u3040-\u30ffА-Яа-я]+", joined)
    for u in _extract_social_urls(urls):
        candidates.append({"source": "Layer 1 (Bio/Desc URL)", "url": u, "title": creator["name"]})

    if BIO_HANDLE_RE.search(joined) and not candidates:
        print(f"  [L1] Bio/desc mentions overseas platform keyword for {creator['name']}", flush=True)
    return candidates, vip_claim


# ---------------- LAYER 2 & 3: Multi-Language Alias & Video Title Search ----------------
def _generate_name_variants(creator: dict[str, Any], audit: dict[str, Any], gemini_key: str | None) -> list[str]:
    variants = [creator["name"], str(audit.get("english_name") or "").strip()]
    if creator["platform"] == "bilibili":
        try:
            from pypinyin import lazy_pinyin
            variants.append(" ".join(lazy_pinyin(creator["name"])))
            variants.append("".join(lazy_pinyin(creator["name"])))
        except Exception:
            pass
    if gemini_key:
        prompt = (
            f"Creator name: '{creator['name']}' (English: '{audit.get('english_name', '')}', Platform: {creator['platform']}).\n"
            "Generate 5 likely search aliases if this creator runs a YouTube or Facebook channel: "
            "native script, romanized (Pinyin/Russian/Romaji), literal English name, and likely compact English handles.\n"
            'Return ONLY JSON: {"aliases": ["...", "..."]}'
        )
        res = call_gemini([{"text": prompt}], gemini_key, temperature=0.2, json_mode=True)
        if isinstance(res, dict) and isinstance(res.get("aliases"), list):
            variants.extend([str(x).strip() for x in res["aliases"] if str(x).strip()])
    uniq: list[str] = []
    seen: set[str] = set()
    for v in variants:
        vl = v.lower()
        if v and len(v) >= 2 and vl not in seen:
            seen.add(vl)
            uniq.append(v)
    return uniq[:6]


def _ytsearch(query: str, max_items: int = 8) -> list[dict[str, Any]]:
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "yt_dlp", "--flat-playlist", "--dump-single-json", "--no-warnings", f"ytsearch{max_items}:{query}"],
            capture_output=True,
            text=True,
            timeout=20,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return []
        d = json.loads(proc.stdout)
        out = []
        for e in d.get("entries") or []:
            u = str(e.get("webpage_url") or e.get("url") or "")
            if u:
                vid_id = str(e.get("id") or "")
                out.append(
                    {
                        "url": u,
                        "channel_url": str(e.get("channel_url") or e.get("uploader_url") or ""),
                        "title": str(e.get("title") or ""),
                        "channel": str(e.get("channel") or e.get("uploader") or ""),
                        "thumb": f"https://img.ytimg.com/vi/{vid_id}/hqdefault.jpg" if vid_id else "",
                    }
                )
        return out
    except Exception:
        return []


def _ddg_social_search(query: str) -> list[dict[str, str]]:
    try:
        with DDGS(timeout=8) as ddgs:
            res = list(ddgs.text(query, max_results=5))
        hits = []
        for r in res:
            for su in _extract_social_urls([str(r.get("href") or "")]):
                hits.append({"url": su, "title": str(r.get("title") or ""), "snippet": str(r.get("body") or "")})
        return hits
    except Exception:
        return []


def _layer2_3_text_search(creator: dict[str, Any], audit: dict[str, Any], gemini_key: str | None) -> list[dict[str, Any]]:
    aliases = _generate_name_variants(creator, audit, gemini_key)
    en_titles = [str(t) for t in (audit.get("translated_titles") or []) if t][:3]
    native_titles = [v["title"] for v in (creator.get("videos") or [])[:3]]
    found: list[dict[str, Any]] = []
    seen_u: set[str] = set()

    for al in aliases[:4]:
        for e in _ytsearch(al, max_items=6):
            if e["url"] not in seen_u:
                seen_u.add(e["url"])
                found.append({"source": f"Layer 2 (Alias YT: {al})", **e})
        for site in ("youtube.com", "facebook.com"):
            for h in _ddg_social_search(f'site:{site} "{al}"'):
                if h["url"] not in seen_u:
                    seen_u.add(h["url"])
                    found.append({"source": f"Layer 2 (Web {site}: {al})", **h})
        time.sleep(0.6)

    for t in [*native_titles[:2], *en_titles[:2]]:
        for e in _ytsearch(t, max_items=5):
            if e["url"] not in seen_u:
                seen_u.add(e["url"])
                found.append({"source": "Layer 3 (Title YT)", **e})
        for site in ("youtube.com", "facebook.com"):
            for h in _ddg_social_search(f'site:{site} "{t[:70]}"'):
                if h["url"] not in seen_u:
                    seen_u.add(h["url"])
                    found.append({"source": f"Layer 3 (Title {site})", **h})
        time.sleep(0.6)

    return found


# ---------------- LAYER 4, 5, 6: Reverse Image Search + Mid-Video Frames ----------------
def _yandex_reverse_search(page: Page, image_path: Path) -> list[str]:
    """Upload image to Yandex CBIR & extract ONLY exact CbirSites matches (excludes Similar images)."""
    try:
        if not page.url.startswith("https://yandex.com/images"):
            page.goto("https://yandex.com/images/", wait_until="domcontentloaded", timeout=20000)
            page.wait_for_timeout(1200)
        b64 = base64.b64encode(image_path.read_bytes()).decode("ascii")
        up = page.evaluate(
            """async (b64) => {
                const bin = Uint8Array.from(atob(b64), c => c.charCodeAt(0));
                const fd = new FormData();
                fd.append('upfile', new Blob([bin], {type: 'image/jpeg'}), 'frame.jpg');
                const url = 'https://yandex.com/images/search?rpt=imageview&format=json&request=%7B%22blocks%22%3A%5B%7B%22block%22%3A%22b-page_type_search-by-image__link%22%7D%5D%7D';
                const r = await fetch(url, {method: 'POST', body: fd});
                return await r.json();
            }""",
            b64,
        )
        params = (((up.get("blocks") or [{}])[0]).get("params")) or {}
        cbir_id = params.get("cbirId")
        orig_url = params.get("originalImageUrl")
        if not cbir_id or not orig_url:
            return []
        res_url = (
            "https://yandex.com/images/search?rpt=imageview"
            f"&cbir_id={urllib.parse.quote(cbir_id)}"
            f"&url={urllib.parse.quote(orig_url)}"
            "&cbir_page=sites"
        )
        page.goto(res_url, wait_until="domcontentloaded", timeout=20000)
        page.wait_for_timeout(3200)
        hrefs = page.evaluate("() => Array.from(document.querySelectorAll('[class*=\"CbirSites\"] a[href]')).map(a => a.href)")
        return _extract_social_urls(hrefs)
    except Exception as exc:
        print(f"  [warn] Yandex reverse error: {exc}", flush=True)
        return []


def _google_lens_reverse_search(page: Page, image_path: Path) -> list[str]:
    """Upload image to Google Lens inside stealth Chromium; cleanly skip if gated by sorry/index CAPTCHA."""
    try:
        page.goto("https://www.google.com/?olud", wait_until="domcontentloaded", timeout=20000)
        page.wait_for_timeout(1200)
        if "sorry/index" in page.url.lower():
            return []
        fis = page.locator("input[type='file']")
        if fis.count() > 0:
            fis.last.set_input_files(str(image_path))
        else:
            cam = page.locator("[aria-label*='image' i], [aria-label*='camera' i]").first
            with page.expect_file_chooser(timeout=8000) as fc:
                cam.click()
            fc.value.set_files(str(image_path))
        page.wait_for_timeout(4500)
        if "sorry/index" in page.url.lower():
            return []
        hrefs = page.evaluate("() => Array.from(document.querySelectorAll('a[href]')).map(a => a.href)")
        return _extract_social_urls(hrefs)
    except Exception as exc:
        print(f"  [warn] Google Lens reverse error: {exc}", flush=True)
        return []


def _download_img_file(url: str, out_path: Path, referer: str = "") -> bool:
    if not url:
        return False
    try:
        hdr = {"User-Agent": UA}
        if referer:
            hdr["Referer"] = referer
        r = requests.get(url, headers=hdr, timeout=15)
        if r.status_code == 200 and len(r.content) > 2500:
            out_path.write_bytes(r.content)
            return True
    except Exception:
        pass
    return False


def _extract_mid_frames(creator: dict[str, Any], top_vid: dict[str, Any], out_dir: Path, cookies_txt: str) -> list[Path]:
    """Layer 6: Extract 3 crisp mid-video keyframes at 25%, 50%, 75% in /tmp/ without storing video permanently."""
    frames: list[Path] = []
    vid_url = top_vid["url"]
    dur = max(15, int(top_vid.get("duration_sec") or 120))

    if creator["platform"] == "bilibili":
        ck_hdr, _, _ = parse_cookies(cookies_txt)
        hdr = {"User-Agent": UA, "Referer": vid_url}
        if ck_hdr:
            hdr["Cookie"] = ck_hdr
        try:
            vinfo = requests.get(f"https://api.bilibili.com/x/web-interface/view?bvid={top_vid['id']}", headers=hdr, timeout=15).json()
            vdata = vinfo.get("data") or {}
            cid = vdata.get("cid")
            dur = max(15, int(vdata.get("duration") or dur))
            if cid:
                purl = requests.get(
                    f"https://api.bilibili.com/x/player/playurl?bvid={top_vid['id']}&cid={cid}&qn=16&fnval=1&platform=html5",
                    headers=hdr,
                    timeout=15,
                ).json()
                durl = ((purl.get("data") or {}).get("durl") or [{}])[0].get("url")
                if durl:
                    ff_hdr = "Referer: https://www.bilibili.com/\r\n" + (f"Cookie: {ck_hdr}\r\n" if ck_hdr else "")
                    for pct in (25, 50, 75):
                        fp = out_dir / f"mid_{pct}.jpg"
                        ff = subprocess.run(
                            ["ffmpeg", "-y", "-loglevel", "error", "-user_agent", UA, "-headers", ff_hdr, "-ss", str(round(dur * pct / 100.0, 2)), "-i", durl, "-vframes", "1", "-q:v", "3", str(fp)],
                            capture_output=True,
                            timeout=25,
                        )
                        if ff.returncode == 0 and fp.exists() and fp.stat().st_size > 3500:
                            frames.append(fp)
                    if frames:
                        return frames
        except Exception:
            pass

    tmp_vid = out_dir / "tmp_vid.mp4"
    try:
        if creator["platform"] == "bilibili" and shutil.which("BBDown"):
            ck_hdr, _, _ = parse_cookies(cookies_txt)
            cmd = ["BBDown", "-tv", "--work-dir", str(out_dir), f"https://www.bilibili.com/video/{top_vid['id']}"]
            if ck_hdr:
                cmd.extend(["-c", ck_hdr])
            subprocess.run(cmd, capture_output=True, text=True, timeout=90)
            mp4s = list(out_dir.glob("*.mp4"))
            if mp4s:
                tmp_vid = mp4s[0]
        if not tmp_vid.exists():
            cmd = [
                sys.executable, "-m", "yt_dlp", "--no-playlist", "--no-warnings",
                "-f", "bestvideo[height<=480][ext=mp4]/best[height<=480][ext=mp4]/worst[ext=mp4]/best",
                "-o", str(tmp_vid), vid_url,
            ]
            subprocess.run(cmd, capture_output=True, text=True, timeout=90)
        if tmp_vid.exists():
            for pct in (25, 50, 75):
                fp = out_dir / f"mid_{pct}.jpg"
                ff = subprocess.run(
                    ["ffmpeg", "-y", "-loglevel", "error", "-ss", str(round(dur * pct / 100.0, 2)), "-i", str(tmp_vid), "-vframes", "1", "-q:v", "3", str(fp)],
                    capture_output=True,
                    timeout=20,
                )
                if ff.returncode == 0 and fp.exists() and fp.stat().st_size > 3500:
                    frames.append(fp)
    except Exception:
        pass
    finally:
        for leftover in out_dir.glob("*.mp4"):
            leftover.unlink(missing_ok=True)
    return frames


# ---------------- LAYER 7 & 8: Azure-Safe YouTube oEmbed + Feeds + Gemini Vision ----------------
def _fetch_yt_fb_metadata(url: str) -> dict[str, Any]:
    """Fetch candidate YouTube/Facebook metadata using Azure-IP-safe oEmbed first, yt-dlp fallback."""
    info: dict[str, Any] = {"url": url, "title": "", "channel": "", "channel_url": "", "thumb": "", "latest_upload_ts": 0}
    yt_match = re.search(r"(?:v=|youtu\.be/|shorts/|live/)([A-Za-z0-9_-]{11})", url)
    if yt_match:
        vid_id = yt_match.group(1)
        clean_yt = f"https://www.youtube.com/watch?v={vid_id}"
        info["thumb"] = f"https://i.ytimg.com/vi/{vid_id}/hqdefault.jpg"
        try:
            oe = requests.get("https://www.youtube.com/oembed", params={"url": clean_yt, "format": "json"}, timeout=10)
            if oe.status_code == 200:
                od = oe.json()
                info["title"] = str(od.get("title") or "")
                info["channel"] = str(od.get("author_name") or "")
                info["channel_url"] = str(od.get("author_url") or "")
                info["thumb"] = str(od.get("thumbnail_url") or info["thumb"])
        except Exception:
            pass

    if not info["title"]:
        try:
            proc = subprocess.run(
                [sys.executable, "-m", "yt_dlp", "--dump-single-json", "--no-warnings", "--playlist-end", "1", url],
                capture_output=True,
                text=True,
                timeout=20,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                d = json.loads(proc.stdout)
                if d.get("entries"):
                    d = d["entries"][0]
                info["title"] = str(d.get("title") or "")
                info["channel"] = str(d.get("channel") or d.get("uploader") or "")
                info["channel_url"] = str(d.get("channel_url") or d.get("uploader_url") or url)
                info["thumb"] = str(d.get("thumbnail") or info["thumb"])
                ud = str(d.get("upload_date") or "")
                if len(ud) == 8 and ud.isdigit():
                    info["latest_upload_ts"] = int(datetime.strptime(ud, "%Y%m%d").replace(tzinfo=timezone.utc).timestamp())
        except Exception:
            pass
    return info


def _check_channel_last_upload_ts(channel_url: str) -> int:
    """Layer 8: Check YouTube XML feed (Azure-IP safe) -> yt-dlp fallback for channel recency."""
    if not channel_url:
        return 0

    if "youtube.com" in channel_url.lower():
        try:
            cid_m = re.search(r"/channel/(UC[A-Za-z0-9_-]{20,})", channel_url)
            cid = cid_m.group(1) if cid_m else None
            if not cid:
                r = requests.get(channel_url, headers={"User-Agent": UA}, timeout=12)
                m = re.search(r'"channelId"\s*:\s*"(UC[A-Za-z0-9_-]{20,})"', r.text) or re.search(r'channel/(UC[A-Za-z0-9_-]{20,})', r.text)
                if m:
                    cid = m.group(1)
            if cid:
                feed = requests.get(f"https://www.youtube.com/feeds/videos.xml?channel_id={cid}", timeout=12)
                if feed.status_code == 200:
                    pubs = re.findall(r"<published>([^<]+)</published>", feed.text)
                    # Skip first <published> (channel created date), read video entries [1:]
                    best_ts = 0
                    for p in pubs[1:]:
                        try:
                            best_ts = max(best_ts, int(datetime.fromisoformat(p).timestamp()))
                        except Exception:
                            pass
                    if best_ts > 0:
                        return best_ts
        except Exception:
            pass

    target = channel_url.rstrip("/")
    if "youtube.com/" in target and not target.endswith(("/videos", "/shorts", "/streams")):
        target += "/videos"
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "yt_dlp", "--flat-playlist", "--playlist-end", "3", "--dump-single-json", "--no-warnings", target],
            capture_output=True,
            text=True,
            timeout=25,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            d = json.loads(proc.stdout)
            best_ts = 0
            for e in d.get("entries") or []:
                ts = int(e.get("timestamp") or 0)
                if not ts and e.get("upload_date") and len(str(e["upload_date"])) == 8:
                    ts = int(datetime.strptime(str(e["upload_date"]), "%Y%m%d").replace(tzinfo=timezone.utc).timestamp())
                best_ts = max(best_ts, ts)
            if best_ts > 0:
                return best_ts
    except Exception:
        pass
    return 0


def _layer7_gemini_same_creator(
    source_imgs_b64: list[str],
    creator: dict[str, Any],
    cand_meta: dict[str, Any],
    gemini_key: str | None,
) -> tuple[bool, int]:
    """Compare source creator images against candidate YT/FB image side-by-side via Gemini Vision."""
    cand_b64 = _fetch_img_b64(cand_meta.get("thumb") or "")
    is_visual_hit = any(k in cand_meta.get("source", "") for k in ("Layer 1", "Layer 4", "Layer 5", "Layer 6"))
    if not gemini_key or not cand_b64:
        return is_visual_hit, 80 if is_visual_hit else 0

    parts: list[dict[str, Any]] = [{"inline_data": {"mime_type": "image/jpeg", "data": b}} for b in source_imgs_b64[:3]]
    parts.append({"inline_data": {"mime_type": "image/jpeg", "data": cand_b64}})
    prompt = (
        "The FIRST images are from a source creator channel:\n"
        f"- Source Name: {creator['name']} ({creator['platform']})\n"
        f"- Source Top Video Title: {creator['videos'][0]['title']}\n\n"
        "The LAST image is a candidate YouTube/Facebook match:\n"
        f"- Match Origin: {cand_meta.get('source')}\n"
        f"- Candidate Channel: {cand_meta.get('channel')}\n"
        f"- Candidate Video Title: {cand_meta.get('title')}\n"
        f"- Candidate URL: {cand_meta.get('url')}\n\n"
        "Compare face, hands, workshop/kitchen/studio background, props, editing layout, and video subject.\n"
        "Is the candidate showing the SAME creator / footage (official mirror or re-upload), OR a DIFFERENT person?\n"
        'Return ONLY JSON: {"verdict": "SAME_CREATOR" or "DIFFERENT_PERSON", "confidence": 0-100}'
    )
    parts.append({"text": prompt})
    res = call_gemini(parts, gemini_key, temperature=0.1, json_mode=True)
    if isinstance(res, dict):
        same = str(res.get("verdict") or "").upper() == "SAME_CREATOR"
        conf = int(res.get("confidence") or 0)
        return (same and conf >= 65), conf
    return is_visual_hit, 70 if is_visual_hit else 0


def verify_creator_8layer(
    creator: dict[str, Any],
    stats: dict[str, Any],
    audit: dict[str, Any],
    gemini_key: str | None,
    cookies_txt: str = "",
) -> dict[str, Any]:
    """Run all 8 verification layers inside /tmp/ prioritizing visual/bio evidence first in Layer 7."""
    bio_cands, vip_claim = _layer1_bio_audit(creator)
    text_cands = _layer2_3_text_search(creator, audit, gemini_key)

    visual_cands: list[dict[str, Any]] = []
    ref = creator["profile_url"]
    with tempfile.TemporaryDirectory(prefix="verify8_") as td:
        wdir = Path(td)
        img_tasks: list[tuple[str, Path]] = []

        av_path = wdir / "avatar.jpg"
        if _download_img_file(creator.get("avatar_url") or "", av_path, referer=ref):
            img_tasks.append(("Layer 4 (Avatar)", av_path))

        thumb_vids = list({v["id"]: v for v in [*creator["videos"][:2], stats["top_video"]]}.values())[:3]
        for idx, tv in enumerate(thumb_vids, 1):
            tp = wdir / f"thumb_{idx}.jpg"
            if _download_img_file(tv.get("thumbnail") or "", tp, referer=ref):
                img_tasks.append((f"Layer 5 (Thumb {idx})", tp))

        mid_frames = _extract_mid_frames(creator, creator["videos"][0], wdir, cookies_txt)
        for fp in mid_frames:
            img_tasks.append((f"Layer 6 ({fp.stem})", fp))

        seen_urls = {c["url"] for c in [*bio_cands, *text_cands]}
        with sync_playwright() as p:
            b = p.chromium.launch(headless=True, args=["--disable-blink-features=AutomationControlled"])
            ctx = b.new_context(user_agent=UA, locale="en-US", viewport={"width": 1366, "height": 768})
            ypage = ctx.new_page()
            lpage = ctx.new_page()
            Stealth().apply_stealth_sync(ypage)
            Stealth().apply_stealth_sync(lpage)

            for tag, img_p in img_tasks:
                for u in _yandex_reverse_search(ypage, img_p):
                    if u not in seen_urls:
                        seen_urls.add(u)
                        visual_cands.append({"source": f"{tag} Yandex", "url": u})
                for u in _google_lens_reverse_search(lpage, img_p):
                    if u not in seen_urls:
                        seen_urls.add(u)
                        visual_cands.append({"source": f"{tag} Google Lens", "url": u})
                time.sleep(random.uniform(1.4, 2.5))

            ctx.close()
            b.close()

    # CRITICAL: Check ALL visual + bio matches FIRST, followed by up to 8 top text matches!
    ordered_cands = [*bio_cands, *visual_cands, *text_cands[:8]][:22]
    print(
        f"  [8Layer] bio={len(bio_cands)}, visual={len(visual_cands)}, text={len(text_cands)} -> auditing top {len(ordered_cands)} in L7",
        flush=True,
    )

    source_b64s: list[str] = []
    for url in [creator.get("avatar_url") or "", *[v.get("thumbnail") or "" for v in creator["videos"][:2]]]:
        b64 = _fetch_img_b64(url, referer=ref)
        if b64:
            source_b64s.append(b64)

    confirmed_same: list[dict[str, Any]] = []
    for cand in ordered_cands:
        meta = _fetch_yt_fb_metadata(cand["url"])
        meta["source"] = cand.get("source", "")
        if not meta.get("title"):
            meta["title"] = cand.get("title", "")
        if not meta.get("channel"):
            meta["channel"] = cand.get("channel", "")
        same, conf = _layer7_gemini_same_creator(source_b64s, creator, meta, gemini_key)
        if same:
            meta["confidence"] = conf
            confirmed_same.append(meta)

    if not confirmed_same:
        return {
            "status": "CLEAN",
            "vip_no_overseas_claim": vip_claim,
            "matched_urls": [],
        }

    # Layer 8: Active (<90d) vs Abandoned (>=120d) YouTube/Facebook Channel Check
    now_ts = int(datetime.now(timezone.utc).timestamp())
    abandoned_candidates: list[dict[str, Any]] = []
    for m in confirmed_same:
        ch_url = m.get("channel_url") or m["url"]
        last_ts = max(int(m.get("latest_upload_ts") or 0), _check_channel_last_upload_ts(ch_url))
        if last_ts == 0:
            return {
                "status": "REJECTED_ACTIVE_YT_FB",
                "vip_no_overseas_claim": vip_claim,
                "matched_urls": [x["url"] for x in confirmed_same],
            }
        age_days = (now_ts - last_ts) / 86400.0
        if age_days < 90:
            return {
                "status": "REJECTED_ACTIVE_YT_FB",
                "vip_no_overseas_claim": vip_claim,
                "matched_urls": [x["url"] for x in confirmed_same],
            }
        if age_days >= 120:
            months = max(4, int(round(age_days / 30.0)))
            abandoned_candidates.append({"url": ch_url, "months": months})

    if abandoned_candidates:
        best_ab = abandoned_candidates[0]
        return {
            "status": "YT_ABANDONED",
            "vip_no_overseas_claim": vip_claim,
            "abandoned_url": best_ab["url"],
            "abandoned_label": f"{best_ab['months']} months ago",
            "matched_urls": [x["url"] for x in confirmed_same],
        }

    return {
        "status": "REJECTED_ACTIVE_YT_FB",
        "vip_no_overseas_claim": vip_claim,
        "matched_urls": [x["url"] for x in confirmed_same],
    }
