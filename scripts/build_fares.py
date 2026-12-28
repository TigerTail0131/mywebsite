import csv
import json
import os
import subprocess
import tempfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT_FARES = ROOT / "data" / "fares.json"
OVERRIDES_PATH = ROOT / "data" / "timetables.override.json"

# Confirm exact filenames from data.gov.hk "Routes and fares of public transport"
SOURCES = {
    "bus": os.environ.get("TD_BUS_MDB_URL", "https://static.data.gov.hk/td/routes-and-fares/FARE_BUS.mdb"),
    "gmb": os.environ.get("TD_GMB_MDB_URL", "https://static.data.gov.hk/td/routes-and-fares/FARE_GMB.mdb"),
}


def download(url: str, dest: Path) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": "hk-transport-builder/1.0"})
    with urllib.request.urlopen(req, timeout=60) as resp, open(dest, "wb") as f:
        f.write(resp.read())


def list_tables(mdb_path: Path) -> list[str]:
    out = subprocess.check_output(["mdb-tables", "-1", str(mdb_path)], text=True)
    return [line.strip() for line in out.splitlines() if line.strip()]


def read_table(mdb_path: Path, table: str) -> list[dict[str, str]]:
    raw = subprocess.check_output(["mdb-export", str(mdb_path), table], text=True)
    return list(csv.DictReader(raw.splitlines()))


def pick_table(tables: list[str], keywords: tuple[str, ...]) -> str | None:
    lowered = {t.lower(): t for t in tables}
    for t_low, orig in lowered.items():
        if all(k in t_low for k in keywords):
            return orig
    return None


def parse_fare(val: str | None) -> float | None:
    if not val:
        return None
    cleaned = val.replace("$", "").replace(",", "").strip()
    try:
        return round(float(cleaned), 2)
    except ValueError:
        return None


def build_kind(kind: str, mdb_path: Path) -> dict:
    tables = list_tables(mdb_path)
    route_tbl = pick_table(tables, ("route", "fare")) or pick_table(tables, ("route",))
    sec_tbl = pick_table(tables, ("section", "fare")) or pick_table(tables, ("sec",))

    routes = {}
    if route_tbl:
        for row in read_table(mdb_path, route_tbl):
            route_id = (row.get("ROUTE_ID") or row.get("Route_ID") or row.get("route_id") or "").strip()
            code = (row.get("ROUTE_NO") or row.get("Route_No") or row.get("route_code") or "").strip()
            company = (row.get("COMPANY_CODE") or row.get("Region") or kind.upper()).strip()
            full_fare = parse_fare(row.get("FULL_FARE") or row.get("Full_Fare") or row.get("FARE"))
            if not route_id and not code:
                continue
            key = route_id or f"{company}:{code}"
            routes[key] = {
                "company": company,
                "route": code or route_id,
                "fullFare": full_fare,
                "sections": [],
            }

    if sec_tbl:
        for row in read_table(mdb_path, sec_tbl):
            route_id = (row.get("ROUTE_ID") or row.get("Route_ID") or row.get("route_id") or "").strip()
            stop_seq = int(row.get("STOP_SEQ") or row.get("Stop_Seq") or row.get("stop_seq") or 0)
            fare = parse_fare(row.get("FARE") or row.get("Fare") or row.get("SECTION_FARE"))
            if route_id in routes and fare is not None:
                routes[route_id]["sections"].append({"stopSeq": stop_seq, "fare": fare})

    for entry in routes.values():
        entry["sections"].sort(key=lambda x: x["stopSeq"])

    return routes


def main() -> None:
    OUT_FARES.parent.mkdir(parents=True, exist_ok=True)
    payload = {"source": "TD Routes and fares of public transport", "bus": {}, "gmb": {}}

    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        for kind, url in SOURCES.items():
            mdb_file = tmp_dir / f"{kind}.mdb"
            try:
                download(url, mdb_file)
                payload[kind] = build_kind(kind, mdb_file)
            except Exception as exc:
                payload[f"{kind}_error"] = str(exc)

    if OVERRIDES_PATH.exists():
        payload["timetableOverrides"] = json.loads(OVERRIDES_PATH.read_text(encoding="utf-8"))
    else:
        payload["timetableOverrides"] = {}

    OUT_FARES.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Wrote {OUT_FARES} (bus={len(payload['bus'])}, gmb={len(payload['gmb'])})")


if __name__ == "__main__":
    main()
