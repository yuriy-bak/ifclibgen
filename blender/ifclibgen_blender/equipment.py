"""Place equipment by click: a type from the project or the library folder, with a
live preview under the mouse.

XY comes from Bonsai's snapping (walls, pipes, underlay lines). The height:
  CLICK   - Z of the snapped point; with no object under the mouse, Z of the 3D cursor
  CURSOR  - Z of the 3D cursor (put it on the slab soffit once, then click in plan)
  STOREY  - storey elevation (Location Z of the storey) + offset
H cycles the height source while placing. The element turns with the selected wall
(along its axis) or along the main horizontal axis of another selected object;
R adds 90 deg, F 180 deg. B picks the point of the element that follows the mouse
(type origin, bounding box corners / edge middles, port centres) and remembers it
per type for the session. C places at the 3D cursor. LMB places, RMB / Esc stops.
Repeat (panel) keeps placing until RMB / Esc.
"""

import math
import os

import bpy
import gpu
import numpy as np
from bpy_extras import view3d_utils
from gpu_extras.batch import batch_for_shader
from mathutils import Matrix, Vector

from .ducts import _bonsai, _scale, hint

HEIGHT_MODES = [
    ("CLICK", "Click Point", "Height of the snapped point; 3D cursor height when nothing is under the mouse"),
    ("CURSOR", "3D Cursor", "Height of the 3D cursor"),
    ("STOREY", "Storey + Offset", "Storey elevation (its Location Z) plus the offset"),
]
_HEIGHT_NAMES = {k: n for k, n, _ in HEIGHT_MODES}

# remembered base point (type-local, metres) per type GlobalId, for this session
_base_memory = {}
_geom_cache = {}
_items = []


# --------------------------------------------------------------------------
# types


def is_equipment(t):
    """Types placed as single elements: distribution elements other than segments and
    fittings (equipment, terminals, devices, controllers), furniture and proxies."""
    if t.is_a("IfcDistributionElementType"):
        return not (t.is_a("IfcFlowSegmentType") or t.is_a("IfcFlowFittingType"))
    return t.is_a("IfcFurnishingElementType") or t.is_a("IfcBuildingElementProxyType")


_CLASS_SHORT = {"IfcUnitaryEquipmentType": "Unitary Equipment"}

# recently placed types (GlobalId), newest first; also kept in the scene so it survives reopening
_recent = []
RECENT_MAX = 8


def _short(cls):
    return _CLASS_SHORT.get(cls) or (cls[3:-4] if cls.startswith("Ifc") and cls.endswith("Type") else cls)


def recent_ids(scene=None):
    if scene is not None and not _recent and getattr(scene, "ifclib_equip_recent", ""):
        _recent.extend(g for g in scene.ifclib_equip_recent.split(",") if g)
    return list(_recent)


def remember(scene, gid):
    if gid in _recent:
        _recent.remove(gid)
    _recent.insert(0, gid)
    del _recent[RECENT_MAX:]
    if scene is not None:
        scene.ifclib_equip_recent = ",".join(_recent)


def equipment_types(tool, scene=None):
    """[(identifier, name, description, recent)]: recent types first, then project types,
    then library types not yet in the project. Library rows come from the cached index,
    no IFC file is opened."""
    from .terminals import library_index
    ifc = tool.Ifc.get()
    rows = {}
    order = []
    for t in sorted((t for t in ifc.by_type("IfcTypeProduct") if is_equipment(t)),
                    key=lambda t: (t.Name or "").lower()):
        rows[t.GlobalId] = (f"P:{t.GlobalId}", f"{t.Name or '#' + str(t.id())} · {_short(t.is_a())} · project",
                            f"{t.is_a()} in the project")
        order.append(t.GlobalId)
    try:
        lib = library_index()
    except Exception:
        lib = []
    for path, gid, name, cls, _pre, _et, eq in sorted(lib, key=lambda r: (r[2] or "").lower()):
        if not eq or gid in rows:
            continue
        rows[gid] = (f"L:{gid}:{path}", f"{name} · {_short(cls)} · library",
                     f"{cls} from {os.path.basename(path)}")
        order.append(gid)
    rec = [g for g in recent_ids(scene) if g in rows]
    out = [(*rows[g], True) for g in rec]
    out += [(*rows[g], False) for g in order if g not in rec]
    return out


def _type_items(self, context):
    tool = _bonsai()
    rows = equipment_types(tool, context.scene if context else None) if tool else []
    items = [(i, n, d, "TIME" if r else ("IMPORT" if i.startswith("L:") else "OBJECT_DATA"), k)
             for k, (i, n, d, r) in enumerate(rows)]
    if not items:
        items = [("NONE", "No equipment types", "Add types to the project or the library folder", "INFO", 0)]
    _items[:] = items  # Blender needs the strings kept alive
    return _items


