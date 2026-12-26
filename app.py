"""Flight radar backend: polls a public ADS-B feed and pushes snapshots to browsers over WebSocket."""
import asyncio, json, math, os, time, logging, uuid
from collections import deque
import httpx
import mapdata
import re
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

LAT = float(os.environ.get("RADAR_LAT", "40.7128"))
LON = float(os.environ.get("RADAR_LON", "-74.0060"))
RADIUS_NM = int(os.environ.get("RADAR_RADIUS_NM", "60"))
POLL_S = float(os.environ.get("RADAR_POLL_SECONDS", "3"))
NAME = os.environ.get("RADAR_NAME", "HOME")
LOCAL_URL = os.environ.get("RADAR_LOCAL_URL", "").strip()  # aircraft.json of your own ADS-B receiver (readsb, tar1090)
TRAIL_S = 180
STALE_S = 60
UA = {"User-Agent": "desktop-flight-radar/1.0"}



def sources():
    return [
        ("adsb.fi", f"https://opendata.adsb.fi/api/v2/lat/{LAT:.4f}/lon/{LON:.4f}/dist/{RADIUS_NM}", "aircraft"),
        ("adsb.lol", f"https://api.adsb.lol/v2/point/{LAT:.4f}/{LON:.4f}/{RADIUS_NM}", "ac"),  # backup only: 500 requests a day
    ]

FIELDS = ("hex", "flight", "r", "t", "desc", "alt_baro", "alt_geom", "gs", "track", "baro_rate",
          "squawk", "emergency", "category", "lat", "lon", "dbFlags", "ownOp", "nav_altitude_mcp")

log = logging.getLogger("radar")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
app = FastAPI()
app.add_middleware(GZipMiddleware, minimum_size=2000)
DATA = os.environ.get("RADAR_DATA", "/data")
MAP_PATH = os.path.join(DATA, "map.json")  # legacy single-location cache
MAP_DIR = os.path.join(DATA, "maps")
LOCATION_PATH = os.path.join(DATA, "location.json")
basemap = {"json": None, "key": None, "task": None, "progress": None}

# a location saved from the settings menu overrides the compose environment
try:
    with open(LOCATION_PATH) as _f:
        _loc = json.load(_f)
    LAT, LON, NAME = float(_loc["lat"]), float(_loc["lon"]), str(_loc.get("name") or NAME)
except (OSError, ValueError, KeyError):
    pass
state = {"aircraft": {}, "source": None, "updated": 0, "error": None}
trails: dict[str, deque] = {}
clients: set[WebSocket] = set()
route_cache: dict[str, tuple[float, dict | None]] = {}


def dist_bearing(lat, lon):
    p1, p2 = math.radians(LAT), math.radians(lat)
    dl = math.radians(lon - LON)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    d = 2 * 3440.065 * math.asin(math.sqrt(a))
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return d, (math.degrees(math.atan2(y, x)) + 360) % 360


PAGE_VER = str(int(os.path.getmtime("static/index.html")))  # pages reload themselves when this changes (new deploy)
NOCACHE = {"Cache-Control": "no-cache"}


def snapshot():
    return {"type": "snapshot", "ver": PAGE_VER, "now": time.time(), "updated": state["updated"], "source": state["source"],
            "error": state["error"], "home": {"lat": LAT, "lon": LON, "name": NAME}, "radius_nm": RADIUS_NM,
            "map_key": basemap["key"] if basemap["json"] else None, "map_progress": basemap["progress"],
            "aircraft": list(state["aircraft"].values()),
            "tracked": {q: {"ac": t["ac"], "lost_s": round(time.time() - t["seen"]) if t["seen"] else None, "searching": not t["seen"]}
                        for q, t in tracked.items()}}


# ---- tracking: wall displays can follow one plane anywhere (by callsign, registration or hex)
tracked: dict[str, dict] = {}  # query -> {"hex", "ac", "seen"}
track_trails: dict[str, deque] = {}
TRACK_TRAIL_S = 900


def track_queries():
    return sorted({(v.get("track") or "").strip().upper() for v in load_displays().values()
                   if isinstance(v, dict) and (v.get("track") or "").strip()})


# ticket flight number -> callsign prefixes. Regional flights broadcast the regional airline's callsign (AA5486 = JIA5486).
# SkyWest (SKW) and Republic (RPA) fly for several airlines, so the same number could be another airline's flight: left out.
AIRLINES = {"AA": "AAL JIA PDT ENY", "DL": "DAL EDV", "UA": "UAL GJS UCA", "AS": "ASA QXE", "WN": "SWA", "B6": "JBU", "NK": "NKS",
            "F9": "FFT", "G4": "AAY", "HA": "HAL", "SY": "SCX", "MX": "MXY", "XP": "VXP", "AC": "ACA JZA ROU", "WS": "WJA",
            "PD": "POE", "AM": "AMX", "Y4": "VOI", "CM": "CMP", "AV": "AVA", "LA": "LAN TAM", "BA": "BAW", "VS": "VIR", "EI": "EIN",
            "AF": "AFR", "KL": "KLM", "LH": "DLH", "LX": "SWR", "OS": "AUA", "SN": "BEL", "IB": "IBE", "TP": "TAP", "AZ": "ITY",
            "SK": "SAS", "AY": "FIN", "FI": "ICE", "LO": "LOT", "TK": "THY", "FR": "RYR", "U2": "EZY", "EK": "UAE", "QR": "QTR",
            "EY": "ETD", "SQ": "SIA", "CX": "CPA", "JL": "JAL", "NH": "ANA", "KE": "KAL", "OZ": "AAR", "BR": "EVA", "CI": "CAL",
            "QF": "QFA", "NZ": "ANZ", "AI": "AIC", "ET": "ETH", "5X": "UPS", "FX": "FDX"}


def ticket_callsigns(q):
    """AA5486 -> [AAL5486, JIA5486, PDT5486, ENY5486]; [] if it isn't a ticket-style flight number"""
    m = re.fullmatch(r"([A-Z0-9]{2})0*([1-9][0-9]{0,3})", q)
    return [p + m[2] for p in AIRLINES.get(m[1], "").split()] if m else []


def to_ac(a, now):
    ac = {k: a.get(k) for k in FIELDS if a.get(k) is not None}
    ac["hex"] = a["hex"]
    if "flight" in ac:
        ac["flight"] = ac["flight"].strip()
    ac["ts"] = now - float(a.get("seen_pos") or 0)
    ac["dist"], ac["bearing"] = dist_bearing(ac["lat"], ac["lon"])
    return ac


cooldown: dict[str, float] = {}  # source -> time until which we leave it alone (after HTTP 429)
last_call: dict[str, float] = {}
MIN_GAP = {"adsb.fi": 1.1}  # adsb.fi allows one request a second
track_turn = 0


def header_num(r, k):
    try:
        return float(r.headers.get(k, "").split(",")[0])
    except ValueError:
        return None


async def feed_get(client, name, url):
    """GET from a feed: keeps to its request spacing and backs off for as long as it asks after a 429"""
    wait = last_call.get(name, 0) + MIN_GAP.get(name, 0) - time.time()
    if wait > 0:
        await asyncio.sleep(wait)
    last_call[name] = time.time()
    r = await client.get(url, timeout=8)
    if r.status_code == 429:
        pause = header_num(r, "retry-after")
        if pause is None and header_num(r, "x-ratelimit-remaining") == 0:
            pause = header_num(r, "x-ratelimit-reset")  # daily allowance used up
        pause = max(5, min(86400, 10 if pause is None else pause))
        cooldown[name] = time.time() + pause
        log.warning("%s is rate-limiting us; leaving it alone for %d s", name, pause)
    r.raise_for_status()
    return r.json()


def found_tracked(t, ac, now):
    t["hex"], t["seen"] = ac["hex"], now
    tr = track_trails.setdefault(ac["hex"], deque())
    if not tr or tr[-1][0] < ac["ts"] - 1:
        tr.append((round(ac["ts"], 1), round(ac["lat"], 5), round(ac["lon"], 5)))
    while tr and tr[0][0] < now - TRACK_TRAIL_S:
        tr.popleft()
    t["ac"] = {**ac, "trail": list(tr)}


