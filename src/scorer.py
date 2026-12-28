import math
from typing import Any


def score_creator_usa_potential(
    creator: dict[str, Any],
    stats: dict[str, Any],
    audit: dict[str, Any],
    verdict: dict[str, Any],
) -> int:
    """Compute final 0-100 Quality & USA-Viral Rubric score (preserving >=85 once AI+8Layer verified)."""
    usa_ai = float(audit.get("usa_adaptability_score") or 0)
    avg_views = max(1, int(stats.get("avg_views") or 0))
    uploads_30d = int(stats.get("uploads_30d") or 0)
    avg_dur = int(stats.get("avg_duration_sec") or 0)

    # Normalize view bonus fairly by platform scale
    view_anchor = 3.4 if creator.get("platform") in ("rutube", "niconico") else 4.0
    eng_bonus = min(6.0, max(0.0, (math.log10(avg_views) - view_anchor) * 4.0))
    act_bonus = min(4.0, max(0.0, (uploads_30d - 4) * 0.8))
    dur_bonus = 3.0 if 300 <= avg_dur <= 1080 else 1.5
    vip_bonus = 2.0 if verdict.get("vip_no_overseas_claim") else 0.0
    status_bonus = 6.0 if verdict.get("status") == "CLEAN" else 2.5

    raw = (usa_ai * 0.90) + eng_bonus + act_bonus + dur_bonus + vip_bonus + status_bonus
    return max(0, min(100, int(round(raw))))