def choice_label(choice):
    if not choice:
        return "Choose type…"
    for i, n, *_ in _items:
        if i == choice:
            return n
    tool = _bonsai()
    if tool and choice.startswith("P:"):
        try:
            t = tool.Ifc.get().by_guid(choice[2:])
            return f"{t.Name} · {_short(t.is_a())} · project"
        except Exception:
            pass
    if choice.startswith("L:"):
        from .terminals import library_index
        gid = choice.split(":", 2)[1]
        for r in library_index():
            if r[1] == gid:
                return f"{r[2]} · {_short(r[3])} · library"
    return "Choose type…"


class IFCLIB_OT_pick_equipment_type(bpy.types.Operator):
    """Search equipment types of the project and the library folder"""
    bl_idname = "ifclib.pick_equipment_type"
    bl_label = "Equipment Type"
    bl_property = "choice"
    bl_options = {"INTERNAL"}

    choice: bpy.props.EnumProperty(items=_type_items)

    def invoke(self, context, event):
        context.window_manager.invoke_search_popup(self)
        return {"RUNNING_MODAL"}

    def execute(self, context):
        if self.choice != "NONE":
            context.scene.ifclib_equip_type = self.choice
        for area in context.screen.areas if context.screen else []:
            area.tag_redraw()
        return {"FINISHED"}


class IFCLIB_OT_equipment_from_selected(bpy.types.Operator):
    """Use the type of the active element (place another one like it)"""
    bl_idname = "ifclib.equipment_from_selected"
    bl_label = "From Selected"
    bl_options = {"INTERNAL"}

    def execute(self, context):
        import ifcopenshell.util.element
        tool = _bonsai()
        obj = context.active_object
        el = tool.Ifc.get_entity(obj) if tool and obj else None
        t = None
        if el is not None:
            t = el if el.is_a("IfcTypeProduct") else ifcopenshell.util.element.get_type(el)
        if t is None or not is_equipment(t):
            self.report({"ERROR"}, "Select an element of an equipment type")
            return {"CANCELLED"}
        context.scene.ifclib_equip_type = f"P:{t.GlobalId}"
        self.report({"INFO"}, t.Name or t.is_a())
        return {"FINISHED"}


class IFCLIB_OT_refresh_equipment_library(bpy.types.Operator):
    """Read the library folder again (normally only changed files are re-read)"""
    bl_idname = "ifclib.refresh_equipment_library"
    bl_label = "Refresh Library"
    bl_options = {"INTERNAL"}

    def execute(self, context):
        from .terminals import library_index
        n = sum(1 for r in library_index(force=True) if r[6])
        self.report({"INFO"}, f"{n} equipment types in the library")
        return {"FINISHED"}


def resolve_type(tool, choice):
    """The type entity for a panel choice; a library type is appended to the project."""
    ifc = tool.Ifc.get()
    if not choice or choice == "NONE":
        return None
    kind, rest = choice.split(":", 1)
    if kind == "P":
        try:
            return ifc.by_guid(rest)
        except RuntimeError:
            return None
    gid, path = rest.split(":", 1)
    from .terminals import ensure_library_type
    return ensure_library_type(tool, path, gid)


# --------------------------------------------------------------------------
# geometry of a type (metres, type coordinates)


def _origin_matrix(origin, unit):
    """MappingOrigin as a 4x4 matrix with the translation in metres."""
    import ifcopenshell.util.placement
    if origin is None:
        return np.eye(4)
    try:
        return np.array(ifcopenshell.util.placement.get_placement(origin, should_return_si=True), float)
    except TypeError:  # older ifcopenshell: translation in file units
        m = np.array(ifcopenshell.util.placement.get_placement(origin), float)
        m[:3, 3] *= unit
        return m


def type_geometry(t):
    """(verts Nx3, tris Mx3, edges Kx2) of the type's Body, in metres; cached per type."""
    import ifcopenshell.geom
    import ifcopenshell.util.placement
    key = (id(t.file), t.id())
    if key in _geom_cache:
        return _geom_cache[key]
    verts = np.zeros((0, 3))
    tris = np.zeros((0, 3), int)
    edges = np.zeros((0, 2), int)
    maps = [m for m in (t.RepresentationMaps or [])
            if (m.MappedRepresentation.RepresentationIdentifier or "Body") == "Body"]
    if maps:
        rm = maps[0]
        s = ifcopenshell.geom.settings()
        try:
            sh = ifcopenshell.geom.create_shape(s, rm.MappedRepresentation)
            verts = np.array(sh.verts, float).reshape(-1, 3)
            tris = np.array(sh.faces, int).reshape(-1, 3)
            edges = np.array(sh.edges, int).reshape(-1, 2) if len(sh.edges) else edges
            if rm.MappingOrigin is not None:
                m = _origin_matrix(rm.MappingOrigin, _scale(t.file))
                verts = verts @ m[:3, :3].T + m[:3, 3]
        except Exception:
            pass
    _geom_cache[key] = (verts, tris, edges)
    return _geom_cache[key]


