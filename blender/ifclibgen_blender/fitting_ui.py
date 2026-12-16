"""Panel blocks and operators for fitting settings: Selected Fitting, Fitting Defaults,
Replace Fitting, Reset to Standard, Apply Defaults to Model, Restore Factory Defaults."""

import os

import bpy

from . import refit
from .ducts import _bonsai, hint
from .ifcundo import ifc_undo

GROUP_ITEMS = [("BendRect", "Bend Rect", ""), ("BendRound", "Bend Round", ""), ("Tee", "Tee", ""),
               ("Tap", "Tap", ""), ("Transition", "Transition", "")]
REF_ITEMS = [("Inner", "Inner", "Inner radius of the bend"), ("Centre", "Centre", "Centre-line radius"),
             ("Outer", "Outer", "Outer radius")]
DESCRIPTIONS = {
    "RadiusRef": "Which radius the values below give",
    "RadiusFactor": "Radius = this × the width that turns (when Radius is 0)",
    "Radius": "Fixed radius, mm (0 = by factor)",
    "Collar": "Straight end that goes into the duct, mm",
    "MainCollar": "Main: straight part each side of the branch opening, mm",
    "BranchCollar": "Branch: straight end past the main's side, mm",
    "MainLength": "Main length, mm (0 = shortest; never shorter than that)",
    "LengthFactor": "Length = this × the larger change of size (when Length is 0)",
    "MinLength": "Shortest transition, mm",
    "Length": "Fixed length, mm (0 = by factor)",
}
_loading = [False]


def _field(grp, key):
    return f"d_{grp.lower()}_{key.lower()}"


def _save_defaults(self, context):
    if _loading[0]:
        return
    tool = _bonsai()
    if tool is None:
        return
    from .ifclibgen import fitting_params as fp
    values = {}
    for grp, keys in fp.FACTORY.items():
        for key, factory in keys.items():
            v = getattr(self, _field(grp, key))
            if v != factory:
                values.setdefault(grp, {})[key] = v
    refit.set_defaults(tool, values)


def _defaults_props():
    from .ifclibgen import fitting_params as fp
    out = {"tab": bpy.props.EnumProperty(name="Kind", items=GROUP_ITEMS)}
    for grp, keys in fp.FACTORY.items():
        for key, v in keys.items():
            desc = DESCRIPTIONS.get(key, "")
            if key == "RadiusRef":
                out[_field(grp, key)] = bpy.props.EnumProperty(name="Radius", items=REF_ITEMS, default=v,
                                                               description=desc, update=_save_defaults)
            else:
                out[_field(grp, key)] = bpy.props.FloatProperty(name=key, default=v, min=0, description=desc,
                                                                update=_save_defaults)
    return out


def _fit_props():
    return {
        "radius_ref": bpy.props.EnumProperty(name="Radius", items=REF_ITEMS, default="Centre",
                                             update=lambda s, c: _ref_changed(s)),
        "radius": bpy.props.FloatProperty(name="R", min=0, description="Bend radius, mm (as chosen on the left)"),
        "collar": bpy.props.FloatProperty(name="Collar", min=0, description=DESCRIPTIONS["Collar"]),
        "main_collar": bpy.props.FloatProperty(name="Main Collar", min=0, description=DESCRIPTIONS["MainCollar"]),
        "branch_collar": bpy.props.FloatProperty(name="Branch Collar", min=0,
                                                 description=DESCRIPTIONS["BranchCollar"]),
        "main_length": bpy.props.FloatProperty(name="Main Length", min=0, description="Main length, mm"),
        "length": bpy.props.FloatProperty(name="Length", min=0, description="Transition length, mm"),
        "width": bpy.props.FloatProperty(options={"HIDDEN"}),  # bend: width that turns, mm
        "element_id": bpy.props.IntProperty(options={"HIDDEN"}),
        "kind": bpy.props.StringProperty(options={"HIDDEN"}),
        "error": bpy.props.StringProperty(options={"HIDDEN"}),
        "sections": bpy.props.StringProperty(options={"HIDDEN"}),
        "replace_variant": bpy.props.IntProperty(options={"HIDDEN"}),
    }


def _ref_changed(s):
    """Same bend, other radius: convert the number shown."""
    from .ifclibgen import fitting_params as fp
    if _loading[0] or not s.width:
        return
    prev = s.get("_ref_prev", "Centre")
    centre = fp.centre_radius(prev, s.radius, s.width)
    _loading[0] = True
    try:
        s.radius = round(fp.radius_as(s.radius_ref, centre, s.width), 1)
    finally:
        _loading[0] = False
    s["_ref_prev"] = s.radius_ref


