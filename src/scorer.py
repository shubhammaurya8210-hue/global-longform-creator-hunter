import math
from typing import Any


def score_creator_usa_potential(
    creator: dict[str, Any],
    stats: dict[str, Any],
    audit: dict[str, Any],
    verdict: dict[str, Any],
) -> int:
    """Compute final 0-100 Quality & USA-Viral Rubric score (strongly prioritizing 100% CLEAN creators)."""
    usa_ai = float(audit.get("usa_adaptability_score") or 0)
    avg_views = max(1, int(stats.get("avg_views") or 0))
    uploads_30d = int(stats.get("uploads_30d") or 0)
    avg_dur = int(stats.get("avg_duration_sec") or 0)

    eng_bonus = min(7.0, max(0.0, (math.log10(avg_views) - 4.0) * 4.5))
    act_bonus = min(4.0, max(0.0, (uploads_30d - 4) * 0.8))
    dur_bonus = 3.0 if 300 <= avg_dur <= 1080 else 1.5
    vip_bonus = 2.0 if verdict.get("vip_no_overseas_claim") else 0.0
    clean_bonus = 6.0 if verdict.get("status") == "CLEAN" else 0.0

    raw = (usa_ai * 0.82) + eng_bonus + act_bonus + dur_bonus + vip_bonus + clean_bonus
    return max(0, min(100, int(round(raw))))
