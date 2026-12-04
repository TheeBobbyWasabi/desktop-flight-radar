"""Builds a lightweight basemap (major roads, towns, airports) from OpenStreetMap via Overpass."""
import json, math

MIRRORS = ["https://overpass-api.de/api/interpreter",
           "https://overpass.kumi.systems/api/interpreter",
           "https://overpass.private.coffee/api/interpreter",
           "https://maps.mail.ru/osm/tools/overpass/api/interpreter"]


def tiles_for(lat, lon, radius_nm):
    """1x1 degree tiles (south-west corner ints) covering the radar's bounding box."""
    dlat = radius_nm / 60
    dlon = radius_nm / (60 * math.cos(math.radians(lat)))
    return [(la, lo) for la in range(math.floor(lat - dlat), math.floor(lat + dlat) + 1)
            for lo in range(math.floor(lon - dlon), math.floor(lon + dlon) + 1)]


def tile_query(la, lo):
    bb = f"{la},{lo},{la + 1},{lo + 1}"
    return (f'[out:json][timeout:90];(way["highway"~"^(motorway|trunk|primary)$"]({bb}););out geom qt;'
            f'node["place"~"^(city|town)$"]({bb});out qt;'
            f'nwr["aeroway"="aerodrome"]["iata"]({bb});out center qt;')


def merge(parts):
    """Combine tiles, dropping roads/places/airports that appear in more than one tile."""
    roads, places, airports, seen = [], [], [], set()
    for m in parts:
        for r in m["roads"]:
            k = ("r", r.get("id")) if r.get("id") else ("r", tuple(r["p"][0]), tuple(r["p"][-1]))
            if k not in seen:
                seen.add(k)
                roads.append(r)
        for p in m["places"]:
            k = ("p", p["n"], round(p["lat"], 3))
            if k not in seen:
                seen.add(k)
                places.append(p)
        for a in m["airports"]:
            if ("a", a["iata"]) not in seen:
                seen.add(("a", a["iata"]))
                airports.append(a)
    places.sort(key=lambda p: (p["t"] != "city", -p["pop"]))
    return {"roads": roads, "places": places, "airports": airports}


def query(lat, lon, radius_nm):
    dlat = radius_nm / 60
    dlon = radius_nm / (60 * math.cos(math.radians(lat)))
    bb = f"{lat - dlat:.4f},{lon - dlon:.4f},{lat + dlat:.4f},{lon + dlon:.4f}"
    return (f'[out:json][timeout:240];(way["highway"~"^(motorway|trunk|primary)$"]({bb}););out geom qt;'
            f'node["place"~"^(city|town)$"]({bb});out qt;'
            f'nwr["aeroway"="aerodrome"]["iata"]({bb});out center qt;')


def _simplify(pts, tol):
    """Douglas-Peucker on local planar coords (nm)."""
    if len(pts) < 3:
        return pts
    keep = [False] * len(pts)
    keep[0] = keep[-1] = True
    stack = [(0, len(pts) - 1)]
    while stack:
        a, b = stack.pop()
        ax, ay = pts[a][2], pts[a][3]
        bx, by = pts[b][2], pts[b][3]
        dx, dy = bx - ax, by - ay
        L = math.hypot(dx, dy) or 1e-9
        best, bi = -1, -1
        for i in range(a + 1, b):
            d = abs(dy * (pts[i][2] - ax) - dx * (pts[i][3] - ay)) / L
            if d > best:
                best, bi = d, i
        if best > tol:
            keep[bi] = True
            stack += [(a, bi), (bi, b)]
    return [p for p, k in zip(pts, keep) if k]


def build(raw, lat0, tol_nm=0.08):
    k = math.cos(math.radians(lat0))
    roads, places, airports = [], [], []
    for e in raw.get("elements", []):
        tags = e.get("tags", {})
        if e["type"] == "way" and "highway" in tags and e.get("geometry"):
            pts = [(g["lat"], g["lon"], g["lon"] * 60 * k, g["lat"] * 60) for g in e["geometry"]]
            pts = _simplify(pts, tol_nm)
            cls = 1 if tags["highway"] in ("motorway", "trunk") else 2
            roads.append({"id": e["id"], "c": cls, "p": [[round(p[0], 4), round(p[1], 4)] for p in pts]})
        elif "place" in tags and tags.get("name"):
            try:
                pop = int(str(tags.get("population", "0")).replace(",", "").split(";")[0] or 0)
            except ValueError:
                pop = 0
            places.append({"n": tags["name"], "t": tags["place"], "pop": pop, "lat": e["lat"], "lon": e["lon"]})
        elif tags.get("aeroway") == "aerodrome":
            c = e if "lat" in e else e.get("center")
            if c:
                airports.append({"iata": tags["iata"], "n": tags.get("name", ""), "lat": c["lat"], "lon": c["lon"]})
    places.sort(key=lambda p: (p["t"] != "city", -p["pop"]))
    return {"roads": roads, "places": places, "airports": airports}
