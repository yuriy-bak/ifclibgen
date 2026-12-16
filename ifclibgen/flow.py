"""Flow direction in distribution networks (ducts, pipes): set, reverse, check, plan arrows.

Works on any IFC file, no Blender needed (Bonsai and later FreeCAD call it with their
open file). The direction is stored the IFC way: every IfcDistributionPort gets
FlowDirection SINK (the medium enters the element here) or SOURCE (it leaves here).
Two connected ports are always one SOURCE and one SINK.

The user sets the flow once per network, from a start element:
  * "from"  the air goes away from the start (supply: from the unit or from the
            open end where the network is fed);
  * "to"    the air comes to the start (exhaust: to the unit or to the open end
            that leads to a shaft or a central exhaust).
The start is a free port of an open end, a terminal, or a unit. The choice is kept
on the system (pset LibGen_Flow), so new elements get their flow from it later.

Directed products (types whose ports are made SINK/SOURCE, e.g. a VFL or a fan
unit) get their ports set by the flow too; check() then reports the ones that sit
backwards, the caller turns them round.

Every change goes through run(cmd, **kw), like systems.py.
"""

from collections import deque
from dataclasses import dataclass

import numpy as np

import ifcopenshell
import ifcopenshell.api
import ifcopenshell.util.element
import ifcopenshell.util.representation
import ifcopenshell.util.system
import ifcopenshell.util.unit

from . import systems as S
from .update import _match_ports, _type_ports, world_matrix

SOURCE, SINK = "SOURCE", "SINK"
FROM, TO, PORTS = "FROM", "TO", "PORTS"  # PORTS: a product sets every network by its inlets/outlets
PSET = "LibGen_Flow"

EXHAUST_TYPES = ("EXHAUST",)
SUPPLY_TYPES = ("VENTILATION", "AIRCONDITIONING")
EXHAUST_NAMES = ("EA", "RA", "EXHAUST", "RETURN", "ВЫТЯЖ", "В")
SUPPLY_NAMES = ("SA", "SUPPLY", "ПРИТОК", "П")


def flip(d):
    return {SOURCE: SINK, SINK: SOURCE}.get(d, d)


def defined(d):
    return d in (SOURCE, SINK)


def _run(f, run_api):
    return run_api or (lambda cmd, **kw: ifcopenshell.api.run(cmd, f, **kw))


def ports(element):
    return list(ifcopenshell.util.system.get_ports(element))


def partner(port):
    return ifcopenshell.util.system.get_connected_port(port)


def port_element(port):
    return ifcopenshell.util.system.get_port_element(port) if port is not None else None


def free_ports(element):
    return [p for p in ports(element) if partner(p) is None]


def is_terminal(element):
    return element.is_a("IfcFlowTerminal") or element.is_a("IfcAirTerminal")


def _set(port, d, changed):
    if port.FlowDirection != d:
        port.FlowDirection = d  # plain attribute: no api call needed, undo follows Bonsai's transaction
        changed.add(port)


# --------------------------------------------------------------------------
# directed products: which occurrence port is the type's Inlet / Outlet


def roles(element):
    """{occurrence port: 'SINK'|'SOURCE'} as the element's type wants it (its
    Inlet/Outlet), only for types that have such ports. {} for non-directed ones
    (segments, fittings, silencers)."""
    t = ifcopenshell.util.element.get_type(element)
    if t is None:
        return {}
    tports = {p.Name or f"#{p.id()}": p for p in ifcopenshell.util.system.get_ports(t)}
    wants = {n: p.FlowDirection for n, p in tports.items() if defined(p.FlowDirection)}
    if not wants:
        return {}
    f = element.file
    tol = 0.005 / ifcopenshell.util.unit.calculate_unit_scale(f)
    inv = np.linalg.inv(world_matrix(element.ObjectPlacement))
    match = _match_ports(ports(element), inv, _type_ports(t), tol)
    return {p: wants[n] for p, n in match.items() if n in wants}


def is_directed(element):
    return bool(roles(element))


# --------------------------------------------------------------------------
# systems


def _system_of(element):
    own = S.element_systems(element)
    return own[0] if len(own) == 1 else None


