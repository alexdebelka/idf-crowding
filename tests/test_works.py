"""Announced planned works (features/works.py): one test per rule in docs/data-quality.md
"Planned works". Synthetic snapshots only (no live data in CI)."""

import gzip
import io
import json
import tarfile
from datetime import date, datetime

import polars as pl
import pytest

from idf_crowding.features import works as w

# ArR 603 and ZdA 603 share a number on purpose: the line's mode picks the id space.
ARR = pl.DataFrame(
    {
        "arrid": ["1001", "1002", "603"],
        "arrname": ["Alpha", "Beta", "Other"],
        "zdaid": ["501", "502", "501"],
    }
)
ZDA = pl.DataFrame(
    {
        "zdaid": ["501", "502", "602", "603"],
        "zdaname": ["Alpha", "Beta", "Beta", "Gamma"],
        "zdcid": ["100", "200", "200", "300"],
    }
)
PLACES = [
    {"id": "100", "station_ids": [100], "lines": [{"id": "M1"}]},
    {
        "id": "200",
        "station_ids": [200],
        "stop_areas": [200, 201],
        "lines": [{"id": "M1"}, {"id": "RA"}],
    },
    {"id": "300", "station_ids": [300], "lines": [{"id": "RA"}]},
]
SNAP = "20261111T164411Z.json.gz"  # 17:44 Paris, operating day 2026-11-11


@pytest.fixture
def refs():
    return w.PlaceRef.from_places(PLACES), w.StopRef.from_frames(ARR, ZDA)


def dis(did, periods, title="Métro 1 : Travaux - Trafic interrompu", message="", **kw):
    return {
        "id": did,
        "cause": kw.pop("cause", "TRAVAUX"),
        "severity": "BLOQUANTE",
        "title": title,
        "message": message,
        "applicationPeriods": [{"begin": b, "end": e} for b, e in periods],
        **kw,
    }


def line(lid, mode, objects):
    return {"id": f"line:IDFM:{lid}", "mode": mode, "impactedObjects": objects}


def sp(sid, name, *dids):
    return {
        "type": "stop_point",
        "id": f"stop_point:IDFM:{sid}",
        "name": name,
        "disruptionIds": list(dids),
    }


def lo(lid, *dids):
    return {"type": "line", "id": f"line:IDFM:{lid}", "name": lid, "disruptionIds": list(dids)}


def run(refs, disruptions, lines):
    places, stops = refs
    return w.build_days({"disruptions": disruptions, "lines": lines}, SNAP, places, stops)


def rows(days):
    return {(r["place_id"], r["date"]): r for r in days.iter_rows(named=True)}


# rule 4: stop ids -> ZdC -> Place
def test_stop_ids_follow_the_line_mode(refs):
    _, stops = refs
    assert stops.zdc("stop_point:IDFM:1001", "Alpha", "Metro") == (100, True)
    assert stops.zdc("stop_point:IDFM:603", "Gamma", "RapidTransit") == (300, True)
    assert stops.zdc("stop_point:IDFM:603", "Other", "Metro") == (100, True)
    assert stops.zdc("stop_point:IDFM:9", "Nowhere", "Metro") == (None, False)


def test_stop_closure_reaches_only_its_place(refs):
    d = dis("a", [("20261112T044500", "20261113T043000")], "Métro 1 : Arrêt non desservi")
    days, exc, _ = run(refs, [d], [line("M1", "Metro", [sp("1002", "Beta", "a")])])
    r = rows(days)
    assert set(r) == {("200", date(2026, 11, 12))}
    assert r[("200", date(2026, 11, 12))]["kind"] == "lines_closed"  # RER A still runs
    assert r[("200", date(2026, 11, 12))]["lines_full"] == ["M1"]


def test_whole_line_when_only_the_line_object(refs):
    d = dis("a", [("20261112T044500", "20261113T043000")])
    days, _, _ = run(refs, [d], [line("M1", "Metro", [lo("M1", "a")])])
    r = rows(days)
    assert r[("100", date(2026, 11, 12))]["kind"] == "station_closed"  # M1 is its only line
    assert r[("200", date(2026, 11, 12))]["kind"] == "lines_closed"


def test_alias_zdc_reaches_the_place(refs):
    places, _ = refs
    assert places.by_zdc[201] == "200"


def test_sections_without_stops_are_excluded(refs):
    d = dis(
        "a",
        [("20261112T044500", "20261113T043000")],
        "RER A : Trafic interrompu",
        impactedSections=[{"lineId": "line:IDFM:RA", "from": {}, "to": {}}],
    )
    days, exc, _ = run(refs, [d], [line("RA", "RapidTransit", [lo("RA", "a")])])
    assert days.is_empty()
    assert exc.get_column("reason").to_list() == ["section_only"]


