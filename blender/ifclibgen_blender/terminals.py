"""Flexible connectors, dampers in a duct, air terminals on a duct end.

Flex Connector: a flexible duct (IfcDuctSegment FLEXIBLESEGMENT, own mesh) along a
smooth curve between two free ports, connected at both ends.
Insert Damper: a damper type from the library folder, matched to the duct size,
put into the selected duct at the 3D cursor (cut, trimmed, connected).
Insert Terminal: an air terminal (and a plenum box if chosen) from the library on
a free duct end, or at the 3D cursor; then join with Flex Connector if wanted.
"""

import glob
import json
import math
import os

import bpy
import ifcopenshell.util.element
import numpy as np
from mathutils import Matrix, Vector

from .ducts import (TOL, Seg, _bonsai, _scale, connect_nearest, ensure_segment_type, port_world, segment_ports,
                    segments, set_keep, split_around, trim_to)
from .ifcundo import ifc_undo

FLEX_CLASS = "IfcDuctSegmentType"


# --------------------------------------------------------------------------
# ports


def _world(tool, placement):
    from .ifclibgen import update
    m = np.array(update.world_matrix(placement), float)
    m[:3, 3] *= _scale(tool.Ifc.get())
    return m


def _type_port_dims(tool, element, port):
    """Size of an occurrence port, from the matching type port (Bonsai's copies have no psets)."""
    import ifcopenshell.util.element
    import ifcopenshell.util.system
    from .ifclibgen import update
    own = ifcopenshell.util.element.get_pset(port, "Pset_DistributionPortTypeDuct")
    if own and own.get("NominalWidth"):
        return own
    t = ifcopenshell.util.element.get_type(element)
    if t is None:
        return None
    inv = np.linalg.inv(update.world_matrix(element.ObjectPlacement))
    names = update._match_ports([port], inv, update._type_ports(t), update._tol(element.file))
    name = names.get(port)
    for tp in ifcopenshell.util.system.get_ports(t):
        if (tp.Name or f"#{tp.id()}") == name:
            return ifcopenshell.util.element.get_pset(tp, "Pset_DistributionPortTypeDuct")
    return None


def port_section(tool, element, port):
    """fittings.Section of a port (mm), or None."""
    from .ifclibgen.fittings import Section
    if element.is_a("IfcFlowSegment"):
        segs = segments(tool, [tool.Ifc.get_object(element)])
        if segs:
            return segs[0].section
    ps = _type_port_dims(tool, element, port) or {}
    w, h = ps.get("NominalWidth"), ps.get("NominalHeight")
    if not w:
        return None
    if ps.get("ConnectionSubType") == "RECTANGULAR" and h:
        return Section.rect(float(w), float(h))
    return Section.round(float(w))


def port_frame(tool, element, port):
    """(point m, outward direction, width axis) of a port in the world."""
    m = _world(tool, port.ObjectPlacement)
    p = Vector(m[:3, 3])
    z, x = Vector(m[:3, 2]).normalized(), Vector(m[:3, 0]).normalized()
    obj = tool.Ifc.get_object(element)
    if element.is_a("IfcFlowSegment") and obj is not None:
        a, b = tool.Model.get_flow_segment_axis(obj)
        z = (a - b).normalized() if (p - a).length < (p - b).length else (b - a).normalized()
    elif obj is not None and obj.type == "MESH" and obj.data.vertices:
        centre = obj.matrix_world @ (sum((Vector(c) for c in obj.bound_box), Vector()) / 8)
        if (p - centre).dot(z) < 0:
            z = -z
    x = (x - x.dot(z) * z)
    if x.length < 1e-6:
        x = z.orthogonal()
    return p, z, x.normalized()


def free_ports(tool, element):
    return [p for p in tool.System.get_ports(element) if tool.System.get_connected_port(p) is None]


def nearest_free_pair(tool, a, b):
    best = None
    for pa in free_ports(tool, a):
        wa = port_world(tool, pa)
        for pb in free_ports(tool, b):
            d = (port_world(tool, pb) - wa).length
            if best is None or d < best[0]:
                best = (d, pa, pb)
    return best


# --------------------------------------------------------------------------
# flexible duct


def flex_type(tool, section):
    """IfcDuctSegmentType FLEXIBLESEGMENT for this size (no geometry, material Fabric)."""
    import bonsai.core.root
    import ifcopenshell.api.material
    from .ifclibgen.fittings import FLEX_MATERIAL
    ifc = tool.Ifc.get()
    name = f"Flexible Duct {section.label()}"
    for t in ifc.by_type(FLEX_CLASS):
        if t.Name == name and t.PredefinedType == "FLEXIBLESEGMENT":
            return t
    obj = bpy.data.objects.new(name, None)
    t = bonsai.core.root.assign_class(tool.Ifc, tool.Collector, tool.Root, obj=obj, ifc_class=FLEX_CLASS,
                                      predefined_type="FLEXIBLESEGMENT", should_add_representation=False)
    t.Name = name
    mat = next((m for m in ifc.by_type("IfcMaterial") if m.Name == FLEX_MATERIAL), None)
    if mat is None:
        mat = ifcopenshell.api.material.add_material(ifc, name=FLEX_MATERIAL, category="fabric")
    tool.Ifc.run("material.assign_material", products=[t], material=mat)
    return t