_body_cache = {}
MIN_BODY_THICKNESS = 0.02  # m; thinner items are lines, arrows, door swings, markers


def body_box(t):
    """(lo, hi) in metres, type coordinates: the box of the casing — the biggest item of
    the Body that is at least 20 mm thick in every direction. Door swing lines, arrows,
    port markers and nameplates do not count. Falls back to the whole Body."""
    import ifcopenshell.geom
    import ifcopenshell.util.placement
    key = (id(t.file), t.id())
    if key in _body_cache:
        return _body_cache[key]
    verts = type_geometry(t)[0]
    box = (verts.min(0), verts.max(0)) if len(verts) else None
    maps = [m for m in (t.RepresentationMaps or [])
            if (m.MappedRepresentation.RepresentationIdentifier or "Body") == "Body"]
    if maps:
        rm = maps[0]
        unit = _scale(t.file)
        m = _origin_matrix(rm.MappingOrigin, unit)
        best, best_vol = None, 0.0
        s = ifcopenshell.geom.settings()
        for it in rm.MappedRepresentation.Items:
            try:
                sh = ifcopenshell.geom.create_shape(s, it)
            except Exception:
                continue
            v = np.array(sh.verts, float).reshape(-1, 3)
            if not len(v):
                continue
            v = v * unit  # a bare item comes in file units
            size = v.max(0) - v.min(0)
            if size.min() < MIN_BODY_THICKNESS:
                continue
            vol = float(np.prod(size))
            if vol > best_vol:
                best, best_vol = v, vol
        if best is not None:
            best = best @ m[:3, :3].T + m[:3, 3]
            box = (best.min(0), best.max(0))
    _body_cache[key] = box
    return box


def base_candidates(t, unit):
    """[(label, local Vector)] — points of the element that can follow the mouse."""
    from .terminals import type_ports
    box = body_box(t)
    out = [("Origin", Vector((0.0, 0.0, 0.0)))]
    if box is not None:
        lo, hi = box
        mid = (lo + hi) / 2
        for zname, z in (("top", hi[2]), ("bottom", lo[2])):
            out.append((f"Centre {zname}", Vector((mid[0], mid[1], z))))
            for xn, x in (("-X", lo[0]), ("+X", hi[0])):
                for yn, y in (("-Y", lo[1]), ("+Y", hi[1])):
                    out.append((f"Corner {xn}{yn} {zname}", Vector((x, y, z))))
    try:
        for name, m, _sec in type_ports(t, unit):
            out.append((f"Port {name}", Vector(m[:3, 3])))
    except Exception:
        pass
    return out


def free_points(t):
    """(points Nx3, labels) of the preview geometry: every vertex and every edge middle,
    type coordinates in metres; cached per type."""
    key = ("free", id(t.file), t.id())
    if key in _geom_cache:
        return _geom_cache[key]
    verts, tris, edges = type_geometry(t)
    pts, labels = [verts], ["Vertex"] * len(verts)
    if len(edges):
        mids = (verts[edges[:, 0]] + verts[edges[:, 1]]) / 2
        pts.append(mids)
        labels += ["Edge middle"] * len(mids)
    pts = np.vstack(pts) if len(verts) else np.zeros((0, 3))
    # duplicates from coincident vertices of different items
    if len(pts):
        _, idx = np.unique(np.round(pts, 5), axis=0, return_index=True)
        idx.sort()
        pts, labels = pts[idx], [labels[i] for i in idx]
    _geom_cache[key] = (pts, labels)
    return _geom_cache[key]


def project(points, matrix, region, rv3d):
    """Screen positions (Nx2) of local points under a world matrix, NaN behind the view."""
    if not len(points):
        return np.zeros((0, 2))
    m = np.array(rv3d.perspective_matrix, float) @ np.array(matrix, float)
    h = np.hstack([points, np.ones((len(points), 1))]) @ m.T
    w = h[:, 3:4]
    out = np.full((len(points), 2), np.nan)
    ok = w[:, 0] > 1e-9
    ndc = h[ok, :2] / w[ok]
    out[ok] = (ndc + 1) / 2 * [region.width, region.height]
    return out


def nearest_point(mouse, named_scr, free_scr, snap_px, reach_px):
    """Index into named (prefer within snap_px), else into free points within snap_px,
    else nearest named within reach_px. Returns ("named"|"free", index) or None."""
    mouse = np.asarray(mouse, float)
    best = None
    if len(named_scr):
        d = np.linalg.norm(named_scr - mouse, axis=1)
        d = np.where(np.isnan(d), np.inf, d)
        i = int(np.argmin(d))
        if d[i] <= snap_px:
            return ("named", i)
        if d[i] <= reach_px:
            best = ("named", i, d[i])
    if len(free_scr):
        d = np.linalg.norm(free_scr - mouse, axis=1)
        d = np.where(np.isnan(d), np.inf, d)
        j = int(np.argmin(d))
        if d[j] <= snap_px:
            return ("free", j)
    return best[:2] if best else None


