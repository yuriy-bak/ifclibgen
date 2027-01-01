"""Apply to Selected: give selected duct segments another section (size or shape) and bring
what joins them along: standard fittings are rebuilt, a transition goes in where the new
section meets an old one, silencers and library products of the run are swapped for the
same kind in the new size when there is one; the rest is listed in a report."""

import bpy
from mathutils import Vector

from . import refit
from .ducts import (MATERIAL, TOL, Seg, _bonsai, connect_nearest, ensure_fitting_type, ensure_segment_type,
                    frame_matrix, place_fitting, port_world, segment_ports, segments, silencer_info, trim_to)
from .ifcundo import ifc_undo

ALIGN_ITEMS = [("CENTRE", "Centre", "Keep the duct axis"),
               ("TOP", "Top", "Keep the top of horizontal ducts (e.g. under the ceiling)"),
               ("BOTTOM", "Bottom", "Keep the bottom of horizontal ducts")]
SIDE_ITEMS = [("CENTRE", "Centre", "Keep the duct axis across"),
              ("EDGE", "Edge", "Keep one side face in place (Other Side: the opposite one)"),
              ("CURSOR", "Toward Cursor", "Keep the side face nearest the 3D cursor in place")]


class IFCLIB_PG_report_item(bpy.types.PropertyGroup):
    guid: bpy.props.StringProperty()
    text: bpy.props.StringProperty()


def set_report(context, rows):
    """rows: [(element, text)] shown under Apply to Selected, each with a select button."""
    rep = context.scene.ifclib_report
    rep.clear()
    for el, text in rows:
        it = rep.add()
        it.guid = getattr(el, "GlobalId", "") or ""
        it.text = f"{el.Name or el.is_a()}: {text}" if el is not None else text


def _vertical_size(sec, x, y):
    z = Vector((0, 0, 1))
    if sec.shape == "round":
        return sec.d
    return abs(z.dot(x)) * sec.w + abs(z.dot(y)) * sec.h


class _Old:
    def __init__(self, seg):
        self.section = seg.section
        self.x, self.y = seg.x.copy(), seg.y.copy()


def _shift(tool, context, obj, dz):
    if abs(dz) < 1e-7:
        return
    m = obj.matrix_world.copy()
    m.translation.z += dz
    obj.matrix_world = m
    context.view_layer.update()
    bpy.ops.bim.edit_object_placement(obj=obj.name)


def _shift_by(tool, context, obj, v):
    if v.length < 1e-7:
        return
    m = obj.matrix_world.copy()
    m.translation += v
    obj.matrix_world = m
    context.view_layer.update()
    bpy.ops.bim.edit_object_placement(obj=obj.name)


def _extent(sec, v, x, y):
    """Size of the section along v (unit, across the axis), m."""
    if sec.shape == "round":
        return sec.d / 1000
    return (abs(v.dot(x)) * sec.w + abs(v.dot(y)) * sec.h) / 1000


def _snap_side(seg, want):
    """The side direction of seg (±x or ±y of its profile) closest to want; None if want
    has nothing across the axis."""
    w = want - want.dot(seg.dir) * seg.dir
    if w.length < 1e-6:
        return None
    w.normalize()
    return max((seg.x, -seg.x, seg.y, -seg.y), key=lambda c: c.dot(w)).copy()


def _first_side(seg, side, other, cursor):
    if side == "CURSOR":
        _, foot, perp = seg.project(cursor)
        return _snap_side(seg, perp)
    z = Vector((0, 0, 1))
    h = seg.dir.cross(z) if abs(seg.dir.z) < 0.99 else seg.x
    v = _snap_side(seg, h)
    return -v if (v is not None and other) else v


def _junction_dirs(a, b, j):
    """Travel directions: along a toward the junction point j, along b away from it."""
    ma, mb = (a.start + a.end) / 2, (b.start + b.end) / 2
    at = a.dir if a.dir.dot(j - ma) >= 0 else -a.dir
    bt = b.dir if b.dir.dot(mb - j) >= 0 else -b.dir
    return at, bt