def make_flex(tool, context, ea, pa, eb, pb):
    """Flexible duct from port pa (of ea) to port pb (of eb). Returns (object, length mm)."""
    from .ifclibgen import fittings
    sa, sb = port_section(tool, ea, pa), port_section(tool, eb, pb)
    if sa is None and sb is None:
        raise ValueError("the ports have no size: join to a duct, or use library elements")
    sa, sb = sa or sb, sb or sa
    p0, d0, x0 = port_frame(tool, ea, pa)
    p1, d1, _ = port_frame(tool, eb, pb)
    mm = 1000.0
    part, length = fittings.flex(sa, sb, np.array(p0) * mm, np.array(d0), np.array(p1) * mm, np.array(d1),
                                 xdir0=np.array(x0))
    # ports: outward of the flex = into the element it joins
    obj = _flex_element(tool, context, part, p0, [(p0, -d0), (p1, -d1)], [pa, pb], sa, sb, length)
    return obj, length


def _flex_element(tool, context, part, origin, ports, partners, sa, sb, length):
    """IfcDuctSegment FLEXIBLESEGMENT from a mesh part (mm, world), ports [(point m, Z)],
    connected to the partner ports; pset LibGen_Flexible {Length, Section}."""
    import bonsai.core.root
    import ifcopenshell.util.representation
    mm = 1000.0
    verts = [(Vector(c) / mm) - origin for c in part.coords]
    faces = [list(outer) for outer, _ in part.faces]
    me = bpy.data.meshes.new("Flexible Duct")
    me.from_pydata([tuple(v) for v in verts], [], faces)
    me.update()
    obj = bpy.data.objects.new("Flexible Duct", me)
    obj.location = origin
    context.scene.collection.objects.link(obj)
    context.view_layer.update()
    body = tool.Geometry.get_body_context() if hasattr(tool.Geometry, "get_body_context") else None
    body = body or ifcopenshell.util.representation.get_context(tool.Ifc.get(), "Model", "Body", "MODEL_VIEW")
    el = bonsai.core.root.assign_class(tool.Ifc, tool.Collector, tool.Root, obj=obj, ifc_class="IfcDuctSegment",
                                       predefined_type="FLEXIBLESEGMENT", should_add_representation=True,
                                       context=body)
    obj = tool.Ifc.get_object(el)
    tool.Ifc.run("type.assign_type", related_objects=[el], relating_type=flex_type(tool, sa))
    for at, d in ports:
        port = tool.Ifc.run("system.add_port", element=el)
        z = Vector(d).normalized()
        x = z.orthogonal().normalized()
        m = Matrix.Identity(4)
        for i in range(3):
            m[i][0], m[i][1], m[i][2], m[i][3] = x[i], z.cross(x)[i], z[i], at[i]
        tool.Ifc.run("geometry.edit_object_placement", product=port, matrix=np.array(m), is_si=True)
    context.view_layer.update()
    connect_nearest(tool, segment_ports(tool, el), partners)
    pset = tool.Ifc.run("pset.add_pset", product=el, name="LibGen_Flexible")
    label = sa.label() if sa == sb else f"{sa.label()}-{sb.label()}"
    tool.Ifc.run("pset.edit_pset", pset=pset, properties={"Length": round(length, 1), "Section": label})
    return obj


SLEEVE_CLEARANCE = 10.0  # mm, the sleeve is drawn this much bigger than the duct (over the outside)


def joint_ends(tool, seg_el, others=None):
    """[(segment end port, other port, other element)]: ends of a duct segment that sit on
    a port of another element (connected or just touching), others = limit to these elements."""
    import ifcopenshell.util.system
    out = []
    ifc = tool.Ifc.get()
    cands = others if others is not None else [e for e in ifc.by_type("IfcDistributionElement") if e != seg_el]
    for sp in segment_ports(tool, seg_el):
        w = port_world(tool, sp)
        c = tool.System.get_connected_port(sp)
        if c is not None:
            oe = ifcopenshell.util.system.get_port_element(c)
            if (others is None or oe in others) and (port_world(tool, c) - w).length < TOL:
                out.append((sp, c, oe))
            continue
        for e in cands:
            for p in free_ports(tool, e):
                if (port_world(tool, p) - w).length < TOL:
                    out.append((sp, p, e))
                    break
            else:
                continue
            break
    return out


def make_sleeve(tool, context, seg_el, seg_port, other_port, other_el, trim, overlap):
    """Cut the duct back by trim (mm) from the joint and put a straight flexible sleeve over the
    gap, overlap (mm) onto the duct end and onto the other element's spigot. Returns (obj, length mm)."""
    from .ifclibgen import fittings
    seg = Seg(tool, tool.Ifc.get_object(seg_el))
    sec = seg.section
    q = port_world(tool, other_port)
    end = seg.end if (seg.end - q).length < (seg.start - q).length else seg.start
    far = seg.start if end is seg.end else seg.end
    d = (far - end).normalized()  # from the joint into the duct
    if seg.length * 1000 < trim + overlap + 1:
        raise ValueError(f"the duct is too short ({seg.length * 1000:.0f} mm)")
    if tool.System.get_connected_port(seg_port) is not None:
        tool.Ifc.run("system.disconnect_port", port=seg_port)
    new_end = end + d * (trim / 1000)
    trim_to(tool, seg, end, new_end)
    context.view_layer.update()
    if sec.shape == "round":
        big = fittings.Section.round(sec.d + SLEEVE_CLEARANCE)
    else:
        big = fittings.Section.rect(sec.w + SLEEVE_CLEARANCE, sec.h + SLEEVE_CLEARANCE)
    mm = 1000.0
    a = end - d * (overlap / mm)
    b = new_end + d * (overlap / mm)
    part, length = fittings.flex(big, big, np.array(a) * mm, np.array(d), np.array(b) * mm, np.array(-d),
                                 xdir0=np.array(seg.x))
    seg_ports_now = [p for p in segment_ports(tool, seg_el)
                     if (port_world(tool, p) - new_end).length < 0.01]
    obj = _flex_element(tool, context, part, a, [(end, -d), (new_end, d)], [other_port] + seg_ports_now,
                        sec, sec, length)
    return obj, length


