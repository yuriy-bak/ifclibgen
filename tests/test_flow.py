"""Flow direction: set from a start, reverse, check, plan arrows."""

import numpy as np
import pytest

import ifcopenshell
import ifcopenshell.api
import ifcopenshell.util.representation
import ifcopenshell.util.system

from ifclibgen import flow as FL


class Net:
    """A file in millimetres with duct segments joined by ports."""

    def __init__(self):
        f = self.f = ifcopenshell.api.run("project.create_file", version="IFC4")
        run = self.run = lambda cmd, **kw: ifcopenshell.api.run(cmd, f, **kw)
        run("root.create_entity", ifc_class="IfcProject", name="P")
        run("unit.assign_unit", length={"is_metric": True, "raw": "MILLIMETRES"})
        model = run("context.add_context", context_type="Model")
        self.body = run("context.add_context", context_type="Model", context_identifier="Body",
                        target_view="MODEL_VIEW", parent=model)

    def _place(self, product, origin, z=(0, 0, 1), x=(1, 0, 0)):
        m = np.eye(4)
        z = np.asarray(z, float) / np.linalg.norm(z)
        x = np.asarray(x, float)
        if abs(x.dot(z)) > 0.99:
            x = np.array([0, 0, 1.0])
        x = x - z * x.dot(z)
        x /= np.linalg.norm(x)
        f = self.f
        product.ObjectPlacement = f.createIfcLocalPlacement(None, f.createIfcAxis2Placement3D(
            f.createIfcCartesianPoint([float(c) for c in origin]),
            f.createIfcDirection([float(c) for c in z]), f.createIfcDirection([float(c) for c in x])))

    def element(self, cls, points, origin=None, z=(0, 0, 1)):
        e = self.run("root.create_entity", ifc_class=cls)
        self._place(e, points[0] if origin is None else origin, z)
        for pt in points:
            p = self.run("system.add_port", element=e)
            p.FlowDirection = "NOTDEFINED"
            self._place(p, pt)
        return e

    def seg(self, a, b):
        d = np.subtract(b, a)
        return self.element("IfcDuctSegment", [a, b], z=d)

    def join(self, a, b):
        """Connect the nearest ports of two elements."""
        best = min(((p, q) for p in FL.ports(a) for q in FL.ports(b)),
                   key=lambda pq: np.linalg.norm(FL.port_point(pq[0]) - FL.port_point(pq[1])))
        self.run("system.connect_port", port1=best[0], port2=best[1], direction="NOTDEFINED")

    def system(self, name, members, predefined=None):
        s = self.run("system.add_system", ifc_class="IfcDistributionSystem")
        s.Name = name
        if predefined:
            s.PredefinedType = predefined
        self.run("system.assign_system", products=members, system=s)
        return s

    def vfl_type(self, after=None):
        t = self.run("root.create_entity", ifc_class="IfcAirTerminalBoxType", name="VFL 100")
        if after is not None:
            ps = self.run("pset.add_pset", product=t, name="LibGen_Parameters")
            self.run("pset.edit_pset", pset=ps, properties={"Source": "x/vfl", "after": float(after), "D": 100.0})
            ps = self.run("pset.add_pset", product=t, name="LibGen_Installation")
            self.run("pset.edit_pset", pset=ps, properties={"SideParam": "after", "SideMatch": "D"})
        for name, x, d in (("Inlet", 0, "SINK"), ("Outlet", 300, "SOURCE")):
            p = self.run("root.create_entity", ifc_class="IfcDistributionPort")
            p.Name, p.FlowDirection = name, d
            self.run("nest.assign_object", related_objects=[p], relating_object=t)
            self._place(p, (x, 0, 0), z=(1 if x else -1, 0, 0))
        return t

    def vfl(self, t, at, forward=True):
        """An occurrence along X at `at` (inlet at `at` if forward, else turned round)."""
        e = self.run("root.create_entity", ifc_class="IfcAirTerminalBox")
        self.run("type.assign_type", related_objects=[e], relating_type=t)
        x0 = np.asarray(at, float)
        m = np.eye(4)
        if not forward:
            m[:3, 0], m[:3, 1] = (-1, 0, 0), (0, -1, 0)
            x0 = x0 + (300, 0, 0)
        m[:3, 3] = x0
        self.run("geometry.edit_object_placement", product=e, matrix=m.copy(), is_si=False)
        for x, zx in ((0, -1), (300, 1)):
            p = self.run("system.add_port", element=e)
            w = m @ np.array([x, 0, 0, 1.0])
            zz = m[:3, :3] @ np.array([zx, 0, 0.0])
            self._place(p, w[:3], z=zz)
        return e