def side_vectors(tool, segs, side, other, cursor):
    """{segment element: unit side vector} — the face that stays in place, the same physical
    side along the run: through a bend the inner side stays inner, straight on it stays."""
    import ifcopenshell.util.system
    by_el = {s.element: s for s in segs}
    adj = {e: [] for e in by_el}
    for e, s in by_el.items():
        for sp in segment_ports(tool, e):
            c = tool.System.get_connected_port(sp)
            if c is None:
                continue
            ne = ifcopenshell.util.system.get_port_element(c)
            if ne in by_el:
                adj[e].append((ne, port_world(tool, sp)))
                continue
            for p in tool.System.get_ports(ne):
                q = tool.System.get_connected_port(p)
                oe = ifcopenshell.util.system.get_port_element(q) if q is not None else None
                if oe in by_el and oe != e:
                    adj[e].append((oe, port_world(tool, sp)))

    def touches_old(e):
        for sp in segment_ports(tool, e):
            c = tool.System.get_connected_port(sp)
            if c is not None and ifcopenshell.util.system.get_port_element(c) not in by_el:
                return True
        return False

    out = {}
    order = [e for e in by_el if touches_old(e)] + list(by_el)
    for start in order:
        if start in out:
            continue
        v = _first_side(by_el[start], side, other, cursor)
        if v is None:
            continue
        out[start] = v
        queue = [start]
        while queue:
            e = queue.pop(0)
            a, sa = by_el[e], out[e]
            for ne, j in adj[e]:
                if ne in out:
                    continue
                b = by_el[ne]
                at, bt = _junction_dirs(a, b, j)
                turn = sa.dot(bt)
                want = -at * (1 if turn > 0 else -1) if abs(turn) > 0.3 else sa
                nv = _snap_side(b, want)
                if nv is not None:
                    out[ne] = nv
                    queue.append(ne)
    return out


def _width_axis(old, d):
    y = old.x - old.x.dot(d) * d
    return y.normalized() if y.length > 1e-6 else d.orthogonal().normalized()


def _old_oriented(old, y):
    """The old section with its width along y (y across the axis)."""
    from .ifclibgen.fittings import Section
    s = old.section
    if s.shape == "round":
        return s
    along = abs(y.dot(old.x)) * s.w + abs(y.dot(old.y)) * s.h
    across = abs(y.dot(old.x)) * s.h + abs(y.dot(old.y)) * s.w
    return Section.rect(round(along, 2), round(across, 2))


def insert_transition(tool, context, fixed_port, seg_el, old):
    """A transition from fixed_port (old section, stays) into the changed segment seg_el, which
    is trimmed back; eccentric if the segment's axis moved. Returns the transition element."""
    from .ifclibgen import fitting_params as fp
    seg = Seg(tool, tool.Ifc.get_object(seg_el))
    inlet = port_world(tool, fixed_port)
    near, far = (seg.start, seg.end) if (seg.start - inlet).length < (seg.end - inlet).length else (seg.end, seg.start)
    d = (far - near).normalized()
    y = _width_axis(old, d)
    z = d.cross(y)
    sa, sb = _old_oriented(old, y), seg.oriented(y)
    off = far - (inlet + d * (far - inlet).dot(d))
    ow, oh = round(off.dot(y) * 1000, 1), round(off.dot(z) * 1000, 1)
    pkg = fp.transition(sa, sb, ow, oh, refit.get_defaults(tool.Ifc.get()))
    length = pkg.types[0].params["Length"] / 1000
    outlet = inlet + d * length + off
    if (far - outlet).dot(d) < refit.MIN_LEFT:
        raise refit.RefitError(f"no room for a transition {sa.label()}-{sb.label()} ({length * 1000:.0f} mm)")
    # unhook the segment from the fixed port, trim it, place and join the transition
    for p in segment_ports(tool, seg_el):
        if tool.System.get_connected_port(p) == fixed_port:
            tool.Ifc.run("system.disconnect_port", port=p)
    if tool.System.get_connected_port(fixed_port) is not None:
        tool.Ifc.run("system.disconnect_port", port=fixed_port)
    trim_to(tool, seg, near, outlet)
    ftype, _ = ensure_fitting_type(tool, pkg)
    obj, el = place_fitting(tool, context, ftype, frame_matrix(inlet, d, y))
    context.view_layer.update()
    connect_nearest(tool, segment_ports(tool, el), [fixed_port] + segment_ports(tool, seg_el))
    from .systems_ui import adopt
    adopt(tool, [el, seg_el])
    return el


