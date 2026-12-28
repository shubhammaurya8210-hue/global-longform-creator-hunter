import base64
import json
import os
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
    "facebook.com/bing",
    "youtube.com/google",
    "youtube.com/@google",
    "youtube.com/yandex",
    "youtube.com/user/yandex",
)
BIO_HANDLE_RE = re.compile(
    r"(youtube\.com|youtu\.be|facebook\.com|fb\.watch|instagram\.com|tiktok\.com|\byt\b[:：\s]|油管|脸书)",
    re.IGNORECASE,
)


def _norm_social_key(url: str) -> str:
    """Canonical deduplication key for YouTube/Facebook URLs."""
    m = re.search(r"(?:v=|youtu\.be/|shorts/|live/)([A-Za-z0-9_-]{11})", url)
    if m:
        return f"ytv:{m.group(1)}"
    c = re.search(r"youtube\.com/(?:channel/(UC[A-Za-z0-9_-]{20,})|(@[A-Za-z0-9_.-]+))", url)
    if c:
        return f"ytc:{(c.group(1) or c.group(2)).lower()}"
    return url.split("?")[0].rstrip("/").lower()


def _extract_social_urls(raw_urls: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    allowed_hosts = ("youtube.com", "youtu.be", "img.youtube.com", "i.ytimg.com", "facebook.com", "fb.watch", "fb.com")
    for u in raw_urls:
        if not u:
            continue
        if "/url?" in u:
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(u).query)
            if qs.get("q"):
                u = qs["q"][0]
            elif qs.get("url"):
                u = qs["url"][0]
        parsed = urllib.parse.urlparse(u.strip())
        host = parsed.netloc.split(":")[0].lower()
        if not host or not any(host == d or host.endswith("." + d) for d in allowed_hosts):
            continue
        if host in ("img.youtube.com", "i.ytimg.com"):
            m_vi = re.search(r"/vi(?:_webp)?/([A-Za-z0-9_-]{11})/", parsed.path)
            if not m_vi:
                continue
            u = f"https://www.youtube.com/watch?v={m_vi.group(1)}"
        low = u.lower()
        if not any(ig in low for ig in IGNORE_PATHS):
            clean = u.split("&ved=")[0].split("&usg=")[0].split("&utm_medium=")[0].strip()
            k = _norm_social_key(clean)
            if k not in seen:
                seen.add(k)
                out.append(clean)
    return out


def _parse_relative_age_ts(text: str) -> int:
    """Convert YouTube publishedTimeText like '3h ago', '4d ago', '2 weeks ago', '1 year ago' into approx epoch."""
    t = (text or "").lower().strip()
    m = re.search(r"(\d+)\s*(s|sec|second|m|min|minute|h|hr|hour|d|day|w|wk|week|mo|month|y|yr|year)s?", t)
    if not m:
        return 0
    val = int(m.group(1))
    unit = m.group(2)
    mult = 86400
    if unit.startswith(("s", "m")) and not unit.startswith("mo"):
        mult = 60
    elif unit.startswith("h"):
        mult = 3600
    elif unit.startswith("d"):
        mult = 86400
    elif unit.startswith("w"):
        mult = 7 * 86400
    elif unit.startswith("mo"):
        mult = 30 * 86400
    elif unit.startswith("y"):
        mult = 365 * 86400
    return max(1, int(datetime.now(timezone.utc).timestamp()) - val * mult)


# ---------------- LAYER 1: Bio, Banner & Last-5-Videos Description Audit ----------------
def _layer1_bio_audit(creator: dict[str, Any]) -> tuple[list[dict[str, Any]], bool]:
    vip_claim = "无外网账号" in (creator.get("bio") or "")
    candidates: list[dict[str, Any]] = []
    texts = [creator.get("bio") or "", *[v.get("description") or "" for v in (creator.get("videos") or [])[:5]]]
    joined = "\n".join(texts)

    urls = re.findall(r"https?://[^\s\u4e00-\u9fff\u3040-\u30ffА-Яа-я]+", joined)
    for u in _extract_social_urls(urls):
        candidates.append({"source": "Layer 1 (Bio/Desc URL)", "url": u, "title": creator["name"], "is_channel": "/channel/" in u or "/@" in u})

    if BIO_HANDLE_RE.search(joined) and not candidates:
        print(f"  [L1] Bio/desc mentions overseas platform keyword for {creator['name']}", flush=True)
    return candidates, vip_claim


