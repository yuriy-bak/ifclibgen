"""Ducts: segment types made on the fly by size, parametric fittings.

- Duct type: finds or creates an IfcDuctSegmentType of the given section
  (rectangular W x H or round D) and makes it the active type, so Bonsai draws
  it with Shift+A or along edges.
- Fitting at cursor: any fitting of ifclibgen.fittings with typed-in sizes,
  placed at the 3D cursor in the cursor's orientation.
- Fitting from selection: two selected duct segments decide the fitting.
  Ends meeting at an angle -> Bonsai's Add Bend; parallel in line -> Bonsai's
  Add Transition; the end of one on the side of the other -> a tee (the main
  is split) or a tap (the main stays whole). Segments are trimmed and ports
  connected.

The same sizes give the same type (stable GlobalId), so types are reused.
"""

import math

import bpy
from .ifcundo import ifc_undo
from mathutils import Matrix, Vector

SEGMENT_CLASS = "IfcDuctSegmentType"
MATERIAL = "Galvanised Steel"
TOL = 0.005  # m


def _bonsai():
    import sys
    m = sys.modules.get("bonsai.tool")
    if m is None or not hasattr(m, "Blender"):  # never import Bonsai before it has loaded itself
        return None
    try:
        import bonsai.tool as tool
    except ImportError:
        return None
    return tool if tool.Ifc.get() else None


def _scale(ifc):
    import ifcopenshell.util.unit
    return ifcopenshell.util.unit.calculate_unit_scale(ifc)  # metres per project unit


# --------------------------------------------------------------------------
# segment types


def section_name(sec):
    return f"Duct Round {sec.label()[1:]}" if sec.shape == "round" else f"Duct Rect {sec.label()}"


def profile_section(profile, scale):
    """IFC profile -> fittings.Section in mm (None for other profile kinds)."""
    from .ifclibgen.fittings import Section
    mm = scale * 1000
    if profile.is_a("IfcCircleProfileDef"):
        return Section.round(round(profile.Radius * 2 * mm, 2))
    if profile.is_a("IfcRectangleProfileDef"):
        return Section.rect(round(profile.XDim * mm, 2), round(profile.YDim * mm, 2))
    return None


def find_segment_type(tool, sec, family=None):
    """A duct segment type of this section (and of this family, when given)."""
    import ifcopenshell.util.element
    ifc = tool.Ifc.get()
    scale = _scale(ifc)
    for t in ifc.by_type(SEGMENT_CLASS):
        m = ifcopenshell.util.element.get_material(t)
        if not m or not m.is_a("IfcMaterialProfileSet") or len(m.MaterialProfiles or []) != 1:
            continue
        p = m.MaterialProfiles[0].Profile
        s = p and profile_section(p, scale)
        if s and s.shape == sec.shape and abs(s.width - sec.width) < 0.05 and abs(s.height - sec.height) < 0.05:
            if family is not None:
                from .families import same_family
                if not same_family(tool, t, family):
                    continue
            return t
    return None


def _family(kind, shape, material, family):
    """The family asked for, else the catalogue's one for this kind, shape and material."""
    if family is not None:
        return family
    from .families import catalog
    return catalog().infer_family(kind, shape, material)


def _tag(tool, t, family, series, size):
    if family is None:
        return
    from .families import tag
    ser = series
    if not ser and family.series:
        ser = (family.find(size)[0] if family.shape == "round" else None) or family.series_names[0]
    std = family.find(size)[1] if family.shape == "round" else None
    from .ifclibgen.catalog import Size
    tag(tool, t, family, ser if family.shape != "tray" else "", Size(nominal=std.nominal if std else size.nominal))


def ensure_segment_type(tool, sec, material_name=MATERIAL, family=None, series=""):
    """Existing IfcDuctSegmentType of this section and family, or a new one (profile set + material).
    Without a family: the catalogue's one for the shape and material (spiral round, rectangular)."""
    from .ifclibgen.catalog import Size
    family = _family("duct", sec.shape, material_name, family)
    t = find_segment_type(tool, sec, family)
    if t:
        return t, False
    import bonsai.core.root
    import ifcopenshell.api.material
    ifc = tool.Ifc.get()
    k = 0.001 / _scale(ifc)  # mm -> project units
    size = Size(d=sec.d) if sec.shape == "round" else Size(w=sec.w, h=sec.h)
    name = family.type_label(size, series) if family is not None else section_name(sec)
    if family is not None:
        material_name = family.material
    obj = bpy.data.objects.new(name, None)
    element = bonsai.core.root.assign_class(
        tool.Ifc, tool.Collector, tool.Root, obj=obj, ifc_class=SEGMENT_CLASS,
        predefined_type="RIGIDSEGMENT", should_add_representation=False)
    element.Name = name
    material = next((m for m in ifc.by_type("IfcMaterial") if m.Name == material_name), None)
    if material is None:
        material = ifcopenshell.api.material.add_material(ifc, name=material_name, category="steel")
    if sec.shape == "round":
        profile = ifc.create_entity("IfcCircleProfileDef", ProfileName=name, ProfileType="AREA", Radius=sec.d / 2 * k)
    else:
        profile = ifc.create_entity("IfcRectangleProfileDef", ProfileName=name, ProfileType="AREA",
                                    XDim=sec.w * k, YDim=sec.h * k)
    rel = ifcopenshell.api.material.assign_material(ifc, products=[element], type="IfcMaterialProfileSet")
    profile_set = rel.RelatingMaterial
    profile_set.Name = name
    mp = ifcopenshell.api.material.add_profile(ifc, profile_set=profile_set, material=material)
    ifcopenshell.api.material.assign_profile(ifc, material_profile=mp, profile=profile)
    _tag(tool, element, family, series, size)
    return element, True


def make_active_type(tool, element):
    props = tool.Model.get_model_props()
    cls = element.is_a()
    try:
        props.ifc_class = cls
        props.relating_type_id = str(element.id())
    except TypeError:
        # the enum items are cached: refresh Bonsai's authoring data and retry
        from bonsai.bim.module.model.data import AuthoringData
        AuthoringData.load()
        props.ifc_class = cls
        AuthoringData.load()
        props.relating_type_id = str(element.id())


# --------------------------------------------------------------------------
# pipes and cable trays: the same chain (type -> profile set -> profile + material)

# steel pipes, DN -> (outer Ø, wall) mm
PIPE_DN = {15: (21.3, 2.0), 20: (26.9, 2.3), 25: (33.7, 2.6), 32: (42.4, 2.6), 40: (48.3, 2.6),
           50: (60.3, 3.2), 65: (76.1, 3.2), 80: (88.9, 3.2), 100: (114.3, 3.6), 125: (139.7, 4.0),
           150: (168.3, 4.5)}
PIPE_MATERIAL = "Steel"
TRAY_MATERIAL = "Galvanised Steel"


def _profile_set_profile(t):
    import ifcopenshell.util.element
    m = ifcopenshell.util.element.get_material(t)
    if not m or not m.is_a("IfcMaterialProfileSet") or len(m.MaterialProfiles or []) != 1:
        return None
    return m.MaterialProfiles[0].Profile


def _new_segment_type(tool, ifc_class, predefined, name, profile, material_name, category="steel"):
    """A segment type with a one-profile material profile set."""
    import bonsai.core.root
    import ifcopenshell.api.material
    ifc = tool.Ifc.get()
    obj = bpy.data.objects.new(name, None)
    element = bonsai.core.root.assign_class(
        tool.Ifc, tool.Collector, tool.Root, obj=obj, ifc_class=ifc_class,
        predefined_type=predefined, should_add_representation=False)
    element.Name = name
    material = next((m for m in ifc.by_type("IfcMaterial") if m.Name == material_name), None)
    if material is None:
        material = ifcopenshell.api.material.add_material(ifc, name=material_name, category=category)
    rel = ifcopenshell.api.material.assign_material(ifc, products=[element], type="IfcMaterialProfileSet")
    profile_set = rel.RelatingMaterial
    profile_set.Name = name
    mp = ifcopenshell.api.material.add_profile(ifc, profile_set=profile_set, material=material)
    ifcopenshell.api.material.assign_profile(ifc, material_profile=mp, profile=profile)
    return element


