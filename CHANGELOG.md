# Changelog

All notable changes are listed here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/)
and the project uses [semantic versioning](https://semver.org/).

## Unreleased

### Added

- **One binary sensor per warning phenomenon:** 16 in all, for example `binary_sensor.jma_<place>_heavy_rain_alert` and
  `binary_sensor.jma_<place>_thunderstorm_advisory`. Each is on while a warning or advisory of that phenomenon is in
  force for the municipality. The highest level, its names, its status and its codes are in the attributes, so
  automations no longer need a template over the warning-level sensor's `warnings` list. Eight advisory-only
  phenomena start disabled; thunderstorm is the exception.
- **Thunder and tornado sensors:** `sensor.jma_<place>_thunder_activity` (雷活動度, 0 to 4) and
  `sensor.jma_<place>_tornado_potential` (竜巻発生確度, 0 to 2) read JMA's thunder and tornado nowcasts at your home
  location: the newest 10-minute analysis as the state, the next hour's forecast as `max_next_hour` and `series`. They
  come from the nowcast file the map layers already fetch, plus up to 14 small tiles every 10 minutes.
- **Home Assistant Marketplace:** `manifest.json` declares `categories` (`weather_alerts.forecasts`,
  `weather_alerts.public_warnings`) and `connectivity` (`cloud`), so the Marketplace can file and filter the
  integration.

### Changed

- **Quieter log when JMA is down:** on Home Assistant 2026.12 and newer, a feed whose server is down (a timeout, no
  connection, HTTP 5xx or 429) raises `UpdateFailedUnreachable`, which Home Assistant logs at INFO instead of ERROR.
  The same goes for Open-Meteo and the Ministry of the Environment. These stay at ERROR, because they need a look: a
  file that cannot be read, an HTTP 403, 404 or 410, a redirect, a certificate error, an oversize body, or an outage
  that one of those interrupted. A feed that comes back unreadable after an outage logs one WARNING. Home Assistant
  2026.9 to 2026.11 behave as before.
- **Tests run on Home Assistant 2026.12 with its own test package.** The suite moves from
  `pytest-homeassistant-custom-component` (no release since 25 Oct 2026, stuck on Home Assistant 2026.10.4, and unable
  to load on 2026.12 because of the httpx2 alias) to `pytest-homeassistant`, which Home Assistant publishes with every
  release and beta. A new daily workflow, `beta.yml`, runs the tests, both coverage gates and mypy against the newest
  beta. Nothing changes for users.
- **README:** the CI badges, the Open in HACS button and the install steps are marked GitHub-only with
  `ha-marketplace:exclude` comments, so the Marketplace (Home Assistant 2026.12 and newer) leaves them out. The HACS
  badge and install steps now reflect that the integration is in the HACS default list.

### Removed

- **Brand images:** `brand/dark_icon.png` and `brand/dark_icon@2x.png` were byte-for-byte copies of the icon. Home
  Assistant falls back to `icon.png` when they are missing, and hassfest warns about the duplicate.

### Fixed

- A missing municipality row can no longer clear an active warning or trigger a second alert when the row returns.
  The warning level shows `unknown` and the feed-problem sensor tracks the gap.
- Tsunami snapshots share a request budget across places, reconnects, and reloads. Places can share a queued request while
  callers arriving after it starts get a fresh snapshot.
- A rapid earthquake socket reconnect asks for fresh history and tsunami information. A place joining an open
  connection retries failed history requests until it catches up or the hub takes over.
- Undated earthquake replays and undated replayed early-warning cancellations no longer affect live alerts.
  The early-warning blueprint shows `M?` when a simulation omits magnitude.
- Reloading during an alert burst no longer records undelivered alerts as sent. A failed unload delivers held alerts
  if the event platform is still loaded. Cancellation or a retry after event teardown keeps undelivered alerts eligible for replay.
- Rain alerts require a current observation. Moving to another radar pixel starts a new rain episode.
- Invalid or empty hourly forecasts follow the normal last-good-data policy. Late HTTP 304 responses respect cache limits.

## 0.9.1 - alert polling, backfill retry, rain memory

### Fixed

- **Events: alert coordinators keep polling when sensors are disabled.** `event.jma_<place>_alerts` now subscribes
  to the five alert-emitting coordinators so Home Assistant keeps polling them even when the sensor entities and
  `feed_problem` are disabled.
- **Options & Reconfigure: reject `Use Home Assistant's home` when Home Assistant's home is outside Japan.** Both
  dialogs now check `in_japan` just like setup and report `home_outside_japan` in English and Japanese.
- **Earthquake socket: retry `/v2/history` every 60 seconds, add reconnect jitter, and stop catch-up on disconnect.**
  A failed or malformed history replay no longer stays dead for the life of the connection; reconnect back-off adds
  uniform jitter; per-entry catch-up exits once the hub drops; and an already-alerted `eew_cancelled` still fires
  across reconnect backfill older than 120 seconds.
- **Rain nowcast: remember `rain_arriving` arming across restarts and reloads.** `AlertMemory` persists the
  arming state and dry-spell timestamp so reloading mid-episode does not send a duplicate `rain_arriving` event.
- **HTTP layer:** `304 Not Modified` refreshes stored `ETag` and `Last-Modified` headers, and dict parameters
  canonicalize keys so key order cannot split the cache.
- **EEW blueprint & `jma.simulate`:** handle missing `predicted_shindo` cleanly, render magnitude `0.0` as `M0.0`,
  and prevent user `data` from overwriting `event_type` in `jma.simulate`.
- **Parsers & docs:** wrap Open-Meteo `parse_hourly` row parsing and guard malformed `EewTracker` fields cleanly,
  and fix stale comments about Osaka seismic areas and entry locations.

## 0.9.0 - many places, seismic areas, fewer requests

### Added

- **Automation blueprints** in `blueprints/automation/jma`: earthquake early warning, level 4 and 5 weather
  warnings, rain arriving and typhoon approach, each with import links in the README. Actions get `title`,
  `message` and `event`; the state restored after a restart runs nothing.
- **Bilingual lists in the set-up dialogs:** offices and municipalities read `東京都 / Tokyo (130000)` and
  `千代田区 / Chiyoda City (1310100)`, from the `enName` already in JMA's area list.
- **Fewer requests.** A file sent with an `ETag` or a `Last-Modified` header is asked for again conditionally, and a
  `304 Not Modified` answer uses the kept copy. All places share one HTTP layer: a request for a file another place
  is already fetching is joined, and with two or more places a good answer is reused for 30 seconds, so the nationwide files
  (typhoons, volcanoes, the nationwide forecast, `extra.xml`, the frame lists, `latest_time.txt`, the heat-alert CSV)
  are fetched once per round of polls. Diagnostics show the counts under `http`.
- **A place of its own for every entry.** The first entry uses Home Assistant's home and follows it, as before
  (a home outside Japan is asked for a place in Japan instead). From the second entry on, set-up asks whether the place is the home or a point on the map (inside Japan). Options and
  Reconfigure can change it. The AMeDAS stations, the rain nowcast, キキクル and the rain outlook, the Open-Meteo hourly
  forecast, the heat-index point, the typhoon distance and the volcano distance all read the entry's place. An entry
  with a place of its own does not reload when the home moves. A place changed under Options with the station ids
  left as they were gets the stations nearest to it. Existing entries are migrated (config entry 1.2) to follow the
  home, with their unique id and entity ids unchanged.

### Fixed

- **Diagnostics: the home coordinates no longer leak through an Open-Meteo error.** The hourly forecast asks for the
  home rounded to four decimals, and a failed request kept that URL in `last_error`. The rounded values and any
  `latitude=` / `longitude=` (or `lat=` / `lon=`) query parameter are now redacted like the exact ones.
- **Last earthquake: a later bulletin no longer wipes the figures of an earlier one.** The epicentre bulletin
  (`Destination`) has no points, and the sensor showed its empty prefecture, area and local values. The sensor now
  shows the merged picture of the quake, as the `earthquake` event already did. A magnitude, depth or maximum
  intensity that is not a finite number (text, true / false, NaN, a list) is read as unknown.
- **Earthquake: a municipality name inside a longer one no longer matches.** `相馬市` matched the stations of
  `南相馬市`, and `大阪市` those of `東大阪市` (23 such pairs), so `local_*` could be too high. An address must now start
  with the name, after the prefecture word. See *Known limits*.
- **Events: an alert can no longer be written to a removed entity.** The unload stops the event entity taking alerts
  before it waits for the queue, and a removed (or disabled) event entity cancels the write still under way and drops
  its queue. An unload that fails leaves the entity taking alerts again.
- **One odd file of an optional or fallback read no longer fails a healthy feed.** An AMeDAS station file, the
  forecast overview, the `extra.xml` cross-check, a map-layer frame list, キキクル and the rain outlook each fail on
  their own now, also for a file nested too deep or an object where a list was expected.
- **Warnings: a time without an offset** in `extra.xml` or in the r8 file is read as Japan time. Before, the
  comparison raised a `TypeError`.
- **Earthquake connection:** a frame nested too deep for the JSON parser is dropped like any other bad frame; the time
  a connection lasted is measured on the monotonic clock, so a clock change cannot reset the back-off; the tsunami-list
  retry of a connection has finished before the next connection opens.
- **Weather: a failed forecast no longer leaves its attributes behind.** `pops_6h`, `forecast_report_time` and the
  normal temperatures are left out while the forecast is failing, like the day's condition already was.
- **Volcano: a failed volcano list is asked for again at the next poll.** One failed request held the list for a day.
- **AMeDAS and forecast: true / false are not numbers.** A JSON `true` read as 1.
- **Memory:** the unlisted map colours logged once each, and the heat-alert files warned about once, are now bounded
  (256 colours; files of today and yesterday).

- **Volcano: a restart no longer sends a false `volcano_lowered`.** While JMA's volcano list could not be read (after
  a start of Home Assistant or a reload), or had no coordinates for a volcano, a remembered volcano whose bulletin
  names no municipality was counted as gone. It left the sensor, and after two polls a false `volcano_lowered` was
  sent, then a `volcano_raised` when the list came back. Now, while the distance option is above 0, the volcano is
  kept at its bulletin's level, without a distance, until it can be placed. A level change in that time is still
  announced, and the other volcanoes are reported as usual. The list is asked for again at every poll while there is
  none, and an answer without a row no longer replaces a list already read.