def drop_transition(tool, context, element, prefer=()):
    """A transition whose two segments now have one section, in one line: it goes, one segment
    (a changed one, from `prefer`) is drawn on to the other and their ports are joined.
    Returns True when dropped; False when it is still needed (sizes differ or the axes are offset)."""
    conns, other = refit.connections(tool, element)
    if len(conns) != 2 or other:
        return False
    a, b = conns
    if a.out.dot(b.out) > -0.9999:
        return False
    y = (a.seg.x - a.seg.x.dot(a.out) * a.out)
    if y.length < 1e-6:
        y = a.seg.y - a.seg.y.dot(a.out) * a.out
    y.normalize()
    if not refit._same(a.seg.oriented(y), b.seg.oriented(y)):
        return False
    off = b.near - a.near
    off = off - a.out * off.dot(a.out)
    if off.length > TOL:
        return False  # an offset: still a fitting of its own
    if b.element in prefer and a.element not in prefer:
        a, b = b, a
    _delete(tool, element)
    context.view_layer.update()
    seg = Seg(tool, tool.Ifc.get_object(a.element))
    trim_to(tool, seg, a.near, b.near)
    context.view_layer.update()
    connect_nearest(tool, segment_ports(tool, a.element), segment_ports(tool, b.element))
    return True


def _same_pipe(tool, a, b):
    """Two pipe segments of one outer Ø and wall (their types' profiles)."""
    import ifcopenshell.util.element
    from .families import size_of_type
    ta, tb = ifcopenshell.util.element.get_type(a), ifcopenshell.util.element.get_type(b)
    if ta is None or tb is None:
        return False
    if ta == tb:
        return True
    sa, sb = size_of_type(tool, ta), size_of_type(tool, tb)
    return sa is not None and sb is not None and sa[2].same(sb[2])


def drop_pipe_transition(tool, context, element, segs, prefer=()):
    """A Bonsai transition between two pipes that now have one size, in one line: it goes, one pipe
    (a changed one) is drawn on to the other and their ports are joined. False when still needed."""
    from .ducts import trim_to
    a, b = segs
    if not _same_pipe(tool, a, b):
        return False
    oa, ob = tool.Ifc.get_object(a), tool.Ifc.get_object(b)
    a0, a1 = tool.Model.get_flow_segment_axis(oa)
    b0, b1 = tool.Model.get_flow_segment_axis(ob)
    da, db = (a1 - a0).normalized(), (b1 - b0).normalized()
    if abs(da.dot(db)) < 0.9999:
        return False
    off = b0 - a0
    if (off - da * off.dot(da)).length > TOL:
        return False  # offset: Bonsai's transition stays
    # the ends that face each other
    an, bn = min(((x, y) for x in (a0, a1) for y in (b0, b1)), key=lambda xy: (xy[0] - xy[1]).length)
    if b in prefer and a not in prefer:
        a, b, oa, ob, a0, a1, an, bn = b, a, ob, oa, b0, b1, bn, an
    _delete(tool, element)
    context.view_layer.update()

    class _S:  # what trim_to needs
        pass
    sg = _S()
    sg.obj, sg.start, sg.end = oa, a0, a1
    trim_to(tool, sg, an, bn)
    context.view_layer.update()
    connect_nearest(tool, segment_ports(tool, a), segment_ports(tool, b))
    return True


def _family_type(tool, t, old_sec, new_sec):
    """The same product in the new size: the type name with the size swapped, from the
    project or the library folder."""
    import os
    from .terminals import ensure_library_type, library_types
    name = t.Name or ""
    olds = [old_sec.label()] + ([old_sec.swapped().label()] if old_sec.shape == "rect" else [])
    news = [new_sec.label()] + ([new_sec.swapped().label()] if new_sec.shape == "rect" else [])
    tok = next((o for o in olds if o in name), None)
    if tok is None:
        return None
    wanted = [name.replace(tok, n) for n in news]
    for cand in tool.Ifc.get().by_type(t.is_a()):
        if cand.Name in wanted:
            return cand
    for path, gid, nm, cls, pre, et in library_types((t.is_a(),)):
        if nm in wanted:
            return ensure_library_type(tool, path, gid)
    return None


