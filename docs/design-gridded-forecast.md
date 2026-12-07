# Design: JMA's gridded forecast (天気分布予報) as an hourly-forecast source

Status: **proposal, no code yet**. Written 8 Dec 2026 (JST). Tracking: weekly scan of 6 Dec 2026, item (b)5.

## Why

The weather entity's hourly forecast comes from Open-Meteo's JMA endpoint (`api.open-meteo.com/v1/jma`, model
`jma_msm`). That makes a free third-party API, with its own terms and outages, the only source for one of the
integration's main features. JMA publishes its own gridded forecast (天気分布予報, "wdist") as map tiles and GeoJSON,
the same family of files the integration already reads for the nowcast, キキクル and the rain outlook.
tsukumot/ha_jma_pinpoint_weather (MIT, v0.5.0 pushed 4 Dec 2026) reads it for its hourly forecast.

## What JMA publishes (checked 8 Dec 2026, about 05:00 JST)

Read through a fetch tool that summarises pages, not byte for byte. JMA refuses direct requests from this sandbox
(HTTP 403 at the proxy), so no sample file could be saved as a test fixture. Everything below needs checking against
saved files before code relies on it.

- **Frame list** `https://www.jma.go.jp/bosai/jmatile/data/wdist/targetTimes.json`: 11 rows, one `basetime`
  (`20261207080000`, that is 17:00 JST), `member` always `none`, `validtime` every 3 hours from +1 h to +31 h
  (09 UTC on 7 Dec to 15 UTC on 8 Dec).
- **Elements per row:** `wm` (weather), `r3` (3-hour precipitation), `s3` (3-hour snowfall), `temp` and `temp_point`
  (temperature), each with a `*_nd` no-data mask. Two rows also carry `max_temp`/`max_temp_point` or
  `min_temp`/`min_temp_point`. The first row carries temperature only.
- **Tiles** `…/wdist/{basetime}/none/{validtime}/surf/{element}/{z}/{x}/{y}.png`. tsukumot reads z8.
- **Temperature points** `…/surf/temp_point/data.geojson`: a FeatureCollection of `Point`s on a regular grid of about
  0.0625° longitude × 0.05° latitude (about 5 km), with large gaps (sea). `properties.value` is a string of whole
  degrees, for example `"-3"`. The file is large: the fetch tool read 100,000 of 120,000 characters, and more than
  900 features, for the northern edge alone. The full size is **unknown**.
- **Not checked:** how many runs a day there are (17:00 JST is the only one seen); the size of a temp_point file; the
  palettes of `wm`, `r3` and `s3`. tsukumot's palettes are a starting point. Its rain-radar yellow is 5 off the live
  colour, so they are not exact.

## What it can and cannot replace

| Hourly field (Open-Meteo today) | wdist | Note |
|---|---|---|
| condition | `wm` tile: sunny, cloudy, rain, sleet, snow | Five classes. No partly-cloudy, no thunder, no night: day/night would come from the sun, as now |
| temperature | `temp_point` GeoJSON, nearest grid point | Whole degrees. Or the `temp` tile, which only gives bands |
| precipitation | `r3` tile, band per 3 hours | A band, not an amount: the upper bound, as the nowcast sensors do |
| snowfall | `s3` tile | Open-Meteo's MSM gives none today, so this would be new |
| wind, humidity, cloud cover, dew point, apparent temperature | none | Stay with Open-Meteo, or are left out |
| step / horizon | 3 hours / about 30 hours | Open-Meteo: 1 hour / 3 days |

**INFERENCE:** wdist cannot replace Open-Meteo outright. It is 3-hourly, about 30 hours ahead, and has no wind or
humidity. It can (a) keep the hourly forecast alive when Open-Meteo fails, and (b) give a JMA-only option for users
who want no third-party API.

## Proposal

1. **`parse_wdist.py`** (no HA imports, like the other parsers):
   - `wdist_frames(targetTimes)` lists, per validtime, the newest basetime and its elements.
   - `wm_at`, `r3_at`, `s3_at` read the 3×3 block at the place, through `tile_block`. Unknown colours make the value
     None, never a default (the rule the storm sensors use, ha-jma #21).
   - `temp_at(geojson, lat, lon)` finds the nearest grid point. Because the grid is regular, compute the point's
     index directly rather than search every feature, and cache the index per entry. If the nearest point is more
     than one cell away (sea, a gap), give None.
2. **`GriddedForecastCoordinator`**: polls `targetTimes.json` every 30 minutes, and fetches tiles and temp_point only
   when the basetime changes. Each frame keeps its own last good value, as the map layers do (`LastGood`). Shared
   files go through the integration's existing 30-second sharing, so several entries fetch a file once.
3. **Weather entity**, with an option **Hourly forecast source** that takes three values:
   - `open_meteo`: today's behaviour, and the default.
   - `auto`: Open-Meteo, and the JMA rows when Open-Meteo has failed for longer than `HEALTH_HOURLY_MAX_AGE`.
   - `jma`: JMA rows only, every 3 hours, for about 30 hours, with no Open-Meteo request at all.

   Attribution follows the source in use.
4. **Feed health**: in `jma` mode, a `gridded` feed replaces `hourly`.
5. **Diagnostics**: the basetime and the frames read. The grid point's coordinates are redacted like the entry's
   own location (`diagnostics.py` TO_REDACT).

## Costs and risks

- **Requests:** about 30 tiles per run (10 frames × 3 elements, z8, one tile each), plus 11 temp_point files. The
  GeoJSON is the open question. If each file is a few MB, 11 a run is too much: read only the frames the forecast
  shows, or use the `temp` tile bands instead. **Measure this first.**
- **Palettes:** unverified, as above. They are what makes the conditions right or wrong.
- **3-hourly rows in an "hourly" forecast:** Home Assistant doesn't enforce the spacing, but some cards draw one
  column per row. The JMA rows would come only in `auto`/`jma` mode, and the README would say so.
- **Weekly-file mismatch:** the daily forecast stays on JMA's forecast file. Nothing changes there.

## Plan and effort

| Step | Effort (INFERENCE) |
|---|---|
| 0. Save fixtures from a machine that reaches JMA: targetTimes, one frame of `wm`/`r3`/`s3` at z8 for two places (Tokyo, Sapporo, in snow), a temp_point file; measure the sizes; take the palettes from JMA's own map legend | 1 h, needs a JMA-reachable shell |
| 1. `parse_wdist.py` + parser tests | 0.5 day |
| 2. Coordinator, health, diagnostics + tests | 1 day |
| 3. Option and weather-entity merge (`auto` first, then `jma`) + translations + README | 1 day |
| 4. Hostile review, a week of `auto` on the live system, then release | — |

## Decisions for Gchan

1. Default stays `open_meteo`, with `auto` and `jma` as opt-in? (Recommended: yes. Make `auto` the default after a
   month without trouble.)
2. In `jma` mode, should wind and humidity be left out, or still taken from Open-Meteo? (Recommended: left out. The
   point of the mode is no third-party API.)
3. Step 0 needs a shell that can reach jma.go.jp, which this sandbox can't. Your PC, or the Unraid server, is enough.