- **Volcano: a smaller distance option no longer sends `volcano_lowered`.** A volcano that counted by distance and
  lies outside the distance after the option or Home Assistant's home was changed is forgotten without an event.
  Before, it was announced as lowered to 0 after two polls although its level had not changed. A volcano remembered
  by release 0.8.0 is treated this way once a poll after the upgrade has placed it.
- **Volcano: "two polls in a row" is counted exactly.** A poll that listed the volcano with a kind code this release
  does not know did not start the count again, so a `volcano_lowered` could follow two polls without the volcano
  that were not in a row.
- **Events: a reload no longer loses or misrecords an alert.** An alert decided while the integration was being
  unloaded could be recorded as announced although the event entity was already gone, so it was never sent. A late
  write of the old alert memory could also land over the file of the reloaded entry two seconds later. Alerts still
  waiting in the event entity are now sent before it is removed, and nothing decided after that is recorded. Such an
  alert is sent after the reload, and one decided in the instant the entity is being removed can be sent twice. A
  reload while Home Assistant is still starting records nothing: the alerts found during the start were still
  waiting, and the reloaded entry sends them (a second time, if the start ended in the instant the event entity was
  being removed).
- **Warnings: a record with a null `dataTypeCode`.** Such a record made the next poll raise a `TypeError` and left the
  warnings feed failing until a restart. The file is now refused like any other changed file.
