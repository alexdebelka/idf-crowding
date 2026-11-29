"""Announced planned works per Place x operating day, from logged PRIM snapshots.

Source: PRIM "Messages Info Trafic - requête globale" (DATA_SOURCES.md #12), logged by
`idf-disruptions poll` under <live_dir>/disruptions/raw/DATE/. Licence Mobilités.

    idf-works build [--day YYYY-MM-DD | --snapshot FILE]

reads one snapshot (default: the latest one logged) and writes
data/processed/works/:

    works_days.parquet   one row per Place x operating day with announced works
    excluded.parquet     rail works left out, with the reason (for review)
    summary.json         snapshot, counts per rule

Rules (docs/data-quality.md "Planned works"):
1. Only lines that serve a published Place (place.v2 `lines[].id`), cause TRAVAUX.
2. Kept when the text says the line or stop is not served (`NOT_SERVED`); other works
   (reduced service, longer trips) are `excluded` with reason "not_a_closure".
3. Texts that mention ticket inspection are dropped (Savary law; none expected).
4. Stops: metro / tram `stop_point` ids are ArR ids, RER / train ones are ZdA ids; both
   lead to a ZdC through the IDFM stop reference, then to the Place holding that ZdC.
   A line object without stop points and without sections = the whole line.
   Sections without stop points cannot be expanded yet (no line topology): excluded.
5. `applicationPeriods` are Paris local time. A period of <= 1 s is a placeholder (RATP
   announces works weeks ahead this way, then replaces it with a new disruption carrying
   the real period): its days and hours are read from the message's fixed template.
6. Periods are cut into operating days (04:00 to 04:00) and measured against the
   service window (06:00-22:00 by default); the early-morning tail of a period that began
   on an earlier operating day is dropped when it ends before the window. Per Place x day:
   station_closed  every line of the Place not served for the whole window
   lines_closed    some lines not served for the whole window
   partial_hours   some line not served for part of the window
   night_only      only outside the window (no effect on daily entries)
"""

from __future__ import annotations

import argparse
import gzip
import html
import json
import re
import sys
import tarfile
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import polars as pl

from idf_crowding.config import load_config
from idf_crowding.live.compact import ARCHIVE, member_name
from idf_crowding.score.reference import latest_snapshot

NOT_SERVED = re.compile(
    r"non desservi|ne sera pas desservi|n['’]est pas desservi|n['’]est plus desservi"
    r"|(?:trafic|circulation)\b[^.]{0,40}?interrompu|aucun train ne circulera",
    re.IGNORECASE,
)
INSPECTION = re.compile(r"contr[ôo]le", re.IGNORECASE)
ARR_MODES = {"Metro", "Tramway", "RailShuttle", "Funicular"}  # stop_point = ArR id
MONTHS = {
    m: i + 1
    for i, m in enumerate(
        [
            "janvier",
            "février",
            "mars",
            "avril",
            "mai",
            "juin",
            "juillet",
            "août",
            "septembre",
            "octobre",
            "novembre",
            "décembre",
        ]
    )
}
_DAY = r"(\d{1,2})(?:er)?\s+(" + "|".join(MONTHS) + r")(?:\s+(\d{4}))?"
RANGE = re.compile(r"\bdu\s+" + _DAY + r"\s+au\s+" + _DAY + r"\s+inclus", re.IGNORECASE)
SINGLE = re.compile(r"\ble\s+" + _DAY + r"\b", re.IGNORECASE)
UNTIL = re.compile(r"jusqu['’]à\s+(\d{1,2})\s*[:h]\s*(\d{2})", re.IGNORECASE)
# daily hours named in the text (e.g. "de 22h00", "en soirée"): a continuous multi-day
# period next to them is flagged for review ("period_check"), not corrected
DAILY_HOURS = re.compile(
    r"(?:dès|à partir de|de)\s+\d{1,2}\s*h\s*\d{0,2}|en soirée|fin de service", re.IGNORECASE
)
LONG_PERIOD = timedelta(hours=36)
KINDS = ["station_closed", "lines_closed", "partial_hours", "night_only"]
PARIS = ZoneInfo("Europe/Paris")


@dataclass(frozen=True)
class WorksSettings:
    service_start: int = 6 * 60  # minutes after midnight of the operating day
    service_end: int = 22 * 60
    day_start: int = 4 * 60  # operating day = 04:00 to 04:00 next day (app: lib/time.ts)

    @classmethod
    def from_config(cls, cfg: dict[str, Any]) -> WorksSettings:
        s, e = cfg.get("service_hours", [6, 22])
        return cls(service_start=int(s) * 60, service_end=int(e) * 60)


