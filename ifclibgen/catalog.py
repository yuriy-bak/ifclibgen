"""Catalogue of run families and distribution systems.

The data lives in JSON files next to this module (catalog/ducts.json, pipes.json,
trays.json, systems.json). A user catalogue folder with files of the same shape
adds families and systems or replaces the built-in ones with the same key.

A family is a product line a run is made of: what it is (duct, pipe, tray,
conduit), its section shape, its material and the series of sizes it is made in.
A type made from a family carries the pset LibGen_Family (Family, Series,
Nominal), so the family is known again when an element is selected. Types made
before (without the pset) are recognised by kind, shape and material
(infer_family).

Sizes are in millimetres. Works without Blender.
"""

import json
import os
from dataclasses import dataclass, field

HERE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "catalog")
PSET = "LibGen_Family"
KINDS = ("duct", "pipe", "tray", "conduit")
EPS = 0.05  # mm


def _n(v):
    v = round(float(v), 2)
    return str(int(v)) if v == int(v) else f"{v:g}"


@dataclass(frozen=True)
class Size:
    """One size of a family. Duct round: d. Duct rect / tray: w, h. Pipe / conduit: d, wall."""
    nominal: str = ""
    d: float = 0.0
    w: float = 0.0
    h: float = 0.0
    wall: float = 0.0
    t: float = 0.0

    def same(self, other):
        return all(abs(getattr(self, k) - getattr(other, k)) < EPS for k in ("d", "w", "h", "wall"))


@dataclass
class Family:
    key: str
    kind: str  # duct | pipe | tray | conduit
    shape: str  # round | rect | tray
    name: str
    material: str
    type_name: str
    series: dict  # series name -> raw list
    type_name_custom: str = ""
    material_category: str = "steel"
    thickness: float = 0.0  # tray sheet
    source: str = ""  # file it came from

    @property
    def series_names(self):
        return list(self.series)

    # ---- sizes
    def sides(self, series=None):
        """Rect duct / tray: the side lengths (or tray widths) of a series."""
        s = self.series.get(series) if series else None
        if self.shape == "tray":
            return [float(v) for v in self.series.get("Widths", [])]
        return [float(v) for v in (s if s is not None else next(iter(self.series.values()), []))]

    def heights(self):
        """Tray side heights."""
        return [float(v) for v in self.series.get("Heights", [])]

    def sizes(self, series=None):
        """Sizes of a series (first one if None). Rect ducts and trays have no fixed list: see sides()."""
        name = series if series in self.series else (self.series_names[0] if self.series else None)
        raw = self.series.get(name, []) if name else []
        if self.kind == "duct" and self.shape == "round":
            return [Size(nominal=_n(v), d=float(v)) for v in raw]
        if self.kind in ("pipe", "conduit"):
            return [Size(nominal=str(n), d=float(d), wall=float(w)) for n, d, w in raw]
        return []

    def size(self, series, nominal):
        return next((s for s in self.sizes(series) if s.nominal == nominal), None)

    def find(self, size):
        """(series, standard size) matching a size's geometry, else (None, None)."""
        for name in self.series_names:
            for s in self.sizes(name):
                if s.same(size):
                    return name, s
        return None, None

    def is_standard(self, size, series=None):
        if self.kind == "duct" and self.shape == "rect":
            sides = self.sides(series) if series else sorted({v for n in self.series for v in self.sides(n)})
            return any(abs(size.w - v) < EPS for v in sides) and any(abs(size.h - v) < EPS for v in sides)
        if self.shape == "tray":
            return any(abs(size.w - v) < EPS for v in self.sides()) and any(abs(size.h - v) < EPS for v in self.heights())
        if series:
            return any(s.same(size) for s in self.sizes(series))
        return self.find(size)[0] is not None

    # ---- names
    def type_label(self, size, series=None):
        """Type name for a size. Pipes of a later series or off-standard get the series / wall in the name."""
        vals = {"d": _n(size.d), "w": _n(size.w), "h": _n(size.h), "wall": _n(size.wall), "nominal": size.nominal}
        if self.kind in ("pipe", "conduit"):
            ser, std = self.find(size)
            if std is None:
                return (self.type_name_custom or self.type_name).format(**vals)
            if series in self.series and self.size(series, std.nominal) is not None \
                    and self.size(series, std.nominal).same(size):
                ser = series
            vals["nominal"] = std.nominal
            name = self.type_name.format(**vals)
            return name if ser == self.series_names[0] else f"{name} {ser}"
        return self.type_name.format(**vals)