def apply_section(tool, context, objs, new_sec, align="CENTRE", material=MATERIAL, side="CENTRE",
                  other_side=False, family=None, series=""):
    """Returns (counts dict, report rows)."""
    import ifcopenshell.util.system
    from .ifclibgen import fittings
    segs = [s for s in segments(tool, objs) if not refit._is_flex(s.element)]
    counts = {"segments": 0, "rebuilt": 0, "transitions": 0, "swapped": 0, "dropped": 0}
    rows = []
    if not segs:
        return counts, rows
    t, _ = ensure_segment_type(tool, new_sec, material, family=family, series=series)
    sides = side_vectors(tool, segs, side, other_side, context.scene.cursor.location.copy()) \
        if side != "CENTRE" else {}
    old, shift = {}, {}
    for s in segs:
        same = s.section.shape == new_sec.shape and abs(s.section.width - new_sec.width) < 0.05 \
            and abs(s.section.height - new_sec.height) < 0.05
        if same:
            import ifcopenshell.util.element
            if ifcopenshell.util.element.get_type(s.element) != t:  # another family of this size
                bpy.ops.object.select_all(action="DESELECT")
                bpy.ops.bim.assign_type(relating_type=t.id(), related_object=s.obj.name)
                counts["segments"] += 1
            continue
        old[s.element] = _Old(s)
        bpy.ops.object.select_all(action="DESELECT")
        bpy.ops.bim.assign_type(relating_type=t.id(), related_object=s.obj.name)
        dz = 0.0
        if align != "CENTRE" and abs(s.dir.z) < 0.01:
            new_v = _vertical_size(new_sec, s.x, s.y)
            dz = (_vertical_size(s.section, s.x, s.y) - new_v) / 2000 * (1 if align == "TOP" else -1)
        lat = Vector((0.0, 0.0, 0.0))
        sv = sides.get(s.element)
        if sv is not None:
            lat = sv * (_extent(s.section, sv, s.x, s.y) - _extent(new_sec, sv, s.x, s.y)) / 2
            if align != "CENTRE" and abs(s.dir.z) < 0.01:
                lat.z = 0.0  # the height is Align's
        move = Vector((0, 0, dz)) + lat
        shift[s.element] = tuple(round(c, 6) for c in move)
        _shift_by(tool, context, tool.Ifc.get_object(s.element), move)
        counts["segments"] += 1
    context.view_layer.update()
    changed = set(old)
    done = set()

    def transitions_for(element, ports_to_changed):
        for p, seg_el in ports_to_changed:
            try:
                insert_transition(tool, context, p, seg_el, old[seg_el])
                counts["transitions"] += 1
            except refit.RefitError as e:
                rows.append((element, str(e)))

    for seg_el in list(changed):
        for sp in segment_ports(tool, seg_el):
            c = tool.System.get_connected_port(sp)
            if c is None:
                continue
            ne = ifcopenshell.util.system.get_port_element(c)
            if ne in changed or ne in done:
                continue
            if ne.is_a("IfcDuctSegment"):
                transitions_for(ne, [(c, seg_el)])  # an old segment joined straight to a changed one
                continue
            done.add(ne)
            # the neighbour's ports that lead to changed segments
            links = []
            for p in tool.System.get_ports(ne):
                q = tool.System.get_connected_port(p)
                e = ifcopenshell.util.system.get_port_element(q) if q is not None else None
                if e in changed:
                    links.append((p, e))
            all_ports = list(tool.System.get_ports(ne))
            all_changed = len(links) == len(all_ports)
            kind = refit.standard_kind(ne)
            if kind == "TRANSITION" and not refit.is_manual(ne):
                try:
                    if drop_transition(tool, context, ne, changed):
                        counts["dropped"] += 1
                        continue
                except refit.RefitError as e:
                    rows.append((ne, f"not dropped: {e}"))
            if kind and not refit.is_manual(ne):
                try:
                    refit.refit(tool, context, ne)
                    counts["rebuilt"] += 1
                except refit.SectionMismatch:
                    transitions_for(ne, links)
                except refit.RefitError as e:
                    if all_changed:  # at a boundary the fitting keeps the old size anyway
                        rows.append((ne, f"kept: {e}"))
                    transitions_for(ne, links)
                continue
            dzs = {shift.get(e, (0.0, 0.0, 0.0)) for _, e in links}
            sec, params = silencer_info(ne)
            if sec is not None and all_changed and len(dzs) == 1:
                try:
                    obj = tool.Ifc.get_object(ne)
                    _shift_by(tool, context, obj, Vector(dzs.pop()))
                    from .ducts import resize_inline
                    pkg = fittings.silencer(Seg(tool, tool.Ifc.get_object(links[0][1])).section,
                                            float(params.get("Length", 900)))
                    resize_inline(tool, context, obj, pkg, "Centre")
                    counts["swapped"] += 1
                    continue
                except Exception as e:
                    rows.append((ne, f"silencer kept: {e}"))
            elif all_changed and len(all_ports) == 2 and len(dzs) == 1 and not refit.is_manual(ne):
                import ifcopenshell.util.element
                tt = ifcopenshell.util.element.get_type(ne)
                first = old[links[0][1]].section
                nt = _family_type(tool, tt, first, new_sec) if tt is not None else None
                if nt is not None:
                    try:
                        _shift_by(tool, context, tool.Ifc.get_object(ne), Vector(dzs.pop()))
                        ways = refit.placements(tool, ne, nt)
                        if ways:
                            _, world, poses = ways[0]
                            refit.apply_type(tool, context, ne, nt, world, poses)
                            counts["swapped"] += 1
                            rows.append((ne, f"now {nt.Name}: check its direction"))
                            continue
                    except refit.RefitError:
                        pass
                rows.append((ne, "kept in the old size" + ("" if nt else ": no type of the new size")))
            else:
                rows.append((ne, "kept in the old size"))
            transitions_for(ne, links)
    return counts, rows