# --- snapshots ---------------------------------------------------------------------------


def snapshot_time(name: str) -> datetime:
    """'20261111T164411Z.json[.gz]' -> UTC datetime (naive)."""
    return datetime.strptime(name[:15], "%Y%m%dT%H%M%S")


def latest_in_day(day_dir: Path) -> tuple[str, bytes]:
    """(member name, body) of the last snapshot of one day folder (compacted or not)."""
    gz = sorted(day_dir.glob("*.json.gz"))
    names = {member_name(f.name): f for f in gz}
    archive = day_dir / ARCHIVE
    tar_last = None
    if archive.exists():
        with tarfile.open(archive, "r:xz") as tar:
            tar_names = [m.name for m in tar if m.isfile()]
        tar_last = max(tar_names) if tar_names else None
    last = max([n for n in [tar_last, *names] if n], default=None)
    if last is None:
        raise FileNotFoundError(f"no snapshot in {day_dir}")
    if last in names:
        return last, gzip.decompress(names[last].read_bytes())
    with tarfile.open(archive, "r:xz") as tar:
        fh = tar.extractfile(last)
        assert fh is not None
        return last, fh.read()


def load_snapshot(raw_dir: Path, day: date | None = None) -> tuple[str, dict[str, Any]]:
    """Latest snapshot of `day` (default: the most recent day folder)."""
    days = sorted(
        p for p in raw_dir.iterdir() if p.is_dir() and re.fullmatch(r"\d{4}-\d\d-\d\d", p.name)
    )
    if day is not None:
        days = [p for p in days if p.name == day.isoformat()]
    for d in reversed(days):
        try:
            name, body = latest_in_day(d)
        except FileNotFoundError:
            continue
        return name, json.loads(body)
    raise FileNotFoundError(f"no snapshot under {raw_dir}" + (f" for {day}" if day else ""))


def read_snapshot_file(path: Path) -> tuple[str, dict[str, Any]]:
    body = path.read_bytes()
    if path.suffix == ".gz":
        body = gzip.decompress(body)
    return path.name, json.loads(body)


# --- text and periods ----------------------------------------------------------------------


def plain(text: str | None) -> str:
    """HTML message -> one line of plain text."""
    t = html.unescape(re.sub(r"<[^>]+>", " ", text or ""))
    return re.sub(r"\s+", " ", t).strip()


def disruption_text(d: dict[str, Any]) -> str:
    return " ".join([d.get("title") or "", d.get("shortMessage") or "", plain(d.get("message"))])


def parse_ts(s: str) -> datetime:
    """'20261111T165205' (Paris local time) -> naive datetime."""
    return datetime.strptime(s, "%Y%m%dT%H%M%S")


def is_placeholder(p: dict[str, str]) -> bool:
    return parse_ts(p["end"]) - parse_ts(p["begin"]) <= timedelta(seconds=1)


def _to_date(day: str, month: str, year: str | None, ref: date) -> date:
    m = MONTHS[month.lower()]
    y = int(year) if year else ref.year
    if not year and m < ref.month - 6:  # "le 5 janvier" announced in December
        y += 1
    return date(y, m, int(day))


def placeholder_periods(
    periods: list[dict[str, str]], text: str
) -> tuple[list[tuple[datetime, datetime]], str]:
    """Real (start, end) for a disruption whose periods are placeholders.

    Days: the placeholders' own days; with a single placeholder, "Du D mois au D mois
    inclus" extends it when its first day is the placeholder's day. Hours: from the
    placeholder's time ("à partir de 22:00" is already there) to "jusqu'à HH:MM" if the
    text says so, else to the end of the operating day (04:00 next day).
    Source: "text" when the text names the placeholder's day, else "placeholder".
    """
    starts = sorted(parse_ts(p["begin"]) for p in periods)
    first = starts[0]
    days = [s.date() for s in starts]
    source = "placeholder"
    m = RANGE.search(text)
    if m:
        d1 = _to_date(m.group(1), m.group(2), m.group(3), first.date())
        d2 = _to_date(m.group(4), m.group(5), m.group(6), d1)
        if d1 == first.date() and d1 <= d2:
            source = "text"
            if len(starts) == 1:
                days = [d1 + timedelta(days=i) for i in range((d2 - d1).days + 1)]
    else:
        m = SINGLE.search(text)
        if m and _to_date(m.group(1), m.group(2), m.group(3), first.date()) == first.date():
            source = "text"
    until = UNTIL.search(text)
    out = []
    times = {s.date(): s.time() for s in starts}
    for d in days:
        begin = datetime.combine(d, times.get(d, first.time()))
        if until:
            end = datetime.combine(d, time(int(until.group(1)), int(until.group(2))))
        else:
            end = datetime.combine(d + timedelta(days=1), time(4, 0))
        if end > begin:
            out.append((begin, end))
    return out, source


