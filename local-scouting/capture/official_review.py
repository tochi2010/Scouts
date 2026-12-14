"""Attach FTCScout results to an existing capture without rewriting Gemini observations."""
import argparse
import json
import re
from datetime import datetime, timezone

import httpx

from backend.config import ROOT, settings
from capture.signal_scout import save_report


def attach_official_result(report_id: str, season: int, event: str):
    if not re.fullmatch(r"partido_[a-f0-9]{12}", report_id) or not re.fullmatch(r"[A-Z0-9]+", event):
        raise ValueError("Identificador de informe o evento inválido")
    path = ROOT / settings.recordings_dir / f"{report_id}.json"
    report = json.loads(path.read_text(encoding="utf-8"))
    if report.get("status") != "NEEDS_REVIEW" or not report.get("analysis"):
        raise ValueError("El recorte debe tener análisis antes de adjuntar el resultado")
    reviewed = lookup_official_result(report["analysis"], season, event)
    if report.get("official_review"):
        report.setdefault("previous_official_reviews", []).append(report["official_review"])
    report["official_review"] = reviewed
    save_report(path, report)
    return reviewed


def lookup_official_result(analysis, season: int, event: str):
    if not re.fullmatch(r"[A-Z0-9]+", event):
        raise ValueError("Código de evento inválido")
    source = f"https://ftcscout-api.mmathijs.nl/rest/v1/events/{season}/{event}/matches"
    response = httpx.get(source, timeout=15)
    response.raise_for_status()
    candidates = [
        match for match in response.json()
        if str(match.get("id")) == str(analysis["matchNumber"])
        and match.get("tournamentLevel") == "Quals"
        and match.get("hasBeenPlayed")
    ]
    if len(candidates) != 1:
        raise ValueError("FTCScout no devolvió un partido de clasificación jugado e inequívoco")
    match = candidates[0]
    stations = {"One": 1, "Two": 2}
    reviewed = {"source": source, "eventCode": event, "season": season, "robots": [], "alliances": {}}
    for side in ("red", "blue"):
        lineup = [team for team in match["teams"] if team["alliance"].lower() == side and team.get("onField")]
        scores = match["scores"][side]
        if {team["teamNumber"] for team in lineup} != set(analysis[f"{side}Teams"] or []):
            raise ValueError(f"Los equipos de la alianza {side} no coinciden con el vídeo")
        seen_score = analysis.get(f"{side}Score")
        if seen_score is not None and seen_score != scores["totalPoints"]:
            raise ValueError(f"El marcador de la alianza {side} no coincide con el vídeo")
        reviewed["alliances"][side] = {
            "finalScore": scores.get("totalPoints"), "officialAutoPoints": scores.get("autoPoints"),
            "autoTips": scores.get("autoHiveTips"), "teleopTips": scores.get("dcHiveTips"),
            "gardenElements": scores.get("dcGardenPollenNectar"),
        }
        for team in lineup:
            station = stations.get(team["station"])
            if station is None:
                continue
            row = {"teamNumber": team["teamNumber"], "alliance": side, "station": station}
            for field, key in (("autoLeave", "autoLeave{}"), ("autoPark", "autoParkPoints{}"), ("endPark", "dcParkPoints{}")):
                points = scores.get(key.format(station))
                row[field] = points > 0 if type(points) is int else None
            # A verified alliance total of zero rules out any credited TIP by either robot.
            # Nonzero totals cannot identify which team completed them.
            for field, key in (("autoTips", "autoHiveTips"), ("teleopTips", "dcHiveTips")):
                total = scores.get(key)
                row[field] = 0 if type(total) is int and total == 0 else None
            reviewed["robots"].append(row)
    reviewed["reviewedAt"] = datetime.now(timezone.utc).isoformat()
    return reviewed


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report_id")
    parser.add_argument("season", type=int)
    parser.add_argument("event")
    args = parser.parse_args()
    review = attach_official_result(args.report_id, args.season, args.event)
    print(f"FTCScout: {len(review['robots'])} robots revisados en {review['eventCode']}")