# --------------------------------------------------------------------------
# pipes: Bonsai's own bends and transitions are made again


def _bbim(element):
    import json
    import ifcopenshell.util.element
    t = ifcopenshell.util.element.get_type(element)
    ps = ifcopenshell.util.element.get_pset(t, "BBIM_Fitting") if t is not None else None
    if not ps:
        return None, {}
    try:
        return t.PredefinedType, json.loads(ps.get("Data") or "{}")
    except ValueError:
        return t.PredefinedType, {}


def _pipe_links(tool, element):
    """[(port of element, its connected port, the other element)]."""
    import ifcopenshell.util.system
    out = []
    for p in tool.System.get_ports(element):
        c = tool.System.get_connected_port(p)
        if c is not None:
            out.append((p, c, ifcopenshell.util.system.get_port_element(c)))
    return out


def _disconnect(tool, a, b):
    for p, c, e in _pipe_links(tool, a):
        if e == b:
            tool.Ifc.run("system.disconnect_port", port=p)


def _delete(tool, element):
    for p, c, e in _pipe_links(tool, element):
        tool.Ifc.run("system.disconnect_port", port=p)
    obj = tool.Ifc.get_object(element)
    if obj is not None:
        tool.Geometry.delete_ifc_object(obj)


def _new_fitting(tool, before):
    now = set(tool.Ifc.get().by_type("IfcPipeFitting"))
    new = list(now - before)
    return new[0] if new else None


def _add_transition(tool, a, b, data=None):
    before = set(tool.Ifc.get().by_type("IfcPipeFitting"))
    si = _si(tool)
    sl = float((data or {}).get("start_length", 0.05 / si)) * si
    el = float((data or {}).get("end_length", 0.05 / si)) * si
    r = bpy.ops.bim.mep_add_transition(start_segment_id=a.id(), end_segment_id=b.id(), start_length=sl, end_length=el)
    f = _new_fitting(tool, before)
    if "FINISHED" not in r or f is None:
        raise refit.RefitError("Bonsai could not add a transition here")
    return f


def _si(tool):
    import ifcopenshell.util.unit
    return ifcopenshell.util.unit.calculate_unit_scale(tool.Ifc.get())


