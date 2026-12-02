"""
Lot width (frontage), depth and area by neighbourhood and housing type, with assessed value and municipal tax
per lot, per metre of frontage and per hectare. Writes data/frontage.json for the "Lots & frontage" tab.

Run after build_data.py (permit cache, neighbourhoods) and build_parcels.py (municipal tax rates):

    .venv/bin/python pipeline/build_frontage.py [--only "Blatchford Area,Keswick"]

Method (see README "Lot frontage"):
- Lot outlines: City of Edmonton map server, "Title Lots" layer, requested in metres (UTM 12N). Curb lines from
  the same server are used only as a quality check. Raw pages are cached under cache/gis/ for 30 days.
- Each lot is placed in a neighbourhood by its centre point. Width = short side of the smallest rectangle that
  fits around the lot, depth = long side. Lots that fill less than 80% of that rectangle (pie, flag and curved
  lots) are counted as irregular and left out of the width figures.
- Housing type, in order: row-housing zones (BRH, GRH, SRH, RVRH); a new single, semi or row permit at the lot's
  address (latest permit wins); neighbouring lots of a semi or row permit (lots sharing a side longer than 10 m,
  up to the permit's units - 1). Lots with no type are counted only under "all residential lots".
- Value and tax: finished homes only (year built present, residential class), matched to the roll on plan,
  block and lot. Tax = assessed value x the residential municipal rate (education tax excluded). Ratios are
  totals over totals.
- Only neighbourhood and city aggregates are written. Lot outlines and per-lot rows are never published.
If the map server can't be reached, the previous data/frontage.json is kept and the script exits non-zero.
"""
import argparse
import collections
import datetime as dt
import glob
import gzip
import json
import math
import os
import re
import statistics
import sys
import time

import requests
from pyproj import Transformer
from shapely.geometry import LineString, Point, Polygon, shape
from shapely.ops import transform
from shapely.strtree import STRtree

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
OUT = os.path.join(DATA, "frontage.json")
API_CACHE = os.path.join(ROOT, "cache", "api")
GIS_CACHE = os.path.join(ROOT, "cache", "gis")
GIS = "https://gis.edmonton.ca/site1/rest/services/Overlay_Public/Common_Layers/MapServer/"
LAYERS = {"lots": (287, "OBJECTID,BESTADDRESS,SHORT_LEGAL_LABEL"), "curbs": (79, "OBJECTID")}
SODA = "https://data.edmonton.ca/resource/"
HEADERS = {"User-Agent": "Mozilla/5.0 (Edmonton Growth Monitor data refresh)"}
GIS_MAX_AGE_DAYS = 30
ENABLED = True                       # set False to hide the tab without deleting the data

ROW_ZONES = {"BRH", "GRH", "SRH", "RVRH"}   # Zoning Bylaw 20001 special-area row housing zones
TYPES = ("row", "semi", "single")
BANDS_M = [6, 7, 8, 10]
NARROW_SINGLE_M = 7.2
IRREGULAR = 0.80                     # lot area / rectangle area below this = irregular
MAX_LOT_M2 = 10000                   # larger than 1 ha: not a house lot
LEGACY_M2 = 20000                    # no registered plan and larger than 2 ha (as build_parcels.py)
WHOLE_MIN_M = 10.5                  # a row or semi lot this wide with no matching neighbours holds the whole building
PERMITS_FROM = 2009                  # first year of building permit data
PLAN_YEAR_FROM = 1975                # plan numbers start with the registration year (YYNNNNN) from about then
INFILL_GAP = 15                      # years after the neighbourhood's median lot year that make a lot "infill"
TIME_FROM = 1950                     # first year shown in the over-time series
MIN_N_TIME = 30                      # lots needed for a year (or period) in the over-time series
MIN_N = 20                           # fewer lots of a type than this: no statistic
CAMPUS = {"UNIVERSITY OF ALBERTA"}
CURB_D, CURB_END, CURB_ANG = 12, 15, math.radians(20)


