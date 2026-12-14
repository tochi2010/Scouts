import csv, json
from datetime import datetime, timezone
from .config import ROOT, settings
from .db import rows

def export_all() -> dict:
    # Export público: únicamente partidos. Las observaciones/evidencias son
    # datos internos de revisión y no deben mezclarse con el archivo final.
    matches = rows("SELECT * FROM matches ORDER BY id")
    payload = {"schema_version":"1.0", "season":2026, "game":"BIOBUZZ", "generated_at":datetime.now(timezone.utc).isoformat(), "source":"Taman Keet AI Scout", "matches":matches}
    out = ROOT / settings.exports_dir
    out.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    json_path = out / f"matches_{stamp}.json"
    csv_path = out / f"matches_{stamp}.csv"
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    with csv_path.open("w", newline="", encoding="utf-8") as f:
        fields = list(matches[0].keys()) if matches else ["id","match_number","level","status","red_1","red_2","blue_1","blue_2"]
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(matches)
    return {"json": str(json_path), "csv": str(csv_path), "matches": len(matches), "observations": 0, "scope": "matches-only"}