# ---------------- LAYER 2 & 3: Live YouTube HTML + Multi-Engine Search ----------------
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
            "native script, romanized (Pinyin/Russian/Romaji), literal English name, shortened name, and likely compact English handles.\n"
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


def _youtube_live_html_search(query: str, max_items: int = 8) -> list[dict[str, Any]]:
    """Azure-safe live YouTube search via youtube.com/results (ytInitialData) returning channels + videos + timestamps."""
    out: list[dict[str, Any]] = []
    try:
        r = requests.get(
            "https://www.youtube.com/results",
            params={"search_query": query},
            headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"},
            timeout=14,
        )
        m = re.search(r"var ytInitialData = (\{.*?\});</script>", r.text)
        if not m:
            return []
        txt = m.group(1)

        # Channels matching query (catches rebranded / new official channels immediately)
        for cid, cname in re.findall(
            r'"channelRenderer":\{"channelId":"(UC[A-Za-z0-9_-]{20,})","title":\{"simpleText":"([^"]*)"\}',
            txt,
        )[:4]:
            out.append(
                {
                    "url": f"https://www.youtube.com/channel/{cid}",
                    "title": cname,
                    "channel": cname,
                    "channel_url": f"https://www.youtube.com/channel/{cid}",
                    "is_channel": True,
                    "latest_upload_ts": 0,
                }
            )

        # Videos matching query (extract publishedTimeText like '3h ago', '4d ago')
        for vid, vtitle, pub_txt in re.findall(
            r'"videoRenderer":\{"videoId":"([A-Za-z0-9_-]{11})".*?"title":\{"runs":\[\{"text":"([^"]*)"\}\].*?"publishedTimeText":\{"simpleText":"([^"]*)"\}',
            txt,
        )[:max_items]:
            out.append(
                {
                    "url": f"https://www.youtube.com/watch?v={vid}",
                    "title": vtitle,
                    "channel": "",
                    "channel_url": "",
                    "is_channel": False,
                    "latest_upload_ts": _parse_relative_age_ts(pub_txt),
                }
            )
    except Exception:
        pass
    return out


def _ytdlp_youtube_search(query: str, max_items: int = 5) -> list[dict[str, Any]]:
    """Fallback/supplemental YouTube search via yt-dlp ytsearch."""
    out: list[dict[str, Any]] = []
    if not query.strip():
        return out
    try:
        import yt_dlp

        ydl_opts = {
            "quiet": True,
            "no_warnings": True,
            "extract_flat": True,
            "skip_download": True,
            "socket_timeout": 12,
        }
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            res = ydl.extract_info(f"ytsearch{max_items}:{query[:80]}", download=False)
        for ent in (res or {}).get("entries") or []:
            vid = str(ent.get("id") or "").strip()
            url = str(ent.get("url") or "").strip()
            if vid and not url.startswith("http"):
                url = f"https://www.youtube.com/watch?v={vid}"
            if not url or "youtube.com" not in url.lower():
                continue
            out.append(
                {
                    "url": url,
                    "title": str(ent.get("title") or ""),
                    "channel": str(ent.get("channel") or ent.get("uploader") or ""),
                    "channel_url": str(ent.get("channel_url") or ent.get("uploader_url") or ""),
                    "is_channel": False,
                    "latest_upload_ts": int(ent.get("timestamp") or 0),
                }
            )
    except Exception:
        pass
    return out


def _ddg_social_search(query: str) -> list[dict[str, str]]:
    """Query clean backends ('bing', 'yahoo') first so YouTube/FB URLs aren't hidden behind /go/v1/ wrappers."""
    hits: list[dict[str, str]] = []
    for backend in ("bing", "yahoo"):
        try:
            with DDGS(timeout=9) as ddgs:
                res = list(ddgs.text(query, max_results=5, backend=backend))
            for r in res:
                href = str(r.get("href") or "")
                if href.startswith("/go/v1/"):
                    continue
                for su in _extract_social_urls([href]):
                    hits.append(
                        {
                            "url": su,
                            "title": str(r.get("title") or ""),
                            "snippet": str(r.get("body") or ""),
                            "is_channel": "/channel/" in su or "/@" in su or "facebook.com/" in su,
                        }
                    )
            if hits:
                return hits
        except Exception:
            continue
    return hits