def _crossable(element, system):
    """Walk through this element? Elements of another system (or of several) are borders."""
    own = S.element_systems(element)
    if system is None:
        return len(own) <= 1
    return own == [system] or not own


def system_kind(system):
    """'supply', 'exhaust' or None (unknown: the user has to say)."""
    pt = getattr(system, "PredefinedType", None)
    if pt in EXHAUST_TYPES:
        return "exhaust"
    n = (system.Name or "").strip().upper()
    head = n.replace("-", " ").replace("_", " ").split()
    letters = "".join(c for c in (head[0] if head else "") if c.isalpha())
    for keys, kind in ((EXHAUST_NAMES, "exhaust"), (SUPPLY_NAMES, "supply")):
        for k in keys:
            if letters == k or (len(k) > 2 and k in n):
                return kind
    if pt in SUPPLY_TYPES:
        return "supply"
    return None


# --------------------------------------------------------------------------
# setting the flow


def _start_entries(element, mode, port=None):
    """Ports of the start element that face the outside of the network, and the
    direction they get. Raises ValueError when the start is ambiguous."""
    entry = SINK if mode == FROM else SOURCE
    if port is not None:
        return {port: entry}
    r = roles(element)
    if r:
        # a unit or a directed product: its inlet side (from) / outlet side (to) faces outside
        side = [p for p, d in r.items() if d == entry]
        return {p: entry for p in side}
    free = free_ports(element)
    if is_terminal(element) or not free and len(ports(element)) == 1:
        return {}
    if len(free) == 1:
        return {free[0]: entry}
    if not free:
        raise ValueError("start at an open end, a terminal or a unit: this element is joined on all sides")
    if len(free) == len(ports(element)) == 2:
        return {free[0]: entry}  # a lone segment: from where it was drawn
    raise ValueError("this element is joined to nothing")


def orient(f, start, mode=FROM, port=None, system=None, overwrite=True, remember=True, run_api=None):
    """Set the flow of the whole network joined to start. mode FROM: the air goes
    away from start, TO: it comes to start. port: the start's free port that is the
    network's open end (else found). overwrite=False keeps ports already set
    (new elements only), directed products are always set by the flow.
    Returns the set of changed ports."""
    if system is None:
        system = _system_of(start)
    if mode == PORTS:
        return _orient_by_ports(f, start, system, overwrite, remember, run_api)
    entries = _start_entries(start, mode, port)
    entry = SINK if mode == FROM else SOURCE
    changed = set()
    seen = {start.id()}
    todo = deque()

    for p in ports(start):
        if p in entries:
            if overwrite or not defined(p.FlowDirection):
                _set(p, entries[p], changed)
        elif partner(p) is not None or not entries:
            d = flip(entry)
            if not overwrite and defined(p.FlowDirection) and not roles(start):
                d = p.FlowDirection
            _set(p, d, changed)
            q = partner(p)
            if q is not None and p not in entries:
                todo.append((q, flip(p.FlowDirection)))
        else:
            _set(p, flip(entry), changed)  # another free end of the start element

    _walk(todo, seen, system, overwrite, changed)

    if remember and system is not None:
        remember_start(f, system, start, port if port is not None else _single(entries), mode, run_api)
    return changed


def _orient_by_ports(f, start, system, overwrite, remember, run_api):
    """Every network joined to a directed product (a unit, a VFL) gets its flow from the
    product's own inlets (SINK) and outlets (SOURCE), whatever system each is in."""
    r = roles(start)
    if not r:
        raise ValueError("this element has no inlets or outlets in its type: use From Here / To Here")
    changed = set()
    seen = {start.id()}
    for p in ports(start):
        d = r.get(p)
        if d is None:
            continue
        _set(p, d, changed)
        q = partner(p)
        if q is None:
            continue
        # a unit in several systems is their border: each network is walked in its own system
        net = system if system is not None else _system_of(port_element(q))
        _walk(deque([(q, flip(d))]), seen, net, overwrite, changed)
    if remember:
        for s in S.element_systems(start):
            remember_start(f, s, start, None, PORTS, run_api)
    return changed


