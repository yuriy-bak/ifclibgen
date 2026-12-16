"""Standard duct fittings that follow the route: rebuild a fitting from the segments it joins.

A standard fitting (bend, tee, tap, transition, cap made by ifclibgen, or a Bonsai bend /
transition / obstruction) is rebuilt from the axes and sections of the duct segments
joined to its ports, with the project's fitting defaults and its own overrides:
the occurrence gets the new type (same element: GlobalId, system, psets stay), its ports
move to the new ends, the segments are trimmed or extended to meet them.

Settings live in IFC:
- project defaults: IfcProject pset LibGen_FittingDefaults, Values = JSON {group: {key: value}};
- a fitting: pset LibGen_Fitting, Overrides = JSON {key: value} (only what was set by hand),
  Manual = true for a fitting chosen by hand (Replace Fitting): rebuilds leave it alone.
"""

import json
import math

import bpy
from mathutils import Matrix, Vector

from .ducts import (TOL, Seg, _bonsai, _perp_in, connect_nearest, ensure_fitting_type, frame_matrix, port_world,
                    segment_ports, trim_to)

PSET = "LibGen_Fitting"
PSET_DEFAULTS = "LibGen_FittingDefaults"
STANDARD_PREFIXES = {"Duct Bend ": "BEND", "Duct Tee ": "TEE", "Duct Tap ": "TAP", "Duct Transition ": "TRANSITION",
                     "Duct Cap ": "CAP"}
BONSAI_KINDS = {"BEND": "BEND", "TRANSITION": "TRANSITION", "OBSTRUCTION": "CAP"}
MIN_LEFT = 0.01  # m of duct that must stay between a fitting and the far end of a segment


class RefitError(ValueError):
    pass


class SectionMismatch(RefitError):
    """The segments on the two sides of a fitting that needs one section have different ones."""

    def __init__(self, msg, conns=()):
        super().__init__(msg)
        self.conns = conns


# --------------------------------------------------------------------------
# settings in IFC


def _pset(element, name):
    import ifcopenshell.util.element
    return ifcopenshell.util.element.get_pset(element, name, should_inherit=False) or {}


def _edit_pset(tool, element, name, props):
    ifc = tool.Ifc.get()
    ps = _pset(element, name)
    pset = ifc.by_id(ps["id"]) if ps else tool.Ifc.run("pset.add_pset", product=element, name=name)
    tool.Ifc.run("pset.edit_pset", pset=pset, properties=props)


def get_defaults(ifc):
    proj = ifc.by_type("IfcProject")
    raw = _pset(proj[0], PSET_DEFAULTS).get("Values") if proj else None
    try:
        return json.loads(raw) if raw else {}
    except ValueError:
        return {}


def set_defaults(tool, values):
    proj = tool.Ifc.get().by_type("IfcProject")[0]
    _edit_pset(tool, proj, PSET_DEFAULTS, {"Values": json.dumps(values, sort_keys=True)})


def get_overrides(element):
    raw = _pset(element, PSET).get("Overrides")
    try:
        return json.loads(raw) if raw else {}
    except ValueError:
        return {}


def is_manual(element):
    return bool(_pset(element, PSET).get("Manual"))


def set_state(tool, element, overrides=None, manual=None):
    props = {}
    if overrides is not None:
        props["Overrides"] = json.dumps(overrides, sort_keys=True) if overrides else ""
    if manual is not None:
        props["Manual"] = bool(manual)
    if props:
        _edit_pset(tool, element, PSET, props)


# --------------------------------------------------------------------------
# what a fitting is


def standard_kind(element):
    """BEND / TEE / TAP / TRANSITION / CAP for a standard duct fitting, else None."""
    import ifcopenshell.util.element
    if element is None or not element.is_a("IfcDuctFitting"):
        return None
    t = ifcopenshell.util.element.get_type(element)
    if t is None:
        return None
    for prefix, kind in STANDARD_PREFIXES.items():
        if (t.Name or "").startswith(prefix):
            return kind
    if ifcopenshell.util.element.get_pset(t, "BBIM_Fitting") is not None:
        return BONSAI_KINDS.get(t.PredefinedType)
    return None