async def fetch_tracked(client):
    """followed planes: use the scope's own data when the plane is in range, otherwise look it up (one request per round)"""
    global track_turn
    qs = track_queries()
    for q in list(tracked):
        if q not in qs:
            tracked.pop(q)
    now, todo = time.time(), []
    for q in qs:
        t = tracked.setdefault(q, {"hex": None, "ac": None, "seen": 0})
        calls = ticket_callsigns(q) or [q]
        near = next((a for a in state["aircraft"].values() if a["ts"] > now - 20 and
                     (a["hex"] == t["hex"] if t["hex"] else a.get("flight", "").upper() in calls or q in (a["hex"].upper(), a.get("r", "").upper()))), None)
        if near:
            found_tracked(t, near, now)
        elif t["hex"]:
            todo.append((t, "hex", t["hex"]))
        else:
            if re.fullmatch(r"[0-9A-F]{6}", q):
                todo.append((t, "hex", q.lower()))
            todo += [(t, "callsign", c) for c in calls]
            if calls == [q]:
                todo.append((t, "reg", q))
    if not todo:
        return
    track_turn += 1
    t, kind, val = todo[track_turn % len(todo)]
    for name, base in (("adsb.fi", "https://opendata.adsb.fi/api/v2"), ("adsb.lol", "https://api.adsb.lol/v2")):
        if cooldown.get(name, 0) > time.time():
            continue
        path = "registration" if kind == "reg" and name == "adsb.fi" else kind
        try:
            j = await feed_get(client, name, f"{base}/{path}/{val}")
        except Exception as e:
            log.info("track %s %s on %s: %s", kind, val, name, e)
            continue
        acs = [a for a in (j.get("ac") or []) if a.get("lat") is not None and a.get("lon") is not None]
        if acs:
            now = time.time()
            found_tracked(t, to_ac(acs[0], now), now)
        return


async def fetch(client):
    last = None
    for name, url, key in sources():
        if cooldown.get(name, 0) > time.time():
            continue
        try:
            return name, (await feed_get(client, name, url)).get(key) or []
        except Exception as e:  # try next source
            last = f"{name}: {e}"
    raise RuntimeError(last or "all feeds are rate-limiting us; retrying shortly")


async def fetch_online(client):
    src, raw = await fetch(client)
    now = time.time()
    return src, [to_ac(a, now) for a in raw if a.get("lat") is not None and a.get("lon") is not None]


local_file = {"now": None, "at": 0}  # the receiver file's own clock, and when we last saw it change


async def fetch_local(client):
    """aircraft in range from your own receiver"""
    try:
        r = await client.get(LOCAL_URL, timeout=3)
        r.raise_for_status()
        j, now = r.json(), time.time()
        if j["now"] != local_file["now"]:
            local_file.update(now=j["now"], at=now)
        elif now - local_file["at"] > 30:
            raise RuntimeError("data has stopped updating")
        # ages count from when the file last changed, so a frozen file can't make old positions look new
        acs = [to_ac({"baro_rate": a.get("geom_rate"), **a}, local_file["at"]) for a in j["aircraft"]
               if a.get("lat") is not None and a.get("lon") is not None]
        return "receiver", [ac for ac in acs if ac["ts"] > now - STALE_S and ac["dist"] <= RADIUS_NM]
    except Exception as e:
        raise RuntimeError(f"receiver: {str(e) or type(e).__name__}")


def newest(a, b):
    """the record with the newer position, with identity details it lacks filled in from the other"""
    new, old = (b, a) if b["ts"] > a["ts"] else (a, b)
    return {**new, **{k: old[k] for k in ("flight", "r", "t", "desc", "ownOp", "dbFlags", "category", "squawk")
                      if old.get(k) and not new.get(k)}}


async def poller():
    n, noted = 0, ""
    async with httpx.AsyncClient(headers=UA) as client:
        while True:
            t0 = time.time()
            n += 1
            if n % 2 == 0 or any(not t["seen"] for t in tracked.values()) or (track_queries() and not tracked):
                try:
                    await fetch_tracked(client)
                except Exception as e:
                    log.info("tracking: %s", e)
            try:
                where = (LAT, LON)
                got = await asyncio.gather(fetch_online(client), *([fetch_local(client)] if LOCAL_URL else []), return_exceptions=True)
                if where != (LAT, LON):
                    continue  # location changed mid-fetch; drop the stale batch
                ok = [g for g in got if not isinstance(g, BaseException)]
                failed = "; ".join(str(g) for g in got if isinstance(g, BaseException))
                if not ok:
                    raise RuntimeError(failed)
                if failed != noted:
                    noted = failed
                    log.warning("one source down: %s", failed) if failed else log.info("all sources back")
                now = time.time()
                seen = {}
                for ac in (ac for _, acs in ok for ac in acs):
                    h = ac["hex"] = ac["hex"].lower()
                    seen[h] = newest(seen[h], ac) if h in seen else ac
                for h, ac in seen.items():
                    if LOCAL_URL and h in state["aircraft"]:  # sources take turns being ahead: never step back
                        ac = seen[h] = newest(state["aircraft"][h], ac)
                    tr = trails.setdefault(ac["hex"], deque())
                    if not tr or tr[-1][0] < ac["ts"] - 1:
                        tr.append((round(ac["ts"], 1), round(ac["lat"], 5), round(ac["lon"], 5)))
                    while tr and tr[0][0] < now - TRAIL_S:
                        tr.popleft()
                    ac["trail"] = list(tr)
                # keep briefly-missing aircraft for a bit so blips don't flicker
                for h, old in state["aircraft"].items():
                    if h not in seen and old["ts"] > now - STALE_S:
                        seen[h] = old
                for h in list(trails):
                    if h not in seen:
                        del trails[h]
                state.update(aircraft=seen, source=" + ".join(s for s, _ in ok), updated=now, error=None)
            except Exception as e:
                state["error"] = str(e)
                log.warning("fetch failed: %s", e)
            msg = snapshot()
            for ws in list(clients):
                try:
                    await ws.send_json(msg)
                except Exception:
                    clients.discard(ws)
            await asyncio.sleep(max(0.5, POLL_S - (time.time() - t0)))


def map_key():
    return f"{LAT:.4f},{LON:.4f},{RADIUS_NM}"


TILE_DIR = os.path.join(DATA, "tiles")


async def fetch_tile(client, la, lo):
    """One tile from Overpass. Mirrors are started staggered (15 s apart) and the first good answer wins."""
    q = mapdata.tile_query(la, lo)

    async def one(url, delay):
        await asyncio.sleep(delay)
        r = await client.post(url, data={"data": q})
        r.raise_for_status()
        raw = r.json()
        if "remark" in raw and not raw.get("elements"):
            raise RuntimeError(raw["remark"][:80])
        log.info("tile %s,%s from %s", la, lo, url)
        return mapdata.build(raw, la + 0.5)

    tasks = [asyncio.create_task(one(u, i * 15)) for i, u in enumerate(mapdata.MIRRORS)]
    err = None
    try:
        for fut in asyncio.as_completed(tasks):
            try:
                return await fut
            except Exception as e:
                err = e
    finally:
        for t in tasks:
            t.cancel()
    raise RuntimeError(f"all mirrors failed: {err}")


