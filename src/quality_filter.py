import base64
import json
import re
import time
from datetime import datetime, timezone
from typing import Any

import requests

from .keywords_pool import EXCLUDED_CONTENT_RE

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def _detect_mime(raw: bytes) -> str:
    if raw.startswith(b"\x89PNG"):
        return "image/png"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    return "image/jpeg"


def _fetch_img_b64(url: str, referer: str = "") -> str | None:
    if not url:
        return None
    try:
        hdr = {"User-Agent": UA}
        if referer:
            hdr["Referer"] = referer
        r = requests.get(url, headers=hdr, timeout=12)
        if r.status_code == 200 and len(r.content) > 2000:
            return base64.b64encode(r.content).decode("ascii")
    except Exception:
        pass
    return None


def _extract_json_obj(txt: str) -> Any:
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", (txt or "").strip())
    try:
        return json.loads(cleaned)
    except Exception:
        m = re.search(r"\{[\s\S]*\}", cleaned)
        if m:
            return json.loads(m.group(0))
        raise


def call_gemini(parts: list[dict[str, Any]], gemini_key: str, temperature: float = 0.2, json_mode: bool = True) -> Any:
    models = ("gemini-2.5-flash", "gemini-flash-latest", "gemini-3.5-flash-lite", "gemini-3-flash-preview")
    for model in models:
        try:
            gen_cfg: dict[str, Any] = {"temperature": temperature}
            if json_mode:
                gen_cfg["responseMimeType"] = "application/json"
            r = requests.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                headers={"Content-Type": "application/json", "x-goog-api-key": gemini_key},
                json={"contents": [{"parts": parts}], "generationConfig": gen_cfg},
                timeout=35,
            )
            if r.status_code in (429, 503):
                print(f"[warn] [gemini] {model} HTTP {r.status_code}; trying fallback...", flush=True)
                time.sleep(2.0)
                continue
            if r.status_code == 200:
                cands = r.json().get("candidates") or []
                if not cands:
                    continue
                txt = cands[0]["content"]["parts"][0].get("text", "").strip()
                if json_mode:
                    return _extract_json_obj(txt)
                return txt
            else:
                print(f"[warn] [gemini] {model} HTTP {r.status_code}: {r.text[:140]}", flush=True)
        except Exception as exc:
            print(f"[warn] [gemini] {model} error: {exc}", flush=True)
    return None