def _walk(todo, seen, system, overwrite, changed):
    """Carry the flow on from (port, direction) pairs through the joined elements."""
    while todo:
        p, d = todo.popleft()
        e = port_element(p)
        if e is None or e.id() in seen:
            # a loop: leave the other side as it is, check() will tell if they disagree
            if e is not None and not defined(p.FlowDirection):
                _set(p, d, changed)
            continue
        seen.add(e.id())
        if not _crossable(e, system):
            if overwrite or not defined(p.FlowDirection):
                _set(p, d, changed)
            continue
        keep = not overwrite and not is_directed(e)
        if not (keep and defined(p.FlowDirection)):
            _set(p, d, changed)
        for q in ports(e):
            if q == p:
                continue
            if not (keep and defined(q.FlowDirection)):
                _set(q, flip(p.FlowDirection), changed)
            r = partner(q)
            if r is not None:
                todo.append((r, flip(q.FlowDirection)))


def _single(entries):
    return next(iter(entries)) if len(entries) == 1 else None


def remember_start(f, system, element, port, mode, run_api=None):
    run = _run(f, run_api)
    pset = ifcopenshell.util.element.get_pset(system, PSET)
    pset = f.by_id(pset["id"]) if pset else run("pset.add_pset", product=system, name=PSET)
    run("pset.edit_pset", pset=pset, properties={
        "Start": element.GlobalId, "StartPort": port.GlobalId if port is not None else "", "Mode": mode})


def stored_start(f, system):
    """(element, port or None, mode) kept on the system, or None."""
    ps = ifcopenshell.util.element.get_pset(system, PSET) or {}
    try:
        el = f.by_guid(ps["Start"])
    except (KeyError, RuntimeError):
        return None
    port = None
    if ps.get("StartPort"):
        try:
            port = f.by_guid(ps["StartPort"])
        except RuntimeError:
            port = None
    return el, port, ps.get("Mode") or FROM


def auto_start(f, system):
    """(element, port, mode) found without the user: the system's only open end or
    unit, the direction from the kind of system. Raises ValueError with the reason."""
    kind = system_kind(system)
    if kind is None:
        raise ValueError(f"{system.Name}: not clear if it is supply or exhaust, pick the start by hand")
    members = ifcopenshell.util.system.get_system_elements(system)
    cands = []
    for e in members:
        if is_terminal(e):
            continue
        outside = [p for p in ports(e) if partner(p) is None
                   or not _crossable(port_element(partner(p)), system)]
        if is_directed(e):
            if outside:
                cands.append((e, None))  # a unit at the border of the system
            continue
        cands += [(e, p) for p in outside if partner(p) is None]
    if len(cands) != 1:
        raise ValueError(f"{system.Name}: {len(cands) or 'no'} open ends or units, pick the start by hand")
    e, p = cands[0]
    if p is None:
        return e, None, PORTS  # a unit: its own inlets and outlets say it
    return e, p, (FROM if kind == "supply" else TO)


def refresh(f, system, run_api=None):
    """Give new elements of the system the flow (from the kept start, or the automatic
    one). Ports already set stay. Returns changed ports, or None if no start is known."""
    st = stored_start(f, system)
    if st is None:
        try:
            st = auto_start(f, system)
        except ValueError:
            return None
    el, port, mode = st
    try:
        return orient(f, el, mode, port=port, system=system, overwrite=False, remember=False, run_api=run_api)
    except ValueError:
        return None


def sync(element):
    """Set the element's ports from its neighbours (after it was turned round, or a new
    element between two known ones). Returns changed ports."""
    changed = set()
    known = {}
    for p in ports(element):
        q = partner(p)
        if q is not None and defined(q.FlowDirection):
            known[p] = flip(q.FlowDirection)
    for p, d in known.items():
        _set(p, d, changed)
    rest = [p for p in ports(element) if p not in known]
    if rest and known:
        vals = set(known.values())
        if vals == {SOURCE}:
            for p in rest:
                _set(p, SINK, changed)
        elif vals == {SINK}:
            for p in rest:
                _set(p, SOURCE, changed)
    return changed


