"""Selected Segment: the family and size of the active duct / pipe / tray segment, changed in place.

When a segment becomes active the panel shows its family, series and size (read from the
type's LibGen_Family, else recognised by class, shape and material). A change of any of
them gives the selected segments that type at once (Apply to Selected, one IFC transaction,
Ctrl+Z), or only on the Apply button when the add-on preferences say Apply: By Button.
"""

import bpy

from .ducts import _bonsai, draw_run, sync_choice

_filling = [0]
_last = [None]
_applying = [False]


def is_filling():
    return _filling[0] > 0


def push_filling():
    _filling[0] += 1
    return None


def pop_filling(_prev=None):
    _filling[0] = max(0, _filling[0] - 1)


def _active_segment(context):
    tool = _bonsai()
    obj = context.view_layer.objects.active if tool and context.view_layer else None
    el = tool.Ifc.get_entity(obj) if obj is not None else None
    if el is None or not el.is_a("IfcFlowSegment"):
        return tool, None, None
    import ifcopenshell.util.element
    return tool, el, ifcopenshell.util.element.get_type(el)


def load(context):
    """Fill the panel from the active segment's type."""
    from .families import PANEL_KIND, family_of_type
    tool, el, t = _active_segment(context)
    p = context.scene.ifclib_seg
    if t is None:
        return False
    got = family_of_type(tool, t)
    if got is None:
        return False
    fam, series, size = got
    push_filling()
    try:
        p.kind = PANEL_KIND[fam.kind]
        keep = p.family == fam.key and p.series in fam.series and (
            fam.shape != "round" or fam.size(p.series, size.nominal) is not None)
        p.family = fam.key
        if fam.shape != "tray" and series in fam.series and not keep:
            p.series = series  # the series picked on the panel stays while it holds the size
        p.material = fam.material
        if fam.kind == "duct":
            p.shape = "ROUND" if fam.shape == "round" else "RECT"
            if fam.shape == "round":
                p.d = size.d
            else:
                p.w, p.h = size.w, size.h
        elif fam.kind in ("pipe", "conduit"):
            p.pipe_d, p.pipe_wall = size.d, size.wall
        else:
            p.tray_w, p.tray_h = size.w, size.h
            if size.t:
                p.tray_t = size.t
        sync_choice(p, fam)
    finally:
        pop_filling()
    return True


def _sync(context):
    tool = _bonsai()
    if tool is None or context.scene is None or not hasattr(context.scene, "ifclib_seg"):
        return
    obj = context.view_layer.objects.active if context.view_layer else None
    key = (id(tool.Ifc.get()), obj.name if obj else "", _type_id(tool, obj))
    if key == _last[0]:
        return
    _last[0] = key
    load(context)


def _type_id(tool, obj):
    el = tool.Ifc.get_entity(obj) if obj is not None else None
    if el is None or not el.is_a("IfcFlowSegment"):
        return 0
    import ifcopenshell.util.element
    t = ifcopenshell.util.element.get_type(el)
    return t.id() if t is not None else 0


def _deferred():
    _sync(bpy.context)
    return None


@bpy.app.handlers.persistent
def _on_update(scene, depsgraph=None):
    if _applying[0] or _bonsai() is None:
        return
    if not bpy.app.timers.is_registered(_deferred):
        bpy.app.timers.register(_deferred, first_interval=0.05)


def reload(context):
    _last[0] = None
    _sync(context)


def immediate():
    from .props import apply_mode
    return apply_mode() == "IMMEDIATE"


def changed(props, context):
    """A value on a run panel changed. On the Selected Segment panel, in Immediately mode: apply."""
    if _applying[0] or is_filling():
        return
    try:
        if props.path_from_id() != "ifclib_seg":
            return
    except Exception:
        return
    if not immediate():
        return
    apply(context)


def apply(context):
    tool = _bonsai()
    if tool is None or not any(_is_segment(tool, o) for o in context.selected_objects):
        return
    sc = context.scene
    _applying[0] = True
    try:
        bpy.ops.ifclib.apply_section(source="SEGMENT", align=sc.ifclib_align, side=sc.ifclib_side,
                                     other_side=sc.ifclib_other_side)
    finally:
        _applying[0] = False
    reload(context)


def _is_segment(tool, o):
    el = tool.Ifc.get_entity(o)
    return el is not None and el.is_a("IfcFlowSegment")


class IFCLIB_OT_segment_apply(bpy.types.Operator):
    """Give the selected segments the family and size on the Selected Segment panel"""
    bl_idname = "ifclib.segment_apply"
    bl_label = "Apply"
    bl_options = {"REGISTER"}

    @classmethod
    def poll(cls, context):
        tool = _bonsai()
        return tool is not None and any(_is_segment(tool, o) for o in context.selected_objects)

    def execute(self, context):
        apply(context)
        return {"FINISHED"}


class IFCLIB_OT_segment_reload(bpy.types.Operator):
    """Read the active segment's family and size again (drop what was typed in)"""
    bl_idname = "ifclib.segment_reload"
    bl_label = "Reload"
    bl_options = {"REGISTER"}

    def execute(self, context):
        reload(context)
        return {"FINISHED"}


class IFCLIB_PT_selected_segment(bpy.types.Panel):
    bl_idname = "IFCLIB_PT_selected_segment"
    bl_label = "Selected Segment"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "IFC Lib"
    bl_parent_id = "IFCLIB_PT_main"

    @classmethod
    def poll(cls, context):
        tool, el, _ = _active_segment(context)
        return el is not None

    def draw(self, context):
        lay = self.layout
        tool, el, t = _active_segment(context)
        p = context.scene.ifclib_seg
        n = sum(1 for o in context.selected_objects if _is_segment(tool, o))
        row = lay.row()
        row.label(text=(t.Name if t is not None else el.Name) or el.is_a(), icon="MOD_LENGTH")
        row.operator("ifclib.segment_reload", text="", icon="FILE_REFRESH")
        if t is None:
            lay.label(text="No type: use Ducts, Pipes, Trays → Apply to Selected", icon="INFO")
            return
        draw_run(lay, p)
        if p.kind == "DUCT":
            r = lay.row(align=True)
            r.label(text="Align")
            r.prop(context.scene, "ifclib_align", expand=True)
            r = lay.row(align=True)
            r.label(text="Side")
            r.prop(context.scene, "ifclib_side", expand=True)
            if context.scene.ifclib_side == "EDGE":
                lay.prop(context.scene, "ifclib_other_side")
        if immediate():
            from .ducts import hint
            hint(lay, f"changes apply at once to {n} selected segment(s)" if n > 1 else "changes apply at once")
        else:
            lay.operator("ifclib.segment_apply", text=f"Apply to Selected ({n})", icon="MOD_REMESH")
        rep = context.scene.ifclib_report
        if len(rep):
            box = lay.box()
            box.label(text="Check:", icon="ERROR")
            for it in rep:
                r = box.row(align=True)
                r.label(text=it.text)
                if it.guid:
                    r.operator("ifclib.select_guid", text="", icon="RESTRICT_SELECT_OFF").guid = it.guid


classes = [IFCLIB_OT_segment_apply, IFCLIB_OT_segment_reload, IFCLIB_PT_selected_segment]


def register():
    from .ducts import IFCLIB_PG_duct
    bpy.types.Scene.ifclib_seg = bpy.props.PointerProperty(type=IFCLIB_PG_duct)
    if _on_update not in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.append(_on_update)


def unregister():
    if _on_update in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.remove(_on_update)
    del bpy.types.Scene.ifclib_seg