def real_periods(d: dict[str, Any]) -> tuple[list[tuple[datetime, datetime]], str]:
    ps = d.get("applicationPeriods") or []
    real = [(parse_ts(p["begin"]), parse_ts(p["end"])) for p in ps if not is_placeholder(p)]
    holders = [p for p in ps if is_placeholder(p)]
    if not holders:
        return real, "periods"
    extra, source = placeholder_periods(holders, disruption_text(d))
    return real + extra, source


def split_days(start: datetime, end: datetime, s: WorksSettings) -> dict[date, tuple[int, int]]:
    """Operating day -> (from, to) in minutes after that day's midnight (to may pass 1440)."""
    out: dict[date, tuple[int, int]] = {}
    shift = timedelta(minutes=s.day_start)
    d = (start - shift).date()
    while True:
        midnight = datetime.combine(d, time())
        if midnight + shift >= end:
            break
        lo = max(start, midnight + shift)
        hi = min(end, midnight + shift + timedelta(days=1))
        a, b = _minutes(lo - midnight), _minutes(hi - midnight)
        # the tail of a period from the previous operating day that ends before service
        # starts (RATP periods often end at 04:30) is not a day of works
        if lo < hi and not (lo > start and b <= s.service_start):
            out[d] = (a, b)
        d += timedelta(days=1)
    return out