class Conn:
    """A fitting port joined to a duct segment: the segment's near and far ends."""

    def __init__(self, tool, port, seg, seg_port=None):
        self.port = port
        self.seg = seg
        p = port_world(tool, seg_port if seg_port is not None else port)  # segment ports sit on its ends
        self.near, self.far = (seg.start, seg.end) if (seg.start - p).length < (seg.end - p).length \
            else (seg.end, seg.start)
        self.out = (self.far - self.near).normalized()  # from the fitting into the duct

    @property
    def element(self):
        return self.seg.element


def connections(tool, element):
    """(Conn list, ports that are free or joined to something other than a duct segment)."""
    import ifcopenshell.util.system
    conns, other = [], []
    for p in tool.System.get_ports(element):
        c = tool.System.get_connected_port(p)
        e = ifcopenshell.util.system.get_port_element(c) if c is not None else None
        obj = tool.Ifc.get_object(e) if e is not None else None
        if e is not None and e.is_a("IfcDuctSegment") and obj is not None and not _is_flex(e):
            seg = Seg(tool, obj)
            if seg.section is not None:
                conns.append(Conn(tool, p, seg, c))
                continue
        other.append(p)
    return conns, other


def _is_flex(e):
    t = e.IsTypedBy[0].RelatingType if getattr(e, "IsTypedBy", None) else None
    return t is not None and t.PredefinedType == "FLEXIBLESEGMENT"


def guess_kind(tool, element, conns):
    """Kind from the route around a fitting (for manual / library ones to reset)."""
    n = len(conns)
    if n == 3:
        return "TEE"
    if n == 2:
        return "TRANSITION" if abs(conns[0].out.dot(conns[1].out)) > 0.9999 else "BEND"
    if n == 1:
        return "TAP" if tap_main(tool, element, conns[0]) is not None else "CAP"
    return None


# --------------------------------------------------------------------------
# solving: the fitting's package, world matrix and which type port goes to which segment


def _closest(p1, d1, p2, d2):
    """Closest points of two lines p + t·d."""
    w = p1 - p2
    a, b, c = d1.dot(d1), d1.dot(d2), d2.dot(d2)
    d, e = d1.dot(w), d2.dot(w)
    den = a * c - b * b
    if abs(den) < 1e-12:
        return p1, p2
    t = (b * e - c * d) / den
    s = (a * e - b * d) / den
    return p1 + d1 * t, p2 + d2 * s


def _same(a, b):
    return a.shape == b.shape and abs(a.width - b.width) < 0.5 and abs(a.height - b.height) < 0.5


def _area(sec):
    return sec.width * sec.height if sec.shape == "rect" else math.pi * sec.width ** 2 / 4


def _check_room(conn, point):
    left = (conn.far - point).dot(conn.out)
    if left < MIN_LEFT:
        raise RefitError(f"{conn.element.Name or 'a segment'} is too short for the fitting")


class Solution:
    def __init__(self, pkg, matrix, targets):
        self.width = None  # bend: the width that turns, mm
        self.pkg = pkg
        self.matrix = matrix
        self.targets = targets  # type port name -> Conn

    def port_world(self, name):
        p = next(p for p in self.pkg.types[0].ports if p["name"] == name)
        return self.matrix @ (Vector(p["at"]) / 1000)