def ensure_pipe_type(tool, d, wall, label=None, material_name=PIPE_MATERIAL, family=None, series=""):
    """Existing pipe (or conduit) segment type with outer Ø d and wall (mm) of the family, or a new
    one with a hollow round profile. Conduits (family kind conduit) are IfcCableCarrierSegmentType."""
    from .ifclibgen.catalog import Size
    family = _family("pipe", "round", material_name, family)
    conduit = family is not None and family.kind == "conduit"
    cls, predefined = ("IfcCableCarrierSegmentType", "CONDUITSEGMENT") if conduit else ("IfcPipeSegmentType", "RIGIDSEGMENT")
    ifc = tool.Ifc.get()
    mm = _scale(ifc) * 1000
    for t in ifc.by_type(cls):
        if conduit and t.PredefinedType != "CONDUITSEGMENT":
            continue
        p = _profile_set_profile(t)
        if p is None or not p.is_a("IfcCircleProfileDef") or abs(p.Radius * 2 * mm - d) > 0.05:
            continue
        if p.is_a("IfcCircleHollowProfileDef") and abs(p.WallThickness * mm - wall) > 0.05:
            continue
        if family is not None:
            from .families import same_family
            if not same_family(tool, t, family):
                continue
        return t, False
    k = 1 / mm
    size = Size(nominal=label or "", d=d, wall=wall)
    if family is not None:
        name = family.type_label(size, series)
        material_name = family.material
        category = family.material_category
    else:
        std = label and PIPE_DN.get(int(label[2:]), (0, 0))[1] == wall
        name = f"Pipe {label}" if std else (f"Pipe {label} x{wall:g}" if label else f"Pipe Ø{d:g}x{wall:g}")
        category = "steel"
    profile = ifc.create_entity("IfcCircleHollowProfileDef", ProfileName=f"{label + ' ' if label else ''}{d:g}x{wall:g}",
                                ProfileType="AREA", Radius=d / 2 * k, WallThickness=wall * k)
    t = _new_segment_type(tool, cls, predefined, name, profile, material_name, category)
    _tag(tool, t, family, series, size)
    return t, True


def ensure_tray_type(tool, w, h, t_mm=1.0, material_name=TRAY_MATERIAL, family=None, series=""):
    """Existing IfcCableCarrierSegmentType W×H (mm) of the family, or a new open-top U tray."""
    from .ifclibgen.catalog import Size
    family = _family("tray", "tray", material_name, family)
    ifc = tool.Ifc.get()
    mm = _scale(ifc) * 1000
    for t in ifc.by_type("IfcCableCarrierSegmentType"):
        p = _profile_set_profile(t)
        if p is None or t.PredefinedType == "CONDUITSEGMENT":
            continue
        if p.is_a("IfcUShapeProfileDef"):
            pw, ph = p.Depth * mm, p.FlangeWidth * mm
        elif p.is_a("IfcRectangleProfileDef"):
            pw, ph = p.XDim * mm, p.YDim * mm
        else:
            continue
        if abs(pw - w) < 0.05 and abs(ph - h) < 0.05:
            if family is not None:
                from .families import same_family
                if not same_family(tool, t, family):
                    continue
            return t, False
    k = 1 / mm
    size = Size(w=w, h=h, t=t_mm)
    name = family.type_label(size) if family is not None else f"Cable Tray {w:g}x{h:g}"
    if family is not None:
        material_name = family.material
    # U on its back: the web is the bottom (width), the flanges are the sides (height), open upwards
    pos = ifc.create_entity("IfcAxis2Placement2D", ifc.create_entity("IfcCartesianPoint", (0.0, 0.0)),
                            ifc.create_entity("IfcDirection", (0.0, 1.0)))
    profile = ifc.create_entity("IfcUShapeProfileDef", ProfileType="AREA", ProfileName=name, Position=pos,
                                Depth=w * k, FlangeWidth=h * k, WebThickness=t_mm * k, FlangeThickness=t_mm * k)
    t = _new_segment_type(tool, "IfcCableCarrierSegmentType", "CABLETRAYSEGMENT", name, profile, material_name)
    _tag(tool, t, family, series, size)
    return t, True


# --------------------------------------------------------------------------
# fitting types in the project


def ensure_fitting_type(tool, pkg):
    """The package's fitting type in the open project: reused by GlobalId, or appended."""
    from bonsai.bim.ifc import IfcStore
    from .ifclibgen import fittings
    from .ifclibgen.core import stable_guid
    from .ifclibgen.update import in_project_units
    ifc = tool.Ifc.get()
    guid = stable_guid(pkg.source, pkg.types[0].name)
    try:
        return ifc.by_guid(guid), False
    except RuntimeError:
        pass
    lib, _ = fittings.library(pkg)
    lib = in_project_units(lib, ifc)
    old = IfcStore.library_file
    IfcStore.library_file = lib
    try:
        bpy.ops.bim.append_library_element(definition=lib.by_guid(guid).id(), prop_index=0)
    finally:
        IfcStore.library_file = old
    return ifc.by_guid(guid), True


def place_fitting(tool, context, fitting_type, matrix):
    """New occurrence of the type with its local frame at `matrix` (Blender world, metres)."""
    bpy.ops.object.select_all(action="DESELECT")
    bpy.ops.bim.add_occurrence(relating_type_id=fitting_type.id())
    obj = context.active_object
    element = tool.Ifc.get_entity(obj) if obj else None
    if element is None or not element.is_a("IfcDistributionFlowElement"):
        raise RuntimeError("Bonsai did not create the fitting occurrence")
    obj.matrix_world = matrix
    context.view_layer.update()
    bpy.ops.bim.edit_object_placement(obj=obj.name)
    return obj, element


def port_world(tool, port):
    obj = tool.Ifc.get_object(port)
    if obj is not None:
        return obj.matrix_world.translation.copy()
    import numpy as np
    import ifcopenshell.util.placement
    m = ifcopenshell.util.placement.get_placement(port.ObjectPlacement, should_return_si=True)
    return Vector(np.asarray(m)[:3, 3])


def connect_nearest(tool, element_ports, other_ports, max_dist=0.05):
    """Connect each port to the nearest free port of the other list (within max_dist)."""
    done = []
    for p in element_ports:
        pw = port_world(tool, p)
        best, bd = None, max_dist
        for q in other_ports:
            d = (port_world(tool, q) - pw).length
            if d < bd:
                best, bd = q, d
        if best is None:
            continue
        for x in (p, best):
            if tool.System.get_connected_port(x) is not None:
                tool.Ifc.run("system.disconnect_port", port=x)
        tool.Ifc.run("system.connect_port", port1=p, port2=best, direction="NOTDEFINED")
        done.append((p, best))
    return done


# --------------------------------------------------------------------------
# segments in the scene


class Seg:
    """A duct segment object: axis, direction, section and local axes."""

    def __init__(self, tool, obj):
        self.obj = obj
        self.element = tool.Ifc.get_entity(obj)
        ifc = tool.Ifc.get()
        profile = tool.Model.get_flow_segment_profile(self.element)
        self.section = profile_section(profile, _scale(ifc)) if profile else None
        self.start, self.end = tool.Model.get_flow_segment_axis(obj)
        self.length = (self.end - self.start).length
        self.dir = (self.end - self.start).normalized()
        m = obj.matrix_world.to_3x3().normalized()
        self.x, self.y = m.col[0].normalized(), m.col[1].normalized()

    def extents(self, v):
        """(size along v, size across v and the axis) in mm, v perpendicular to the axis."""
        s = self.section
        if s.shape == "round":
            return s.d, s.d
        along = abs(v.dot(self.x)) * s.w + abs(v.dot(self.y)) * s.h
        across = abs(v.dot(self.x)) * s.h + abs(v.dot(self.y)) * s.w
        return along, across

    def oriented(self, v):
        """Section whose width lies along v (v perpendicular to the axis)."""
        from .ifclibgen.fittings import Section
        if self.section.shape == "round":
            return self.section
        a, b = self.extents(v)
        return Section.rect(round(a, 2), round(b, 2))

    def project(self, p):
        """(distance along the axis from start, foot point, perpendicular vector from axis to p)."""
        t = (p - self.start).dot(self.dir)
        foot = self.start + self.dir * t
        return t, foot, p - foot