async def load_map():
    """Basemap (major roads, towns, airports) assembled from cached 1° tiles; missing tiles come from
    OpenStreetMap a few at a time and the map is republished as each one lands, so it fills in progressively."""
    key = map_key()
    basemap.update(json=None, key=None, progress=None)
    # a whole-area cache from before tiles existed still counts
    for p in (os.path.join(MAP_DIR, key.replace(",", "_") + ".json"), MAP_PATH):
        try:
            with open(p) as f:
                m = json.load(f)
            if m.get("key") == key:
                basemap.update(json=json.dumps(m, separators=(",", ":")), key=key, progress=None)
                log.info("basemap %s loaded from cache", key)
                return
        except (OSError, ValueError):
            pass
    need = mapdata.tiles_for(LAT, LON, RADIUS_NM)
    parts = {}
    for t in need:
        try:
            with open(os.path.join(TILE_DIR, f"{t[0]}_{t[1]}.json")) as f:
                parts[t] = json.load(f)
        except (OSError, ValueError):
            pass

    def publish():
        m = mapdata.merge([parts[t] for t in need if t in parts])
        done = len([t for t in need if t in parts])
        m["key"] = key if done == len(need) else f"{key}#{done}"
        basemap.update(json=json.dumps(m, separators=(",", ":")), key=m["key"],
                       progress=None if done == len(need) else [done, len(need)])

    if parts:
        publish()
    missing = [t for t in need if t not in parts]
    log.info("basemap %s: %d/%d tiles cached, fetching %d", key, len(parts), len(need), len(missing))
    sem = asyncio.Semaphore(2)
    os.makedirs(TILE_DIR, exist_ok=True)

    async with httpx.AsyncClient(headers=UA, timeout=120) as client:
        async def get(t):
            delay = 20
            while True:
                async with sem:
                    try:
                        tile = await fetch_tile(client, *t)
                        with open(os.path.join(TILE_DIR, f"{t[0]}_{t[1]}.json"), "w") as f:
                            json.dump(tile, f, separators=(",", ":"))
                        parts[t] = tile
                        publish()
                        return
                    except Exception as e:
                        log.warning("tile %s,%s failed: %s (retry in %ds)", t[0], t[1], e, delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 900)

        await asyncio.gather(*(get(t) for t in missing))
    log.info("basemap %s complete (%d tiles)", key, len(need))


def start_map_task():
    t = basemap.get("task")
    if t and not t.done():
        t.cancel()
    basemap["task"] = asyncio.create_task(load_map())


@app.on_event("startup")
async def start():
    asyncio.create_task(poller())
    asyncio.create_task(charge_loop())
    start_map_task()


async def broadcast():
    msg = snapshot()
    for ws in list(clients):
        try:
            await ws.send_json(msg)
        except Exception:
            clients.discard(ws)


@app.get("/api/location")
async def get_location():
    return {"lat": LAT, "lon": LON, "name": NAME, "radius_nm": RADIUS_NM,
            "map_ready": bool(basemap["json"]) and not basemap["progress"], "map_progress": basemap["progress"]}


@app.post("/api/location")
async def set_location(req: Request):
    global LAT, LON, NAME
    body = await req.json()
    try:
        lat, lon = float(body["lat"]), float(body["lon"])
    except (KeyError, TypeError, ValueError):
        return JSONResponse({"error": "lat and lon are required numbers"}, status_code=400)
    if not (-85 <= lat <= 85 and -180 <= lon <= 180):
        return JSONResponse({"error": "lat/lon out of range"}, status_code=400)
    name = re.sub(r"[^\w .,'()-]", "", str(body.get("name") or "HOME"))[:40].strip() or "HOME"
    LAT, LON, NAME = round(lat, 4), round(lon, 4), name
    os.makedirs(DATA, exist_ok=True)
    with open(LOCATION_PATH + ".tmp", "w") as f:
        json.dump({"lat": LAT, "lon": LON, "name": NAME}, f)
    os.replace(LOCATION_PATH + ".tmp", LOCATION_PATH)
    state["aircraft"].clear()
    trails.clear()
    state["updated"] = 0
    basemap.update(json=None, key=None)
    start_map_task()
    log.info("location set to %s (%s, %s)", NAME, LAT, LON)
    await broadcast()
    return await get_location()


@app.get("/api/geocode")
async def geocode(q: str):
    """Place search via OpenStreetMap Nominatim (server-side so browsers/terminals don't each hit it)."""
    q = q.strip()[:120]
    if len(q) < 2:
        return JSONResponse([])
    try:
        async with httpx.AsyncClient(headers=UA, timeout=10) as c:
            r = await c.get("https://nominatim.openstreetmap.org/search",
                            params={"q": q, "format": "jsonv2", "limit": 6, "addressdetails": 1})
            r.raise_for_status()
            out = []
            for p in r.json():
                a = p.get("address", {})
                short = a.get("city") or a.get("town") or a.get("village") or a.get("hamlet") or p.get("name") or q
                out.append({"name": short, "display": p.get("display_name", ""), "lat": float(p["lat"]), "lon": float(p["lon"])})
            return JSONResponse(out)
    except Exception as e:
        log.info("geocode %r failed: %s", q, e)
        return JSONResponse({"error": "place search failed"}, status_code=502)


@app.get("/api/map")
async def get_map():
    if not basemap["json"]:
        return JSONResponse({"error": "basemap not ready"}, status_code=503)
    # clients request ?k=<map key>, so each location's map gets its own cache entry
    return Response(basemap["json"], media_type="application/json", headers={"Cache-Control": "no-cache"})


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    await ws.accept()
    clients.add(ws)
    try:
        await ws.send_json(snapshot())
        while True:
            txt = await ws.receive_text()
            if txt.startswith("{"):  # wall pages say hello so they show as online while connected
                try:
                    m = json.loads(txt)
                except ValueError:
                    continue
                if m.get("type") == "hello" and isinstance(m.get("display"), str):
                    name = display_name(m["display"])
                    ws_display[ws] = name
                    display_seen[name] = time.time()
                    await push_display(name)
                elif m.get("type") == "battery" and isinstance(m.get("display"), str):
                    lv, ch = m.get("level"), m.get("charging")
                    if isinstance(lv, (int, float)) and not isinstance(lv, bool) and 0 <= lv <= 100 and isinstance(ch, bool):
                        name = display_name(m["display"])
                        battery[name] = {"level": round(lv), "charging": ch, "ts": time.time()}
                        await charge_check(name)
                        await push_display(name)
    except WebSocketDisconnect:
        pass
    finally:
        clients.discard(ws)
        name = ws_display.pop(ws, None)
        if name:
            display_seen[name] = time.time()
            await push_display(name)


@app.get("/api/aircraft")
async def aircraft():
    return snapshot()


def plausible(rt, lat, lon):
    """Is the aircraft roughly on the great circle between origin and destination? (route DBs go stale)"""
    o, d = rt["origin"], rt["destination"]
    if None in (o.get("lat"), o.get("lon"), d.get("lat"), d.get("lon")):
        return None
    R = 3440.065
    p1, l1, p2, l2, p3, l3 = map(math.radians, (o["lat"], o["lon"], d["lat"], d["lon"], lat, lon))

    def ang(pa, la, pb, lb):
        return 2 * math.asin(math.sqrt(math.sin((pb - pa) / 2) ** 2 + math.cos(pa) * math.cos(pb) * math.sin((lb - la) / 2) ** 2))

    def brg(pa, la, pb, lb):
        return math.atan2(math.sin(lb - la) * math.cos(pb), math.cos(pa) * math.sin(pb) - math.sin(pa) * math.cos(pb) * math.cos(lb - la))

    d12, d13 = ang(p1, l1, p2, l2), ang(p1, l1, p3, l3)
    rel = brg(p1, l1, p3, l3) - brg(p1, l1, p2, l2)
    if math.cos(rel) < 0 and d13 * R > 60:  # aircraft is behind the origin, not between the airports
        return False
    xt = math.asin(max(-1, min(1, math.sin(d13) * math.sin(rel))))
    at = math.acos(max(-1, min(1, math.cos(d13) / max(1e-9, math.cos(xt)))))
    total, xt_nm, at_nm = d12 * R, abs(xt) * R, at * R
    if d13 * R < 60 or ang(p2, l2, p3, l3) * R < 60:  # near either airport
        return True
    return xt_nm < max(80, 0.2 * total) and at_nm < total + 60


