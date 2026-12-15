"""Parametric duct fittings: bend, transition, tee, tap, end cap, and silencers.

Each function returns a Package with one TypeDef (geometry already meshed,
ports placed), ready for core.write_type. The same parameters always give the
same type name, so the same GlobalId (core.stable_guid(SOURCE, name)): a
fitting that is already in a project is reused instead of duplicated.

Sections:  Section.rect(w, h)  or  Section.round(d), millimetres.
Local frame of every fitting: the inlet port is at the origin, the duct runs
along +X from there, width (w) along +Y, height (h) along +Z. Port directions
point out of the fitting, xdir is the width axis of the port.
"""

import math
from dataclasses import dataclass

import numpy as np

from .geometry import DEFAULT_CHORD, MAX_SEGMENTS, MIN_SEGMENTS
from .package import Package, Part, TypeDef

SOURCE = "ifclibgen/duct-fittings"
IFC_CLASS = "IfcDuctFittingType"
STYLE = "galvanised"
STYLES = {STYLE: {"rgb": [0.72, 0.74, 0.76], "transparency": 0.0}}
MATERIAL = "Galvanised Steel"  # the colour lives on the material, so a system colour can override it
COLLAR = 50.0  # straight end of a fitting that goes into the duct, mm


@dataclass(frozen=True)
class Section:
    shape: str  # "rect" | "round"
    w: float = 0.0
    h: float = 0.0
    d: float = 0.0

    @classmethod
    def rect(cls, w, h):
        return cls("rect", w=float(w), h=float(h))

    @classmethod
    def round(cls, d):
        return cls("round", d=float(d))

    @property
    def width(self):
        return self.d if self.shape == "round" else self.w

    @property
    def height(self):
        return self.d if self.shape == "round" else self.h

    def label(self):
        return f"Ø{_n(self.d)}" if self.shape == "round" else f"{_n(self.w)}x{_n(self.h)}"

    def swapped(self):
        return self if self.shape == "round" else Section.rect(self.h, self.w)

    def port(self, name, at, direction, xdir):
        d = {"name": name, "at": [float(c) for c in at], "dir": [float(c) for c in direction],
             "xdir": [float(c) for c in xdir], "shape": self.shape}
        if self.shape == "round":
            d["d"] = self.d
        else:
            d["w"], d["h"] = self.w, self.h
        return d


def parse_section(text):
    """'250x300', '250×300' -> rect; 'Ø160', 'D160', '160' -> round."""
    s = str(text).strip().lower().replace("×", "x").replace(" ", "")
    if "x" in s:
        w, h = s.split("x", 1)
        return Section.rect(float(w.replace(",", ".")), float(h.replace(",", ".")))
    s = s.lstrip("øød")
    return Section.round(float(s.replace(",", ".")))


def _collar_tag(collar):
    """Name suffix for a non-standard collar (the standard one keeps the old names and GlobalIds)."""
    return "" if abs(float(collar) - COLLAR) < 1e-6 else f" C{_n(collar)}"


def _n(v):
    v = round(float(v), 1)
    return str(int(v)) if v == int(v) else str(v)


def segments_for(d, chord=None):
    n = math.ceil(math.pi * float(d) / float(chord or DEFAULT_CHORD) / 4) * 4
    return int(min(MAX_SEGMENTS, max(MIN_SEGMENTS, n)))


# --------------------------------------------------------------------------
# rings and sweeps


def ring(section, n=None, chord=None):
    """Section outline in its own (u, v) plane, counter-clockwise, u = width, v = height.

    Rectangles give 4 points, or n points (n multiple of 4, corners included) when
    they have to match a round ring; round rings start at the -u -v diagonal so
    both kinds line up point by point."""
    if section.shape == "round":
        n = n or segments_for(section.d, chord)
        r = section.d / 2
        a0 = math.radians(225)
        return [(r * math.cos(a0 + 2 * math.pi * j / n), r * math.sin(a0 + 2 * math.pi * j / n)) for j in range(n)]
    hw, hh = section.w / 2, section.h / 2
    corners = [(-hw, -hh), (hw, -hh), (hw, hh), (-hw, hh)]
    if not n or n == 4:
        return corners
    k = n // 4
    pts = []
    for i in range(4):
        a, b = np.array(corners[i]), np.array(corners[(i + 1) % 4])
        for j in range(k):
            p = a + (b - a) * j / k
            pts.append((float(p[0]), float(p[1])))
    return pts