# rules 1-3: what is kept
def test_lines_without_a_place_and_other_causes_are_ignored(refs):
    d1 = dis("a", [("20261112T044500", "20261113T043000")])
    d2 = dis("b", [("20261112T044500", "20261113T043000")], cause="PERTURBATION")
    days, exc, s = run(
        refs, [d1, d2], [line("B99", "Bus", [lo("B99", "a")]), line("M1", "Metro", [lo("M1", "b")])]
    )
    assert days.is_empty() and exc.is_empty()
    assert s["counts"].get("rail_works_line", 0) == 0


def test_reduced_service_is_not_a_closure(refs):
    d = dis(
        "a",
        [("20261112T044500", "20261113T043000")],
        "RER A : allégé",
        message="<p>Un train sur deux circule.</p>",
    )
    days, exc, _ = run(refs, [d], [line("RA", "RapidTransit", [lo("RA", "a")])])
    assert days.is_empty()
    assert exc.get_column("reason").to_list() == ["not_a_closure"]


@pytest.mark.parametrize(
    "text",
    [
        "L'arrêt n&#39;est pas desservi",
        "Le trafic sera interrompu",
        "Arrêt(s) non desservi(s)",
        "aucun train ne circulera",
    ],
)
def test_closure_wordings(text):
    assert w.NOT_SERVED.search(w.plain(text))


def test_inspection_texts_are_dropped(refs):
    d = dis(
        "a",
        [("20261112T044500", "20261113T043000")],
        message="Trafic interrompu. Contrôle des titres renforcé.",
    )
    days, exc, _ = run(refs, [d], [line("M1", "Metro", [lo("M1", "a")])])
    assert days.is_empty()
    assert exc.get_column("reason").to_list() == ["inspection"]


# rule 5: placeholders
def test_placeholder_range_from_text(refs):
    d = dis(
        "a",
        [("20261126T044500", "20261126T044501")],
        "Métro 1 : Arrêt non desservi",
        message="Du 26 novembre au 29 novembre inclus, l'arrêt ne sera pas desservi à Alpha",
    )
    days, _, s = run(refs, [d], [line("M1", "Metro", [sp("1001", "Alpha", "a")])])
    got = days.filter(pl.col("place_id") == "100")
    assert got.get_column("date").to_list() == [date(2026, 11, d) for d in (26, 27, 28, 29)]
    assert set(got.get_column("kind").cast(pl.String)) == {"station_closed"}
    assert got.get_column("extent").to_list()[0] == ["text"]
    assert s["counts"]["extent_text"] == 1


def test_placeholder_until_hour():
    ps, src = w.placeholder_periods(
        [{"begin": "20261213T044500", "end": "20261213T044501"}],
        "Le 13 décembre jusqu'à 12:00, le trafic sera interrompu sur toute la ligne",
    )
    assert src == "text"
    assert ps == [(datetime(2026, 12, 13, 4, 45), datetime(2026, 12, 13, 12, 0))]


def test_placeholder_evening_and_several_days():
    ps, src = w.placeholder_periods(
        [
            {"begin": "20261027T220000", "end": "20261027T220001"},
            {"begin": "20261028T220000", "end": "20261028T220001"},
        ],
        "Du 27 octobre au 28 octobre inclus, les mardi et mercredi dès 22:00, le trafic sera "
        "interrompu",
    )
    assert src == "text"
    assert ps == [
        (datetime(2026, 10, 27, 22), datetime(2026, 10, 28, 4)),
        (datetime(2026, 10, 28, 22), datetime(2026, 10, 29, 4)),
    ]


def test_placeholder_without_matching_text_keeps_its_day():
    ps, src = w.placeholder_periods(
        [{"begin": "20261122T044500", "end": "20261122T044501"}],
        "Le 30 novembre, le trafic sera interrompu",
    )
    assert src == "placeholder"
    assert ps == [(datetime(2026, 11, 22, 4, 45), datetime(2026, 11, 23, 4))]


def test_placeholder_range_over_new_year():
    ps, _ = w.placeholder_periods(
        [{"begin": "20261230T044500", "end": "20261230T044501"}],
        "Du 30 décembre au 2 janvier inclus, trafic interrompu",
    )
    assert [a.date() for a, _ in ps] == [
        date(2026, 12, 30),
        date(2026, 12, 31),
        date(2027, 1, 1),
        date(2027, 1, 2),
    ]