class IFCLIB_PG_fitdefaults(bpy.types.PropertyGroup):
    __annotations__ = _defaults_props()


class IFCLIB_PG_fit(bpy.types.PropertyGroup):
    __annotations__ = _fit_props()


# --------------------------------------------------------------------------
# loading from IFC


def load_defaults(scene):
    tool = _bonsai()
    if tool is None:
        return
    from .ifclibgen import fitting_params as fp
    values = fp.merged(refit.get_defaults(tool.Ifc.get()))
    p = scene.ifclib_fitdefaults
    _loading[0] = True
    try:
        for grp, keys in values.items():
            for key, v in keys.items():
                setattr(p, _field(grp, key), v)
    finally:
        _loading[0] = False


def load_selected(scene, obj):
    """Fill the Selected Fitting fields from the active object (a standard or replaced duct fitting)."""
    from .ifclibgen import fitting_params as fp
    tool = _bonsai()
    s = scene.ifclib_fit
    _loading[0] = True
    try:
        s.element_id, s.kind, s.error, s.sections, s.width = 0, "", "", "", 0
        el = tool.Ifc.get_entity(obj) if tool and obj else None
        if el is None or not el.is_a("IfcDuctFitting"):
            return
        if refit.standard_kind(el) is None and not refit.is_manual(el):
            return
        i = refit.info(tool, el)
        s.element_id, s.kind, s.error, s.sections = el.id(), i.kind or "", i.error, i.sections
        v, sol = i.values, i.sol
        if not v or sol is None:
            return
        params = sol.pkg.types[0].params
        if i.grp in ("BendRect", "BendRound"):
            s.width = sol.width or 0
            s.radius_ref = v["RadiusRef"]
            s["_ref_prev"] = v["RadiusRef"]
            s.radius = round(fp.radius_as(v["RadiusRef"], params["Radius"], s.width), 1)
            s.collar = v["Collar"]
        elif i.grp == "Tee":
            s.main_collar, s.branch_collar, s.main_length = v["MainCollar"], v["BranchCollar"], params["MainLength"]
        elif i.grp == "Tap":
            s.collar = v["Collar"]
        elif i.grp == "Transition":
            s.length = params["Length"]
    finally:
        _loading[0] = False


_last = [None]


def _deferred():
    _last[0] = None
    _sync(bpy.context)
    return None


def _sync(context):
    tool = _bonsai()
    scene = context.scene
    if tool is None or scene is None:
        return
    obj = context.view_layer.objects.active if context.view_layer else None
    key = (id(tool.Ifc.get()), obj.name if obj else "")
    if key == _last[0]:
        return
    if _last[0] is None or _last[0][0] != key[0]:
        load_defaults(scene)
    _last[0] = key
    load_selected(scene, obj)


@bpy.app.handlers.persistent
def _on_update(scene, depsgraph=None):
    tool = _bonsai()
    if tool is None:
        return
    obj = bpy.context.view_layer.objects.active if bpy.context.view_layer else None
    key = (id(tool.Ifc.get()), obj.name if obj else "")
    if key != _last[0] and not bpy.app.timers.is_registered(_deferred):
        bpy.app.timers.register(_deferred, first_interval=0.05)


def reload(context):
    """After our own changes: read the active fitting and the defaults again."""
    _last[0] = None
    _sync(context)


# --------------------------------------------------------------------------
# operators


def _selected_fitting(context):
    tool = _bonsai()
    obj = context.active_object
    el = tool.Ifc.get_entity(obj) if tool and obj else None
    return tool, (el if el is not None and el.is_a("IfcDuctFitting") else None)


def _selected_replaceable(context):
    """(tool, element, in-line?) for Replace: a duct fitting or an in-line product (damper, VFL…)."""
    from . import inline_ui
    tool, iel, _ = inline_ui.inline_of(context)
    if iel is not None:
        return tool, iel, True
    tool, el = _selected_fitting(context)
    return tool, el, False