def _stub(tool, context, seg_el, near_port, old_type, length=0.1):
    """Split a short piece of the old size off the changed pipe at near_port's end; returns
    (stub element, rest element) joined by their ports."""
    from bonsai.bim.module.model.mep import split_mep_segment
    obj = tool.Ifc.get_object(seg_el)
    a, b = tool.Model.get_flow_segment_axis(obj)
    near = port_world(tool, near_port)
    total = (b - a).length
    at_start = (a - near).length < (b - near).length
    cut = length if at_start else total - length
    new_obj = split_mep_segment(obj, cut)
    if new_obj is None:
        raise refit.RefitError("the pipe is too short for a transition")
    first, second = seg_el, tool.Ifc.get_entity(new_obj)
    stub, rest = (first, second) if at_start else (second, first)
    bpy.ops.object.select_all(action="DESELECT")
    bpy.ops.bim.assign_type(relating_type=old_type.id(), related_object=tool.Ifc.get_object(stub).name)
    _disconnect(tool, stub, rest)
    # a gap for Bonsai's transition to fill
    _gap(tool, context, stub, rest, 0.1)
    return stub, rest


def _gap(tool, context, fixed, moving, gap):
    """Pull the end of `moving` that touches `fixed` back by gap (m)."""
    from .ducts import trim_to
    fa, fb = tool.Model.get_flow_segment_axis(tool.Ifc.get_object(fixed))
    obj = tool.Ifc.get_object(moving)
    a, b = tool.Model.get_flow_segment_axis(obj)
    near, far = min(((a, b), (b, a)), key=lambda ab: min((ab[0] - fa).length, (ab[0] - fb).length))
    if (far - near).length <= gap + 0.01:
        raise refit.RefitError("the pipe is too short for a transition")

    class _S:  # what trim_to needs
        pass
    s = _S()
    s.obj, s.start, s.end = obj, a, b
    trim_to(tool, s, near, near + (far - near).normalized() * gap)
    context.view_layer.update()


def apply_pipe_section(tool, context, objs, t):
    """Pipes: segments to type t; Bonsai bends and transitions between changed pipes are made
    again in the new size; where the new size meets the old one a Bonsai transition goes in;
    a transition between two pipes of one size in one line goes."""
    import ifcopenshell.util.element
    counts = {"segments": 0, "rebuilt": 0, "transitions": 0, "swapped": 0, "dropped": 0}
    rows = []
    old = {}
    for o in objs:
        el = tool.Ifc.get_entity(o)
        if el is None or not el.is_a("IfcPipeSegment"):
            continue
        ot = ifcopenshell.util.element.get_type(el)
        if ot == t:
            continue
        old[el] = ot
        bpy.ops.object.select_all(action="DESELECT")
        bpy.ops.bim.assign_type(relating_type=t.id(), related_object=o.name)
        counts["segments"] += 1
    context.view_layer.update()
    changed = set(old)
    si = _si(tool)
    done = set()
    for seg_el in list(changed):
        for sp, c, ne in _pipe_links(tool, seg_el):
            if ne in changed or ne in done:
                continue
            try:
                if ne.is_a("IfcPipeSegment"):  # old pipe straight on a changed one
                    _disconnect(tool, seg_el, ne)
                    _gap(tool, context, ne, seg_el, 0.1)
                    done.add(_add_transition(tool, ne, seg_el))
                    counts["transitions"] += 1
                    continue
                done.add(ne)
                kind, data = _bbim(ne)
                links = _pipe_links(tool, ne)
                segs = [e for _, _, e in links if e.is_a("IfcPipeSegment")]
                if kind == "BEND" and len(segs) == 2 and all(e in changed for e in segs):
                    before = set(tool.Ifc.get().by_type("IfcPipeFitting"))
                    r = bpy.ops.bim.mep_add_bend(
                        start_segment_id=segs[0].id(), end_segment_id=segs[1].id(), editing_bend_id=ne.id(),
                        radius=float(data.get("radius", 0.2 / si)) * si,
                        start_length=float(data.get("start_length", 0.1 / si)) * si,
                        end_length=float(data.get("end_length", 0.1 / si)) * si)
                    nb = _new_fitting(tool, before)
                    if "FINISHED" not in r or nb is None:
                        raise refit.RefitError("Bonsai could not make the bend again")
                    done.add(nb)
                    counts["rebuilt"] += 1
                elif kind == "TRANSITION" and len(segs) == 2:
                    if drop_pipe_transition(tool, context, ne, segs, changed):
                        counts["dropped"] += 1
                        continue
                    _delete(tool, ne)
                    done.add(_add_transition(tool, segs[0], segs[1], data))
                    counts["rebuilt"] += 1
                else:
                    # the fitting stays in the old size: a short pipe of the old size, then a transition
                    for p, q, e in links:
                        if e in changed:
                            stub, rest = _stub(tool, context, e, q, old[e])
                            done.add(_add_transition(tool, stub, rest))
                            counts["transitions"] += 1
                    if kind != "BEND":
                        rows.append((ne, "kept in the old size"))
            except refit.RefitError as e:
                rows.append((ne, str(e)))
    return counts, rows