async def route_candidates(cs):
    """All known legs for a callsign from adsbdb + adsb.lol's VRS standing data (both can be stale)."""
    hit = route_cache.get(cs)
    if hit and hit[0] > time.time() - 6 * 3600:
        return hit[1]
    legs, ok = [], False
    async with httpx.AsyncClient(headers=UA, timeout=8) as c:
        try:
            r = await c.get(f"https://api.adsbdb.com/v0/callsign/{cs}")
            ok = True
            fr = r.json().get("response", {})
            fr = fr.get("flightroute") if isinstance(fr, dict) else None
            if fr:
                pick = lambda ap: {**{k: ap.get(k) for k in ("iata_code", "icao_code", "name", "municipality")},
                                   "lat": ap.get("latitude"), "lon": ap.get("longitude")}
                legs.append({"airline": (fr.get("airline") or {}).get("name"), "origin": pick(fr["origin"]),
                             "destination": pick(fr["destination"]), "source": "adsbdb"})
        except Exception as e:
            log.info("adsbdb %s failed: %s", cs, e)
        try:
            r = await c.get(f"https://vrs-standing-data.adsb.lol/routes/{cs[:2]}/{cs}.json")
            ok = True
            if r.status_code == 200:
                aps = [{"iata_code": a.get("iata"), "icao_code": a.get("icao"), "name": a.get("name"),
                        "municipality": a.get("location"), "lat": a.get("lat"), "lon": a.get("lon")}
                       for a in r.json().get("_airports", [])]
                airline = legs[0]["airline"] if legs else None
                for o, d in zip(aps, aps[1:]):
                    legs.append({"airline": airline, "origin": o, "destination": d, "source": "vrs"})
        except Exception as e:
            log.info("vrs route %s failed: %s", cs, e)
    if ok:
        route_cache[cs] = (time.time(), legs)
    return legs


def heading_ok(leg, lat, lon, track):
    """Is the aircraft pointed roughly toward the destination?"""
    d = leg["destination"]
    if track is None or d.get("lat") is None:
        return True
    p1, l1, p2, l2 = map(math.radians, (lat, lon, d["lat"], d["lon"]))
    dist = 2 * 3440.065 * math.asin(math.sqrt(math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin((l2 - l1) / 2) ** 2))
    if dist < 40:
        return True
    b = math.degrees(math.atan2(math.sin(l2 - l1) * math.cos(p2), math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(l2 - l1)))
    return abs((b - track + 180) % 360 - 180) < 75


@app.get("/api/route/{callsign}")
async def route(callsign: str, lat: float | None = None, lon: float | None = None, track: float | None = None):
    cs = "".join(c for c in callsign.upper() if c.isalnum())[:10]
    live = await fr24_route(cs) if cs and lat is not None else None
    legs = await route_candidates(cs) if cs else []
    if live:  # live data from Flightradar24 beats the stored databases
        return JSONResponse({**live, "airline": legs[0]["airline"] if legs else None, "plausible": True})
    if not legs:
        return JSONResponse({})
    if lat is None or lon is None:
        return JSONResponse(legs[0])
    for leg in legs:
        if plausible(leg, lat, lon) and heading_ok(leg, lat, lon, track):
            return JSONResponse({**leg, "plausible": True})
    return JSONResponse({**legs[0], "plausible": False})


# ---- full flight path for the selected aircraft (readsb traces from adsb.lol)
tracks: dict[str, tuple[float, list]] = {}
TRACK_TTL = 45


def current_leg(points):
    """points: [(ts, lat, lon, alt, flags)] oldest first -> just the leg being flown now."""
    start = 0
    for i in range(len(points) - 1, 0, -1):
        ts, _, _, alt_, flags = points[i]
        if alt_ == "ground" or (flags or 0) & 2 or ts - points[i - 1][0] > 900:
            start = i
            break
    return points[start:]


trace_pause = 0.0  # adsb.lol refuses trace downloads at times: stop asking for an hour


async def fetch_track(hx):
    global trace_pause
    if time.time() < trace_pause:
        return []
    base = f"https://adsb.lol/data/traces/{hx[-2:]}/trace_%s_{hx}.json"
    pts = {}
    async with httpx.AsyncClient(headers={**UA, "Referer": "https://adsb.lol/"}, timeout=10, follow_redirects=True) as c:
        for kind in ("full", "recent"):
            try:
                r = await c.get(base % kind)
                if r.status_code in (403, 429):
                    trace_pause = time.time() + 3600
                    break
                if r.status_code != 200:
                    continue
                j = r.json()
                t0 = float(j.get("timestamp") or 0)
                for e in j.get("trace") or []:
                    if len(e) > 6 and e[1] is not None and e[2] is not None:
                        pts[round(t0 + e[0], 1)] = (round(t0 + e[0], 1), e[1], e[2], e[3], e[6])
            except Exception as e:
                log.info("trace %s %s: %s", hx, kind, e)
    leg = current_leg([pts[k] for k in sorted(pts)])
    if not leg:
        return []
    lat0 = leg[-1][1]
    k = math.cos(math.radians(lat0))
    planar = [(ts, la, lo * 60 * k, la * 60, lo) for ts, la, lo, _, _ in leg]  # _simplify reads x,y from [2],[3]
    return [[ts, round(la, 5), round(lo, 5)] for ts, la, _, _, lo in mapdata._simplify(planar, 0.05)]


@app.get("/api/track/{hexid}")
async def track(hexid: str):
    hx = "".join(c for c in hexid.lower() if c in "0123456789abcdef~")[:7]
    if not hx:
        return JSONResponse([])
    now = time.time()
    hit = tracks.get(hx)
    if not hit or now - hit[0] > TRACK_TTL:
        pts = await fetch_track(hx) if not hx.startswith("~") else []
        tracks[hx] = hit = (now, pts)
        for h in [h for h, (t, _) in tracks.items() if now - t > 600]:
            del tracks[h]
    return JSONResponse(hit[1])


# ---- shared settings: the web UI pushes a profile, terminal clients pick it up
SETTINGS_PATH = os.path.join(DATA, "settings.json")
BOOL_KEYS = ("arrows", "trails", "map", "names", "labels", "fill", "paint", "sweep")
NUM_KEYS = {"wake_opacity": (0, 100), "wake_length": (10, 360), "fill_opacity": (0, 100), "map_level": (0, 100), "tiles_level": (0, 100), "arrow_len": (20, 300), "tiles_detail": (0, 3), "road_level": (1, 4), "tiles_tint_amt": (0, 100), "grid_level": (0, 100), "plane_size": (30, 300), "label_size": (30, 300), "zoom_scale": (0, 100)}
COLOR_KEYS = ("wake_front", "wake_back", "sweep", "fill", "grid", "aircraft", "label", "arrow",
              "trail_new", "trail_old", "text", "map", "tiles_tint")
THEME_NAMES = ("green", "amber", "blue", "white", "sunset", "aurora")