def tree():
    """A ── B ──┬── C            supply from A's open end
                └── D ── term"""
    n = Net()
    A = n.seg((0, 0, 0), (2000, 0, 0))
    B = n.element("IfcDuctFitting", [(2000, 0, 0), (2500, 0, 0), (2250, -250, 0)], z=(1, 0, 0))
    C = n.seg((2500, 0, 0), (4000, 0, 0))
    D = n.seg((2250, -250, 0), (2250, -2000, 0))
    T = n.element("IfcAirTerminal", [(2250, -2000, 0)])
    for a, b in ((A, B), (B, C), (B, D), (D, T)):
        n.join(a, b)
    s = n.system("SA-1 Supply Air", [A, B, C, D, T])
    return n, s, A, B, C, D, T


def dirs(e):
    return [p.FlowDirection for p in sorted(FL.ports(e), key=lambda p: p.id())]


def test_orient_from_open_end():
    n, s, A, B, C, D, T = tree()
    FL.orient(n.f, A, FL.FROM)
    assert dirs(A) == ["SINK", "SOURCE"]  # free start end: air comes in
    assert dirs(B) == ["SINK", "SOURCE", "SOURCE"]  # a split
    assert dirs(C) == ["SINK", "SOURCE"]
    assert dirs(D) == ["SINK", "SOURCE"]
    assert dirs(T) == ["SINK"]
    assert FL.check_system(s) == []
    assert FL.stored_start(n.f, s)[0] == A


def test_orient_to_terminal_is_exhaust_merge():
    n, s, A, B, C, D, T = tree()
    FL.orient(n.f, A, FL.TO)
    assert dirs(B) == ["SOURCE", "SINK", "SINK"]  # a merge
    assert dirs(T) == ["SOURCE"]
    assert FL.check_system(s) == []


def test_auto_start_by_system_kind():
    n, s, A, *_ = tree()
    # two open ends (A start, C end): ambiguous
    with pytest.raises(ValueError):
        FL.auto_start(n.f, s)
    C = _[1]
    cap = n.element("IfcDuctFitting", [(4000, 0, 0)])
    n.join(C, cap)
    n.run("system.assign_system", products=[cap], system=s)
    e, p, mode = FL.auto_start(n.f, s)
    assert e == A and mode == FL.FROM
    s.Name = "EA-1 Exhaust Air"
    assert FL.auto_start(n.f, s)[2] == FL.TO


def test_reverse_branch_and_check():
    n, s, A, B, C, D, T = tree()
    FL.orient(n.f, A, FL.FROM)
    branch, _ = FL.reverse_branch(D)
    assert set(branch) == {D, T}
    assert dirs(D) == ["SOURCE", "SINK"] and dirs(T) == ["SOURCE"]
    assert dirs(B)[2] == "SINK"  # the tee takes the branch in now
    assert FL.check_system(s) == []
    FL.reverse([C])
    kinds = {(i.element, i.kind) for i in FL.check_system(s)}
    assert (B, "collide") in kinds or (C, "collide") in kinds


def test_reverse_run_takes_fittings_between():
    n = Net()
    a = n.seg((0, 0, 0), (1000, 0, 0))
    bend = n.element("IfcDuctFitting", [(1000, 0, 0), (1200, 200, 0)], z=(1, 0, 0))
    b = n.seg((1200, 200, 0), (1200, 1200, 0))
    n.join(a, bend), n.join(bend, b)
    FL.orient(n.f, a, FL.FROM, remember=False)
    FL.reverse([a, b])
    assert dirs(bend) == ["SOURCE", "SINK"]
    assert FL.check([a, bend, b]) == []


