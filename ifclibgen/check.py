"""Checks for a generated library: schema, geometry, ports."""

import numpy as np

import ifcopenshell
import ifcopenshell.geom
import ifcopenshell.util.placement
import ifcopenshell.util.element
import ifcopenshell.util.system
import ifcopenshell.validate


def _local_placement(placement):
    """4x4 matrix of an IfcLocalPlacement chain in the file's own length unit
    (ifcopenshell 0.8 get_local_placement; 0.9 dropped it)."""
    m = np.eye(4)
    while placement is not None:
        rp = placement.RelativePlacement
        z = np.array(rp.Axis.DirectionRatios if getattr(rp, "Axis", None) else (0, 0, 1), float)
        x = np.array(rp.RefDirection.DirectionRatios if getattr(rp, "RefDirection", None) else (1, 0, 0), float)
        z /= np.linalg.norm(z)
        x = x - np.dot(x, z) * z
        x /= np.linalg.norm(x)
        local = np.eye(4)
        local[:3, 0], local[:3, 1], local[:3, 2] = x, np.cross(z, x), z
        local[:3, 3] = rp.Location.Coordinates
        m = local @ m
        placement = getattr(placement, "PlacementRelTo", None)
    return m



def type_mesh(settings, t):
    """Triangulated body of a type's first representation map, in mm."""
    maps = t.RepresentationMaps or []
    if not maps:
        return None, None
    shape = ifcopenshell.geom.create_shape(settings, maps[0].MappedRepresentation)
    v = np.array(shape.verts, dtype=float).reshape(-1, 3)
    faces = np.array(shape.faces, dtype=int).reshape(-1, 3)
    return v, faces


def settings_mm():
    s = ifcopenshell.geom.settings()
    s.set("convert-back-units", True)  # keep file units (mm)
    return s


def check_file(path, tol=1.0):
    f = ifcopenshell.open(path)
    problems = []

    class Log:
        def __init__(self):
            self.statements = []

        def error(self, msg, *args):
            self.statements.append(msg % args if args else msg)

        warning = info = debug = error

        def __getattr__(self, name):
            return lambda *a, **k: None

    log = Log()
    ifcopenshell.validate.validate(f, log)
    problems += [f"schema: {s}" for s in log.statements]

    settings = settings_mm()
    for t in f.by_type("IfcTypeProduct"):
        try:
            v, _ = type_mesh(settings, t)
        except Exception as e:  # geometry kernel failure
            problems.append(f"{t.Name}: geometry failed: {e}")
            continue
        if v is None or len(v) == 0:
            problems.append(f"{t.Name}: no geometry")
            continue
        lo, hi = v.min(0), v.max(0)
        # parts that go inside the ducts (nipples, inserts): ports at the duct ends, inside the body
        inside = bool((ifcopenshell.util.element.get_pset(t, "LibGen_Installation") or {}).get("PortsInsideBody"))
        for port in ifcopenshell.util.system.get_ports(t):
            m = _local_placement(port.ObjectPlacement)
            p, d = m[:3, 3], m[:3, 2]
            # port must sit on the bounding box and point outwards
            out_of_box = np.maximum(lo - p, 0) + np.maximum(p - hi, 0)
            if np.linalg.norm(out_of_box) > tol:
                problems.append(f"{t.Name}: port {port.Name} is {np.linalg.norm(out_of_box):.1f} mm outside the body")
                continue
            ax = int(np.argmax(np.abs(d)))
            if inside or abs(d[ax]) < 0.999:  # an angled port (45° bend, wye) need not touch the bounding box
                continue
            face = hi[ax] if d[ax] > 0 else lo[ax]
            if abs(p[ax] - face) > tol:
                problems.append(f"{t.Name}: port {port.Name} is not on the outer face it points to "
                                f"({abs(p[ax] - face):.1f} mm off)")
    return problems