def clean_settings(body):
    out = {}
    if body.get("theme") in THEME_NAMES:
        out["theme"] = body["theme"]
    if body.get("style") in ("classic", "clear"):
        out["style"] = body["style"]
    if body.get("tiles") in TILE_STYLES:
        out["tiles"] = body["tiles"]
    if body.get("units") in ("aviation", "metric"):
        out["units"] = body["units"]
    if body.get("range") in (5, 10, 15, 25, 40, 60):
        out["range"] = body["range"]
    for k in BOOL_KEYS:
        if isinstance(body.get(k), bool):
            out[k] = body[k]
    colors = {}
    for k, v in (body.get("colors") or {}).items():
        if k in COLOR_KEYS and isinstance(v, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", v):
            colors[k] = v.lower()
        elif k in NUM_KEYS and isinstance(v, (int, float)):
            lo, hi = NUM_KEYS[k]
            colors[k] = int(max(lo, min(hi, v)))
    out["colors"] = colors
    if isinstance(body.get("origin"), str):
        out["origin"] = re.sub(r"[^\w-]", "", body["origin"])[:40]
    return out


@app.get("/api/settings")
async def get_settings():
    try:
        with open(SETTINGS_PATH) as f:
            return JSONResponse(json.load(f))
    except (OSError, ValueError):
        return JSONResponse({"version": 0})


@app.post("/api/settings")
async def put_settings(req: Request):
    body = await req.json()
    if not isinstance(body, dict):
        return JSONResponse({"error": "expected an object"}, status_code=400)
    out = clean_settings(body)
    # older clients (the terminal app) don't send these; keep what's there
    try:
        with open(SETTINGS_PATH) as f:
            old = json.load(f)
        for k in ("style", "tiles", "units", "sweep"):  # keys older clients (the terminal app) don't send
            if k not in out and k in old:
                out[k] = old[k]
    except (OSError, ValueError):
        pass
    out["version"] = time.time()
    os.makedirs(DATA, exist_ok=True)
    tmp = SETTINGS_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(out, f)
    os.replace(tmp, SETTINGS_PATH)
    # live-sync every open web page (terminal clients poll /api/settings)
    msg = {"type": "settings", **out}
    for ws in list(clients):
        try:
            await ws.send_json(msg)
        except Exception:
            clients.discard(ws)
    return JSONResponse(out)


# ---- background map tiles (proxied + cached on disk so every screen loads them from the LAN)
TILE_STYLES = ("off", "radar", "water", "dark", "light", "satellite", "carto-dark", "carto-light", "carto-voyager", "vfr")
CARTO = "https://a.basemaps.cartocdn.com/rastertiles/{style}/{{z}}/{{x}}/{{y}}.png"
TILE_SRC = {
    "carto-dark": CARTO.format(style="dark_nolabels"),
    "carto-light": CARTO.format(style="light_nolabels"),
    "carto-voyager": CARTO.format(style="voyager_nolabels"),
    "vfr": "https://tiles.arcgis.com/tiles/ssFJjBXIUyZDrSYZ/arcgis/rest/services/VFR_Sectional/MapServer/tile/{z}/{y}/{x}",
    "dark": "https://services.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Dark_Gray_Base/MapServer/tile/{z}/{y}/{x}",
    "light": "https://services.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Light_Gray_Base/MapServer/tile/{z}/{y}/{x}",
    "satellite": "https://services.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
}
TILE_MAXZ = {"dark": 16, "light": 16, "satellite": 18, "carto-dark": 18, "carto-light": 18, "carto-voyager": 18, "vfr": 12}

# ---- API keys (kept on the server only; never sent to browsers)
KEYS_PATH = os.path.join(DATA, "keys.json")


def load_keys():
    try:
        with open(KEYS_PATH) as f:
            k = json.load(f)
            return k if isinstance(k, dict) else {}
    except (OSError, ValueError):
        return {}


@app.get("/api/keys")
async def get_keys():
    keys = load_keys()
    out = {}
    for name in ("carto", "fr24", "govee"):
        k = keys.get(name, "")
        out[name] = bool(k)
        out[name + "_hint"] = ("…" + k[-4:]) if len(k) > 8 else ""
    out["fr24_today"] = fr24_count_today()
    out["fr24_cap"] = FR24_DAILY_CAP
    out["fr24_usage"] = await fr24_usage() if out["fr24"] else None
    return JSONResponse(out)


@app.post("/api/keys")
async def put_keys(req: Request):
    body = await req.json()
    if isinstance(body, dict) and isinstance(body.get("fr24"), str):
        return await put_fr24_key(body["fr24"].strip())
    if isinstance(body, dict) and isinstance(body.get("govee"), str):
        key = body["govee"].strip()
        if key and not re.fullmatch(r"[\w-]{8,100}", key):
            return JSONResponse({"error": "that doesn't look like a Govee API key"}, status_code=400)
        if key:  # check it before saving
            try:
                await govee_plugs(key)
            except Exception as e:
                return JSONResponse({"error": f"Govee didn't accept that key ({str(e)[:80]})"}, status_code=400)
        save_key("govee", key)
        return await get_keys()
    if not isinstance(body, dict) or not isinstance(body.get("carto"), str):
        return JSONResponse({"error": "expected {carto: string} or {fr24: string}"}, status_code=400)
    key = body["carto"].strip()
    if key and not re.fullmatch(r"[\w.\-]{8,200}", key):
        return JSONResponse({"error": "that doesn't look like a CARTO key"}, status_code=400)
    if key:  # check it before saving: CARTO answers 200 with a "key required" picture when the key is bad
        try:
            url = TILE_SRC["carto-dark"].format(z=10, x=275, y=387)
            async with httpx.AsyncClient(headers=UA, timeout=10) as c:
                r = await c.get(url, params={"key": key})
                nokey = await c.get(url)
            ok = r.status_code == 200 and r.headers.get("content-type", "").startswith("image/") and r.content != nokey.content
        except Exception:
            ok = None
        if ok is False:
            return JSONResponse({"error": "CARTO didn't accept that key"}, status_code=400)
    save_key("carto", key)
    return await get_keys()


def save_key(name, key):
    k = load_keys()
    k[name] = key
    os.makedirs(DATA, exist_ok=True)
    tmp = KEYS_PATH + ".tmp"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        json.dump(k, f)
    os.replace(tmp, KEYS_PATH)


# ---- Flightradar24 API: live origin/destination for the flight shown in the info box
FR24 = "https://fr24api.flightradar24.com"
FR24_DAILY_CAP = int(os.environ.get("RADAR_FR24_DAILY_CAP", "200"))
FR24_COUNT_PATH = os.path.join(DATA, "fr24_count.json")
fr24_cache: dict[str, tuple[float, dict | None]] = {}
FR24_CACHE_PATH = os.path.join(DATA, "fr24_cache.json")
AIRLINE_CS = re.compile(r"[A-Z]{3}\d[0-9A-Z]{0,4}")  # e.g. DAL707, SWA2999; tail numbers (N265BL) rarely have routes


def fr24_cache_load():
    if fr24_cache:
        return
    try:
        with open(FR24_CACHE_PATH) as f:
            for cs, (t, leg) in json.load(f).items():
                if time.time() - t < 6 * 3600:
                    fr24_cache[cs] = (t, leg)
    except (OSError, ValueError, TypeError):
        pass


def fr24_cache_save():
    now = time.time()
    keep = {cs: v for cs, v in fr24_cache.items() if now - v[0] < 6 * 3600}
    try:
        tmp = FR24_CACHE_PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump(keep, f)
        os.replace(tmp, FR24_CACHE_PATH)
    except OSError as e:
        log.info("fr24 cache save: %s", e)
fr24_usage_cache = [0.0, None]


def fr24_headers(key):
    return {**UA, "Accept": "application/json", "Accept-Version": "v1", "Authorization": f"Bearer {key}"}


def fr24_count_today():
    try:
        with open(FR24_COUNT_PATH) as f:
            c = json.load(f)
        return c.get(time.strftime("%Y-%m-%d"), 0)
    except (OSError, ValueError):
        return 0


def fr24_count_add():
    today = time.strftime("%Y-%m-%d")
    n = fr24_count_today() + 1
    os.makedirs(DATA, exist_ok=True)
    with open(FR24_COUNT_PATH, "w") as f:
        json.dump({today: n}, f)


async def fr24_usage():
    """credits used, as FR24 reports it (cached 10 min)"""
    if time.time() - fr24_usage_cache[0] < 600:
        return fr24_usage_cache[1]
    key = load_keys().get("fr24")
    out = None
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            r = await c.get(FR24 + "/api/usage", headers=fr24_headers(key))
        if r.status_code == 200:
            rows = r.json().get("data") or []
            out = {"credits": sum(int(x.get("credits") or 0) for x in rows),
                   "requests": sum(int(x.get("request_count") or 0) for x in rows),
                   "by_endpoint": {x.get("endpoint"): x.get("credits") for x in rows}}
    except Exception as e:
        log.info("fr24 usage: %s", e)
    if out is None and fr24_usage_cache[1]:  # FR24 limits how often usage can be read; keep the last good numbers
        fr24_usage_cache[0] = time.time() - 480
        return fr24_usage_cache[1]
    fr24_usage_cache[:] = [time.time(), out]
    return out


async def put_fr24_key(key):
    if key and not re.fullmatch(r"[\w.|\-]{10,400}", key):
        return JSONResponse({"error": "that doesn't look like an FR24 API token"}, status_code=400)
    if key:
        try:
            async with httpx.AsyncClient(timeout=10) as c:
                r = await c.get(FR24 + "/api/usage", headers=fr24_headers(key))
        except Exception:
            r = None
        if r is not None and r.status_code in (401, 403):
            return JSONResponse({"error": "Flightradar24 didn't accept that token"}, status_code=400)
    save_key("fr24", key)
    if key:
        asyncio.create_task(load_airports())  # fetch the airport list now, not on the first lookup
    fr24_cache.clear()
    fr24_usage_cache[0] = 0
    return await get_keys()


# airport names/cities/positions for codes FR24 returns (OurAirports, public domain), loaded once
AIRPORTS_PATH = os.path.join(DATA, "airports.json")
airports: dict = {}


async def load_airports():
    global airports
    if airports:
        return airports
    try:
        with open(AIRPORTS_PATH) as f:
            airports = json.load(f)
            return airports
    except (OSError, ValueError):
        pass
    import csv, io
    try:
        async with httpx.AsyncClient(headers=UA, timeout=60) as c:
            r = await c.get("https://davidmegginson.github.io/ourairports-data/airports.csv")
        out = {}
        for row in csv.DictReader(io.StringIO(r.text)):
            if row["type"] not in ("large_airport", "medium_airport", "small_airport"):
                continue
            rec = {"name": row["name"], "municipality": row["municipality"], "iata_code": row["iata_code"] or None,
                   "icao_code": row["icao_code"] or row["gps_code"] or None,
                   "lat": float(row["latitude_deg"]), "lon": float(row["longitude_deg"])}
            for code in (rec["iata_code"], rec["icao_code"]):
                if code and (code not in out or row["type"] == "large_airport"):
                    out[code] = rec
        with open(AIRPORTS_PATH, "w") as f:
            json.dump(out, f)
        airports = out
    except Exception as e:
        log.info("airports list: %s", e)
    return airports


async def fr24_route(cs):
    """origin/destination FR24 has for this callsign right now; None if unknown/unavailable"""
    key = load_keys().get("fr24")
    if not key or not AIRLINE_CS.fullmatch(cs):
        return None
    fr24_cache_load()  # remembered lookups survive restarts, so they're never paid for twice
    hit = fr24_cache.get(cs)
    if hit and time.time() - hit[0] < (6 * 3600 if hit[1] else 1800):
        return hit[1]
    if fr24_count_today() >= FR24_DAILY_CAP:
        return None
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            r = await c.get(FR24 + "/api/live/flight-positions/full", params={"callsigns": cs}, headers=fr24_headers(key))
        fr24_count_add()
        if r.status_code != 200:
            log.info("fr24 %s -> %s %s", cs, r.status_code, r.text[:200])
            if r.status_code in (402, 429):
                fr24_cache[cs] = (time.time() - 1500, None)  # back off ~5 min
            return None
        rows = [x for x in (r.json().get("data") or []) if (x.get("orig_iata") or x.get("orig_icao")) and (x.get("dest_iata") or x.get("dest_icao"))]
    except Exception as e:
        log.info("fr24 %s: %s", cs, e)
        return None
    if not rows:
        fr24_cache[cs] = (time.time(), None)
        fr24_cache_save()
        return None
    x = rows[0]
    aps = await load_airports()
    def ap(iata, icao):
        a = aps.get(iata or "") or aps.get(icao or "") or {}
        return {"iata_code": iata or a.get("iata_code"), "icao_code": icao or a.get("icao_code"), "name": a.get("name"),
                "municipality": a.get("municipality"), "lat": a.get("lat"), "lon": a.get("lon")}
    leg = {"origin": ap(x.get("orig_iata"), x.get("orig_icao")), "destination": ap(x.get("dest_iata"), x.get("dest_icao")),
           "operating_as": x.get("operating_as"), "eta": x.get("eta"), "source": "fr24"}
    fr24_cache[cs] = (time.time(), leg)
    fr24_cache_save()
    return leg
tile_http = None
tile_sem = asyncio.Semaphore(6)


@app.get("/api/tile/{src}/{z}/{x}/{y}")
async def tile(src: str, z: int, x: int, y: int, r: int = 1):
    if src not in TILE_SRC or not 0 <= z <= TILE_MAXZ[src] or not (0 <= x < 2 ** z and 0 <= y < 2 ** z):
        return Response(status_code=404)
    hi = r == 2 and src.startswith("carto")  # CARTO also serves 512px "@2x" tiles
    path = os.path.join(DATA, "rtiles", src + ("@2x" if hi else ""), str(z), str(x), f"{y}.img")
    hdr = {"Cache-Control": "public, max-age=2592000"}
    try:
        with open(path, "rb") as f:
            body = f.read()
        return Response(body, media_type="image/png" if body[:4] == b"\x89PNG" else "image/jpeg", headers=hdr)
    except OSError:
        pass
    global tile_http
    if tile_http is None:
        tile_http = httpx.AsyncClient(headers=UA, timeout=15, follow_redirects=True)
    params = {}
    if src.startswith("carto"):
        key = load_keys().get("carto")
        if not key:
            return Response(status_code=404)
        params["key"] = key
    async with tile_sem:
        try:
            url = TILE_SRC[src].format(z=z, x=x, y=y)
            r = await tile_http.get(url.replace(".png", "@2x.png") if hi else url, params=params)
        except Exception as e:
            log.info("tile %s/%s/%s/%s: %s", src, z, x, y, e)
            return Response(status_code=502)
    body = r.content
    kind = "image/png" if body[:4] == b"\x89PNG" else "image/jpeg" if body[:3] == b"\xff\xd8\xff" else None
    if r.status_code != 200 or not kind:  # some servers label tiles application/octet-stream; trust the bytes
        return Response(status_code=502)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(r.content)
    os.replace(tmp, path)
    return Response(body, media_type=kind, headers=hdr)


# ---- vector map (OpenFreeMap, OpenStreetMap data): roads, place names and airports for any area,
# fetched as small tiles on demand so the map can follow the view (e.g. while tracking a plane)
VMAP_DIR = os.path.join(DATA, "vmap2")  # v2: adds secondary + tertiary roads
VMAP_TTL = 30 * 86400
ROAD_CLASS = {"motorway": 1, "trunk": 1, "primary": 2, "secondary": 3, "tertiary": 4}  # tertiary only exists in z11+ tiles
PLACE_CLASS = ("city", "town", "village")
ofm_tpl = [0.0, None]
vmap_sem = asyncio.Semaphore(4)


async def ofm_template(refresh=False):
    if not refresh and ofm_tpl[1] and time.time() - ofm_tpl[0] < 6 * 3600:
        return ofm_tpl[1]
    async with httpx.AsyncClient(headers=UA, timeout=10) as c:
        r = await c.get("https://tiles.openfreemap.org/planet")
    ofm_tpl[:] = [time.time(), r.json()["tiles"][0]]
    return ofm_tpl[1]


def build_vmap(buf, z, x, y):
    import mapbox_vector_tile
    d = mapbox_vector_tile.decode(buf)  # tile-local coords, y up, 0..extent
    n = 2 ** z

    def ll(px, py, ext):
        fx, fy = (x + px / ext) / n, (y + 1 - py / ext) / n
        return round(math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * fy)))), 5), round(fx * 360 - 180, 5)

    roads = []
    layer = d.get("transportation") or {}
    ext = layer.get("extent", 4096)
    for f in layer.get("features", []):
        c = ROAD_CLASS.get(f["properties"].get("class"))
        g = f["geometry"]
        if not c or g["type"] not in ("LineString", "MultiLineString"):
            continue
        for line in ([g["coordinates"]] if g["type"] == "LineString" else g["coordinates"]):
            flat = []
            for px, py in line:
                flat.extend(ll(px, py, ext))
            if len(flat) >= 4:
                roads.append({"c": c, "p": flat})
    places = []
    layer = d.get("place") or {}
    ext = layer.get("extent", 4096)
    for f in layer.get("features", []):
        pr, g = f["properties"], f["geometry"]
        name = pr.get("name:latin") or pr.get("name")
        if pr.get("class") not in PLACE_CLASS or not name or g["type"] != "Point":
            continue
        la, lo = ll(*g["coordinates"], ext)
        places.append({"n": name, "t": pr["class"], "r": pr.get("rank") or 99, "lat": la, "lon": lo})
    airports = []
    layer = d.get("aerodrome_label") or {}
    ext = layer.get("extent", 4096)
    for f in layer.get("features", []):
        pr, g = f["properties"], f["geometry"]
        if not pr.get("iata") or g["type"] != "Point":
            continue
        la, lo = ll(*g["coordinates"], ext)
        airports.append({"iata": pr["iata"], "lat": la, "lon": lo})
    return {"roads": roads, "places": places, "airports": airports}