- **Typhoon: a list nested thousands of levels deep.** A broken body of that kind made the typhoon sensor unavailable
  at once, with an "Unexpected error" in the log, instead of keeping the last good data.
- **Forecast: a report time without a time-zone offset** is read as Japan time. Before, the nationwide forecast sensor
  was not created and the feed-problem sensor failed.
- **Volcano: a bulletin whose kind code is implausibly long is left out**, so the recorded attribute `unknown_codes`
  cannot outgrow the recorder's limit.
- **Heat index: a point whose row holds no figure** is passed over like a point without a row, and the next two
  nearest are tried. Before, the sensor read `unknown` although a neighbouring point had figures.
- **`eew_cancelled` no longer carries a `predicted_shindo` key.** It was always null and was not in the README.
- **Release workflow:** a cancelled run puts the release back to draft too, as a failed one already did. A second
  job does it when the run is cancelled before the first job has run a step, where no step of that job can.
- **README:** eight Hokkaido offices, not seven, read the `hokkaido` heat-index file. The troubleshooting text names
  the volcano warnings among the feeds the feed-problem sensor watches.

### Changed

- **Earthquake scope for every place in Japan.** Earthquake events and early warnings now follow the place's seismic
  area (地震情報／細分区域: 東京都多摩東部, 茨城県南部, 大阪府北部 ...) everywhere, not only in the 23 wards of Tokyo. The
  area of every municipality and every seismic intensity station comes from JMA's code table (個別コード表,
  地震火山関連コード表.xlsx), turned into `seismic_area_data.py` by the new `scripts/build_seismic_areas.py`. A station of
  that list is placed by it, so `local_*` is known for a whole designated city and without a stored name, and
  `東京国際空港` counts for the 23 wards. A place outside the wards of Tokyo that followed its prefecture now follows its
  area: a quake felt only in another part of the prefecture no longer fires its `earthquake` or `eew` event.
