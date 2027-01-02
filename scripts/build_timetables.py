import csv
import io
import json
import os
import urllib.request
import zipfile
from collections import defaultdict
from datetime import datetime, timedelta, timezone

GTFS_URL = "https://static.data.gov.hk/td/pt-headway-tc/gtfs.zip"
KMB_ROUTE_API = "https://data.etabus.gov.hk/v1/transport/kmb/route/"
CTB_ROUTE_API = "https://rt.data.gov.hk/v2/transport/citybus/route/CTB"

DATA_DIR = "data"
TIMETABLES_OUTPUT = os.path.join(DATA_DIR, "timetables.json")
OUTBOUND_OUTPUT = os.path.join(DATA_DIR, "timetables_outbound.json")
INBOUND_OUTPUT = os.path.join(DATA_DIR, "timetables_inbound.json")
FARES_OUTPUT = os.path.join(DATA_DIR, "fares.json")

FORCE_FLIP_ROUTES = set()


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
    days = [
        int(cal_row.get(d, 0) or 0)
        for d in ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
    ]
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


def parse_hhmm_mins(t: str):
    parts = (t or "").strip().split(":")
    if len(parts) < 2:
        return None
    try:
        hh = int(parts[0])
        mm = int(parts[1])
        return hh * 60 + mm
    except Exception:
        return None