def segments(tool, objs):
    out = []
    for o in objs:
        el = tool.Ifc.get_entity(o)
        if el is not None and el.is_a("IfcDuctSegment"):
            s = Seg(tool, o)
            if s.section is not None:
                out.append(s)
    return out


def classify(a, b):
    """('bend'|'transition'|'junction', main, branch, branch_end_point) for two segments."""
    parallel = abs(a.dir.dot(b.dir)) > 0.9999
    for main, branch in ((a, b), (b, a)):
        # a branch end within the branch's half size of main's end is a corner (drawn
        # overlapping, e.g. a mitred polyline), not a tee
        margin = max(branch.section.width, branch.section.height) / 2000 + TOL
        for p in (branch.start, branch.end):
            t, foot, perp = main.project(p)
            reach = max(main.section.width, main.section.height) / 2000 + TOL
            if not parallel and margin < t < main.length - margin and perp.length <= reach:
                return "junction", main, branch, p
    if parallel:
        return "transition", a, b, None
    return "bend", a, b, None


def trim_to(tool, seg, near_point, target):
    """Move the end of seg that is nearest near_point to target (on the axis)."""
    from bonsai.bim.module.model.profile import DumbProfileJoiner
    connection = "ATEND" if (seg.end - near_point).length < (seg.start - near_point).length else "ATSTART"
    DumbProfileJoiner().join_E(seg.obj, target, connection=connection)


def segment_ports(tool, element):
    return list(tool.System.get_ports(element))


def frame_matrix(origin, x, y):
    x = x.normalized()
    y = (y - y.dot(x) * x).normalized()
    z = x.cross(y)
    m = Matrix.Identity(4)
    for i in range(3):
        m[i][0], m[i][1], m[i][2], m[i][3] = x[i], y[i], z[i], origin[i]
    return m


def junction(op, tool, context, main, branch, end_point, mode, collar_mm):
    """Tee (main split) or tap (main whole) where branch's end meets main's side."""
    from .ifclibgen import fittings
    t, foot, _ = main.project(end_point)
    other = branch.start if (branch.end - end_point).length < 1e-6 else branch.end
    bdir = (other - end_point).normalized()  # from the main outwards
    x = main.dir.copy()
    if bdir.dot(x) < -1e-6:
        x = -x
    yv = bdir - bdir.dot(x) * x
    if yv.length < 1e-6:
        raise ValueError("the branch runs along the main")
    yv.normalize()
    angle = math.degrees(x.angle(bdir))
    angle = round(angle * 2) / 2
    main_sec = main.oriented(yv)
    z = x.cross(yv)
    branch_sec = branch.oriented(branch.x if branch.section.shape == "round" else _perp_in(branch, z))
    if mode == "TAP":
        pkg = fittings.tap(main_sec, branch_sec, angle=angle, collar=collar_mm)
        origin = foot
    else:
        pkg = fittings.tee(main_sec, branch_sec, angle=angle, collar=collar_mm)
        xc = pkg.types[0].params["BranchAxisX"] / 1000
        origin = foot - x * xc
    ftype, _ = ensure_fitting_type(tool, pkg)
    matrix = frame_matrix(origin, x, yv)
    td = pkg.types[0]
    ports_local = {p["name"]: Vector(p["at"]) / 1000 for p in td.ports}
    world = {k: matrix @ v for k, v in ports_local.items()}

    # trim the branch back to the fitting's branch port
    trim_to(tool, branch, end_point, world["Branch"])
    affected = [branch.element]
    if mode == "TEE":
        affected += split_around(tool, main, foot, world["Inlet"], world["Outlet"])
    obj, element = place_fitting(tool, context, ftype, matrix)
    context.view_layer.update()
    seg_ports = [p for e in affected for p in segment_ports(tool, e)]
    connected = connect_nearest(tool, segment_ports(tool, element), seg_ports)
    from .systems_ui import adopt
    adopt(tool, [element] + affected)
    return obj, pkg.types[0].name, len(connected)


def split_around(tool, seg, cut_point, inlet, outlet):
    """Split seg at cut_point and pull the two halves back to the fitting's inlet and
    outlet (world points on the axis). Returns the elements of both halves."""
    from bonsai.bim.module.model.mep import split_mep_segment
    cut = (cut_point - seg.start).dot(seg.dir)
    new_obj = split_mep_segment(seg.obj, cut)
    if new_obj is None:
        raise ValueError("the fitting does not fit on the segment")
    first, second = Seg(tool, seg.obj), Seg(tool, new_obj)
    a_end, b_end = (inlet, outlet) if (inlet - seg.start).length < (outlet - seg.start).length else (outlet, inlet)
    out = []
    for s, other, target in ((first, second, a_end), (second, first, b_end)):
        for port in segment_ports(tool, s.element):
            c = tool.System.get_connected_port(port)
            if c is not None and c in segment_ports(tool, other.element):
                tool.Ifc.run("system.disconnect_port", port=port)
        trim_to(tool, s, cut_point, target)
        out.append(s.element)
    return out


def insert_inline(tool, context, seg, pkg, at_point, anchor="CENTER", offset=0.0, flip=False):
    """Put an in-line product (silencer) into seg at at_point's projection on the axis.
    anchor: the point is its CENTER, or one END (an edge, e.g. a wall face): the product
    goes from there to the side where it fits (the longer side if both; flip = the other
    side). offset (m) moves it further away from the point. Returns (obj, connected, side)."""
    td = pkg.types[0]
    total = td.params["TotalLength"] / 1000
    t, _, _ = seg.project(at_point)
    if anchor == "CENTER":
        tc = t + offset
    else:
        sides = [t + offset + total / 2, t - offset - total / 2]  # along the duct, back
        sides.sort(key=lambda c: -min(c, seg.length - c))  # the side with more room first
        if flip:
            sides.reverse()
        tc = sides[0]
    # the fixed point, kept when the silencer is edited later: the cursor's edge or the centre
    keep = "Centre" if anchor == "CENTER" else ("Inlet" if tc > t else "Outlet")
    lo, hi = total / 2, seg.length - total / 2
    if seg.length < total + TOL:
        raise ValueError(f"{td.name} ({total * 1000:g} mm) is longer than the duct ({seg.length * 1000:.0f} mm)")
    shift = min(max(tc, lo), hi) - tc  # past an end of the duct: slide it back on
    tc += shift
    # closer than TOL to an end: put it right at that end, no stub of duct left there
    at_end = "start" if tc - lo < TOL else "end" if hi - tc < TOL else None
    if at_end:
        shift += (lo if at_end == "start" else hi) - tc
        tc = lo if at_end == "start" else hi
    foot = seg.start + seg.dir * tc
    ftype, _ = ensure_fitting_type(tool, pkg)
    matrix = frame_matrix(foot - seg.dir * (total / 2), seg.dir, seg.x)
    world = {p["name"]: matrix @ (Vector(p["at"]) / 1000) for p in td.ports}
    if at_end:
        # the duct end it replaces: whatever was connected there goes to the silencer
        end_pt = seg.start if at_end == "start" else seg.end
        neighbours = []
        for port in segment_ports(tool, seg.element):
            c = tool.System.get_connected_port(port)
            if c is not None and (port_world(tool, port) - end_pt).length < TOL:
                tool.Ifc.run("system.disconnect_port", port=port)
                neighbours.append(c)
        trim_to(tool, seg, end_pt, world["Outlet"] if at_end == "start" else world["Inlet"])
        affected = [seg.element]
    else:
        neighbours = []
        affected = split_around(tool, seg, foot, world["Inlet"], world["Outlet"])
    obj, element = place_fitting(tool, context, ftype, matrix)
    context.view_layer.update()
    seg_ports = [p for e in affected for p in segment_ports(tool, e)] + neighbours
    connected = connect_nearest(tool, segment_ports(tool, element), seg_ports)
    set_keep(tool, element, "Centre" if abs(shift) > 1e-4 else keep)
    from .systems_ui import adopt
    adopt(tool, [element] + affected)
    return obj, len(connected), abs(shift)


PSET_PLACEMENT = "LibGen_Placement"
KEEP_ITEMS = [("Centre", "Centre", "The centre stays where it is"),
              ("Inlet", "Inlet End", "The inlet end stays (e.g. at a wall face)"),
              ("Outlet", "Outlet End", "The outlet end stays")]