def solve(tool, element, kind, conns, defaults, overrides):
    from .ifclibgen import fitting_params as fp
    from .ifclibgen import fittings
    if kind == "BEND":
        if len(conns) != 2:
            raise RefitError("a bend needs two joined duct segments")
        a, b = conns
        da, db = -a.out, b.out  # flow: into the bend along a, out along b
        pa, pb = _closest(a.far, da, b.far, -db)
        corner = (pa + pb) / 2
        if (pa - pb).length > 0.01:
            raise RefitError("the two segments do not meet: their axes cross 1 cm or more apart")
        angle = fp.round_angle(math.degrees(da.angle(db)))
        if angle < 0.5:
            raise RefitError("the segments are in line: a transition, not a bend")
        yv = (db - db.dot(da) * da).normalized()
        sa = a.seg.oriented(yv)
        sb = b.seg.oriented((-da - (-da).dot(db) * db).normalized())
        if not _same(sa, sb):
            raise SectionMismatch(f"bend: {sa.label()} and {sb.label()} differ", conns)
        pkg = fp.bend(sa, angle, defaults, overrides)
        td = pkg.types[0]
        t = (fp.tangent(td.params["Radius"], angle) + td.params["Collar"]) / 1000
        inlet = corner - da * t
        sol = Solution(pkg, frame_matrix(inlet, da, yv), {"Inlet": a, "Outlet": b})
        sol.width = sa.width
        _check_room(a, inlet)
        _check_room(b, sol.port_world("Outlet"))
        return sol
    if kind == "TRANSITION":
        if len(conns) != 2:
            raise RefitError("a transition needs two joined duct segments")
        a, b = _inlet_first(tool, conns, element)
        d = -a.out
        if abs(b.out.dot(d)) < 0.9999:
            raise RefitError("the segments are not in line")
        ref = a.seg if a.seg.section.shape == "rect" else b.seg
        y = (ref.x - ref.x.dot(d) * d).normalized()
        z = d.cross(y)
        sa, sb = a.seg.oriented(y), b.seg.oriented(y)
        off = b.far - (a.near + d * (b.far - a.near).dot(d))
        ow, oh = round(off.dot(y) * 1000, 1), round(off.dot(z) * 1000, 1)
        pkg = fp.transition(sa, sb, ow, oh, defaults, overrides)
        length = pkg.types[0].params["Length"] / 1000
        # the larger duct keeps its end, the smaller one is trimmed or stretched to the fitting
        if _area(b.seg.section) > _area(a.seg.section) + 1e-6:
            inlet = b.near - off - d * length
        else:
            inlet = a.near
        sol = Solution(pkg, frame_matrix(inlet, d, y), {"Inlet": a, "Outlet": b})
        _check_room(a, sol.port_world("Inlet"))
        _check_room(b, sol.port_world("Outlet"))
        return sol
    if kind == "TEE":
        if len(conns) != 3:
            raise RefitError("a tee needs three joined duct segments")
        pair = next(((i, j) for i in range(3) for j in range(i + 1, 3)
                     if abs(conns[i].out.dot(conns[j].out)) > 0.9999), None)
        if pair is None:
            raise RefitError("no two of the segments are in line")
        m1, m2 = conns[pair[0]], conns[pair[1]]
        br = conns[3 - pair[0] - pair[1]]
        x = (m2.far - m1.far).normalized()
        bdir = br.out
        if bdir.dot(x) < -1e-6:
            x, m1, m2 = -x, m2, m1
        foot, onb = _closest(m1.far, x, br.far, bdir)
        yv = (bdir - bdir.dot(x) * x)
        if yv.length < 1e-6:
            raise RefitError("the branch runs along the main")
        yv.normalize()
        z = x.cross(yv)
        offset = round((onb - foot).dot(z) * 1000, 1)
        angle = min(90.0, fp.round_angle(math.degrees(x.angle(bdir))))
        s1, s2 = m1.seg.oriented(yv), m2.seg.oriented(yv)
        if not _same(s1, s2):
            raise SectionMismatch(f"tee main: {s1.label()} and {s2.label()} differ", [m1, m2])
        bs = br.seg.oriented(br.seg.x if br.seg.section.shape == "round" else _perp_in(br.seg, z))
        pkg = fp.tee(s1, bs, angle, offset, defaults, overrides)
        xc = pkg.types[0].params["BranchAxisX"] / 1000
        sol = Solution(pkg, frame_matrix(foot - x * xc, x, yv), {"Inlet": m1, "Outlet": m2, "Branch": br})
        for name in ("Inlet", "Outlet", "Branch"):
            _check_room(sol.targets[name], sol.port_world(name))
        return sol
    if kind == "TAP":
        if len(conns) != 1:
            raise RefitError("a tap needs its branch joined to a duct segment")
        br = conns[0]
        main = tap_main(tool, element, br)
        if main is None:
            raise RefitError("no main duct under the tap")
        bdir = br.out
        x = main.dir.copy()
        if bdir.dot(x) < -1e-6:
            x = -x
        foot, _ = _closest(main.start, x, br.far, bdir)
        yv = (bdir - bdir.dot(x) * x)
        if yv.length < 1e-6:
            raise RefitError("the branch runs along the main")
        yv.normalize()
        z = x.cross(yv)
        angle = fp.round_angle(math.degrees(x.angle(bdir)))
        ms = main.oriented(yv)
        bs = br.seg.oriented(br.seg.x if br.seg.section.shape == "round" else _perp_in(br.seg, z))
        pkg = fp.tap(ms, bs, angle, defaults, overrides)
        sol = Solution(pkg, frame_matrix(foot, x, yv), {"Branch": br})
        _check_room(br, sol.port_world("Branch"))
        return sol
    if kind == "CAP":
        if len(conns) != 1:
            raise RefitError("a cap needs one joined duct segment")
        a = conns[0]
        d = -a.out
        y = (a.seg.x - a.seg.x.dot(d) * d).normalized()
        pkg = fittings.cap(a.seg.oriented(y))
        return Solution(pkg, frame_matrix(a.near, d, y), {"Inlet": a})
    raise RefitError(f"cannot rebuild a {kind or 'fitting of this kind'}")