@dataclass
class SystemPreset:
    key: str
    prefix: str
    name: str
    predefined: str
    colour: tuple
    aliases: list = field(default_factory=list)
    ifc_class: str = "IfcDistributionSystem"

    def full_name(self, number=1):
        return f"{self.prefix}-{number} {self.name}"


@dataclass
class Catalog:
    families: dict = field(default_factory=dict)  # key -> Family
    systems: list = field(default_factory=list)  # [SystemPreset]

    def of_kind(self, kind, shape=None):
        return [f for f in self.families.values() if f.kind == kind and (shape is None or f.shape == shape)]

    def get(self, key):
        return self.families.get(key)

    def system(self, key):
        return next((s for s in self.systems if s.key == key), None)

    def infer_family(self, kind, shape, material=None, size=None):
        """The family of a type made without LibGen_Family: the one of this kind and shape whose
        material matches (case-insensitive), else whose sizes hold this size, else the first."""
        cands = self.of_kind(kind, shape)
        if not cands and kind == "pipe":
            cands = self.of_kind(kind)
        if not cands:
            return None
        if material:
            m = material.strip().lower()
            for f in cands:
                if f.material.lower() == m:
                    return f
        if size is not None:
            for f in cands:
                if f.find(size)[0] is not None:
                    return f
        return cands[0]


def _read(path, cat):
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    for raw in data.get("families", []):
        raw = {k: v for k, v in raw.items() if not k.startswith("_")}
        if raw.get("kind") not in KINDS:
            raise ValueError(f"{path}: family {raw.get('key')}: kind must be one of {KINDS}")
        cat.families[raw["key"]] = Family(source=path, **raw)
    for raw in data.get("systems", []):
        raw = {k: v for k, v in raw.items() if not k.startswith("_")}
        raw["colour"] = tuple(float(c) for c in raw["colour"])
        sp = SystemPreset(**raw)
        cat.systems = [s for s in cat.systems if s.key != sp.key] + [sp]


def load(extra_dirs=()):
    """Built-in catalogue, then each folder of extra_dirs (same JSON shape) on top: a family or
    system with the same key replaces the built-in one."""
    cat = Catalog()
    for folder in (HERE, *[d for d in extra_dirs if d]):
        if not os.path.isdir(folder):
            continue
        for fn in sorted(os.listdir(folder)):
            if fn.endswith(".json"):
                _read(os.path.join(folder, fn), cat)
    return cat


_CACHE = {}


def get(extra_dirs=()):
    """load(), cached per set of folders (call reload() after editing the files)."""
    key = tuple(extra_dirs)
    if key not in _CACHE:
        _CACHE[key] = load(key)
    return _CACHE[key]


def reload():
    _CACHE.clear()


# --------------------------------------------------------------------------
# on IFC types


def type_family(element):
    """(family key, series, nominal) from LibGen_Family on a type, else None."""
    import ifcopenshell.util.element
    ps = ifcopenshell.util.element.get_pset(element, PSET)
    if not ps or not ps.get("Family"):
        return None
    return ps.get("Family"), ps.get("Series") or "", ps.get("Nominal") or ""


def set_type_family(ifc, element, family, series="", nominal="", run=None):
    """Write LibGen_Family on a type. run(cmd, **kw) routes through Bonsai's undo if given."""
    import ifcopenshell.api
    import ifcopenshell.util.element
    run = run or (lambda cmd, **kw: ifcopenshell.api.run(cmd, ifc, **kw))
    ps = ifcopenshell.util.element.get_pset(element, PSET)
    pset = ifc.by_id(ps["id"]) if ps else run("pset.add_pset", product=element, name=PSET)
    run("pset.edit_pset", pset=pset, properties={"Family": family.key, "Series": series or "", "Nominal": nominal or ""})