def set_keep(tool, element, keep):
    import ifcopenshell.util.element
    ifc = tool.Ifc.get()
    pset = ifcopenshell.util.element.get_pset(element, PSET_PLACEMENT, should_inherit=False)
    pset = ifc.by_id(pset["id"]) if pset else tool.Ifc.run("pset.add_pset", product=element, name=PSET_PLACEMENT)
    tool.Ifc.run("pset.edit_pset", pset=pset, properties={"Keep": keep})


def get_keep(element):
    import ifcopenshell.util.element
    v = (ifcopenshell.util.element.get_pset(element, PSET_PLACEMENT, should_inherit=False) or {}).get("Keep")
    return v if v in ("Centre", "Inlet", "Outlet") else "Centre"


def silencer_info(element):
    """(connection Section, params dict) of a silencer made by ifclibgen, else (None, {})."""
    import ifcopenshell.util.element
    from .ifclibgen.fittings import parse_section
    t = ifcopenshell.util.element.get_type(element)
    if t is None or not (t.Name or "").startswith("Duct Silencer "):
        return None, {}
    try:
        sec = parse_section(t.Name.split()[2])
    except Exception:
        return None, {}
    return sec, ifcopenshell.util.element.get_pset(t, "LibGen_Parameters") or {}


def resize_inline(tool, context, obj, pkg, keep):
    """Give an in-line product (silencer) the type of pkg, keeping its `keep` point in place;
    the duct segments joined to it by ports are stretched or shortened to follow."""
    import numpy as np
    import ifcopenshell.util.placement
    import ifcopenshell.util.system
    element = tool.Ifc.get_entity(obj)
    new_td = pkg.types[0]
    new_total = new_td.params["TotalLength"] / 1000
    m0 = obj.matrix_world.copy()
    x = m0.col[0].to_3d().normalized()
    ports = segment_ports(tool, element)
    _, old_params = silencer_info(element)
    old_total = float(old_params.get("TotalLength", 0)) / 1000
    if old_total <= 0:
        raise ValueError("not a silencer made by ifclibgen")
    # what each side is joined to
    sides = {}
    for p in ports:
        w = port_world(tool, p)
        name = "Inlet" if (w - m0.translation).length < (w - (m0.translation + x * old_total)).length else "Outlet"
        c = tool.System.get_connected_port(p)
        sides[name] = (p, w, c, ifcopenshell.util.system.get_port_element(c) if c is not None else None)
    movable = {n for n, (_, _, c, e) in sides.items() if c is None or e.is_a("IfcDuctSegment")}
    fixed = [n for n in ("Inlet", "Outlet") if n not in movable]
    if len(fixed) == 2 and abs(new_total - old_total) > 1e-6:
        raise ValueError("both ends are joined to fittings: nothing can stretch")
    if fixed and keep != fixed[0]:
        keep = fixed[0]
    d = old_total - new_total
    shift = {"Inlet": 0.0, "Outlet": d, "Centre": d / 2}[keep]
    m1 = m0.copy()
    m1.translation = m0.translation + x * shift
    ftype, _ = ensure_fitting_type(tool, pkg)
    # new type, new place
    bpy.ops.bim.assign_type(relating_type=ftype.id(), related_object=obj.name)
    obj.matrix_world = m1
    context.view_layer.update()
    bpy.ops.bim.edit_object_placement(obj=obj.name)
    new_world = {"Inlet": m1 @ Vector((0, 0, 0)), "Outlet": m1 @ Vector((new_total, 0, 0))}
    # occurrence ports to the new ends
    for name, (p, w, c, e) in sides.items():
        pm = np.array(ifcopenshell.util.placement.get_placement(p.ObjectPlacement, should_return_si=True), float)
        pm[:3, 3] = list(new_world[name])  # same orientation, new position
        tool.Ifc.run("geometry.edit_object_placement", product=p, matrix=pm, is_si=True)
    # neighbours follow
    affected = []
    for name, (p, w, c, e) in sides.items():
        if e is None or not e.is_a("IfcDuctSegment"):
            continue
        tool.Ifc.run("system.disconnect_port", port=p)
        if (new_world[name] - w).length > 1e-6:
            trim_to(tool, Seg(tool, tool.Ifc.get_object(e)), w, new_world[name])
        affected.append(e)
    context.view_layer.update()
    connect_nearest(tool, ports, [q for e in affected for q in segment_ports(tool, e)])
    set_keep(tool, element, keep)
    from .systems_ui import adopt
    adopt(tool, [element] + affected)  # new geometry: put the system colour back
    return keep


def _perp_in(seg, z):
    """Unit vector across seg's axis that is perpendicular to z (the fitting's width axis)."""
    v = seg.dir.cross(z)
    return v.normalized() if v.length > 1e-6 else seg.x


# --------------------------------------------------------------------------
# operators


def _section(props, prefix=""):
    from .ifclibgen.fittings import Section
    shape = getattr(props, prefix + "shape")
    if shape == "ROUND":
        return Section.round(getattr(props, prefix + "d"))
    return Section.rect(getattr(props, prefix + "w"), getattr(props, prefix + "h"))


@ifc_undo
class IFCLIB_OT_duct_type(bpy.types.Operator):
    """Find or create the duct, pipe or cable tray type of this size and make it the active type: then draw with Shift+A"""
    bl_idname = "ifclib.duct_type"
    bl_label = "Use Type"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return _bonsai() is not None

    def execute(self, context):
        tool = _bonsai()
        p = context.scene.ifclib_duct
        element, created = type_of_props(tool, p)
        make_active_type(tool, element)
        self.report({"INFO"}, f"{element.Name} {'created' if created else 'found'} and active: draw with Shift+A")
        return {"FINISHED"}


def type_of_props(tool, p):
    """(type, created) of what a run panel says: its family and size, else the old way by kind."""
    fam, series, size = choice(p)
    if fam is not None:
        from .families import type_for
        return type_for(tool, fam, series, size)
    if p.kind == "PIPE":
        return ensure_pipe_type(tool, p.pipe_d, p.pipe_wall, None, p.material or PIPE_MATERIAL)
    if p.kind == "TRAY":
        return ensure_tray_type(tool, p.tray_w, p.tray_h, p.tray_t, p.material or TRAY_MATERIAL)
    return ensure_segment_type(tool, _section(p), p.material or MATERIAL)


def draw_run(lay, p):
    """Family, series and size of a run panel (Ducts, Pipes, Trays and Selected Segment)."""
    from .families import catalog
    lay.prop(p, "family", text="")
    fam = catalog().get(p.family)
    if fam is None:
        lay.label(text="No family in the catalogue for this kind", icon="ERROR")
        return
    if fam.shape != "tray" and len(fam.series) > 1:
        lay.prop(p, "series", text="Series")
    if fam.shape == "round":
        row = lay.row(align=True)
        row.prop(p, "size", text="")
        if fam.kind == "duct":
            sub = row.row(align=True)
            sub.enabled = p.size == "CUSTOM"
            sub.prop(p, "d")
        else:
            sub = row.row(align=True)
            sub.enabled = p.size == "CUSTOM"
            sub.prop(p, "pipe_d")
            sub.prop(p, "pipe_wall")
    else:
        tray = fam.shape == "tray"
        row = lay.row(align=True)
        row.prop(p, "side_w", text="W")
        if p.side_w == "CUSTOM":
            row.prop(p, "tray_w" if tray else "w", text="")
        row.prop(p, "side_h", text="H")
        if p.side_h == "CUSTOM":
            row.prop(p, "tray_h" if tray else "h", text="")
        if tray:
            lay.prop(p, "tray_t")
    hint(lay, fam.material)


KIND_ITEMS = [
    ("BEND", "Bend", "Bend at an angle"),
    ("TRANSITION", "Transition", "Change of size, with optional offset"),
    ("TEE", "Tee", "Main with a branch"),
    ("TAP", "Tap", "Branch into a whole main"),
    ("CAP", "Cap", "End cap"),
    ("SILENCER", "Silencer", "Silencer: body between two connections"),
]
LENGTH_ITEMS = [("600", "600", ""), ("900", "900", ""), ("1200", "1200", ""), ("CUSTOM", "Custom", "")]