def _inlet_first(tool, conns, element):
    """The side joined to the type's Inlet port first (our fittings), else the given order."""
    import ifcopenshell.util.element
    import ifcopenshell.util.unit
    from .terminals import type_ports
    t = ifcopenshell.util.element.get_type(element)
    obj = tool.Ifc.get_object(element)
    if t is None or obj is None:
        return conns
    unit = ifcopenshell.util.unit.calculate_unit_scale(tool.Ifc.get())
    inlet = next((m for name, m, _ in type_ports(t, unit) if name == "Inlet"), None)
    if inlet is None:
        return conns
    w = obj.matrix_world @ Vector(inlet[:3, 3])
    return sorted(conns, key=lambda c: (port_world(tool, c.port) - w).length)


def tap_main(tool, element, branch_conn):
    """The duct segment a tap sits on: its axis passes the tap's origin."""
    obj = tool.Ifc.get_object(element)
    if obj is None:
        return None
    o = obj.matrix_world.translation
    best = None
    for e in tool.Ifc.get().by_type("IfcDuctSegment"):
        if e == branch_conn.element or _is_flex(e):
            continue
        so = tool.Ifc.get_object(e)
        if so is None:
            continue
        s = Seg(tool, so)
        if s.section is None:
            continue
        t, foot, perp = s.project(o)
        if -TOL <= t <= s.length + TOL and perp.length < 0.01 and (best is None or perp.length < best[0]):
            best = (perp.length, s)
    return best[1] if best else None


# --------------------------------------------------------------------------
# applying a solution to the occurrence


def apply(tool, context, element, sol):
    """Give the occurrence the solution's type and place, move its ports, trim the segments."""
    ftype, _ = ensure_fitting_type(tool, sol.pkg)
    tports = {p["name"]: p for p in sol.pkg.types[0].ports}
    poses = {}
    for name, conn in sol.targets.items():
        tp = tports[name]
        poses[conn.port] = (_pose(Vector(tp["at"]) / 1000, Vector(tp["dir"]), Vector(tp["xdir"])), conn)
    return apply_type(tool, context, element, ftype, sol.matrix, poses)


def _pose(at, z, x):
    m = Matrix.Identity(4)
    z = z.normalized()
    x = (x - x.dot(z) * z).normalized()
    y = z.cross(x)
    for i in range(3):
        m[i][0], m[i][1], m[i][2], m[i][3] = x[i], y[i], z[i], at[i]
    return m