@ifc_undo
class IFCLIB_OT_fitting_apply(bpy.types.Operator):
    """Rebuild the selected fitting with the values on the panel: values that differ from the
project defaults are kept on the fitting as its own (they survive later changes of the route)"""
    bl_idname = "ifclib.fitting_apply"
    bl_label = "Apply"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        from .ifclibgen import fitting_params as fp
        tool, el = _selected_fitting(context)
        if el is None:
            return {"CANCELLED"}
        s = context.scene.ifclib_fit
        i = refit.info(tool, el)
        if i.default_sol is None:
            self.report({"ERROR"}, i.error or "cannot rebuild this fitting")
            return {"CANCELLED"}
        d = fp.effective(i.grp, refit.get_defaults(tool.Ifc.get()), {})
        dp = i.default_sol.pkg.types[0].params
        ov = {}
        if i.grp in ("BendRect", "BendRound"):
            w = i.default_sol.width
            if s.radius_ref != d["RadiusRef"] or abs(fp.centre_radius(s.radius_ref, s.radius, w) - dp["Radius"]) > 0.5:
                ov.update(RadiusRef=s.radius_ref, Radius=round(s.radius, 1))
            if abs(s.collar - d["Collar"]) > 0.05:
                ov["Collar"] = s.collar
        elif i.grp == "Tee":
            for key, val in (("MainCollar", s.main_collar), ("BranchCollar", s.branch_collar)):
                if abs(val - d[key]) > 0.05:
                    ov[key] = val
            if abs(s.main_length - dp["MainLength"]) > 0.5:
                ov["MainLength"] = s.main_length
        elif i.grp == "Tap":
            if abs(s.collar - d["Collar"]) > 0.05:
                ov["Collar"] = s.collar
        elif i.grp == "Transition":
            if abs(s.length - dp["Length"]) > 0.5:
                ov["Length"] = s.length
        try:
            name = refit.refit(tool, context, el, overrides=ov, kind=i.kind, keep_manual=False)
        except refit.RefitError as e:
            self.report({"ERROR"}, str(e))
            return {"CANCELLED"}
        refit.set_state(tool, el, overrides=ov, manual=False)
        _reselect(tool, context, el)
        self.report({"INFO"}, f"{name}" + (f" (own: {', '.join(ov)})" if ov else " (project defaults)"))
        return {"FINISHED"}


def _reselect(tool, context, el):
    obj = tool.Ifc.get_object(el)
    if obj is not None:
        bpy.ops.object.select_all(action="DESELECT")
        obj.select_set(True)
        context.view_layer.objects.active = obj
    reload(context)


@ifc_undo
class IFCLIB_OT_fitting_reset(bpy.types.Operator):
    """Put a standard fitting back in place of the selected ones: built from the sections of the joined
segments with the project defaults; own values and the hand-chosen mark are dropped"""
    bl_idname = "ifclib.fitting_reset"
    bl_label = "Reset to Standard"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        tool = _bonsai()
        if tool is None:
            return {"CANCELLED"}
        els = [tool.Ifc.get_entity(o) for o in context.selected_objects]
        els = [e for e in els if e is not None and e.is_a("IfcDuctFitting")]
        done, failed = 0, []
        for el in els:
            kind = None if refit.is_manual(el) else refit.standard_kind(el)
            try:
                refit.refit(tool, context, el, overrides={}, kind=kind, keep_manual=False)
                refit.set_state(tool, el, overrides={}, manual=False)
                done += 1
            except refit.RefitError as e:
                failed.append(f"{el.Name or el.id()}: {e}")
        if els:
            _reselect(tool, context, els[0])
        if failed:
            self.report({"WARNING"}, f"{done} reset; " + "; ".join(failed))
        else:
            self.report({"INFO"}, f"{done} fitting(s) reset to standard")
        return {"FINISHED"} if done else {"CANCELLED"}


@ifc_undo
class IFCLIB_OT_fitting_defaults_to_model(bpy.types.Operator):
    """Rebuild every standard duct fitting of the project with the current defaults: values set by
hand on a fitting stay, fittings chosen by hand (Replace Fitting) are left alone"""
    bl_idname = "ifclib.fitting_defaults_to_model"
    bl_label = "Apply Defaults to Model"
    bl_options = {"REGISTER", "UNDO"}

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(self, event)

    def execute(self, context):
        tool = _bonsai()
        if tool is None:
            return {"CANCELLED"}
        done, kept, failed = 0, 0, []
        for el in list(tool.Ifc.get().by_type("IfcDuctFitting")):
            if refit.is_manual(el):
                kept += 1
                continue
            if refit.standard_kind(el) is None:
                continue
            try:
                refit.refit(tool, context, el)
                done += 1
            except refit.RefitError as e:
                failed.append((el, str(e)))
        from . import resection
        resection.set_report(context, [(el, "not rebuilt: " + msg) for el, msg in failed])
        reload(context)
        msg = f"{done} fitting(s) rebuilt, {kept} chosen by hand left"
        if failed:
            msg += f", {len(failed)} could not be rebuilt (see the list)"
        self.report({"WARNING" if failed else "INFO"}, msg)
        return {"FINISHED"}