def _silencer_props():
    return {
        "sil_length": bpy.props.EnumProperty(name="Length", items=LENGTH_ITEMS, default="900",
                                             description="Silencer body length, mm"),
        "sil_custom": bpy.props.FloatProperty(name="Custom Length", default=1000, min=50, description="mm"),
        "sil_body": bpy.props.StringProperty(
            name="Body", default="",
            description="Body size: empty = auto (round: Ø + 100, rect: as the duct), or Ø / WxH in mm"),
    }


def silencer_package(props, section):
    from .ifclibgen import fittings
    length = props.sil_custom if props.sil_length == "CUSTOM" else float(props.sil_length)
    body = props.sil_body.strip() or None
    if body is not None and section.shape == "round":
        body = float(body.lstrip("ØøDd").replace(",", "."))
    return fittings.silencer(section, length, body)


def _place_props():
    return {
        "anchor": bpy.props.EnumProperty(
            name="Cursor at", default="CENTER",
            items=[("CENTER", "Centre", "The 3D cursor is the centre of the silencer"),
                   ("END", "Edge", "The 3D cursor is an end of the silencer (e.g. a wall face): "
                                   "it goes to the side where there is room")]),
        "flip": bpy.props.BoolProperty(name="Other Side",
                                       description="Put the silencer on the other side of the cursor"),
        "offset": bpy.props.FloatProperty(
            name="Offset", default=0.0, subtype="DISTANCE",
            description="Gap from the cursor to the silencer (Edge) or shift of the centre along the duct (Centre)"),
    }


SILENCER_KEYS = ("sil_length", "sil_custom", "sil_body", "anchor", "flip", "offset")


def draw_silencer(lay, props, place=False):
    row = lay.row(align=True)
    row.prop(props, "sil_length", expand=True)
    if props.sil_length == "CUSTOM":
        lay.prop(props, "sil_custom")
    lay.prop(props, "sil_body")
    if place:
        row = lay.row(align=True)
        row.prop(props, "anchor", expand=True)
        if props.anchor == "END":
            row.prop(props, "flip", toggle=True)
        lay.prop(props, "offset")
SHAPE_ITEMS = [("RECT", "Rect", "Rectangular W x H"), ("ROUND", "Round", "Round D")]


def _size_props(prefix, label, w=250.0, h=300.0, d=160.0, update=None):
    up = {"update": update} if update else {}
    return {
        prefix + "shape": bpy.props.EnumProperty(name=label, items=SHAPE_ITEMS),
        prefix + "w": bpy.props.FloatProperty(name="W", default=w, min=10, description="Width, mm", **up),
        prefix + "h": bpy.props.FloatProperty(name="H", default=h, min=10, description="Height, mm", **up),
        prefix + "d": bpy.props.FloatProperty(name="D", default=d, min=10, description="Diameter, mm", **up),
    }


@ifc_undo
class IFCLIB_OT_add_fitting(bpy.types.Operator):
    """Add a fitting or silencer of any size at the 3D cursor (inlet at the cursor, along the cursor's X), not joined to anything"""
    bl_idname = "ifclib.add_fitting"
    bl_label = "Add at 3D Cursor"
    bl_options = {"REGISTER", "UNDO"}

    kind: bpy.props.EnumProperty(name="Kind", items=KIND_ITEMS)
    angle: bpy.props.FloatProperty(name="Angle", default=90, min=1, max=179, description="Degrees")
    radius: bpy.props.FloatProperty(name="Radius", default=0, min=0, description="Bend centre-line radius, mm (0 = auto)")
    up: bpy.props.BoolProperty(name="Bend over height", description="Turn up/down instead of sideways")
    length: bpy.props.FloatProperty(name="Length", default=0, min=0, description="Transition length, mm (0 = auto)")
    offset_w: bpy.props.FloatProperty(name="Offset W", default=0, description="Outlet offset along the width, mm")
    offset_h: bpy.props.FloatProperty(name="Offset H", default=0, description="Outlet offset along the height, mm")
    __annotations__.update(_size_props("a_", "Inlet / Main"))
    __annotations__.update(_size_props("b_", "Outlet / Branch", 250, 250, 160))
    __annotations__.update(_silencer_props())

    @classmethod
    def poll(cls, context):
        return _bonsai() is not None

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self)

    def draw(self, context):
        lay = self.layout
        lay.prop(self, "kind")
        draw_size(lay, self, "a_")
        if self.kind in ("TRANSITION", "TEE", "TAP"):
            draw_size(lay, self, "b_")
        if self.kind in ("BEND", "TEE", "TAP"):
            lay.prop(self, "angle")
        if self.kind == "BEND":
            lay.prop(self, "radius")
            lay.prop(self, "up")
        if self.kind == "SILENCER":
            draw_silencer(lay, self)
        if self.kind == "TRANSITION":
            lay.prop(self, "length")
            row = lay.row(align=True)
            row.prop(self, "offset_w")
            row.prop(self, "offset_h")

    def package(self):
        from .ifclibgen import fittings
        a, b = _section(self, "a_"), _section(self, "b_")
        if self.kind == "BEND":
            return fittings.bend(a, self.angle, self.radius or None, plane="height" if self.up else "width")
        if self.kind == "TRANSITION":
            return fittings.transition(a, b, self.length or None, self.offset_w, self.offset_h)
        if self.kind == "TEE":
            return fittings.tee(a, b, min(self.angle, 90))
        if self.kind == "TAP":
            return fittings.tap(a, b, self.angle)
        if self.kind == "SILENCER":
            return silencer_package(self, a)
        return fittings.cap(a)

    def execute(self, context):
        tool = _bonsai()
        try:
            pkg = self.package()
            ftype, _ = ensure_fitting_type(tool, pkg)
            cursor = context.scene.cursor.matrix.copy()
            obj, _ = place_fitting(tool, context, ftype, cursor)
        except Exception as e:
            self.report({"ERROR"}, str(e))
            return {"CANCELLED"}
        self.report({"INFO"}, f"{pkg.types[0].name} added")
        return {"FINISHED"}


def draw_size(lay, props, prefix):
    row = lay.row(align=True)
    row.prop(props, prefix + "shape", text="")
    if getattr(props, prefix + "shape") == "ROUND":
        row.prop(props, prefix + "d")
    else:
        row.prop(props, prefix + "w")
        row.prop(props, prefix + "h")


@ifc_undo
class IFCLIB_OT_fitting_from_selection(bpy.types.Operator):
    """Join two selected duct segments with the fitting their position calls for:
bend (ends at an angle), transition (in line), tee or tap (end of one on the side of the other)"""
    bl_idname = "ifclib.fitting_from_selection"
    bl_label = "Join 2 Segments"
    bl_options = {"REGISTER", "UNDO"}

    junction: bpy.props.EnumProperty(
        name="Junction", items=[("TEE", "Tee", "Split the main and insert a tee"),
                                ("TAP", "Tap", "Keep the main whole and insert a tap")])
    radius: bpy.props.FloatProperty(name="Bend Inner Radius", default=0, min=0, subtype="DISTANCE",
                                    description="Bend inner radius (0 = project fitting defaults)")
    collar: bpy.props.FloatProperty(name="Collar", default=0, min=0, subtype="DISTANCE",
                                    description="Straight ends of the fitting and of tee/tap branches "
                                                "(0 = project fitting defaults)")

    @classmethod
    def poll(cls, context):
        return _bonsai() is not None and len(context.selected_objects) == 2

    def execute(self, context):
        tool = _bonsai()
        segs = segments(tool, context.selected_objects)
        if len(segs) != 2:
            self.report({"ERROR"}, "Select two duct segments")
            return {"CANCELLED"}
        kind, a, b, end_point = classify(*segs)
        before = set(tool.Ifc.get().by_type("IfcDuctFitting"))
        from . import refit
        try:
            if kind == "bend":
                # ends drawn past the corner (overlapping): back to the corner first, Bonsai's bend needs that
                from .refit import _closest
                pa, pb = _closest(a.start, a.dir, b.start, b.dir)
                corner = (pa + pb) / 2
                for s in (a, b):
                    near, far = (s.start, s.end) if (s.start - corner).length < (s.end - corner).length \
                        else (s.end, s.start)
                    if (near - corner).dot(near - far) > TOL and (far - corner).length > TOL:
                        trim_to(tool, s, near, s.start + s.dir * (corner - s.start).dot(s.dir))
                context.view_layer.update()
                a, b = (Seg(tool, s.obj) for s in (a, b))
                w = max(a.section.width, a.section.height) / 1000
                bpy.ops.bim.mep_add_bend(start_segment_id=a.element.id(), end_segment_id=b.element.id(),
                                         radius=w, start_length=0.05, end_length=0.05)
            elif kind == "transition":
                # Bonsai trims both ends for its own transition; the larger duct gets its end back below
                from .refit import _area
                big, small = (a, b) if _area(a.section) >= _area(b.section) else (b, a)
                mid = (small.start + small.end) / 2
                big_end = (big.start if (big.start - mid).length < (big.end - mid).length else big.end).copy()
                bpy.ops.bim.mep_add_transition(start_segment_id=a.element.id(), end_segment_id=b.element.id(),
                                               start_length=0.05, end_length=0.05)
                context.view_layer.update()
                trim_to(tool, Seg(tool, big.obj), big_end, big_end)
                context.view_layer.update()
            else:
                junction(self, tool, context, a, b, end_point, self.junction, 50.0)
            new = list(set(tool.Ifc.get().by_type("IfcDuctFitting")) - before)
            if not new:
                raise RuntimeError("no fitting was made")
            el = new[0]
            ov = {}
            if kind == "bend" and self.radius:
                ov.update(RadiusRef="Inner", Radius=round(self.radius * 1000, 1))
            if self.collar:
                c = round(self.collar * 1000, 1)
                if kind == "junction" and self.junction == "TEE":
                    ov.update(MainCollar=c, BranchCollar=c)
                elif kind != "transition":
                    ov["Collar"] = c
            # the standard fitting with the project's defaults (Bonsai's bend / transition is rebuilt)
            name = refit.refit(tool, context, el, overrides=ov)
            refit.set_state(tool, el, overrides=ov)
            from .systems_ui import adopt
            adopt(tool, [el] + [x.element for x in (a, b)])
            self.report({"INFO"}, f"{name}: {len(refit.connections(tool, el)[0])} segment(s) joined")
        except Exception as e:
            self.report({"ERROR"}, f"{type(e).__name__}: {e}")
            return {"CANCELLED"}
        return {"FINISHED"}