def test_directed_product_backwards_and_fix():
    n = Net()
    t = n.vfl_type()
    a = n.seg((-1000, 0, 0), (0, 0, 0))
    v = n.vfl(t, (0, 0, 0), forward=False)
    b = n.seg((300, 0, 0), (1300, 0, 0))
    n.join(a, v), n.join(v, b)
    s = n.system("SA-2", [a, v, b])
    FL.orient(n.f, a, FL.FROM)
    assert FL.check([b]) == []
    issues = FL.check_system(s)
    assert [(i.element, i.kind) for i in issues] == [(v, "backwards")]
    # the caller turns it round (Blender: Reverse); here: a forward one in its place
    v2 = n.vfl(t, (0, 0, 0), forward=True)
    assert set(FL.roles(v2).values()) == {"SINK", "SOURCE"}


def test_refresh_fills_new_elements_only():
    n, s, A, B, C, D, T = tree()
    FL.orient(n.f, A, FL.FROM)
    FL.reverse_branch(D)  # a manual choice that refresh must keep
    E = n.seg((4000, 0, 0), (5000, 0, 0))
    n.join(C, E)
    n.run("system.assign_system", products=[E], system=s)
    FL.refresh(n.f, s)
    assert dirs(E) == ["SINK", "SOURCE"]
    assert dirs(D) == ["SOURCE", "SINK"]


def test_sync_after_turn():
    n, s, A, B, C, D, T = tree()
    FL.orient(n.f, A, FL.FROM)
    for p in FL.ports(C):
        p.FlowDirection = "NOTDEFINED"
    FL.sync(C)
    assert dirs(C) == ["SINK", "SOURCE"]


def _drawing(n):
    d = n.run("root.create_entity", ifc_class="IfcAnnotation", name="PLAN")
    d.ObjectType = "DRAWING"
    g = n.run("group.add_group", name="PLAN")
    g.ObjectType = "DRAWING"
    n.run("group.assign_group", group=g, products=[d])
    return d


def test_plan_arrows():
    n, s, A, B, C, D, T = tree()
    FL.orient(n.f, A, FL.FROM)
    d = _drawing(n)
    made, removed = FL.add_drawing_arrows(n.f, d, [A, B, C, D])
    assert len(made) == 3 and removed == []  # segments only, the tee has none
    by = FL.arrow_annotations(n.f, d)
    assert set(by) == {A.GlobalId, C.GlobalId, D.GlobalId}
    a = by[A.GlobalId][0]
    rep = a.Representation.Representations[0]
    assert rep.ContextOfItems.ContextType == "Plan" and rep.ContextOfItems.TargetView == "PLAN_VIEW"
    shaft = rep.Items[0].Points.CoordList
    assert shaft[1][0] > shaft[0][0]  # A runs along +X, the air too
    FL.reverse([A])
    changed, gone = FL.update_arrows(n.f, [A])
    assert changed == [a] and gone == []
    shaft = a.Representation.Representations[0].Items[0].Points.CoordList
    assert shaft[1][0] < shaft[0][0]
    made2, removed2 = FL.add_drawing_arrows(n.f, d, [A, C])
    assert len(made2) == 2 and len(removed2) == 3
    assert FL.remove_drawing_arrows(n.f, d) == 2
    assert FL.arrow_annotations(n.f) == {}
    vertical = n.seg((0, 0, 0), (0, 0, 3000))
    FL.orient(n.f, vertical, FL.FROM, remember=False)
    assert FL.add_drawing_arrows(n.f, d, [vertical])[0] == []


