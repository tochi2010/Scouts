import statistics
from .db import rows

def team_rankings() -> list[dict]:
    obs = rows("SELECT team_number, action_type, value, confidence, status FROM observations WHERE team_number IS NOT NULL AND status != 'discarded'")
    grouped: dict[int, list[dict]] = {}
    for item in obs:
        grouped.setdefault(item["team_number"], []).append(item)
    result = []
    for team, items in grouped.items():
        nums = []
        for item in items:
            try: nums.append(float(item["value"]))
            except (TypeError, ValueError): pass
        result.append({"team_number": team, "observations": len(items), "numeric_observations": len(nums), "average_value": round(statistics.mean(nums), 3) if nums else None, "median_value": round(statistics.median(nums), 3) if nums else None, "confidence": round(statistics.mean([i["confidence"] for i in items]), 3) if items else 0})
    return sorted(result, key=lambda x: (x["average_value"] is not None, x["average_value"] or 0), reverse=True)