- **One earthquake connection for every place.** P2P地震情報 allows two connections per IP address, and each entry
  used to open its own, so a third place had no earthquake, early-warning or tsunami data and a repair issue said so.
  All entries now share one connection (and one fetch of the history and the tsunami list per connection), each with
  its own place, trackers and memory. The `no_quake_socket` repair issue, and the reload of a waiting entry when a
  connection came free, are gone. An entry added while the connection is up fetches the history and the tsunami list
  for itself. The outage log is one WARNING for the shared connection, not one per entry.
- The checks run on actions/setup-python 7.1.0, the hassfest action of 26 October 2026,
  pytest-homeassistant-custom-component 0.13.375 (Home Assistant 2026.10.4) and mypy 2.4.1.

## 0.8.0 - volcano, national tsunami coasts, national heat index

### Added

- **The tsunami coast area (津波予報区) for every coastal municipality in Japan.** `sensor.jma_<place>_tsunami` used
  to know its coast area only for Tokyo; everywhere else it stayed `none`, although `max_grade` and the events
  already covered the whole country. The sensor now follows the area JMA gives to the municipality in its own list,
  "津波予報区に対応する沿岸の市町村対応表" (as of 26 March 2026): 685 class20 areas on 66 coast areas. An inland
  municipality has no coast area and stays `none`. The table is `tsunami_coast_data.py`, made by
  `scripts/build_tsunami_coast.py` from that JMA list (a PDF; the text of its table is saved in
  `tests/fixtures/tsunami_shichouson_rows.json`) and the class20 codes of JMA's area list.
  `scripts/check_tsunami_coast_gis.py` checks it against JMA's GIS data (the coast line of each area and the outline
  of each municipality): 1,789 of the 1,805 class20 areas agree, and the 16 that differ are explained in the script.
  If a tsunami bulletin is in force for such a coast while you upgrade from 0.7.0, the `tsunami` event is sent once
  more, now with the grade of your own coast; a bulletin for a Tokyo coast is not announced again.
- **A municipality on two coasts.** 22 municipalities are on JMA's list under two coast areas (for example 横須賀市:
  東京湾内湾 and 相模湾・三浦半島; 富津市; 下関市; 天草市). The sensor takes the stronger grade of the two, and the
  height, arrival time and condition of that area. New attributes of the sensor and new keys of the `tsunami` event:
  `home_areas` (the list of the coast areas of the place; `home_area` stays, with the names joined by ` / `) and
  `home_area_in_force` (the area the grade comes from). `tsunami_cancelled` has `home_areas` too.
- **Heat index (WBGT) for every prefecture.** `sensor.jma_<place>_wbgt` was created only for the Tokyo office. It now
  exists for all 58 forecast offices and reads the Ministry of the Environment's `yohou_<prefecture>.csv` of the
  office's prefecture (the first two digits of the office code; the Hokkaido, Amami and Okinawa offices read the
  `hokkaido`, `kagoshima` and `okinawa` files). The point is the one nearest to the home of Home Assistant among the
  prefecture's points, taken from the Ministry's point master (`wbgt_point_master-20260515.csv`, 841 points, built
  into `wbgt_points.py` by `scripts/gen_wbgt_points.py`); if the file has no row for it, the next two nearest are
  tried. New attributes: `station_name`, `station_km` and `season`. Tokyo Station is still served by point 44132.
  The 47 file names answered HTTP 200 and together list the same 841 points as the point master on 2026-10-25.