def ring_count(*sections, chord=None):
    rounds = [segments_for(s.d, chord) for s in sections if s.shape == "round"]
    return max(rounds) if rounds else 4


@dataclass
class Frame:
    o: np.ndarray  # origin
    t: np.ndarray  # tangent (flow direction)
    a: np.ndarray  # width axis
    b: np.ndarray  # height axis


def frame(o, t, a):
    o, t, a = (np.asarray(v, float) for v in (o, t, a))
    t = t / np.linalg.norm(t)
    a = a - np.dot(a, t) * t
    a = a / np.linalg.norm(a)
    return Frame(o, t, a, np.cross(t, a))


def sweep(frames, rings, style=STYLE):
    """Closed mesh through rings placed on frames (all rings with the same point count)."""
    n = len(rings[0])
    coords = []
    for fr, rg in zip(frames, rings):
        for u, v in rg:
            coords.append(fr.o + u * fr.a + v * fr.b)
    faces = []
    m = len(frames)
    for i in range(m - 1):
        for k in range(n):
            k2 = (k + 1) % n
            faces.append(([i * n + k, i * n + k2, (i + 1) * n + k2, (i + 1) * n + k], []))
    faces.append((list(reversed(range(n))), []))
    faces.append(([(m - 1) * n + k for k in range(n)], []))
    return Part([[round(float(c), 4) for c in p] for p in coords], faces, True, style)


def straight(section, start, direction, width_axis, length, chord=None):
    f0 = frame(start, direction, width_axis)
    f1 = Frame(f0.o + f0.t * length, f0.t, f0.a, f0.b)
    rg = ring(section, chord=chord)
    return sweep([f0, f1], [rg, rg])


def _rot_x90(v):
    """Rotate +90° about X: +Y -> +Z."""
    x, y, z = v
    return [x, -z, y]


def _turn_up(td):
    """Turn a fitting built in the XY plane into the XZ plane (bends over the height)."""
    for p in td.parts:
        p.coords = [_rot_x90(c) for c in p.coords]
    for port in td.ports:
        for k in ("at", "dir", "xdir"):
            port[k] = _rot_x90(port[k])
    return td


def _package(name, predefined, td, element_type="", ifc_class=IFC_CLASS):
    td.name = name
    return Package(SOURCE, {"class": ifc_class, "predefined": predefined, "element_type": element_type,
                            "material": {"name": MATERIAL, "rgb": STYLES[STYLE]["rgb"], "style": STYLE}},
                   "", "duct-fittings", dict(STYLES), [td])


# --------------------------------------------------------------------------
# fittings


def bend(section, angle=90.0, radius=None, collar=COLLAR, plane="width", chord=None):
    """Bend turning by `angle` degrees towards +Y (plane="width": over the width)
    or towards +Z (plane="height"). radius: centre-line radius, default = width
    (rect) or 1.0·D (round) of the side that turns."""
    angle = float(angle)
    if not 0 < angle < 180:
        raise ValueError("bend angle must be between 0 and 180°")
    sec = section.swapped() if plane == "height" else section
    radius = float(radius) if radius else max(sec.width, 50.0)
    if radius < sec.width / 2:
        raise ValueError("bend radius is smaller than half the duct width")
    n = ring_count(sec, chord=chord)
    rg = ring(sec, n)
    steps = max(4, int(math.ceil(angle / 7.5)))
    frames = [frame((0, 0, 0), (1, 0, 0), (0, 1, 0))]
    c = np.array([collar, radius, 0.0])
    for i in range(steps + 1):
        phi = math.radians(angle) * i / steps
        p = c + radius * np.array([math.sin(phi), -math.cos(phi), 0.0])
        frames.append(frame(p, (math.cos(phi), math.sin(phi), 0), (-math.sin(phi), math.cos(phi), 0)))
    last = frames[-1]
    end = Frame(last.o + last.t * collar, last.t, last.a, last.b)
    frames.append(end)
    part = sweep(frames, [rg] * len(frames))
    ports = [sec.port("Inlet", (0, 0, 0), (-1, 0, 0), (0, 1, 0)),
             sec.port("Outlet", end.o, end.t, end.a)]
    td = TypeDef("", [part], ports=ports,
                 params={"Angle": angle, "Radius": radius, "Collar": collar},
                 insertion="центр входа, вход по +X")
    if plane == "height":
        td = _turn_up(td)
    name = (f"Duct Bend {section.label()} {_n(angle)}° R{_n(radius)}" + _collar_tag(collar)
            + (" up" if plane == "height" else ""))
    return _package(name, "BEND", td)