def _sleeve_props():
    return {
        "trim": bpy.props.FloatProperty(name="Cut Duct", default=40.0, min=1.0, soft_max=500.0,
                                        description="Cut the duct back from the joint by this, mm (the visible gap)"),
        "overlap": bpy.props.FloatProperty(name="Overlap", default=40.0, min=0.0, soft_max=200.0,
                                           description="The sleeve goes this far over the duct end and over the "
                                                       "spigot, mm"),
    }


@ifc_undo
class IFCLIB_OT_flex_sleeve(bpy.types.Operator):
    """Flexible sleeve at a joint: the selected duct ends on a port of another element (e.g. an
air handling unit spigot): cut the duct back and put a straight sleeve over the joint"""
    bl_idname = "ifclib.flex_sleeve"
    bl_label = "Flex Sleeve at Joint"
    bl_options = {"REGISTER", "UNDO"}
    __annotations__ = _sleeve_props()

    @classmethod
    def poll(cls, context):
        return _bonsai() is not None and 1 <= len(context.selected_objects) <= 2

    def execute(self, context):
        tool = _bonsai()
        els = [tool.Ifc.get_entity(o) for o in context.selected_objects]
        els = [e for e in els if e is not None]
        ducts = [e for e in els if e.is_a("IfcDuctSegment") and not _is_flex(e)]
        if not ducts:
            self.report({"ERROR"}, "Select a duct whose end sits on a port (and the element, if you like)")
            return {"CANCELLED"}
        others = [e for e in els if e not in ducts] or None
        cursor = context.scene.cursor.location
        best = None
        for de in ducts:
            for sp, op, oe in joint_ends(tool, de, others if len(ducts) == 1 else [x for x in ducts if x != de]):
                # prefer equipment over another duct, then the end nearest the 3D cursor
                key = (oe.is_a("IfcFlowSegment"), (port_world(tool, sp) - cursor).length)
                if best is None or key < best[0]:
                    best = (key, de, sp, op, oe)
        if best is None:
            self.report({"ERROR"}, "No duct end sits on a port of another element")
            return {"CANCELLED"}
        _, de, sp, op, oe = best
        try:
            obj, length = make_sleeve(tool, context, de, sp, op, oe, self.trim, self.overlap)
        except ValueError as e:
            self.report({"ERROR"}, str(e))
            return {"CANCELLED"}
        from .systems_ui import adopt
        adopt(tool, [tool.Ifc.get_entity(obj), de])
        self.report({"INFO"}, f"Flexible sleeve {length:.0f} mm")
        return {"FINISHED"}


def _is_flex(e):
    t = e.IsTypedBy[0].RelatingType if getattr(e, "IsTypedBy", None) else None
    return t is not None and t.PredefinedType == "FLEXIBLESEGMENT"


@ifc_undo
class IFCLIB_OT_flex_connector(bpy.types.Operator):
    """Join the nearest free ports of the two selected elements with a flexible duct
(fabric sleeve or flexible hose) along a smooth curve; straight when they face each other.
If a duct already ends on the other element's port: cut it back and put a sleeve over the joint"""
    bl_idname = "ifclib.flex_connector"
    bl_label = "Flex Connector"
    bl_options = {"REGISTER", "UNDO"}
    __annotations__ = _sleeve_props()

    @classmethod
    def poll(cls, context):
        return _bonsai() is not None and len(context.selected_objects) == 2

    def execute(self, context):
        tool = _bonsai()
        els = [tool.Ifc.get_entity(o) for o in context.selected_objects]
        if any(e is None for e in els):
            self.report({"ERROR"}, "Select two IFC elements")
            return {"CANCELLED"}
        if any(e.is_a("IfcDuctSegment") and not _is_flex(e) and joint_ends(tool, e, [x for x in els if x != e])
               for e in els):
            return bpy.ops.ifclib.flex_sleeve(trim=self.trim, overlap=self.overlap)
        pair = nearest_free_pair(tool, *els)
        if pair is None:
            self.report({"ERROR"}, "Both elements need a free port")
            return {"CANCELLED"}
        _, pa, pb = pair
        try:
            obj, length = make_flex(tool, context, els[0], pa, els[1], pb)
        except ValueError as e:
            self.report({"ERROR"}, str(e))
            return {"CANCELLED"}
        from .systems_ui import adopt
        adopt(tool, [tool.Ifc.get_entity(obj)])
        self.report({"INFO"}, f"Flexible duct {length:.0f} mm")
        return {"FINISHED"}


# --------------------------------------------------------------------------
# library types

