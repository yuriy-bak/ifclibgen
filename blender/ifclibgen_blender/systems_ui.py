"""Systems: spread a system along port connections, colour elements by system (IFC styles)."""

import bpy
from .ifcundo import ifc_undo


def _bonsai():
    from .ducts import _bonsai as b
    return b()


def run_api(tool):
    return lambda cmd, **kw: tool.Ifc.run(cmd, **kw)


def blender_material(tool, style):
    """The Blender material Bonsai shows for an IFC style (made and linked if missing)."""
    from .ifclibgen import systems
    mat = tool.Ifc.get_object(style)
    if mat is None:
        mat = bpy.data.materials.new(style.Name)
        tool.Ifc.link(style, mat)
    rgb = systems.style_colour(style) or (0.8, 0.8, 0.8)
    set_material_colour(mat, rgb)
    return mat


def set_material_colour(mat, rgb):
    mat.diffuse_color = (*rgb, 1)
    if getattr(mat, "use_nodes", False) and mat.node_tree:
        for n in mat.node_tree.nodes:
            if n.type == "BSDF_PRINCIPLED":
                n.inputs["Base Color"].default_value = (*rgb, 1)


def reload(tool, elements):
    objs = [o for o in (tool.Ifc.get_object(e) for e in elements) if o is not None]
    if objs:
        tool.Geometry.reload_representation(objs)


def colour(tool, elements, system):
    """Colour elements with the system's style, if the system has been coloured already."""
    from .ifclibgen import systems
    ifc = tool.Ifc.get()
    name = systems.STYLE_PREFIX + (system.Name or f"#{system.id()}")
    style = next((s for s in ifc.by_type("IfcSurfaceStyle") if s.Name == name), None)
    if style is None:
        return []
    blender_material(tool, style)
    changed = [e for e in elements if systems.colour_element(ifc, e, style, run_api(tool))]
    reload(tool, changed)
    return changed


def adopt(tool, elements):
    """New elements (fittings, silencers, split halves) take the system and colour of
    their neighbours. Returns the system names they joined."""
    from .ifclibgen import systems
    ifc = tool.Ifc.get()
    joined = set()
    for e in elements:
        if e is None:
            continue
        s = systems.inherit(ifc, e, run_api(tool))
        own = systems.element_systems(e)
        if len(own) == 1:
            colour(tool, [e], own[0])
            if s is not None:
                joined.add(s.Name or "")
    try:
        from .flow_ui import adopt as adopt_flow
        adopt_flow(tool, elements)
    except Exception as e:  # the flow must never stop an edit of the model
        print("ifclibgen: flow not updated:", e)
    return sorted(joined)


@ifc_undo
class IFCLIB_OT_spread_system(bpy.types.Operator):
    """Put everything joined by ports to the active element into its system,
up to elements of another system"""
    bl_idname = "ifclib.spread_system"
    bl_label = "Spread System"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        tool = _bonsai()
        return tool is not None and context.active_object is not None and tool.Ifc.get_entity(context.active_object)

    def execute(self, context):
        from .ifclibgen import systems
        tool = _bonsai()
        el = tool.Ifc.get_entity(context.active_object)
        try:
            system, added = systems.spread(tool.Ifc.get(), el, run_api=run_api(tool))
        except ValueError as e:
            self.report({"ERROR"}, f"{e}: assign it in Systems first")
            return {"CANCELLED"}
        coloured = colour(tool, added, system)
        for e in added:
            o = tool.Ifc.get_object(e)
            if o:
                o.select_set(True)
        msg = f"{system.Name}: {len(added)} element(s) added"
        if coloured:
            msg += ", coloured"
        self.report({"INFO"}, msg)
        return {"FINISHED"}


@ifc_undo
class IFCLIB_OT_colour_by_system(bpy.types.Operator):
    """Colour every element by its system: one IFC style per system ("System: SA-1 …"),
put on the element only, the material stays. Change a colour in the list below"""
    bl_idname = "ifclib.colour_by_system"
    bl_label = "Colour by System"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return _bonsai() is not None

    def execute(self, context):
        from .ifclibgen import systems
        tool = _bonsai()
        ifc = tool.Ifc.get()
        done = systems.colour_by_system(ifc, run_api(tool))
        for st in ifc.by_type("IfcSurfaceStyle"):
            if (st.Name or "").startswith(systems.STYLE_PREFIX):
                blender_material(tool, st)
        members = set()
        for s in systems.systems(ifc):
            import ifcopenshell.util.system
            members.update(ifcopenshell.util.system.get_system_elements(s))
        reload(tool, members)
        for area in context.screen.areas if context.screen else []:
            if area.type == "VIEW_3D":
                for space in area.spaces:
                    if space.type == "VIEW_3D" and space.shading.type == "SOLID":
                        space.shading.color_type = "MATERIAL"
        total = sum(done.values())
        self.report({"INFO"}, f"{len(done)} system(s), {total} element(s) recoloured")
        return {"FINISHED"}


