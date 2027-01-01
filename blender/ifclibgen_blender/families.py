"""Run families from the catalogue in the open project.

A segment type made from a family carries LibGen_Family; older types are recognised by
class, profile shape and material (catalog.infer_family). type_for() finds or makes the
type of a family and size, the same type for the same family and geometry.
"""

import bpy

KIND_OF_CLASS = {"IfcDuctSegmentType": "duct", "IfcPipeSegmentType": "pipe", "IfcCableCarrierSegmentType": "tray"}
PANEL_KIND = {"duct": "DUCT", "pipe": "PIPE", "tray": "TRAY", "conduit": "TRAY"}


def catalog():
    """The catalogue: built-in plus the folder set in the add-on preferences."""
    from .ifclibgen import catalog as C
    from .props import catalog_dir
    return C.get((catalog_dir(),) if catalog_dir() else ())


def families(panel_kind):
    """Families shown for the panel's Kind (DUCT / PIPE / TRAY; TRAY holds conduits too)."""
    return [f for f in catalog().families.values() if PANEL_KIND[f.kind] == panel_kind]


def _material_name(t):
    import ifcopenshell.util.element
    m = ifcopenshell.util.element.get_material(t)
    if m is None:
        return ""
    if m.is_a("IfcMaterialProfileSet") and m.MaterialProfiles:
        mat = m.MaterialProfiles[0].Material
        return mat.Name if mat is not None else ""
    return getattr(m, "Name", "") or ""


def _profile(t):
    from .ducts import _profile_set_profile
    return _profile_set_profile(t)


def size_of_type(tool, t):
    """(kind, shape, Size) of a segment type from its profile, else None."""
    from .ducts import _scale
    from .ifclibgen.catalog import Size
    kind = KIND_OF_CLASS.get(t.is_a())
    p = _profile(t)
    if kind is None or p is None:
        return None
    mm = _scale(tool.Ifc.get()) * 1000
    if kind == "tray":
        if t.PredefinedType == "CONDUITSEGMENT" and p.is_a("IfcCircleProfileDef"):
            wall = p.WallThickness * mm if p.is_a("IfcCircleHollowProfileDef") else 0.0
            return "conduit", "round", Size(d=round(p.Radius * 2 * mm, 2), wall=round(wall, 2))
        if p.is_a("IfcUShapeProfileDef"):
            return "tray", "tray", Size(w=round(p.Depth * mm, 2), h=round(p.FlangeWidth * mm, 2),
                                        t=round(p.WebThickness * mm, 2))
        if p.is_a("IfcRectangleProfileDef"):
            return "tray", "tray", Size(w=round(p.XDim * mm, 2), h=round(p.YDim * mm, 2))
        return None
    if p.is_a("IfcCircleProfileDef"):
        wall = p.WallThickness * mm if p.is_a("IfcCircleHollowProfileDef") else 0.0
        return kind, "round", Size(d=round(p.Radius * 2 * mm, 2), wall=round(wall, 2))
    if p.is_a("IfcRectangleProfileDef"):
        return kind, "rect", Size(w=round(p.XDim * mm, 2), h=round(p.YDim * mm, 2))
    return None


def family_of_type(tool, t):
    """(Family, series, Size) of a segment type: from LibGen_Family, else recognised. None if unknown."""
    from .ifclibgen import catalog as C
    got = size_of_type(tool, t)
    if got is None:
        return None
    kind, shape, size = got
    cat = catalog()
    tagged = C.type_family(t)
    fam = cat.get(tagged[0]) if tagged else None
    series = tagged[1] if tagged else ""
    if fam is None:
        fam = cat.infer_family(kind, shape, _material_name(t), size)
        if fam is None:
            return None
    if fam.kind in ("pipe", "conduit") or (fam.kind == "duct" and fam.shape == "round"):
        ser, std = fam.find(size)
        if std is not None:
            size = C.Size(nominal=std.nominal, d=size.d, wall=size.wall or std.wall)
            if not series or fam.size(series, std.nominal) is None or not fam.size(series, std.nominal).same(size):
                series = ser
    return fam, series or (fam.series_names[0] if fam.series else ""), size


def same_family(tool, t, family):
    got = family_of_type(tool, t)
    return got is not None and got[0].key == family.key


def tag(tool, t, family, series, size):
    from .ifclibgen import catalog as C
    C.set_type_family(tool.Ifc.get(), t, family, series, size.nominal,
                      run=lambda cmd, **kw: tool.Ifc.run(cmd, **kw))


def type_for(tool, family, series, size):
    """(type, created) for a family and size, reused when the project has it already."""
    from . import ducts
    from .ifclibgen.fittings import Section
    if family.kind == "duct":
        sec = Section.round(size.d) if family.shape == "round" else Section.rect(size.w, size.h)
        return ducts.ensure_segment_type(tool, sec, family.material, family=family, series=series)
    if family.kind in ("pipe", "conduit"):
        return ducts.ensure_pipe_type(tool, size.d, size.wall, size.nominal or None, family.material,
                                      family=family, series=series)
    return ducts.ensure_tray_type(tool, size.w, size.h, size.t or family.thickness or 1.0, family.material,
                                  family=family, series=series)


def refresh():
    from .ifclibgen import catalog as C
    C.reload()
    _ITEMS.clear()


# --------------------------------------------------------------------------
# enum items (kept alive here: Blender needs the strings to outlive the callback)

_ITEMS = {}


def _keep(key, items):
    _ITEMS[key] = items
    return items


def family_items(self, context):
    fams = families(self.kind)
    return _keep(("fam", self.kind), [(f.key, f.name, f"{f.material}; {', '.join(f.series_names)}") for f in fams]
                 or [("NONE", "—", "")])


def series_items(self, context):
    fam = catalog().get(self.family)
    names = [] if fam is None or fam.shape == "tray" else fam.series_names
    return _keep(("ser", self.family), [(n, n, "") for n in names] or [("NONE", "—", "")])


def size_items(self, context):
    """Round ducts, pipes, conduits: the sizes of the series, then Custom."""
    fam = catalog().get(self.family)
    items = []
    if fam is not None and fam.shape == "round":
        for s in fam.sizes(self.series if self.series != "NONE" else None):
            desc = f"Ø{s.d:g} × {s.wall:g}" if s.wall else f"Ø{s.d:g}"
            label = s.nominal if fam.kind != "duct" else f"Ø{s.nominal}"
            items.append((s.nominal, label, desc))
    items.append(("CUSTOM", "Custom", "Type in your own size"))
    return _keep(("size", self.family, self.series), items)


def side_items(self, context):
    """Rect ducts: side lengths of the series; trays: widths. Then Custom."""
    fam = catalog().get(self.family)
    vals = fam.sides(self.series if self.series != "NONE" else None) if fam is not None else []
    return _keep(("side", self.family, self.series), [(f"{v:g}", f"{v:g}", "") for v in vals] + [("CUSTOM", "Custom", "")])


def height_items(self, context):
    """Rect ducts: side lengths of the series; trays: side heights. Then Custom."""
    fam = catalog().get(self.family)
    if fam is None:
        vals = []
    elif fam.shape == "tray":
        vals = fam.heights()
    else:
        vals = fam.sides(self.series if self.series != "NONE" else None)
    return _keep(("height", self.family, self.series), [(f"{v:g}", f"{v:g}", "") for v in vals] + [("CUSTOM", "Custom", "")])