_UNIT_FACTOR = {"MILLIMETERS": 0.001, "CENTIMETERS": 0.01, "METERS": 1.0, "KILOMETERS": 1000.0,
                "MICROMETERS": 1e-6, "INCHES": 0.0254, "FEET": 0.3048, "THOU": 0.0000254, "MILES": 1609.344}
_DIGITS = {"ZERO": "0", "ONE": "1", "TWO": "2", "THREE": "3", "FOUR": "4", "FIVE": "5", "SIX": "6",
           "SEVEN": "7", "EIGHT": "8", "NINE": "9", "PERIOD": ".", "COMMA": ".", "MINUS": "-",
           "NUMPAD_0": "0", "NUMPAD_1": "1", "NUMPAD_2": "2", "NUMPAD_3": "3", "NUMPAD_4": "4",
           "NUMPAD_5": "5", "NUMPAD_6": "6", "NUMPAD_7": "7", "NUMPAD_8": "8", "NUMPAD_9": "9",
           "NUMPAD_PERIOD": ".", "NUMPAD_MINUS": "-"}


def typed_length(text, unit_settings):
    """A typed number in the scene's display length unit, as metres (None while incomplete)."""
    try:
        v = float(text)
    except ValueError:
        return None
    f = 1.0 if unit_settings.system == "NONE" else _UNIT_FACTOR.get(unit_settings.length_unit, 1.0)
    return v * f / (unit_settings.scale_length or 1.0)


def length_text(value, unit_settings):
    f = 1.0 if unit_settings.system == "NONE" else _UNIT_FACTOR.get(unit_settings.length_unit, 1.0)
    v = value * (unit_settings.scale_length or 1.0) / f
    suffix = {"MILLIMETERS": " mm", "CENTIMETERS": " cm", "METERS": " m"}.get(unit_settings.length_unit, "")
    return f"{v:g}{suffix}"


def placement_matrix(target, angle, base):
    return Matrix.Translation(target) @ Matrix.Rotation(angle, 4, "Z") @ Matrix.Translation(-Vector(base))


# --------------------------------------------------------------------------
# orientation and storey from the selection


def reference_angle(tool, obj):
    """Angle (rad, about Z) to turn the element by, from a selected object; None if it has no clear axis."""
    if obj is None:
        return None
    mw = obj.matrix_world
    el = tool.Ifc.get_entity(obj)
    if el is not None and el.is_a("IfcWall"):
        x = mw.col[0].to_3d()
        if x.xy.length > 1e-6:
            return math.atan2(x.y, x.x)
    dims = obj.dimensions
    cands = []
    for i in range(3):
        axis = mw.col[i].to_3d().normalized() if mw.col[i].to_3d().length > 1e-9 else Vector()
        h = axis.xy.length
        cands.append((dims[i] * h, axis))
    cands.sort(key=lambda c: -c[0])
    best, second = cands[0], cands[1]
    if best[0] <= 1e-6 or best[0] < 1.05 * second[0]:
        return None
    a = best[1]
    return math.atan2(a.y, a.x)


def reference_container(tool, obj):
    import ifcopenshell.util.element
    el = tool.Ifc.get_entity(obj) if obj is not None else None
    if el is not None:
        c = ifcopenshell.util.element.get_container(el)
        if c is not None:
            return c
    return tool.Root.get_default_container()


def storey_z(tool, container):
    if container is None:
        return 0.0
    o = tool.Ifc.get_object(container)
    return o.matrix_world.translation.z if o is not None else 0.0


def ray_to_z(context, xy, z):
    region, rv3d = context.region, context.region_data
    origin = view3d_utils.region_2d_to_origin_3d(region, rv3d, xy)
    direction = view3d_utils.region_2d_to_vector_3d(region, rv3d, xy)
    if abs(direction.z) < 1e-9:
        return None
    t = (z - origin.z) / direction.z
    if t < 0 and rv3d.is_perspective:
        return None
    return origin + direction * t


# --------------------------------------------------------------------------
# drawing


def _disc(cx, cy, r, n=20):
    """Triangle list of a filled circle (no TRI_FAN: not on every GPU backend)."""
    rim = [(cx + r * math.cos(2 * math.pi * i / n), cy + r * math.sin(2 * math.pi * i / n)) for i in range(n)]
    out = []
    for i in range(n):
        out += [(cx, cy), rim[i], rim[(i + 1) % n]]
    return out


def _ring(cx, cy, r, n=24):
    """Line list of a circle (no LINE_LOOP)."""
    rim = [(cx + r * math.cos(2 * math.pi * i / n), cy + r * math.sin(2 * math.pi * i / n)) for i in range(n)]
    out = []
    for i in range(n):
        out += [rim[i], rim[(i + 1) % n]]
    return out