- **Release asset.** Every published release carries `jma.zip`, the integration folder zipped by the new
  `release.yml` workflow. `hacs.json` names it (`zip_release`, `filename`), so HACS and the Home Assistant
  Marketplace fetch one file instead of every file of the folder, and count the downloads. The asset was added to
  the 0.6.0 to 0.7.0 releases by hand, so those versions stay installable. If the workflow fails (the manifest
  version doesn't match the tag, or the zip or upload fails), it puts the release back to draft, so HACS never
  offers a version without its asset.
- **Volcano sensor** (`sensor.jma_<place>_volcano`) from JMA's volcano bulletins (噴火警報・予報, `warning.json`),
  polled every 5 minutes. The state is the highest 噴火警戒レベル (1 to 5) among the volcanoes that concern the
  place, 0 when none does. A volcano without levels is placed on the same scale by this integration's own table
  (the exact JMA grade stays in the attributes). Relevance comes from the data: the municipalities the bulletin
  lists, else the distance from Home Assistant's home, set by the new option **Volcano distance (km)** (default 50,
  0 turns the rule off). The attributes list each volcano (names, level, headline, report time, `jma_url`).
- **Volcano events.** `volcano_raised` and `volcano_lowered` fire on the alerts event entity when the level of a
  relevant volcano changes. Levels are remembered across restarts, a volcano is lowered to 0 only after two polls
  without it, and level 0 and 1 count as one state. The `jma.simulate` action accepts both types.
- **Volcano feed health.** The feed-problem sensor has a `volcano` attribute and the diagnostics list the volcano
  coordinator.

### Changed

- **Tokyo keeps its coast area.** JMA's list names six of the 23 wards (and the island villages, and no town of the
  Tokyo mainland). A place in Tokyo that is not on it keeps the Tokyo Bay grade it had, so no Tokyo entry changes.
- **Heat index outside the season is `unknown`, not `unavailable`.** The Ministry's season (the fourth Wednesday of
  April for 26 weeks, the same as for the heat alerts: 22 April to 21 October in 2026) is read in Japan time. Outside
  it the integration asks for no file (the Ministry leaves the last issue of the season online), the sensor shows
  `unknown` with `season` `false`, and nothing is logged above debug. A file that is not out yet in season (HTTP 404) is
  `unknown` too. The sensor is `unavailable` only when the file cannot be fetched or read for longer than three
  polls. The heat index is still not part of the feed-problem sensor.
- **Quality scale tier `custom`.** `manifest.json` now declares `custom`, the tier Home Assistant gives every
  integration outside core, instead of `platinum`. `quality_scale.yaml` still lists all 54 rules met or exempt.
- **Only releases are offered.** `hide_default_branch` in `hacs.json` removes the `main` branch from the version
  picker, so users only install a tested release.

## 0.7.0 - quality scale

Work towards the Home Assistant Integration Quality Scale.

### Added

- **Reconfigure.** The entry menu has a **Reconfigure** item. It picks the two AMeDAS stations again from JMA's
  current tables and the home of Home Assistant, and refreshes the area names stored with the entry (an entry made
  before 0.6 gains its Japanese area name). The municipality and the entry title do not change, so a name you gave
  the entry stays. A station id typed under Configure is dropped; the `jma.simulate` setting stays. The entry
  reloads only when it is set up and a setting changed.
- **Repair issues** under **Settings > Repairs**: `no_quake_socket` for an entry that cannot get one of the two
  earthquake connections, and `station_silent` for an AMeDAS station that answers nothing while the other one does.
  Each goes by itself when its cause goes: the connection is free, or the station answers, or the entry is set up
  again with other stations.
- **"Retrying setup".** When none of the four main feeds (forecast, warnings, AMeDAS observations, rain nowcast)
  can be fetched, the set-up is not completed and Home Assistant retries with growing waits. One feed that answers,
  or a file that arrives but does not parse, still sets up, and the entities wait for their feed.
- **A check of the station ids in Configure against JMA's station table.** An id of five digits that no station has
  shows `unknown_station`. When the table cannot be fetched, the ids are accepted as typed.
