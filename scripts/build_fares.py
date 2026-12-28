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

SOURCES = {
    "bus": os.environ.get("TD_BUS_MDB_URL", "https://static.data.gov.hk/td/routes-and-fares/ROUTE_BUS.mdb"),
    "bus_sec": os.environ.get("TD_BUS_SEC_MDB_URL", ""),
    "gmb": os.environ.get("TD_GMB_MDB_URL", "https://static.data.gov.hk/td/routes-and-fares/ROUTE_GMB.mdb"),
    "gmb_sec": os.environ.get("TD_GMB_SEC_MDB_URL", ""),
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


def parse_seq(row: dict[str, str]) -> int | None:
    for key in ("STOP_SEQ", "Stop_Seq", "stop_seq", "ON_SEQ", "On_Seq", "SEQ"):
        raw = (row.get(key) or "").strip()
        if raw:
            try:
                return int(float(raw))
            except ValueError:
                continue
    return None


def build_kind(kind: str, mdb_path: Path) -> dict:
    tables = list_tables(mdb_path)
    route_tbl = pick_table(tables, ("route", "fare")) or pick_table(tables, ("route",))
    sec_tbl = pick_table(tables, ("section", "fare")) or pick_table(tables, ("sec",))

    routes: dict = {}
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
        append_sections_from_table(routes, mdb_path, sec_tbl)

    return routes


def append_sections_from_table(routes: dict, mdb_path: Path, table: str) -> None:
    raw = subprocess.check_output(["mdb-export", str(mdb_path), table], text=True)
    lines = raw.splitlines()
    if not lines:
        return

    reader = csv.DictReader(lines)
    for row in reader:
        route_id = (row.get("ROUTE_ID") or row.get("Route_ID") or row.get("route_id") or "").strip()
        if not route_id or route_id not in routes:
            continue

        raw_on_seq = (row.get("ON_SEQ") or row.get("on_seq") or "").strip()
        raw_off_seq = (row.get("OFF_SEQ") or row.get("off_seq") or "").strip()
        fare = parse_fare(
            row.get("PRICE")
            or row.get("price")
            or row.get("FARE")
            or row.get("Fare")
            or row.get("SECTION_FARE")
        )
        if fare is None or not raw_on_seq:
            continue

        try:
            on_seq = int(float(raw_on_seq))
            off_seq = int(float(raw_off_seq)) if raw_off_seq else None
        except ValueError:
            continue

        routes[route_id]["sections"].append({
            "stopSeq": on_seq,
            "offSeq": off_seq,
            "fare": fare,
        })

    for entry in routes.values():
        by_seq: dict[int, float] = {}
        for s in entry["sections"]:
            seq = s["stopSeq"]
            if seq not in by_seq or s["fare"] < by_seq[seq]:
                by_seq[seq] = s["fare"]
        entry["sections"] = [{"stopSeq": k, "fare": by_seq[k]} for k in sorted(by_seq)]


def attach_sections(routes: dict, mdb_path: Path) -> None:
    tables = list_tables(mdb_path)
    sec_tbl = pick_table(tables, ("section",)) or pick_table(tables, ("sec",)) or (tables[0] if tables else None)
    if sec_tbl:
        append_sections_from_table(routes, mdb_path, sec_tbl)

def compress_sections(entries: list[dict]) -> list[dict]:
    """Combine consecutive stops with the same fare into range bands."""
    if not entries:
        return []

    sorted_items = sorted(
        (
            (int(item["stopSeq"]), round(float(item["fare"]), 2))
            for item in entries
            if item.get("stopSeq") is not None and item.get("fare") is not None
        ),
        key=lambda x: x[0],
    )
    if not sorted_items:
        return []

    bands: list[dict] = []
    start_seq, cur_fare = sorted_items[0]
    prev_seq = start_seq

    for seq, fare in sorted_items[1:]:
        if fare == cur_fare and seq <= prev_seq + 1:
            prev_seq = seq
            continue
        bands.append({
            "fromSeq": start_seq,
            "toSeq": prev_seq,
            "stopSeq": start_seq,
            "fare": cur_fare,
        })
        start_seq, cur_fare = seq, fare
        prev_seq = seq

    bands.append({
        "fromSeq": start_seq,
        "toSeq": prev_seq,
        "stopSeq": start_seq,
        "fare": cur_fare,
    })
    return bands


def main() -> None:
    OUT_FARES.parent.mkdir(parents=True, exist_ok=True)
    payload: dict = {"source": "TD Routes and fares of public transport", "bus": {}, "gmb": {}}

    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)

        for kind in ("bus", "gmb"):
            url = SOURCES.get(kind, "").strip()
            if not url:
                continue
            mdb_file = tmp_dir / f"{kind}.mdb"
            try:
                download(url, mdb_file)
                payload[kind] = build_kind(kind, mdb_file)
            except Exception as exc:
                payload[f"{kind}_error"] = str(exc)

            sec_url = SOURCES.get(f"{kind}_sec", "").strip()
            if sec_url:
                sec_mdb = tmp_dir / f"{kind}_sec.mdb"
                try:
                    download(sec_url, sec_mdb)
                    attach_sections(payload[kind], sec_mdb)
                except Exception as exc:
                    payload[f"{kind}_sec_error"] = str(exc)

    if OVERRIDES_PATH.exists():
        payload["timetableOverrides"] = json.loads(OVERRIDES_PATH.read_text(encoding="utf-8"))
    else:
        payload["timetableOverrides"] = {}

    OUT_FARES.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    bus_secs = sum(1 for r in payload["bus"].values() if r.get("sections"))
    gmb_secs = sum(1 for r in payload["gmb"].values() if r.get("sections"))
    print(
        f"Wrote {OUT_FARES} "
        f"(bus={len(payload['bus'])}, bus_with_sections={bus_secs}, "
        f"gmb={len(payload['gmb'])}, gmb_with_sections={gmb_secs})"
    )


if __name__ == "__main__":
    main()