# The library folder is indexed once into a small JSON file (types, classes,
# equipment flag) next to the add-on's user data; a file is read again only when its
# date or size changes. IFC files themselves are opened only when a type is used.
_index = {}      # path -> {"stamp": [mtime, size], "schema": str, "rows": [...]}
_files = {}      # path -> (stamp, ifcopenshell.file)
_index_loaded = [False]
INDEX_VERSION = 1


def _index_path():
    try:
        d = bpy.utils.extension_path_user(__package__, create=True)
    except Exception:
        d = os.path.join(bpy.utils.user_resource("CONFIG"), "ifclibgen")
        os.makedirs(d, exist_ok=True)
    return os.path.join(d, "library_index.json")


def _load_index():
    if _index_loaded[0]:
        return
    _index_loaded[0] = True
    try:
        with open(_index_path(), encoding="utf-8") as fh:
            data = json.load(fh)
        if data.get("version") == INDEX_VERSION:
            _index.update(data.get("files", {}))
    except Exception:
        pass


def _save_index():
    try:
        with open(_index_path(), "w", encoding="utf-8") as fh:
            json.dump({"version": INDEX_VERSION, "files": _index}, fh)
    except Exception:
        pass


def _stamp(path):
    st = os.stat(path)
    return [st.st_mtime, st.st_size]


def _open(path, stamp):
    import ifcopenshell
    got = _files.get(path)
    if got and got[0] == stamp:
        return got[1]
    f = ifcopenshell.open(path)
    _files[path] = (stamp, f)
    return f


def _index_file(path, stamp):
    from .equipment import is_equipment
    f = _open(path, stamp)
    rows = [[t.GlobalId, t.Name, t.is_a(), getattr(t, "PredefinedType", None),
             getattr(t, "ElementType", None), bool(is_equipment(t))] for t in f.by_type("IfcTypeProduct")]
    return {"stamp": stamp, "schema": f.schema, "rows": rows}


def library_index(force=False):
    """[(path, gid, name, class, predefined, element type, is equipment)] of all library types."""
    from .props import library_dir
    _load_index()
    if force:
        _index.clear()
        _files.clear()
    paths = sorted(glob.glob(os.path.join(library_dir(), "*.ifc")))
    changed = False
    for path in paths:
        try:
            stamp = _stamp(path)
        except OSError:
            continue
        ent = _index.get(path)
        if not ent or ent.get("stamp") != stamp:
            try:
                _index[path] = _index_file(path, stamp)
            except Exception:
                continue
            changed = True
    for path in [p for p in _index if p not in paths]:
        del _index[path]
        changed = True
    if changed:
        _save_index()
    return [(path, *r) for path in paths if path in _index for r in _index[path]["rows"]]


def library_types(classes):
    """[(file path, GlobalId, name, class, predefined, element type)] of types of these classes
    in the library folder (all classes when None)."""
    return [r[:6] for r in library_index() if classes is None or r[3] in classes]


def library_file(path):
    return _open(path, _stamp(path))


def type_ports(t, unit):
    """[(name, local matrix with translation in metres, Section)] of a type's ports."""
    import ifcopenshell.util.element
    import ifcopenshell.util.system
    from .ifclibgen import update
    from .ifclibgen.fittings import Section
    out = []
    for p in ifcopenshell.util.system.get_ports(t):
        m = np.array(update.world_matrix(p.ObjectPlacement), float)
        m[:3, 3] *= unit
        ps = ifcopenshell.util.element.get_pset(p, "Pset_DistributionPortTypeDuct") or {}
        w, h = ps.get("NominalWidth"), ps.get("NominalHeight")
        sec = None
        if w:
            sec = Section.rect(float(w), float(h)) if ps.get("ConnectionSubType") == "RECTANGULAR" and h \
                else Section.round(float(w))
        out.append((p.Name or f"#{p.id()}", m, sec))
    return out


def same_size(a, b, tol=10.0):
    """Sizes that join: equal within tol mm (catalogue necks are a few mm under the duct)."""
    if a is None or b is None or a.shape != b.shape:
        return False
    return abs(a.width - b.width) <= tol and abs(a.height - b.height) <= tol


def ensure_library_type(tool, path, gid):
    """The library type in the project (reused by GlobalId, or appended in project units)."""
    from bonsai.bim.ifc import IfcStore
    from .ifclibgen.update import in_project_units
    ifc = tool.Ifc.get()
    try:
        return ifc.by_guid(gid)
    except RuntimeError:
        pass
    lib = in_project_units(library_file(path), ifc)
    old = IfcStore.library_file
    IfcStore.library_file = lib
    try:
        bpy.ops.bim.append_library_element(definition=lib.by_guid(gid).id(), prop_index=0)
    finally:
        IfcStore.library_file = old
    return ifc.by_guid(gid)


def place_type(tool, context, t, matrix):
    bpy.ops.object.select_all(action="DESELECT")
    bpy.ops.bim.add_occurrence(relating_type_id=t.id())
    obj = context.active_object
    obj.matrix_world = matrix
    context.view_layer.update()
    bpy.ops.bim.edit_object_placement(obj=obj.name)
    return obj, tool.Ifc.get_entity(obj)


def frame_m(origin, z, up):
    """4x4: Z along z, Y towards `up` (or X when up is parallel to z)."""
    z = Vector(z).normalized()
    up = Vector(up)
    if abs(up.normalized().dot(z)) > 0.999:
        up = Vector((1, 0, 0)) if abs(z.x) < 0.9 else Vector((0, 1, 0))
    y = (up - up.dot(z) * z).normalized()
    x = y.cross(z)
    m = Matrix.Identity(4)
    for i in range(3):
        m[i][0], m[i][1], m[i][2], m[i][3] = x[i], y[i], z[i], origin[i]
    return m