- **`icons.json`.** Entity icons moved from Python to `icons.json`, with state icons for the tsunami and heat-alert
  sensors, a range of icons for the warning level and an icon for the `jma.simulate` action.
- **Help text under every form field** (`data_description`) in English and Japanese, and the abort text
  `already_in_progress`.
- **The version of the integration on the device page** (`sw_version`).
- **Test coverage.** Every module is above 95 % line coverage. New tests cover the config-flow aborts, the options
  flow, Reconfigure, the repair issues, the retrying setup, the home-moved reload, the device titles for all 1,805
  municipalities, the station-id checks, the unavailable earthquake sensors, the log lines and the reason length.

- **Quality scale.** `custom_components/jma/quality_scale.yaml` lists every rule of the Home Assistant Integration
  Quality Scale with where it is met or why it does not apply, and `manifest.json` declares `platinum`. Home
  Assistant checks this file only for its own integrations, so `tests/test_quality_scale_file.py` does it here: all
  54 rules once, in hassfest's order, no `todo`, a reason on every exemption, and the declared tier earned.
- **Continuous integration.** Two coverage gates: pytest-cov fails the run when the total line coverage of
  `custom_components/jma` is under 95 %, and coverage-threshold fails it when any one module is. A mypy job runs
  `mypy --strict` over the package (mypy 2.4.0, pinned in `requirements_test.txt`).

### Changed

- `binary_sensor.jma_<place>_feed_problem` has the **diagnostic** entity category.
- `sensor.jma_<place>_radar_frames` and `sensor.jma_<place>_japan` are **disabled by default** on a new place.
  Entities that exist keep their state. Enable them in the entity settings when a map card or the nationwide
  forecast needs them.
- `sensor.jma_<place>_last_earthquake` and `sensor.jma_<place>_tsunami` become **unavailable** when the P2P地震情報
  connection has been down for more than 10 minutes, the limit the feed-problem sensor uses, and are available
  again once the connection has been up for 60 seconds (a connection that drops sooner is part of the same outage).
  A shorter drop changes nothing. The alerts event entity stays available.
- **The log is written once per outage.** The earthquake connection writes one WARNING when an outage begins
  (`P2P earthquake connection lost` or `P2P earthquake connection cannot be opened`), debug lines for the retries and
  one INFO when a connection has been open for 60 seconds (a connection that drops sooner is part of the same
  outage, so a server that closes every connection at once gives one WARNING, not one pair per connection). A feed
  writes one WARNING for a run of unexpected payloads and one INFO when its data is back after N failed polls.
- **The first refresh runs in two phases.** The four main feeds first. The other feeds, the heat-alert and typhoon
  files among them, only after the check for "Retrying setup" has passed, so that an alert decided in a set-up that
  is then retried is not remembered as announced.
- **Strict typing.** `mypy --strict` passes on all 29 modules, with no `type: ignore` and no `cast`. The settings
  are in `[tool.mypy]` in `pyproject.toml`. The coordinator sensors are generic over their coordinator's data, and
  the hourly and daily rows are Home Assistant `Forecast` rows (the daily one with JMA's code, icon, reliability and
  the temperature ranges as extra keys). Three spellings became explicit: a merge with no primary observation returns
  the secondary one, a warning with no data type is not looked up in the headlines, and a map-tile pixel of an
  impossible shape raises a parse error instead of a `TypeError`.
- **Schemas import `probatio`**, Home Assistant's validation engine since 2026.9 (`voluptuous` is an alias of it at
  run time and is no longer installed). Importing it directly lets mypy check the schemas against Home Assistant
  2026.10's signatures; the behaviour is the same.