@app.get("/api/vmap/{z}/{x}/{y}")
async def vmap(z: int, x: int, y: int):
    if not (5 <= z <= 12 and 0 <= x < 2 ** z and 0 <= y < 2 ** z):
        return Response(status_code=404)
    path = os.path.join(VMAP_DIR, str(z), str(x), f"{y}.json")
    hdr = {"Cache-Control": "public, max-age=86400"}
    try:
        if time.time() - os.path.getmtime(path) < VMAP_TTL:
            return FileResponse(path, media_type="application/json", headers=hdr)
    except OSError:
        pass
    global tile_http
    if tile_http is None:
        tile_http = httpx.AsyncClient(headers=UA, timeout=15, follow_redirects=True)
    async with vmap_sem:
        try:
            r = None
            for refresh in (False, True):  # the tile set is re-published weekly; refresh its URL once if it moved
                r = await tile_http.get((await ofm_template(refresh)).format(z=z, x=x, y=y))
                if r.status_code != 404:
                    break
            if r.status_code != 200:
                return Response(status_code=502)
            out = await asyncio.to_thread(build_vmap, r.content, z, x, y)
        except Exception as e:
            log.info("vmap %s/%s/%s: %s", z, x, y, e)
            return Response(status_code=502)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(out, f, separators=(",", ":"))
    os.replace(tmp, path)
    return JSONResponse(out, headers=hdr)


