"""Systems: spread along ports, colours by system."""

import ifcopenshell
import ifcopenshell.api
import ifcopenshell.geom

from ifclibgen import fittings as F
from ifclibgen import systems as S


def _net():
    """Three silencers in a row, joined by ports, plus a fourth in another system."""
    f, t = F.library(F.silencer(F.Section.round(160), 900))
    run = lambda cmd, **kw: ifcopenshell.api.run(cmd, f, **kw)
    els = []
    for _ in range(4):
        e = run("root.create_entity", ifc_class="IfcDuctSilencer")
        run("type.assign_type", related_objects=[e], relating_type=t)
        for name in ("In", "Out"):
            p = run("root.create_entity", ifc_class="IfcDistributionPort")
            run("system.assign_port", element=e, port=p)
        els.append(e)
    for a, b in zip(els, els[1:]):
        pa = [p for p in S.ifcopenshell.util.system.get_ports(a)][1]
        pb = [p for p in S.ifcopenshell.util.system.get_ports(b)][0]
        run("system.connect_port", port1=pa, port2=pb)
    sa = run("system.add_system", ifc_class="IfcDistributionSystem")
    sa.Name = "SA-1 Supply Air"
    ea = run("system.add_system", ifc_class="IfcDistributionSystem")
    ea.Name = "EA-1 Exhaust Air"
    run("system.assign_system", products=[els[0]], system=sa)
    run("system.assign_system", products=[els[3]], system=ea)
    return f, els, sa, ea


def test_spread_stops_at_other_system():
    f, els, sa, ea = _net()
    system, added = S.spread(f, els[0])
    assert system == sa and set(added) == {els[1], els[2]}
    assert S.element_systems(els[3]) == [ea]


def test_inherit_and_colours():
    f, els, sa, ea = _net()
    assert S.inherit(f, els[1]) == sa
    S.spread(f, els[0])
    done = S.colour_by_system(f)
    assert done == {"SA-1 Supply Air": 3, "EA-1 Exhaust Air": 1}
    assert S.current_style(els[2]).Name == "System: SA-1 Supply Air"
    assert S.colour_by_system(f) == {"SA-1 Supply Air": 0, "EA-1 Exhaust Air": 0}  # nothing to change
    # the element colour wins over the type's material colour
    shape = ifcopenshell.geom.create_shape(ifcopenshell.geom.settings(), els[2])
    rgb = tuple(round(c, 2) for c in shape.geometry.materials[0].diffuse.components)
    assert rgb == tuple(round(c, 2) for c in S.default_colour("SA-1 Supply Air"))


def test_default_colours():
    assert S.default_colour("SA-1 Supply Air") == (0.35, 0.65, 1.00)
    assert S.default_colour("EA-2") == (1.00, 0.80, 0.20)
    assert S.default_colour("FP-1 Fire Protection Water") == (0.90, 0.15, 0.15)
    assert S.default_colour("Something") == S.default_colour("Something")