- The success text of Reconfigure no longer says that the entry is reloading ("The stations and names were
  updated."), because it reloads only when it is set up and a setting changed.
- The README describes the set-up dialogs with their texts, Options, Reconfigure, the move of the home, the device
  titles, the retrying setup, the repair issues, the disabled and diagnostic entities, the health limits of the
  feed-problem sensor, the log lines to look for, and what is deleted with an entry. `README.ja.md` has short
  bullets for the same.

### Fixed

- `sensor.jma_<place>_warning_level` is `unknown` instead of 0 when the warnings file has no row for the
  municipality. 0 reads as "nothing in force" when nothing is known. The attribute `area_missing` still says why.
- The weather entity picks the current row of the hourly forecast, and starts the hourly forecast, at Japan's hour.
  The rows are in JST. In a time zone with a half-hour offset (Asia/Kolkata, Australia/Adelaide) the hour was floored
  to half past the JST hour, so from half past the hour on the next hour's row was used.
- The error text in a `reason` of the feed-problem sensor is cut to 200 characters. A stored error, such as a
  server's whole HTML page, no longer fills an attribute that is written to the recorder every minute.
- Two municipalities with one English name, such as Chuo in Tokyo and in Yamanashi, got the same device name and
  entity ids ending in `_2`. A shared name is now followed by the forecast office: `JMA Chuo (Tokyo)` and
  `JMA Chuo (Yamanashi)`. The city among towns keeps the plain name (`JMA Chiyoda`; Chiyoda Town in Gunma becomes
  `JMA Chiyoda (Gunma)`). This applies to places added from now on. Existing entries keep their title.
- Moving the home in Settings left the rain tile on the old place until a restart. The entry now reloads when the
  latitude or longitude changes in **Settings > System > General**. A home changed in `configuration.yaml` and
  applied with `homeassistant.reload_core_config` fires no event, so reload the entry by hand. Any other change to
  the core configuration leaves it alone.

## 0.6.2 - plain-English README

### Changed

- The README is rewritten in plain English: shorter sentences, the same facts, reference material in tables, and
  numbered steps for installing and setting up. The Japanese summary moved to `README.ja.md`.
- The README now says exactly which feeds the feed-problem sensor watches and states the rule of `rain_arriving`;
  the event data lists name every field the code sends. The counts for the municipality name match are rounded.
- The GitHub Actions used by the checks are updated to checkout 7.0.1, setup-python 7.0.0 and ruff-action 4.1.0
  (still pinned by commit SHA).

No change to the integration's behaviour.

## 0.6.1 - earthquake area for the 23 wards of Tokyo

### Added

- **An area tier between the prefecture and the municipality, for the 23 special wards of Tokyo.** An entry in
  one of the 23 wards is scoped to the area `東京都２３区`. New values: `area`, `area_max_scale` and `area_shindo`
  (in the `earthquake` event data and in the attributes of `sensor.jma_<place>_last_earthquake`; the sensor shows
  `area` before any quake too), and `area` in the data of the `eew` and `eew_cancelled` events. Entries anywhere
  else, including the Tama cities and the islands of Tokyo, have no area (`area` is empty) and are unchanged.

### Changed

- For an entry in one of the 23 wards, **`earthquake` events and early warnings (`eew`) no longer fire for the rest
  of the prefecture**: a quake or a warning that names only the Tama cities or the islands raises nothing. An
  `earthquake` event needs a point of the 23 wards (a ward address or the area-level row `東京都２３区`), and a
  rise of the prefecture's maximum alone is no longer a `scale` change for such an entry. 0.6.0 used the whole
  prefecture for every entry.
- Entries made before 0.6 stored the Japanese municipality name only under `area_name`; the quake part now finds
  it there when `area_name_ja` is missing (a numeric code under `area_name` is never taken as a name), so their
  `local_*` values are known.
- `jma.simulate` is one action for all entries, always listed, with an optional `config_entry_id`. Without it, it
  fires at every entry that has the test option on, and it says why when none has. Reloading or unloading one entry
  no longer removes it for the others.

### Fixed

Found by a hostile review of the feeds, the sockets and the setup (each fix has a regression test):

- A tsunami bulletin whose areas all have the grade "Unknown" no longer clears an active warning, and a wave height
  that is not a finite number reads as unknown instead of dropping the whole bulletin.
- An earthquake report dated in the future no longer pins the "last earthquake" sensor, and one malformed station
  in a report no longer drops the whole report. An early-warning area with an invalid intensity value still raises
  the alert.
- Oversized, deeply nested or redirected answers from JMA and the P2P service are refused instead of exhausting
  memory or following another host. A failing earthquake-history lookup no longer drops the live connection or
  delays early warnings. A flood of malformed live messages writes one log warning every five minutes. The
  early-warning memory is bounded.
- One unreadable timestamp in the warnings file no longer freezes the warnings sensor. A heat-alert file dated in
  the future is ignored, so it cannot block the next real alert.
- Absurd numbers (infinity, huge integers) or an oversized CSV field in a feed keep the last good data and log one
  warning line instead of making the integration unavailable at once. A typhoon with a nonsensical storm-warning
  radius no longer triggers a false "typhoon approaching".
- A map tile that is not exactly 256 x 256 or not a PNG is refused before it is decoded. A solid black or grey
  tile served in place of a rain or キキクル tile reads as "no data" instead of heavy rain or a high level (a solid
  white tile is the real level 1 of the land and inundation layers, and stays so). One poll reads at most 8 storms,
  13 nowcast forecast frames and 16 outlook frames, and each of those groups of requests has at most 6 in flight.
  The same station as nearest and second station is fetched once.
- The weather entity uses Japan's date for "today" whatever time zone Home Assistant is set to; before, the forecast
  day and today's high and low could be a day out for some hours.
- When an entry is removed or disabled, its earthquake connection passes to an entry that has none, with no restart.
- A damaged or maintenance-page area list or station table ends setup with "could not reach the server" instead of
  "Unknown error"; an empty office list no longer shows an empty drop-down.
- Diagnostics hide the tsunami coast area, which is the area code in words.
- The bug-report form no longer asks for a municipality and says which parts of a log can point to your area.

## 0.6.0 - first public release

First release published on GitHub and in HACS. It builds on a private 0.5.x line that ran in a single home; this
release makes every feature work for any place in Japan.

### Added

- **Tsunami information** (P2P地震情報, code 552): `sensor.jma_<place>_tsunami` and the `tsunami` and
  `tsunami_cancelled` events. A warning or major warning anywhere in Japan is reported; the home coast area is
  known for Tokyo prefecture only, chosen by municipality: 東京湾内湾, 伊豆諸島 or 小笠原諸島.
- **Typhoon approach**: a storm stage per storm (`none`, `notice`, `urgent`) in the typhoon sensor's `storms`
  attribute, and the `typhoon_approach` and `typhoon_cleared` events.
- **Heat-stroke alerts** (環境省 熱中症警戒アラート and 熱中症特別警戒アラート): `sensor.jma_<place>_heat_alert` and the
  `heat_alert` event, for every forecast office.
- **Announce-once memory**: typhoon stages, heat alerts and tsunami information are remembered across restarts
  (stored by Home Assistant), so a restart does not announce them again.
- Japanese translations of the new entities and events; the Japanese title of the integration.

### Changed

- The integration is named **JMA Weather (Unofficial)** in HACS and in the Home Assistant interface (the domain
  `jma` is unchanged).
- Earthquake values follow the entry's prefecture and municipality, not a fixed place.
- Requires Home Assistant 2026.9.0 or newer. No extra Python packages are needed.

### Fixed

- The options form no longer answers HTTP 500 on Home Assistant 2026.9.
- A warning code the integration does not know is no longer announced as a level-0 warning.
- An hour of failed rain-tile requests no longer re-arms the `rain_arriving` event in the middle of an episode.
- A live earthquake early warning is no longer dropped silently when the clock of the host is slow (up to ten
  minutes) or when the message has no issue time. A warning dated further ahead than that is logged once as a clock
  problem. A replay after a reconnect without a readable issue time is still ignored, since its age cannot be
  checked, and a cancelled warning is not announced again by such a replay.
- The tsunami coast area of a place on the Izu or Ogasawara islands is the island coast, not Tokyo Bay: it is chosen
  by the municipality's area code, not by the forecast office.
- The tsunami sensor of a third place (which opens no earthquake connection) is now unavailable, like the earthquake
  sensor, instead of unknown for ever.
- Station ids typed with a Japanese input method (full-width digits, `４４１３２`) are accepted and stored as ASCII;
  other non-ASCII digits are refused with the invalid-station message.
- The tsunami clock tick no longer rewrites the sensors when nothing changed, and does not run for a place without an
  earthquake connection.

## 0.1.0

Unreleased first version of the repository: a weather entity, warning, rain, typhoon, earthquake and heat-index
sensors, an alert event entity, a feed-problem sensor, diagnostics that redact the place, and English and Japanese
translations.