def dock_matrix(local_port, world_point, world_out):
    """Element matrix so that its port (local 4x4, Z outward) sits at world_point facing
    against world_out (the target port's outward direction), keeping 'up' up."""
    lp = Matrix([list(r) for r in local_port])
    lz = lp.col[2].to_3d()
    local = frame_m(lp.translation, lz, Vector((0, 0, 1)))
    world = frame_m(world_point, -Vector(world_out), Vector((0, 0, 1)))
    return world @ local.inverted()


# --------------------------------------------------------------------------
# damper in a duct


def _types_items(classes, section_getter):
    def items(self, context):
        tool = _bonsai()
        sec = section_getter(tool, context) if tool else None
        out = []
        for path, gid, name, cls, pre, et in library_types(classes):
            if sec is not None:
                t = library_file(path).by_guid(gid)
                secs = [s for _, _, s in type_ports(t, 0.001)]
                if not any(same_size(s, sec) for s in secs):
                    continue
            out.append((f"{os.path.basename(path)}|{gid}", name, f"{name} ({os.path.basename(path)})"))
        _items_keep[id(self)] = out or [("NONE", "No matching type in the library", "")]
        return _items_keep[id(self)]
    return items


_items_keep = {}


def _selected_duct_section(tool, context):
    segs = segments(tool, context.selected_objects) if tool else []
    return segs[0].section if len(segs) == 1 else None


def _resolve(choice):
    from .props import library_dir
    fn, gid = choice.split("|")
    return os.path.join(library_dir(), fn), gid


INLINE_CLASSES = ("IfcDamperType", "IfcDuctSilencerType", "IfcFilterType", "IfcFlowMeterType",
                  "IfcAirTerminalBoxType")


@ifc_undo
class IFCLIB_OT_insert_damper(bpy.types.Operator):
    """Put a damper (or another in-line product) from the library into the selected duct at the 3D cursor:
the list shows types whose ports fit this duct size"""
    bl_idname = "ifclib.insert_damper"
    bl_label = "Insert Damper"
    bl_options = {"REGISTER", "UNDO"}
    bl_property = "choice"

    choice: bpy.props.EnumProperty(name="Type", items=_types_items(INLINE_CLASSES, _selected_duct_section))
    anchor: bpy.props.EnumProperty(name="Cursor at", default="CENTER",
                                   items=[("CENTER", "Centre", ""), ("END", "Edge", "")])
    flip: bpy.props.BoolProperty(name="Other Side")
    turn: bpy.props.BoolProperty(name="Turn 180°", description="Turn the damper around the duct axis")
    reverse: bpy.props.BoolProperty(name="Reverse", description="Inlet and outlet the other way round: against "
                                                               "the duct's flow (or its drawing direction if "
                                                               "the flow is not set)")
    offset: bpy.props.FloatProperty(name="Offset", subtype="DISTANCE", default=0.0,
                                    description="Move along the duct from the cursor (Edge: away from it)")
    device_side: bpy.props.EnumProperty(
        name="Device", default="MAIN",
        items=[("MAIN", "Toward Main", "The device (e.g. the VFL) on the main duct side, the joint on the "
                                       "terminal side, where there is no pressure"),
               ("TERMINAL", "Toward Terminal", "The device on the terminal side")])

    @classmethod
    def poll(cls, context):
        return _bonsai() is not None and len(context.selected_objects) == 1

    def invoke(self, context, event):
        context.window_manager.invoke_search_popup(self)
        return {"RUNNING_MODAL"}

    def draw(self, context):
        lay = self.layout
        lay.prop(self, "choice")
        row = lay.row(align=True)
        row.prop(self, "anchor", expand=True)
        if self.anchor == "END":
            row.prop(self, "flip", toggle=True)
        lay.prop(self, "offset")
        row = lay.row(align=True)
        row.prop(self, "reverse", toggle=True)
        row.prop(self, "turn", toggle=True)
        try:
            from .ifclibgen import flow
            path, gid = _resolve(self.choice)
            if flow.side_param(library_file(path).by_guid(gid)):
                lay.row(align=True).prop(self, "device_side", expand=True)
        except Exception:
            pass

    def execute(self, context):
        tool = _bonsai()
        segs = segments(tool, context.selected_objects)
        if len(segs) != 1 or self.choice in ("", "NONE"):
            self.report({"ERROR"}, "Select one duct segment and a damper type that fits it")
            return {"CANCELLED"}
        seg = segs[0]
        try:
            path, gid = _resolve(self.choice)
            t = ensure_library_type(tool, path, gid)
            obj, n = insert_library_inline(tool, context, seg, t, context.scene.cursor.location.copy(),
                                           self.anchor, self.flip, self.turn, self.reverse, self.offset)
        except Exception as e:
            self.report({"ERROR"}, str(e) if isinstance(e, ValueError) else f"{type(e).__name__}: {e}")
            return {"CANCELLED"}
        el = tool.Ifc.get_entity(obj)
        try:
            if put_device_side(tool, context, el, self.device_side == "MAIN") is None:
                self.report({"WARNING"}, f"{t.Name}: no type with the device on the other side in the library")
        except Exception as e:
            self.report({"WARNING"}, f"Device side not changed: {e}")
        t = ifcopenshell.util.element.get_type(el) or t
        warn = straight_warning(tool, el, t)
        if warn:
            self.report({"WARNING"}, f"{t.Name}: {warn} (F9: Offset)")
        else:
            self.report({"INFO"}, f"{t.Name}: {n} port(s) connected")
        return {"FINISHED"}