@ifc_undo
class IFCLIB_OT_insert_silencer(bpy.types.Operator):
    """Cut the selected duct segment and put a silencer of its size there, centred at the 3D cursor;
both halves are trimmed and connected by ports"""
    bl_idname = "ifclib.insert_silencer"
    bl_label = "Insert Silencer"
    bl_options = {"REGISTER", "UNDO"}
    __annotations__ = {**_silencer_props(), **_place_props()}

    @classmethod
    def poll(cls, context):
        return _bonsai() is not None and len(context.selected_objects) == 1

    def draw(self, context):
        draw_silencer(self.layout, self, place=True)

    def execute(self, context):
        tool = _bonsai()
        segs = segments(tool, context.selected_objects)
        if len(segs) != 1:
            self.report({"ERROR"}, "Select one duct segment")
            return {"CANCELLED"}
        seg = segs[0]
        try:
            pkg = silencer_package(self, seg.section)
            obj, n, shift = insert_inline(tool, context, seg, pkg, context.scene.cursor.location.copy(),
                                          self.anchor, self.offset, self.flip)
        except Exception as e:
            self.report({"ERROR"}, f"{type(e).__name__}: {e}" if not isinstance(e, ValueError) else str(e))
            return {"CANCELLED"}
        if shift > 1e-4:
            self.report({"WARNING"}, f"{pkg.types[0].name}: did not fit at the cursor, moved {shift * 1000:.0f} mm "
                                     f"along the duct; {n} port(s) connected")
        else:
            self.report({"INFO"}, f"{pkg.types[0].name}: {n} port(s) connected")
        return {"FINISHED"}


def active_silencer(context):
    tool = _bonsai()
    obj = context.active_object
    el = tool.Ifc.get_entity(obj) if tool and obj else None
    if el is None or not el.is_a("IfcDuctSilencer"):
        return None, None
    return obj, el


@ifc_undo
class IFCLIB_OT_edit_silencer(bpy.types.Operator):
    """Change the length or body of the selected silencer. The chosen point stays in place,
the ducts joined to it are stretched or shortened, connections are kept"""
    bl_idname = "ifclib.edit_silencer"
    bl_label = "Edit Silencer"
    bl_options = {"REGISTER", "UNDO"}
    __annotations__ = _silencer_props()
    __annotations__["keep"] = bpy.props.EnumProperty(name="Keep", items=KEEP_ITEMS,
                                                     description="Which point of the silencer stays in place")

    @classmethod
    def poll(cls, context):
        return active_silencer(context)[1] is not None

    def invoke(self, context, event):
        from .ifclibgen.fittings import SILENCER_CASING, Section
        _, el = active_silencer(context)
        sec, params = silencer_info(el)
        if sec is None:
            self.report({"ERROR"}, "This silencer was not made by ifclibgen")
            return {"CANCELLED"}
        length = float(params.get("Length", 900))
        key = str(int(length)) if length in (600.0, 900.0, 1200.0) else "CUSTOM"
        self.sil_length = key
        self.sil_custom = length
        bw, bh = float(params.get("BodyWidth", 0)), float(params.get("BodyHeight", 0))
        if sec.shape == "round":
            self.sil_body = "" if abs(bw - sec.d - SILENCER_CASING) < 0.01 else f"{bw:g}"
        else:
            self.sil_body = "" if Section.rect(bw, bh) == sec else f"{bw:g}x{bh:g}"
        self.keep = get_keep(el)
        return context.window_manager.invoke_props_dialog(self)

    def draw(self, context):
        draw_silencer(self.layout, self)
        self.layout.prop(self, "keep")

    def execute(self, context):
        tool = _bonsai()
        obj, el = active_silencer(context)
        sec, _ = silencer_info(el)
        if sec is None:
            self.report({"ERROR"}, "This silencer was not made by ifclibgen")
            return {"CANCELLED"}
        try:
            pkg = silencer_package(self, sec)
            kept = resize_inline(tool, context, obj, pkg, self.keep)
        except Exception as e:
            self.report({"ERROR"}, str(e) if isinstance(e, ValueError) else f"{type(e).__name__}: {e}")
            return {"CANCELLED"}
        note = "" if kept == self.keep else f" ({kept} kept: the other end is joined to a fitting)"
        self.report({"INFO"}, f"{pkg.types[0].name}{note}")
        return {"FINISHED"}


# --------------------------------------------------------------------------
# sections (звенья)


def sections_run_api(tool):
    return lambda cmd, **kw: tool.Ifc.run(cmd, **kw)


@ifc_undo
class IFCLIB_OT_duct_rules(bpy.types.Operator):
    """Store the standard piece lengths and the minimum insert on every duct segment type of the project"""
    bl_idname = "ifclib.duct_rules"
    bl_label = "Apply to Duct Types"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return _bonsai() is not None

    def execute(self, context):
        import ifcopenshell.util.element
        from .ifclibgen import sections
        tool = _bonsai()
        ifc = tool.Ifc.get()
        p = context.scene.ifclib_duct
        k = _scale(ifc) * 1000
        n = 0
        for t in ifc.by_type(SEGMENT_CLASS):
            m = ifcopenshell.util.element.get_material(t)
            prof = m.MaterialProfiles[0].Profile if m and m.is_a("IfcMaterialProfileSet") and m.MaterialProfiles else None
            shape, _ = sections.profile_section(prof, k)
            if shape is None:
                continue
            std = p.std_round if shape == "round" else p.std_rect
            pset = ifcopenshell.util.element.get_pset(t, sections.PSET_RULE)
            pset = ifc.by_id(pset["id"]) if pset else tool.Ifc.run("pset.add_pset", product=t, name=sections.PSET_RULE)
            tool.Ifc.run("pset.edit_pset", pset=pset, properties={"StandardLength": float(std),
                                                                   "MinInsert": float(p.min_insert)})
            n += 1
        self.report({"INFO"}, f"Rule stored on {n} duct type(s)")
        return {"FINISHED"}