@ifc_undo
class IFCLIB_OT_apply_section(bpy.types.Operator):
    """Give the selected segments the section on the panel: standard fittings around them are rebuilt,
a transition goes in where the new section meets an old one, silencers and products of the run follow
(same kind in the new size); the rest is listed below"""
    bl_idname = "ifclib.apply_section"
    bl_label = "Apply to Selected"
    bl_options = {"REGISTER", "UNDO"}

    align: bpy.props.EnumProperty(name="Align", items=ALIGN_ITEMS, default="CENTRE")
    side: bpy.props.EnumProperty(name="Side", items=SIDE_ITEMS, default="CENTRE")
    other_side: bpy.props.BoolProperty(name="Other Side", default=False,
                                       description="Edge: keep the opposite side face in place")
    source: bpy.props.EnumProperty(
        name="From", default="PANEL", options={"HIDDEN"},
        items=[("PANEL", "Ducts, Pipes, Trays", "The size on the Ducts, Pipes, Trays panel"),
               ("SEGMENT", "Selected Segment", "The size on the Selected Segment panel")])

    @classmethod
    def poll(cls, context):
        tool = _bonsai()
        return tool is not None and any(_is_segment(tool, o) for o in context.selected_objects)

    def execute(self, context):
        from .ducts import _section, choice, type_of_props
        tool = _bonsai()
        p = context.scene.ifclib_seg if self.source == "SEGMENT" else context.scene.ifclib_duct
        objs = list(context.selected_objects)
        fam, series, _size = choice(p)
        if p.kind == "DUCT":
            counts, rows = apply_section(tool, context, objs, _section(p), self.align,
                                         fam.material if fam else (p.material or MATERIAL),
                                         self.side, self.other_side, family=fam, series=series)
            sc = context.scene  # the panel shows what F9 last chose
            sc.ifclib_align, sc.ifclib_side, sc.ifclib_other_side = self.align, self.side, self.other_side
            _reselect(context, objs)
            set_report(context, rows)
            msg = (f"{counts['segments']} segment(s), {counts['rebuilt']} fitting(s) rebuilt, "
                   f"{counts['transitions']} transition(s), {counts['swapped']} product(s) swapped")
            if counts.get("dropped"):
                msg += f", {counts['dropped']} transition(s) no longer needed removed"
            if rows:
                msg += f"; {len(rows)} to check (list in the panel)"
            self.report({"WARNING" if rows else "INFO"}, msg)
            from . import fitting_ui
            fitting_ui.reload(context)
            return {"FINISHED"}
        # pipes and trays: the segments only
        cls = "IfcPipeSegment" if p.kind == "PIPE" else "IfcCableCarrierSegment"
        t, _ = type_of_props(tool, p)
        if p.kind == "PIPE":
            counts, rows = apply_pipe_section(tool, context, objs, t)
            _reselect(context, objs)
            set_report(context, rows)
            msg = (f"{counts['segments']} pipe(s) → {t.Name}, {counts['rebuilt']} fitting(s) made again, "
                   f"{counts['transitions']} transition(s)")
            if counts.get("dropped"):
                msg += f", {counts['dropped']} transition(s) no longer needed removed"
            if rows:
                msg += f"; {len(rows)} to check (list in the panel)"
            self.report({"WARNING" if rows else "INFO"}, msg)
            return {"FINISHED"}
        n = 0
        for o in objs:
            el = tool.Ifc.get_entity(o)
            if el is not None and el.is_a(cls):
                bpy.ops.object.select_all(action="DESELECT")
                bpy.ops.bim.assign_type(relating_type=t.id(), related_object=o.name)
                n += 1
        _reselect(context, objs)
        set_report(context, [])
        self.report({"INFO"}, f"{n} tray segment(s) → {t.Name}")
        return {"FINISHED"}


