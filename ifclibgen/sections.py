"""Duct sections (звенья): how each straight duct is made of standard pieces.

Rule for one straight run of length L (fittings are not part of it):
  n = floor(L / standard), rest r = L - n * standard
  r == 0           -> n standard pieces
  r >= min_insert  -> n standard pieces + one insert of r
  r <  min_insert  -> one standard piece is joined with the rest and split in
                      two inserts: the first rounded up to whole `step`
                      (100 mm), the second whatever is left
  L <  min_insert  -> one short insert, flagged to check
Standard and minimum come from the duct type's LibGen_DuctSectionRule pset, else
the defaults below (rectangular 1200/200 mm, round 3000/200 mm).

Connectors: one between neighbouring pieces of a run, plus one per connection
of two duct elements by ports (segment-segment, segment-fitting,
fitting-fitting, silencers too). They are counted by the size of the duct they join.

Silencers are listed apart, by system and type (one row per size and length).
Flexible ducts (PredefinedType FLEXIBLESEGMENT) are not split into pieces: their
centre-line length is summed per system and section (pset LibGen_Flexible).

Everything is in millimetres. Works on any IFC file, no Blender needed.
"""

import csv
import math
from collections import defaultdict
from dataclasses import dataclass, field

import ifcopenshell
import ifcopenshell.util.element
import ifcopenshell.util.system
import ifcopenshell.util.unit

PSET_RULE = "LibGen_DuctSectionRule"  # on the type: StandardLength, MinInsert (mm)
PSET_RESULT = "LibGen_DuctSections"
PSET_FLEX = "LibGen_Flexible"  # on a flexible duct: Length (mm), Section  # on the segment: Split, StandardCount, Inserts, Length
DEFAULTS = {"rect": (1200.0, 200.0), "round": (3000.0, 200.0)}
STEP = 100.0
EPS = 0.5  # mm


def split(length, standard, min_insert, step=STEP):
    """-> (standard piece count, [insert lengths], needs_check)."""
    length = float(length)
    if length < EPS:
        return 0, [], True
    if length < min_insert - EPS:
        return 0, [length], True
    n = int(math.floor((length + EPS) / standard))
    rest = length - n * standard
    if rest < EPS:
        return n, [], False
    if rest >= min_insert - EPS:
        return n, [rest], False
    if n == 0:
        return 0, [length], False
    total = standard + rest
    first = math.ceil(total / 2 / step - 1e-9) * step
    return n - 1, [first, total - first], False


def split_text(n, inserts, standard):
    parts = []
    if n:
        parts.append(f"{n} × {_mm(standard)}")
    parts += [_mm(i) for i in inserts]
    return " + ".join(parts) if parts else "—"


def _mm(v):
    v = round(float(v), 1)
    return str(int(v)) if v == int(v) else str(v)


# --------------------------------------------------------------------------
# reading the model


def _mm_scale(f):
    return ifcopenshell.util.unit.calculate_unit_scale(f) * 1000.0


def profile_section(profile, k):
    """(shape, label) of a duct profile, k = mm per file unit."""
    if profile is None:
        return None, "?"
    if profile.is_a("IfcCircleProfileDef"):
        return "round", f"Ø{_mm(profile.Radius * 2 * k)}"
    if profile.is_a("IfcRectangleProfileDef"):
        return "rect", f"{_mm(profile.XDim * k)}x{_mm(profile.YDim * k)}"
    return None, profile.ProfileName or profile.is_a()


def segment_profile(element):
    m = ifcopenshell.util.element.get_material(element, should_skip_usage=True)
    if m and m.is_a("IfcMaterialProfileSet") and len(m.MaterialProfiles or []) == 1:
        return m.MaterialProfiles[0].Profile
    return None


def segment_length(element, k):
    """Length of a segment in mm: its Axis polyline, else the body extrusion depth."""
    rep = element.Representation
    if rep is None:
        return None
    for r in rep.Representations:
        if r.RepresentationIdentifier == "Axis":
            for item in r.Items:
                if item.is_a("IfcPolyline") and len(item.Points) >= 2:
                    a, b = item.Points[0].Coordinates, item.Points[-1].Coordinates
                    return math.dist(a, b) * k
    for r in rep.Representations:
        if r.RepresentationIdentifier == "Body":
            for item in r.Items:
                while item.is_a("IfcBooleanResult"):
                    item = item.FirstOperand
                if item.is_a("IfcExtrudedAreaSolid"):
                    return item.Depth * k
    return None


def rule_for(element, shape):
    t = ifcopenshell.util.element.get_type(element)
    std, mn = DEFAULTS.get(shape, DEFAULTS["rect"])
    if t is not None:
        ps = ifcopenshell.util.element.get_pset(t, PSET_RULE) or {}
        std = float(ps.get("StandardLength") or std)
        mn = float(ps.get("MinInsert") or mn)
    return std, mn


def system_name(element):
    systems = ifcopenshell.util.system.get_element_systems(element)
    return ", ".join(sorted(s.Name or "Unnamed" for s in systems)) or "(no system)"


@dataclass
class Run:
    element: object
    system: str
    section: str
    length: float
    standard: float
    min_insert: float
    n: int
    inserts: list
    check: bool

    @property
    def text(self):
        return split_text(self.n, self.inserts, self.standard)