# ---------------------------------------------------------------- fetching

def gis_layer(name):
    """All features of a map-server layer, paged by OBJECTID, cached as gzip pages for GIS_MAX_AGE_DAYS."""
    layer, fields = LAYERS[name]
    folder = os.path.join(GIS_CACHE, name)
    manifest = os.path.join(folder, "manifest.json")
    if os.path.exists(manifest):
        m = json.load(open(manifest))
        if time.time() - m["fetched"] < GIS_MAX_AGE_DAYS * 86400:
            feats = []
            for p in sorted(glob.glob(os.path.join(folder, "page_*.json.gz"))):
                feats += json.load(gzip.open(p, "rt"))
            if len(feats) == m["count"]:
                print(f"  {name}: {len(feats)} features from cache ({m['date']})")
                return feats
    tmp = folder + ".partial"
    os.makedirs(tmp, exist_ok=True)
    for p in glob.glob(os.path.join(tmp, "*")):
        os.remove(p)
    feats, last, page = [], 0, 0
    while True:
        params = {"where": f"OBJECTID > {last}", "orderByFields": "OBJECTID", "resultRecordCount": 1000,
                  "outFields": fields, "outSR": 26912, "geometryPrecision": 2, "f": "json"}
        for attempt in range(5):
            try:
                r = requests.get(GIS + f"{layer}/query", params=params, headers=HEADERS, timeout=120)
                r.raise_for_status()
                js = r.json()
                if "error" in js:
                    raise RuntimeError(js["error"])
                break
            except Exception:
                if attempt == 4:
                    raise
                time.sleep(5 * (attempt + 1))
        batch = js.get("features", [])
        if not batch:
            break
        json.dump(batch, gzip.open(os.path.join(tmp, f"page_{page:04d}.json.gz"), "wt"))
        feats += batch
        last = batch[-1]["attributes"]["OBJECTID"]
        page += 1
        if page % 50 == 0:
            print(f"  {name}: {len(feats)} features")
        if len(batch) < 1000:
            break
        time.sleep(0.2)
    if os.path.exists(folder):
        for p in glob.glob(os.path.join(folder, "*")):
            os.remove(p)
        os.rmdir(folder)
    os.rename(tmp, folder)
    json.dump({"fetched": time.time(), "date": dt.date.today().isoformat(), "count": len(feats)}, open(manifest, "w"))
    print(f"  {name}: {len(feats)} features downloaded")
    return feats


def soda_all(ds, select, cache_key, max_age_h=20):
    path = os.path.join(API_CACHE, cache_key + ".json")
    if os.path.exists(path) and time.time() - os.path.getmtime(path) < max_age_h * 3600:
        return json.load(open(path))
    rows, offset = [], 0
    while True:
        for attempt in range(4):
            try:
                r = requests.get(SODA + ds + ".json", params={"$select": select, "$limit": 50000, "$offset": offset,
                                                              "$order": "account_number"}, timeout=300)
                r.raise_for_status()
                break
            except Exception:
                if attempt == 3:
                    raise
                time.sleep(5 * (attempt + 1))
        chunk = r.json()
        rows += chunk
        if len(chunk) < 50000:
            break
        offset += 50000
    os.makedirs(API_CACHE, exist_ok=True)
    json.dump(rows, open(path, "w"))
    print(f"  {cache_key}: {len(rows)} rows")
    return rows


# ---------------------------------------------------------------- helpers

LEGAL_T = re.compile(r"Plan\s+(\w+)\s+Blk\s+(\w+)\s+Lot\s+(\w+)$")
LEGAL_P = re.compile(r"Plan:\s*(\w+)\s+Block:\s*(\w+)\s+Lot:\s*(\w+)\s*$")


def legal_key(s, rx):
    m = rx.search(s or "")
    return m and (m.group(1), m.group(2).lstrip("0"), m.group(3).lstrip("0"))


