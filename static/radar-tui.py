#!/usr/bin/env python3
"""Terminal client for the homelab flight radar.

Draws a sweeping radar scope with braille characters + truecolor, fed by the
flight-radar server. Pure standard library; Linux/macOS/WSL terminals.

  radar [SERVER_URL] [--range NM] [--theme green|amber|blue|white|sunset|aurora] [--color KEY=#hex|N ...] [--no-panel]

Keys: + / - range · [ ] cell shape (0 = auto) · b bold/light · g background fill · c colour editor · S sync on/off · r sweep paint (real-radar updates) · v heading arrows · h trails · m map roads · M map names · t theme · l labels · p panel · Tab/↑/↓ select · Esc clear · q quit
Mouse: click a blip to select it, scroll to zoom.
"""
import argparse, fcntl, json, math, os, select, shutil, signal, struct, sys, termios, threading, time, tty
import urllib.parse, urllib.request

def hex2rgb(h):
    h = h.lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def rgb2hex(c):
    return "#%02x%02x%02x" % tuple(c)


def _preset(base, **kw):
    b = hex2rgb(base)
    p = dict(wake_front=base, wake_back=rgb2hex([int(v * 0.55) for v in b]), wake_opacity=22, wake_length=100,
             sweep=base, fill=base, fill_opacity=10, grid=base, aircraft=base,
             trail_new=base, trail_old=rgb2hex([int(v * 0.6) for v in b]), text=base,
             map=rgb2hex([int(v * 0.3 + 150 * 0.7) for v in b]), map_level=40, arrow=base,
             label=rgb2hex([int(v + (255 - v) * 0.45) for v in b]))
    p.update(kw)
    return p


THEMES = {
    "green": _preset("#39ff7a"),
    "amber": _preset("#ffb000"),
    "blue": _preset("#4fd2ff"),
    "white": _preset("#e6edf3", wake_back="#3a4552", trail_old="#56606b"),
    "sunset": _preset("#ffb36b", wake_front="#ffd166", wake_back="#ef476f", wake_opacity=30, sweep="#ffe29a",
                      fill="#ef476f", fill_opacity=8, grid="#ff8c61", aircraft="#ffe8a3",
                      trail_new="#ffd166", trail_old="#ef476f", text="#ffc38a", map="#c98bff", arrow="#ffd166"),
    "aurora": _preset("#7cffcb", wake_front="#7cffcb", wake_back="#8a5cff", wake_opacity=30, sweep="#c8fff0",
                      fill="#6a4cff", fill_opacity=9, grid="#5ad1c8", aircraft="#e0fff6",
                      trail_new="#7cffcb", trail_old="#8a5cff", text="#a9f5e0", map="#7f9cff", arrow="#7cffcb"),
}
# (key, label, kind) — kinds: color, pct (0-100), deg
FIELDS = [
    ("wake_front", "Wake front", "color"), ("wake_back", "Wake back", "color"),
    ("wake_opacity", "Wake opacity", "pct"), ("wake_length", "Wake length", "deg"),
    ("sweep", "Sweep line", "color"),
    ("fill", "Background", "color"), ("fill_opacity", "Bg opacity", "pct"),
    ("grid", "Rings & grid", "color"), ("aircraft", "Aircraft dots", "color"), ("label", "Aircraft labels", "color"),
    ("arrow", "Heading arrow", "color"),
    ("trail_new", "Trail (new)", "color"), ("trail_old", "Trail (old)", "color"),
    ("text", "Panel text", "color"),
    ("map", "Map", "color"), ("map_level", "Map brightness", "pct"),
]
ALERT = (255, 59, 59)
RANGES = [5, 10, 15, 25, 40, 60]
SWEEP_S = 4.0
FPS = 15
PANEL_W = 40
CFG_PATH = os.path.expanduser("~/.config/flight-radar-tui.json")
BRAILLE = ((0x01, 0x08), (0x02, 0x10), (0x04, 0x20), (0x40, 0x80))
COMPASS = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE", "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]


# ---------------------------------------------------------------- data
class Feed:
    def __init__(self, url):
        self.url = url
        self.lock = threading.Lock()
        self.snap = {"aircraft": [], "home": None}
        self.offset = 0.0
        self.err = "connecting…"
        self.routes = {}
        self.tracks = {}
        self.settings = {}  # shared settings profile (/api/settings)
        self.settings_ok = False
        self.moved = 0
        self.basemap = None
        self.map_key = None  # {"roads": [(cls, [(x, y) nm...])], "places": [...], "airports": [...]}
        self.map_ver = 0
        threading.Thread(target=self._poll, daemon=True).start()

    def _get(self, path):
        req = urllib.request.Request(self.url + path, headers={"User-Agent": "flight-radar-tui"})
        with urllib.request.urlopen(req, timeout=8) as r:
            return json.load(r)

    def _load_map(self, home, want):
        import gzip
        req = urllib.request.Request(self.url + "/api/map", headers={"User-Agent": "flight-radar-tui", "Accept-Encoding": "gzip"})
        with urllib.request.urlopen(req, timeout=30) as r:
            body = r.read()
            if r.headers.get("Content-Encoding") == "gzip":
                body = gzip.decompress(body)
        m = json.loads(body)
        if m.get("key") != want:
            return  # server moved again meanwhile
        k = math.cos(math.radians(home["lat"]))
        xy = lambda lat, lon: ((lon - home["lon"]) * 60 * k, (lat - home["lat"]) * 60)
        self.basemap = {
            "roads": [(r["c"], [xy(*p) for p in r["p"]]) for r in m["roads"]],
            "places": [(*xy(p["lat"], p["lon"]), p["n"], p["t"], p["pop"]) for p in m["places"]],
            "airports": [(*xy(a["lat"], a["lon"]), a["iata"]) for a in m["airports"]],
        }
        self.map_ver += 1
        self.map_key = want

    def _poll(self):
        while True:
            want = self.snap.get("map_key")
            if self.snap.get("home") and want and want != self.map_key:
                try:
                    self._load_map(self.snap["home"], want)
                except Exception:
                    pass  # not ready yet; retried next poll
            try:
                self.settings = self._get("/api/settings")
                self.settings_ok = True
            except Exception:
                pass
            try:
                m = self._get("/api/aircraft")
                old = self.snap.get("home")
                if old and m.get("home") and (old["lat"], old["lon"]) != (m["home"]["lat"], m["home"]["lon"]):
                    self.basemap, self.map_key = None, None  # radar was moved; map is for the old spot
                    self.moved = time.time()
                with self.lock:
                    self.snap = m
                    self.offset = m["now"] - time.time()
                    self.err = m.get("error")
            except Exception as e:
                self.err = f"server unreachable ({e.__class__.__name__})"
            time.sleep(2)

    def track(self, hx):
        """full flight path (from takeoff) for the selected aircraft, refreshed every ~45 s"""
        c = self.tracks.get(hx)
        if c is None or (not c[1] and time.time() - c[0] > 45):
            self.tracks[hx] = (time.time(), True, c[2] if c else [])

            def go():
                try:
                    pts = self._get("/api/track/" + urllib.parse.quote(hx))
                    pts = pts if isinstance(pts, list) else []
                except Exception:
                    pts = self.tracks[hx][2]
                self.tracks[hx] = (time.time(), False, pts)
            threading.Thread(target=go, daemon=True).start()
        return self.tracks[hx][2]

    def route(self, cs, lat=None, lon=None, track=None):
        if not cs:
            return None
        if cs not in self.routes:
            self.routes[cs] = None
            q = f"?lat={lat:.4f}&lon={lon:.4f}" + (f"&track={track:.0f}" if track is not None else "") if lat is not None and lon is not None else ""

            def go():
                try:
                    self.routes[cs] = self._get("/api/route/" + urllib.parse.quote(cs) + q) or {}
                except Exception:
                    self.routes[cs] = {}
            threading.Thread(target=go, daemon=True).start()
        return self.routes[cs]