@dataclass
class Schedule:
    runs: list = field(default_factory=list)
    connectors: dict = field(default_factory=lambda: defaultdict(int))  # (system, section) -> count
    silencers: dict = field(default_factory=lambda: defaultdict(int))  # (system, section, length) -> count
    flexible: dict = field(default_factory=lambda: defaultdict(float))  # (system, section) -> length mm

    def summary(self):
        """Rows: system, section, item, length mm, count (pieces and connectors)."""
        pieces = defaultdict(int)
        totals = defaultdict(float)
        for r in self.runs:
            key = (r.system, r.section)
            totals[key] += r.length
            if r.n:
                pieces[key + ("Standard section", round(r.standard, 1))] += r.n
            for i in r.inserts:
                pieces[key + ("Insert", round(i, 1))] += 1
        rows = []
        for (system, section, item, length), n in pieces.items():
            rows.append([system, section, item, length, n])
        for (system, section), n in self.connectors.items():
            rows.append([system, section, "Connector", "", n])
        for (system, section), total in totals.items():
            rows.append([system, section, "Total length", round(total, 1), ""])
        for (system, section, length), n in self.silencers.items():
            rows.append([system, section, "Silencer", length, n])
        for (system, section), length in self.flexible.items():
            rows.append([system, section, "Flexible duct", round(length, 1), ""])
        order = {"Standard section": 0, "Insert": 1, "Connector": 2, "Total length": 3, "Silencer": 4,
                 "Flexible duct": 5}
        rows.sort(key=lambda r: (r[0], r[1], order[r[2]], -(r[3] or 0) if r[3] != "" else 0))
        return rows


def is_flexible(element):
    if element.PredefinedType == "FLEXIBLESEGMENT":
        return True
    t = ifcopenshell.util.element.get_type(element)
    return t is not None and t.PredefinedType == "FLEXIBLESEGMENT"


def is_duct(element):
    return element.is_a("IfcDuctSegment") or element.is_a("IfcDuctFitting") or element.is_a("IfcDuctSilencer")


def silencer_size(el, k):
    """(section label, body length mm) of a silencer: from its type's ifclibgen params
    (LibGen pset) when there, else from the port sizes and the type name."""
    t = ifcopenshell.util.element.get_type(el)
    label, length = "?", ""
    name = (t.Name if t else el.Name) or ""
    for word in name.split():
        if word.startswith("L") and word[1:].replace(".", "").isdigit():
            length = float(word[1:])
        elif word.startswith("Ø") or ("x" in word and word.replace("x", "").replace(".", "").isdigit()):
            if label == "?":
                label = word
    return label, length


def schedule(f):
    k = _mm_scale(f)
    sch = Schedule()
    section_of = {}
    for el in f.by_type("IfcDuctSegment"):
        if is_flexible(el):
            ps = ifcopenshell.util.element.get_pset(el, PSET_FLEX) or {}
            label = ps.get("Section") or "?"
            section_of[el.id()] = label
            sch.flexible[(system_name(el), label)] += float(ps.get("Length") or 0)
            continue
        shape, label = profile_section(segment_profile(el), k)
        section_of[el.id()] = label
        length = segment_length(el, k)
        if length is None:
            continue
        std, mn = rule_for(el, shape or "rect")
        n, inserts, check = split(length, std, mn)
        sys_name = system_name(el)
        sch.runs.append(Run(el, sys_name, label, length, std, mn, n, inserts, check))
        joints = n + len(inserts) - 1
        if joints > 0:
            sch.connectors[(sys_name, label)] += joints
    for el in f.by_type("IfcDuctSilencer"):
        label, length = silencer_size(el, k)
        sch.silencers[(system_name(el), label, length)] += 1
    seen = set()
    for rel in f.by_type("IfcRelConnectsPorts"):
        a = ifcopenshell.util.system.get_port_element(rel.RelatingPort)
        b = ifcopenshell.util.system.get_port_element(rel.RelatedPort)
        if a is None or b is None or not (is_duct(a) and is_duct(b)):
            continue
        key = tuple(sorted((rel.RelatingPort.id(), rel.RelatedPort.id())))
        if key in seen:
            continue
        seen.add(key)
        seg = a if a.is_a("IfcDuctSegment") else b if b.is_a("IfcDuctSegment") else None
        label = section_of.get(seg.id(), "?") if seg is not None else "at fittings"
        sch.connectors[(system_name(seg or a), label)] += 1
    return sch


def write_results(f, sch, run_api=None):
    """Put the split on every segment (pset LibGen_DuctSections). run_api(cmd, **kw) lets
    Bonsai route the calls through its undo-aware ifc.run; plain ifcopenshell.api otherwise."""
    import ifcopenshell.api
    run = run_api or (lambda cmd, **kw: ifcopenshell.api.run(cmd, f, **kw))
    for r in sch.runs:
        pset = ifcopenshell.util.element.get_pset(r.element, PSET_RESULT, should_inherit=False)
        pset = f.by_id(pset["id"]) if pset else run("pset.add_pset", product=r.element, name=PSET_RESULT)
        props = {"Split": r.text, "Length": round(r.length, 1), "StandardLength": r.standard,
                 "StandardCount": r.n, "Inserts": ", ".join(_mm(i) for i in r.inserts) or "",
                 "Check": bool(r.check)}
        run("pset.edit_pset", pset=pset, properties=props)


def write_csv(sch, path):
    with open(path, "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.writer(fh, delimiter=";")
        w.writerow(["System", "Section", "Item", "Length, mm", "Count"])
        for row in sch.summary():
            w.writerow([str(c).replace(".", ",") if isinstance(c, float) else c for c in row])
        w.writerow([])
        w.writerow(["System", "Section", "GlobalId", "Name", "Length, mm", "Split", "Check"])
        for r in sorted(sch.runs, key=lambda r: (r.system, r.section, -r.length)):
            w.writerow([r.system, r.section, r.element.GlobalId, r.element.Name or "",
                        str(round(r.length, 1)).replace(".", ","), r.text, "yes" if r.check else ""])
