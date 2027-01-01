"""Catalogue of run families and systems."""

import json

import ifcopenshell
import ifcopenshell.api

from ifclibgen import catalog as C
from ifclibgen import systems as S


def test_builtin_families_and_series():
    cat = C.load()
    spiral = cat.get("duct.spiral")
    assert spiral.shape == "round" and spiral.series_names == ["EN 1506", "СП 60.13330"]
    assert [s.d for s in spiral.sizes("EN 1506")][:3] == [63, 80, 100]
    assert 140 in [s.d for s in spiral.sizes("СП 60.13330")]
    rect = cat.get("duct.rect")
    assert 1400 in rect.sides("EN 1505") and 1400 not in rect.sides("СП 60.13330")
    assert {f.key for f in cat.of_kind("pipe")} >= {"pipe.steel", "pipe.copper", "pipe.ppr", "pipe.pe", "pipe.pvc-drain"}
    assert cat.of_kind("tray") and cat.of_kind("conduit")


def test_type_names_keep_the_old_ones():
    cat = C.load()
    assert cat.get("duct.spiral").type_label(C.Size(d=200)) == "Duct Round 200"
    assert cat.get("duct.rect").type_label(C.Size(w=300, h=200)) == "Duct Rect 300x200"
    steel = cat.get("pipe.steel")
    assert steel.type_label(steel.size("EN 10217", "DN25")) == "Pipe DN25"
    assert steel.type_label(steel.size("ГОСТ 3262", "DN25")) == "Pipe DN25 ГОСТ 3262"
    assert steel.type_label(C.Size(d=33.7, wall=3.0)) == "Pipe Ø33.7x3"
    tray = cat.get("tray.perforated")
    assert tray.type_label(C.Size(w=200, h=50)) == "Cable Tray 200x50"


def test_standard_sizes():
    cat = C.load()
    rect = cat.get("duct.rect")
    assert rect.is_standard(C.Size(w=300, h=200))
    assert not rect.is_standard(C.Size(w=310, h=200))
    assert rect.is_standard(C.Size(w=1400, h=200), "EN 1505")
    assert not rect.is_standard(C.Size(w=1400, h=200), "СП 60.13330")
    steel = cat.get("pipe.steel")
    assert steel.find(C.Size(d=33.5, wall=3.2)) == ("ГОСТ 3262", steel.size("ГОСТ 3262", "DN25"))


def test_infer_family():
    cat = C.load()
    assert cat.infer_family("duct", "round").key == "duct.spiral"
    assert cat.infer_family("duct", "rect", "Galvanised Steel").key == "duct.rect"
    assert cat.infer_family("pipe", "round", "copper").key == "pipe.copper"
    assert cat.infer_family("pipe", "round", "Unknown", C.Size(d=20, wall=3.4)).key == "pipe.ppr"
    assert cat.infer_family("pipe", "round").key == "pipe.steel"


def test_user_folder_adds_and_replaces(tmp_path):
    (tmp_path / "mine.json").write_text(json.dumps({
        "families": [
            {"key": "duct.spiral", "kind": "duct", "shape": "round", "name": "My Spiral", "material": "Steel",
             "type_name": "Spiral {d}", "series": {"Own": [100, 200]}},
            {"key": "duct.oval", "kind": "duct", "shape": "rect", "name": "Flat", "material": "Steel",
             "type_name": "Flat {w}x{h}", "series": {"Own": [100]}}],
        "systems": [{"key": "supply-air", "prefix": "SA", "name": "Zuluft", "predefined": "VENTILATION",
                     "colour": [0, 0, 1]}]}), encoding="utf-8")
    cat = C.load([str(tmp_path)])
    assert cat.get("duct.spiral").name == "My Spiral" and cat.get("duct.oval")
    assert cat.get("duct.rect").name == "Rectangular Duct"
    assert cat.system("supply-air").name == "Zuluft" and len(cat.systems) == len(C.load().systems)


def test_family_pset_roundtrip():
    f = ifcopenshell.api.run("project.create_file", version="IFC4")
    t = ifcopenshell.api.run("root.create_entity", f, ifc_class="IfcDuctSegmentType")
    fam = C.load().get("duct.spiral")
    C.set_type_family(f, t, fam, "EN 1506", "200")
    assert C.type_family(t) == ("duct.spiral", "EN 1506", "200")
    C.set_type_family(f, t, fam, "СП 60.13330", "225")
    assert C.type_family(t) == ("duct.spiral", "СП 60.13330", "225")


def test_systems_from_presets():
    f = ifcopenshell.api.run("project.create_file", version="IFC4")
    ifcopenshell.api.run("root.create_entity", f, ifc_class="IfcProject")
    cat = C.load()
    sa = S.add_preset(f, cat.system("supply-air"))
    assert sa.Name == "SA-1 Supply Air" and sa.PredefinedType == "VENTILATION"
    assert S.add_preset(f, cat.system("supply-air")).Name == "SA-2 Supply Air"
    fp = S.add_preset(f, cat.system("fire-water"))
    assert fp.Name == "FP-1 Fire Protection Water" and fp.PredefinedType == "FIREPROTECTION"
    assert S.default_colour("SM-1 Smoke Exhaust") == cat.system("smoke-extract").colour
    assert S.default_colour("ХВС") == cat.system("cold-water").colour