class _Preview:
    handler = None
    handler_px = None
    op = None

    @classmethod
    def install(cls, op):
        cls.op = op
        if cls.handler is None:
            cls.handler = bpy.types.SpaceView3D.draw_handler_add(cls.draw, (), "WINDOW", "POST_VIEW")
        if cls.handler_px is None:
            cls.handler_px = bpy.types.SpaceView3D.draw_handler_add(cls.draw_px, (), "WINDOW", "POST_PIXEL")

    @classmethod
    def uninstall(cls):
        if cls.handler is not None:
            bpy.types.SpaceView3D.draw_handler_remove(cls.handler, "WINDOW")
        if cls.handler_px is not None:
            bpy.types.SpaceView3D.draw_handler_remove(cls.handler_px, "WINDOW")
        cls.handler = None
        cls.handler_px = None
        cls.op = None

    @classmethod
    def draw_px(cls):
        op = cls.op
        if op is None or op.matrix is None:
            return
        try:
            cls._draw_px(op)
        except ReferenceError:
            cls.uninstall()

    @staticmethod
    def _draw_px(op):
        """Point markers in screen space: discs and rings drawn as triangles and lines work on
        every GPU backend (POINTS ignore the point size on Vulkan / Metal)."""
        import blf
        context = bpy.context
        region, rv3d = context.region, context.region_data
        if region is None or rv3d is None:
            return
        ui = context.preferences.system.ui_scale
        sh = gpu.shader.from_builtin("UNIFORM_COLOR")
        line = gpu.shader.from_builtin("POLYLINE_UNIFORM_COLOR")
        line.uniform_float("viewportSize", (region.width, region.height))
        gpu.state.blend_set("ALPHA")
        gpu.state.depth_test_set("NONE")

        def disc(p, r, colour):
            b = batch_for_shader(sh, "TRIS", {"pos": _disc(p.x, p.y, r)})
            sh.uniform_float("color", colour)
            b.draw(sh)

        def ring(p, r, colour, width):
            line.uniform_float("lineWidth", width)
            line.uniform_float("color", colour)
            b = batch_for_shader(line, "LINES", {"pos": _ring(p.x, p.y, r)})
            b.draw(line)

        def label(p, text):
            blf.size(0, 12 * ui)
            w, h = blf.dimensions(0, text)
            x, y = p.x + 12 * ui, p.y + 8 * ui
            x0, y0, x1, y1 = x - 4, y - 4, x + w + 4, y + h + 4
            bg = batch_for_shader(sh, "TRIS", {"pos": [(x0, y0), (x1, y0), (x1, y1), (x0, y0), (x1, y1), (x0, y1)]})
            sh.uniform_float("color", (0.0, 0.0, 0.0, 0.65))
            bg.draw(sh)
            blf.color(0, 1, 1, 1, 1)
            blf.position(0, x, y, 0)
            blf.draw(0, text)

        mat = op.matrix
        if op.picking:
            scr = [view3d_utils.location_3d_to_region_2d(region, rv3d, mat @ c) for _, c in op.candidates]
            hov = op.hover  # (label, local point, named index or None)
            for i, p in enumerate(scr):
                if p is None or (hov is not None and hov[2] == i):
                    continue
                disc(p, 4.5 * ui, (1.0, 1.0, 1.0, 0.95))
                ring(p, 5.5 * ui, (0.0, 0.0, 0.0, 0.8), 1.0)
            if hov is not None:
                p = view3d_utils.location_3d_to_region_2d(region, rv3d, mat @ hov[1])
                if p is not None:
                    disc(p, 7 * ui, (0.3, 0.9, 0.3, 1.0))
                    ring(p, 11 * ui, (0.3, 0.9, 0.3, 1.0), 2.0)
                    label(p, hov[0])
        else:
            p = view3d_utils.location_3d_to_region_2d(region, rv3d, mat @ op.base)
            if p is not None:
                disc(p, 5 * ui, (0.3, 0.9, 0.3, 1.0))
                ring(p, 8 * ui, (0.0, 0.0, 0.0, 0.8), 1.0)
        gpu.state.blend_set("NONE")

    @classmethod
    def draw(cls):
        op = cls.op
        if op is None or op.matrix is None:
            return
        try:
            cls._draw(op)
        except ReferenceError:
            cls.uninstall()

    @staticmethod
    def _draw(op):
        context = bpy.context
        prefs_color = (0.95, 0.55, 0.1, 1.0)
        m = np.array(op.matrix, float)
        verts = op.verts @ m[:3, :3].T + m[:3, 3] if len(op.verts) else op.verts
        gpu.state.blend_set("ALPHA")
        gpu.state.depth_test_set("LESS_EQUAL")
        if len(op.tris):
            sh = gpu.shader.from_builtin("UNIFORM_COLOR")
            b = batch_for_shader(sh, "TRIS", {"pos": [tuple(v) for v in verts]}, indices=[tuple(f) for f in op.tris])
            sh.uniform_float("color", (prefs_color[0], prefs_color[1], prefs_color[2], 0.25))
            b.draw(sh)
        line = gpu.shader.from_builtin("POLYLINE_UNIFORM_COLOR")
        line.uniform_float("viewportSize", (context.region.width, context.region.height))
        line.uniform_float("lineWidth", 1.5)
        line.uniform_float("color", prefs_color)
        if len(op.edges):
            b = batch_for_shader(line, "LINES", {"pos": [tuple(v) for v in verts]}, indices=[tuple(e) for e in op.edges])
            b.draw(line)
        gpu.state.depth_test_set("NONE")
        gpu.state.blend_set("NONE")