def _branch(t):
    """main ── tee ── a ── VFL(t) ── b ── terminal"""
    n = Net()
    m = n.seg((-2000, 0, 0), (-1000, 0, 0))
    tee = n.element("IfcDuctFitting", [(-1000, 0, 0), (-1000, 1000, 0), (-1000, -1000, 0)], z=(1, 0, 0))
    a = n.seg((-1000, 0, 0), (0, 0, 0))
    v = n.vfl(n.vfl_type(after=t), (0, 0, 0))
    b = n.seg((300, 0, 0), (1300, 0, 0))
    term = n.element("IfcAirTerminal", [(1300, 0, 0)])
    for x, y in ((m, tee), (tee, a), (a, v), (v, b), (b, term)):
        n.join(x, y)
    return n, v


def test_device_side_toward_main():
    n = Net()
    t0, t1 = n.vfl_type(after=0), n.vfl_type(after=1)
    assert FL.side_sibling(t0, [t0, t1]) == t1 and FL.side_sibling(t1, [t0, t1]) == t0
    n, v = _branch(0)
    assert FL.toward(FL.main_port(v)) == "main"
    assert FL.device_toward_main(v) is True  # body at the Inlet, the Inlet faces the tee
    n, v = _branch(1)
    assert FL.device_toward_main(v) is False  # body at the Outlet, toward the terminal


def unit(n):
    """A unit along X: Extract in at x=0 (SINK), Supply out at x=1000 (SOURCE), in its type."""
    t = n.run("root.create_entity", ifc_class="IfcUnitaryEquipmentType", name="AHU")
    for name, x, d in (("Extract", 0, "SINK"), ("Supply", 1000, "SOURCE")):
        p = n.run("root.create_entity", ifc_class="IfcDistributionPort")
        p.Name, p.FlowDirection = name, d
        n.run("nest.assign_object", related_objects=[p], relating_object=t)
        n._place(p, (x, 0, 0), z=(1 if x else -1, 0, 0))
    e = n.run("root.create_entity", ifc_class="IfcUnitaryEquipment")
    n.run("type.assign_type", related_objects=[e], relating_type=t)
    n._place(e, (0, 0, 0))
    for x in (0, 1000):
        p = n.run("system.add_port", element=e)
        p.FlowDirection = "NOTDEFINED"
        n._place(p, (x, 0, 0), z=(1 if x else -1, 0, 0))
    return e


def test_orient_by_ports_sets_every_network():
    n = Net()
    u = unit(n)
    ea1, ea2 = n.seg((-1000, 0, 0), (0, 0, 0)), n.seg((-2000, 0, 0), (-1000, 0, 0))
    sa = n.seg((1000, 0, 0), (2000, 0, 0))
    for a, b in ((u, ea1), (ea1, ea2), (u, sa)):
        n.join(a, b)
    se = n.system("EA-1 Extract Air", [ea1, ea2, u], "EXHAUST")
    ss = n.system("SA-1 Supply Air", [sa, u], "VENTILATION")
    # a wrong start before: air pushed away from the unit into the extract duct
    FL.orient(n.f, ea1, FL.FROM, port=next(p for p in FL.ports(ea1) if FL.port_element(FL.partner(p)) == u))
    assert FL.check([u, ea1, ea2, sa])
    FL.orient(n.f, u, FL.PORTS)
    assert FL.check([u, ea1, ea2, sa]) == []
    # air goes from the far extract end to the unit and away from it in the supply duct
    far = next(p for p in FL.ports(ea2) if FL.partner(p) is None)
    assert far.FlowDirection == "SINK"
    assert [p.FlowDirection for p in FL.ports(sa) if FL.partner(p) is None] == ["SOURCE"]
    for s in (se, ss):
        assert FL.stored_start(n.f, s)[2] == FL.PORTS
    term = n.element("IfcAirTerminal", [(2000, 0, 0)])
    n.join(sa, term)
    n.run("system.assign_system", products=[term], system=ss)
    assert FL.auto_start(n.f, ss)[:3:2] == (u, FL.PORTS)


def test_orient_by_ports_needs_a_directed_product():
    n, s, A, B, C, D, T = tree()
    with pytest.raises(ValueError):
        FL.orient(n.f, B, FL.PORTS)