# ---- aircraft photos (planespotters.net; the photographer must be credited wherever it's shown)
photo_cache: dict[str, tuple[float, dict]] = {}


@app.get("/api/photo/{hexid}")
async def photo(hexid: str, reg: str = ""):
    hx = re.sub(r"[^0-9a-f]", "", hexid.lower())[:6]
    reg = re.sub(r"[^A-Z0-9-]", "", reg.upper())[:10]
    hit = photo_cache.get(hx)
    if hit and time.time() - hit[0] < (7 * 86400 if hit[1] else 6 * 3600):
        return JSONResponse(hit[1], headers={"Cache-Control": "public, max-age=3600"})
    out = {}
    urls = [f"https://api.planespotters.net/pub/photos/hex/{hx}"] + ([f"https://api.planespotters.net/pub/photos/reg/{reg}"] if reg else [])
    async with httpx.AsyncClient(headers=UA, timeout=8) as c:
        for u in urls:
            try:
                ps = (await c.get(u)).json().get("photos") or []
            except Exception as e:
                log.info("photo %s: %s", u, e)
                continue
            if ps:
                p = ps[0]
                out = {"src": (p.get("thumbnail_large") or p.get("thumbnail") or {}).get("src"),
                       "photographer": p.get("photographer"), "link": p.get("link")}
                break
    photo_cache[hx] = (time.time(), out)
    if len(photo_cache) > 2000:
        for k in sorted(photo_cache, key=lambda k: photo_cache[k][0])[:500]:
            photo_cache.pop(k, None)
    return JSONResponse(out, headers={"Cache-Control": "public, max-age=3600"})


# ---- presets: named looks (theme, style, map, toggles, colours) anyone can save and apply
PRESETS_PATH = os.path.join(DATA, "presets.json")


def load_presets():
    try:
        with open(PRESETS_PATH) as f:
            d = json.load(f)
            return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


@app.get("/api/presets")
async def get_presets():
    return JSONResponse([{"name": n, "look": v.get("look", {}), "saved": v.get("saved")} for n, v in sorted(load_presets().items())])


@app.post("/api/presets")
async def put_preset(req: Request):
    body = await req.json()
    name = str((body or {}).get("name") or "").strip()[:40]
    if not name:
        return JSONResponse({"error": "a preset needs a name"}, status_code=400)
    d = load_presets()
    if body.get("delete") is True:
        d.pop(name, None)
    elif isinstance(body.get("look"), dict):
        d[name] = {"look": clean_look(body["look"]), "saved": time.time()}
    else:
        return JSONResponse({"error": "expected look or delete"}, status_code=400)
    os.makedirs(DATA, exist_ok=True)
    tmp = PRESETS_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(d, f)
    os.replace(tmp, PRESETS_PATH)
    return await get_presets()


# ---- wall displays: per-screen settings (range, clock, night dimming...) editable from any device
DISPLAYS_PATH = os.path.join(DATA, "displays.json")
DISPLAY_DEFAULTS = {"range": 25, "clock": True, "night": True, "night_from": 22, "night_to": 7, "dim": 30,
                    "fps": 30, "touch": False, "sync": False, "info": True, "info_below": True, "track": "",
                    # console faceplate in screen pixels (portrait): porthole centre + radius, info slot box
                    "frame": False, "frame_guides": False, **(FRAME_PX := {"fc_x": 800, "fc_y": 808, "fc_r": 798,
                    "fs_x": 31, "fs_y": 1945, "fs_w": 1538, "fs_h": 601}),
                    # charging: a Govee smart plug keeps the tablet's battery between charge_on and charge_off %
                    "charge": False, "charge_on": 40, "charge_off": 80, "charge_dev": ""}
FRAME_NUMS = tuple((k, 0, 5000) for k in FRAME_PX)
OLD_FRAME = {"fc_x": ("scope_x", 1600), "fc_y": ("scope_y", 2560), "fc_r": ("scope_r", 1600),  # old % settings (measured on a 1600x2560 tablet)
             "fs_x": ("slot_x", 1600), "fs_y": ("slot_y", 2560), "fs_w": ("slot_w", 1600), "fs_h": ("slot_h", 2560)}


def shared_look():
    try:
        with open(SETTINGS_PATH) as f:
            st = json.load(f)
    except (OSError, ValueError):
        st = {}
    return clean_look(st)


def clean_look(body):
    """a wall's own copy of the look settings (theme, style, map, toggles, colours)"""
    out = clean_settings(body if isinstance(body, dict) else {})
    out.pop("origin", None)
    out.pop("range", None)
    return out


def full_display(cur):
    """defaults + stored values; walls without their own look get a copy of the main settings"""
    out = {**DISPLAY_DEFAULTS, **{k: v for k, v in cur.items() if k in DISPLAY_DEFAULTS}}
    for k, (old, size) in OLD_FRAME.items():
        if k not in cur and isinstance(cur.get(old), (int, float)):
            out[k] = round(cur[old] * size / 100)
    look = cur.get("look")
    if not isinstance(look, dict):
        look = shared_look()
        if cur.get("theme") in THEME_NAMES:  # older per-wall theme choice: plain theme colours
            look["theme"], look["colors"] = cur["theme"], {}
    out["look"] = look
    return out
display_seen: dict[str, float] = {}
ws_display: dict = {}  # websocket -> wall display name


async def push_display(name):
    d = load_displays()
    if name not in d:
        return
    msg = {"type": "display", **display_view(name, full_display(d[name]))}
    for ws in list(clients):
        try:
            await ws.send_json(msg)
        except Exception:
            clients.discard(ws)


def display_name(name):
    return re.sub(r"[^\w-]", "", name.lower())[:24] or "wall"


def load_displays():
    try:
        with open(DISPLAYS_PATH) as f:
            d = json.load(f)
            return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def clean_display(body, cur):
    out = full_display(cur)
    if isinstance(body.get("look"), dict):
        out["look"] = clean_look(body["look"])
    if isinstance(body.get("track"), str):
        out["track"] = re.sub(r"[^A-Z0-9-]", "", body["track"].upper())[:10]
    if isinstance(body.get("sync"), bool):
        out["sync"] = body["sync"]
    num = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool)
    if num(body.get("range")):
        out["range"] = round(max(2, min(60, body["range"])), 1)
    for k, lo, hi in FRAME_NUMS:
        if num(body.get(k)):
            out[k] = int(round(max(lo, min(hi, body[k]))))
    if isinstance(body.get("charge_dev"), str):
        out["charge_dev"] = re.sub(r"[^\w:|.-]", "", body["charge_dev"])[:80]
    for k, lo, hi in (("charge_on", 5, 90), ("charge_off", 15, 100)):
        if num(body.get(k)):
            out[k] = int(max(lo, min(hi, body[k])))
    if out["charge_off"] < out["charge_on"] + 10:  # keep a gap so the plug doesn't flick on and off
        if "charge_on" in body:
            out["charge_off"] = min(100, out["charge_on"] + 10)
        else:
            out["charge_on"] = max(5, out["charge_off"] - 10)
    for k in ("clock", "night", "touch", "info", "info_below", "frame", "frame_guides", "charge"):
        if isinstance(body.get(k), bool):
            out[k] = body[k]
    for k, lo, hi in (("night_from", 0, 23), ("night_to", 0, 23), ("dim", 0, 100), ("fps", 5, 60)):
        if num(body.get(k)):
            out[k] = int(max(lo, min(hi, body[k])))
    return {k: out[k] for k in (*DISPLAY_DEFAULTS, "look")}


