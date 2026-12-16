"""Flow direction: set it once per network, turn it round, check it, show arrows.

The data is IFC only (port FlowDirection, the start kept on the system), the logic is
in the core (ifclibgen.flow), so FreeCAD can do the same later. Here: operators, the
panel, and the 3D arrows drawn over the viewport (an overlay, nothing in the model).
Plan arrows are a separate, explicit step: line annotations (IfcAnnotation) in the drawing's
group, each tied to its segment, so they print on Bonsai's plans and follow the flow."""

import bpy
import numpy as np
from mathutils import Vector

from .ducts import _bonsai, _scale, hint


def _flow():
    from .ifclibgen import flow
    return flow


def run_api(tool):
    return lambda cmd, **kw: tool.Ifc.run(cmd, **kw)


def changed():
    """Arrows and the panel must be worked out again."""
    _cache["key"] = None
    wm = getattr(bpy.context, "window_manager", None)
    for win in (wm.windows if wm else []):
        for area in (win.screen.areas if win.screen else []):
            if area.type == "VIEW_3D":
                area.tag_redraw()


def active_element(context):
    tool = _bonsai()
    obj = context.active_object
    return tool, (tool.Ifc.get_entity(obj) if tool and obj else None)


def _systems_of(tool, elements):
    from .ifclibgen import systems
    out = {}
    for e in elements:
        for s in systems.element_systems(e):
            out[s.id()] = s
    return list(out.values())


def _scope(tool, context, everything):
    """Systems to work on: the active element's, or every system of the file."""
    from .ifclibgen import systems
    if everything:
        return systems.systems(tool.Ifc.get())
    _, el = active_element(context)
    return systems.element_systems(el) if el is not None else []


def _forget_object(tool):
    """on_remove for the core: the annotation's Blender object goes first."""
    def go(annotation):
        obj = tool.Ifc.get_object(annotation)
        if obj is not None:
            tool.Ifc.unlink(element=annotation)
            bpy.data.objects.remove(obj)
    return go


def active_drawing(context):
    """The drawing open in the viewport (Bonsai's camera), or None."""
    tool = _bonsai()
    cam = context.scene.camera
    el = tool.Ifc.get_entity(cam) if tool and cam else None
    return el if el is not None and el.is_a("IfcAnnotation") and el.ObjectType == "DRAWING" else None


def _reimport(tool, context):
    """Blender objects for arrow annotations of the open drawing (Bonsai shows them)."""
    d = active_drawing(context)
    if d is None:
        return
    group = _flow().drawing_group(d)
    if group is not None:
        tool.Drawing.import_annotations_in_group(group)


def after_change(tool, elements):
    """Plan arrows already made for these segments follow their new flow."""
    fl = _flow()
    segs = [e for e in elements if e.is_a("IfcFlowSegment")]
    if not segs or not fl.arrow_annotations(tool.Ifc.get()):
        return
    forget = _forget_object(tool)
    by = fl.arrow_annotations(tool.Ifc.get())
    for s in segs:
        for a in by.get(s.GlobalId, []):
            forget(a)  # its shape changes: Bonsai makes the object again
    fl.update_arrows(tool.Ifc.get(), segs, run_api(tool))
    _reimport(tool, bpy.context)


def adopt(tool, elements):
    """New elements (fittings, products, split halves) take the flow of the network:
    from the start kept on their system, else from their neighbours."""
    import ifcopenshell.util.system
    fl = _flow()
    ifc = tool.Ifc.get()
    elements = [e for e in elements if e is not None]
    done = set()
    for s in _systems_of(tool, elements):
        if fl.refresh(ifc, s) is not None:
            done.update(e.id() for e in ifcopenshell.util.system.get_system_elements(s))
    rest = [e for e in elements if e.id() not in done]
    for _ in range(len(rest) + 1):
        if not any(fl.sync(e) for e in rest):
            break
    after_change(tool, elements)
    changed()