# --------------------------------------------------------------------------
# main duct or terminal side of an in-line product (e.g. a VFL: the regulator goes on
# the main duct side, the plug-in joint on the terminal side, where there is no pressure)

SIDE_PSET = "LibGen_Installation"
SIDE_KEY = "SideParam"  # name of the type parameter: 0 = device at the Inlet, 1 = at the Outlet
# LibGen_Installation.SideMatch: parameters that must be equal in the two variants ("D")


def toward(port, limit=500):
    """Where the duct beyond this port leads: 'main' (a tee or another junction), 'terminal'
    (an air terminal at the end), 'free' (an open end) or None (a loop)."""
    seen = set()
    q = partner(port)
    for _ in range(limit):
        e = port_element(q)
        if e is None:
            return "free"
        if e.id() in seen:
            return None
        seen.add(e.id())
        if is_terminal(e):
            return "terminal"
        ps = ports(e)
        if len(ps) >= 3:
            return "main"
        rest = [p for p in ps if p != q]
        if not rest:
            return "terminal" if e.is_a("IfcFlowTerminal") else "free"
        q = partner(rest[0])
    return None


def main_port(element):
    """The port of a 2-port element that faces the main duct, or None if it is not clear
    (between two junctions, or nothing joined)."""
    ps = ports(element)
    if len(ps) != 2:
        return None
    a, b = (toward(p) for p in ps)
    rank = {"main": 2, "free": 1, "terminal": 0}
    if a is None or b is None or rank[a] == rank[b]:
        return None
    return ps[0] if rank[a] > rank[b] else ps[1]


def side_param(t):
    """(parameter name, value) if the type comes in two variants by side, else None."""
    if t is None:
        return None
    key = (ifcopenshell.util.element.get_pset(t, SIDE_PSET) or {}).get(SIDE_KEY)
    params = ifcopenshell.util.element.get_pset(t, "LibGen_Parameters") or {}
    if not key or key not in params:
        return None
    return key, int(round(float(params[key])))


def device_port(element):
    """The occurrence port on the side where the device body sits (its type's Inlet for 0,
    Outlet for 1), or None."""
    sp = side_param(ifcopenshell.util.element.get_type(element))
    if sp is None:
        return None
    want = SINK if sp[1] == 0 else SOURCE
    r = roles(element)
    return next((p for p, d in r.items() if d == want), None)


def device_toward_main(element):
    """True / False, or None when the main side or the device side is unknown."""
    m, d = main_port(element), device_port(element)
    if m is None or d is None:
        return None
    return m == d


def _port_sizes(t):
    """Type ports as (name, position in mm, size): what must match between the two variants.
    Sizes may be missing on a copy in a project, positions and names are always there."""
    unit = ifcopenshell.util.unit.calculate_unit_scale(t.file) * 1000
    out = []
    for p in ifcopenshell.util.system.get_ports(t):
        ps = ifcopenshell.util.element.get_pset(p, "Pset_DistributionPortTypeDuct") or {}
        at = tuple(round(float(c) * unit, 1) for c in world_matrix(p.ObjectPlacement)[:3, 3])
        out.append((p.Name or "", at, ps.get("NominalWidth")))
    return sorted(out, key=str)


def _same_ports(a, b):
    pa, pb = _port_sizes(a), _port_sizes(b)
    if len(pa) != len(pb):
        return False
    for (na, xa, wa), (nb, xb, wb) in zip(pa, pb):
        if na != nb or max(abs(i - j) for i, j in zip(xa, xb)) > 0.5:
            return False
        if wa is None or wb is None or abs(float(wa) - float(wb)) > 0.5:
            return False  # sizes unknown (lost on a copy): not enough to tell
    return True


def _params(t):
    return ifcopenshell.util.element.get_pset(t, "LibGen_Parameters") or {}


def _same_size(a, b):
    """By the parameters the template names in LibGen_Installation.SideMatch (e.g. "D"),
    else by the ports."""
    keys = (ifcopenshell.util.element.get_pset(a, SIDE_PSET) or {}).get("SideMatch")
    if keys:
        pa, pb = _params(a), _params(b)
        return all(k in pa and k in pb and pa[k] == pb[k] for k in (x.strip() for x in keys.split(",")) if k)
    return _same_ports(a, b)


