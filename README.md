# Desktop Flight Radar

A retro radar console that shows live aircraft overhead, built from an old tablet and a 3D-printed enclosure.

![The finished console](docs/photo.jpg)

A small server (Python, in Docker) collects live aircraft positions for your area. Any device with a web browser can show the radar: an old tablet, a spare phone, a monitor, a Raspberry Pi. Put it on a desk, a shelf, or a wall. Everything is set up from a web editor, so you never have to touch the display itself.

| Green | Zoomed in | Real radar | Blue |
|---|---|---|---|
| ![](docs/screenshots/scope-1-green.png) | ![](docs/screenshots/scope-2-green-zoomed.png) | ![](docs/screenshots/scope-3-real-radar.png) | ![](docs/screenshots/scope-4-blue.png) |

## Features

- Live aircraft from free community ADS-B networks ([adsb.fi](https://adsb.fi), with [adsb.lol](https://adsb.lol) as a backup). No account or API key needed.
- An info panel for the nearest plane: callsign, aircraft type, registration, operator, altitude, speed, heading, and route when available.
- Tap a plane to track it, or track any flight by its ticket number (AA5486), callsign or tail number, even far outside your area. The map follows it around.
- Zoom from 3 to 60 nautical miles.
- A rotating sweep, with an optional "real radar" mode where blips only update when the sweep passes over them.
- Fully customizable: colours, themes, plane icons or classic blips, map styles (water, roads, satellite, CARTO, FAA VFR sectionals), road detail, plane and label size, heading arrows, trails, metric or aviation units.
- Presets: save a look and apply it with one click.
- A night mode that dims the screen on a schedule.
- Faceplate mode: line the scope and info panel up with the holes in a 3D-printed front panel, adjustable pixel by pixel.
- Run several displays from one server, each with its own settings.
- A terminal version: `curl -o radar http://YOUR-SERVER:8097/tui && python3 radar http://YOUR-SERVER:8097`

## What you need

- A computer to run the server: a home server, a Raspberry Pi, or any machine with [Docker](https://docs.docker.com/get-docker/).
- A display device with a web browser. On Android tablets, [Fully Kiosk Browser](https://www.fully-kiosk.com/) works well for keeping the page full screen and the screen awake.
- Optional: a [Flightradar24 API](https://fr24api.flightradar24.com/) key for more reliable routes (origin and destination). Without one, routes come from free databases, which are sometimes out of date.

## Install

```bash
git clone https://github.com/TheeBobbyWasabi/desktop-flight-radar.git
cd desktop-flight-radar
cp docker-compose.example.yml docker-compose.yml
mkdir -p data
# edit docker-compose.yml: set your time zone (and your location, or set it later in the editor)
docker compose up -d --build
```

Then open these in a browser, where `YOUR-SERVER` is the IP address or name of the machine running it:

| Page | What it is |
|---|---|
| `http://YOUR-SERVER:8097/` | The editor, with a live preview. Set your location, look and display options here. |
| `http://YOUR-SERVER:8097/wall` | The display itself. Open this on the tablet. |
| `http://YOUR-SERVER:8097/radar` | A full-screen radar with a flight list, for a computer. |

Changes made in the editor show up on the display within a second, and the display reloads itself when you update the server.

To update later:

```bash
git pull
docker compose up -d --build
```

## Your own ADS-B receiver (optional)

If you run a receiver with readsb or tar1090, the radar can combine it with the online sources. Set `RADAR_LOCAL_URL` in `docker-compose.yml` to its `aircraft.json`, for example `http://YOUR-RECEIVER/data/aircraft.json`, then run `docker compose up -d`. The server must be able to reach that address. When both see the same plane, the newest position is shown, and if one source is down the other keeps working.

## Security

There is no login. Anyone who can reach the server can change its settings and see your API keys' status (the keys themselves are never sent to the browser). Keep it on your home network. If you want to reach it from outside, put it behind something that adds a login, such as Cloudflare Access or a VPN.

## The enclosure

The 3D-printable enclosure is in [`enclosure/`](enclosure/). It was designed around a 10.8" Huawei MediaPad M5 Pro, so other tablets may need changes.

## Data sources and credits

- Aircraft positions: [adsb.fi](https://adsb.fi), with [adsb.lol](https://adsb.lol) as a backup
- Aircraft and route info: [adsbdb](https://www.adsbdb.com), [VRS standing data](https://github.com/vradarserver/standing-data), and optionally [Flightradar24](https://fr24api.flightradar24.com/)
- Aircraft photos: [Planespotters.net](https://www.planespotters.net)
- Maps: [OpenFreeMap](https://openfreemap.org) and [OpenStreetMap](https://www.openstreetmap.org/copyright) contributors, [CARTO](https://carto.com/attributions), [Esri](https://www.esri.com), FAA VFR charts
- Airports: [OurAirports](https://ourairports.com)
- Place search: [Nominatim](https://nominatim.org)
- The "radar blue" map and "clear" style were inspired by [FlightScnr](https://github.com/yashmulgaonkar/FlightScnr) by yashmulgaonkar (ideas only, no code copied)

Please respect these services' usage limits. They are free because people run them for the community.

## License

The software is licensed under the [PolyForm Noncommercial License 1.0.0](LICENSE). You're free to use, change and share it for personal and other noncommercial purposes. Selling it, or selling devices that run it, is not allowed without permission.

The enclosure files are licensed separately; see [`enclosure/`](enclosure/).