def _minutes(td: timedelta) -> int:
    return int(td.total_seconds() // 60)


def merge(intervals: list[tuple[int, int]]) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    for a, b in sorted(intervals):
        if out and a <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def service_cover(intervals: list[tuple[int, int]], s: WorksSettings) -> int:
    """Minutes of the service window covered by the union of `intervals`."""
    return sum(max(0, min(b, s.service_end) - max(a, s.service_start)) for a, b in merge(intervals))


def hhmm(minutes: int) -> str:
    return f"{(minutes // 60) % 24:02d}:{minutes % 60:02d}"


# --- reference -----------------------------------------------------------------------------


def _norm(name: str) -> str:
    t = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().casefold()
    return re.sub(r"[^a-z0-9]+", " ", t).strip()


@dataclass
class StopRef:
    arr: dict[str, tuple[str, int]]  # arrid -> (name, zdc)
    zda: dict[str, tuple[str, int]]  # zdaid -> (name, zdc)

    @classmethod
    def from_raw(cls, raw: Path) -> StopRef:
        za = latest_snapshot(raw, "zones-d-arrets")
        ar = latest_snapshot(raw, "arrets")
        if za is None or ar is None:
            raise FileNotFoundError(f"stop reference missing in {raw}; run `idf-ingest run`")
        opts = {"separator": ";", "infer_schema": False, "encoding": "utf8-lossy"}
        zda_df = pl.read_csv(za, **opts).select("zdaid", "zdaname", "zdcid").drop_nulls()
        arr_df = pl.read_csv(ar, **opts).select("arrid", "arrname", "zdaid").drop_nulls()
        return cls.from_frames(arr_df, zda_df)

    @classmethod
    def from_frames(cls, arr_df: pl.DataFrame, zda_df: pl.DataFrame) -> StopRef:
        zda = {r[0]: (r[1], int(r[2])) for r in zda_df.iter_rows()}
        arr = {r[0]: (r[1], zda[r[2]][1]) for r in arr_df.iter_rows() if r[2] in zda}
        return cls(arr=arr, zda=zda)

    def zdc(self, obj_id: str, name: str, mode: str) -> tuple[int | None, bool]:
        """(ZdC, name matches) of a stop_point; the id space follows the line's mode."""
        n = obj_id.rsplit(":", 1)[-1]
        spaces = (self.arr, self.zda) if mode in ARR_MODES else (self.zda, self.arr)
        for space in spaces:
            if n in space:
                ref_name, zdc = space[n]
                return zdc, _norm(ref_name) == _norm(name)
        return None, False


@dataclass
class PlaceRef:
    by_zdc: dict[int, str]  # ZdC (station_ids + stop_areas) -> place id
    lines: dict[str, list[str]]  # place id -> line ids (C...)
    station_ids: dict[str, list[int]]

    @classmethod
    def from_app_data(cls, app_data: Path) -> PlaceRef:
        index = json.loads((app_data / "index.json").read_text(encoding="utf-8"))
        files = [
            json.loads((app_data / "places" / f"{p['id']}.json").read_text(encoding="utf-8"))
            for p in index["places"]
        ]
        return cls.from_places([f["place"] for f in files])

    @classmethod
    def from_places(cls, places: list[dict[str, Any]]) -> PlaceRef:
        by_zdc: dict[int, str] = {}
        lines, sids = {}, {}
        for p in places:
            for z in [*p["station_ids"], *(p.get("stop_areas") or [])]:
                by_zdc[int(z)] = p["id"]
            lines[p["id"]] = [ln["id"] for ln in p["lines"]]
            sids[p["id"]] = [int(z) for z in p["station_ids"]]
        return cls(by_zdc, lines, sids)

    def places_of_line(self, line: str) -> list[str]:
        return sorted(pid for pid, ls in self.lines.items() if line in ls)


# --- build ---------------------------------------------------------------------------------


def short_line(line_id: str) -> str:
    return line_id.rsplit(":", 1)[-1]


def targets(
    snapshot: dict[str, Any], places: PlaceRef, stops: StopRef
) -> tuple[dict[tuple[str, str], set[str]], list[dict[str, Any]], Counter]:
    """(disruption id, line) -> Place ids, plus excluded rows and counters."""
    dis = {d["id"]: d for d in snapshot.get("disruptions", [])}
    place_lines = {ln for ls in places.lines.values() for ln in ls}
    out: dict[tuple[str, str], set[str]] = {}
    excluded: list[dict[str, Any]] = []
    stats: Counter = Counter()
    for line in snapshot.get("lines", []):
        lid = short_line(line["id"])
        if lid not in place_lines:
            continue
        per: dict[str, dict[str, Any]] = defaultdict(lambda: {"zdc": set(), "line": False})
        for o in line.get("impactedObjects", []):
            for did in o.get("disruptionIds", []):
                if o["type"] == "line":
                    per[did]["line"] = True
                elif o["type"] == "stop_point":
                    zdc, same = stops.zdc(o["id"], o.get("name", ""), line.get("mode", ""))
                    if zdc is None:
                        stats["stop_unmapped"] += 1
                        continue
                    if not same:
                        stats["stop_name_mismatch"] += 1
                    per[did]["zdc"].add(zdc)
        for did, hit in per.items():
            d = dis.get(did)
            if d is None or d.get("cause") != "TRAVAUX":
                continue
            stats["rail_works_line"] += 1
            row = {"disruption_id": did, "line_id": lid, "title": d.get("title", "")}
            text = disruption_text(d)
            if INSPECTION.search(text):
                excluded.append({**row, "reason": "inspection"})
                continue
            if not NOT_SERVED.search(text):
                excluded.append({**row, "reason": "not_a_closure"})
                continue
            if hit["zdc"]:
                pids = {places.by_zdc[z] for z in hit["zdc"] if z in places.by_zdc}
                pids = {p for p in pids if lid in places.lines[p]}
                if not pids:
                    excluded.append({**row, "reason": "no_place"})
                    continue
            elif any(
                short_line(s.get("lineId", "")) == lid for s in d.get("impactedSections") or []
            ):
                excluded.append({**row, "reason": "section_only"})
                continue
            elif hit["line"]:
                pids = set(places.places_of_line(lid))
            else:
                excluded.append({**row, "reason": "no_target"})
                continue
            out[(did, lid)] = pids
    return out, excluded, stats


def build_days(
    snapshot: dict[str, Any],
    snapshot_name: str,
    places: PlaceRef,
    stops: StopRef,
    s: WorksSettings | None = None,
) -> tuple[pl.DataFrame, pl.DataFrame, dict[str, Any]]:
    s = s or WorksSettings()
    taken = snapshot_time(snapshot_name)
    # snapshot names are UTC, periods Paris local time: keep days from the snapshot's
    # operating day on (ongoing works are announced from their first day)
    local = taken.replace(tzinfo=UTC).astimezone(PARIS).replace(tzinfo=None)
    first_day = (local - timedelta(minutes=s.day_start)).date()
    dis = {d["id"]: d for d in snapshot.get("disruptions", [])}
    tgt, excluded, stats = targets(snapshot, places, stops)
    # (place, day, line) -> intervals; (place, day) -> disruption ids / titles / sources
    cells: dict[tuple[str, date, str], list[tuple[int, int]]] = defaultdict(list)
    meta: dict[tuple[str, date], dict[str, set]] = defaultdict(
        lambda: {"ids": set(), "titles": set(), "sources": set()}
    )
    for (did, lid), pids in tgt.items():
        periods, source = real_periods(dis[did])
        stats[f"extent_{source}"] += 1
        tags = {source}
        if any(b - a > LONG_PERIOD for a, b in periods) and DAILY_HOURS.search(
            disruption_text(dis[did])
        ):
            tags.add("period_check")
            stats["period_check"] += 1
        for start, end in periods:
            for day, iv in split_days(start, end, s).items():
                if day < first_day:
                    continue
                for pid in pids:
                    cells[(pid, day, lid)].append(iv)
                    m = meta[(pid, day)]
                    m["ids"].add(did)
                    m["titles"].add(dis[did].get("title", ""))
                    m["sources"].update(tags)
    window = s.service_end - s.service_start
    per_day: dict[tuple[str, date], dict[str, list]] = defaultdict(
        lambda: {"full": [], "part": [], "night": [], "iv": []}
    )
    for (pid, day, lid), ivs in cells.items():
        cover = service_cover(ivs, s)
        slot = "full" if cover >= window else "part" if cover > 0 else "night"
        rec = per_day[(pid, day)]
        rec[slot].append(lid)
        rec["iv"].extend(ivs)
    rows = []
    for (pid, day), rec in sorted(per_day.items()):
        all_lines = places.lines[pid]
        if rec["full"] and set(rec["full"]) >= set(all_lines):
            kind = "station_closed"
        elif rec["full"]:
            kind = "lines_closed"
        elif rec["part"]:
            kind = "partial_hours"
        else:
            kind = "night_only"
        span = merge(rec["iv"])
        m = meta[(pid, day)]
        rows.append(
            {
                "place_id": pid,
                "station_ids": places.station_ids[pid],
                "date": day,
                "kind": kind,
                "lines_full": sorted(rec["full"]),
                "lines_part": sorted(rec["part"]),
                "lines_night": sorted(rec["night"]),
                "from_min": span[0][0],
                "to_min": span[-1][1],
                "hours": ", ".join(f"{hhmm(a)}–{hhmm(b)}" for a, b in span),
                "disruption_ids": sorted(m["ids"]),
                "titles": sorted(m["titles"]),
                "extent": sorted(m["sources"]),
                "snapshot_utc": taken,
            }
        )
    schema = {
        "place_id": pl.String,
        "station_ids": pl.List(pl.Int64),
        "date": pl.Date,
        "kind": pl.Enum(KINDS),
        "lines_full": pl.List(pl.String),
        "lines_part": pl.List(pl.String),
        "lines_night": pl.List(pl.String),
        "from_min": pl.Int32,
        "to_min": pl.Int32,
        "hours": pl.String,
        "disruption_ids": pl.List(pl.String),
        "titles": pl.List(pl.String),
        "extent": pl.List(pl.String),
        "snapshot_utc": pl.Datetime("us"),
    }
    days = pl.DataFrame(rows, schema=schema)
    exc = pl.DataFrame(
        excluded,
        schema={
            "disruption_id": pl.String,
            "line_id": pl.String,
            "title": pl.String,
            "reason": pl.String,
        },
    ).unique(maintain_order=True)
    summary = {
        "snapshot": snapshot_name,
        "last_updated": snapshot.get("lastUpdatedDate"),
        "first_day": first_day.isoformat(),
        "kept_disruption_lines": len(tgt),
        "excluded": dict(Counter(exc.get_column("reason").to_list())),
        "counts": dict(stats),
        "rows": days.height,
        "by_kind": dict(Counter(days.get_column("kind").cast(pl.String).to_list())),
        "places": days.get_column("place_id").n_unique(),
    }
    return days, exc, summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="idf-works", description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=["build"])
    parser.add_argument("--day", type=date.fromisoformat, default=None, help="UTC day folder")
    parser.add_argument("--snapshot", type=Path, default=None, help="one snapshot file")
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args(argv)
    config = load_config()
    data = Path(config["paths"]["data_dir"])
    raw_live = Path(config["paths"]["live_dir"]) / "disruptions" / "raw"
    if args.snapshot:
        name, snap = read_snapshot_file(args.snapshot)
    else:
        name, snap = load_snapshot(raw_live, args.day)
    places = PlaceRef.from_app_data(Path(config["paths"]["app_data_dir"]))
    stops = StopRef.from_raw(data / "raw")
    settings = WorksSettings.from_config(config.get("works", {}))
    days, exc, summary = build_days(snap, name, places, stops, settings)
    out = args.out or data / "processed" / "works"
    out.mkdir(parents=True, exist_ok=True)
    days.write_parquet(out / "works_days.parquet")
    exc.write_parquet(out / "excluded.parquet")
    (out / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n")
    print(
        f"works: {summary['rows']} Place-days ({summary['places']} Places) from {name}; "
        f"{summary['by_kind']}; excluded {summary['excluded']} -> {out}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