def _reselect(context, objs):
    """Keep the segments selected after the change (as before the click)."""
    alive = []
    for o in objs:
        try:
            if o.name in context.view_layer.objects:
                alive.append(o)
        except ReferenceError:
            pass
    if not alive:
        return
    for o in context.selected_objects:
        o.select_set(False)
    for o in alive:
        o.select_set(True)
    context.view_layer.objects.active = alive[0]


def _is_segment(tool, o):
    el = tool.Ifc.get_entity(o)
    return el is not None and el.is_a("IfcFlowSegment")


class IFCLIB_OT_select_guid(bpy.types.Operator):
    """Select this element and frame it"""
    bl_idname = "ifclib.select_guid"
    bl_label = "Select"
    guid: bpy.props.StringProperty()

    def execute(self, context):
        tool = _bonsai()
        try:
            obj = tool.Ifc.get_object(tool.Ifc.get().by_guid(self.guid))
        except RuntimeError:
            obj = None
        if obj is None:
            self.report({"WARNING"}, "Not in the model any more")
            return {"CANCELLED"}
        bpy.ops.object.select_all(action="DESELECT")
        obj.select_set(True)
        context.view_layer.objects.active = obj
        try:
            bpy.ops.view3d.view_selected()
        except RuntimeError:
            pass
        return {"FINISHED"}


def draw_apply(lay, context):
    tool = _bonsai()
    n = sum(1 for o in context.selected_objects if _is_segment(tool, o))
    if context.scene.ifclib_duct.kind == "DUCT":
        r = lay.row(align=True)
        r.label(text="Align")
        r.prop(context.scene, "ifclib_align", expand=True)
        r = lay.row(align=True)
        r.label(text="Side")
        r.prop(context.scene, "ifclib_side", expand=True)
        if context.scene.ifclib_side == "EDGE":
            lay.prop(context.scene, "ifclib_other_side")
    row = lay.row()
    row.enabled = n > 0
    op = row.operator("ifclib.apply_section", text=f"Apply to Selected ({n})" if n else "Apply to Selected",
                      icon="MOD_REMESH")
    op.align = context.scene.ifclib_align
    op.side = context.scene.ifclib_side
    op.other_side = context.scene.ifclib_other_side
    rep = context.scene.ifclib_report
    if len(rep):
        box = lay.box()
        box.label(text="Check:", icon="ERROR")
        for it in rep:
            r = box.row(align=True)
            r.label(text=it.text)
            if it.guid:
                r.operator("ifclib.select_guid", text="", icon="RESTRICT_SELECT_OFF").guid = it.guid


classes = [IFCLIB_PG_report_item, IFCLIB_OT_apply_section, IFCLIB_OT_select_guid]


def register():
    bpy.types.Scene.ifclib_report = bpy.props.CollectionProperty(type=IFCLIB_PG_report_item)
    bpy.types.Scene.ifclib_align = bpy.props.EnumProperty(
        name="Align", items=ALIGN_ITEMS, default="CENTRE",
        description="Which side of horizontal ducts stays in place when the section changes")
    bpy.types.Scene.ifclib_side = bpy.props.EnumProperty(
        name="Side", items=SIDE_ITEMS, default="CENTRE",
        description="Which side face stays in place across the duct when the section changes")
    bpy.types.Scene.ifclib_other_side = bpy.props.BoolProperty(
        name="Other Side", default=False, description="Edge: keep the opposite side face in place")


def unregister():
    del bpy.types.Scene.ifclib_other_side
    del bpy.types.Scene.ifclib_side
    del bpy.types.Scene.ifclib_align
    del bpy.types.Scene.ifclib_report