# --------------------------------------------------------------------------
# operator


def _polyline_operator():
    from bonsai.bim.module.model.polyline import PolylineOperator
    return PolylineOperator


def make_place_operator():
    import bonsai.tool as tool
    from bonsai.bim.ifc import IfcStore
    PolylineOperator = _polyline_operator()

    class IFCLIB_OT_place_equipment(bpy.types.Operator, PolylineOperator, tool.Ifc.Operator):
        bl_idname = "ifclib.place_equipment"
        bl_label = "Place Equipment"
        bl_description = ("Place the chosen type by clicking, with a preview. LMB place, RMB/Esc stop, "
                          "B base point, R +90°, F 180°, H height source, C at 3D cursor")
        bl_options = {"REGISTER", "UNDO"}

        @classmethod
        def poll(cls, context):
            return context.space_data is not None and context.space_data.type == "VIEW_3D" and _bonsai() is not None

        def __init__(self, *args, **kwargs):
            bpy.types.Operator.__init__(self, *args, **kwargs)
            PolylineOperator.__init__(self)

        # --- lifecycle
        def invoke(self, context, event):
            return IfcStore.execute_ifc_operator(self, context, event, method="INVOKE")

        def modal(self, context, event):
            return IfcStore.execute_ifc_operator(self, context, event, method="MODAL")

        def _invoke(self, context, event):
            sc = context.scene
            self.type = resolve_type(tool, sc.ifclib_equip_type)
            if self.type is None:
                self.report({"WARNING"}, "Choose an equipment type in the panel")
                return {"CANCELLED"}
            sc.ifclib_equip_type = f"P:{self.type.GlobalId}"  # a library type is in the project now
            self.unit = _scale(tool.Ifc.get())
            self.verts, self.tris, self.edges = type_geometry(self.type)
            self.candidates = base_candidates(self.type, self.unit)
            self.base = _base_memory.get(self.type.GlobalId, Vector((0.0, 0.0, 0.0))).copy()
            sel = context.active_object if context.active_object and context.active_object.select_get() else \
                (context.selected_objects[0] if context.selected_objects else None)
            self.ref_angle = reference_angle(tool, sel) or 0.0
            self.turn = 0.0
            self.container = reference_container(tool, sel)
            self.height_mode = sc.ifclib_equip_height
            self.matrix = None
            self.target = None
            self.picking = False
            self.hover = None
            self.placed = []
            self.repeat = sc.ifclib_equip_repeat
            self.num = None  # typed offset while in Storey + Offset
            PolylineOperator.invoke(self, context, event)
            from bonsai.bim.module.model.decorator import PolylineDecorator
            PolylineDecorator.uninstall()  # its distance readout means nothing here
            self.tool_state.plane_method = "XY"
            _Preview.install(self)
            self.update_target(context, event)
            self.status(context)
            return {"RUNNING_MODAL"}

        def finish(self, context, result):
            _Preview.uninstall()
            self.cleanup(context)
            if context.area:
                context.area.header_text_set(None)
            bpy.ops.object.select_all(action="DESELECT")
            for o in self.placed:
                try:
                    o.select_set(True)
                    context.view_layer.objects.active = o
                except ReferenceError:
                    pass
            tool.Blender.update_viewport()
            return result

        # --- helpers
        def angle(self):
            return self.ref_angle + self.turn

        def height_z(self):
            sc = bpy.context.scene
            if self.height_mode == "STOREY":
                return storey_z(tool, self.container) + sc.ifclib_equip_offset
            return sc.cursor.location.z

        def update_target(self, context, event):
            snap = self.snapping_points[0] if self.snapping_points else None
            xy = (event.mouse_region_x, event.mouse_region_y)
            on_object = snap is not None and snap["type"] not in {"Plane", "Axis"} and snap.get("point") is not None
            if on_object:
                p = Vector(snap["point"])
                target = p if self.height_mode == "CLICK" else Vector((p.x, p.y, self.height_z()))
            else:
                target = ray_to_z(context, xy, self.height_z())
            if target is None:
                return
            if snap is not None:
                snap["point"] = target.copy()
            self.target = target
            self.matrix = placement_matrix(target, self.angle(), self.base)

        def status(self, context):
            text = (f"LMB place  |  RMB/Esc stop  |  B base point  |  R +90°  |  F 180°  |  "
                    f"H height: {_HEIGHT_NAMES[self.height_mode]}  |  C at 3D cursor  |  "
                    f"Repeat: {'on' if self.repeat else 'off'}")
            if self.height_mode == "STOREY":
                text += "  |  type offset, Enter/Tab confirm, Backspace edit"
            if self.picking:
                text = "Pick the point of the element that follows the mouse: LMB pick  |  RMB/Esc/B back"
            context.workspace.status_text_set(text)
            if context.area:
                h = _HEIGHT_NAMES[self.height_mode]
                if self.height_mode == "STOREY":
                    us = context.scene.unit_settings
                    off = f"[{self.num}|]" if self.num is not None else length_text(context.scene.ifclib_equip_offset, us)
                    h = f"Storey + {off}"
                context.area.header_text_set(f"Place {self.type.Name}  —  height: {h}")

        def place(self, context, target):
            from .terminals import place_type
            import bonsai.core.spatial
            m = placement_matrix(target, self.angle(), self.base)
            obj, el = place_type(tool, context, self.type, m)
            if self.container is not None:
                import ifcopenshell.util.element
                if ifcopenshell.util.element.get_container(el) != self.container:
                    bonsai.core.spatial.assign_container(tool.Ifc, tool.Collector, tool.Spatial,
                                                         container=self.container, objs=[obj])
            self.placed.append(obj)
            remember(context.scene, self.type.GlobalId)
            return obj

        def type_offset(self, context, event):
            """Numeric input of the storey offset; True if the key was used."""
            ch = _DIGITS.get(event.type)
            sc = context.scene
            if ch is not None and not (event.ctrl or event.alt):
                if ch == "-":
                    t = self.num or ""
                    self.num = t[1:] if t.startswith("-") else "-" + t
                elif ch == "." and self.num and "." in self.num:
                    return True
                else:
                    self.num = (self.num or "") + ch
            elif event.type == "BACK_SPACE" and self.num is not None:
                self.num = self.num[:-1]
            elif event.type in {"RET", "NUMPAD_ENTER", "TAB"} and self.num is not None:
                self.num = None
                return True
            else:
                return False
            v = typed_length(self.num, sc.unit_settings) if self.num not in (None, "", "-", ".", "-.") else 0.0
            if v is not None:
                sc.ifclib_equip_offset = v
            return True

        def pick_hover(self, context, event):
            region, rv3d = context.region, context.region_data
            ui = bpy.context.preferences.system.ui_scale
            named = np.array([tuple(c) for _, c in self.candidates], float).reshape(-1, 3)
            pts, labels = free_points(self.type)
            hit = nearest_point((event.mouse_region_x, event.mouse_region_y),
                                project(named, self.matrix, region, rv3d), project(pts, self.matrix, region, rv3d),
                                snap_px=12 * ui, reach_px=120 * ui)
            if hit is None:
                self.hover = None
            elif hit[0] == "named":
                name, c = self.candidates[hit[1]]
                self.hover = (name, c.copy(), hit[1])
            else:
                self.hover = (labels[hit[1]], Vector(pts[hit[1]]), None)

        # --- events
        def _modal(self, context, event):
            if event.type in {"MIDDLEMOUSE", "WHEELUPMOUSE", "WHEELDOWNMOUSE", "TRACKPADPAN", "TRACKPADZOOM",
                              "NDOF_MOTION"} or event.type.startswith("NDOF") or (
                    event.type.startswith("NUMPAD") and not (self.height_mode == "STOREY" and not self.picking
                                                             and (event.type in _DIGITS or event.type == "NUMPAD_ENTER"))):
                return {"PASS_THROUGH"}

            if self.picking:
                if event.type in {"MOUSEMOVE", "INBETWEEN_MOUSEMOVE"}:
                    self.pick_hover(context, event)
                elif event.type == "LEFTMOUSE" and event.value == "RELEASE" and self.hover is not None:
                    self.base = self.hover[1].copy()
                    _base_memory[self.type.GlobalId] = self.base.copy()
                    self.picking = False
                    self.update_target(context, event)
                elif event.value == "PRESS" and event.type in {"RIGHTMOUSE", "ESC", "B"}:
                    self.picking = False
                self.status(context)
                tool.Blender.update_viewport()
                return {"RUNNING_MODAL"}

            if self.height_mode == "STOREY" and event.value == "PRESS" and self.type_offset(context, event):
                self.update_target(context, event)
                self.status(context)
                tool.Blender.update_viewport()
                return {"RUNNING_MODAL"}

            self.handle_mouse_move(context, event)
            self.handle_snap_selection(context, event)

            if event.value == "PRESS":
                if event.type == "B":
                    self.picking = True
                    self.hover = None
                elif event.type == "R":
                    self.turn += math.pi / 2
                elif event.type == "F":
                    self.turn += math.pi
                elif event.type == "H":
                    keys = [k for k, _, _ in HEIGHT_MODES]
                    self.height_mode = keys[(keys.index(self.height_mode) + 1) % len(keys)]
                    context.scene.ifclib_equip_height = self.height_mode
                    self.num = None
                elif event.type == "C":
                    self.place(context, context.scene.cursor.location.copy())
                    if not self.repeat:
                        return self.finish(context, {"FINISHED"})
                elif event.type in {"RIGHTMOUSE", "ESC"} and self.num is not None:
                    self.num = None
                elif event.type in {"RIGHTMOUSE", "ESC"}:
                    return self.finish(context, {"FINISHED"} if self.placed else {"CANCELLED"})

            self.update_target(context, event)

            if event.type == "LEFTMOUSE" and event.value == "RELEASE" and self.target is not None:
                self.place(context, self.target.copy())
                if not self.repeat:
                    return self.finish(context, {"FINISHED"})

            self.status(context)
            tool.Blender.update_viewport()
            return {"RUNNING_MODAL"}

    return IFCLIB_OT_place_equipment


