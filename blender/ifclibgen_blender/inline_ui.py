"""Edit an in-line product already in a duct (damper, flow regulator, silencer…): turn it the
other way round along the flow, turn it about the duct axis, move it along the duct, or change
its type (another size or variant). The joined segments follow; everything stays in IFC."""

import math

import bpy
from mathutils import Matrix, Vector

from . import refit
from .ducts import _bonsai, hint, port_world
from .ifcundo import ifc_undo


def inline_of(context):
    """(tool, element, conns) of the active element if it sits in a duct with two joined ports."""
    tool = _bonsai()
    obj = context.active_object
    el = tool.Ifc.get_entity(obj) if tool and obj else None
    if el is None or not el.is_a("IfcDistributionFlowElement") or el.is_a("IfcFlowSegment"):
        return tool, None, []
    if el.is_a("IfcDuctFitting") and refit.standard_kind(el):
        return tool, None, []
    if len(list(tool.System.get_ports(el))) != 2:
        return tool, None, []
    conns, other = refit.connections(tool, el)
    if len(conns) != 2 or other:
        return tool, None, []
    if abs(conns[0].out.dot(conns[1].out)) < 0.9999:
        return tool, None, []
    return tool, el, conns


def _type_locals(tool, el, conns):
    """{occurrence port: local 4x4 of the type port it sits on}."""
    import ifcopenshell.util.element
    import ifcopenshell.util.unit
    from .terminals import type_ports
    t = ifcopenshell.util.element.get_type(el)
    unit = ifcopenshell.util.unit.calculate_unit_scale(tool.Ifc.get())
    m = tool.Ifc.get_object(el).matrix_world
    tps = [Matrix([list(r) for r in mm]) for _, mm, _ in type_ports(t, unit)]
    out = {}
    for c in conns:
        w = port_world(tool, c.port)
        out[c.port] = min(tps, key=lambda lm: ((m @ lm).translation - w).length)
    return t, out


def flow_dir(tool, el, conns):
    """(unit vector from the inlet end to the outlet end, True if the type names its Inlet)."""
    import ifcopenshell.util.unit
    from .terminals import type_ports
    t, locs = _type_locals(tool, el, conns)
    unit = ifcopenshell.util.unit.calculate_unit_scale(tool.Ifc.get())
    tps = [(n, Matrix([list(r) for r in m])) for n, m, _ in type_ports(t, unit)]
    name = {p: min(tps, key=lambda nm: (nm[1].translation - lm.translation).length)[0] for p, lm in locs.items()}
    a, b = conns
    if name.get(b.port, "").lower().startswith("inlet"):
        a, b = b, a
    named = name.get(a.port, "").lower().startswith("inlet")
    return (port_world(tool, b.port) - port_world(tool, a.port)).normalized(), named


def _check_room(conns_by_port, locals_, world):
    for port, conn in conns_by_port.items():
        at = (world @ locals_[port]).translation
        if (conn.far - at).dot(conn.out) < refit.MIN_LEFT:
            raise refit.RefitError("no room: the duct on one side would be used up")


def transform(tool, context, el, conns, kind, distance=0.0):
    """kind: REVERSE (inlet and outlet swap ends), TURN (180° about the duct axis), MOVE (along the duct)."""
    t, locs = _type_locals(tool, el, conns)
    obj = tool.Ifc.get_object(el)
    m = obj.matrix_world.copy()
    a, b = conns
    mid = (port_world(tool, a.port) + port_world(tool, b.port)) / 2
    axis = (-a.out).normalized()  # along the duct, from a's side to b's side
    by_port = {a.port: a, b.port: b}
    if kind == "MOVE":
        world = Matrix.Translation(flow_dir(tool, el, conns)[0] * distance) @ m
    else:
        if kind == "TURN":
            r_axis = axis
        else:  # keep 'up' up on a level duct: turn about the vertical
            r_axis = Vector((0, 0, 1)) if abs(axis.z) < 0.7 else axis.orthogonal().normalized()
        world = Matrix.Translation(mid) @ Matrix.Rotation(math.pi, 4, r_axis) @ Matrix.Translation(-mid) @ m
        if kind == "REVERSE":
            by_port = {a.port: b, b.port: a}
    _check_room(by_port, locs, world)
    poses = {p: (locs[p], c) for p, c in by_port.items()}
    refit.apply_type(tool, context, el, t, world, poses)