def apply_type(tool, context, element, ftype, matrix, poses):
    """Occurrence -> type ftype at `matrix` (world, m); poses: occurrence port -> (local 4x4 of
    its new place in the type, Conn): the port moves there, the segment is trimmed to it."""
    import numpy as np
    import ifcopenshell.util.element
    obj = tool.Ifc.get_object(element)
    if ifcopenshell.util.element.get_type(element) != ftype:
        bpy.ops.object.select_all(action="DESELECT")
        bpy.ops.bim.assign_type(relating_type=ftype.id(), related_object=obj.name)
        obj = tool.Ifc.get_object(element)
    obj.matrix_world = matrix
    context.view_layer.update()
    bpy.ops.bim.edit_object_placement(obj=obj.name)
    affected, ports = [], []
    for port, (local, conn) in poses.items():
        w = matrix @ local
        at = w.translation
        tool.Ifc.run("geometry.edit_object_placement", product=port, matrix=np.array(w), is_si=True)
        if tool.System.get_connected_port(port) is not None:
            tool.Ifc.run("system.disconnect_port", port=port)
        if conn is not None:
            if (conn.near - at).length > 1e-6:
                trim_to(tool, Seg(tool, tool.Ifc.get_object(conn.element)), conn.near, at)
            affected.append(conn.element)
        ports.append(port)
    context.view_layer.update()
    connect_nearest(tool, ports, [q for e in affected for q in segment_ports(tool, e)])
    from .systems_ui import adopt
    adopt(tool, [element] + affected)
    return obj


def refit(tool, context, element, overrides=None, kind=None, keep_manual=True):
    """Rebuild a fitting from the route with the project defaults and its overrides
    (overrides=None: the stored ones). Returns the type name."""
    if keep_manual and is_manual(element):
        raise RefitError("chosen by hand (Replace Fitting): use Reset to Standard")
    kind = kind or standard_kind(element)
    conns, other = connections(tool, element)
    if kind is None:
        kind = guess_kind(tool, element, conns)
    if other and kind != "TAP":
        raise RefitError("a port is free or joined to something other than a duct segment")
    ov = get_overrides(element) if overrides is None else overrides
    sol = solve(tool, element, kind, conns, get_defaults(tool.Ifc.get()), ov)
    apply(tool, context, element, sol)
    return sol.pkg.types[0].name


class Info:
    """What the panel shows for a fitting."""
    kind = grp = None
    values = overrides = {}
    sections = ""
    sol = default_sol = None
    error = ""


def info(tool, element):
    from .ifclibgen import fitting_params as fp
    out = Info()
    kind = standard_kind(element)
    conns, other = connections(tool, element)
    if kind is None:
        kind = guess_kind(tool, element, conns)
    out.kind = kind
    out.sections = " / ".join(c.seg.section.label() for c in conns)
    out.grp = fp.group(kind, conns[0].seg.section if conns else None)
    out.overrides = get_overrides(element)
    defaults = get_defaults(tool.Ifc.get())
    out.values = fp.effective(out.grp, defaults, out.overrides) if out.grp else {}
    try:
        out.sol = solve(tool, element, kind, conns, defaults, out.overrides)
        out.default_sol = solve(tool, element, kind, conns, defaults, {})
    except RefitError as e:
        out.error = str(e)
    return out


# --------------------------------------------------------------------------
# replacing a fitting by a type chosen by hand


def _fits(sec, seg_sec):
    from .terminals import same_size
    return sec is None or same_size(sec, seg_sec) or same_size(sec.swapped(), seg_sec)