@ifc_undo
class IFCLIB_OT_duct_sections(bpy.types.Operator):
    """Split every straight duct into standard pieces and inserts, count connectors,
store the split on each segment (LibGen_DuctSections) and show the summary"""
    bl_idname = "ifclib.duct_sections"
    bl_label = "Count Sections"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return _bonsai() is not None

    def execute(self, context):
        import json
        from .ifclibgen import sections
        tool = _bonsai()
        sch = sections.schedule(tool.Ifc.get())
        sections.write_results(tool.Ifc.get(), sch, sections_run_api(tool))
        rows = sch.summary()
        context.scene.ifclib_duct.summary = json.dumps(rows, ensure_ascii=False)
        checks = sum(1 for r in sch.runs if r.check)
        msg = f"{len(sch.runs)} duct run(s)" + (f", {checks} shorter than the minimum insert" if checks else "")
        self.report({"WARNING"} if checks else {"INFO"}, msg)
        return {"FINISHED"}


class IFCLIB_OT_duct_sections_export(bpy.types.Operator):
    """Save the sections summary and every duct run as CSV (opens in Excel)"""
    bl_idname = "ifclib.duct_sections_export"
    bl_label = "Export CSV"
    filepath: bpy.props.StringProperty(subtype="FILE_PATH")
    filter_glob: bpy.props.StringProperty(default="*.csv", options={"HIDDEN"})

    @classmethod
    def poll(cls, context):
        return _bonsai() is not None

    def invoke(self, context, event):
        import os
        tool = _bonsai()
        path = tool.Ifc.get_path() or "project.ifc"
        self.filepath = os.path.splitext(path)[0] + "-sections.csv"
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}

    def execute(self, context):
        from .ifclibgen import sections
        tool = _bonsai()
        sch = sections.schedule(tool.Ifc.get())
        sections.write_csv(sch, bpy.path.abspath(self.filepath))
        self.report({"INFO"}, f"{len(sch.runs)} duct run(s) -> {self.filepath}")
        return {"FINISHED"}


class IFCLIB_PT_duct_sections(bpy.types.Panel):
    bl_label = "Duct Sections"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "IFC Lib"
    bl_parent_id = "IFCLIB_PT_main"
    bl_options = {"DEFAULT_CLOSED"}

    def draw(self, context):
        import json
        lay = self.layout
        p = context.scene.ifclib_duct
        col = lay.column(align=True)
        col.prop(p, "std_rect")
        col.prop(p, "std_round")
        col.prop(p, "min_insert")
        lay.operator("ifclib.duct_rules", icon="PROPERTIES")
        row = lay.row(align=True)
        row.operator("ifclib.duct_sections", icon="SORTSIZE")
        row.operator("ifclib.duct_sections_export", icon="EXPORT", text="")
        try:
            rows = json.loads(p.summary) if p.summary else []
        except ValueError:
            rows = []
        last = None
        box = None
        for system, section, item, length, count in rows:
            if (system, section) != last:
                last = (system, section)
                box = lay.box()
                box.label(text=f"{system} · {section}", icon="MOD_LENGTH")
            r = box.row()
            if item == "Total length":
                r.label(text=f"Total {length / 1000:.2f} m")
            elif item == "Connector":
                r.label(text=f"Connectors: {count}")
            elif item == "Silencer":
                r.label(text=f"Silencer L{length:g} × {count}" if length != "" else f"Silencer × {count}")
            else:
                r.label(text=f"{'Standard' if item.startswith('Standard') else 'Insert'} {length:g} mm × {count}")


def _filling(self):
    from . import segment_ui
    return segment_ui.is_filling()


def _changed(self, context):
    """A value of the run changed: on the Selected Segment panel it may apply at once."""
    if _filling(self):
        return
    from . import segment_ui
    segment_ui.changed(self, context)


def _kind_update(self, context):
    if _filling(self):
        return
    from .families import families
    fams = families(self.kind)
    if fams:
        self.family = fams[0].key  # -> _family_update
    else:
        self.material = {"PIPE": PIPE_MATERIAL, "TRAY": TRAY_MATERIAL}.get(self.kind, MATERIAL)


def _family_update(self, context):
    if _filling(self):
        return
    from .families import catalog
    fam = catalog().get(self.family)
    if fam is None:
        return
    prev = _filling_push()
    try:
        self.material = fam.material
        if fam.kind == "duct":
            if fam.shape == "round" and self.shape == "RECT":
                self.d = equivalent_d(self.w, self.h)  # a round duct of the same air capacity
            elif fam.shape == "rect" and self.shape == "ROUND":
                self.w = self.h = self.d
            self.shape = "ROUND" if fam.shape == "round" else "RECT"
        if fam.series:
            if fam.shape != "tray" and self.series not in fam.series:
                self.series = fam.series_names[0]
        _pick_standard(self, fam)
    finally:
        _filling_pop(prev)
    _changed(self, context)


def equivalent_d(w, h):
    """Round duct of the same friction loss as a W×H one (Huebscher), mm."""
    return 1.30 * (w * h) ** 0.625 / (w + h) ** 0.25


def _pick_standard(self, fam):
    """After a family / series change: the size nearest to what is typed in, from the series."""
    series = self.series if self.series in fam.series else None
    if fam.shape == "round":
        sizes = fam.sizes(series)
        if not sizes:
            return
        d = self.d if fam.kind == "duct" else self.pipe_d
        best = min(sizes, key=lambda s: abs(s.d - d))
        self.size = best.nominal
        _write_size(self, fam, best)
    else:
        sides = fam.sides(series)
        hs = fam.heights() if fam.shape == "tray" else sides
        w, h = (self.tray_w, self.tray_h) if fam.shape == "tray" else (self.w, self.h)
        if sides:
            self.side_w = f"{min(sides, key=lambda v: abs(v - w)):g}"
        if hs:
            self.side_h = f"{min(hs, key=lambda v: abs(v - h)):g}"
        _write_sides(self, fam)


def _write_size(self, fam, size):
    if fam.kind == "duct":
        self.d = size.d
    else:
        self.pipe_d, self.pipe_wall = size.d, size.wall


def _write_sides(self, fam):
    for attr, key in (("side_w", "w"), ("side_h", "h")):
        v = getattr(self, attr)
        if v == "CUSTOM":
            continue
        if fam.shape == "tray":
            setattr(self, "tray_" + key, float(v))
        else:
            setattr(self, key, float(v))


def _series_update(self, context):
    if _filling(self):
        return
    from .families import catalog
    fam = catalog().get(self.family)
    if fam is None:
        return
    prev = _filling_push()
    try:
        _pick_standard(self, fam)
    finally:
        _filling_pop(prev)
    _changed(self, context)  # same geometry in the new series: the type stays, nothing changes


def _size_update(self, context):
    if _filling(self):
        return
    from .families import catalog
    if self.size == "CUSTOM":
        return  # the fields keep the size: nothing new until a value is typed in
    fam = catalog().get(self.family)
    if fam is not None:
        std = fam.size(self.series if self.series in fam.series else None, self.size)
        if std is not None:
            prev = _filling_push()
            try:
                _write_size(self, fam, std)
            finally:
                _filling_pop(prev)
    _changed(self, context)


def _sides_update(self, context):
    if _filling(self):
        return
    from .families import catalog
    fam = catalog().get(self.family)
    if fam is not None:
        prev = _filling_push()
        try:
            _write_sides(self, fam)
        finally:
            _filling_pop(prev)
    _changed(self, context)


def _filling_push():
    from . import segment_ui
    return segment_ui.push_filling()


def _filling_pop(prev):
    from . import segment_ui
    segment_ui.pop_filling(prev)


def _value_update(self, context):
    """A custom value typed in: the size / side list shows Custom if it is off the series."""
    if _filling(self):
        return
    from .families import catalog
    fam = catalog().get(self.family)
    if fam is not None:
        prev = _filling_push()
        try:
            sync_choice(self, fam)
        finally:
            _filling_pop(prev)
    _changed(self, context)


def sync_choice(self, fam):
    """Point the size / side lists at the values typed in (Custom when off the series)."""
    from .ifclibgen.catalog import Size
    series = self.series if self.series in fam.series else None
    if fam.shape == "round":
        if fam.kind == "duct":
            size = Size(d=self.d)
        else:
            size = Size(d=self.pipe_d, wall=self.pipe_wall)
        std = next((s for s in fam.sizes(series) if s.same(size) or (fam.kind == "duct" and abs(s.d - size.d) < 0.05)),
                   None)
        self.size = std.nominal if std else "CUSTOM"
        return
    w, h = (self.tray_w, self.tray_h) if fam.shape == "tray" else (self.w, self.h)
    sides = fam.sides(series)
    hs = fam.heights() if fam.shape == "tray" else sides
    self.side_w = next((f"{v:g}" for v in sides if abs(v - w) < 0.05), "CUSTOM")
    self.side_h = next((f"{v:g}" for v in hs if abs(v - h) < 0.05), "CUSTOM")


