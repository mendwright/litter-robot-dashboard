# Litter-Robot 5 Dashboard

A self-hosted monitoring + cat-health dashboard for the **Litter-Robot 5 / 5 Pro**,
built on [`pylitterbot`](https://github.com/natekspencer/pylitterbot).

This is an **LR5 adaptation** of [sunitc-berk/Litter-Robot-Dashboard](https://github.com/sunitc-berk/Litter-Robot-Dashboard)
(which targets the LR4). Huge thanks to that project for the original concept and the
dashboard design. The LR5 exposes a different, richer data model, so the data pipeline
was rewritten and a few things were added on top — see **Differences from the LR4 original**.

> Runs entirely on your own machine. Your Whisker login lives only in a local `.env`;
> nothing leaves your network except the calls `pylitterbot` makes to Whisker's own API.

## What it shows

- **Robot status** — litter level, waste-drawer fill, lifetime cycles, filter-due, firmware.
- **Per-cat health** — visit frequency, weight trend, and a **urine/feces split** (from the
  LR5's Waste-ID sensor), with day/30-day/all ranges.
- **Visit timeline** — a day/night strip of every visit, colored per cat.
- **Review & Confirm** — the part that makes the data trustworthy (below).

## How attribution works (and why it's better than the app)

Whisker attributes visits two different, often-disagreeing ways: the **scale** (weight
guessing — easily confuses two similarly-sized cats) and the **camera PawPrint** (vision
ID — much better). This dashboard resolves each visit by signal quality:

**your confirmation → weight-veto → camera PawPrint → scale guess**

- **Camera PawPrint** is joined to each scale visit by nearest clip in time and preferred
  over the scale's weight guess.
- **Weight-veto** (optional, `PET_WEIGHT_VETO`) rejects an attribution the weight rules out
  — e.g. an 8-lb cat tagged on an 11-lb visit.
- **Review & Confirm** — every visit has a 🎥 button that plays the actual camera clip
  inline; tap the real cat (or *Can't tell* / *Not a real visit*) and your call is saved as
  an override that wins over everything and persists across pulls. **Note:** Whisker's API
  does **not** expose corrections you make in their app, so corrections are kept here instead.

Each visit wears a badge — 📷 camera · scale guess · ⚖ weight ruled out · ✓ you confirmed —
so you always know how much to trust it.

## Run it

You need Docker and a Whisker (Litter-Robot) account.

```bash
git clone <this repo> && cd litter-robot-5-dashboard
cp .env.example .env          # then edit in your Whisker login
docker compose up -d --build
```

Open **http://localhost:8847**. It pulls from Whisker hourly (`COLLECT_INTERVAL_SEC`) and
persists CSV logs + the generated page under `./data`.

### Config (env)

| var | meaning |
|-----|---------|
| `WHISKER_USERNAME` / `WHISKER_PASSWORD` | your Whisker login (in `.env`) |
| `COLLECT_INTERVAL_SEC` | seconds between pulls (default 3600) |
| `PET_WEIGHT_VETO` | optional `{"Name": maxLb}` to veto impossible weights |
| `CAM_MATCH_WINDOW_SEC` | clip↔visit match window (default 180) |
| `CAMERA_DAYS` | how many recent days of camera clips to pull per run (default 5) |

## Layout

```
docker-compose.yml      build + run (port 8847)
.env                    your Whisker login (gitignored)
app/
  collector.py          pull Whisker -> CSV logs -> render dashboard.html
  serve.py              static server + hourly collect + /api (clip, confirm)
  template.html         dashboard UI (Chart.js, dark mode, ranges, review panel)
  chart.umd.min.js      vendored Chart.js (no CDN)
  hls.min.js            vendored hls.js (in-browser clip playback)
  overrides.json        seed for your manual attribution overrides
  Dockerfile, requirements.txt
```

## Differences from the LR4 original

- Robot is a `LitterRobot5` (not `LitterRobot4`); fault/attribute names differ.
- `get_insight()` is not implemented on LR5 — cycle history is derived from `get_activities()`.
- `get_activities()` returns far more per visit: `petIds`, `wasteType` (Urine/Feces),
  `petWeight`, `wasteWeight`, `duration`.
- Added: **camera-PawPrint attribution**, the **weight-veto**, the **Review & Confirm**
  flow with inline clip playback, and a manual-override truth layer.
- Dockerized; logs/page persist to a mounted `./data`.

## Credit & license

Forked from / inspired by **[sunitc-berk/Litter-Robot-Dashboard](https://github.com/sunitc-berk/Litter-Robot-Dashboard)**
(MIT). Original copyright retained in `LICENSE`. LR5 adaptation released under the same MIT terms.