def fmt_hhmm(t: str) -> str:
    mins = parse_hhmm_mins(t)
    if mins is None:
        return (t or "").strip()
    hh = (mins // 60) % 24
    mm = mins % 60
    return f"{hh:02d}:{mm:02d}"


def fmt_freq(headway_secs: str) -> str:
    try:
        secs = int(float(headway_secs))
        mins = max(1, round(secs / 60))
        return f"每 {mins} 分鐘"
    except Exception:
        return "按班次"


def norm_place(s: str) -> str:
    return "".join(ch for ch in (s or "").strip() if ch not in "（）() ")


def fetch_json_optional(url: str, timeout: int = 20):
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "HKBusApp/1.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        print(f"Optional fetch skipped ({url}): {e}")
        return None


def fetch_api_dests():
    api_dests = defaultdict(dict)

    kmb_json = fetch_json_optional(KMB_ROUTE_API)
    for r in (kmb_json or {}).get("data", []):
        code = str(r.get("route", "")).strip().upper()
        bound = str(r.get("bound", "")).strip().upper()
        dest = str(r.get("dest_tc", "")).strip()
        if code and bound in ("O", "I") and dest:
            api_dests[("kmb", code)].setdefault(bound, dest)

    ctb_json = fetch_json_optional(CTB_ROUTE_API)
    for r in (ctb_json or {}).get("data", []):
        code = str(r.get("route", "")).strip().upper()
        orig = str(r.get("orig_tc", "")).strip()
        dest = str(r.get("dest_tc", "")).strip()
        if code:
            if dest:
                api_dests[("ctb", code)].setdefault("O", dest)
            if orig:
                api_dests[("ctb", code)].setdefault("I", orig)

    return api_dests


def build_fixed_departure_bands(dep_times_sorted):
    if not dep_times_sorted:
        return []
    if len(dep_times_sorted) <= 6:
        return [{"time": ", ".join(dep_times_sorted), "freq": "固定班次"}]

    bands = []
    cluster = [dep_times_sorted[0]]
    prev_mins = parse_hhmm_mins(dep_times_sorted[0]) or 0

    for t in dep_times_sorted[1:]:
        cur_mins = parse_hhmm_mins(t)
        if cur_mins is not None and (cur_mins - prev_mins) <= 75:
            cluster.append(t)
            prev_mins = cur_mins
        else:
            bands.append(cluster)
            cluster = [t]
            prev_mins = cur_mins if cur_mins is not None else prev_mins
    bands.append(cluster)

    out = []
    for cl in bands:
        if len(cl) == 1:
            out.append({"time": cl[0], "freq": "固定班次"})
        elif len(cl) <= 4:
            out.append({"time": ", ".join(cl), "freq": "固定班次"})
        else:
            out.append({
                "time": f"{cl[0]} - {cl[-1]}",
                "freq": f"固定班次 ({len(cl)} 班: {', '.join(cl)})",
            })
    return out


def main():
    os.makedirs(DATA_DIR, exist_ok=True)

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

    stops_rows = read_csv_from_zip(zf, "stops.txt")
    stops_map = {r["stop_id"]: r.get("stop_name", r["stop_id"]) for r in stops_rows}
    stops_coords = {}
    for r in stops_rows:
        try:
            stops_coords[r["stop_id"]] = (float(r["stop_lat"]), float(r["stop_lon"]))
        except Exception:
            continue

    fare_attrs = read_csv_from_zip(zf, "fare_attributes.txt")
    fare_rules = read_csv_from_zip(zf, "fare_rules.txt")

    api_dests = fetch_api_dests()

    route_meta = {}
    for r in routes:
        provider = detect_provider(r.get("agency_id", ""), agencies.get(r.get("agency_id", ""), ""))
        code = str(r.get("route_short_name", "")).strip().upper()
        rid = r.get("route_id", "")
        if provider in ("kmb", "ctb") and code and rid:
            route_meta[rid] = (provider, code)

    # --- 1. Build timetables (separated by O = outbound, I = inbound) ---
    stop_times = read_csv_from_zip(zf, "stop_times.txt")
    trip_stops = defaultdict(list)
    trip_first_dep = {}
    route_trip_ids = {t["trip_id"] for t in trips if t.get("route_id", "") in route_meta}

    for st in stop_times:
        tid = st.get("trip_id", "")
        if tid not in route_trip_ids:
            continue
        seq = int(st.get("stop_sequence") or 0)
        sid = st.get("stop_id", "")
        trip_stops[tid].append((seq, sid))
        dep_raw = (st.get("departure_time") or st.get("arrival_time") or "").strip()
        if dep_raw and (tid not in trip_first_dep or seq < trip_first_dep[tid][0]):
            trip_first_dep[tid] = (seq, dep_raw)

    trip_endpoints = {}
    for tid, seq_stops in trip_stops.items():
        seq_stops.sort(key=lambda x: x[0])
        if len(seq_stops) >= 2:
            trip_endpoints[tid] = (seq_stops[0][1], seq_stops[-1][1])

    trips_by_route = defaultdict(list)
    for t in trips:
        rid = t.get("route_id", "")
        if rid not in route_meta:
            continue
        p, code = route_meta[rid]
        trips_by_route[(p, code)].append(t)

    trip_meta = {}
    trip_endpoint_map = {}
    route_stop_seq = defaultdict(dict)
    route_dir_stop_seq = defaultdict(lambda: defaultdict(dict))
    route_dir_stop_order = defaultdict(lambda: defaultdict(list))

    for (p, code), r_trips in trips_by_route.items():
        route_key = f"{p}-{code}"
        ep_counts = defaultdict(int)
        ep_dir_votes = defaultdict(lambda: {"0": 0, "1": 0})
        ep_headsigns = defaultdict(set)

        for t in r_trips:
            ep = trip_endpoints.get(t["trip_id"])
            d = str(t.get("direction_id", "")).strip()
            hs = str(t.get("trip_headsign", "")).strip()
            if ep:
                ep_counts[ep] += 1
                if d in ("0", "1"):
                    ep_dir_votes[ep][d] += 1
                dest_cand = hs or stops_map.get(ep[1], "")
                if dest_cand:
                    ep_headsigns[ep].add(dest_cand)

            for seq, sid in trip_stops.get(t["trip_id"], []):
                if sid not in route_stop_seq[route_key] or seq < route_stop_seq[route_key][sid]:
                    route_stop_seq[route_key][sid] = seq

        ranked_eps = [ep for ep, _ in sorted(ep_counts.items(), key=lambda x: -x[1])]
        o_ep = ranked_eps[0] if ranked_eps else None
        i_ep = None
        if o_ep:
            rev = (o_ep[1], o_ep[0])
            if rev in ep_counts:
                i_ep = rev
            else:
                for ep in ranked_eps[1:]:
                    if ep[0] != o_ep[0] and ep[1] != o_ep[1]:
                        i_ep = ep
                        break

        def pair_bound(ep, fallback):
            votes = ep_dir_votes.get(ep)
            if votes and votes["0"] != votes["1"]:
                return "O" if votes["0"] > votes["1"] else "I"
            return fallback

        o_bound = pair_bound(o_ep, "O") if o_ep else "O"
        i_bound = "I" if o_bound == "O" else "O"

        api_pair = api_dests.get((p, code), {})
        if o_ep and i_ep and api_pair.get("O") and api_pair.get("I"):
            api_o = norm_place(api_pair["O"])
            api_i = norm_place(api_pair["I"])
            o_labels = [norm_place(x) for x in ep_headsigns.get(o_ep, ())]
            i_labels = [norm_place(x) for x in ep_headsigns.get(i_ep, ())]

            direct_score = sum((api_o in lbl or lbl in api_o) for lbl in o_labels) + sum(
                (api_i in lbl or lbl in api_i) for lbl in i_labels
            )
            swapped_score = sum((api_i in lbl or lbl in api_i) for lbl in o_labels) + sum(
                (api_o in lbl or lbl in api_o) for lbl in i_labels
            )
            if swapped_score > direct_score:
                o_bound, i_bound = i_bound, o_bound

        force_flip = route_key in FORCE_FLIP_ROUTES

        for t in r_trips:
            tid = t["trip_id"]
            ep = trip_endpoints.get(tid)
            hs = str(t.get("trip_headsign", "")).strip()
            raw_dir = str(t.get("direction_id", "")).strip()

            if i_ep and ep == i_ep:
                bound = i_bound
            elif o_ep and ep == o_ep:
                bound = o_bound
            elif raw_dir == "1":
                bound = "I"
            elif raw_dir == "0":
                bound = "O"
            else:
                bound = o_bound

            if force_flip:
                bound = "I" if bound == "O" else "O"

            trip_meta[tid] = (p, code, t.get("service_id", ""), bound, hs)
            trip_endpoint_map[tid] = ep

            ordered_sids = [sid for _, sid in sorted(trip_stops.get(tid, []), key=lambda x: x[0])]
            if len(ordered_sids) > len(route_dir_stop_order[route_key][bound]):
                route_dir_stop_order[route_key][bound] = ordered_sids

            for seq, sid in trip_stops.get(tid, []):
                prev = route_dir_stop_seq[route_key][bound].get(sid)
                if prev is None or seq < prev:
                    route_dir_stop_seq[route_key][bound][sid] = seq

    grouped = defaultdict(lambda: defaultdict(lambda: defaultdict(set)))
    fixed_deps = defaultdict(lambda: defaultdict(lambda: defaultdict(set)))
    dest_map = defaultdict(dict)
    trips_with_freq = set()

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
            trips_with_freq.add(tid)
            grouped[route_key][bound][day_label].add((start, end, freq))
            if bound not in dest_map[route_key]:
                ep = trip_endpoint_map.get(tid)
                ep_dest = stops_map.get(ep[1], "") if ep else ""
                api_dest = api_dests.get((provider, code), {}).get(bound, "")
                dest_label = api_dest or headsign or ep_dest
                if dest_label:
                    dest_map[route_key][bound] = dest_label

    for tid, (provider, code, service_id, bound, headsign) in trip_meta.items():
        if tid in trips_with_freq:
            continue
        dep_entry = trip_first_dep.get(tid)
        if not dep_entry:
            continue
        dep_hhmm = fmt_hhmm(dep_entry[1])
        if not dep_hhmm:
            continue
        route_key = f"{provider}-{code}"
        day_label = format_day_label(calendars.get(service_id))
        fixed_deps[route_key][bound][day_label].add(dep_hhmm)
        if bound not in dest_map[route_key]:
            ep = trip_endpoint_map.get(tid)
            ep_dest = stops_map.get(ep[1], "") if ep else ""
            api_dest = api_dests.get((provider, code), {}).get(bound, "")
            dest_label = api_dest or headsign or ep_dest
            if dest_label:
                dest_map[route_key][bound] = dest_label

    day_order = ["星期一至五", "星期一至六", "星期六", "星期日及公眾假期", "每日"]
    output_routes = {}
    outbound_routes = {}
    inbound_routes = {}

    all_route_keys = sorted(set(grouped.keys()) | set(fixed_deps.keys()))
    fallback_added = 0

    for key in all_route_keys:
        directions = {}
        for bound in ("O", "I"):
            days_map = grouped.get(key, {}).get(bound)
            groups = []

            if days_map:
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
            else:
                dep_days_map = fixed_deps.get(key, {}).get(bound)
                if not dep_days_map:
                    continue
                sorted_days = sorted(
                    dep_days_map.keys(),
                    key=lambda d: day_order.index(d) if d in day_order else 99,
                )
                for day_label in sorted_days:
                    deps_sorted = sorted(dep_days_map[day_label], key=lambda t: parse_hhmm_mins(t) or 0)
                    bands = build_fixed_departure_bands(deps_sorted)
                    if bands:
                        groups.append({"days": day_label, "bands": bands})
                if groups:
                    fallback_added += 1

            if not groups:
                continue

            direction_obj = {
                "dest": dest_map[key].get(bound, ""),
                "groups": groups,
            }
            directions[bound] = direction_obj

            if bound == "O":
                outbound_routes[key] = direction_obj
            else:
                inbound_routes[key] = direction_obj

        if directions:
            output_routes[key] = {"directions": directions}

    both_count = sum(1 for k in output_routes if k in outbound_routes and k in inbound_routes)
    print(f"Routes with both O & I: {both_count} / {len(output_routes)} (stop_times fallback dirs: {fallback_added})")

    hkt = timezone(timedelta(hours=8))
    today_str = datetime.now(hkt).strftime("%Y-%m-%d")

    def write_json(path: str, routes_payload: dict, label: str):
        with open(path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "updated": today_str,
                    "source": f"DATA.GOV.HK 運輸署公共交通服務班次資料 ({label})",
                    "routes": routes_payload,
                },
                f,
                ensure_ascii=False,
                separators=(",", ":"),
            )

    write_json(TIMETABLES_OUTPUT, output_routes, "雙向")
    write_json(OUTBOUND_OUTPUT, outbound_routes, "去程 O")
    write_json(INBOUND_OUTPUT, inbound_routes, "回程 I")
    print(
        f"Saved {len(output_routes)} routes to {TIMETABLES_OUTPUT} "
        f"(O: {len(outbound_routes)}, I: {len(inbound_routes)})"
    )

    # --- 2. Build fares.json ---
    # Keep positive walk-up fares (price > 0) separate from zero-fare transfer rules (price == 0)
    # so free interchange stops (like 城門隧道轉車站) never zero out downstream walk-up stops.
    price_by_id = {}
    free_fare_ids = set()
    for fa in fare_attrs:
        fid = fa.get("fare_id", "")
        try:
            price = round(float(fa.get("price", 0)), 1)
            if price > 0:
                price_by_id[fid] = price
            elif price == 0:
                free_fare_ids.add(fid)
        except Exception:
            continue

    fare_by_origin = defaultdict(dict)
    fare_by_origin_dir = defaultdict(lambda: defaultdict(dict))
    free_origins_by_route = defaultdict(set)
    free_origins_by_route_dir = defaultdict(lambda: defaultdict(set))
    fare_pairs_by_route = defaultdict(dict)
    fare_pairs_by_route_dir = defaultdict(lambda: defaultdict(dict))
    max_fare_by_route = {}

    for fr in fare_rules:
        rid = fr.get("route_id", "")
        fid = fr.get("fare_id", "")
        if rid not in route_meta:
            continue
        is_free = fid in free_fare_ids
        if fid not in price_by_id and not is_free:
            continue

        provider, code = route_meta[rid]
        route_key = f"{provider}-{code}"
        origin_id = (fr.get("origin_id") or "").strip()
        dest_id = (fr.get("destination_id") or "").strip()
        raw_dir = str(fr.get("direction_id") or "").strip()
        bound_hint = "O" if raw_dir == "0" else ("I" if raw_dir == "1" else "")

        if is_free:
            if origin_id:
                free_origins_by_route[route_key].add(origin_id)
                if bound_hint:
                    free_origins_by_route_dir[route_key][bound_hint].add(origin_id)
            continue

        price = price_by_id[fid]
        if route_key not in max_fare_by_route or price > max_fare_by_route[route_key]:
            max_fare_by_route[route_key] = price

        if origin_id:
            prev = fare_by_origin[route_key].get(origin_id)
            if prev is None or price > prev:
                fare_by_origin[route_key][origin_id] = price

            if bound_hint:
                prev_dir = fare_by_origin_dir[route_key][bound_hint].get(origin_id)
                if prev_dir is None or price > prev_dir:
                    fare_by_origin_dir[route_key][bound_hint][origin_id] = price

            if dest_id:
                pair_key = (origin_id, dest_id)
                prev_pair = fare_pairs_by_route[route_key].get(pair_key)
                if prev_pair is None or price < prev_pair:
                    fare_pairs_by_route[route_key][pair_key] = price
                if bound_hint:
                    prev_dir_pair = fare_pairs_by_route_dir[route_key][bound_hint].get(pair_key)
                    if prev_dir_pair is None or price < prev_dir_pair:
                        fare_pairs_by_route_dir[route_key][bound_hint][pair_key] = price

    def build_section_item(origin_id: str, price: float, bound: str = "", is_transfer: bool = False):
        coord = stops_coords.get(origin_id)
        item = {
            "stop_id": origin_id,
            "from": stops_map.get(origin_id, origin_id),
            "price": price,
        }
        if bound:
            item["bound"] = bound
        if is_transfer:
            item["transfer"] = True
        if coord:
            item["lat"] = round(coord[0], 5)
            item["lng"] = round(coord[1], 5)
        return item

    def build_short_hauls(route_key: str, bound: str = ""):
        seq_map = route_dir_stop_seq.get(route_key, {}).get(bound, {}) if bound else route_stop_seq.get(route_key, {})
        ordered_sids = route_dir_stop_order.get(route_key, {}).get(bound, []) if bound else []
        terminus_id = ordered_sids[-1] if ordered_sids else ""
        full_fare = max_fare_by_route.get(route_key)

        dir_pairs = fare_pairs_by_route_dir.get(route_key, {}).get(bound, {}) if bound else {}
        has_explicit_dir = bool(dir_pairs)
        pairs_source = dir_pairs if has_explicit_dir else fare_pairs_by_route.get(route_key, {})

        items = []
        seen_dest_price = set()
        for (oid, did), price in pairs_source.items():
            if price <= 0:
                continue
            terminus_price = fare_by_origin.get(route_key, {}).get(oid)
            if terminus_price is None or price >= terminus_price:
                continue
            if full_fare is not None and abs(price - full_fare) < 0.05:
                continue
            if bound and seq_map:
                if oid not in seq_map or did not in seq_map:
                    continue
                if seq_map[oid] >= seq_map[did]:
                    continue
                if not has_explicit_dir and len(ordered_sids) >= 3 and oid not in ordered_sids[:2]:
                    continue
                if terminus_id and did == terminus_id:
                    continue
                if len(ordered_sids) >= 6 and did in ordered_sids[-2:]:
                    continue
            sig = (stops_map.get(did, did), price)
            if sig in seen_dest_price:
                continue
            seen_dest_price.add(sig)
            items.append({
                "from": stops_map.get(oid, oid),
                "to": stops_map.get(did, did),
                "from_id": oid,
                "to_id": did,
                "price": price,
                "seq": seq_map.get(oid, 10**9),
            })
        items.sort(key=lambda x: (x["seq"], x["price"], x["from"], x["to"]))
        for it in items:
            it.pop("seq", None)
        return items

    output_fares = {}
    all_fare_keys = sorted(set(fare_by_origin.keys()) | set(max_fare_by_route.keys()))
    for key in all_fare_keys:
        seq_map = route_stop_seq.get(key, {})
        origin_prices = fare_by_origin.get(key, {})

        ordered_origins = sorted(
            origin_prices.items(),
            key=lambda kv: (seq_map.get(kv[0], 10**9), stops_map.get(kv[0], kv[0])),
        )
        sections = [build_section_item(oid, price) for oid, price in ordered_origins]
        all_short_hauls = build_short_hauls(key)

        directions_fare = {}
        for bound in ("O", "I"):
            d_seq_map = route_dir_stop_seq.get(key, {}).get(bound, {})
            if not d_seq_map:
                continue
            dir_origins = dict(origin_prices)
            dir_origins.update(fare_by_origin_dir.get(key, {}).get(bound, {}))

            d_items = [
                (oid, dir_origins[oid], d_seq_map[oid])
                for oid in dir_origins
                if oid in d_seq_map
            ]
            if not d_items:
                continue
            d_items.sort(key=lambda x: (x[2], stops_map.get(x[0], x[0])))
            d_obj = {
                "sections": [build_section_item(oid, price, bound) for oid, price, _ in d_items]
            }

            # Free interchange stops for this direction (only if not already a positive walk-up origin)
            free_oids = set(free_origins_by_route_dir.get(key, {}).get(bound, set()))
            if not free_oids:
                free_oids = set(free_origins_by_route.get(key, set()))
            transfer_items = [
                (oid, d_seq_map[oid])
                for oid in free_oids
                if oid in d_seq_map and oid not in dir_origins
            ]
            if transfer_items:
                transfer_items.sort(key=lambda x: (x[1], stops_map.get(x[0], x[0])))
                d_obj["transfers"] = [build_section_item(oid, 0.0, bound, is_transfer=True) for oid, _ in transfer_items]

            d_short = build_short_hauls(key, bound)
            if d_short:
                d_obj["short_hauls"] = d_short
            directions_fare[bound] = d_obj

        entry = {"full": max_fare_by_route.get(key), "sections": sections}
        if all_short_hauls:
            entry["short_hauls"] = all_short_hauls
        if directions_fare:
            entry["directions"] = directions_fare
        output_fares[key] = entry

    with open(FARES_OUTPUT, "w", encoding="utf-8") as f:
        json.dump(
            {
                "updated": today_str,
                "source": "DATA.GOV.HK 運輸署官方收費資料",
                "routes": output_fares,
            },
            f,
            ensure_ascii=False,
            separators=(",", ":"),
        )
    print(f"Saved {len(output_fares)} routes to {FARES_OUTPUT}")


if __name__ == "__main__":
    main()