class IfcOp:
    """Run through Bonsai's IFC transaction so Ctrl+Z undoes the IFC changes too."""

    transaction_key = ""
    transaction_data = None

    def execute(self, context):
        try:
            from bonsai.bim.ifc import IfcStore
        except ImportError:
            return self.run(context)
        self._result = {"FINISHED"}
        IfcStore.execute_ifc_operator(self, context)
        changed()
        return self._result

    def _execute(self, context):
        self._result = self.run(context) or {"FINISHED"}
        return self._result


def _poll_active(context):
    tool, el = active_element(context)
    return el is not None and el.is_a("IfcDistributionElement")


class IFCLIB_OT_flow_set(IfcOp, bpy.types.Operator):
    """Set the flow of the whole network joined to the active element. From Here: the air
goes away from it (supply: the unit, or the open end where the network is fed).
To Here: the air comes to it (exhaust: the unit, or the open end to a shaft).
Pick the end segment, a terminal or the unit"""
    bl_idname = "ifclib.flow_set"
    bl_label = "Set Flow"
    bl_options = {"REGISTER", "UNDO"}
    mode: bpy.props.EnumProperty(items=[("FROM", "From Here", "The air goes away from the active element"),
                                        ("TO", "To Here", "The air comes to the active element"),
                                        ("PORTS", "By Ports", "Directions from the product's own inlets and outlets")])

    @classmethod
    def poll(cls, context):
        return _poll_active(context)

    @classmethod
    def description(cls, context, props):
        return {"FROM": "The air goes away from the active element through the whole network joined to it "
                        "(supply: pick the unit or the open end where the network is fed)",
                "TO": "The air comes to the active element from the whole network joined to it "
                      "(exhaust: pick the unit or the open end that goes to a shaft or central exhaust)",
                "PORTS": "Directions from this product's inlets and outlets, "
                         "for every network joined to it"}[props.mode]

    def run(self, context):
        tool, el = active_element(context)
        fl = _flow()
        try:
            ports = fl.orient(tool.Ifc.get(), el, self.mode, run_api=run_api(tool))
        except ValueError as e:
            self.report({"ERROR"}, str(e))
            return {"CANCELLED"}
        els = {fl.port_element(p) for p in ports}
        after_change(tool, [e for e in els if e is not None])
        issues = report_issues(context, fl.check(_network(el)))
        self.report({"WARNING"} if issues else {"INFO"},
                    f"Flow set: {len(els)} element(s) changed" + (f", {issues} problem(s), see Check" if issues else ""))
        return {"FINISHED"}


def _network(el):
    """Elements joined to el through ports, in its system."""
    from .ifclibgen import systems
    own = systems.element_systems(el)
    if len(own) == 1:
        add, have = systems.network(el, own[0])
        return add + have
    seen, todo = {el.id(): el}, [el]
    while todo:
        e = todo.pop()
        for n in systems.neighbours(e):
            if n.id() not in seen:
                seen[n.id()] = n
                todo.append(n)
    return list(seen.values())


class IFCLIB_OT_flow_auto(IfcOp, bpy.types.Operator):
    """Set the flow of each system by its kind: supply goes away from its only open end or unit,
exhaust comes to it. The start you picked by hand before is used again"""
    bl_idname = "ifclib.flow_auto"
    bl_label = "Set Flow by System"
    bl_options = {"REGISTER", "UNDO"}
    everything: bpy.props.BoolProperty(name="All Systems", default=False)

    @classmethod
    def poll(cls, context):
        return _bonsai() is not None

    def run(self, context):
        tool = _bonsai()
        fl = _flow()
        ifc = tool.Ifc.get()
        ok, failed = [], []
        for s in _scope(tool, context, self.everything):
            st = fl.stored_start(ifc, s)
            try:
                el, port, mode = st if st else fl.auto_start(ifc, s)
                ports = fl.orient(ifc, el, mode, port=port, system=s, run_api=run_api(tool))
            except ValueError as e:
                failed.append(str(e))
                continue
            after_change(tool, [e for e in {fl.port_element(p) for p in ports} if e is not None])
            ok.append(s.Name or "?")
        if not ok and not failed:
            self.report({"ERROR"}, "No system: select an element of a system, or use All Systems")
            return {"CANCELLED"}
        msg = (f"Flow set: {', '.join(ok)}" if ok else "") + ("; " if ok and failed else "") + "; ".join(failed)
        self.report({"WARNING"} if failed else {"INFO"}, msg)
        return {"FINISHED"}