def transition(inlet, outlet, length=None, offset_w=0.0, offset_h=0.0, chord=None):
    """Straight transition, outlet centre shifted by offset_w (along width, +Y) and
    offset_h (along height, +Z). Default length: 1.5 × the larger change of size, ≥ 150."""
    change = max(abs(inlet.width - outlet.width) + abs(offset_w), abs(inlet.height - outlet.height) + abs(offset_h))
    length = float(length) if length else max(150.0, round(1.5 * change / 10) * 10)
    n = ring_count(inlet, outlet, chord=chord)
    f0 = frame((0, 0, 0), (1, 0, 0), (0, 1, 0))
    f1 = Frame(np.array([length, float(offset_w), float(offset_h)]), f0.t, f0.a, f0.b)
    part = sweep([f0, f1], [ring(inlet, n), ring(outlet, n)])
    ports = [inlet.port("Inlet", (0, 0, 0), (-1, 0, 0), (0, 1, 0)),
             outlet.port("Outlet", f1.o, (1, 0, 0), (0, 1, 0))]
    off = ""
    if offset_w or offset_h:
        off = f" off {_n(offset_w)}/{_n(offset_h)}"
    name = f"Duct Transition {inlet.label()}-{outlet.label()} L{_n(length)}{off}"
    td = TypeDef("", [part], ports=ports, insertion="центр входа, вход по +X",
                 params={"Length": length, "OffsetW": float(offset_w), "OffsetH": float(offset_h)})
    return _package(name, "TRANSITION", td)


def tee(main, branch, angle=90.0, offset=0.0, collar=COLLAR, chord=None, branch_collar=None, main_length=None):
    """Tee: straight main along +X, branch to +Y at `angle` degrees from the main
    direction (90 = square, 45 = wye towards the outlet). offset moves the branch
    off the main centre along the height (+Z). The main is as long as the branch
    opening plus a collar each side (main_length: longer, never shorter); branch_collar:
    the branch's straight end beyond the main's side (default = collar)."""
    angle = float(angle)
    branch_collar = collar if branch_collar is None else float(branch_collar)
    if not 15 <= angle <= 90:
        raise ValueError("tee angle must be between 15 and 90°")
    if branch.height > main.height + 1e-6:
        raise ValueError("the branch is higher than the main")
    s = math.sin(math.radians(angle))
    cdir = math.cos(math.radians(angle))
    opening = branch.width / s
    lm = opening + 2 * collar + main.width / 2 * abs(cdir) / max(s, 1e-6)
    lm = round(lm / 10) * 10
    shortest = lm
    if main_length:
        lm = max(lm, float(main_length))
    xc = lm / 2  # branch axis meets the main axis here
    parts = [straight(main, (0, 0, 0), (1, 0, 0), (0, 1, 0), lm, chord)]
    bdir = np.array([cdir, s, 0.0])
    start = np.array([xc, 0.0, float(offset)])
    blen = main.width / 2 / s + branch_collar
    bwidth_axis = np.array([s, -cdir, 0.0])  # +X on a square tee
    parts.append(straight(branch, start, bdir, bwidth_axis, blen, chord))
    end = start + bdir * blen
    ports = [main.port("Inlet", (0, 0, 0), (-1, 0, 0), (0, 1, 0)),
             main.port("Outlet", (lm, 0, 0), (1, 0, 0), (0, 1, 0)),
             branch.port("Branch", end, bdir, bwidth_axis)]
    name = (f"Duct Tee {main.label()}/{branch.label()} {_n(angle)}°" + (f" off {_n(offset)}" if offset else "")
            + _collar_tag(collar) + (f" B{_n(branch_collar)}" if branch_collar != collar else "")
            + (f" L{_n(lm)}" if lm > shortest else ""))
    td = TypeDef("", parts, ports=ports, insertion="центр входа магистрали, магистраль по +X, ответвление по +Y",
                 params={"Angle": angle, "MainLength": lm, "BranchAxisX": xc, "Offset": float(offset),
                         "Collar": float(collar), "BranchCollar": branch_collar})
    return _package(name, "JUNCTION", td, "Tee")


