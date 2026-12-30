import csv
import io
import json
import urllib.request
import zipfile
from collections import defaultdict
from datetime import datetime, timedelta, timezone

GTFS_URL = "https://static.data.gov.hk/td/pt-headway-tc/gtfs.zip"
KMB_ROUTE_API = "https://data.etabus.gov.hk/v1/transport/kmb/route/"
CTB_ROUTE_API = "https://rt.data.gov.hk/v2/transport/citybus/route/CTB"

TIMETABLES_OUTPUT = "timetables.json"
OUTBOUND_OUTPUT = "timetables_outbound.json"
INBOUND_OUTPUT = "timetables_inbound.json"
FARES_OUTPUT = "fares.json"

# Add any stubborn route keys (e.g. "kmb-1A", "ctb-790") if a route still shows swapped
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
    """Return api_dests[(provider, code)] = {'O': dest_tc, 'I': dest_tc} when reachable."""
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

    api_dests = fetch_api_dests()

    route_meta = {}
    for r in routes:
        provider = detect_provider(r.get("agency_id", ""), agencies.get(r.get("agency_id", ""), ""))
        code = str(r.get("route_short_name", "")).strip().upper()
        if provider in ("kmb", "ctb") and code:
            route_meta[r["route_id"]] = (provider, code)

    # --- 1. Build timetables (separated by O = outbound, I = inbound) ---
    stop_times = read_csv_from_zip(zf, "stop_times.txt")
    trip_stops = defaultdict(list)
    route_trip_ids = {t["trip_id"] for t in trips if t.get("route_id", "") in route_meta}

    for st in stop_times:
        tid = st.get("trip_id", "")
        if tid in route_trip_ids:
            seq = int(st.get("stop_sequence") or 0)
            trip_stops[tid].append((seq, st.get("stop_id", "")))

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
    route_stop_seq = defaultdict(dict)  # route_key -> {stop_id: min_seq}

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

            direct_score = sum(
                (api_o in lbl or lbl in api_o) for lbl in o_labels
            ) + sum(
                (api_i in lbl or lbl in api_i) for lbl in i_labels
            )
            swapped_score = sum(
                (api_i in lbl or lbl in api_i) for lbl in o_labels
            ) + sum(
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
    print(f"Routes with both O & I: {both_count} / {len(output_routes)}")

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

    # --- 2. Build fares.json (ordered & monotonically non-increasing along route) ---
    price_by_id = {}
    for fa in fare_attrs:
        fid = fa.get("fare_id", "")
        try:
            price = round(float(fa.get("price", 0)), 1)
            price_by_id[fid] = price
        except Exception:
            continue

    # Collect min price per origin_id (ignoring multi-fare/promo duplicates)
    fare_by_origin = defaultdict(dict)  # route_key -> {origin_id: min_price}
    full_fare_by_route = {}
    for fr in fare_rules:
        rid = fr.get("route_id", "")
        fid = fr.get("fare_id", "")
        if rid not in route_meta or fid not in price_by_id:
            continue
        provider, code = route_meta[rid]
        route_key = f"{provider}-{code}"
        price = price_by_id[fid]
        origin_id = (fr.get("origin_id") or "").strip()

        if not origin_id:
            if route_key not in full_fare_by_route or price > full_fare_by_route[route_key]:
                full_fare_by_route[route_key] = price
            continue

        prev = fare_by_origin[route_key].get(origin_id)
        if prev is None or price < prev:
            fare_by_origin[route_key][origin_id] = price

    output_fares = {}
    all_fare_keys = sorted(set(fare_by_origin.keys()) | set(full_fare_by_route.keys()))
    for key in all_fare_keys:
        seq_map = route_stop_seq.get(key, {})
        origin_prices = fare_by_origin.get(key, {})

        # Sort origins by stop_sequence along the route (unknown stops at end)
        ordered_origins = sorted(
            origin_prices.items(),
            key=lambda kv: (seq_map.get(kv[0], 10**9), stops_map.get(kv[0], kv[0])),
        )

        # Enforce non-increasing sectional fares from start to end of route
        running_max = full_fare_by_route.get(key)
        if running_max is None and ordered_origins:
            running_max = max(p for _, p in ordered_origins)

        sections = []
        capped_prices = []
        for origin_id, raw_price in ordered_origins:
            price = raw_price if running_max is None else min(raw_price, running_max)
            running_max = price
            capped_prices.append(price)
            sections.append({
                "stop_id": origin_id,
                "from": stops_map.get(origin_id, origin_id),
                "price": price,
            })

        full_fare = full_fare_by_route.get(key)
        if full_fare is None and capped_prices:
            full_fare = max(capped_prices)

        output_fares[key] = {"full": full_fare, "sections": sections}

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