# --------------------------------------------------------------------------
# panel


class IFCLIB_PT_equipment(bpy.types.Panel):
    bl_label = "Equipment"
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
        sc = context.scene
        row = lay.row(align=True)
        row.operator("ifclib.pick_equipment_type", text=choice_label(sc.ifclib_equip_type), icon="VIEWZOOM")
        row.operator("ifclib.equipment_from_selected", text="", icon="EYEDROPPER")
        row.operator("ifclib.refresh_equipment_library", text="", icon="FILE_REFRESH")
        row = lay.row(align=True)
        row.prop(sc, "ifclib_equip_height", text="Height")
        if sc.ifclib_equip_height == "STOREY":
            lay.prop(sc, "ifclib_equip_offset")
        lay.prop(sc, "ifclib_equip_repeat")
        lay.operator("ifclib.place_equipment", icon="RESTRICT_SELECT_OFF")
        hint(lay, "turns with a selected wall / object")
        hint(lay, "B base point · R/F turn · H height · C cursor")


classes = [IFCLIB_OT_pick_equipment_type, IFCLIB_OT_equipment_from_selected,
           IFCLIB_OT_refresh_equipment_library, IFCLIB_PT_equipment]


_late = []        # operator classes registered once Bonsai is loaded
_late_tries = [0]