@ifc_undo
class IFCLIB_OT_fitting_defaults_factory(bpy.types.Operator):
    """Put the project's fitting defaults back to the add-on's standard values
(the model does not change until Apply Defaults to Model)"""
    bl_idname = "ifclib.fitting_defaults_factory"
    bl_label = "Restore Factory Defaults"
    bl_options = {"REGISTER", "UNDO"}

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(self, event)

    def execute(self, context):
        tool = _bonsai()
        if tool is None:
            return {"CANCELLED"}
        refit.set_defaults(tool, {})
        load_defaults(context.scene)
        reload(context)
        self.report({"INFO"}, "Fitting defaults: factory values")
        return {"FINISHED"}


class IFCLIB_OT_fitting_reload(bpy.types.Operator):
    """Read the selected fitting and the project's fitting defaults again"""
    bl_idname = "ifclib.fitting_reload"
    bl_label = "Reload"

    def execute(self, context):
        reload(context)
        return {"FINISHED"}


# --------------------------------------------------------------------------
# replace


_replace_items = []


def _replace_types(self, context):
    """Types of the project and the library with matching ports: duct fittings for a fitting,
    the same IFC class for an in-line product (another size or variant)."""
    from .terminals import library_file, library_types, type_ports
    tool, el, inline = _selected_replaceable(context)
    out = []
    if el is not None:
        conns, other = refit.connections(tool, el)
        secs = [c.seg.section for c in conns]

        def matches(t, unit):
            ports = type_ports(t, unit)
            if len(ports) != len(secs) or other:
                return False
            left = list(secs)
            for _, _, s in ports:
                k = next((i for i, x in enumerate(left) if refit._fits(s, x)), None)
                if k is None:
                    return False
                left.pop(k)
            return True

        import ifcopenshell.util.element
        import ifcopenshell.util.unit
        cur = ifcopenshell.util.element.get_type(el)
        cls = cur.is_a() if inline and cur is not None else "IfcDuctFittingType"
        unit = ifcopenshell.util.unit.calculate_unit_scale(tool.Ifc.get())
        seen = set()
        for t in tool.Ifc.get().by_type(cls):
            if t != cur and matches(t, unit):
                out.append((f"P|{t.id()}", t.Name or f"#{t.id()}", "In the project"))
                seen.add(t.GlobalId)
        for path, gid, name, _c, pre, et in library_types((cls,)):
            if gid in seen or (cur is not None and gid == cur.GlobalId):
                continue
            t = library_file(path).by_guid(gid)
            if matches(t, 0.001):
                out.append((f"L|{os.path.basename(path)}|{gid}", name, f"Library: {os.path.basename(path)}"))
    _replace_items[:] = out or [("NONE", "No type with these ports", "")]
    return _replace_items


@ifc_undo
class IFCLIB_OT_replace_fitting(bpy.types.Operator):
    """Put another fitting type (from the project or the library folder) in place of the selected
fitting: it docks by its ports onto the joined segments, which are trimmed or extended.
It is marked as chosen by hand: section changes and Apply Defaults leave it alone"""
    bl_idname = "ifclib.replace_fitting"
    bl_label = "Replace Fitting"
    bl_options = {"REGISTER", "UNDO"}
    bl_property = "choice"

    choice: bpy.props.EnumProperty(name="Type", items=_replace_types)
    variant: bpy.props.IntProperty(name="Variant", min=0, description="Another way the ports can meet the segments")

    @classmethod
    def poll(cls, context):
        return _selected_replaceable(context)[1] is not None

    def invoke(self, context, event):
        context.window_manager.invoke_search_popup(self)
        return {"RUNNING_MODAL"}

    def draw(self, context):
        self.layout.prop(self, "choice")
        self.layout.prop(self, "variant")

    def execute(self, context):
        from .terminals import ensure_library_type
        from .props import library_dir
        tool, el, inline = _selected_replaceable(context)
        if el is None or self.choice in ("", "NONE"):
            self.report({"ERROR"}, "Select a duct fitting or an in-line product and a type with matching ports")
            return {"CANCELLED"}
        parts = self.choice.split("|")
        try:
            if parts[0] == "P":
                t = tool.Ifc.get().by_id(int(parts[1]))
            else:
                t = ensure_library_type(tool, os.path.join(library_dir(), parts[1]), parts[2])
            n = refit.replace(tool, context, el, t, self.variant, like_current=inline)
        except refit.RefitError as e:
            self.report({"ERROR"}, str(e))
            return {"CANCELLED"}
        _reselect(tool, context, el)
        self.report({"INFO"}, f"{t.Name}" + (f": way {self.variant % n + 1} of {n} (F9: Variant)" if n > 1 else ""))
        return {"FINISHED"}