# ---------------------------------------------------------------- helpers
def alt(a):
    return "GND" if a.get("alt_baro") == "ground" else a.get("alt_baro", a.get("alt_geom"))


def short_alt(a):
    v = alt(a)
    return "GND" if v == "GND" else "" if v is None else f"{round(v / 100):03d}"


def fmt_alt(a):
    v = alt(a)
    if v in ("GND", None):
        return v or "—"
    return f"FL{round(v / 100):03d}" if v >= 18000 else f"{v:,} ft"


def name(a):
    return a.get("flight") or a.get("r") or a["hex"].upper()


def is_alert(a):
    return a.get("squawk") in ("7500", "7600", "7700") or a.get("emergency", "none") not in ("none", None)


def is_mil(a):
    return (a.get("dbFlags") or 0) & 1


def pos(a, t, home):
    """Position in nm east/north of home, dead-reckoned since the last report."""
    k = math.cos(math.radians(home["lat"]))
    x = (a["lon"] - home["lon"]) * 60 * k
    y = (a["lat"] - home["lat"]) * 60
    if a.get("gs") and a.get("track") is not None and alt(a) != "GND":
        dt = min(max(t - a.get("ts", t), 0), 20)
        d, r = a["gs"] * dt / 3600, math.radians(a["track"])
        x += d * math.sin(r)
        y += d * math.cos(r)
    return x, y


def mix(a, b, t):
    return (int(a[0] + (b[0] - a[0]) * t), int(a[1] + (b[1] - a[1]) * t), int(a[2] + (b[2] - a[2]) * t))


def scale(rgb, f):
    f = max(0.0, min(1.0, f))
    return (int(rgb[0] * f), int(rgb[1] * f), int(rgb[2] * f))


def lift(rgb, floor=0.3):
    """Brighten a dimmed colour so nothing sinks below `floor` of full brightness (keeps hue)."""
    m = max(rgb)
    if m == 0:
        return rgb
    f = m / 255
    k = (floor + (1 - floor) * f) / f
    return (min(255, int(rgb[0] * k)), min(255, int(rgb[1] * k)), min(255, int(rgb[2] * k)))


# ---------------------------------------------------------------- canvas
class Canvas:
    """Character grid with a braille dot layer (2x4 dots per cell) and a text layer on top."""

    def __init__(self, cols, rows, clip_cols):
        self.cols, self.rows, self.clip = cols, rows, clip_cols
        self.bits = [[0] * cols for _ in range(rows)]
        self.fg = [[None] * cols for _ in range(rows)]
        self.lvl = [[0.0] * cols for _ in range(rows)]
        self.bg = [[None] * cols for _ in range(rows)]
        self.txt = {}
        self.clip_circle = None  # (cx, cy, r) in virtual space; dots outside are dropped
        self.reserved = set()  # cells labels must not cover (heading arrows)
        self.mark = False  # while True, plotted dots reserve their cells
        self.kx = 1.0  # virtual x -> braille dot x (corrects for non-2:1 terminal cells)
        self.bold = False  # heavy style: bold glyphs, lifted brightness, 2-dot-wide lines


    def dot(self, x, y, rgb, lvl):
        if self.clip_circle:
            ccx, ccy, cr = self.clip_circle
            if (x - ccx) ** 2 + (y - ccy) ** 2 > cr * cr:
                return
        xi, yi = int(x * self.kx), int(y)
        for xi in ((xi, xi + 1) if self.bold and lvl >= 0.3 else (xi,)):
            if 0 <= xi < self.clip * 2 and 0 <= yi < self.rows * 4:
                c, r = xi >> 1, yi >> 2
                self.bits[r][c] |= BRAILLE[yi & 3][xi & 1]
                if self.mark:
                    self.reserved.add((r, c))
                if lvl >= self.lvl[r][c]:
                    self.lvl[r][c], self.fg[r][c] = lvl, scale(rgb, lvl)

    def line(self, x0, y0, x1, y1, rgb, lvl):
        n = int(max(abs(x1 - x0) * self.kx, abs(y1 - y0))) + 1
        for i in range(n + 1):
            f = i / n
            self.dot(x0 + (x1 - x0) * f, y0 + (y1 - y0) * f, rgb, lvl)

    def circle(self, cx, cy, r, rgb, lvl):
        n = max(24, int(2 * math.pi * r * max(1.0, self.kx)))
        for i in range(n):
            a = 2 * math.pi * i / n
            self.dot(cx + r * math.cos(a), cy + r * math.sin(a), rgb, lvl)

    def col(self, x):
        return int(x * self.kx / 2)

    def free(self, r, c, n):
        return 0 <= r < self.rows and c >= 0 and c + n <= self.clip and all(
            (r, c + i) not in self.txt and (r, c + i) not in self.reserved for i in range(n))

    def text(self, r, c, s, rgb, bold=False, limit=None):
        limit = self.cols if limit is None else limit
        for i, ch in enumerate(s):
            if 0 <= r < self.rows and 0 <= c + i < limit:
                self.txt[(r, c + i)] = (ch, rgb, bold)

    def render(self):
        out, cur = [], None
        for r in range(self.rows):
            out.append(f"\x1b[{r + 1};1H")
            for c in range(self.cols):
                t = self.txt.get((r, c))
                bg = self.bg[r][c]
                if t:
                    ch, fg, bold = t
                elif self.bits[r][c]:
                    ch, fg, bold = chr(0x2800 + self.bits[r][c]), self.fg[r][c], False
                else:
                    ch, fg, bold = " ", None, False
                if self.bold and fg:
                    fg, bold = lift(fg), True
                style = (fg, bg, bold)
                if style != cur:
                    sgr = "\x1b[0"
                    if bold:
                        sgr += ";1"
                    if fg:
                        sgr += ";38;2;%d;%d;%d" % fg
                    if bg:
                        sgr += ";48;2;%d;%d;%d" % bg
                    out.append(sgr + "m")
                    cur = style
                out.append(ch)
        out.append("\x1b[0m")
        return "".join(out)