def _layer2_3_text_search(creator: dict[str, Any], audit: dict[str, Any], gemini_key: str | None) -> list[dict[str, Any]]:
    aliases = _generate_name_variants(creator, audit, gemini_key)
    en_titles = [str(t) for t in (audit.get("translated_titles") or []) if t][:3]
    native_titles = [v["title"] for v in (creator.get("videos") or [])[:3]]
    found: list[dict[str, Any]] = []
    seen_k: set[str] = set()

    def _add(item: dict[str, Any]) -> None:
        k = _norm_social_key(item["url"])
        if k not in seen_k:
            seen_k.add(k)
            found.append(item)

    for idx, al in enumerate(aliases[:4]):
        yt_hits = _youtube_live_html_search(al, max_items=6)
        for e in yt_hits:
            _add({"source": f"Layer 2 (YT Live: {al})", **e})
        if idx < 2 or not yt_hits:
            for e in _ytdlp_youtube_search(al, max_items=5):
                _add({"source": f"Layer 2 (yt-dlp: {al})", **e})
        for site in ("youtube.com", "facebook.com"):
            for h in _ddg_social_search(f'site:{site} "{al}"'):
                _add({"source": f"Layer 2 (Web {site}: {al})", **h})
        time.sleep(0.5)

    for idx, t in enumerate([*native_titles[:3], *en_titles[:2]]):
        yt_hits = _youtube_live_html_search(t, max_items=5)
        for e in yt_hits:
            _add({"source": "Layer 3 (YT Live Title)", **e})
        if idx < 2 and not yt_hits:
            for e in _ytdlp_youtube_search(t[:70], max_items=4):
                _add({"source": "Layer 3 (yt-dlp Title)", **e})
        for site in ("youtube.com", "facebook.com"):
            for h in _ddg_social_search(f'site:{site} "{t[:70]}"'):
                _add({"source": f"Layer 3 (Web Title {site})", **h})
        time.sleep(0.5)

    # Sort channel hits + live YT hits first so channels are never starved
    found.sort(key=lambda x: (bool(x.get("is_channel")), bool(x.get("latest_upload_ts"))), reverse=True)
    return found