class IFCLIB_OT_flow_reverse(IfcOp, bpy.types.Operator):
    """Turn the flow of the selected elements round (fittings between two of them go too).
For a whole network use Set Flow from the other end"""
    bl_idname = "ifclib.flow_reverse"
    bl_label = "Reverse Selected"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return _bonsai() is not None and context.selected_objects

    def run(self, context):
        tool = _bonsai()
        fl = _flow()
        els = [e for e in (tool.Ifc.get_entity(o) for o in context.selected_objects) if e is not None]
        ports = fl.reverse(els)
        if not ports:
            self.report({"WARNING"}, "No flow set on the selection: Set Flow first")
            return {"CANCELLED"}
        touched = [e for e in {fl.port_element(p) for p in ports} if e is not None]
        after_change(tool, touched)
        self.report({"INFO"}, f"Reversed: {len(touched)} element(s)")
        return {"FINISHED"}


class IFCLIB_OT_flow_reverse_branch(IfcOp, bpy.types.Operator):
    """Turn round the flow of the branch from the active element downstream, with the port
where it joins the rest (e.g. a branch that is fed from its far end)"""
    bl_idname = "ifclib.flow_reverse_branch"
    bl_label = "Reverse Branch"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return _poll_active(context)

    def run(self, context):
        tool, el = active_element(context)
        fl = _flow()
        branch, ports = fl.reverse_branch(el)
        if not ports:
            self.report({"WARNING"}, "No flow set here: Set Flow first")
            return {"CANCELLED"}
        touched = [e for e in {fl.port_element(p) for p in ports} if e is not None]
        after_change(tool, touched)
        for e in branch:
            o = tool.Ifc.get_object(e)
            if o:
                o.select_set(True)
        self.report({"INFO"}, f"Branch reversed: {len(branch)} element(s)")
        return {"FINISHED"}


def report_issues(context, issues):
    lst = context.scene.ifclib_flow_issues
    lst.clear()
    for i in issues:
        it = lst.add()
        it.guid = getattr(i.element, "GlobalId", "") or ""
        it.text = i.text
        it.kind = i.kind
    return len(issues)


class IFCLIB_OT_flow_check(bpy.types.Operator):
    """List what is wrong with the flow: air meeting head-on, elements without a direction,
products sitting backwards, fittings where air only leaves or only enters"""
    bl_idname = "ifclib.flow_check"
    bl_label = "Check Flow"
    everything: bpy.props.BoolProperty(name="All Systems", default=False)

    @classmethod
    def poll(cls, context):
        return _bonsai() is not None

    def execute(self, context):
        import ifcopenshell.util.system
        tool = _bonsai()
        fl = _flow()
        els = {}
        for s in _scope(tool, context, self.everything):
            for e in ifcopenshell.util.system.get_system_elements(s):
                els[e.id()] = e
        if not els:
            _, el = active_element(context)
            if el is None:
                self.report({"ERROR"}, "Select an element of a network, or use All Systems")
                return {"CANCELLED"}
            els = {e.id(): e for e in _network(el)}
        n = report_issues(context, fl.check(list(els.values())))
        changed()
        self.report({"WARNING"} if n else {"INFO"}, f"{n} problem(s)" if n else "Flow: no problems")
        return {"FINISHED"}


