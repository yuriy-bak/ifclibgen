"""Parametric duct fittings: names, ports and closed meshes."""

import numpy as np
import pytest

from ifclibgen import fittings as F
from ifclibgen.check import check_file


def closed(part):
    edges = {}
    for outer, _ in part.faces:
        for a, b in zip(outer, outer[1:] + outer[:1]):
            key = (min(a, b), max(a, b))
            edges[key] = edges.get(key, 0) + 1
    return all(n == 2 for n in edges.values())


CASES = [
    (F.bend, dict(section=F.Section.rect(250, 300), angle=90)),
    (F.bend, dict(section=F.Section.round(160), angle=45)),
    (F.bend, dict(section=F.Section.rect(250, 300), angle=30, plane="height")),
    (F.transition, dict(inlet=F.Section.rect(400, 250), outlet=F.Section.round(200), offset_h=-25)),
    (F.tee, dict(main=F.Section.rect(250, 300), branch=F.Section.round(160))),
    (F.tee, dict(main=F.Section.rect(400, 250), branch=F.Section.rect(250, 250), angle=45)),
    (F.tap, dict(main=F.Section.round(315), branch=F.Section.round(160))),
    (F.cap, dict(section=F.Section.rect(250, 300))),
    (F.silencer, dict(section=F.Section.round(160), length=900)),
    (F.silencer, dict(section=F.Section.rect(550, 400), length=1200)),
    (F.silencer, dict(section=F.Section.rect(250, 300), length=600, body="500x400")),
]


@pytest.mark.parametrize("fn,kw", CASES)
def test_fitting(fn, kw, tmp_path):
    pkg = fn(**kw)
    t = pkg.types[0]
    assert t.name.startswith("Duct ")
    assert all(closed(p) for p in t.parts)
    f, elem = F.library(pkg)
    path = tmp_path / "f.ifc"
    f.write(str(path))
    assert check_file(str(path)) == []
    # same parameters -> same name (so the same GlobalId)
    assert fn(**kw).types[0].name == t.name


def test_bend_outlet_direction():
    t = F.bend(F.Section.round(200), angle=90).types[0]
    out = next(p for p in t.ports if p["name"] == "Outlet")
    assert np.allclose(out["dir"], [0, 1, 0], atol=1e-9)


def test_parse_section():
    assert F.parse_section("250x300") == F.Section.rect(250, 300)
    assert F.parse_section("Ø160") == F.Section.round(160)
    assert F.parse_section("160") == F.Section.round(160)


def test_silencer_defaults():
    t = F.silencer(F.Section.round(160)).types[0]
    assert t.name == "Duct Silencer Ø160 L900"
    assert t.params["BodyWidth"] == 260 and t.params["TotalLength"] == 1000
    r = F.silencer(F.Section.rect(500, 400), 600)
    assert r.ifc["class"] == "IfcDuctSilencerType" and r.ifc["predefined"] == "RECTANGULAR"
    assert r.types[0].params["TotalLength"] == 600  # body = connection: no collars
    assert [p["at"][0] for p in r.types[0].ports] == [0, 600]
    with pytest.raises(ValueError):
        F.silencer(F.Section.rect(500, 400), body="400x400")
    assert F.kwargs(["section=250x300", "body=500x400"])["body"] == F.Section.rect(500, 400)
    assert F.kwargs(["section=160", "body=300"])["body"] == 300.0


def test_flex():
    import math
    s = F.Section.round(160)
    part, length = F.flex(s, s, (0, 0, 0), (1, 0, 0), (1000, 0, 0), (-1, 0, 0))
    assert closed(part) and abs(length - 1000) < 1e-6 and len(part.coords) == 2 * len(F.ring(s))
    # an S between two parallel ports, sideways offset 500
    part, length = F.flex(s, s, (0, 0, 0), (1, 0, 0), (1000, 500, 0), (-1, 0, 0))
    assert closed(part) and math.hypot(1000, 500) < length < 1000 + 500
    # down into a diffuser neck, round to square
    part, _ = F.flex(s, F.Section.rect(150, 150), (0, 0, 0), (1, 0, 0), (600, 0, -400), (0, 0, 1))
    assert closed(part)