def permit_type(b):
    b = (b or "").lower()
    return "single" if "single detached" in b else "semi" if "semi-detached" in b else "row" if "row house" in b else None


def num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def pct(vals, q):
    v = sorted(vals)
    if not v:
        return None
    k = (len(v) - 1) * q
    lo, hi = math.floor(k), math.ceil(k)
    return v[lo] + (v[hi] - v[lo]) * (k - lo)


def r1(x):
    return None if x is None else round(x, 1)


# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", help="comma-separated neighbourhood names (test run; writes to cache/, not data/)")
    args = ap.parse_args()

    growth = json.load(open(os.path.join(DATA, "growth.json")))
    nbs = {n["id"]: n for n in growth["neighbourhoods"]}
    parcels = json.load(open(os.path.join(DATA, "parcels.json")))
    rate = parcels["municipal_rates"]["Residential"] / 1000
    roll_year = parcels["roll_year"]
    only = None
    if args.only:
        want = {s.strip().upper() for s in args.only.split(",")}
        only = {i for i, n in nbs.items() if n["key"] in want or n["name"].upper() in want}
        print("Test run for", sorted(nbs[i]["name"] for i in only))

    try:
        print("Lot outlines")
        lots_raw = gis_layer("lots")
        print("Curb lines")
        try:
            curbs_raw = gis_layer("curbs")
        except Exception as e:
            print(f"  curb lines unavailable ({e}); skipping the curb check", file=sys.stderr)
            curbs_raw = []
        print("Property information and assessments")
        info = soda_all("dkk9-cj3x", "account_number, legal_description, zoning, lot_size, year_built", "frontage_propinfo")
        cur = soda_all("q7d6-ambg", "account_number, assessed_value, mill_class_1", "frontage_assess")
    except Exception as e:
        print(f"Frontage fetch failed ({e}); keeping the existing {OUT}", file=sys.stderr)
        sys.exit(1)

    # neighbourhood polygons in metres
    to_m = Transformer.from_crs(4326, 26912, always_xy=True).transform
    gj = json.load(open(os.path.join(DATA, "neighbourhoods.geojson")))
    polys = [transform(to_m, shape(f["geometry"])).buffer(0) for f in gj["features"]]
    pids = [str(f["properties"]["id"]) for f in gj["features"]]
    ntree = STRtree(polys)

    def locate(pt):
        for i in ntree.query(pt):
            if polys[i].contains(pt):
                return pids[i]
        return None

    # roll, by plan/block/lot (skip ambiguous keys)
    by_key = collections.defaultdict(list)
    for r in info:
        k = legal_key(r.get("legal_description"), LEGAL_P)
        if k:
            by_key[k].append(r)
    assess = {r["account_number"]: r for r in cur}

    # permits: latest new single/semi/row permit per address
    ptype = {}
    bp = json.load(open(os.path.join(API_CACHE, "bp_units_v2.json")))
    for r in sorted(bp, key=lambda r: r.get("issue_date") or ""):
        t = permit_type(r.get("building_type"))
        if t and "new" in (r.get("work_type") or "").lower() and (num(r.get("units_added")) or 0) > 0:
            ptype[(r.get("address") or "").upper().strip()] = (t, int(num(r.get("units_added")) or 1))

    # ---- lots: geometry, neighbourhood, roll match
    L = []
    for f in lots_raw:
        rings = (f.get("geometry") or {}).get("rings")
        if not rings:
            continue
        a = f["attributes"]
        try:
            outer = max((Polygon(r) for r in rings if len(r) >= 4), key=lambda p: p.area)
        except ValueError:
            continue
        if not outer.is_valid:
            outer = outer.buffer(0)
            if outer.geom_type != "Polygon":
                continue
        nid = locate(outer.representative_point())
        if nid is None or (only and nid not in only):
            continue
        label = a.get("SHORT_LEGAL_LABEL") or ""
        L.append({"nid": nid, "poly": outer, "ring": list(outer.exterior.coords),
                  "addr": (a.get("BESTADDRESS") or "").upper().strip(), "label": label, "condo": " Unit" in label})
    print(f"  {len(L)} lots placed in neighbourhoods")

    for d in L:
        rect = d["poly"].minimum_rotated_rectangle
        xs = list(rect.exterior.coords)
        s1, s2 = math.dist(xs[0], xs[1]), math.dist(xs[1], xs[2])
        d["area"] = d["poly"].area
        d["width"], d["depth"] = min(s1, s2), max(s1, s2)
        d["rect"] = d["area"] / rect.area if rect.area else 0
        k = legal_key(d["label"], LEGAL_T)
        ps = by_key.get(k, []) if k else []
        d["prop"] = ps[0] if len(ps) == 1 else None
        d["plan"] = k[0] if k else None

    # ---- housing type: zoning, permit address, neighbouring lots
    R = lambda p: (round(p[0], 1), round(p[1], 1))
    edges = collections.defaultdict(list)
    for i, d in enumerate(L):
        if d["condo"]:
            continue
        for p, q in zip(d["ring"], d["ring"][1:]):
            if math.dist(p, q) > 10:
                edges[frozenset((R(p), R(q)))].append(i)
    adj = collections.defaultdict(set)
    for ids in edges.values():
        for i in ids:
            adj[i].update(j for j in ids if j != i)

    for d in L:
        d["type"] = d["src"] = None
        if d["condo"] or d["area"] > MAX_LOT_M2:
            continue
        z = (d["prop"] or {}).get("zoning")
        if z in ROW_ZONES:
            d["type"], d["src"] = "row", "zoning"
        elif d["addr"] in ptype:
            d["type"], d["src"] = ptype[d["addr"]][0], "permit"
    def newer(d):
        """A neighbour can share a permit only if its building isn't older than the permit data."""
        yb = num((d["prop"] or {}).get("year_built"))
        return yb is None or yb >= PERMITS_FROM - 1

    for i, d in enumerate(L):
        if d["src"] != "permit" or d["type"] not in ("semi", "row"):
            continue
        need = (2 if d["type"] == "semi" else ptype[d["addr"]][1]) - 1
        if need > 0 and d["width"] >= WHOLE_MIN_M:
            d["whole"] = True        # the whole building is on this one title: nothing to spread
            continue
        start = need
        frontier, seen = [i], {i}
        while frontier and need > 0:
            nxt = []
            for x in frontier:
                for y in sorted(adj[x]):
                    if need > 0 and y not in seen and L[y]["type"] is None and not L[y]["condo"] and L[y]["area"] <= MAX_LOT_M2 \
                            and newer(L[y]):
                        L[y]["type"], L[y]["src"] = d["type"], "adjacent"
                        seen.add(y)
                        need -= 1
                        nxt.append(y)
            frontier = nxt
        # a multi-home permit whose neighbours weren't found, on a wide lot: the whole building sits on one title
        if start > 0 and need == start and d["width"] >= WHOLE_MIN_M:
            d["whole"] = True

    # ---- curb check for typed, regular lots
    segs = []
    for c in curbs_raw:
        for path in (c.get("geometry") or {}).get("paths", []):
            for p, q in zip(path, path[1:]):
                if math.dist(p, q) >= 0.5:
                    segs.append((tuple(p), tuple(q)))
    ctree = STRtree([LineString(s) for s in segs]) if segs else None
    cgeoms = ctree.geometries if ctree is not None else None

    def angle(p, q):
        return math.atan2(q[1] - p[1], q[0] - p[0]) % math.pi

    def street_edge(p, q):
        mid = Point((p[0] + q[0]) / 2, (p[1] + q[1]) / 2)
        e = angle(p, q)
        for j in ctree.query(mid.buffer(CURB_D)):
            ca, cb = segs[j]
            da = abs(e - angle(ca, cb))
            da = min(da, math.pi - da)
            g = cgeoms[j]
            if da <= CURB_ANG and g.distance(mid) <= CURB_D and g.distance(Point(p)) <= CURB_END and g.distance(Point(q)) <= CURB_END:
                return True
        return False

    for d in L:
        d["curb"] = None
        if ctree is not None and d["type"] and d["rect"] >= 0.95:
            d["curb"] = sum(math.dist(p, q) for p, q in zip(d["ring"], d["ring"][1:]) if street_edge(p, q)) or None

    # ---- when each lot was created: subdivision plan year where the plan number carries it, else year built
    this_year = int(roll_year)
    for d in L:
        d["year"] = d["ysrc"] = None
        pl = d["plan"] or ""
        if re.fullmatch(r"\d{7}", pl):
            yy = int(pl[:2])
            y = 2000 + yy if yy <= this_year % 100 else 1900 + yy
            if y >= PLAN_YEAR_FROM:
                d["year"], d["ysrc"] = y, "plan"
        if d["year"] is None:
            yb = num((d["prop"] or {}).get("year_built"))
            if yb and 1880 <= yb < PLAN_YEAR_FROM:
                d["year"], d["ysrc"] = int(yb), "built"
            elif yb and pl and not re.fullmatch(r"\d{7}", pl):
                d["ysrc"] = "rebuilt"    # a newer house on a lot from an older plan: the lot's own date is unknown
    gaps = collections.defaultdict(list)
    for d in L:
        yb = num((d["prop"] or {}).get("year_built"))
        if d["ysrc"] == "plan" and yb:
            gaps[d["year"] // 10 * 10].append(yb - d["year"])
    print("  years from plan registration to house built, median by plan decade:",
          {k: statistics.median(v) for k, v in sorted(gaps.items())})

    # ---- aggregate
    def res_lot(d):
        p = d["prop"]
        if d["condo"] or d["area"] > MAX_LOT_M2 or not p:
            return False
        if not d["plan"] and d["area"] > LEGACY_M2:
            return False
        a = assess.get(p["account_number"])
        return bool(a and a.get("mill_class_1") == "RESIDENTIAL")

    def stats(group, typed=True):
        reg = [d for d in group if d["rect"] >= IRREGULAR]
        if len(reg) < MIN_N:
            return None
        W, D, A = [d["width"] for d in reg], [d["depth"] for d in reg], [d["area"] for d in reg]
        bands = [0] * (len(BANDS_M) + 1)
        for w in W:
            bands[sum(1 for b in BANDS_M if w >= b)] += 1
        s = {"n": len(reg), "irregular": len(group) - len(reg),
             "width_med": r1(pct(W, .5)), "width_p10": r1(pct(W, .1)), "width_p90": r1(pct(W, .9)),
             "depth_med": r1(pct(D, .5)), "depth_p10": r1(pct(D, .1)), "depth_p90": r1(pct(D, .9)),
             "area_med": round(pct(A, .5)), "area_p10": round(pct(A, .1)), "area_p90": round(pct(A, .9)),
             "lots_per_ha": round(len(reg) / sum(A) * 1e4, 1), "width_bands": bands}
        Y = [d["year"] for d in reg if d["year"]]
        s["year_med"] = round(pct(Y, .5)) if len(Y) >= MIN_N else None
        fin = []
        for d in reg:
            p = d["prop"]
            a = assess.get(p["account_number"]) if p else None
            if a and p.get("year_built") and a.get("mill_class_1") == "RESIDENTIAL" and num(a.get("assessed_value")):
                fin.append((num(a["assessed_value"]), d))
        if len(fin) >= MIN_N:
            tx = sum(v for v, _ in fin) * rate
            s["fiscal"] = {"n": len(fin), "value_med": round(statistics.median(v for v, _ in fin)),
                           "tax_med": round(statistics.median(v for v, _ in fin) * rate),
                           "tax_per_m": round(tx / sum(d["width"] for _, d in fin)),
                           "tax_per_ha": round(tx / sum(d["area"] for _, d in fin) * 1e4),
                           "lots_per_ha": round(len(fin) / sum(d["area"] for _, d in fin) * 1e4, 1)}
        else:
            s["fiscal"] = None
        return s

    def summarise(group):
        res = [d for d in group if res_lot(d)]
        rec = {"lots": len(group), "res_lots": len(res), "typed": sum(1 for d in group if d["type"]),
               "irregular": sum(1 for d in res if d["rect"] < IRREGULAR),
               "whole_building": sum(1 for d in group if d.get("whole")),
               "type_sources": dict(collections.Counter(d["src"] for d in group if d["src"])),
               "all_res": stats(res)}
        for t in TYPES:
            st_ = stats([d for d in group if d["type"] == t and not d.get("whole")])
            if st_ and t == "single":
                W = [d["width"] for d in group if d["type"] == "single" and d["rect"] >= IRREGULAR]
                st_["narrowest_m"] = r1(min(W))
                st_["under_7_2m"] = sum(1 for w in W if w < NARROW_SINGLE_M)
            rec[t] = st_
        per = collections.defaultdict(list)
        for d in res:
            if d["year"] and d["rect"] >= IRREGULAR:
                per[d["year"] // 5 * 5].append(d)
        rec["by_period"] = {str(k): [len(v), r1(pct([d["width"] for d in v], .5)), round(pct([d["area"] for d in v], .5))]
                            for k, v in sorted(per.items()) if len(v) >= 10}
        chk = [d for d in group if d["curb"]]
        rec["curb_check"] = {"found": len(chk), "within_0_5m": sum(1 for d in chk if abs(d["curb"] - d["width"]) <= 0.5)}
        return rec

    by_n = collections.defaultdict(list)
    for d in L:
        by_n[d["nid"]].append(d)
    out_n = {}
    for nid, group in sorted(by_n.items()):
        if nbs.get(nid, {}).get("key") in CAMPUS:
            continue
        out_n[nid] = summarise(group)

    # ---- over time, citywide
    city_res = [d for d in L if nbs.get(d["nid"], {}).get("key") not in CAMPUS and res_lot(d) and d["rect"] >= IRREGULAR and d["year"]]
    # infill: a lot created at least INFILL_GAP years after most of its neighbourhood's lots
    nb_med = {nid: (r["all_res"] or {}).get("year_med") for nid, r in out_n.items()}
    for d in city_res:
        m = nb_med.get(d["nid"])
        d["infill"] = bool(m and d["year"] - m >= INFILL_GAP)
    grp = {"all": city_res, "new": [d for d in city_res if not d["infill"]], "infill": [d for d in city_res if d["infill"]]}

    def band_counts(v):
        b = [0] * (len(BANDS_M) + 1)
        for d in v:
            b[sum(1 for x in BANDS_M if d["width"] >= x)] += 1
        return b

    def by_year(v, y0):
        yrs = collections.defaultdict(list)
        for d in v:
            if d["year"] >= y0:
                yrs[d["year"]].append(d)
        return {str(y): ds for y, ds in sorted(yrs.items()) if len(ds) >= MIN_N_TIME}

    over = {"year_source": dict(collections.Counter(d["ysrc"] for d in L if res_lot(d) and d["rect"] >= IRREGULAR)), "plan_year_from": PLAN_YEAR_FROM,
            "infill_gap": INFILL_GAP,
            "min_n": MIN_N_TIME, "by_year": {}, "by_type": {}, "bands": {}, "by_decade": {}}
    for g, v in grp.items():
        over["by_year"][g] = {y: [len(ds), r1(pct([d["width"] for d in ds], .1)), r1(pct([d["width"] for d in ds], .5)),
                                  r1(pct([d["width"] for d in ds], .9)), r1(pct([d["depth"] for d in ds], .5)),
                                  round(pct([d["area"] for d in ds], .5))] for y, ds in by_year(v, TIME_FROM).items()}
    for t in TYPES:
        v = [d for d in city_res if d["type"] == t and not d.get("whole")]
        yrs = by_year(v, PERMITS_FROM)
        over["by_type"][t] = {y: [len(ds), r1(pct([d["width"] for d in ds], .5)), round(pct([d["area"] for d in ds], .5))] for y, ds in yrs.items()}
        over["bands"][t] = {y: band_counts(ds) for y, ds in yrs.items()}
    over["bands"]["all_res"] = {y: band_counts(ds) for y, ds in by_year(city_res, PLAN_YEAR_FROM).items()}
    decs = collections.defaultdict(list)
    for d in city_res:
        decs[d["year"] // 10 * 10].append(d)
    for k, v in sorted(decs.items()):
        st_ = stats(v)
        if st_ and k >= 1900:
            over["by_decade"][str(k)] = {x: st_[x] for x in ("n", "width_med", "depth_med", "area_med", "lots_per_ha", "fiscal")}

    result = {
        "generated": dt.datetime.now().isoformat(timespec="minutes"),
        "enabled": ENABLED,
        "source_note": "Lot outlines: City of Edmonton map server (Title Lots); see README 'Lot frontage'",
        "lots_downloaded": json.load(open(os.path.join(GIS_CACHE, "lots", "manifest.json")))["date"],
        "roll_year": roll_year, "residential_rate": rate,
        "bands_m": BANDS_M, "whole_building_min_m": WHOLE_MIN_M, "narrow_single_m": NARROW_SINGLE_M, "irregular_below": IRREGULAR, "min_n": MIN_N,
        "row_zones": sorted(ROW_ZONES),
        "city": summarise([d for d in L if nbs.get(d["nid"], {}).get("key") not in CAMPUS]),
        "over_time": over,
        "neighbourhoods": out_n,
    }
    # internal per-lot table (cache/ is not published)
    import csv
    with open(os.path.join(ROOT, "cache", "frontage_lots.csv"), "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["nid", "address", "legal", "zoning", "type", "source", "whole", "width_m", "depth_m", "area_m2", "rect", "curb_m",
                    "units_on_permit", "year_built", "assessed_value", "class"])
        for d in L:
            p = d["prop"] or {}
            a = assess.get(p.get("account_number")) or {}
            w.writerow([d["nid"], d["addr"], d["label"], p.get("zoning"), d["type"], d["src"], int(bool(d.get("whole"))),
                        round(d["width"], 2), round(d["depth"], 2), round(d["area"], 1), round(d["rect"], 3),
                        round(d["curb"], 2) if d["curb"] else "", (ptype.get(d["addr"]) or (None, ""))[1] if d["src"] == "permit" else "",
                        p.get("year_built"), a.get("assessed_value"), a.get("mill_class_1")])
    path = os.path.join(ROOT, "cache", "frontage_test.json") if only else OUT
    with open(path, "w") as fh:
        json.dump(result, fh, separators=(",", ":"))
    print(f"Wrote {path}: {len(out_n)} neighbourhoods, {len(L)} lots, {os.path.getsize(path) // 1024} KB")
    if only:
        for nid in sorted(only):
            rec = out_n.get(nid)
            if not rec:
                continue
            print(f"\n{nbs[nid]['name']}: lots {rec['lots']}, residential {rec['res_lots']}, typed {rec['typed']} {rec['type_sources']}, curb {rec['curb_check']}")
            for t in TYPES + ("all_res",):
                s = rec[t]
                if s:
                    fz = s["fiscal"] or {}
                    print(f"  {t:7s} n={s['n']:5d} width {s['width_med']} ({s['width_p10']}-{s['width_p90']}) depth {s['depth_med']} "
                          f"area {s['area_med']} bands {s['width_bands']} | tax/ft {fz.get('tax_per_m', 0) / 3.28084:.0f} "
                          f"tax/acre {fz.get('tax_per_ha', 0) * 0.404686:,.0f}" + (f" narrowest {s.get('narrowest_m')} <7.2m {s.get('under_7_2m')}" if t == 'single' else ''))


if __name__ == "__main__":
    main()
