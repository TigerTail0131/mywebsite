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
    "bus_sec": os.environ.get("TD_BUS_SEC_MDB_URL", "https://static.data.gov.hk/td/routes-and-fares/FARE_BUS.mdb"),
    "gmb": os.environ.get("TD_GMB_MDB_URL", "https://static.data.gov.hk/td/routes-and-fares/ROUTE_GMB.mdb"),
    "gmb_sec": os.environ.get("TD_GMB_SEC_MDB_URL", "https://static.data.gov.hk/td/routes-and-fares/FARE_GMB.mdb"),
}


def download(url: str, dest: Path) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": "hk-transport-builder/1.0"})
    with urllib.request.urlopen(req, timeout=90) as resp, open(dest, "wb") as f:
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


def parse_int(val: str | None) -> int | None:
    if not val:
        return None
    raw = val.strip()
    if not raw:
        return None
    try:
        return int(float(raw))
    except ValueError:
        return None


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


def build_kind(kind: str, mdb_path: Path) -> dict:
    tables = list_tables(mdb_path)
    route_tbl = pick_table(tables, ("route", "fare")) or pick_table(tables, ("route",)) or (tables[0] if tables else None)
    sec_tbl = pick_table(tables, ("fare",)) or pick_table(tables, ("section",)) or pick_table(tables, ("sec",))

    routes: dict = {}
    if route_tbl:
        for row in read_table(mdb_path, route_tbl):
            route_id = (row.get("ROUTE_ID") or row.get("Route_ID") or row.get("route_id") or "").strip()
            code = (row.get("ROUTE_NO") or row.get("Route_No") or row.get("route_code") or "").strip()
            company = (row.get("COMPANY_CODE") or row.get("Region") or kind.upper()).strip()
            full_fare = parse_fare(
                row.get("FULL_FARE")
                or row.get("Full_Fare")
                or row.get("PRICE")
                or row.get("price")
                or row.get("FARE")
            )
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
    rows = read_table(mdb_path, table)
    if not rows:
        return

    # Secondary lookup in case ROUTE_ID in FARE table differs from ROUTE table
    by_code: dict[tuple[str, str], list[dict]] = {}
    for entry in routes.values():
        comp = str(entry.get("company", "")).strip().upper()
        code = str(entry.get("route", "")).strip().upper()
        if code:
            by_code.setdefault((comp, code), []).append(entry)
            by_code.setdefault(("", code), []).append(entry)

    raw_by_target: dict[int, list[dict]] = {}

    for row in rows:
        route_id = (row.get("ROUTE_ID") or row.get("Route_ID") or row.get("route_id") or "").strip()
        on_seq = parse_int(
            row.get("ON_SEQ")
            or row.get("on_seq")
            or row.get("STOP_SEQ")
            or row.get("Stop_Seq")
            or row.get("SEQ")
        )
        fare = parse_fare(
            row.get("PRICE")
            or row.get("price")
            or row.get("FARE")
            or row.get("Fare")
            or row.get("SECTION_FARE")
        )
        if on_seq is None or fare is None:
            continue

        targets: list[dict] = []
        if route_id in routes:
            targets = [routes[route_id]]
        else:
            code = (row.get("ROUTE_NO") or row.get("Route_No") or row.get("route_code") or "").strip().upper()
            comp = (row.get("COMPANY_CODE") or row.get("Region") or "").strip().upper()
            targets = by_code.get((comp, code)) or by_code.get(("", code)) or []

        for target in targets:
            raw_by_target.setdefault(id(target), []).append({"stopSeq": on_seq, "fare": fare})

    for entry in routes.values():
        existing = list(entry.get("sections") or [])
        added = raw_by_target.get(id(entry), [])
        merged = existing + added
        if not merged:
            continue

        # Deduplicate by stopSeq keeping lowest fare, then compress into bands
        by_seq: dict[int, float] = {}
        for item in merged:
            seq = item["stopSeq"]
            fare = item["fare"]
            if seq not in by_seq or fare < by_seq[seq]:
                by_seq[seq] = fare

        bands = compress_sections([{"stopSeq": k, "fare": by_seq[k]} for k in sorted(by_seq)])
        entry["sections"] = bands

        if entry.get("fullFare") is None and by_seq:
            entry["fullFare"] = max(by_seq.values())


def attach_sections(routes: dict, mdb_path: Path) -> None:
    tables = list_tables(mdb_path)
    sec_tbl = pick_table(tables, ("fare",)) or pick_table(tables, ("section",)) or pick_table(tables, ("sec",)) or (tables[0] if tables else None)
    if sec_tbl:
        append_sections_from_table(routes, mdb_path, sec_tbl)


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

    compact = os.environ.get("COMPACT_JSON", "1").strip() == "1"
    if compact:
        serialized = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    else:
        serialized = json.dumps(payload, ensure_ascii=False, indent=2)

    OUT_FARES.write_text(serialized, encoding="utf-8")

    bus_secs = sum(1 for r in payload["bus"].values() if r.get("sections"))
    gmb_secs = sum(1 for r in payload["gmb"].values() if r.get("sections"))
    print(
        f"Wrote {OUT_FARES} "
        f"(bus={len(payload['bus'])}, bus_with_sections={bus_secs}, "
        f"gmb={len(payload['gmb'])}, gmb_with_sections={gmb_secs})",
        flush=True,
    )


if __name__ == "__main__":
    main()
