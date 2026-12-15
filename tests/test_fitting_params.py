import math

import pytest

from ifclibgen import fitting_params as fp
from ifclibgen.fittings import Section


def test_factory_matches_old_bend():
    pkg = fp.bend(Section.rect(250, 300), 90)
    assert pkg.types[0].params["Radius"] == 250
    assert pkg.types[0].name == "Duct Bend 250x300 90° R250"


def test_radius_refs():
    w = 200
    for ref, r, centre in (("Inner", 100, 200), ("Centre", 300, 300), ("Outer", 400, 300)):
        v = fp.effective("BendRect", {"BendRect": {"RadiusRef": ref, "Radius": r}})
        assert fp.bend_radius(v, w) == centre
        assert fp.radius_as(ref, centre, w) == r
    with pytest.raises(ValueError):
        fp.bend_radius(fp.effective("BendRect", None, {"RadiusRef": "Outer", "Radius": 50}), w)


def test_overrides_over_defaults():
    defaults = {"BendRound": {"RadiusFactor": 1.5}, "Tee": {"MainCollar": 80}}
    assert fp.effective("BendRound", defaults)["RadiusFactor"] == 1.5
    assert fp.effective("BendRound", defaults, {"RadiusFactor": 2})["RadiusFactor"] == 2.0
    assert fp.effective("BendRect", defaults)["RadiusFactor"] == 1.0
    assert fp.merged({"Nope": {"x": 1}, "Tee": {"Bogus": 1}}) == fp.FACTORY


def test_tee_lengths():
    m, b = Section.rect(400, 300), Section.round(160)
    std = fp.tee(m, b, 90).types[0]
    assert std.name == "Duct Tee 400x300/Ø160 90°"
    longer = fp.tee(m, b, 90, overrides={"MainLength": 600, "BranchCollar": 100}).types[0]
    assert longer.params["MainLength"] == 600 and longer.params["BranchCollar"] == 100
    assert longer.name.endswith(" B100 L600")
    branch = {p["name"]: p for p in longer.ports}["Branch"]
    assert math.isclose(branch["at"][1], 200 + 100)
    short = fp.tee(m, b, 90, overrides={"MainLength": 10}).types[0]  # never shorter than the opening
    assert short.params["MainLength"] == std.params["MainLength"]


def test_transition_length_rule():
    a, b = Section.rect(400, 300), Section.round(200)
    assert fp.transition(a, b).types[0].params["Length"] == 300
    assert fp.transition(a, b, defaults={"Transition": {"LengthFactor": 1, "MinLength": 250}}).types[0].params["Length"] == 250
    assert fp.transition(a, b, overrides={"Length": 500}).types[0].params["Length"] == 500


def test_collar_in_names():
    s = Section.round(160)
    assert fp.bend(s, 90, overrides={"Collar": 30}).types[0].name.endswith(" C30")
    assert fp.tap(Section.rect(400, 300), s, 90, overrides={"Collar": 70}).types[0].name.endswith(" C70")
