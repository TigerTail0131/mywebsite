import csv
import io
import json
import urllib.request
import zipfile
from collections import defaultdict
from datetime import datetime, timezone, timedelta

GTFS_URL = "https://static.data.gov.hk/td/pt-headway-tc/gtfs.zip"
TIMETABLES_OUTPUT = "timetables.json"
FARES_OUTPUT = "fares.json"

def detect_provider(agency_id: str, agency_name: str = "") -> str:
    s = f"{agency_id} {agency_name}".upper()
    if "CTB" in s or "NWFB" in s or "CITYBUS" in s or "城巴" in s:
        return "ctb"
    if "KMB" in s or "LWB" in s or "九巴" in s or "龍運" in s:
        return "kmb"
    if "GMB" in s or "小巴" in s:
        return "gmb"
    return ""

def read_csv_from_zip(zf: zipfile.ZipFile, filename: str):
    if filename not in zf.namelist():
        return []
    with zf.open(filename) as f:
        text = io.TextIOWrapper(f, encoding="utf-8-sig", newline="")
        return list(csv.DictReader(text))

def format_day_label(cal_row: dict) -> str:
    if not cal_row:
        return "每日"
    days = [int(cal_row.get(d, 0) or 0) for d in
            ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]]
    if days == [1, 1, 1, 1, 1, 1, 1]:
        return "每日"
    if days == [1, 1, 1, 1, 1, 0, 0]:
        return "星期一至五"
    if days == [1, 1, 1, 1, 1, 1, 0]:
        return "星期一至六"
    if days == [0, 0, 0, 0, 0, 1, 0]:
        return "星期六"
    if days == [0, 0, 0, 0, 0, 0, 1]:
        return "星期日及公眾假期"
    names = ["一", "二", "三", "四", "五", "六", "日"]
    active = [f"星期{names[i]}" for i, v in enumerate(days) if v == 1]
    return "、".join(active) if active else "特定日子"

def fmt_hhmm(t: str) -> str:
    parts = (t or "").split(":")
    if len(parts) < 2:
        return t
    hh = int(parts[0]) % 24
    mm = int(parts[1])
    return f"{hh:02d}:{mm:02d}"

def fmt_freq(headway_secs: str) -> str:
    try:
        secs = int(float(headway_secs))
        mins = max(1, round(secs / 60))
        return f"每 {mins} 分鐘"
    except Exception:
        return "按班次"