def choice(p):
    """(family, series, Size) of what the props say, family None when the catalogue has none."""
    from .families import catalog
    from .ifclibgen.catalog import Size
    fam = catalog().get(p.family)
    series = p.series if fam is not None and p.series in fam.series else ""
    if fam is None:
        return None, "", None
    if fam.shape == "round" and p.size != "CUSTOM":
        std = fam.size(series or None, p.size)  # the list wins over the fields
        if std is not None:
            return fam, series, std
    if fam.kind == "duct":
        size = Size(d=p.d) if fam.shape == "round" else Size(w=p.w, h=p.h)
    elif fam.kind in ("pipe", "conduit"):
        size = Size(d=p.pipe_d, wall=p.pipe_wall)
    else:
        size = Size(w=p.tray_w, h=p.tray_h, t=p.tray_t)
    if fam.shape != "round":
        vals = {"w": size.w, "h": size.h}
        for attr, key in (("side_w", "w"), ("side_h", "h")):
            v = getattr(p, attr)
            if v != "CUSTOM":
                vals[key] = float(v)
        size = Size(w=vals["w"], h=vals["h"], t=size.t)
    return fam, series, size


def _fam_items(self, context):
    from .families import family_items
    return family_items(self, context)


def _ser_items(self, context):
    from .families import series_items
    return series_items(self, context)


def _size_items(self, context):
    from .families import size_items
    return size_items(self, context)


def _side_items(self, context):
    from .families import side_items
    return side_items(self, context)


def _height_items(self, context):
    from .families import height_items
    return height_items(self, context)


class IFCLIB_PG_duct(bpy.types.PropertyGroup):
    __annotations__ = dict(_size_props("", "Section", update=_value_update))
    __annotations__["kind"] = bpy.props.EnumProperty(
        name="Kind", update=_kind_update,
        items=[("DUCT", "Duct", "Duct segment type (IfcDuctSegmentType)"),
               ("PIPE", "Pipe", "Pipe segment type (IfcPipeSegmentType), hollow round profile"),
               ("TRAY", "Tray", "Cable tray type (IfcCableCarrierSegmentType), U profile open at the top")])
    __annotations__["family"] = bpy.props.EnumProperty(
        name="Family", items=_fam_items, update=_family_update,
        description="Product line from the catalogue: material and size series")
    __annotations__["series"] = bpy.props.EnumProperty(
        name="Series", items=_ser_items, update=_series_update, description="Size series (standard) to pick from")
    __annotations__["size"] = bpy.props.EnumProperty(
        name="Size", items=_size_items, update=_size_update, description="Size from the series, or Custom")
    __annotations__["side_w"] = bpy.props.EnumProperty(
        name="W", items=_side_items, update=_sides_update, description="Width from the series, or Custom")
    __annotations__["side_h"] = bpy.props.EnumProperty(
        name="H", items=_height_items, update=_sides_update, description="Height from the series, or Custom")
    __annotations__["pipe_d"] = bpy.props.FloatProperty(name="Ø", default=33.7, min=5, description="Outer diameter, mm",
                                                        update=_value_update)
    __annotations__["pipe_wall"] = bpy.props.FloatProperty(name="Wall", default=2.6, min=0.1,
                                                           description="Wall thickness, mm", update=_value_update)
    __annotations__["tray_w"] = bpy.props.FloatProperty(name="W", default=200, min=10, description="Tray width, mm",
                                                        update=_value_update)
    __annotations__["tray_h"] = bpy.props.FloatProperty(name="H", default=50, min=5, description="Tray side height, mm",
                                                        update=_value_update)
    __annotations__["tray_t"] = bpy.props.FloatProperty(name="t", default=1, min=0.1, description="Sheet thickness, mm",
                                                        update=_value_update)
    __annotations__["material"] = bpy.props.StringProperty(name="Material", default=MATERIAL)
    __annotations__["std_rect"] = bpy.props.FloatProperty(name="Rect piece", default=1200, min=100,
                                                          description="Standard length of rectangular pieces, mm")
    __annotations__["std_round"] = bpy.props.FloatProperty(name="Round piece", default=3000, min=100,
                                                           description="Standard length of round pieces, mm")
    __annotations__["min_insert"] = bpy.props.FloatProperty(name="Min insert", default=200, min=0,
                                                            description="Shortest insert that is made, mm")
    __annotations__["summary"] = bpy.props.StringProperty(options={"HIDDEN"})
    __annotations__.update(_silencer_props())
    __annotations__.update(_place_props())


class IFCLIB_PT_ducts(bpy.types.Panel):
    bl_idname = "IFCLIB_PT_ducts"
    bl_label = "Ducts, Pipes, Trays"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "IFC Lib"
    bl_parent_id = "IFCLIB_PT_main"
    bl_options = {"DEFAULT_CLOSED"}

    def draw(self, context):
        lay = self.layout
        if _bonsai() is None:
            lay.label(text="Open an IFC project in Bonsai", icon="INFO")
            return
        p = context.scene.ifclib_duct
        lay.row().prop(p, "kind", expand=True)
        draw_run(lay, p)
        lay.operator("ifclib.duct_type", icon="MOD_LENGTH")
        hint(lay, "then draw with Shift+A (or on edges of a polyline)")
        from .resection import draw_apply
        draw_apply(lay, context)


def hint(lay, text):
    row = lay.row()
    row.scale_y = 0.7
    row.label(text=text)


class IFCLIB_PT_duct_fittings(bpy.types.Panel):
    bl_idname = "IFCLIB_PT_duct_fittings"
    bl_label = "Fittings & Silencers"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "IFC Lib"
    bl_parent_id = "IFCLIB_PT_main"
    bl_options = {"DEFAULT_CLOSED"}

    def draw(self, context):
        lay = self.layout
        if _bonsai() is None:
            lay.label(text="Open an IFC project in Bonsai", icon="INFO")
            return
        box = lay.box()
        box.label(text="Two selected segments", icon="RESTRICT_SELECT_OFF")
        box.operator("ifclib.fitting_from_selection", icon="AUTOMERGE_ON")
        hint(box, "bend, transition, tee or tap")
        box = lay.box()
        box.label(text="One segment + 3D cursor", icon="PIVOT_CURSOR")
        p = context.scene.ifclib_duct
        draw_silencer(box, p, place=True)
        op = box.operator("ifclib.insert_silencer", icon="MOD_PHYSICS")
        for k in SILENCER_KEYS:  # the button starts from the panel's settings, F9 adjusts after
            setattr(op, k, getattr(p, k))
        obj, el = active_silencer(context)
        if el is not None:
            box = lay.box()
            t = el.IsTypedBy[0].RelatingType.Name if el.IsTypedBy else el.Name
            box.label(text=f"Selected: {t}", icon="MOD_PHYSICS")
            row = box.row()
            row.label(text=f"Keeps: {get_keep(el)}")
            row.operator("ifclib.edit_silencer", text="Edit…", icon="GREASEPENCIL")
        from .fitting_ui import draw_defaults, draw_selected
        draw_selected(lay, context)
        box = lay.box()
        box.label(text="Free, any size", icon="ORIENTATION_CURSOR")
        box.operator("ifclib.add_fitting", icon="ADD")
        draw_defaults(lay, context)


classes = [IFCLIB_PG_duct, IFCLIB_OT_duct_type, IFCLIB_OT_add_fitting, IFCLIB_OT_fitting_from_selection,
           IFCLIB_OT_insert_silencer, IFCLIB_OT_edit_silencer, IFCLIB_OT_duct_rules, IFCLIB_OT_duct_sections,
           IFCLIB_OT_duct_sections_export, IFCLIB_PT_ducts, IFCLIB_PT_duct_fittings, IFCLIB_PT_duct_sections]


def register():
    bpy.types.Scene.ifclib_duct = bpy.props.PointerProperty(type=IFCLIB_PG_duct)


def unregister():
    del bpy.types.Scene.ifclib_duct