def test_real_periods_are_used_as_given():
    d = dis("a", [("20261112T221500", "20261113T020000")])
    assert w.real_periods(d) == (
        [(datetime(2026, 11, 12, 22, 15), datetime(2026, 11, 13, 2))],
        "periods",
    )


# rule 6: operating days and kinds
def test_split_days_uses_the_operating_day():
    s = w.WorksSettings()
    assert w.split_days(datetime(2026, 11, 12, 22), datetime(2026, 11, 13, 3), s) == {
        date(2026, 11, 12): (22 * 60, 27 * 60)
    }
    got = w.split_days(datetime(2026, 11, 12, 10), datetime(2026, 11, 14, 4), s)
    assert got == {date(2026, 11, 12): (600, 1680), date(2026, 11, 13): (240, 1680)}


@pytest.mark.parametrize(
    ("begin", "end", "kind"),
    [
        ("20261112T044500", "20261113T043000", "station_closed"),
        ("20261112T060000", "20261112T220000", "station_closed"),
        ("20261112T213000", "20261113T020000", "partial_hours"),
        ("20261112T230000", "20261113T030000", "night_only"),
    ],
)
def test_kind_follows_the_service_window(refs, begin, end, kind):
    d = dis("a", [(begin, end)])
    days, _, _ = run(refs, [d], [line("M1", "Metro", [lo("M1", "a")])])
    assert rows(days)[("100", date(2026, 11, 12))]["kind"] == kind


def test_every_line_closed_by_two_works_is_a_station_closure(refs):
    d1 = dis("a", [("20261112T044500", "20261113T043000")])
    d2 = dis("b", [("20261112T044500", "20261113T043000")], "RER A : Trafic interrompu")
    days, _, _ = run(
        refs,
        [d1, d2],
        [
            line("M1", "Metro", [sp("1002", "Beta", "a")]),
            line("RA", "RapidTransit", [sp("602", "Beta", "b")]),
        ],
    )
    r = rows(days)[("200", date(2026, 11, 12))]
    assert r["kind"] == "station_closed"
    assert r["disruption_ids"] == ["a", "b"]


def test_days_before_the_snapshot_are_dropped(refs):
    d = dis("a", [("20261109T044500", "20261113T043000")], "Métro 1 : Arrêt non desservi")
    days, _, s = run(refs, [d], [line("M1", "Metro", [sp("1001", "Alpha", "a")])])
    assert days.get_column("date").to_list() == [date(2026, 11, 11), date(2026, 11, 12)]
    assert s["first_day"] == "2026-11-11"


def test_long_period_with_daily_hours_is_flagged(refs):
    d = dis(
        "a",
        [("20261116T110000", "20261129T123000")],
        "Travaux en gare",
        message="la circulation sera interrompue de 22h00 jusqu'à la fin de service",
    )
    days, _, s = run(refs, [d], [line("M1", "Metro", [lo("M1", "a")])])
    assert s["counts"]["period_check"] == 1
    assert all("period_check" in e for e in days.get_column("extent").to_list())


# snapshots on disk
def _gz(path, body):
    path.write_bytes(gzip.compress(json.dumps(body).encode()))


def test_latest_snapshot_reads_plain_and_compacted_days(tmp_path):
    day1 = tmp_path / "2026-11-10"
    day1.mkdir()
    with tarfile.open(day1 / "snapshots.tar.xz", "w:xz") as tar:
        for name, n in [("20261110T100000Z.json", 1), ("20261110T230000Z.json", 2)]:
            data = json.dumps({"n": n}).encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    assert w.load_snapshot(tmp_path) == ("20261110T230000Z.json", {"n": 2})
    day2 = tmp_path / "2026-11-11"
    day2.mkdir()
    _gz(day2 / "20261111T080000Z.json.gz", {"n": 3})
    _gz(day2 / "20261111T090000Z.json.gz", {"n": 4})
    assert w.load_snapshot(tmp_path) == ("20261111T090000Z.json", {"n": 4})
    assert w.load_snapshot(tmp_path, date(2026, 11, 10))[1] == {"n": 2}
    with pytest.raises(FileNotFoundError):
        w.load_snapshot(tmp_path, date(2026, 11, 9))


def test_output_schema(refs):
    d = dis("a", [("20261112T044500", "20261113T043000")])
    days, exc, s = run(refs, [d], [line("M1", "Metro", [lo("M1", "a")])])
    assert days.schema["kind"] == pl.Enum(w.KINDS)
    assert days.schema["date"] == pl.Date
    assert s["rows"] == days.height == 2
    r = rows(days)[("100", date(2026, 11, 12))]
    assert r["hours"] == "04:45–04:00" and r["station_ids"] == [100]