def main():
    print("Downloading official GTFS zip from DATA.GOV.HK...")
    req = urllib.request.Request(GTFS_URL, headers={"User-Agent": "HKBusApp/1.0"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        data = resp.read()

    zf = zipfile.ZipFile(io.BytesIO(data))
    agencies = {r["agency_id"]: r.get("agency_name", "") for r in read_csv_from_zip(zf, "agency.txt")}
    routes = read_csv_from_zip(zf, "routes.txt")
    trips = read_csv_from_zip(zf, "trips.txt")
    calendars = {r["service_id"]: r for r in read_csv_from_zip(zf, "calendar.txt")}
    frequencies = read_csv_from_zip(zf, "frequencies.txt")
    stops_map = {r["stop_id"]: r.get("stop_name", r["stop_id"]) for r in read_csv_from_zip(zf, "stops.txt")}
    fare_attrs = read_csv_from_zip(zf, "fare_attributes.txt")
    fare_rules = read_csv_from_zip(zf, "fare_rules.txt")

    route_meta = {}
    for r in routes:
        provider = detect_provider(r.get("agency_id", ""), agencies.get(r.get("agency_id", ""), ""))
        code = str(r.get("route_short_name", "")).strip().upper()
        if provider in ("kmb", "ctb") and code:
            route_meta[r["route_id"]] = (provider, code)

    # --- 1. Build timetables.json (separated by O / I direction) ---
    trip_meta = {}
    for t in trips:
        rid = t.get("route_id", "")
        if rid in route_meta:
            p, code = route_meta[rid]
            dir_id = str(t.get("direction_id", "0")).strip()
            bound = "I" if dir_id == "1" else "O"
            headsign = str(t.get("trip_headsign", "")).strip()
            trip_meta[t["trip_id"]] = (p, code, t.get("service_id", ""), bound, headsign)

    # grouped[route_key][bound][day_label] = set((start, end, freq))
    grouped = defaultdict(lambda: defaultdict(lambda: defaultdict(set)))
    dest_map = defaultdict(dict)

    for fq in frequencies:
        tid = fq.get("trip_id", "")
        if tid not in trip_meta:
            continue
        provider, code, service_id, bound, headsign = trip_meta[tid]
        route_key = f"{provider}-{code}"
        day_label = format_day_label(calendars.get(service_id))
        start = fmt_hhmm(fq.get("start_time", ""))
        end = fmt_hhmm(fq.get("end_time", ""))
        freq = fmt_freq(fq.get("headway_secs", ""))
        if start and end:
            grouped[route_key][bound][day_label].add((start, end, freq))
            if headsign and bound not in dest_map[route_key]:
                dest_map[route_key][bound] = headsign

    day_order = ["星期一至五", "星期一至六", "星期六", "星期日及公眾假期", "每日"]
    output_routes = {}
    for key, bounds_map in sorted(grouped.items()):
        directions = {}
        for bound in ("O", "I"):
            days_map = bounds_map.get(bound)
            if not days_map:
                continue
            groups = []
            sorted_days = sorted(
                days_map.keys(),
                key=lambda d: day_order.index(d) if d in day_order else 99,
            )
            for day_label in sorted_days:
                bands = sorted(days_map[day_label], key=lambda x: x[0])
                groups.append({
                    "days": day_label,
                    "bands": [{"time": f"{s} - {e}", "freq": f} for s, e, f in bands],
                })
            directions[bound] = {
                "dest": dest_map[key].get(bound, ""),
                "groups": groups,
            }
        if directions:
            if "O" in directions and "I" not in directions:
                directions["I"] = {
                    "dest": dest_map[key].get("I", ""),
                    "groups": directions["O"]["groups"],
                }
            elif "I" in directions and "O" not in directions:
                directions["O"] = {
                    "dest": dest_map[key].get("O", ""),
                    "groups": directions["I"]["groups"],
                }
            output_routes[key] = {"directions": directions}

    hkt = timezone(timedelta(hours=8))
    today_str = datetime.now(hkt).strftime("%Y-%m-%d")

    with open(TIMETABLES_OUTPUT, "w", encoding="utf-8") as f:
        json.dump({
            "updated": today_str,
            "source": "DATA.GOV.HK 運輸署公共交通服務班次資料",
            "routes": output_routes,
        }, f, ensure_ascii=False, separators=(",", ":"))
    print(f"Saved {len(output_routes)} routes to {TIMETABLES_OUTPUT}")

    # --- 2. Build fares.json ---
    price_by_id = {}
    for fa in fare_attrs:
        fid = fa.get("fare_id", "")
        try:
            price = round(float(fa.get("price", 0)), 1)
            price_by_id[fid] = price
        except Exception:
            continue

    fare_sections = defaultdict(set)
    for fr in fare_rules:
        rid = fr.get("route_id", "")
        fid = fr.get("fare_id", "")
        if rid not in route_meta or fid not in price_by_id:
            continue
        provider, code = route_meta[rid]
        origin_id = fr.get("origin_id", "")
        origin_name = stops_map.get(origin_id, origin_id) if origin_id else "全程"
        price = price_by_id[fid]
        fare_sections[f"{provider}-{code}"].add((origin_name, price))

    output_fares = {}
    for key, items in sorted(fare_sections.items()):
        sorted_items = sorted(items, key=lambda x: (-x[1], x[0]))
        full_fare = sorted_items[0][1] if sorted_items else None
        sections = [{"from": name, "price": price} for name, price in sorted_items]
        output_fares[key] = {"full": full_fare, "sections": sections}

    with open(FARES_OUTPUT, "w", encoding="utf-8") as f:
        json.dump({
            "updated": today_str,
            "source": "DATA.GOV.HK 運輸署官方收費資料",
            "routes": output_fares,
        }, f, ensure_ascii=False, separators=(",", ":"))
    print(f"Saved {len(output_fares)} routes to {FARES_OUTPUT}")

if __name__ == "__main__":
    main()