def tap(main, branch, angle=90.0, collar=COLLAR, chord=None):
    """Tap (врезка) into a main duct that stays whole. The origin is on the main
    axis, the branch leaves along +Y at `angle` degrees from +X; only the branch
    end has a port. The stub starts inside the main so it meets its wall."""
    angle = float(angle)
    s, c = math.sin(math.radians(angle)), math.cos(math.radians(angle))
    bdir = np.array([c, s, 0.0])
    inside = main.width / 2 * 0.5  # start half-way into the main, hidden by the duct
    start = bdir * inside
    blen = (main.width / 2 - inside) / s + collar
    wa = np.array([s, -c, 0.0])
    part = straight(branch, start, bdir, wa, blen, chord)
    end = start + bdir * blen
    ports = [branch.port("Branch", end, bdir, wa)]
    name = f"Duct Tap {main.label()}/{branch.label()} {_n(angle)}°" + _collar_tag(collar)
    td = TypeDef("", [part], ports=ports, insertion="на оси магистрали, магистраль по +X, ответвление по +Y",
                 params={"Angle": angle, "MainWidth": main.width, "StubLength": blen, "Collar": float(collar)})
    return _package(name, "JUNCTION", td, "Tap")


def cap(section, length=30.0, chord=None):
    """End cap: the port is at the origin facing -X, the cap closes the duct towards +X."""
    part = straight(section, (0, 0, 0), (1, 0, 0), (0, 1, 0), float(length), chord)
    ports = [section.port("Inlet", (0, 0, 0), (-1, 0, 0), (0, 1, 0))]
    td = TypeDef("", [part], ports=ports, insertion="центр входа, заглушка по +X", params={"Length": float(length)})
    return _package(f"Duct Cap {section.label()}", "OBSTRUCTION", td, "Cap")


# --------------------------------------------------------------------------
# flexible duct between two ports (geometry of one element, not a type)

FLEX_MATERIAL = "Fabric"
FLEX_RGB = [0.86, 0.86, 0.82]


def flex_path(p0, d0, p1, d1, steps=None):
    """Points of a smooth run from port p0 (its outward direction d0) to port p1 (outward d1):
    a cubic Bezier tangent to both ports, a straight line when they face each other in line."""
    p0, d0, p1, d1 = (np.asarray(v, float) for v in (p0, d0, p1, d1))
    d0, d1 = d0 / np.linalg.norm(d0), d1 / np.linalg.norm(d1)
    chord = np.linalg.norm(p1 - p0)
    if chord < 1e-6:
        raise ValueError("the two ports are at the same point")
    u = (p1 - p0) / chord
    if np.dot(d0, u) > 0.9999 and np.dot(-d1, u) > 0.9999:
        return [p0, p1]
    k = chord * 0.4
    c0, c1 = p0 + d0 * k, p1 + d1 * k
    steps = steps or max(8, min(48, int(chord / 50)))
    pts = []
    for i in range(steps + 1):
        t = i / steps
        pts.append((1 - t) ** 3 * p0 + 3 * (1 - t) ** 2 * t * c0 + 3 * (1 - t) * t ** 2 * c1 + t ** 3 * p1)
    return pts


def flex(inlet, outlet, p0, d0, p1, d1, xdir0=None, chord=None):
    """Mesh of a flexible duct (mm, coordinates as given) and its centre-line length.
    The section changes smoothly from inlet to outlet if they differ; xdir0 is the
    width axis at p0 (for rectangles), carried along the run without twisting."""
    pts = flex_path(p0, d0, p1, d1)
    n = ring_count(inlet, outlet, chord=chord)
    ra, rb = ring(inlet, n), ring(outlet, n)
    tangents = []
    for i, p in enumerate(pts):
        a = pts[max(0, i - 1)]
        b = pts[min(len(pts) - 1, i + 1)]
        tangents.append((b - a) / np.linalg.norm(b - a))
    t0 = tangents[0]
    x = np.asarray(xdir0, float) if xdir0 is not None else np.cross(t0, [0, 0, 1])
    if np.linalg.norm(x - np.dot(x, t0) * t0) < 1e-6:
        x = np.cross(t0, [1, 0, 0])
    frames, rings, length = [], [], 0.0
    for i, (p, t) in enumerate(zip(pts, tangents)):
        x = x - np.dot(x, t) * t  # parallel transport of the width axis
        x = x / np.linalg.norm(x)
        frames.append(frame(p, t, x))
        f = i / (len(pts) - 1)
        rings.append([(ua + (ub - ua) * f, va + (vb - va) * f) for (ua, va), (ub, vb) in zip(ra, rb)])
        if i:
            length += float(np.linalg.norm(p - pts[i - 1]))
    return sweep(frames, rings, style=None), length