def display_view(name, d):
    seen = display_seen.get(name)
    return {"name": name, "settings": d, "seen": seen, "online": name in ws_display.values(),
            "battery": battery.get(name), "charging_ctl": charge_state.get(name)}


@app.get("/api/displays")
async def list_displays():
    d = load_displays()
    return JSONResponse([display_view(n, full_display(v)) for n, v in sorted(d.items())])


@app.get("/api/display/{name}")
async def get_display(name: str):
    """wall pages call this on boot and every few minutes (also how they show up as online)"""
    name = display_name(name)
    d = load_displays()
    if name not in d or "look" not in d[name]:
        new = name not in d
        d[name] = full_display(d.get(name, {}))
        save_displays(d)
        if new:
            await push_display(name)
    display_seen[name] = time.time()
    return JSONResponse(display_view(name, full_display(d[name])))


def save_displays(d):
    os.makedirs(DATA, exist_ok=True)
    tmp = DISPLAYS_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(d, f)
    os.replace(tmp, DISPLAYS_PATH)


@app.post("/api/display/{name}")
async def put_display(name: str, req: Request):
    name = display_name(name)
    body = await req.json()
    if not isinstance(body, dict):
        return JSONResponse({"error": "expected an object"}, status_code=400)
    d = load_displays()
    if body.get("delete") is True:
        d.pop(name, None)
        save_displays(d)
        return JSONResponse({"deleted": name})
    d[name] = clean_display(body, d.get(name, {}))
    save_displays(d)
    msg = {"type": "display", **display_view(name, d[name])}
    for ws in list(clients):
        try:
            await ws.send_json(msg)
        except Exception:
            clients.discard(ws)
    return JSONResponse(msg)


# ---- charging: switch a Govee smart plug on and off from the tablet's battery level
# The wall page reports its battery over the websocket. Below charge_on % the plug goes on, above charge_off % it goes
# off, in between it is left alone. If the screen stops reporting, the plug is turned on so the tablet can't run flat.
GOVEE = "https://openapi.api.govee.com/router/api/v1"
battery: dict[str, dict] = {}       # display -> {"level": %, "charging": bool, "ts"}
charge_state: dict[str, dict] = {}  # display -> {"want": bool, "at": ts, "error": str, "msg": str}
CHARGE_RETRY_S = 300                # re-send a command at most this often if the tablet doesn't follow
BATTERY_STALE_S = 900               # no report for this long: assume the page died and charge


async def govee(method, path, key, body=None):
    async with httpx.AsyncClient(headers=UA, timeout=10) as c:
        r = await c.request(method, GOVEE + path, headers={"Govee-API-Key": key}, json=body)
    try:
        j = r.json()
    except ValueError:
        j = {}
    if r.status_code != 200 or j.get("code", 200) != 200:
        raise RuntimeError(j.get("message") or j.get("msg") or f"HTTP {r.status_code}")
    return j


async def govee_plugs(key):
    j = await govee("GET", "/user/devices", key)
    return [{"id": f"{d.get('sku')}|{d.get('device')}", "name": d.get("deviceName") or d.get("sku"), "sku": d.get("sku")}
            for d in j.get("data") or [] if any(c.get("type") == "devices.capabilities.on_off" for c in d.get("capabilities") or [])]


async def govee_power(key, dev, on):
    sku, _, device = dev.partition("|")
    await govee("POST", "/device/control", key, {"requestId": uuid.uuid4().hex, "payload": {"sku": sku, "device": device,
                "capability": {"type": "devices.capabilities.on_off", "instance": "powerSwitch", "value": 1 if on else 0}}})


async def charge_check(name):
    cur = load_displays().get(name)
    key = load_keys().get("govee", "")
    if not cur or not key:
        return
    s = full_display(cur)
    if not (s["charge"] and s["charge_dev"]):
        return
    st = charge_state.setdefault(name, {})
    now, b = time.time(), battery.get(name)
    if not b or now - b["ts"] > BATTERY_STALE_S:
        if st.get("want") is True and not st.get("error"):
            return  # already switched on to be safe
        want, charging, why = True, None, "no battery report from the screen, so charging to be safe"
    elif b["level"] <= s["charge_on"]:
        want, charging, why = True, b["charging"], f"battery at {b['level']}%"
    elif b["level"] >= s["charge_off"]:
        want, charging, why = False, b["charging"], f"battery at {b['level']}%"
    else:
        return  # in between: leave the plug as it is
    if charging == want:
        return
    if st.get("want") == want and now - st.get("at", 0) < CHARGE_RETRY_S:
        return  # just sent this; give the tablet time to notice
    try:
        await govee_power(key, s["charge_dev"], want)
        st.update(want=want, at=now, error="", msg=f"turned the plug {'on' if want else 'off'}: {why}")
        log.info("charging %s: plug %s (%s)", name, "on" if want else "off", why)
    except Exception as e:
        st.update(want=want, at=now, error=str(e)[:120], msg=f"couldn't turn the plug {'on' if want else 'off'}")
        log.info("charging %s: govee error %s", name, e)
    await push_display(name)


async def charge_loop():
    while True:
        await asyncio.sleep(60)
        for name in list(load_displays()):
            try:
                await charge_check(name)
            except Exception as e:
                log.info("charging %s: %s", name, e)


@app.get("/api/govee/plugs")
async def govee_plug_list():
    key = load_keys().get("govee", "")
    if not key:
        return JSONResponse({"error": "save a Govee API key first"}, status_code=400)
    try:
        return JSONResponse(await govee_plugs(key))
    except Exception as e:
        return JSONResponse({"error": f"couldn't get your Govee devices ({str(e)[:80]})"}, status_code=502)


@app.post("/api/charge/{name}")
async def charge_test(name: str, req: Request):
    """switch this display's plug by hand (the battery rule takes over again at the next threshold)"""
    name = display_name(name)
    body = await req.json()
    key, cur = load_keys().get("govee", ""), load_displays().get(name)
    dev = full_display(cur)["charge_dev"] if cur else ""
    if not key or not dev or not isinstance(body, dict) or not isinstance(body.get("on"), bool):
        return JSONResponse({"error": "pick a plug first"}, status_code=400)
    try:
        await govee_power(key, dev, body["on"])
    except Exception as e:
        return JSONResponse({"error": f"Govee said: {str(e)[:100]}"}, status_code=502)
    charge_state.setdefault(name, {}).update(want=body["on"], at=time.time(), error="", msg=f"turned the plug {'on' if body['on'] else 'off'} by hand")
    await push_display(name)
    return JSONResponse({"ok": True})


@app.get("/tui")
async def tui():
    return FileResponse("static/radar-tui.py", media_type="text/x-python", filename="radar")


@app.get("/")
async def index():
    """the wall settings page (with a live preview of the wall) is the front door"""
    return FileResponse("static/index.html", headers=NOCACHE)


@app.get("/radar")
async def radar_page():
    """the full radar with the flight list (the old main page)"""
    return FileResponse("static/index.html", headers=NOCACHE)


@app.get("/wall")
async def wall_page():
    """the wall display itself (same page; it switches to wall mode from the path)"""
    return FileResponse("static/index.html", headers=NOCACHE)


@app.get("/walls")
async def walls_page():
    """full settings for the wall displays only (the radar page in wall-editor mode, with a live preview)"""
    return FileResponse("static/index.html", headers=NOCACHE)


app.mount("/static", StaticFiles(directory="static"), name="static")