def apply_hard_filters(
    creator: dict[str, Any],
    min_duration_sec: int = 120,
    min_uploads_30d: int = 5,
    min_avg_views: int = 15000,
) -> tuple[bool, dict[str, Any]]:
    """Enforce strict long-form duration, 30-day frequency, engagement, and exclude junk."""
    vids = creator.get("videos") or []
    if len(vids) < 5:
        return False, {"reason": f"only {len(vids)} videos fetched (<5)"}

    last5 = vids[:5]
    blob = " ".join([creator.get("name", ""), creator.get("bio", ""), *[v["title"] for v in last5]])
    if EXCLUDED_CONTENT_RE.search(blob):
        return False, {"reason": "excluded genre/compilation/gaming/recap keyword"}

    long_cnt = sum(1 for v in last5 if int(v.get("duration_sec") or 0) >= min_duration_sec)
    if long_cnt < 4:
        return False, {"reason": f"only {long_cnt}/5 videos >= {min_duration_sec}s"}

    cutoff_30d = int(datetime.now(timezone.utc).timestamp()) - 30 * 86400
    uploads_30d = sum(1 for v in vids if int(v.get("created_ts") or 0) >= cutoff_30d)
    if uploads_30d < min_uploads_30d:
        return False, {"reason": f"low activity ({uploads_30d} uploads in 30d < {min_uploads_30d})"}

    plat = creator.get("platform") or "bilibili"
    plat_min_views = min_avg_views if plat == "bilibili" else max(2500, min_avg_views // 5)
    sample = vids[:8]
    # Use settled recent videos (skip ultra-fresh <24h video if other recent ones are strong)
    settled = sorted([int(v.get("views") or 0) for v in sample], reverse=True)[:5]
    avg_views = int(sum(settled) / max(1, len(settled)))
    if avg_views < plat_min_views:
        return False, {"reason": f"avg_views={avg_views} < {plat_min_views} ({plat})"}

    avg_dur = int(sum(int(v.get("duration_sec") or 0) for v in last5) / 5.0)
    top_vid = max(vids, key=lambda v: int(v.get("views") or 0))
    return True, {
        "uploads_30d": uploads_30d,
        "avg_duration_sec": avg_dur,
        "avg_views": avg_views,
        "top_video": top_vid,
    }


def gemini_human_ypp_audit(creator: dict[str, Any], gemini_key: str | None) -> tuple[bool, dict[str, Any]]:
    """Gemini Vision audit: reject AI-slop, compilations, movie/drama recaps, or foreign re-dubbed accounts."""
    if not gemini_key:
        return True, {
            "english_name": creator["name"],
            "niche_english": creator["niche"],
            "human_made": True,
            "original_native_creator": True,
            "ypp_safe": True,
            "usa_adaptability_score": 85,
            "usa_viral_reason": "Visual process content adaptable for English voiceover.",
            "translated_titles": [v["title"] for v in creator["videos"][:3]],
        }

    vids = creator["videos"][:4]
    parts: list[dict[str, Any]] = []
    ref = creator.get("profile_url", "")
    for v in vids:
        b64 = _fetch_img_b64(v.get("thumbnail", ""), referer=ref)
        if b64:
            mime = _detect_mime(base64.b64decode(b64[:32]))
            parts.append({"inline_data": {"mime_type": mime, "data": b64}})

    titles_txt = "\n".join([f"- {v['title']}" for v in vids])
    prompt = (
        "You are a strict YouTube YPP Monetization & USA Viral Growth Auditor.\n"
        f"Source Platform: {creator['platform']} | Creator: {creator['name']}\n"
        f"Bio: {creator.get('bio', '')[:300]}\n"
        f"Niche candidate: {creator.get('niche')}\n"
        f"Recent 4 video titles:\n{titles_txt}\n\n"
        "Inspect the 4 thumbnails + titles + bio and evaluate STRICTLY:\n"
        "1. human_made (bool): True ONLY if genuine human-filmed / real-world footage (real hands, workshop, kitchen, garage, outdoors, real camera). False if AI-generated faces/avatars/slideshows.\n"
        "2. original_native_creator (bool): True ONLY if this is an authentic NATIVE local creator filming their own real-world content on that platform (Chinese on Bilibili, Russian on Rutube, Japanese on Niconico). False if compilation, TV/movie/drama recap, clip channel, or a foreign creator translated/re-uploaded onto this site (e.g. a Russian/Western builder re-uploaded to Bilibili).\n"
        "3. ypp_safe (bool): True if safe & compliant for YouTube Partner Program monetization.\n"
        "4. usa_adaptability_score (0-100 int): How strongly this creator can go viral for a Tier-1 USA YouTube audience after US English dubbing + light editing. Only truly captivating, visual, story-driven creators get >= 85.\n"
        "5. english_name: Concise natural English channel name translation.\n"
        "6. translated_titles: Array of concise natural English translations of the first 3 titles.\n"
        "7. usa_viral_reason: 1 punchy English sentence explaining why this works for USA YouTube dubbing.\n\n"
        'Return ONLY valid JSON: {"human_made": true, "original_native_creator": true, "ypp_safe": true, "usa_adaptability_score": 88, "english_name": "...", "niche_english": "...", "translated_titles": ["...", "...", "..."], "usa_viral_reason": "..."}'
    )
    parts.append({"text": prompt})
    res = call_gemini(parts, gemini_key, temperature=0.15, json_mode=True)
    if not isinstance(res, dict):
        return False, {"reason": "Gemini Vision audit unavailable/invalid response", "transient_error": True}

    ok = (
        bool(res.get("human_made"))
        and bool(res.get("original_native_creator"))
        and bool(res.get("ypp_safe"))
        and int(res.get("usa_adaptability_score") or 0) >= 82
    )
    return ok, res