# --------------------------------------------------------------------------
# drawing


def draw_selected(lay, context):
    from .ifclibgen import fitting_params as fp
    tool, el = _selected_fitting(context)
    s = context.scene.ifclib_fit
    if el is None:
        return
    if s.element_id != el.id():
        box = lay.box()
        box.label(text="Selected fitting", icon="MOD_SIMPLEDEFORM")
        box.operator("ifclib.fitting_reload", text="Read", icon="FILE_REFRESH")
        box.operator("ifclib.replace_fitting", icon="UV_SYNC_SELECT")
        return
    box = lay.box()
    manual = refit.is_manual(el)
    t = el.IsTypedBy[0].RelatingType.Name if el.IsTypedBy else el.Name
    box.label(text=t or "Fitting", icon="HAND" if manual else "MOD_SIMPLEDEFORM")
    hint(box, f"{s.kind.title()}  {s.sections}" + ("  · chosen by hand" if manual else ""))
    if s.error:
        hint(box, s.error)
    ov = refit.get_overrides(el)
    grp = fp.group(s.kind, None) if s.kind != "BEND" else ("BendRound" if "Ø" in s.sections else "BendRect")

    def row(prop, keys, text=None):
        r = box.row(align=True)
        r.prop(s, prop, text=text) if text is not None else r.prop(s, prop)
        own = any(k in ov for k in keys)
        r.label(text="", icon="DECORATE_OVERRIDE" if own else "DECORATE_LINKED")

    if not manual:
        if grp in ("BendRect", "BendRound"):
            r = box.row(align=True)
            r.prop(s, "radius_ref", text="")
            r.prop(s, "radius")
            r.label(text="", icon="DECORATE_OVERRIDE" if "Radius" in ov else "DECORATE_LINKED")
            row("collar", ["Collar"])
        elif grp == "Tee":
            row("main_collar", ["MainCollar"])
            row("branch_collar", ["BranchCollar"])
            row("main_length", ["MainLength"])
        elif grp == "Tap":
            row("collar", ["Collar"])
        elif grp == "Transition":
            row("length", ["Length"])
        if grp:
            box.operator("ifclib.fitting_apply", icon="CHECKMARK")
    r = box.row(align=True)
    r.operator("ifclib.fitting_reset", icon="LOOP_BACK")
    r.operator("ifclib.replace_fitting", text="Replace…", icon="UV_SYNC_SELECT")
    hint(box, "linked: project default · override: own value")


def draw_defaults(lay, context):
    from .ifclibgen import fitting_params as fp
    p = context.scene.ifclib_fitdefaults
    box = lay.box()
    box.label(text="Fitting Defaults (this project)", icon="PREFERENCES")
    box.row().prop(p, "tab", expand=True)
    grp = p.tab
    for key in fp.FACTORY[grp]:
        r = box.row(align=True)
        r.prop(p, _field(grp, key))
        if getattr(p, _field(grp, key)) != fp.FACTORY[grp][key]:
            r.label(text="", icon="DECORATE_OVERRIDE")
    col = box.column(align=True)
    col.operator("ifclib.fitting_defaults_to_model", icon="FILE_REFRESH")
    col.operator("ifclib.fitting_defaults_factory", icon="LOOP_BACK")


classes = [IFCLIB_PG_fitdefaults, IFCLIB_PG_fit, IFCLIB_OT_fitting_apply, IFCLIB_OT_fitting_reset,
           IFCLIB_OT_fitting_defaults_to_model, IFCLIB_OT_fitting_defaults_factory, IFCLIB_OT_fitting_reload,
           IFCLIB_OT_replace_fitting]


def register():
    bpy.types.Scene.ifclib_fitdefaults = bpy.props.PointerProperty(type=IFCLIB_PG_fitdefaults)
    bpy.types.Scene.ifclib_fit = bpy.props.PointerProperty(type=IFCLIB_PG_fit)
    if _on_update not in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.append(_on_update)


def unregister():
    if _on_update in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.remove(_on_update)
    del bpy.types.Scene.ifclib_fit
    del bpy.types.Scene.ifclib_fitdefaults
