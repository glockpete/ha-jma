# Design: JMA's own 3-hourly forecast as an hourly-forecast source

Status: **proposal, no code yet**. Written 8 Dec 2026 (JST), revised the same day after a hostile review. Tracking:
weekly scan of 6 Dec 2026, item (b)5 ("JMA's 5 km gridded forecast").

## Why

The weather entity's hourly forecast comes from Open-Meteo's JMA endpoint (`api.open-meteo.com/v1/jma`, model
`jma_msm`). That makes one free third-party API, with its own terms and outages, the only source for a main feature.
JMA publishes its own 3-hourly forecast, in two forms, from the same server the integration already reads.

## What JMA publishes

All checked on 8 Dec 2026 at about 05:00 JST, through a fetch tool that summarises pages, not byte for byte. JMA
refuses direct requests from the sandbox this was written in (HTTP 403 at the proxy), so no sample could be saved as a
test fixture. **Step 0 below saves real files before any code relies on this.**

### A. 地域時系列予報 (area time series), `…/bosai/jmatile/data/wdist/VPFD/{class10}.json`

One small JSON per forecast area. The config entry already stores `class10`. Checked for 130010 (Tokyo):
- `reportDateTime` `2026-12-08T05:00:00+09:00`.
- `areaTimeSeries`: 14 three-hourly periods (`timeDefines` with `dateTime` and `duration`, from 06:00 today to
  21:00 tomorrow). Each period has a `weather` text such as `くもり` or `晴れ`, and a `wind` value
  (`{"direction":"北","speed":2,"range":"3 5"}`).
- `pointTimeSeries`: one station (東京) with 15 `temperature` values at those times, plus `maxTemperature` and
  `minTemperature`.

This needs no palette and no tile, and it includes wind. But the weather and wind are for the whole area, and the
temperature is for the area's main station, not the home.

### B. 天気分布予報 (gridded forecast), `…/bosai/jmatile/data/wdist/`

- `targetTimes.json` had 11 rows from one run (basetime 17:00 JST), validtimes every 3 h from +1 h. The elements
  are `wm` (weather), `r3` (3-h precipitation), `s3` (3-h snowfall), `temp` and `temp_point`, each with a `*_nd`
  mask, plus `max_temp*`/`min_temp*` on two rows. The first row carries only temperature.
- JMA runs it at 05, 11 and 17 JST, each time up to midnight tomorrow: 43, 37 or 31 h ahead (JMA weatherdataguide
  2-1-c; bunpu.html). That means 11 to 15 rows at any time.
- Grid: 0.0625° × 0.05° (about 5 km), 432 × 444 points (JMA 520.pdf).
- `temp_point/data.geojson` holds points on that grid, with gaps over the sea, and `properties.value` is whole degrees
  as a string. The file is large: more than 100,000 characters, and its full size is **unknown**.
- **Timing:** `wm`, `r3` and `s3` at validtime V cover the 3 hours *ending* at V, while `temp` is the value *at* V.
  The +1 h row has temperature only, and tsukumot pairs temp(T) with wm(T+3 h).
- **Legends:** `wm` colours are in JMA's colour guide (HPColorGuide_202007.pdf p.2), and tsukumot's values match
  them. `r3` classes are 1–4, 5–9, 10–14, 15–19 and 20+ mm. `s3` classes are 1–2, 3–5 and 6+ cm (bunpu.html).
  tsukumot's r3 values (1, 3, 5, 7, 10) are not these. The `temp` tile has 5 °C bands only, which is too coarse to use.

## What it can and cannot replace

| Hourly field (Open-Meteo today) | JMA | Note |
|---|---|---|
| condition | A: area text; B: `wm` at home (晴れ, くもり, 雨, 雨または雪, 雪) | Neither has partly cloudy or thunder. Day/night must be computed per row from the sun: Open-Meteo's `is_day` goes |
| temperature | A: area station; B: `temp_point` at home | B is the point at the home |
| precipitation | B: `r3` class at home | Per 3 h as a class: the upper bound, as the nowcast sensors do |
| wind | A: area direction and speed class | — |
| humidity, cloud cover, dew point, apparent temperature | none | Lost in a JMA-only mode. The weather entity's current apparent temperature also comes from the hourly rows today |
| snowfall | B: `s3` | Home Assistant's `Forecast` has no snowfall key, so it could only go in an attribute |
| step / horizon | 3 h / 19–43 h | Open-Meteo: 1 h / 3 days |

**INFERENCE:** JMA cannot replace Open-Meteo outright: the steps are 3-hourly, the horizon is shorter, and some fields
are missing. It can (a) keep the hourly forecast alive when Open-Meteo fails, and (b) give a JMA-only option.