@ifc_undo
class IFCLIB_OT_system_colour(bpy.types.Operator):
    """Change the colour of a system: every element of it follows"""
    bl_idname = "ifclib.system_colour"
    bl_label = "System Colour"
    bl_options = {"REGISTER", "UNDO"}
    style_id: bpy.props.IntProperty(options={"HIDDEN"})
    colour: bpy.props.FloatVectorProperty(name="Colour", subtype="COLOR", min=0, max=1, size=3)

    def invoke(self, context, event):
        from .ifclibgen import systems
        tool = _bonsai()
        rgb = systems.style_colour(tool.Ifc.get().by_id(self.style_id))
        if rgb:
            self.colour = rgb
        return context.window_manager.invoke_props_dialog(self)

    def execute(self, context):
        tool = _bonsai()
        ifc = tool.Ifc.get()
        style = ifc.by_id(self.style_id)
        for s in style.Styles or []:
            if s.is_a("IfcSurfaceStyleShading"):
                r, g, b = self.colour
                tool.Ifc.run("style.edit_surface_style", style=s,
                             attributes={"SurfaceColour": {"Name": None, "Red": r, "Green": g, "Blue": b}})
        set_material_colour(blender_material(tool, style), self.colour)
        return {"FINISHED"}


_PRESET_ITEMS = []


def _preset_items(self, context):
    from .families import catalog
    _PRESET_ITEMS[:] = [(p.key, f"{p.prefix} {p.name}", f"{p.ifc_class} {p.predefined}") for p in catalog().systems] \
        or [("NONE", "—", "")]
    return _PRESET_ITEMS


@ifc_undo
class IFCLIB_OT_new_system(bpy.types.Operator):
    """Add a system from the catalogue: its name with the next free number (SA-2 Supply Air),
IFC class, PredefinedType and colour. With Assign Selected the selected elements and all joined
to the active one by ports go into it and take its colour"""
    bl_idname = "ifclib.new_system"
    bl_label = "New System"
    bl_options = {"REGISTER", "UNDO"}
    bl_property = "preset"

    preset: bpy.props.EnumProperty(name="System", items=_preset_items)
    assign_selected: bpy.props.BoolProperty(name="Assign Selected", default=True,
                                            description="Put the selected elements (and what joins them by ports) "
                                                        "into the new system")

    @classmethod
    def poll(cls, context):
        return _bonsai() is not None

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self)

    def execute(self, context):
        from .families import catalog
        from .ifclibgen import systems
        tool = _bonsai()
        ifc = tool.Ifc.get()
        preset = catalog().system(self.preset)
        if preset is None:
            self.report({"ERROR"}, "No such system in the catalogue")
            return {"CANCELLED"}
        system = systems.add_preset(ifc, preset, run_api=run_api(tool))
        style, _ = systems.system_style(ifc, system, run_api(tool), colour=preset.colour)
        blender_material(tool, style)
        n = 0
        if self.assign_selected:
            els = [e for e in (tool.Ifc.get_entity(o) for o in context.selected_objects) if e is not None
                   and e.is_a("IfcDistributionElement") and not systems.element_systems(e)]
            if els:
                systems.assign(ifc, els, system, run_api(tool))
                added = []
                for e in els:
                    try:
                        added += systems.spread(ifc, e, system, run_api(tool))[1]
                    except ValueError:
                        pass
                members = list(dict.fromkeys(els + added))
                colour(tool, members, system)
                n = len(members)
        self.report({"INFO"}, f"{system.Name}" + (f": {n} element(s)" if n else ""))
        return {"FINISHED"}


class IFCLIB_PT_systems(bpy.types.Panel):
    bl_label = "Systems & Colours"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "IFC Lib"
    bl_parent_id = "IFCLIB_PT_main"
    bl_options = {"DEFAULT_CLOSED"}

    def draw(self, context):
        from .ifclibgen import systems
        lay = self.layout
        tool = _bonsai()
        if tool is None:
            lay.label(text="Open an IFC project in Bonsai", icon="INFO")
            return
        el = tool.Ifc.get_entity(context.active_object) if context.active_object else None
        own = systems.element_systems(el) if el is not None else []
        lay.label(text="Active: " + (", ".join(s.Name or "?" for s in own) if own else "no system"), icon="NETWORK_DRIVE")
        lay.operator("ifclib.new_system", icon="ADD")
        lay.operator("ifclib.spread_system", icon="OUTLINER_OB_GROUP_INSTANCE")
        lay.operator("ifclib.colour_by_system", icon="COLOR")
        ifc = tool.Ifc.get()
        styles = [s for s in ifc.by_type("IfcSurfaceStyle") if (s.Name or "").startswith(systems.STYLE_PREFIX)]
        if styles:
            col = lay.column(align=True)
            for s in sorted(styles, key=lambda s: s.Name):
                row = col.row(align=True)
                rgb = systems.style_colour(s) or (0.5, 0.5, 0.5)
                row.label(text=s.Name[len(systems.STYLE_PREFIX):])
                op = row.operator("ifclib.system_colour", text="", icon="BRUSH_DATA")
                op.style_id = s.id()


classes = [IFCLIB_OT_new_system, IFCLIB_OT_spread_system, IFCLIB_OT_colour_by_system, IFCLIB_OT_system_colour, IFCLIB_PT_systems]