def _inlet_first(na, nb):
    """True if the type's first port is its inlet, False if the second is, None if unnamed."""
    a, b = na.lower(), nb.lower()
    if a.startswith("inlet") or b.startswith("outlet"):
        return True
    if b.startswith("inlet") or a.startswith("outlet"):
        return False
    return None


def flow_along(tool, seg):
    """True/False: the segment's flow runs with/against its drawing direction; None: not set."""
    from .ifclibgen import flow
    ax = flow.flow_axis(seg.element)
    if ax is None:
        return None
    inlet = Vector(np.asarray(ax[0]) * _scale(tool.Ifc.get()))
    return (inlet - seg.start).length <= (inlet - seg.end).length


def insert_library_inline(tool, context, seg, t, at_point, anchor="CENTER", flip=False, turn=False,
                          reverse=False, offset=0.0):
    """A two-port type into seg at at_point (its ports along the duct axis); reverse = the other way
    round along the duct (inlet and outlet swapped), offset (m) moves it along the duct."""
    unit = _scale(tool.Ifc.get())
    ports = type_ports(t, unit)
    if len(ports) != 2:
        raise ValueError(f"{t.Name} needs exactly two ports")
    (na, ma, _), (nb, mb, _) = ports
    if _inlet_first(na, nb) is not None and flow_along(tool, seg) is False:
        reverse = not reverse  # the duct's flow runs against its drawing direction: follow the flow
    if _inlet_first(na, nb) is False:
        reverse = not reverse
    if reverse:
        ma, mb = mb, ma
    a, b = Vector(ma[:3, 3]), Vector(mb[:3, 3])
    total = (b - a).length
    if total < 1e-6:
        raise ValueError(f"{t.Name}: its ports are at one point")
    tpos, _, _ = seg.project(at_point)
    if anchor == "CENTER":
        tc = tpos + offset
    else:
        sides = [tpos + offset + total / 2, tpos - offset - total / 2]
        sides.sort(key=lambda c: -min(c, seg.length - c))
        tc = sides[1] if flip else sides[0]
    lo, hi = total / 2, seg.length - total / 2
    if seg.length < total + TOL:
        raise ValueError(f"{t.Name} ({total * 1000:.0f} mm) is longer than the duct")
    tc = min(max(tc, lo + TOL), hi - TOL)
    centre = seg.start + seg.dir * tc
    # local frame: X from port a to port b, Y = port a's width axis
    ux = (b - a).normalized()
    ly = Vector(ma[:3, 0]).normalized()
    ly = (ly - ly.dot(ux) * ux)
    ly = ly.normalized() if ly.length > 1e-6 else ux.orthogonal().normalized()
    local = Matrix.Identity(4)
    lz = ux.cross(ly)
    mid = (a + b) / 2
    for i in range(3):
        local[i][0], local[i][1], local[i][2], local[i][3] = ux[i], ly[i], lz[i], mid[i]
    wy = seg.x * (-1 if turn else 1)
    world = Matrix.Identity(4)
    wz = seg.dir.cross(wy)
    for i in range(3):
        world[i][0], world[i][1], world[i][2], world[i][3] = seg.dir[i], wy[i], wz[i], centre[i]
    matrix = world @ local.inverted()
    inlet, outlet = centre - seg.dir * (total / 2), centre + seg.dir * (total / 2)
    affected = split_around(tool, seg, centre, inlet, outlet)
    obj, element = place_type(tool, context, t, matrix)
    context.view_layer.update()
    seg_ports = [p for e in affected for p in segment_ports(tool, e)]
    connected = connect_nearest(tool, segment_ports(tool, element), seg_ports)
    from .systems_ui import adopt
    adopt(tool, [element] + affected)
    return obj, len(connected)


def side_sibling_type(tool, t):
    """The type with the device on the other side (project first, else from the library)."""
    from .ifclibgen import flow
    ifc = tool.Ifc.get()
    sib = flow.side_sibling(t, ifc.by_type(t.is_a()))
    if sib is not None:
        return sib
    for path, gid, name, cls, pre, et in library_types((t.is_a(),)):
        lt = library_file(path).by_guid(gid)
        if flow.side_sibling(t, [lt]) is not None:
            return ensure_library_type(tool, path, gid)
    return None


def put_device_side(tool, context, el, toward_main=True):
    """Put the device of a two-variant product (VFL + nipple) toward the main duct or the
    terminal by swapping to the other variant; the flow direction stays. Returns True if
    swapped, False if nothing to do (already there, or the sides are not clear), None if
    the other variant is missing."""
    from .ifclibgen import flow
    from . import refit
    now = flow.device_toward_main(el)
    if now is None or now == toward_main:
        return False
    sib = side_sibling_type(tool, ifcopenshell.util.element.get_type(el))
    if sib is None:
        return None
    refit.replace(tool, context, el, sib, 0, like_current=True)
    return True