class IFCLIB_OT_flow_fix_products(IfcOp, bpy.types.Operator):
    """Turn every product that sits backwards to the flow (flow regulators, dampers…) the right
way round; the duct on both sides follows"""
    bl_idname = "ifclib.flow_fix_products"
    bl_label = "Fix Products"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return any(i.kind == "backwards" for i in context.scene.ifclib_flow_issues)

    def run(self, context):
        from . import inline_ui, refit
        from .terminals import straight_warning
        import ifcopenshell.util.element
        tool = _bonsai()
        fl = _flow()
        ifc = tool.Ifc.get()
        fixed, failed, warns = [], [], []
        for it in [i for i in context.scene.ifclib_flow_issues if i.kind == "backwards"]:
            try:
                el = ifc.by_guid(it.guid)
            except RuntimeError:
                continue
            obj = tool.Ifc.get_object(el)
            bpy.ops.object.select_all(action="DESELECT")
            obj.select_set(True)
            context.view_layer.objects.active = obj
            _, el2, conns = inline_ui.inline_of(context)
            if el2 is None:
                failed.append(f"{el.Name}: not in a straight duct, turn it by hand")
                continue
            was_main = fl.device_toward_main(el)
            try:
                inline_ui.transform(tool, context, el, conns, "REVERSE")
            except refit.RefitError as e:
                failed.append(f"{el.Name}: {e}")
                continue
            fl.sync(el)
            if was_main is not None:
                # turning it round moves the device (VFL) to the other end: keep it where it was
                from .terminals import put_device_side
                try:
                    put_device_side(tool, context, el, was_main)
                    fl.sync(el)
                except refit.RefitError as e:
                    warns.append(f"{el.Name}: device side not kept ({e})")
            fixed.append(el)
            w = straight_warning(tool, el, ifcopenshell.util.element.get_type(el))
            if w:
                warns.append(f"{el.Name}: {w}")
        els = {e.id(): e for e in fixed}
        for e in fixed:
            for n in _network(e):
                els[n.id()] = n
        report_issues(context, fl.check(list(els.values())) if els else [])
        msg = f"{len(fixed)} product(s) turned round"
        if failed or warns:
            msg += ". " + "; ".join(failed + warns)
        self.report({"WARNING"} if failed or warns else {"INFO"}, msg)
        return {"FINISHED"}


class IFCLIB_OT_flow_plan_arrows(IfcOp, bpy.types.Operator):
    """Flow arrows on the open plan drawing: one per horizontal duct segment in view, as
drawing annotations (lines). Made again from the flow on each click; later flow changes
move them by themselves"""
    bl_idname = "ifclib.flow_plan_arrows"
    bl_label = "Plan Arrows"
    bl_options = {"REGISTER", "UNDO"}
    action: bpy.props.EnumProperty(items=[("ADD", "Add / Update", ""), ("REMOVE", "Remove", "")])

    @classmethod
    def description(cls, context, props):
        if props.action == "REMOVE":
            return "Remove the flow arrows from the open drawing"
        return cls.__doc__

    @classmethod
    def poll(cls, context):
        if active_drawing(context) is None:
            cls.poll_message_set("Open a plan drawing first (Drawings and Documents)")
            return False
        return True

    def run(self, context):
        tool = _bonsai()
        fl = _flow()
        ifc = tool.Ifc.get()
        d = active_drawing(context)
        if self.action == "REMOVE":
            n = fl.remove_drawing_arrows(ifc, d, run_api(tool), _forget_object(tool))
            self.report({"INFO"}, f"{n} arrow(s) removed")
            return {"FINISHED"}
        try:
            segs = [e for e in tool.Drawing.get_drawing_elements(d) if e.is_a("IfcFlowSegment")]
        except Exception:
            segs = list(ifc.by_type("IfcFlowSegment"))
        try:
            made, removed = fl.add_drawing_arrows(ifc, d, segs, run_api(tool), _forget_object(tool))
        except ValueError as e:
            self.report({"ERROR"}, str(e))
            return {"CANCELLED"}
        _reimport(tool, context)
        skipped = len(segs) - len(made)
        self.report({"INFO"}, f"{len(made)} flow arrow(s) on {d.Name}"
                    + (f"; {skipped} segment(s) without (vertical, short or no flow)" if skipped else ""))
        return {"FINISHED"}