# ---------------- LAYER 4, 5, 6: Yandex + Google Lens + Bing Reverse Image Search ----------------
def _yandex_reverse_search(page: Page, image_path: Path) -> list[tuple[str, bool]]:
    """Upload image to Yandex CBIR & extract CbirSites + high-signal CbirSimilar YouTube/FB URLs."""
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
                const txt = await r.text();
                try { return JSON.parse(txt); } catch (e) { return {}; }
            }""",
            b64,
        )
        params = (((up.get("blocks") or [{}])[0]).get("params")) or {}
        cbir_id = params.get("cbirId")
        orig_url = params.get("originalImageUrl")
        if not cbir_id or not orig_url:
            return []

        tagged: list[tuple[str, bool]] = []
        seen_k: set[str] = set()
        for tab in ("sites", "similar"):
            res_url = (
                "https://yandex.com/images/search?rpt=imageview"
                f"&cbir_id={urllib.parse.quote(cbir_id)}"
                f"&url={urllib.parse.quote(orig_url)}"
                f"&cbir_page={tab}"
            )
            page.goto(res_url, wait_until="domcontentloaded", timeout=20000)
            page.wait_for_timeout(2800)
            hrefs = page.evaluate(
                "() => Array.from(document.querySelectorAll('[class*=\"CbirSites\"] a[href], [class*=\"CbirSimilar\"] a[href], a[href*=\"youtube.com\"], a[href*=\"youtu.be\"], a[href*=\"facebook.com\"]')).map(a => a.href)"
            )
            raw_list = hrefs[:14] if tab == "similar" else hrefs
            for su in _extract_social_urls(raw_list):
                k = _norm_social_key(su)
                if k not in seen_k:
                    seen_k.add(k)
                    tagged.append((su, tab == "similar"))
        return tagged
    except Exception as exc:
        print(f"  [warn] Yandex reverse error: {exc}", flush=True)
        return []


def _google_lens_reverse_search(page: Page, image_path: Path, public_img_url: str = "") -> tuple[list[str], bool]:
    """Upload via Google Images camera button (actually triggers Lens vsrid search); report CAPTCHA cleanly."""
    try:
        page.goto("https://images.google.com/", wait_until="domcontentloaded", timeout=20000)
        page.wait_for_timeout(1000)
        if "sorry/index" in page.url.lower():
            return [], True
        cam = page.locator("[aria-label='Search by image']")
        if cam.count() > 0:
            cam.first.click()
            page.wait_for_timeout(1000)
        fi = page.locator("input[type='file']")
        if fi.count() > 0:
            fi.last.set_input_files(str(image_path))
            page.wait_for_timeout(4800)
            if "sorry/index" in page.url.lower():
                return [], True
            hrefs = page.evaluate("() => Array.from(document.querySelectorAll('a[href]')).map(a => a.href)")
            return _extract_social_urls(hrefs), False

        if public_img_url:
            page.goto(
                "https://lens.google.com/uploadbyurl?url=" + urllib.parse.quote(public_img_url, safe=""),
                wait_until="domcontentloaded",
                timeout=20000,
            )
            page.wait_for_timeout(4200)
            if "sorry/index" in page.url.lower():
                return [], True
            hrefs = page.evaluate("() => Array.from(document.querySelectorAll('a[href]')).map(a => a.href)")
            return _extract_social_urls(hrefs), False
    except Exception as exc:
        print(f"  [warn] Google Lens reverse error: {exc}", flush=True)
    return [], False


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
    """Layer 6: Extract 3 mid-video keyframes at 25%, 50%, 75% in /tmp/ without permanent storage."""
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


# ---------------- LAYER 7 & 8: Canonical Channel Feeds + Gemini Vision ----------------
def _resolve_canonical_yt_cid(url: str) -> str:
    m = re.search(r"/channel/(UC[A-Za-z0-9_-]{20,})", url)
    if m:
        return m.group(1)
    try:
        r = requests.get(url, headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"}, timeout=12)
        m_ext = (
            re.search(r'"externalId"\s*:\s*"(UC[A-Za-z0-9_-]{20,})"', r.text)
            or re.search(r'<link[^>]+rel="canonical"[^>]+href="https://www\.youtube\.com/channel/(UC[A-Za-z0-9_-]{20,})"', r.text)
            or re.search(r'feeds/videos\.xml\?channel_id=(UC[A-Za-z0-9_-]{20,})', r.text)
        )
        if m_ext:
            return m_ext.group(1)
    except Exception:
        pass
    return ""


def _read_yt_feed_latest(cid: str) -> dict[str, Any]:
    out: dict[str, Any] = {"latest_ts": 0, "latest_vid": "", "latest_title": "", "thumb": ""}
    if not cid:
        return out
    for attempt in range(2):
        try:
            feed = requests.get(f"https://www.youtube.com/feeds/videos.xml?channel_id={cid}", timeout=12)
            if feed.status_code == 200:
                entries = re.findall(r"<entry>(.*?)</entry>", feed.text, re.DOTALL)
                for ent in entries:
                    pm = re.search(r"<published>([^<]+)</published>", ent)
                    vm = re.search(r"<yt:videoId>([^<]+)</yt:videoId>", ent)
                    tm = re.search(r"<title>([^<]+)</title>", ent)
                    ts = int(datetime.fromisoformat(pm.group(1)).timestamp()) if pm else 0
                    if ts > out["latest_ts"]:
                        vid = vm.group(1) if vm else ""
                        out["latest_ts"] = ts
                        out["latest_vid"] = vid
                        out["latest_title"] = tm.group(1) if tm else ""
                        if vid:
                            out["thumb"] = f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
                if out["latest_ts"] > 0:
                    return out
        except Exception:
            pass
        if attempt == 0:
            time.sleep(1.2)
    try:
        r = requests.get(f"https://www.youtube.com/channel/{cid}/videos", headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"}, timeout=12)
        for vid, pub_txt in re.findall(r'"videoId":"([A-Za-z0-9_-]{11})".*?"publishedTimeText":\{"simpleText":"([^"]+)"\}', r.text)[:3]:
            ts = _parse_relative_age_ts(pub_txt)
            if ts > out["latest_ts"]:
                out["latest_ts"] = ts
                out["latest_vid"] = vid
                out["thumb"] = f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
    except Exception:
        pass
    return out


def _fetch_yt_fb_metadata(cand: dict[str, Any]) -> dict[str, Any]:
    url = cand["url"]
    info: dict[str, Any] = {
        "url": url,
        "title": cand.get("title") or "",
        "channel": cand.get("channel") or "",
        "channel_url": cand.get("channel_url") or "",
        "thumb": "",
        "latest_upload_ts": int(cand.get("latest_upload_ts") or 0),
        "source": cand.get("source") or "",
    }
    yt_match = re.search(r"(?:v=|youtu\.be/|shorts/|live/)([A-Za-z0-9_-]{11})", url)
    if yt_match:
        vid_id = yt_match.group(1)
        clean_yt = f"https://www.youtube.com/watch?v={vid_id}"
        info["thumb"] = f"https://i.ytimg.com/vi/{vid_id}/hqdefault.jpg"
        try:
            oe = requests.get("https://www.youtube.com/oembed", params={"url": clean_yt, "format": "json"}, timeout=10)
            if oe.status_code == 200:
                od = oe.json()
                info["title"] = str(od.get("title") or info["title"])
                info["channel"] = str(od.get("author_name") or info["channel"])
                info["channel_url"] = str(od.get("author_url") or info["channel_url"])
                info["thumb"] = str(od.get("thumbnail_url") or info["thumb"])
        except Exception:
            pass
    elif "youtube.com/" in url.lower():
        cid = _resolve_canonical_yt_cid(url)
        if cid:
            info["channel_url"] = f"https://www.youtube.com/channel/{cid}"
            fd = _read_yt_feed_latest(cid)
            if fd["thumb"]:
                info["thumb"] = fd["thumb"]
            if fd["latest_title"]:
                info["title"] = f"{info['channel']} — {fd['latest_title']}"
            info["latest_upload_ts"] = max(info["latest_upload_ts"], fd["latest_ts"])
    return info


def _check_channel_last_upload_ts(channel_url: str, pre_ts: int = 0) -> int:
    best_ts = int(pre_ts or 0)
    if not channel_url:
        return best_ts

    if "youtube.com" in channel_url.lower():
        cid = _resolve_canonical_yt_cid(channel_url)
        if cid:
            fd = _read_yt_feed_latest(cid)
            best_ts = max(best_ts, int(fd["latest_ts"] or 0))
    return best_ts


def _layer7_gemini_same_creator(
    source_imgs_b64: list[str],
    creator: dict[str, Any],
    cand_meta: dict[str, Any],
    gemini_key: str | None,
) -> tuple[bool, int]:
    """Compare source creator images & names against candidate YT/FB match via Gemini Vision."""
    cand_b64 = _fetch_img_b64(cand_meta.get("thumb") or "")
    is_exact_visual = any(k in cand_meta.get("source", "") for k in ("Layer 1", "Layer 4", "Layer 5", "Layer 6"))
    if not gemini_key or not cand_b64:
        # Without thumbnail, only confirm direct bio URL or exact creator name + active video date match
        if "Layer 1" in cand_meta.get("source", ""):
            return True, 85
        c_blob = f"{cand_meta.get('channel','')} {cand_meta.get('title','')}".lower()
        name_hit = len(creator["name"].strip()) >= 3 and creator["name"].lower() in c_blob and int(cand_meta.get("latest_upload_ts") or 0) > 0
        return name_hit, (80 if name_hit else 0)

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
        "Compare the creator face, RV/studio/workshop/props, editing layout, channel name, and translated topic.\n"
        "Note: Overseas mirrors often use Traditional Chinese, English, or slightly different handles.\n"
        "Is the candidate showing the SAME creator / footage (official channel, second profile, or re-upload), OR a DIFFERENT person?\n"
        'Return ONLY JSON: {"verdict": "SAME_CREATOR" or "DIFFERENT_PERSON", "confidence": 0-100}'
    )
    parts.append({"text": prompt})
    res = call_gemini(parts, gemini_key, temperature=0.1, json_mode=True)
    is_similar_only = "Yandex Similar" in cand_meta.get("source", "")
    min_conf = 78 if is_similar_only else 60
    if isinstance(res, dict):
        same = str(res.get("verdict") or "").upper() == "SAME_CREATOR"
        conf = int(res.get("confidence") or 0)
        return (same and conf >= min_conf), conf
    strict_exact = is_exact_visual and not is_similar_only
    return strict_exact, (75 if strict_exact else 0)


def _serpapi_google_lens_final_gate(
    creator: dict[str, Any],
    stats: dict[str, Any],
    source_b64s: list[str],
    gemini_key: str | None,
    already_seen_keys: set[str],
) -> dict[str, Any]:
    """
    FINAL STAGE (quota-preserving): Run SerpApi Google Lens ONLY on creators who already passed
    all free layers (Bio + YT Live + Bing/Yahoo + Yandex). Never wastes searches on rejected accounts,
    and automatically disables Google Lens cleanly (without stopping automation) when the 250 quota runs out.
    """
    api_key = os.environ.get("SERPAPI_KEY", "").strip()
    if not api_key:
        return {"status": "disabled", "hits": 0, "left": None, "confirmed": []}

    left: int | None = None
    try:
        acc = requests.get("https://serpapi.com/account.json", params={"api_key": api_key}, timeout=12)
        if acc.status_code == 200:
            ad = acc.json()
            left = int(ad.get("total_searches_left") if ad.get("total_searches_left") is not None else ad.get("plan_searches_left") or 0)
            if left <= 0:
                print("  [8Layer] SerpApi Google Lens quota exhausted (0 left) — auto-disabled; continuing 24/7 automation!", flush=True)
                return {"status": "quota_exhausted", "hits": 0, "left": 0, "confirmed": []}
    except Exception:
        pass

    # Candidate public HTTPS images (max 3 per surviving finalist: top thumbnail, avatar, 2nd thumbnail)
    raw_urls = [
        stats.get("top_video", {}).get("thumbnail") or "",
        creator.get("avatar_url") or "",
        (creator.get("videos") or [{}, {}])[1].get("thumbnail") if len(creator.get("videos") or []) > 1 else "",
    ]
    img_urls: list[str] = []
    for u in raw_urls:
        u_clean = str(u or "").strip()
        if u_clean.startswith("//"):
            u_clean = "https:" + u_clean
        elif u_clean.startswith("http://"):
            u_clean = "https://" + u_clean[7:]
        if u_clean.startswith("https://") and u_clean not in img_urls:
            img_urls.append(u_clean)

    serp_hits = 0
    serp_cands: list[dict[str, Any]] = []
    for idx, img_u in enumerate(img_urls[:3], 1):
        try:
            resp = requests.get(
                "https://serpapi.com/search.json",
                params={"engine": "google_lens", "type": "all", "url": img_u, "api_key": api_key},
                timeout=28,
            )
            data = resp.json() if "json" in (resp.headers.get("content-type") or "").lower() else {}
            err_msg = str(data.get("error") or "").lower()
            if resp.status_code in (402, 429) or any(k in err_msg for k in ("run out of searches", "quota", "exceeded", "limit")):
                print("  [8Layer] SerpApi 250-search quota finished — auto-disabling Google Lens; continuing 24/7 automation!", flush=True)
                return {"status": "quota_exhausted", "hits": serp_hits, "left": 0, "confirmed": []}
            if resp.status_code != 200 or err_msg:
                print(f"  [warn] SerpApi Lens error on img {idx}: {resp.status_code} {err_msg[:100]}", flush=True)
                continue

            if left is not None:
                left = max(0, left - 1)
            links: list[str] = []
            for item in [*(data.get("exact_matches") or []), *(data.get("visual_matches") or [])]:
                if isinstance(item, dict) and item.get("link"):
                    links.append(str(item["link"]))
            for su in _extract_social_urls(links):
                serp_hits += 1
                k = _norm_social_key(su)
                if k not in already_seen_keys:
                    already_seen_keys.add(k)
                    serp_cands.append({"source": f"Final Stage (SerpApi Google Lens #{idx})", "url": su})
        except Exception as exc:
            print(f"  [warn] SerpApi Lens request exception: {exc}", flush=True)

    confirmed: list[dict[str, Any]] = []
    for cand in serp_cands[:12]:
        meta = _fetch_yt_fb_metadata(cand)
        same, conf = _layer7_gemini_same_creator(source_b64s, creator, meta, gemini_key)
        if same:
            meta["confidence"] = conf
            confirmed.append(meta)

    print(f"  [8Layer] SerpApi Google Lens Final Gate: checked={len(img_urls[:3])}, social_hits={serp_hits}, confirmed={len(confirmed)}, left={left}", flush=True)
    return {"status": "verified", "hits": serp_hits, "left": left, "confirmed": confirmed}


def verify_creator_8layer(
    creator: dict[str, Any],
    stats: dict[str, Any],
    audit: dict[str, Any],
    gemini_key: str | None,
    cookies_txt: str = "",
) -> dict[str, Any]:
    """Run all 8 verification layers cleanly with separate text & visual budgets so new profiles are never missed."""
    bio_cands, vip_claim = _layer1_bio_audit(creator)
    text_cands = _layer2_3_text_search(creator, audit, gemini_key)

    visual_cands: list[dict[str, Any]] = []
    yandex_hits = 0
    lens_hits = 0
    lens_blocked = False
    ref = creator["profile_url"]
    with tempfile.TemporaryDirectory(prefix="verify8_") as td:
        wdir = Path(td)
        img_tasks: list[tuple[str, Path, str]] = []

        av_path = wdir / "avatar.jpg"
        av_url = creator.get("avatar_url") or ""
        if _download_img_file(av_url, av_path, referer=ref):
            img_tasks.append(("Layer 4 (Avatar)", av_path, av_url))

        thumb_vids = list({v["id"]: v for v in [*creator["videos"][:2], stats["top_video"]]}.values())[:3]
        for idx, tv in enumerate(thumb_vids, 1):
            tp = wdir / f"thumb_{idx}.jpg"
            turl = tv.get("thumbnail") or ""
            if _download_img_file(turl, tp, referer=ref):
                img_tasks.append((f"Layer 5 (Thumb {idx})", tp, turl))

        mid_frames = _extract_mid_frames(creator, creator["videos"][0], wdir, cookies_txt)
        for fp in mid_frames:
            img_tasks.append((f"Layer 6 ({fp.stem})", fp, ""))

        seen_keys = {_norm_social_key(c["url"]) for c in [*bio_cands, *text_cands]}
        with sync_playwright() as p:
            b = p.chromium.launch(headless=True, args=["--disable-blink-features=AutomationControlled"])
            ctx = b.new_context(user_agent=UA, locale="en-US", viewport={"width": 1366, "height": 768})
            ypage = ctx.new_page()
            lpage = ctx.new_page()
            Stealth().apply_stealth_sync(ypage)
            Stealth().apply_stealth_sync(lpage)

            for tag, img_p, pub_url in img_tasks:
                for u, is_sim in _yandex_reverse_search(ypage, img_p):
                    yandex_hits += 1
                    k = _norm_social_key(u)
                    if k not in seen_keys:
                        seen_keys.add(k)
                        lbl = f"{tag} Yandex Similar" if is_sim else f"{tag} Yandex"
                        visual_cands.append({"source": lbl, "url": u})
                if not lens_blocked:
                    ghits, is_blk = _google_lens_reverse_search(lpage, img_p, pub_url)
                    if is_blk:
                        lens_blocked = True
                        print("  [8Layer] Google Lens: CAPTCHA skipped -> relying on Yandex + yt-dlp + DDG YT/FB + Bio/Title checks", flush=True)
                    for u in ghits:
                        lens_hits += 1
                        k = _norm_social_key(u)
                        if k not in seen_keys:
                            seen_keys.add(k)
                            visual_cands.append({"source": f"{tag} Google Lens", "url": u})
                time.sleep(random.uniform(1.2, 2.2))

            ctx.close()
            b.close()

    # Keep dedicated slots for BOTH bio+text (live YT channels/videos!) AND visual hits
    ordered_cands: list[dict[str, Any]] = []
    seen_audit: set[str] = set()
    for c in [*bio_cands, *text_cands[:12], *visual_cands[:16], *text_cands[12:18]]:
        k = _norm_social_key(c["url"])
        if k not in seen_audit:
            seen_audit.add(k)
            ordered_cands.append(c)
        if len(ordered_cands) >= 28:
            break

    print(
        f"  [8Layer] bio={len(bio_cands)}, text={len(text_cands)}, visual={len(visual_cands)} "
        f"(yandex={yandex_hits}, lens={lens_hits}, lens_captcha={lens_blocked}) -> auditing {len(ordered_cands)} in L7",
        flush=True,
    )

    source_b64s: list[str] = []
    for url in [creator.get("avatar_url") or "", *[v.get("thumbnail") or "" for v in creator["videos"][:2]]]:
        b64 = _fetch_img_b64(url, referer=ref)
        if b64:
            source_b64s.append(b64)

    confirmed_same: list[dict[str, Any]] = []
    for cand in ordered_cands:
        meta = _fetch_yt_fb_metadata(cand)
        same, conf = _layer7_gemini_same_creator(source_b64s, creator, meta, gemini_key)
        if same:
            meta["confidence"] = conf
            confirmed_same.append(meta)

    audit_stats = {
        "yt_bing_hits": len(text_cands),
        "yandex_hits": yandex_hits,
        "lens_hits": lens_hits,
        "lens_blocked": lens_blocked,
        "lens_captcha_skipped": lens_blocked,
        "audited_l7": len(ordered_cands),
        "serpapi_status": "not_run",
        "serpapi_hits": 0,
        "serpapi_left": None,
    }

    now_ts = int(datetime.now(timezone.utc).timestamp())

    # First check Layer 8 on free-layer matches (reject active <180d BEFORE spending any SerpApi quota!)
    pre_abandoned: list[dict[str, Any]] = []
    for m in confirmed_same:
        ch_url = m.get("channel_url") or m["url"]
        last_ts = _check_channel_last_upload_ts(ch_url, pre_ts=int(m.get("latest_upload_ts") or 0))
        if last_ts == 0:
            if "Yandex Similar" in m.get("source", "") and int(m.get("confidence") or 0) < 85:
                continue
            print(f"  [8Layer] VERDICT=REJECTED_ACTIVE_YT_FB (unknown date on {m['url']})", flush=True)
            return {
                "status": "REJECTED_ACTIVE_YT_FB",
                "vip_no_overseas_claim": vip_claim,
                "matched_urls": [x["url"] for x in confirmed_same],
                "audit_stats": audit_stats,
            }
        age_days = (now_ts - last_ts) / 86400.0
        if age_days < 180:
            print(f"  [8Layer] VERDICT=REJECTED_ACTIVE_YT_FB (active {age_days:.1f}d ago on {ch_url})", flush=True)
            return {
                "status": "REJECTED_ACTIVE_YT_FB",
                "vip_no_overseas_claim": vip_claim,
                "matched_urls": [x["url"] for x in confirmed_same],
                "audit_stats": audit_stats,
            }
        months = max(6, int(round(age_days / 30.0)))
        pre_abandoned.append({"url": ch_url, "months": months})

    # FINAL STAGE: Only surviving finalists reach SerpApi Google Lens (saves the 250/month quota!)
    seen_all = {_norm_social_key(c["url"]) for c in [*bio_cands, *text_cands, *visual_cands]}
    serp_res = _serpapi_google_lens_final_gate(creator, stats, source_b64s, gemini_key, seen_all)
    audit_stats["serpapi_status"] = serp_res["status"]
    audit_stats["serpapi_hits"] = serp_res["hits"]
    audit_stats["serpapi_left"] = serp_res["left"]

    for m in serp_res["confirmed"]:
        ch_url = m.get("channel_url") or m["url"]
        last_ts = _check_channel_last_upload_ts(ch_url, pre_ts=int(m.get("latest_upload_ts") or 0))
        if last_ts == 0:
            print(f"  [8Layer] VERDICT=REJECTED_ACTIVE_YT_FB via SerpApi Lens (unknown date on {m['url']})", flush=True)
            return {
                "status": "REJECTED_ACTIVE_YT_FB",
                "vip_no_overseas_claim": vip_claim,
                "matched_urls": [x["url"] for x in [*confirmed_same, *serp_res["confirmed"]]],
                "audit_stats": audit_stats,
            }
        age_days = (now_ts - last_ts) / 86400.0
        if age_days < 180:
            print(f"  [8Layer] VERDICT=REJECTED_ACTIVE_YT_FB via SerpApi Lens (active {age_days:.1f}d ago on {ch_url})", flush=True)
            return {
                "status": "REJECTED_ACTIVE_YT_FB",
                "vip_no_overseas_claim": vip_claim,
                "matched_urls": [x["url"] for x in [*confirmed_same, *serp_res["confirmed"]]],
                "audit_stats": audit_stats,
            }
        months = max(6, int(round(age_days / 30.0)))
        pre_abandoned.append({"url": ch_url, "months": months})

    all_confirmed = [*confirmed_same, *serp_res["confirmed"]]
    if not all_confirmed:
        print(f"  [8Layer] VERDICT=CLEAN (0 confirmed matches; serpapi={serp_res['status']})", flush=True)
        return {
            "status": "CLEAN",
            "vip_no_overseas_claim": vip_claim,
            "matched_urls": [],
            "audit_stats": audit_stats,
        }

    best_ab = pre_abandoned[0]
    print(f"  [8Layer] VERDICT=YT_ABANDONED ({best_ab['months']}m ago on {best_ab['url']})", flush=True)
    return {
        "status": "YT_ABANDONED",
        "vip_no_overseas_claim": vip_claim,
        "abandoned_url": best_ab["url"],
        "abandoned_label": f"{best_ab['months']} months ago",
        "matched_urls": [x["url"] for x in all_confirmed],
        "audit_stats": audit_stats,
    }