def side_sibling(t, candidates):
    """The type among candidates that is t with the device on the other side: same source,
    class and ports, the side parameter the other way."""
    sp = side_param(t)
    if sp is None:
        return None
    src = _params(t).get("Source")
    for c in candidates:
        if c == t or c.is_a() != t.is_a():
            continue
        cp = side_param(c)
        if cp is None or cp[0] != sp[0] or cp[1] == sp[1]:
            continue
        if _params(c).get("Source") != src:
            continue
        if _same_size(t, c):
            return c
    return None


# --------------------------------------------------------------------------
# reversing


def reverse(elements):
    """Turn the flow of these elements round. 2-port fittings and products lying between
    two of them go with them, so a run picked by its segments turns as a whole.
    Returns changed ports."""
    group = {e.id(): e for e in elements}
    grown = True
    while grown:
        grown = False
        for e in list(group.values()):
            for n in S.neighbours(e):
                if n.id() in group or len(ports(n)) != 2:
                    continue
                if all(m.id() in group for m in S.neighbours(n)) and len(S.neighbours(n)) == 2:
                    group[n.id()] = n
                    grown = True
    changed = set()
    for e in group.values():
        for p in ports(e):
            if defined(p.FlowDirection):
                _set(p, flip(p.FlowDirection), changed)
    return changed


def downstream(element, system=None):
    """The element and everything the air reaches from it (following SOURCE ports)."""
    if system is None:
        system = _system_of(element)
    out, todo = {element.id(): element}, deque([element])
    while todo:
        e = todo.popleft()
        for p in ports(e):
            if p.FlowDirection != SOURCE:
                continue
            n = port_element(partner(p))
            if n is None or n.id() in out or not _crossable(n, system):
                continue
            out[n.id()] = n
            todo.append(n)
    return list(out.values())


def reverse_branch(element, system=None):
    """Turn round the branch from element downstream, and the port where it joins the rest.
    Returns (elements, changed ports)."""
    branch = downstream(element, system)
    ids = {e.id() for e in branch}
    changed = set()
    for e in branch:
        for p in ports(e):
            if defined(p.FlowDirection):
                _set(p, flip(p.FlowDirection), changed)
            q = partner(p)
            n = port_element(q)
            if n is not None and n.id() not in ids and defined(q.FlowDirection):
                _set(q, flip(q.FlowDirection), changed)
    return branch, changed


# --------------------------------------------------------------------------
# checking


@dataclass
class Issue:
    element: object
    kind: str  # undefined | collide | no_inlet | no_outlet | backwards
    text: str


def check(elements):
    """Problems of the flow in these elements (e.g. a system's members)."""
    out = []
    seen_pairs = set()
    for e in elements:
        ps = ports(e)
        if not ps:
            continue
        name = f"{e.Name or e.is_a()}"
        dirs = [p.FlowDirection for p in ps]
        if not all(defined(d) for d in dirs):
            if any(partner(p) is not None for p in ps):
                out.append(Issue(e, "undefined", f"{name}: no flow direction"))
            continue
        for p in ps:
            q = partner(p)
            if q is None or not defined(q.FlowDirection):
                continue
            key = tuple(sorted((p.id(), q.id())))
            if key in seen_pairs:
                continue
            seen_pairs.add(key)
            if p.FlowDirection == q.FlowDirection:
                other = port_element(q)
                what = "air meets head-on" if p.FlowDirection == SOURCE else "air drawn from both sides"
                out.append(Issue(e, "collide", f"{name} / {other.Name or other.is_a()}: {what}"))
        r = roles(e)
        if r:
            if any(p.FlowDirection != d for p, d in r.items()):
                out.append(Issue(e, "backwards", f"{name}: sits backwards to the flow"))
            continue
        if is_terminal(e) or len(ps) < 2:
            continue
        if set(dirs) == {SOURCE}:
            out.append(Issue(e, "no_inlet", f"{name}: air only leaves it"))
        elif set(dirs) == {SINK}:
            out.append(Issue(e, "no_outlet", f"{name}: air only enters it"))
    return out


