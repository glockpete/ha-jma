#!/usr/bin/env python3
"""Regenerate custom_components/jma/seismic_area_data.py: the 地震情報／細分区域 (seismic sub-prefecture area) of every
municipality, and of every seismic intensity station.

Source: JMA's code tables for its XML messages (気象庁防災情報XMLフォーマット 技術資料, 個別コード表), the workbook
地震火山関連コード表.xlsx in the zip on https://xml.kishou.go.jp/tec_material.html, sheet 24:
"AreaForecastLocalE ・ AreaInformationCity ・ PointSeismicIntensity コード表". Each row is one seismic intensity station
(震度観測点) with its municipality (市町村等, a 7-digit code) and the area (細分区域) the municipality belongs to. The
area names are the ones P2P地震情報 writes in an area-level point of a 551 and in the areas of a 556; the station names
are the `addr` of a station point of a 551.

The municipality codes are those of the class20s of JMA's area list, which the config flow stores
(https://www.jma.go.jp/bosai/common/const/area.json), except where the area list splits or groups them:

    R1  the class20 code is a municipality of the sheet: its area;
    R2  the code ends in 01, 02 ... and the code with 00 is a municipality of the sheet (釧路市阿寒 0120602 is a part
        of 釧路市 0120600): the area of that municipality;
    R3  the code is a whole designated city of the area list (札幌市 0110000), or a part of one (仙台市東部 0410001),
        and the sheet has its wards (by code: those between the city's code and the next class20 code): their area, when they all have one and the
        same. A city whose wards lie in two areas (大阪市: 大阪府北部 and 大阪府南部) gets none: it keeps the scope of its
        prefecture, wider and never missing a quake.

Anything else is refused (the script stops), so the table never guesses.

Two steps, so that the second one needs no network and no Excel library:

1. `--fetch-rows tests/fixtures/seismic_area_rows.json` downloads the zip (GET) and saves the rows of sheet 24
   (openpyxl) with the URL, the date it was fetched, the HTTP status, the Last-Modified header and the SHA-256 of
   the zip.
2. `--rows ... --area ... --write` turns those rows into the module. `--check` only compares with the module that
   is in the repository (the tests do the same).

    pip install openpyxl            # step 1 only
    python scripts/build_seismic_areas.py --fetch-rows tests/fixtures/seismic_area_rows.json --zip-url <zip URL>
    python scripts/build_seismic_areas.py --area tests/fixtures/area.json --write
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import sys
import unicodedata
import urllib.request
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

PAGE_URL = "https://xml.kishou.go.jp/tec_material.html"
AREA_URL = "https://www.jma.go.jp/bosai/common/const/area.json"
WORKBOOK = "地震火山関連コード表.xlsx"
SHEET = "24"
MODULE = Path(__file__).resolve().parent.parent / "custom_components" / "jma" / "seismic_area_data.py"

Row = list[Any]  # [area code, area name, municipality code, municipality name, station name]


class ResolveError(Exception):
    """A class20 code that the rules cannot give exactly one area."""


def nfkc(text: str) -> str:
    return unicodedata.normalize("NFKC", text)


def fetch(url: str) -> tuple[bytes, dict[str, Any]]:
    """GET, nothing else. The headers are kept for the record."""
    request = urllib.request.Request(url, headers={"User-Agent": "ha-jma-table-builder"})
    with urllib.request.urlopen(request, timeout=120) as response:
        return response.read(), {"status": response.status, "last_modified": response.headers.get("Last-Modified")}


def workbook_bytes(archive: bytes) -> bytes:
    """The quake workbook out of the zip. Its name is stored in UTF-8 without the flag that says so, so the names are
    compared both ways."""
    with zipfile.ZipFile(io.BytesIO(archive)) as zf:
        for info in zf.infolist():
            names = {info.filename}
            try:
                names.add(info.filename.encode("cp437").decode("utf-8"))
            except (UnicodeEncodeError, UnicodeDecodeError):
                pass
            if WORKBOOK in names:
                return zf.read(info)
    raise SystemExit(f"{WORKBOOK} is not in the zip")


def extract_rows(workbook: bytes) -> list[Row]:
    import openpyxl  # step 1 only

    sheet = openpyxl.load_workbook(io.BytesIO(workbook), read_only=True)[SHEET]
    rows: list[Row] = []
    for values in sheet.iter_rows(min_row=4, values_only=True):
        if values[0] is None or values[3] is None or values[7] is None:
            continue
        rows.append([int(values[0]), str(values[1]), str(values[3]), str(values[4]), str(values[7])])
    return rows


def resolve(rows: list[Row], class20s: dict[str, Any]) -> tuple[dict[str, int], dict[str, tuple[str, ...]]]:
    """(class20 -> area code, class20 -> the municipality codes of the sheet it covers), by R1-R3."""
    city_area: dict[str, int] = {}
    city_names: dict[str, str] = {}
    for area, _name, city, city_name, _station in rows:
        if city_area.setdefault(city, area) != area:
            raise ResolveError(f"municipality {city} is in two areas")
        city_names[city] = nfkc(city_name)
    areas: dict[str, int] = {}
    cities: dict[str, tuple[str, ...]] = {}
    for code in sorted(class20s):
        part = False  # a part of a municipality: its stations are not all the entry's own (see CLASS20_CITIES)
        if code in city_area:
            found: tuple[str, ...] = (code,)
        elif code[-2:] != "00" and code[:-2] + "00" in city_area:
            found, part = (code[:-2] + "00",), True
        else:
            # R3: the designated city, or the city a part of it (仙台市東部 0410001) belongs to. Its wards are the
            # municipalities of the sheet whose code lies between the city's code and the next class20 code of
            # another place (札幌市 0110000: 0110100 ... 0111000, before 函館市 0120200) and whose name is a ward.
            # (By code, not name: the sheet writes 札幌市中央区 as 札幌中央区 and 堺市堺区 as 大阪堺市堺区.)
            whole = code[:-2] + "00"
            following = [c for c in class20s if c > whole and c[:-2] + "00" != whole]
            limit = min(following) if following else "9999999"
            found = tuple(sorted(c for c, n in city_names.items() if whole < c < limit and n.endswith("区")))
            part = whole != code
            if not found:
                raise ResolveError(f"class20 {code} ({class20s[code].get('name')}) is not in the sheet")
        found_areas = {city_area[c] for c in found}
        cities[code] = () if part else found
        if len(found_areas) == 1:
            areas[code] = found_areas.pop()
        elif len(found) == 1:
            raise ResolveError(f"class20 {code} is in {len(found_areas)} areas: {sorted(found_areas)}")
        # else: a designated city whose wards lie in two areas (大阪市): no area, the prefecture scope applies
    return areas, cities


def literal(values: tuple[str, ...]) -> str:
    """A tuple of strings as Python writes it: () (one: ("a",))."""
    inner = ", ".join(json.dumps(v, ensure_ascii=False) for v in values)
    return f"({inner},)" if values else "()"


def render(rows: list[Row], class20s: dict[str, Any], meta: dict[str, Any]) -> str:
    areas, cities = resolve(rows, class20s)
    names: dict[int, str] = {}
    members: dict[int, dict[str, None]] = {}
    stations: dict[str, tuple[int, str]] = {}
    for area, name, city, city_name, station in rows:
        names.setdefault(area, name)  # as JMA (and P2P) write it: 東京都２３区
        members.setdefault(area, {})[nfkc(city_name)] = None
        key = nfkc(station)
        if stations.setdefault(key, (area, city)) != (area, city):
            raise ResolveError(f"station {station} is listed twice with different places")
    without_area = ", ".join(f"{code} {class20s[code].get('name')}" for code in sorted(set(cities) - set(areas)))
    out = [
        '"""GENERATED by scripts/build_seismic_areas.py. Do not edit by hand: run the script.',
        "",
        "The 地震情報／細分区域 (seismic sub-prefecture area) of every class20 code of JMA's area list (the `area` the",
        "config flow stores), and of every seismic intensity station (the `addr` of a P2P 551 station point). The area",
        "names are as JMA writes them (東京都２３区); the members and the station names are NFKC-normalised (full-width",
        "digits as ASCII): compare them with NFKC text.",
        "",
        "Source: JMA, 気象庁防災情報XML 個別コード表, 地震火山関連コード表.xlsx, sheet 24",
        "(AreaForecastLocalE ・ AreaInformationCity ・ PointSeismicIntensity):",
        f"  {meta['source_url']}",
        f"  fetched {meta['fetched']}: HTTP {meta['http_status']}, Last-Modified {meta['last_modified']},",
        f"  sha256 {meta['sha256']}",
        "Codes: the class20s of JMA's area list:",
        f"  {AREA_URL}",
        f"{len(names)} areas, {len(areas)} class20 codes with an area, {len(stations)} stations.",
        *(["A class20 code without an area (a designated city whose wards lie in two areas) keeps its prefecture's scope:",
           f"  {without_area}"] if without_area else ["Every class20 code has an area."]),
        '"""',
        "",
        "from __future__ import annotations",
        "",
        "from typing import Final",
        "",
        "# area code -> area name",
        "AREA_NAMES: Final[dict[int, str]] = {",
        *(f"    {code}: {json.dumps(names[code], ensure_ascii=False)}," for code in sorted(names)),
        "}",
        "# area code -> the names of its municipalities (an address that starts with one is in the area)",
        "AREA_MEMBERS: Final[dict[int, tuple[str, ...]]] = {",
        *(f"    {code}: {literal(tuple(members[code]))}," for code in sorted(members)),
        "}",
        "# class20 code -> area code",
        "CLASS20_AREA: Final[dict[str, int]] = {",
        *(f'    "{code}": {areas[code]},' for code in sorted(areas)),
        "}",
        "# class20 code -> the municipality codes of the sheet whose stations are the entry's own, where that is not the",
        "# code itself: the wards of a whole designated city; none for a part of a municipality (釧路市阿寒, 仙台市東部),",
        "# whose stations are matched by name",
        "CLASS20_CITIES: Final[dict[str, tuple[str, ...]]] = {",
        *(f'    "{code}": {literal(cities[code])},' for code in sorted(cities) if cities[code] != (code,)),
        "}",
        "# station name -> (area code, municipality code)",
        "STATIONS: Final[dict[str, tuple[int, str]]] = {",
        *(f'    {json.dumps(name, ensure_ascii=False)}: ({area}, "{city}"),' for name, (area, city) in sorted(stations.items())),
        "}",
        "",
    ]
    return "\n".join(out)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--fetch-rows", type=Path, help="download the zip and save the rows of sheet 24 here (needs openpyxl)")
    parser.add_argument("--zip-url", help="the code-table zip linked from " + PAGE_URL)
    parser.add_argument("--rows", type=Path, default=Path("tests/fixtures/seismic_area_rows.json"))
    parser.add_argument("--area", type=Path, help="area.json (default: download it)")
    parser.add_argument("--write", action="store_true", help=f"write {MODULE.name}")
    parser.add_argument("--check", action="store_true", help=f"exit 1 if {MODULE.name} is not what the rows give")
    args = parser.parse_args()
    if args.fetch_rows:
        if not args.zip_url:
            parser.error("--fetch-rows needs --zip-url (the 個別コード表 zip on " + PAGE_URL + ")")
        archive, headers = fetch(args.zip_url)
        saved = {
            "source_url": args.zip_url, "fetched": datetime.now(UTC).date().isoformat(),
            "http_status": headers["status"], "last_modified": headers["last_modified"],
            "sha256": hashlib.sha256(archive).hexdigest(), "rows": extract_rows(workbook_bytes(archive)),
        }
        args.fetch_rows.write_text(json.dumps(saved, ensure_ascii=False, indent=0) + "\n", encoding="utf-8",
                                   newline="\n")
        print(f"saved {len(saved['rows'])} rows to {args.fetch_rows}")
    if not (args.write or args.check):
        return 0
    saved = json.loads(args.rows.read_text(encoding="utf-8"))
    area = json.loads(args.area.read_text(encoding="utf-8")) if args.area else json.loads(fetch(AREA_URL)[0])
    text = render(saved["rows"], area["class20s"], saved)
    if args.write:
        MODULE.write_text(text, encoding="utf-8", newline="\n")
        print(f"wrote {MODULE}")
    if args.check and MODULE.read_text(encoding="utf-8") != text:
        print(f"{MODULE} differs from what {args.rows} gives", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