# ---------------------------------------------------------------- app
class App:
    def __init__(self, feed, cfg):
        self.feed, self.cfg = feed, cfg
        self.selected = None
        self.hits = []
        self.order = []
        self.cell_px = None  # (w, h) reported by the terminal via CSI 16 t
        self.flash = (0, "")
        self.fd = None
        self.edit = None  # colour editor state: {"i": field index, "hex": typed text or None}
        self.map_cache = (None, None)
        self.term_bg = (0, 0, 0)  # replaced by the terminal's reported background colour
        self.seen_move = 0
        self.booted = False  # becomes True once the shared profile has been read
        self.last_shared = None
        self.push_timer = None
        self.client_id = os.urandom(5).hex()
        self.locked = set()  # keys given on the command line stay local to this run
        self.painted = {}  # sweep-paint mode: hex -> (x, y, aircraft snapshot) from the last sweep pass
        self.prev_sweep = None

    def aspect(self):
        """Terminal cell height / width. Manual setting wins, then what the terminal reports, else 2.0."""
        if self.cfg.get("aspect"):
            return self.cfg["aspect"]
        if self.fd is not None:
            try:
                r, c, xp, yp = struct.unpack("HHHH", fcntl.ioctl(self.fd, termios.TIOCGWINSZ, b"\0" * 8))
                if xp and yp and r and c:
                    return (yp / r) / (xp / c)
            except OSError:
                pass
        if self.cell_px:
            return self.cell_px[1] / self.cell_px[0]
        return 2.0

    def nudge(self, d):
        self.cfg["aspect"] = round(max(1.2, min(3.5, self.aspect() + d)), 2) if d else None
        self.save()
        self.flash = (time.time() + 3, f"cell shape 1:{self.aspect():.2f}" + ("" if d else " (auto)") + "  ([ ] adjust, 0 auto)")

    def raw_palette(self):
        p = dict(THEMES.get(self.cfg["theme"]) or THEMES["green"])
        p.update(self.cfg.get("colors") or {})
        return p

    @property
    def pal(self):
        return {k: hex2rgb(v) if isinstance(v, str) else v for k, v in self.raw_palette().items()}

    @property
    def rgb(self):
        return self.pal["text"]

    SHARED = ("theme", "arrows", "trails", "map", "names", "labels", "fill", "paint")

    def shared(self):
        out = {k: self.cfg.get(k) for k in self.SHARED}
        out["colors"] = dict(self.cfg.get("colors") or {})
        return out

    def save(self):
        try:
            os.makedirs(os.path.dirname(CFG_PATH), exist_ok=True)
            with open(CFG_PATH, "w") as f:
                json.dump(self.cfg, f)
        except OSError:
            pass
        # cross-device sync: send shared changes to the server (debounced), which relays them everywhere
        if self.booted and self.cfg.get("sync", True) and self.shared() != self.last_shared:
            self.last_shared = self.shared()
            if self.push_timer:
                self.push_timer.cancel()
            self.push_timer = threading.Timer(0.4, self.push)
            self.push_timer.daemon = True
            self.push_timer.start()

    def push(self):
        st = self.feed.settings or {}
        body = {k: (st[k] if k in self.locked and k in st else v) for k, v in self.shared().items()}
        body["origin"] = self.client_id
        try:
            req = urllib.request.Request(self.feed.url + "/api/settings", data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json", "User-Agent": "flight-radar-tui"})
            with urllib.request.urlopen(req, timeout=8) as r:
                self.cfg["pushed_ver"] = json.load(r).get("version", 0)
        except Exception:
            self.flash = (time.time() + 4, "sync failed - server unreachable")

    def zoom(self, d):
        r = self.cfg["range"]
        i = RANGES.index(r) if r in RANGES else 3
        self.cfg["range"] = RANGES[max(0, min(len(RANGES) - 1, i + d))]
        self.save()

    def cycle(self, d):
        if not self.order:
            return
        hexes = [a["hex"] for a, _ in self.order]
        i = hexes.index(self.selected) if self.selected in hexes else -1
        self.selected = hexes[(i + d) % len(hexes)]

    def apply_pushed(self):
        """Follow the shared settings profile (changed from any browser or terminal), once per version."""
        if not self.booted:
            if not self.feed.settings_ok:
                return
            self.booted = True
            if not self.feed.settings.get("version") and self.cfg.get("sync", True):
                self.save()  # nothing shared yet: publish this terminal's settings
                return
        if not self.cfg.get("sync", True):
            return
        st = self.feed.settings
        v = st.get("version") or 0
        if v <= self.cfg.get("pushed_ver", 0):
            return
        self.cfg["pushed_ver"] = v
        if st.get("origin") == self.client_id:
            return  # our own change echoing back
        for k in self.SHARED:
            if k in st and k not in self.locked:
                self.cfg[k] = st[k]
        self.cfg["colors"] = dict(st.get("colors") or {})
        self.painted, self.prev_sweep, self.map_cache = {}, None, (None, None)
        self.last_shared = self.shared()
        self.save()
        self.flash = (time.time() + 4, "settings synced from another device")

    def frame(self, cols, rows):
        self.apply_pushed()
        if self.feed.moved > self.seen_move:
            self.seen_move = self.feed.moved
            self.painted, self.prev_sweep, self.map_cache, self.selected = {}, None, (None, None), None
            self.flash = (time.time() + 5, "radar moved to " + ((self.feed.snap.get("home") or {}).get("name") or "new location"))
        with self.feed.lock:
            snap, offset = self.feed.snap, self.feed.offset
        t = time.time() + offset
        home, rng = snap.get("home"), self.cfg["range"]
        pal = self.pal
        rgb, grid = pal["text"], pal["grid"]
        panel = self.cfg["panel"] and cols >= 90
        sw = cols - (PANEL_W + 1 if panel else 0)
        sh = rows - 1
        cv = Canvas(cols, rows, sw)
        cv.kx = kx = self.aspect() / 2
        cv.bold = self.cfg.get("bold", True)

        dw, dh = sw * 2 / kx, sh * 4
        cx, cy = dw / 2, dh / 2
        R = min(dw / 2 - 8, dh / 2 - 8)
        if R < 12 or home is None:
            cv.text(rows // 2, max(0, cols // 2 - 12), "waiting for radar data…" if R >= 12 else "terminal too small", rgb)
            self.status(cv, cols, rows, snap)
            return cv.render()
        s = R / rng
        sweep = (t % SWEEP_S) / SWEEP_S * 2 * math.pi

        # scope background: radial fill, then the sweep wake alpha-blended on top,
        # fading from wake_front (at the sweep line) to wake_back (at its tail)
        fill = self.cfg.get("fill", True)
        f_rgb, f_op = pal["fill"], pal["fill_opacity"] / 100
        w_front, w_back, w_op = pal["wake_front"], pal["wake_back"], pal["wake_opacity"] / 100
        w_len = max(5, pal["wake_length"]) * math.pi / 180
        base = self.term_bg  # the terminal's own background (queried via OSC 11), so fades end invisibly
        for r in range(sh):
            for c in range(sw):
                dx, dy = (c * 2 + 1) / kx - cx, r * 4 + 2 - cy
                rr = dx * dx + dy * dy
                if rr > R * R:
                    continue
                out = mix(base, f_rgb, f_op * (1.1 - 0.5 * math.sqrt(rr) / R)) if fill else base
                u = ((sweep - math.atan2(dx, -dy)) % (2 * math.pi)) / w_len
                if u < 1:
                    a = w_op * (1 - u) ** 1.2
                    out = mix(out, mix(w_front, w_back, u ** 0.6), a)
                if max(abs(out[0] - base[0]), abs(out[1] - base[1]), abs(out[2] - base[2])) > 4:
                    cv.bg[r][c] = out

        # basemap roads: rasterised once per zoom/size into a cached braille layer
        bm = self.feed.basemap
        if bm and self.cfg.get("map", True):
            key = (cols, rows, sw, round(kx, 3), rng, self.feed.map_ver)
            if self.map_cache[0] != key:
                tmp = Canvas(cols, rows, sw)
                tmp.kx, tmp.clip_circle = kx, (cx, cy, R)
                lim = rng * 1.05
                for cls, pts in bm["roads"]:
                    lvl = 1.0 if cls == 1 else 0.55
                    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
                        if (abs(x0) > lim and abs(x1) > lim and x0 * x1 > 0) or (abs(y0) > lim and abs(y1) > lim and y0 * y1 > 0):
                            continue
                        tmp.line(cx + x0 * s, cy - y0 * s, cx + x1 * s, cy - y1 * s, (255, 255, 255), lvl)
                layer = [(r, c, tmp.bits[r][c], tmp.lvl[r][c]) for r in range(rows) for c in range(sw) if tmp.bits[r][c]]
                self.map_cache = (key, layer)
            m_rgb, m_lv = pal["map"], pal["map_level"] / 100
            for r, c, bits, lv in self.map_cache[1]:
                cv.bits[r][c] |= bits
                cv.lvl[r][c], cv.fg[r][c] = lv * m_lv, scale(m_rgb, lv * m_lv)

        # rings, spokes, ticks, compass
        for i in range(1, 5):
            cv.circle(cx, cy, R * i / 4, grid, 0.55 if i == 4 else 0.25)
        for d in range(0, 360, 10):
            a = math.radians(d)
            sn, cs = math.sin(a), -math.cos(a)
            ln = 6 if d % 30 == 0 else 3
            cv.line(cx + sn * R, cy + cs * R, cx + sn * (R - ln), cy + cs * (R - ln), grid, 0.6 if d % 30 == 0 else 0.35)
            if d % 30 == 0:
                cv.line(cx, cy, cx + sn * R, cy + cs * R, grid, 0.1)
                lbl = {0: "N", 90: "E", 180: "S", 270: "W"}.get(d, f"{d:03d}")
                lr = int((cy + cs * (R + 5)) / 4)
                lc = cv.col(cx + sn * (R + 6 / kx)) - len(lbl) // 2
                cv.text(lr, lc, lbl, grid if len(lbl) == 1 else scale(grid, 0.5), bold=len(lbl) == 1, limit=sw)
        cv.text(int(cy / 4), cv.col(cx), "+", scale(grid, 0.85))

        # sweep line
        cv.line(cx, cy, cx + math.sin(sweep) * R, cy - math.cos(sweep) * R, pal["sweep"], 1.0)

        # aircraft (trails/vectors clipped to the scope)
        cv.clip_circle = (cx, cy, R)
        k = math.cos(math.radians(home["lat"]))
        self.hits, order, labels = [], [], []
        sweep_deg = math.degrees(sweep)
        ac_sorted = []
        paint = self.cfg.get("paint", False)
        prev, self.prev_sweep = self.prev_sweep, sweep
        step = (sweep - prev) % (2 * math.pi) if prev is not None else None
        live = set()
        for a in snap["aircraft"]:
            x, y = pos(a, t, home)
            if paint:
                # like a real radar: a target only moves when the sweep line passes over it
                live.add(a["hex"])
                crossed = step is None or (math.atan2(x, y) - prev) % (2 * math.pi) <= step
                p = self.painted.get(a["hex"])
                if crossed:
                    p = self.painted[a["hex"]] = (x, y, dict(a))
                elif p is None:
                    continue  # not swept yet
                x, y, a = p
            ac_sorted.append((a, x, y, math.hypot(x, y)))
        if paint:
            for h in [h for h in self.painted if h not in live]:
                del self.painted[h]
        # draw far ones first so near/selected labels win placement
        ac_sorted.sort(key=lambda o: (o[0]["hex"] == self.selected, is_alert(o[0]), -o[3]), reverse=True)
        for a, x, y, dist in ac_sorted:
            if dist > rng * 1.02:
                continue
            order.append((a, dist))
            brg = (math.degrees(math.atan2(x, y)) + 360) % 360
            since = ((sweep_deg - brg) % 360) / 360 * SWEEP_S
            glow = 0.3 + 0.7 * math.exp(-since / (SWEEP_S * 0.45))
            sel, al = a["hex"] == self.selected, is_alert(a)
            col = ALERT if al else pal["aircraft"]
            px, py = cx + x * s, cy - y * s
            trail = a.get("trail") or []
            if sel:  # whole flight so far, then the live points
                t0 = trail[0][0] if trail else float("inf")
                trail = [p for p in self.feed.track(a["hex"]) if p[0] < t0 - 1] + trail
            pts = [(cx + (p[2] - home["lon"]) * 60 * k * s, cy - (p[1] - home["lat"]) * 60 * s) for p in trail] + [(px, py)]
            if self.cfg.get("trails", False) or sel:  # the selected flight always shows where it has been
                t_new, t_old = (ALERT, scale(ALERT, 0.45)) if al else (pal["trail_new"], pal["trail_old"])
                for i in range(1, len(pts)):
                    u = i / len(pts)
                    cv.line(*pts[i - 1], *pts[i], mix(t_old, t_new, u), min(1.0, (0.6 + 0.4 * u) * (1.3 if sel else 1)))
            if self.cfg.get("arrows", True) and a.get("gs") and a.get("track") is not None and alt(a) != "GND":
                # heading arrow out of the nose: ~1 minute of travel, clamped so it stays readable
                r_ = math.radians(a["track"])
                ux, uy = math.sin(r_), -math.cos(r_)
                f = pal.get("arrow_len", 100) / 100  # every arrow the same length; the shared slider scales them all
                L = max(4.0, R * 0.09 * f)
                bx, by = px + ux * 3, py + uy * 3
                tx, ty = px + ux * (L + 3), py + uy * (L + 3)
                a_col = ALERT if al else pal["arrow"]
                lv = min(1.0, (0.55 + 0.45 * glow) * (1.25 if sel else 1))
                cv.mark = True
                cv.line(bx, by, tx, ty, a_col, lv)
                hl = max(3.5, min(6.0, L * 0.35))
                for side in (-1, 1):
                    ang = r_ + math.pi + side * 0.55
                    cv.line(tx, ty, tx + math.sin(ang) * hl, ty - math.cos(ang) * hl, a_col, lv)
                cv.mark = False
            br, bc = int(py / 4), cv.col(px)
            glyph = "◆" if is_mil(a) else "■" if alt(a) == "GND" else "●"
            cv.text(br, bc, glyph, scale(col, glow), bold=True, limit=sw)
            if sel:
                cv.text(br, bc - 1, "[", col, limit=sw)
                cv.text(br, bc + 1, "]", col, limit=sw)
            self.hits.append((a["hex"], bc, br))
            if self.cfg["labels"] or sel:
                labels.append((a, br, bc, ALERT if al else pal["label"], glow, sel))
        # labels after all arrows exist, so they can steer clear of them
        for a, br, bc, col, glow, sel in labels:
            vr = "↑" if (a.get("baro_rate") or 0) > 300 else "↓" if (a.get("baro_rate") or 0) < -300 else " "
            l1 = name(a)
            l2 = f"{short_alt(a)}{vr}{round(a['gs']) if a.get('gs') else ''}"
            w = max(len(l1), len(l2))
            hx = hy = 0.0
            if self.cfg.get("arrows", True) and a.get("track") is not None:
                hx, hy = math.sin(math.radians(a["track"])), -math.cos(math.radians(a["track"]))
            sides = (bc - 1 - w, bc + 2) if hx > 0.3 else (bc + 2, bc - 1 - w)
            rowsets = ((br, br + 1), (br - 1, br)) if hy < -0.3 else ((br - 1, br), (br, br + 1))
            spots = [(rs, lc) for rs in rowsets for lc in sides]
            for (r1, r2), lc in spots:
                if cv.free(r1, lc, w) and cv.free(r2, lc, w):
                    break
            else:
                if not sel:
                    continue
                (r1, r2), lc = spots[0]
            lv = 1.0 if sel else max(0.55, glow)
            cv.text(r1, lc, l1, scale(col, lv), bold=sel, limit=sw)
            cv.text(r2, lc, l2, scale(col, lv * 0.75), limit=sw)
        cv.clip_circle = None
        if bm and self.cfg.get("names", True):
            n_rgb = scale(pal["map"], min(1.0, 0.25 + pal["map_level"] / 100 * 1.6))
            min_pop = 20000 if rng >= 60 else 10000 if rng >= 40 else 4000 if rng >= 25 else 0
            for x, y, ap in bm["airports"]:
                if math.hypot(x, y) < rng * 0.97:
                    r_, c_ = int((cy - y * s) / 4), cv.col(cx + x * s)
                    if cv.free(r_, c_, len(ap) + 2):
                        cv.text(r_, c_, "△ " + ap, n_rgb, limit=sw)
            for x, y, nm, kind, pop in bm["places"]:
                if math.hypot(x, y) > rng * 0.97 or (kind != "city" and pop < min_pop):
                    continue
                r_, c_ = int((cy - y * s) / 4), cv.col(cx + x * s)
                if cv.free(r_, c_, len(nm) + 2):
                    cv.text(r_, c_, "· " + nm, n_rgb, bold=kind == "city", limit=sw)
        # ring distance labels last, only where they don't cover aircraft labels
        for i in range(1, 5):
            v = rng * i / 4
            lbl = (f"{v:g}" if v == int(v) or v < 10 else f"{v:.0f}") + "nm"
            lr = int((cy - R * i / 4 * 0.707) / 4) - 1
            lc = cv.col(cx + R * i / 4 * 0.707) + 1
            if cv.free(lr, lc, len(lbl)):
                cv.text(lr, lc, lbl, scale(grid, 0.5), limit=sw)
        order.sort(key=lambda o: (not is_alert(o[0]), o[1]))
        self.order = order
        if self.selected and not any(a["hex"] == self.selected for a in snap["aircraft"]):
            self.selected = None

        if panel:
            self.panel(cv, sw + 1, rows - 1, snap, t, home)
        if self.edit is not None:
            self.editor(cv, sw + 1 if panel else 1, cols, rows)
        self.status(cv, cols, rows, snap)
        return cv.render()

    # ---------------------------------------------------------- colour editor
    def editor(self, cv, x0, cols, rows):
        W = min(PANEL_W, cols - x0)
        raw, pal, rgb = self.raw_palette(), self.pal, self.pal["text"]
        over = self.cfg.get("colors") or {}
        lines = len(FIELDS) + 9
        y0 = max(0, min(1, rows - 1 - lines))
        boxbg = (10, 10, 10)
        for r in range(y0, min(rows - 1, y0 + lines)):
            for c in range(x0, x0 + W):
                cv.txt[(r, c)] = (" ", None, False)
                cv.bg[r][c] = boxbg
        dim = scale(rgb, 0.55)
        row = y0

        def put(c, s, col=rgb, bold=False):
            cv.text(row, x0 + 1 + c, s[: W - 2 - c], col, bold, limit=x0 + W)

        put(0, "COLOURS", rgb, True)
        put(9, f"theme: {self.cfg['theme']}" + (" + custom" if over else ""), dim)
        row += 2
        for i, (k, label, kind) in enumerate(FIELDS):
            cur = i == self.edit["i"]
            put(0, ("▸ " if cur else "  ") + label, rgb if cur else dim, cur)
            v = raw[k]
            if kind == "color":
                for j in range(4):
                    cv.bg[row][x0 + 19 + j] = pal[k]
                txt = ("#" + self.edit["hex"] + "_") if cur and self.edit["hex"] is not None else v
                put(23, txt, rgb if cur else dim, cur)
            else:
                n = 10
                fill_ = round(v / (100 if kind == "pct" else 360) * n)
                put(18, "▮" * fill_ + "▯" * (n - fill_), rgb if cur else dim)
                put(29, f"{v}%" if kind == "pct" else f"{v}°", rgb if cur else dim, cur)
            if k in over:
                put(W - 4, "*", dim)
            row += 1
        # live gradient preview of the wake, as it blends over the background
        row += 1
        put(0, "wake", dim)
        f_bg = mix(self.term_bg, pal["fill"], pal["fill_opacity"] / 100) if self.cfg.get("fill", True) else self.term_bg
        n = W - 9
        for j in range(n):
            u = j / (n - 1)
            a = pal["wake_opacity"] / 100 * (1 - u) ** 1.2
            cv.bg[row][x0 + 6 + j] = mix(f_bg, mix(pal["wake_front"], pal["wake_back"], u ** 0.6), a)
        row += 1
        put(0, "trail", dim)
        for j in range(n):
            cv.txt[(row, x0 + 6 + j)] = ("━", mix(pal["trail_old"], pal["trail_new"], j / (n - 1)), True)
        row += 2
        if self.edit["hex"] is not None:
            put(0, "type hex · enter apply · esc cancel", dim)
        else:
            put(0, "↑↓ pick · ←→ adjust · , . dark/light", dim)
            row += 1
            put(0, "enter type hex · r reset · R reset all", dim)
            row += 1
            put(0, "t theme · c / esc close", dim)

    def editor_key(self, tok):
        e = self.edit
        k, _, kind = FIELDS[e["i"]]
        colors = self.cfg.setdefault("colors", {})
        if e["hex"] is not None:  # typing a hex code
            if tok in ("enter",):
                h = e["hex"]
                if len(h) in (3, 6):
                    colors[k] = rgb2hex(hex2rgb(h))
                    self.save()
                e["hex"] = None
            elif tok == "esc":
                e["hex"] = None
            elif tok in ("\x7f", "\x08"):
                e["hex"] = e["hex"][:-1]
            elif len(tok) == 1 and tok.lower() in "0123456789abcdef" and len(e["hex"]) < 6:
                e["hex"] += tok.lower()
            return
        cur = self.raw_palette()[k]
        if tok == "up":
            e["i"] = (e["i"] - 1) % len(FIELDS)
        elif tok == "down" or tok == "\t":
            e["i"] = (e["i"] + 1) % len(FIELDS)
        elif tok in ("left", "right", "sleft", "sright", ",", ".", "<", ">"):
            d = 1 if tok in ("right", "sright", ".", ">") else -1
            if kind == "pct":
                colors[k] = max(0, min(100, cur + d * (1 if tok.startswith("s") else 5)))
            elif kind == "deg":
                colors[k] = max(10, min(360, cur + d * (5 if tok.startswith("s") else 15)))
            else:
                import colorsys
                h, sat, v = colorsys.rgb_to_hsv(*[x / 255 for x in hex2rgb(cur)])
                if tok in (",", ".", "<", ">", "sleft", "sright"):
                    v = max(0.0, min(1.0, v + d * 0.06))
                else:
                    h = (h + d * 10 / 360) % 1
                    if sat < 0.05:  # greys have no hue: give them some colour to rotate
                        sat = 0.6
                colors[k] = rgb2hex([round(x * 255) for x in colorsys.hsv_to_rgb(h, sat, v)])
            self.save()
        elif tok == "enter" and kind == "color":
            e["hex"] = ""
        elif tok == "r":
            colors.pop(k, None)
            self.save()
        elif tok == "R":
            colors.clear()
            self.save()
        elif tok == "t":
            self.next_theme()
        elif tok in ("c", "esc"):
            self.edit = None

    def next_theme(self):
        names = list(THEMES)
        self.cfg["theme"] = names[(names.index(self.cfg["theme"]) + 1) % len(names)] if self.cfg["theme"] in names else "green"
        self.save()
        if self.cfg.get("colors"):
            self.flash = (time.time() + 3, "custom colours still on top — c then R to clear")

    def panel(self, cv, x0, h, snap, t, home):
        rgb, dim = self.rgb, scale(self.rgb, 0.55)
        W = PANEL_W - 1
        for r in range(h):
            cv.text(r, x0 - 1, "│", scale(rgb, 0.3))
        row = [0]

        def put(s, col=rgb, bold=False, c=0):
            cv.text(row[0], x0 + 1 + c, s[: W - c], col, bold)

        def nl(n=1):
            row[0] += n

        put(time.strftime("%H:%M:%S"), rgb, True)
        cnt = f"{len(self.order)} TGT · {self.cfg['range']}NM"
        put(cnt, dim, c=W - len(cnt))
        nl()
        put((home.get("name") or "HOME"), dim)
        nl(2)

        # "nearest" means nearest in the air; planes on the ground still show on the scope and in the list
        air = next((a for a, _ in self.order if alt(a) != "GND"), None)
        focus = next((a for a in snap["aircraft"] if a["hex"] == self.selected), None) or air
        if not focus:
            put("NOTHING IN THE AIR NEARBY" if self.order else "NO TARGETS IN RANGE", dim)
            nl(2)
        else:
            a = focus
            al = is_alert(a)
            put(name(a), ALERT if al else rgb, True)
            if al:
                put(f"⚠ {a.get('squawk', '')}", ALERT, True, c=len(name(a)) + 2)
            elif not self.selected:
                put("NEAREST", dim, c=W - 7)
            nl()
            rt = self.feed.route(a.get("flight"), a.get("lat"), a.get("lon"), a.get("track"))
            ap = lambda p: p.get("iata_code") or p.get("icao_code") or "?"
            doubt = bool(rt and rt.get("origin") and rt.get("plausible") is False)
            if rt and rt.get("origin"):
                put(f"{ap(rt['origin'])} → {ap(rt['destination'])}" + ("  ?" if doubt else ""), dim if doubt else rgb, not doubt)
                if doubt:
                    nl()
                    put("route on file doesn't match position", dim)
            elif a.get("flight") and rt is None:
                put("looking up route…", dim)
            else:
                put("no route on file", dim)
            nl(2)

            def place(p):
                city = p.get("municipality") or p.get("name") or ""
                return f"{ap(p)} {city}"
            x, y = pos(a, t, home)
            d, b = math.hypot(x, y), (math.degrees(math.atan2(x, y)) + 360) % 360
            vr = f"  {a['baro_rate']:+,} fpm" if a.get("baro_rate") else ""
            has_rt = bool(rt and rt.get("origin"))
            rows_ = [
                ("FROM", place(rt["origin"]) if has_rt else "—"),
                ("TO", place(rt["destination"]) if has_rt else "—"),
                ("TYPE", a.get("desc") or a.get("t") or "—"),
                ("OPER", rt["airline"]) if rt and rt.get("airline") else ("OWNER", a["ownOp"]) if a.get("ownOp") else None,
                ("REG", f"{a.get('r') or '—'}  {a['hex'].upper()}"),
                ("ALT", fmt_alt(a) + vr),
                ("SPD", f"{round(a['gs']) if a.get('gs') else '—'} kt  HDG {round(a['track']):03d}" if a.get("track") is not None else f"{round(a['gs']) if a.get('gs') else '—'} kt"),
                ("POS", f"{d:.1f} nm {COMPASS[round(b / 22.5) % 16]} {round(b):03d}°"),
                ("SQWK", a.get("squawk") or "—"),
            ]
            for kv in filter(None, rows_):
                put(kv[0], dim)
                put(str(kv[1]), dim if doubt and kv[0] in ("FROM", "TO") else rgb, c=6)
                nl()
        nl()
        put("─" * W, scale(rgb, 0.3))
        nl()
        fh = focus["hex"] if focus else None
        for a, d in self.order:
            if row[0] >= h:
                break
            col = ALERT if is_alert(a) else rgb if a["hex"] == fh else scale(rgb, 0.8)
            mark = "▸" if a["hex"] == fh else " "
            put(f"{mark}{name(a):<9.9}", col, a["hex"] == fh)
            put(f"{(a.get('t') or ''):<5.5}", dim, c=11)
            put(f"{short_alt(a):>4}", col, c=W - 13)
            put(f"{d:>6.1f}", dim, c=W - 7)
            nl()

    def status(self, cv, cols, rows, snap):
        rgb = self.rgb
        err = self.feed.err
        left = f" ⚠ {err}" if err else f" FEED {(snap.get('source') or '').upper()}"
        if time.time() < self.flash[0]:
            left += f"  ·  {self.flash[1]}"
        keys = "+/- range · S sync · r sweep paint · v arrows · h trails · m map · M names · c colours · g fill · b bold · [ ] shape · t theme · l labels · p panel · tab select · q quit "
        cv.text(rows - 1, 0, left[: cols], ALERT if err else scale(rgb, 0.5))
        if cols - len(left) > len(keys) + 2:
            cv.text(rows - 1, cols - len(keys), keys, scale(rgb, 0.4))

    def click(self, col, row):
        best, bd = None, 4.0
        for hx, c, r in self.hits:
            d = math.hypot(c - col, (r - row) * self.aspect())
            if d < bd:
                best, bd = hx, d
        self.selected = best

    def key(self, buf):
        """Handle input bytes; returns False to quit."""
        i = 0
        while i < len(buf):
            if buf.startswith(b"\x1b[<", i):
                j = i + 3
                while j < len(buf) and buf[j] not in b"Mm":
                    j += 1
                try:
                    btn, mc, mr = (int(v) for v in buf[i + 3:j].decode().split(";"))
                    if j < len(buf) and buf[j] == ord("M"):
                        if btn == 0:
                            self.click(mc - 1, mr - 1)
                        elif btn == 64:
                            self.zoom(-1)
                        elif btn == 65:
                            self.zoom(1)
                except ValueError:
                    pass
                i = j + 1
                continue
            if buf.startswith(b"\x1b]11;", i):  # background colour reply: ESC]11;rgb:RRRR/GGGG/BBBB (BEL or ST)
                j = i + 5
                while j < len(buf) and buf[j] not in (7, 0x1b):
                    j += 1
                try:
                    spec = buf[i + 5:j].decode()
                    if spec.startswith("rgb:"):
                        self.term_bg = tuple(int(h[:2], 16) for h in spec[4:].split("/"))
                except ValueError:
                    pass
                i = j + (2 if j < len(buf) and buf[j] == 0x1b else 1)
                continue
            if buf.startswith(b"\x1b[6;", i):
                j = buf.find(b"t", i)
                if j > 0:
                    try:
                        _, h, w = buf[i + 2:j].decode().split(";")
                        if int(w) and int(h):
                            self.cell_px = (int(w), int(h))
                    except ValueError:
                        pass
                    i = j + 1
                    continue
            seqs = {b"\x1b[1;2C": "sright", b"\x1b[1;2D": "sleft", b"\x1b[A": "up", b"\x1b[B": "down",
                    b"\x1b[C": "right", b"\x1b[D": "left", b"\x1b[Z": "btab", b"\x1bOA": "up", b"\x1bOB": "down",
                    b"\x1bOC": "right", b"\x1bOD": "left"}
            hit = next((k for k in seqs if buf.startswith(k, i)), None)
            if hit:
                tok = seqs[hit]
                i += len(hit)
            else:
                ch = chr(buf[i])
                i += 1
                tok = {"\r": "enter", "\n": "enter", "\x1b": "esc"}.get(ch, ch)
            if tok == "\x03" or (tok in "qQ" and not (self.edit and self.edit["hex"] is not None)):
                return False
            if self.edit is not None:
                self.editor_key(tok)
                continue
            if tok in ("up", "btab"):
                self.cycle(-1)
                continue
            if tok == "down":
                self.cycle(1)
                continue
            if tok in ("left", "right", "sleft", "sright", "enter"):
                continue
            ch = "\x1b" if tok == "esc" else tok
            if ch == "c":
                self.edit = {"i": 0, "hex": None}
            elif ch in "+=":
                self.zoom(1)
            elif ch in "-_":
                self.zoom(-1)
            elif ch == "t":
                self.next_theme()
            elif ch == "[":
                self.nudge(-0.05)
            elif ch == "]":
                self.nudge(0.05)
            elif ch == "0":
                self.nudge(0)
            elif ch == "S":
                self.cfg["sync"] = not self.cfg.get("sync", True)
                self.cfg["pushed_ver"] = 0  # re-adopt the shared profile when sync is turned back on
                self.save()
                self.flash = (time.time() + 4, "sync " + ("ON - following the shared settings" if self.cfg["sync"] else "off - this terminal keeps its own settings"))
            elif ch == "r":
                self.cfg["paint"] = not self.cfg.get("paint", False)
                self.painted, self.prev_sweep = {}, None
                self.save()
                self.flash = (time.time() + 3, "sweep paint " + ("ON - targets update as the sweep passes" if self.cfg["paint"] else "off"))
            elif ch == "v":
                self.cfg["arrows"] = not self.cfg.get("arrows", True)
                self.save()
            elif ch == "h":
                self.cfg["trails"] = not self.cfg.get("trails", False)
                self.save()
            elif ch == "m":
                self.cfg["map"] = not self.cfg.get("map", True)
                self.save()
            elif ch == "M":
                self.cfg["names"] = not self.cfg.get("names", True)
                self.save()
            elif ch == "g":
                self.cfg["fill"] = not self.cfg.get("fill", True)
                self.save()
            elif ch == "b":
                self.cfg["bold"] = not self.cfg.get("bold", True)
                self.save()
            elif ch == "l":
                self.cfg["labels"] = not self.cfg["labels"]
                self.save()
            elif ch == "p":
                self.cfg["panel"] = not self.cfg["panel"]
                self.save()
            elif ch in "\tnj":
                self.cycle(1)
            elif ch in "Nk":
                self.cycle(-1)
            elif ch == "\x1b":
                self.selected = None
        return True


def main():
    cfg = {"range": 25, "theme": "green", "labels": True, "panel": True}
    try:
        with open(CFG_PATH) as f:
            cfg.update(json.load(f))
    except (OSError, ValueError):
        pass
    ap = argparse.ArgumentParser(description="Terminal flight radar")
    ap.add_argument("url", nargs="?", default=os.environ.get("RADAR_URL", "http://localhost:8097"))
    ap.add_argument("--range", type=float, choices=RANGES, metavar="NM")
    ap.add_argument("--theme", choices=list(THEMES))
    ap.add_argument("--no-panel", action="store_true")
    ap.add_argument("--no-labels", action="store_true")
    ap.add_argument("--no-sync", action="store_true", help="don't follow/share the cross-device settings profile")
    ap.add_argument("--light", action="store_true", help="thin/dim style instead of bold")
    ap.add_argument("--no-fill", action="store_true", help="no tinted background inside the scope")
    ap.add_argument("--no-map", action="store_true", help="hide basemap roads")
    ap.add_argument("--no-arrows", action="store_true", help="hide heading arrows")
    ap.add_argument("--paint", action="store_true", help="real-radar mode: targets only update when the sweep passes them")
    ap.add_argument("--trails", action="store_true", help="show position-history trails")
    ap.add_argument("--no-names", action="store_true", help="hide town/airport names")
    ap.add_argument("--color", action="append", default=[], metavar="KEY=VALUE",
                    help="override a colour, e.g. wake_front=#ff0080 wake_opacity=35 (keys: " + ", ".join(f[0] for f in FIELDS) + ")")
    ap.add_argument("--aspect", type=float, help="terminal cell height/width (default: auto-detect, else 2.0)")
    args = ap.parse_args()
    if args.range:
        cfg["range"] = int(args.range)
    if args.theme:
        cfg["theme"] = args.theme
    if args.no_panel:
        cfg["panel"] = False
    if args.no_labels:
        cfg["labels"] = False
    for kv in args.color:
        k, _, v = kv.partition("=")
        kind = next((f[2] for f in FIELDS if f[0] == k), None)
        if not kind:
            sys.exit(f"unknown colour key {k!r}; choose from: " + ", ".join(f[0] for f in FIELDS))
        cfg.setdefault("colors", {})[k] = rgb2hex(hex2rgb(v)) if kind == "color" else int(v)
    if args.no_fill:
        cfg["fill"] = False
    if args.paint:
        cfg["paint"] = True
    if args.no_arrows:
        cfg["arrows"] = False
    if args.trails:
        cfg["trails"] = True
    if args.no_map:
        cfg["map"] = False
    if args.no_names:
        cfg["names"] = False
    if args.light:
        cfg["bold"] = False
    if args.aspect:
        cfg["aspect"] = args.aspect

    if not sys.stdin.isatty():
        sys.exit("radar needs an interactive terminal")
    app = App(Feed(args.url.rstrip("/")), cfg)
    app.locked = {k for k, given in (("range", args.range), ("theme", args.theme), ("paint", args.paint),
                                     ("arrows", args.no_arrows), ("trails", args.trails), ("map", args.no_map),
                                     ("names", args.no_names), ("labels", args.no_labels), ("fill", args.no_fill)) if given}
    if args.no_sync:
        cfg["sync"] = False
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    out = sys.stdout

    def restore(*_):
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
        out.write("\x1b[0m\x1b[?1000l\x1b[?1006l\x1b[?25h\x1b[?1049l")
        out.flush()

    signal.signal(signal.SIGTERM, lambda *_: (restore(), sys.exit(0)))
    try:
        tty.setcbreak(fd)
        app.fd = fd
        out.write("\x1b[?1049h\x1b[?25l\x1b[?1000h\x1b[?1006h\x1b[2J\x1b[16t\x1b]11;?\x07")
        while True:
            t0 = time.time()
            cols, rows = shutil.get_terminal_size()
            out.write(app.frame(cols, rows))
            out.flush()
            while True:
                left = 1 / FPS - (time.time() - t0)
                r, _, _ = select.select([fd], [], [], max(0, left))
                if r:
                    if not app.key(os.read(fd, 1024)):
                        return
                if left <= 0:
                    break
    except KeyboardInterrupt:
        pass
    finally:
        restore()


if __name__ == "__main__":
    main()