def min_straight(t):
    """Required straight duct on both sides of this type, mm (pset LibGen_Installation), or 0."""
    import ifcopenshell.util.element
    ps = ifcopenshell.util.element.get_pset(t, "LibGen_Installation") or {}
    return float(ps.get("MinStraightLength") or 0)


def straight_runs(tool, element, limit=20):
    """[(port name, straight length m, what ends it)] from each port of element along the ducts
    until a fitting, another product or a free end (collinear duct segments are added up).
    Measured from the element's body: parts inside the duct (an insert, a nipple) count."""
    import ifcopenshell.util.system
    out = []
    obj = tool.Ifc.get_object(element)
    corners = [obj.matrix_world @ Vector(c) for c in obj.bound_box] if obj is not None else []
    for port in tool.System.get_ports(element):
        pw = port_world(tool, port)
        _, out_dir, _ = port_frame(tool, element, port)
        reach = max([(c - pw).dot(out_dir) for c in corners] + [0.0])  # body beyond the port, m
        total, cur_port, why = -reach, port, "free end"
        prev_dir = None
        for _ in range(limit):
            c = tool.System.get_connected_port(cur_port)
            if c is None:
                why = "free end"
                break
            nxt = ifcopenshell.util.system.get_port_element(c)
            if not nxt.is_a("IfcDuctSegment") or tool.Ifc.get_object(nxt) is None:
                why = nxt.Name or nxt.is_a()
                break
            seg = Seg(tool, tool.Ifc.get_object(nxt))
            if prev_dir is not None and abs(seg.dir.dot(prev_dir)) < 0.9999:
                why = nxt.Name or "a turn"
                break
            total += seg.length
            prev_dir = seg.dir
            here = port_world(tool, c)
            others = [p for p in tool.System.get_ports(nxt) if p != c]
            if not others:
                break
            cur_port = max(others, key=lambda p: (port_world(tool, p) - here).length)
        out.append((port.Name or "port", max(total, 0.0), why))
    return out


def straight_warning(tool, element, t):
    need = min_straight(t)
    if not need:
        return ""
    short = [f"{why} {length * 1000:.0f} mm" for _, length, why in straight_runs(tool, element)
             if why != "free end" and length * 1000 < need - 0.5]
    return f"closer than {need:.0f} mm to: " + ", ".join(short) if short else ""


# --------------------------------------------------------------------------
# air terminal on a duct end


def _terminal_section(tool, context):
    """Size of the free end picked for a terminal: no filter for terminals (they join via plenum or flex)."""
    return None


TERMINAL_CLASSES = ("IfcAirTerminalType",)


def _plenum_items(self, context):
    out = [("NONE", "No plenum", "Terminal only")]
    term = None
    if self.choice not in ("", "NONE"):
        path, gid = _resolve(self.choice)
        term = library_file(path).by_guid(gid)
    tsec = None
    if term is not None:
        secs = [s for _, _, s in type_ports(term, 0.001)]
        tsec = secs[0] if secs else None
    for path, gid, name, cls, pre, et in library_types(("IfcDuctFittingType",)):
        if (et or "").upper() != "PLENUMBOX":
            continue
        t = library_file(path).by_guid(gid)
        if tsec is not None and not any(same_size(s, tsec) for _, _, s in type_ports(t, 0.001)):
            continue
        out.append((f"{os.path.basename(path)}|{gid}", name, ""))
    _items_keep[("plenum", id(self))] = out
    return out