## Proposal

**Phase 1: file A only.** It is small, has no palette, includes wind, and the entry already knows the area code.
- `parse_vpfd.py` (no HA imports): rows of {start, end, condition, wind, temperature}.
- A text-to-condition table built from JMA's telop wording. The integration already maps telop codes in
  `telops.py`, so compare against that.
- Coordinator: polls every 30 minutes, keeps the last good value, and asks again on every poll. A failure never
  waits for the next run.

**Phase 2: file B at the home**, only if Phase 1 is wanted and the temp_point size is acceptable.
- `wm` and `r3` tiles at z8 and the place's `temp_point`.
- Rows are stamped at the period start (V − 3 h). A row is kept while its period has not ended.
- An unknown colour gives None, never a default. That is the storm-sensor rule of ha-jma #21, not yet on main.
- The weather class for the 3×3 block: the most severe class wins (雪 > 雨または雪 > 雨 > くもり > 晴れ).
- Decoded frames are cached per frame, retried on every poll, and expire by validtime.
- The GeoJSON is fetched with `get_bytes` and parsed in the executor. One cache per Home Assistant instance, not per
  entry: the 30-second sharing in `api.py` rarely hits here, and its 8 MiB store and the 8 MiB body limit can't
  hold several multi-MB files.

**Option: Hourly forecast source**, with three values:
- `open_meteo` (the default): no change.
- `auto`: switches whole lists, never mixing rows from both sources, to JMA when Open-Meteo has no usable data
  (`not last_update_success or not data`). It does not use `HEALTH_HOURLY_MAX_AGE`: that counts from the first try,
  so a restart during an outage would leave 3 hours with no forecast. In `auto`, JMA is polled all the time, so the
  fallback is ready.
- `jma`: no Open-Meteo request at all.

**Feed health:** a `jma_hourly` feed, whose allowed age covers the 12-hour gap from the 17:00 run to the 05:00 run.

**Diagnostics:** the report time and the rows read. Nothing about the place is added: `TO_REDACT` matches by key
and only redacts the entry's own coordinates.

## Costs and risks

- **Phase 1:** one small JSON per entry every 30 minutes, nearly always a 304 once conditional requests apply.
- **Phase 2, per entry and day:** about 108 tiles and 39 temp_point files. The GeoJSON size decides whether Phase 2
  is viable. **Measure it in step 0.**
- **3-hourly rows in an "hourly" forecast.** Home Assistant doesn't enforce the spacing, but some cards draw one
  column per row. The current-hour filter in `async_forecast_hourly` must keep a period that started up to 3 h ago.
- **Units:** rain becomes mm per 3 h (a class), not mm per hour. The README and the attribute must say so.

## Plan and effort (INFERENCE)

| Step | Effort |
|---|---|
| 0. Save fixtures from a machine that reaches JMA: VPFD for two areas (Tokyo; Sapporo in snow), targetTimes, a wm/r3/s3 frame at z8, one temp_point file; measure its size | 1 h, needs a JMA-reachable shell |
| 1. Phase 1 parser, coordinator, health, option (`auto` and `jma`), translations, README, tests | 2–3 days |
| 2. Phase 2 (grid at the home) | 2 days |
| 3. Hostile review; force an Open-Meteo failure on the live system to test `auto` (a quiet week tests nothing) | — |

## Decisions for Gchan

1. Start with Phase 1, the area file, and decide on Phase 2 after step 0? (Recommended: yes.)
2. Keep `open_meteo` as the default, with `auto` and `jma` as opt-in? (Recommended: yes. Consider `auto` as the default
   after a month.)
3. In `jma` mode, leave out humidity, cloud cover and dew point rather than fetch them from Open-Meteo? (Recommended:
   leave them out. The point of the mode is no third-party API.)
4. Step 0 needs a shell that can reach jma.go.jp. Your PC or the Unraid server would do.

## Sources (read 8 Dec 2026)

- JMA files: `bosai/jmatile/data/wdist/targetTimes.json`, `…/wdist/VPFD/130010.json`, a `temp_point/data.geojson`.
- JMA: 天気分布予報 (jma.go.jp/jma/kishou/know/kurashi/bunpu.html); weather data guide appendix 2-1-c
  (data.jma.go.jp/developer/weatherdataguide/appendix/2-1-c.html); 520.pdf (data.jma.go.jp/suishin/jyouhou/pdf/520.pdf);
  colour guide (jma.go.jp/jma/kishou/info/colorguide/HPColorGuide_202007.pdf).
- tsukumot/ha_jma_pinpoint_weather (MIT, manifest 0.6.0, cloned 7 Dec 2026), `forecast.py`.
