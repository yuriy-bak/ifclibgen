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