def placements(tool, element, t):
    """Ways to put type t where the fitting is: [(error, world matrix, {occ port: (local 4x4, Conn)})],
    best first. Every port of t meets one joined segment: on its axis, facing along it."""
    import itertools
    import ifcopenshell.util.unit
    from .terminals import type_ports
    conns, other = connections(tool, element)
    if other:
        raise RefitError("every port of the fitting must be joined to a duct segment")
    unit = ifcopenshell.util.unit.calculate_unit_scale(tool.Ifc.get())
    tps = type_ports(t, unit)
    if len(tps) != len(conns):
        raise RefitError(f"{t.Name} has {len(tps)} port(s), the fitting is joined to {len(conns)}")
    out = []
    for perm in itertools.permutations(range(len(conns))):
        pairs = [(tps[i], conns[j]) for i, j in enumerate(perm)]
        if not all(_fits(sec, c.seg.section) for (_, _, sec), c in pairs):
            continue
        (_, m0, _), c0 = pairs[0]
        m0 = Matrix([list(r) for r in m0])
        z0 = m0.col[2].to_3d().normalized()
        r0 = z0.rotation_difference(c0.out).to_matrix().to_4x4()
        axis = c0.out
        rolls = []
        turning = [(Matrix([list(r) for r in m]), c) for (_, m, _), c in pairs[1:]]
        for mi, ci in turning:
            v = (r0 @ mi.col[2].to_3d())
            v = v - v.dot(axis) * axis
            w = ci.out - ci.out.dot(axis) * axis
            if v.length > 1e-3 and w.length > 1e-3:
                ang = v.angle(w)
                if v.cross(w).dot(axis) < 0:
                    ang = -ang
                rolls = [ang]
                break
        if not rolls:  # in line: width axis along the segment's, or turned by 90° steps
            v = r0 @ m0.col[0].to_3d()
            v = v - v.dot(axis) * axis
            w = c0.seg.x - c0.seg.x.dot(axis) * axis
            base = 0.0
            if v.length > 1e-3 and w.length > 1e-3:
                base = v.angle(w) * (1 if v.cross(w).dot(axis) >= 0 else -1)
            rolls = [base + k * math.pi / 2 for k in range(4)]
        for roll in rolls:
            rot = Matrix.Rotation(roll, 4, axis) @ r0
            p0 = rot @ m0.translation
            # slide along the first segment so the other ports land on their axes
            num = den = 0.0
            for mi, ci in turning:
                u = ci.out
                q = rot @ mi.translation - p0 + c0.near
                e0 = (q - ci.near) - (q - ci.near).dot(u) * u
                g = axis - axis.dot(u) * u
                num += e0.dot(g)
                den += g.dot(g)
            s = -num / den if den > 1e-9 else 0.0
            world = Matrix.Translation(c0.near + axis * s - p0) @ rot
            err, ok, poses = 0.0, True, {}
            for (name, m, _), c in pairs:
                m = Matrix([list(r) for r in m])
                wm = world @ m
                at, z = wm.translation, wm.col[2].to_3d().normalized()
                dist = ((at - c.near) - (at - c.near).dot(c.out) * c.out).length
                ang = math.degrees(z.angle(c.out))
                left = (c.far - at).dot(c.out)
                if dist > 0.005 or ang > 2 or left < MIN_LEFT:
                    ok = False
                    break
                err += dist * 1000 + ang
                poses[c.port] = (m, c)
            if ok:
                out.append((round(err, 3), world, poses))
    out.sort(key=lambda r: r[0])
    return out


def _order_like(tool, element, t, ways):
    """Ways sorted so the first is most like the element as it stands: the same port names on the
    same segments (flow keeps its direction), then the smallest turn from where it is now."""
    import ifcopenshell.util.element
    import ifcopenshell.util.unit
    from .terminals import type_ports
    unit = ifcopenshell.util.unit.calculate_unit_scale(tool.Ifc.get())
    cur_t = ifcopenshell.util.element.get_type(element)
    cur = tool.Ifc.get_object(element).matrix_world.copy()
    now = {}
    if cur_t is not None:
        tps = [(n, Matrix([list(r) for r in m])) for n, m, _ in type_ports(cur_t, unit)]
        for p in tool.System.get_ports(element):
            w = port_world(tool, p)
            now[p] = min(tps, key=lambda nm: ((cur @ nm[1]).translation - w).length)[0]
    new = [(n, Matrix([list(r) for r in m])) for n, m, _ in type_ports(t, unit)]

    def name_of(m):
        return min(new, key=lambda nm: (nm[1].translation - m.translation).length)[0]

    def score(way):
        err, world, poses = way
        miss = sum(1 for p, (m, _) in poses.items() if p in now and name_of(m) != now[p])
        turn = math.degrees((world.to_3x3() @ cur.to_3x3().inverted()).to_quaternion().angle)
        return (miss, round(turn, 1), err)

    return sorted(ways, key=score)


def replace(tool, context, element, t, variant=0, like_current=False):
    """Put type t in place of the element (variant: which of the fitting ways). A fitting is marked
    manual; an in-line product (like_current) keeps its flow direction and turn as far as it can."""
    ways = placements(tool, element, t)
    if not ways:
        raise RefitError(f"{t.Name} does not fit the route here (sizes, angles or room)")
    if like_current:
        ways = _order_like(tool, element, t, ways)
    err, world, poses = ways[variant % len(ways)]
    apply_type(tool, context, element, t, world, poses)
    if not like_current:
        set_state(tool, element, overrides={}, manual=True)
    return len(ways)
