"""Distribution systems: spread a system along port connections, colour by system.

Works on any IFC file, no Blender needed. Every change goes through run(cmd, **kw)
so Bonsai can route it through its undo-aware ifc.run; plain ifcopenshell.api
otherwise.

Colour: each system gets one surface style named "System: <name>". The style is
put on the element's own Body representation (for type-based elements on their
IfcMappedItem), so it overrides the type's colour for this element only and the
material stays as it is. Change the colour of the style and every element of the
system follows. Other IFC viewers show the same colours.
"""

import colorsys
import hashlib
from collections import deque

import ifcopenshell
import ifcopenshell.api
import ifcopenshell.util.element
import ifcopenshell.util.system

STYLE_PREFIX = "System: "
SYSTEM_CLASSES = ("IfcDistributionSystem", "IfcDistributionCircuit", "IfcBuildingSystem")



def _presets():
    from . import catalog
    return catalog.get().systems


def _run(f, run_api):
    return run_api or (lambda cmd, **kw: ifcopenshell.api.run(cmd, f, **kw))


def default_colour(name, presets=None):
    """A colour for a system name: by its prefix (SA-1 …), then by a word of it (Supply, ХВС …) as
    the catalogue's systems say, else a stable colour from the name."""
    presets = _presets() if presets is None else presets
    n = (name or "").strip().upper()
    head = n.replace("-", " ").replace("_", " ").split()
    first = head[0] if head else ""
    letters = "".join(c for c in first if c.isalpha())
    for p in presets:
        if letters == p.prefix.upper():
            return tuple(p.colour)
    for p in presets:
        for k in (a.upper() for a in p.aliases):
            if letters == k or (len(k) > 2 and k in n):
                return tuple(p.colour)
    h = int(hashlib.md5(n.encode()).hexdigest()[:6], 16) / 0xFFFFFF
    return colorsys.hsv_to_rgb(h, 0.6, 0.9)


def free_number(f, prefix):
    """The next free number for a system name starting with prefix (SA-1, SA-2 …)."""
    import re
    used = set()
    for s in systems(f):
        m = re.match(rf"^{re.escape(prefix)}-(\d+)\b", (s.Name or "").strip(), re.IGNORECASE)
        if m:
            used.add(int(m.group(1)))
    n = 1
    while n in used:
        n += 1
    return n


def add_preset(f, preset, number=None, run_api=None):
    """A new system from a catalogue preset: its class, PredefinedType and name (SA-2 Supply Air)."""
    run = _run(f, run_api)
    number = number or free_number(f, preset.prefix)
    system = run("system.add_system", ifc_class=preset.ifc_class)
    system.Name = preset.full_name(number)
    if hasattr(system, "PredefinedType"):
        try:
            system.PredefinedType = preset.predefined
        except Exception:
            system.PredefinedType = "USERDEFINED"
            system.ObjectType = preset.predefined
    return system


def systems(f):
    out = []
    for cls in SYSTEM_CLASSES:
        try:
            out += [s for s in f.by_type(cls, include_subtypes=False)]
        except RuntimeError:
            pass
    return out


def element_systems(element):
    return [s for s in ifcopenshell.util.system.get_element_systems(element) if s.is_a() in SYSTEM_CLASSES]


def neighbours(element):
    """Elements joined to element by ports."""
    out = []
    for port in ifcopenshell.util.system.get_ports(element):
        c = ifcopenshell.util.system.get_connected_port(port)
        if c is not None:
            e = ifcopenshell.util.system.get_port_element(c)
            if e is not None:
                out.append(e)
    return out


def network(start, system):
    """Elements reached from start through ports, not crossing elements of another
    system. Returns (to_assign, already_in_system)."""
    seen, todo, add, have = {start.id()}, deque([start]), [], []
    while todo:
        e = todo.popleft()
        current = element_systems(e)
        if current and system not in current:
            continue  # another system: a border, do not cross
        (have if system in current else add).append(e)
        for n in neighbours(e):
            if n.id() not in seen:
                seen.add(n.id())
                todo.append(n)
    return add, have


def assign(f, elements, system, run_api=None):
    run = _run(f, run_api)
    elements = [e for e in elements if system not in element_systems(e)]
    if elements:
        run("system.assign_system", products=elements, system=system)
    return elements


def spread(f, start, system=None, run_api=None):
    """Put every element connected to start (through ports) into start's system.
    Returns (system, newly assigned elements)."""
    if system is None:
        own = element_systems(start)
        if len(own) != 1:
            raise ValueError("the element is in no system" if not own else "the element is in several systems")
        system = own[0]
    add, _ = network(start, system)
    return system, assign(f, add, system, run_api)


def inherit(f, element, run_api=None):
    """Give a new element the system of its neighbours (if they agree on one)."""
    found = {}
    for n in neighbours(element):
        for s in element_systems(n):
            found[s.id()] = s
    if len(found) != 1 or element_systems(element):
        return None
    s = next(iter(found.values()))
    assign(f, [element], s, run_api)
    return s


# --------------------------------------------------------------------------
# colours


def system_style(f, system, run_api=None, colour=None):
    """The system's surface style (created with its default colour if missing)."""
    name = STYLE_PREFIX + (system.Name or f"#{system.id()}")
    for s in f.by_type("IfcSurfaceStyle"):
        if s.Name == name:
            return s, False
    run = _run(f, run_api)
    style = run("style.add_style", name=name)
    r, g, b = colour or default_colour(system.Name)
    run("style.add_surface_style", style=style, ifc_class="IfcSurfaceStyleShading",
        attributes={"SurfaceColour": {"Name": None, "Red": r, "Green": g, "Blue": b}, "Transparency": 0.0})
    return style, True


def style_colour(style):
    for s in style.Styles or []:
        if s.is_a("IfcSurfaceStyleShading"):
            c = s.SurfaceColour
            return c.Red, c.Green, c.Blue
    return None


def body(element):
    rep = element.Representation
    if rep is None:
        return None
    for r in rep.Representations:
        if r.RepresentationIdentifier == "Body":
            return r
    return None


def current_style(element):
    """The system style on the element's Body, if any."""
    r = body(element)
    if r is None:
        return None
    for item in r.Items:
        for si in item.StyledByItem or []:
            for st in _styles(si):
                if st.is_a("IfcSurfaceStyle") and (st.Name or "").startswith(STYLE_PREFIX):
                    return st
    return None


def _styles(styled_item):
    for s in styled_item.Styles or []:
        if s.is_a("IfcPresentationStyleAssignment"):
            yield from s.Styles or []
        else:
            yield s


def colour_element(f, element, style, run_api=None):
    """Put style on the element's own Body items. Returns True if changed."""
    r = body(element)
    if r is None or current_style(element) == style:
        return False
    run = _run(f, run_api)
    for item in r.Items:
        run("style.assign_item_style", item=item, style=style)
    return True


def colour_by_system(f, run_api=None):
    """Colour every element of every system with the system's style.
    Returns {system name: number of elements changed}."""
    done = {}
    for system in systems(f):
        members = ifcopenshell.util.system.get_system_elements(system)
        if not members:
            continue
        style, _ = system_style(f, system, run_api)
        n = 0
        for e in members:
            if len(element_systems(e)) > 1:
                continue  # in two systems: leave it to the user
            n += colour_element(f, e, style, run_api)
        done[system.Name or f"#{system.id()}"] = n
    return done