def check_system(system):
    return check(ifcopenshell.util.system.get_system_elements(system))


# --------------------------------------------------------------------------
# geometry helpers (file units)


def port_point(port):
    return world_matrix(port.ObjectPlacement)[:3, 3]


def flow_axis(element):
    """(inlet point, outlet point) of a 2-port element with its flow set, else None."""
    ps = ports(element)
    if len(ps) != 2:
        return None
    a, b = ps
    if a.FlowDirection == SOURCE and b.FlowDirection == SINK:
        a, b = b, a
    elif not (a.FlowDirection == SINK and b.FlowDirection == SOURCE):
        return None
    return port_point(a), port_point(b)


def _section_size(element, unit):
    """Largest size of the duct's profile, in metres (0.2 if unknown)."""
    mat = ifcopenshell.util.element.get_material(element, should_skip_usage=True)
    prof = None
    if mat is not None and mat.is_a("IfcMaterialProfileSet"):
        prof = mat.CompositeProfile or (mat.MaterialProfiles[0].Profile if mat.MaterialProfiles else None)
    if prof is None:
        return 0.2
    for attr in ("Radius",):
        if getattr(prof, attr, None):
            return 2 * getattr(prof, attr) * unit
    if getattr(prof, "XDim", None):
        return max(prof.XDim, prof.YDim) * unit
    return 0.2


def arrow_points(a, b, size, up=(0, 0, 1), length=None):
    """Arrow from the middle of a-b along a->b: (shaft [p, q], head [l, tip, r]) or None.
    a, b in metres; size: the duct's width, scales the arrow."""
    a, b = np.asarray(a, float), np.asarray(b, float)
    v = b - a
    n = np.linalg.norm(v)
    if n < 1e-6:
        return None
    d = v / n
    L = length or min(max(2.0 * size, 0.25), 0.6)
    L = min(L, 0.6 * n)
    if L < 0.05:
        return None
    side = np.cross(np.asarray(up, float), d)
    if np.linalg.norm(side) < 1e-6:
        return None  # vertical: no arrow in plan
    side /= np.linalg.norm(side)
    m = (a + b) / 2
    tail, tip = m - d * L / 2, m + d * L / 2
    h = min(L * 0.35, 0.15)
    return [tail, tip], [tip - d * h + side * h * 0.6, tip, tip - d * h - side * h * 0.6]


# --------------------------------------------------------------------------
# plan arrows: IfcAnnotation lines in a drawing's group (Bonsai's own kind of 2D
# linework: its SVG plans print only annotations as lines, not curves of elements).
# Each arrow knows its segment (pset LibGen_FlowArrow), so it follows later changes.

ARROW_PSET = "LibGen_FlowArrow"
ARROW_TYPE = "LINEWORK"


def drawing_group(drawing):
    for rel in drawing.HasAssignments or []:
        if rel.is_a("IfcRelAssignsToGroup") and rel.RelatingGroup.ObjectType == "DRAWING":
            return rel.RelatingGroup
    return None


def drawing_target_view(drawing):
    ps = ifcopenshell.util.element.get_pset(drawing, "EPset_Drawing") or {}
    return ps.get("TargetView") or "PLAN_VIEW"


def annotation_context(f, target_view="PLAN_VIEW", run_api=None):
    run = _run(f, run_api)
    ctx = ifcopenshell.util.representation.get_context(f, "Plan", "Annotation", target_view)
    if ctx is not None:
        return ctx
    plan = ifcopenshell.util.representation.get_context(f, "Plan")
    if plan is None:
        plan = run("context.add_context", context_type="Plan")
    return run("context.add_context", context_type="Plan", context_identifier="Annotation",
               target_view=target_view, parent=plan)


