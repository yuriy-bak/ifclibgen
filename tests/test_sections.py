"""Duct sections rule."""

import pytest

from ifclibgen.sections import split, split_text


@pytest.mark.parametrize("length,expected", [
    (1900, (1, [700], False)),          # 1200 + 700
    (2400, (2, [], False)),             # whole pieces
    (3900, (3, [300], False)),          # rest above the minimum
    (2500, (1, [700, 600], False)),     # rest 100 < 200: 1200 + 100 -> 700 (up to 100 mm) + 600
    (1250, (0, [700, 550], False)),
    (150, (0, [150], True)),            # shorter than the minimum: check
])
def test_split_rect(length, expected):
    n, inserts, check = split(length, 1200, 200)
    assert (n, [round(i, 3) for i in inserts], check) == expected


def test_split_round_and_text():
    n, inserts, _ = split(6100, 3000, 200)
    assert (n, inserts) == (1, [1600, 1500])
    assert split_text(n, inserts, 3000) == "1 × 3000 + 1600 + 1500"


def test_silencers_listed():
    import ifcopenshell.api
    from ifclibgen import fittings as F
    from ifclibgen.sections import schedule
    f, t = F.library(F.silencer(F.Section.round(160), 900))
    for _ in range(2):
        el = ifcopenshell.api.run("root.create_entity", f, ifc_class="IfcDuctSilencer")
        ifcopenshell.api.run("type.assign_type", f, related_objects=[el], relating_type=t)
    rows = schedule(f).summary()
    assert ["(no system)", "Ø160", "Silencer", 900.0, 2] in rows