@ifc_undo
class IFCLIB_OT_insert_terminal(bpy.types.Operator):
    """Air terminal (diffuser, grille) from the library, with a plenum box if chosen.
On the free end of the selected duct nearest the 3D cursor, or at the 3D cursor (ceiling level, facing down)"""
    bl_idname = "ifclib.insert_terminal"
    bl_label = "Insert Terminal"
    bl_options = {"REGISTER", "UNDO"}
    bl_property = "choice"

    choice: bpy.props.EnumProperty(name="Terminal", items=_types_items(TERMINAL_CLASSES, _terminal_section))
    plenum: bpy.props.EnumProperty(name="Plenum", items=_plenum_items)
    where: bpy.props.EnumProperty(name="Place", default="END",
                                  items=[("END", "On Duct End", "Dock onto the free end of the selected duct"),
                                         ("CURSOR", "At Cursor", "Insertion point at the 3D cursor, facing down; "
                                                                 "join later with Flex Connector")])
    flex: bpy.props.BoolProperty(name="Flex to Duct", default=False,
                                 description="At Cursor: join the terminal (or plenum) to the selected duct "
                                             "with a flexible duct")
    turn: bpy.props.FloatProperty(name="Turn", default=0, subtype="ANGLE",
                                  description="Turn the terminal about the vertical axis (At Cursor)")

    @classmethod
    def poll(cls, context):
        return _bonsai() is not None

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self, width=420)

    def draw(self, context):
        lay = self.layout
        lay.prop(self, "choice")
        lay.prop(self, "plenum")
        lay.row().prop(self, "where", expand=True)
        if self.where == "CURSOR":
            lay.prop(self, "turn")
            lay.prop(self, "flex")

    def execute(self, context):
        tool = _bonsai()
        if self.choice in ("", "NONE"):
            self.report({"ERROR"}, "No air terminal types in the library folder")
            return {"CANCELLED"}
        try:
            made, msg = self.place(tool, context)
        except ValueError as e:
            self.report({"ERROR"}, str(e))
            return {"CANCELLED"}
        from .systems_ui import adopt
        adopt(tool, made)
        self.report({"INFO"}, msg)
        return {"FINISHED"}

    def place(self, tool, context):
        unit = _scale(tool.Ifc.get())
        path, gid = _resolve(self.choice)
        term_t = ensure_library_type(tool, path, gid)
        plen_t = None
        if self.plenum not in ("", "NONE"):
            ppath, pgid = _resolve(self.plenum)
            plen_t = ensure_library_type(tool, ppath, pgid)
        duct = None
        sel = [tool.Ifc.get_entity(o) for o in context.selected_objects]
        sel = [e for e in sel if e is not None and free_ports(tool, e)]
        if sel:
            cur = context.scene.cursor.location
            duct = min(sel, key=lambda e: min((port_world(tool, p) - cur).length for p in free_ports(tool, e)))
        made = []
        if self.where == "END":
            if duct is None:
                raise ValueError("Select a duct with a free end (nearest to the 3D cursor is used)")
            cur = context.scene.cursor.location
            end = min(free_ports(tool, duct), key=lambda p: (port_world(tool, p) - cur).length)
            p, d, _ = port_frame(tool, duct, end)
            first = plen_t or term_t
            tp = type_ports(first, unit)
            # the plenum's inlet (or the terminal's only port) goes onto the duct end
            inlet = next((m for n, m, _ in tp if n.lower().startswith("inlet")), tp[0][1])
            obj, el = place_type(tool, context, first, dock_matrix(inlet, p, d))
            made.append(el)
            connect_nearest(tool, segment_ports(tool, el), [end])
            if plen_t is not None:
                made.append(self.terminal_on_plenum(tool, context, el, term_t, unit))
            return made, f"{term_t.Name}" + (f" + {plen_t.Name}" if plen_t else "") + " on the duct end"
        # at the cursor: insertion point of the terminal at the cursor, as modelled (facing down)
        m = Matrix.Translation(context.scene.cursor.location) @ Matrix.Rotation(self.turn, 4, "Z")
        obj, term_el = place_type(tool, context, term_t, m)
        made.append(term_el)
        top = term_el
        if plen_t is not None:
            pl = self.plenum_on_terminal(tool, context, term_el, plen_t, unit)
            made.append(pl)
            top = pl
        msg = term_t.Name + (f" + {plen_t.Name}" if plen_t else "") + " at the cursor"
        if self.flex and duct is not None:
            pair = nearest_free_pair(tool, top, duct)
            if pair:
                fobj, length = make_flex(tool, context, top, pair[1], duct, pair[2])
                made.append(tool.Ifc.get_entity(fobj))
                msg += f", flexible duct {length:.0f} mm"
        return made, msg

    def terminal_on_plenum(self, tool, context, plenum_el, term_t, unit):
        out = next((p for p in free_ports(tool, plenum_el)), None)
        if out is None:
            raise ValueError("the plenum has no free outlet")
        p, d, _ = port_frame(tool, plenum_el, out)
        tp = type_ports(term_t, unit)
        obj, el = place_type(tool, context, term_t, dock_matrix(tp[0][1], p, d))
        connect_nearest(tool, segment_ports(tool, el), [out])
        return el

    def plenum_on_terminal(self, tool, context, term_el, plen_t, unit):
        tport = free_ports(tool, term_el)[0]
        p, d, _ = port_frame(tool, term_el, tport)
        tp = type_ports(plen_t, unit)
        outlet = next((m for n, m, _ in tp if n.lower().startswith("outlet")), tp[0][1])
        obj, el = place_type(tool, context, plen_t, dock_matrix(outlet, p, d))
        connect_nearest(tool, [tport], segment_ports(tool, el))
        return el


class IFCLIB_PT_terminals(bpy.types.Panel):
    bl_label = "Dampers, Terminals, Flex"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "IFC Lib"
    bl_parent_id = "IFCLIB_PT_main"
    bl_options = {"DEFAULT_CLOSED"}

    def draw(self, context):
        from .ducts import hint
        lay = self.layout
        if _bonsai() is None:
            lay.label(text="Open an IFC project in Bonsai", icon="INFO")
            return
        box = lay.box()
        box.label(text="One duct + 3D cursor", icon="PIVOT_CURSOR")
        box.operator("ifclib.insert_damper", icon="MOD_PHYSICS")
        hint(box, "types from the library that fit the duct")
        from . import inline_ui
        inline_ui.draw(lay, context)
        box = lay.box()
        box.label(text="Duct end or 3D cursor", icon="ORIENTATION_CURSOR")
        box.operator("ifclib.insert_terminal", icon="LIGHTPROBE_PLANE" if hasattr(bpy.types, "LightProbePlane")
                     else "MESH_PLANE")
        box = lay.box()
        box.label(text="Two selected elements", icon="RESTRICT_SELECT_OFF")
        box.operator("ifclib.flex_connector", icon="FORCE_CURVE")
        hint(box, "nearest free ports, smooth curve")
        box = lay.box()
        box.label(text="Duct ending on a spigot", icon="SNAP_FACE_CENTER")
        box.operator("ifclib.flex_sleeve", icon="MOD_SOLIDIFY")
        hint(box, "cuts the duct, sleeve over the joint")


classes = [IFCLIB_OT_flex_connector, IFCLIB_OT_flex_sleeve, IFCLIB_OT_insert_damper, IFCLIB_OT_insert_terminal, IFCLIB_PT_terminals]
