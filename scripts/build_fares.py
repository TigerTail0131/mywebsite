import json
import os
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT_DATA = ROOT / "data" / "timetables.json"
OVERRIDES_PATH = ROOT / "data" / "timetables.override.json"

SOURCES = {
    "kmb_routes": os.environ.get("KMB_ROUTES_URL", "https://data.etabus.gov.hk/v1/transport/kmb/route/"),
    "ctb_routes": os.environ.get("CTB_ROUTES_URL", "https://rt.data.gov.hk/v2/transport/citybus/route/CTB"),
    "gmb_routes": os.environ.get("GMB_ROUTES_URL", "https://data.etagmb.gov.hk/route/"),
}


def fetch_json(url: str) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "hk-transport-builder/1.0"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8"))


def main() -> None:
    OUT_DATA.parent.mkdir(parents=True, exist_ok=True)
    payload: dict = {
        "source": "HK Public Transport Routes & Timetables",
        "timetableOverrides": {},
    }

    if OVERRIDES_PATH.exists():
        payload["timetableOverrides"] = json.loads(OVERRIDES_PATH.read_text(encoding="utf-8"))

    for key, url in SOURCES.items():
        if not url:
            continue
        try:
            payload[key] = fetch_json(url)
        except Exception as exc:
            payload[f"{key}_error"] = str(exc)

    compact = os.environ.get("COMPACT_JSON", "1").strip() == "1"
    serialized = (
        json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        if compact
        else json.dumps(payload, ensure_ascii=False, indent=2)
    )
    OUT_DATA.write_text(serialized, encoding="utf-8")
    print(f"Wrote {OUT_DATA}", flush=True)


if __name__ == "__main__":
    main()