def arrow_annotations(f, drawing=None):
    """{segment GlobalId: [annotation]} of flow arrows (in one drawing, or all)."""
    out = {}
    group = drawing_group(drawing) if drawing is not None else None
    if drawing is not None and group is None:
        return out
    cands = ([e for rel in group.IsGroupedBy or [] for e in rel.RelatedObjects]
             if group is not None else f.by_type("IfcAnnotation"))
    for e in cands:
        if not e.is_a("IfcAnnotation"):
            continue
        ps = ifcopenshell.util.element.get_pset(e, ARROW_PSET)
        if ps:
            out.setdefault(ps.get("Segment") or "", []).append(e)
    return out


def _arrow_items(f, element):
    """Two IfcIndexedPolyCurve (shaft, head) in world file units, or None."""
    if not element.is_a("IfcFlowSegment"):
        return None
    ax = flow_axis(element)
    if ax is None:
        return None
    unit = ifcopenshell.util.unit.calculate_unit_scale(f)
    pts = arrow_points(ax[0] * unit, ax[1] * unit, _section_size(element, unit))
    if pts is None:
        return None
    return [f.createIfcIndexedPolyCurve(f.createIfcCartesianPointList3D(
        [tuple(float(c) / unit for c in p) for p in line]), None, False) for line in pts]


def _put_items(f, annotation, items, ctx, run_api=None):
    run = _run(f, run_api)
    for r in list(annotation.Representation.Representations if annotation.Representation else []):
        run("geometry.unassign_representation", product=annotation, representation=r)
        run("geometry.remove_representation", representation=r)
    rep = f.createIfcShapeRepresentation(ctx, "Annotation", "Curve3D", items)
    run("geometry.assign_representation", product=annotation, representation=rep)


def _remove(f, annotation, run_api=None, on_remove=None):
    if on_remove is not None:
        on_remove(annotation)  # e.g. Bonsai: delete its Blender object first
    _run(f, run_api)("root.remove_product", product=annotation)


def add_drawing_arrows(f, drawing, segments, run_api=None, on_remove=None):
    """Flow arrows in the drawing for these segments (old ones of the drawing replaced).
    Returns (made annotations, GlobalIds of removed ones)."""
    run = _run(f, run_api)
    group = drawing_group(drawing)
    if group is None:
        raise ValueError("not a drawing: it has no drawing group")
    removed = [a.GlobalId for lst in arrow_annotations(f, drawing).values() for a in lst]
    for lst in arrow_annotations(f, drawing).values():
        for a in lst:
            _remove(f, a, run_api, on_remove)
    ctx = annotation_context(f, drawing_target_view(drawing), run_api)
    made = []
    for seg in segments:
        items = _arrow_items(f, seg)
        if items is None:
            continue
        a = run("root.create_entity", ifc_class="IfcAnnotation", name="Flow Arrow")
        a.ObjectType = ARROW_TYPE
        run("geometry.edit_object_placement", product=a)
        _put_items(f, a, items, ctx, run_api)
        pset = run("pset.add_pset", product=a, name=ARROW_PSET)
        run("pset.edit_pset", pset=pset, properties={"Segment": seg.GlobalId})
        made.append(a)
    if made:
        run("group.assign_group", group=group, products=made)
    return made, removed


def update_arrows(f, segments, run_api=None, on_remove=None):
    """Arrows already made for these segments follow their flow (in every drawing); the
    ones whose segment lost its flow go. Returns (changed annotations, removed GlobalIds)."""
    by_seg = arrow_annotations(f)
    changed, removed = [], []
    run = _run(f, run_api)
    for seg in segments:
        for a in by_seg.get(seg.GlobalId, []):
            items = _arrow_items(f, seg)
            if items is None:
                removed.append(a.GlobalId)
                _remove(f, a, run_api, on_remove)
                continue
            ctx = a.Representation.Representations[0].ContextOfItems if a.Representation else \
                annotation_context(f, run_api=run_api)
            _put_items(f, a, items, ctx, run_api)
            changed.append(a)
    return changed, removed


def remove_drawing_arrows(f, drawing=None, run_api=None, on_remove=None):
    """Remove flow arrows from the drawing (or from all). Returns how many."""
    gone = [a for lst in arrow_annotations(f, drawing).values() for a in lst]
    for a in gone:
        _remove(f, a, run_api, on_remove)
    return len(gone)