@ifc_undo
class IFCLIB_OT_inline_side(bpy.types.Operator):
    """Put the device (e.g. the VFL) at the other end of the product: toward the main duct
or toward the terminal (the other variant of the type, the flow direction stays)"""
    bl_idname = "ifclib.inline_side"
    bl_label = "Device to Other Side"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        tool, el, _ = inline_of(context)
        if el is None:
            return False
        from .ifclibgen import flow
        return flow.device_toward_main(el) is not None

    def execute(self, context):
        from .ifclibgen import flow
        from .terminals import put_device_side
        tool, el, _ = inline_of(context)
        now = flow.device_toward_main(el)
        try:
            done = put_device_side(tool, context, el, not now)
        except refit.RefitError as e:
            self.report({"ERROR"}, str(e))
            return {"CANCELLED"}
        if done is None:
            self.report({"ERROR"}, "No type with the device on the other side in the project or library")
            return {"CANCELLED"}
        flow.sync(el)
        obj = tool.Ifc.get_object(el)
        bpy.ops.object.select_all(action="DESELECT")
        obj.select_set(True)
        context.view_layer.objects.active = obj
        self.report({"INFO"}, "Device toward the " + ("terminal" if now else "main duct"))
        return {"FINISHED"}


@ifc_undo
class IFCLIB_OT_inline_edit(bpy.types.Operator):
    """Turn, reverse or move the selected in-line product; the duct on both sides follows"""
    bl_idname = "ifclib.inline_edit"
    bl_label = "Edit In-line Product"
    bl_options = {"REGISTER", "UNDO"}
    kind: bpy.props.EnumProperty(items=[("REVERSE", "Reverse", "Inlet and outlet swap ends (flow arrow the other way)"),
                                        ("TURN", "Turn 180°", "Turn about the duct axis (e.g. actuator to the other side)"),
                                        ("MOVE", "Move", "Move along the duct by the distance")])
    distance: bpy.props.FloatProperty(name="Distance", subtype="DISTANCE",
                                      description="Along the duct, towards the outlet side (negative: back)")

    @classmethod
    def poll(cls, context):
        return inline_of(context)[1] is not None

    def execute(self, context):
        tool, el, conns = inline_of(context)
        if el is None:
            return {"CANCELLED"}
        try:
            transform(tool, context, el, conns, self.kind, self.distance)
        except refit.RefitError as e:
            self.report({"ERROR"}, str(e))
            return {"CANCELLED"}
        obj = tool.Ifc.get_object(el)
        bpy.ops.object.select_all(action="DESELECT")
        obj.select_set(True)
        context.view_layer.objects.active = obj
        from .terminals import straight_warning
        import ifcopenshell.util.element
        warn = straight_warning(tool, el, ifcopenshell.util.element.get_type(el))
        self.report({"WARNING"} if warn else {"INFO"}, warn or f"{self.kind.title()}: done")
        return {"FINISHED"}


def flow_text(tool, el, conns):
    """Which way the type's Inlet → Outlet runs, in words."""
    d, named = flow_dir(tool, el, conns)
    if not named:
        return ""
    seg = conns[0].seg
    along = "with" if d.dot(seg.dir) > 0 else "against"
    return f"flow Inlet → Outlet: {along} the drawing direction of the duct"


def draw(lay, context):
    tool, el, conns = inline_of(context)
    if el is None:
        return
    import ifcopenshell.util.element
    t = ifcopenshell.util.element.get_type(el)
    box = lay.box()
    box.label(text=f"Selected: {t.Name if t else el.Name}", icon="MOD_PHYSICS")
    try:
        hint(box, flow_text(tool, el, conns))
    except Exception:
        pass
    from .terminals import min_straight, straight_runs
    need = min_straight(t) if t is not None else 0
    if need:
        for _, length, why in straight_runs(tool, el):
            if why != "free end":
                ok = length * 1000 >= need - 0.5
                hint(box, f"{'ok' if ok else 'TOO CLOSE'}: {length * 1000:.0f} mm to {why} (min {need:.0f})")
    row = box.row(align=True)
    row.operator("ifclib.inline_edit", text="Reverse", icon="ARROW_LEFTRIGHT").kind = "REVERSE"
    row.operator("ifclib.inline_edit", text="Turn 180°", icon="FILE_REFRESH").kind = "TURN"
    row = box.row(align=True)
    row.prop(context.scene, "ifclib_inline_move", text="Move")
    op = row.operator("ifclib.inline_edit", text="", icon="FORWARD")
    op.kind, op.distance = "MOVE", context.scene.ifclib_inline_move
    from .ifclibgen import flow
    side = flow.device_toward_main(el)
    if side is not None:
        row = box.row(align=True)
        row.label(text="Device toward " + ("the main duct" if side else "the terminal"))
        row.operator("ifclib.inline_side", text="Other Side", icon="ARROW_LEFTRIGHT")
    box.operator("ifclib.replace_fitting", text="Change Type…", icon="UV_SYNC_SELECT")


classes = [IFCLIB_OT_inline_side, IFCLIB_OT_inline_edit]


def register():
    bpy.types.Scene.ifclib_inline_move = bpy.props.FloatProperty(
        name="Move", subtype="DISTANCE", default=0.1,
        description="Distance along the duct (towards the outlet side; negative: back)")


def unregister():
    del bpy.types.Scene.ifclib_inline_move