def _bonsai_ready():
    """Bonsai is fully imported. Importing bonsai.tool ourselves before Bonsai has
    registered breaks Bonsai for the whole session (circular import leaves a partly
    initialised bonsai.tool in sys.modules), so never trigger the import."""
    import sys
    m = sys.modules.get("bonsai.tool")
    return m is not None and hasattr(m, "Ifc") and hasattr(m, "Blender")


def _late_register():
    if _late:
        return None
    if not _bonsai_ready():
        _late_tries[0] += 1
        return 0.5 if _late_tries[0] < 240 else None  # give up after 2 minutes (no Bonsai)
    try:
        cls = make_place_operator()
        bpy.utils.register_class(cls)
        _late.append(cls)
    except Exception:  # Bonsai changed: the rest of the add-on still works
        import traceback
        traceback.print_exc()
    return None


def make_classes():
    """Kept for the add-on's class list; the place operator is registered later, by
    _late_register, after Bonsai."""
    return []


def register():
    _late_tries[0] = 0
    if not bpy.app.timers.is_registered(_late_register):
        bpy.app.timers.register(_late_register, first_interval=0.1, persistent=True)
    S = bpy.types.Scene
    S.ifclib_equip_type = bpy.props.StringProperty(name="Type",
                                                   description="Equipment type: P:<GlobalId> or L:<GlobalId>:<library file>")
    S.ifclib_equip_recent = bpy.props.StringProperty(name="Recent equipment types")
    S.ifclib_equip_height = bpy.props.EnumProperty(name="Height", items=HEIGHT_MODES, default="CLICK",
                                                   description="Where the height comes from (H while placing)")
    S.ifclib_equip_offset = bpy.props.FloatProperty(name="Offset", subtype="DISTANCE", default=0.0,
                                                    description="Height above the storey (Storey + Offset)")
    S.ifclib_equip_repeat = bpy.props.BoolProperty(name="Repeat", default=False,
                                                   description="Keep placing until RMB / Esc")


def unregister():
    if bpy.app.timers.is_registered(_late_register):
        bpy.app.timers.unregister(_late_register)
    for cls in _late:
        try:
            bpy.utils.unregister_class(cls)
        except RuntimeError:
            pass
    _late.clear()
    _Preview.uninstall()
    for p in ("ifclib_equip_type", "ifclib_equip_recent", "ifclib_equip_height", "ifclib_equip_offset", "ifclib_equip_repeat"):
        if hasattr(bpy.types.Scene, p):
            delattr(bpy.types.Scene, p)