# --------------------------------------------------------------------------
# 3D arrows (viewport overlay)

_cache = {"key": None, "lines": [], "bad": [], "handle": None}


def _segment_arrows(tool, fl, ifc, unit, scope_ids, bad_ids):
    from .ducts import profile_section
    lines, bad = [], []
    for el in ifc.by_type("IfcFlowSegment"):
        if scope_ids is not None and el.id() not in scope_ids:
            continue
        obj = tool.Ifc.get_object(el)
        if obj is None or not obj.visible_get():
            continue
        ax = fl.flow_axis(el)
        if ax is None:
            continue
        try:
            start, end = tool.Model.get_flow_segment_axis(obj)
        except Exception:
            continue
        inlet = Vector(np.asarray(ax[0]) * unit)
        if (inlet - end).length < (inlet - start).length:
            start, end = end, start
        size = 0.2
        try:
            prof = tool.Model.get_flow_segment_profile(el)
            sec = profile_section(prof, unit) if prof else None
            size = max(sec.width, sec.height) / 1000 if sec else size
        except Exception:
            pass
        d = (end - start)
        n = d.length
        if n < 1e-6:
            continue
        d.normalize()
        up = Vector((0, 0, 1)) if abs(d.z) < 0.7 else obj.matrix_world.to_3x3().col[0].normalized()
        lift = up * (size / 2 + 0.02)
        count = max(1, int(n // 3.0))
        for k in range(count):
            m0 = start + d * (n * (k + 0.5) / count)
            length = min(max(2.0 * size, 0.25), 0.6, 0.6 * n / count)
            pts = fl.arrow_points(np.array(m0 - d), np.array(m0 + d), size, up=tuple(up), length=length)
            if pts is None:
                continue
            shaft, head = pts
            seg = [Vector(p) + lift for p in shaft] + [Vector(head[0]) + lift, Vector(head[1]) + lift,
                                                        Vector(head[1]) + lift, Vector(head[2]) + lift]
            (bad if el.id() in bad_ids else lines).extend(seg)
    return lines, bad


def _compute(context):
    tool = _bonsai()
    if tool is None:
        return [], []
    fl = _flow()
    ifc = tool.Ifc.get()
    scope_ids = None
    if context.scene.ifclib_flow_scope == "SYSTEM":
        import ifcopenshell.util.system
        scope_ids = set()
        for s in _scope(tool, context, False):
            scope_ids.update(e.id() for e in ifcopenshell.util.system.get_system_elements(s))
    bad_ids = set()
    for i in context.scene.ifclib_flow_issues:
        try:
            bad_ids.add(ifc.by_guid(i.guid).id())
        except RuntimeError:
            pass
    return _segment_arrows(tool, fl, ifc, _scale(ifc), scope_ids, bad_ids)


def _draw():
    context = bpy.context
    scene = context.scene
    if not getattr(scene, "ifclib_flow_show", False):
        return
    tool = _bonsai()
    if tool is None:
        return
    key = (id(tool.Ifc.get()), scene.ifclib_flow_scope,
           context.active_object.name if context.active_object and scene.ifclib_flow_scope == "SYSTEM" else "")
    if _cache["key"] != key:
        _cache["lines"], _cache["bad"] = _compute(context)
        _cache["key"] = key
    import gpu
    from gpu_extras.batch import batch_for_shader
    shader = gpu.shader.from_builtin("POLYLINE_UNIFORM_COLOR")
    region = context.region
    gpu.state.blend_set("ALPHA")
    gpu.state.depth_test_set("LESS_EQUAL")
    shader.uniform_float("viewportSize", (region.width, region.height))
    shader.uniform_float("lineWidth", 2.5)
    for pts, colour in ((_cache["lines"], (0.05, 0.1, 0.35, 1.0)), (_cache["bad"], (0.9, 0.1, 0.1, 1.0))):
        if pts:
            batch = batch_for_shader(shader, "LINES", {"pos": pts})
            shader.uniform_float("color", colour)
            batch.draw(shader)
    gpu.state.depth_test_set("NONE")
    gpu.state.blend_set("NONE")


def _show_update(self, context):
    if self.ifclib_flow_show and _cache["handle"] is None:
        _cache["handle"] = bpy.types.SpaceView3D.draw_handler_add(_draw, (), "WINDOW", "POST_VIEW")
    elif not self.ifclib_flow_show and _cache["handle"] is not None:
        bpy.types.SpaceView3D.draw_handler_remove(_cache["handle"], "WINDOW")
        _cache["handle"] = None
    changed()


@bpy.app.handlers.persistent
def _on_depsgraph(scene, depsgraph):
    if _cache["handle"] is not None and depsgraph.id_type_updated("OBJECT"):
        _cache["key"] = None


# --------------------------------------------------------------------------
# panel


def flow_words(el):
    """The active element's flow, in words."""
    fl = _flow()
    ports = fl.ports(el)
    if not ports:
        return "no ports"
    if not all(fl.defined(p.FlowDirection) for p in ports):
        return "Flow: not set"
    if el.is_a("IfcFlowSegment") and len(ports) == 2:
        ax = fl.flow_axis(el)
        if ax is not None:
            import ifcopenshell.util.placement  # noqa: F401
            from .ifclibgen.update import world_matrix
            m = world_matrix(el.ObjectPlacement)
            along = (ax[1] - ax[0]).dot(m[:3, 2]) > 0
            return "Flow: " + ("along" if along else "against") + " the drawing direction"
    r = fl.roles(el)
    if r:
        ok = all(p.FlowDirection == d for p, d in r.items())
        return "Flow: inlet → outlet, right way" if ok else "Flow: BACKWARDS (Reverse or Fix Products)"
    ins = sum(p.FlowDirection == fl.SINK for p in ports)
    return f"Flow: {ins} in, {len(ports) - ins} out"


_directed_cache = {}


def _directed(el):
    """Has the element's type inlets/outlets? (kept per element and type: the panel redraws often)"""
    import ifcopenshell.util.element
    t = ifcopenshell.util.element.get_type(el)
    key = (el.id(), t.id() if t is not None else 0, len(el.file.by_type("IfcDistributionPort")))
    if key not in _directed_cache:
        if len(_directed_cache) > 500:
            _directed_cache.clear()
        try:
            _directed_cache[key] = _flow().is_directed(el)
        except Exception:
            _directed_cache[key] = False
    return _directed_cache[key]


class IFCLIB_PT_flow(bpy.types.Panel):
    bl_label = "Flow Direction"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "IFC Lib"
    bl_parent_id = "IFCLIB_PT_main"
    bl_options = {"DEFAULT_CLOSED"}

    def draw(self, context):
        lay = self.layout
        tool, el = active_element(context)
        if tool is None:
            lay.label(text="Open an IFC project in Bonsai", icon="INFO")
            return
        sc = context.scene
        row = lay.row(align=True)
        row.prop(sc, "ifclib_flow_show", text="Show Arrows", toggle=True, icon="FORWARD")
        sub = row.row(align=True)
        sub.active = sc.ifclib_flow_show
        sub.prop(sc, "ifclib_flow_scope", text="")
        if el is not None and el.is_a("IfcDistributionElement"):
            try:
                lay.label(text=flow_words(el), icon="TRACKING")
            except Exception:
                pass
        col = lay.column(align=True)
        row = col.row(align=True)
        if el is not None and _directed(el):
            row.operator("ifclib.flow_set", text="Set Flow by Ports", icon="PLUGIN").mode = "PORTS"
        else:
            row.operator("ifclib.flow_set", text="From Here", icon="EXPORT").mode = "FROM"
            row.operator("ifclib.flow_set", text="To Here", icon="IMPORT").mode = "TO"
        row = col.row(align=True)
        row.operator("ifclib.flow_auto", text="By System", icon="AUTO").everything = False
        row.operator("ifclib.flow_auto", text="All Systems").everything = True
        row = col.row(align=True)
        row.operator("ifclib.flow_reverse", icon="ARROW_LEFTRIGHT")
        row.operator("ifclib.flow_reverse_branch", icon="OUTLINER_DATA_CURVE")
        hint(lay, "Start: the unit, a terminal, or the open end (shaft, other room)")
        row = lay.row(align=True)
        row.operator("ifclib.flow_check", icon="VIEWZOOM").everything = False
        row.operator("ifclib.flow_check", text="All").everything = True
        issues = sc.ifclib_flow_issues
        if issues:
            box = lay.box()
            for it in issues[:30]:
                r = box.row(align=True)
                r.alert = it.kind != "undefined"
                r.label(text=it.text)
                if it.guid:
                    r.operator("ifclib.select_guid", text="", icon="RESTRICT_SELECT_OFF").guid = it.guid
            if len(issues) > 30:
                box.label(text=f"… and {len(issues) - 30} more")
            if any(i.kind == "backwards" for i in issues):
                box.operator("ifclib.flow_fix_products", icon="LOOP_BACK")
        row = lay.row(align=True)
        row.label(text="Drawing arrows:")
        row.operator("ifclib.flow_plan_arrows", text="Add / Update", icon="ADD").action = "ADD"
        row.operator("ifclib.flow_plan_arrows", text="", icon="REMOVE").action = "REMOVE"
        if active_drawing(context) is None:
            hint(lay, "Open a plan drawing to put arrows on it")


class IFCLIB_PG_flow_issue(bpy.types.PropertyGroup):
    guid: bpy.props.StringProperty()
    text: bpy.props.StringProperty()
    kind: bpy.props.StringProperty()


classes = [IFCLIB_PG_flow_issue, IFCLIB_OT_flow_set, IFCLIB_OT_flow_auto, IFCLIB_OT_flow_reverse,
           IFCLIB_OT_flow_reverse_branch, IFCLIB_OT_flow_check, IFCLIB_OT_flow_fix_products,
           IFCLIB_OT_flow_plan_arrows, IFCLIB_PT_flow]


def register():
    S = bpy.types.Scene
    S.ifclib_flow_issues = bpy.props.CollectionProperty(type=IFCLIB_PG_flow_issue)
    S.ifclib_flow_show = bpy.props.BoolProperty(
        name="Show Flow Arrows", default=False, update=_show_update,
        description="Arrows on the ducts in the 3D view (drawn over the view, not part of the model)")
    S.ifclib_flow_scope = bpy.props.EnumProperty(
        name="Show", items=[("ALL", "All", "Arrows on every duct"),
                            ("SYSTEM", "Active System", "Only the system of the active element")],
        update=lambda self, context: changed())
    bpy.app.handlers.depsgraph_update_post.append(_on_depsgraph)


def unregister():
    if _on_depsgraph in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.remove(_on_depsgraph)
    if _cache["handle"] is not None:
        bpy.types.SpaceView3D.draw_handler_remove(_cache["handle"], "WINDOW")
        _cache["handle"] = None
    S = bpy.types.Scene
    del S.ifclib_flow_scope
    del S.ifclib_flow_show
    del S.ifclib_flow_issues