SILENCER_CLASS = "IfcDuctSilencerType"
SILENCER_LENGTHS = (600.0, 900.0, 1200.0)
SILENCER_CASING = 100.0  # round body: outer Ø = connection Ø + this, mm


def silencer(section, length=900.0, body=None, collar=None, chord=None):
    """Silencer: a body of `length` mm between two connection collars, inlet port at
    the origin, flow along +X. Round: body = Ø + 100 by default (body=Ø or a
    number). Rect: body = the connection section by default (body=WxH), no collar
    unless the body is larger. The connection is the duct size; other duct sizes
    join through transitions."""
    length = float(length)
    if length <= 0:
        raise ValueError("silencer length must be positive")
    if body is None or body == 0:
        body = Section.round(section.d + SILENCER_CASING) if section.shape == "round" else section
    elif not isinstance(body, Section):
        body = Section.round(float(body)) if section.shape == "round" else parse_section(str(body))
    if body.width < section.width - 1e-6 or body.height < section.height - 1e-6:
        raise ValueError("the silencer body is smaller than its connection")
    same = body == section
    collar = float(collar) if collar is not None else (0.0 if same else COLLAR)
    x = 0.0
    parts = []
    if collar > 0:
        parts.append(straight(section, (0, 0, 0), (1, 0, 0), (0, 1, 0), collar, chord))
    parts.append(straight(body, (collar, 0, 0), (1, 0, 0), (0, 1, 0), length, chord))
    x = collar + length
    if collar > 0:
        parts.append(straight(section, (x, 0, 0), (1, 0, 0), (0, 1, 0), collar, chord))
    total = length + 2 * collar
    ports = [section.port("Inlet", (0, 0, 0), (-1, 0, 0), (0, 1, 0)),
             section.port("Outlet", (total, 0, 0), (1, 0, 0), (0, 1, 0))]
    name = f"Duct Silencer {section.label()} L{_n(length)}"
    if not same and not (section.shape == "round" and body.d == section.d + SILENCER_CASING):
        name += f" body {body.label()}"
    if collar != (0.0 if same else COLLAR):
        name += f" C{_n(collar)}"
    td = TypeDef("", parts, ports=ports, insertion="центр входа, поток по +X",
                 params={"Length": length, "TotalLength": total, "Collar": collar,
                         "BodyWidth": body.width, "BodyHeight": body.height})
    predefined = "ROUND" if section.shape == "round" else "RECTANGULAR"
    return _package(name, predefined, td, ifc_class=SILENCER_CLASS)


SECTION_ARGS = ("section", "inlet", "outlet", "main", "branch")


def kwargs(items):
    """['section=250x300', 'angle=45'] -> keyword arguments for the fitting functions."""
    out = {}
    for it in items:
        k, _, v = it.partition("=")
        if k in SECTION_ARGS or (k == "body" and not v.replace(".", "").replace(",", "").isdigit()):
            out[k] = parse_section(v)
        elif k == "plane":
            out[k] = v
        else:
            out[k] = float(v.replace(",", "."))
    return out


KINDS = {"bend": bend, "transition": transition, "tee": tee, "tap": tap, "cap": cap, "silencer": silencer}


def library(pkg, name="Duct fittings"):
    """In-memory library file (millimetres) holding the package's type. Returns (file, type)."""
    from .core import Library, write_type
    import ifcopenshell.api.project
    lib = Library(name)
    for t in pkg.types:
        write_type(lib, pkg, t)
    ifcopenshell.api.project.assign_declaration(lib.f, definitions=lib.types, relating_context=lib.library)
    return lib.f, lib.types[0]
