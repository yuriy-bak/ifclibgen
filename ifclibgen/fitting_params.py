"""Settings of standard duct fittings: factory values, project defaults, per-fitting overrides.

A project keeps its defaults (a dict of groups, see FACTORY); a fitting keeps only the
values that were set on it by hand (its overrides). The effective value is the override,
else the project default, else the factory value. All lengths in millimetres.

Bend radius can be given as the inner, centre-line or outer radius; the geometry uses
the centre-line one: centre = inner + W/2 = outer - W/2, W = the width that turns.
"""

import copy
import math

from . import fittings

RADIUS_REFS = ("Inner", "Centre", "Outer")

FACTORY = {
    # radius: Radius (mm) if > 0, else RadiusFactor × W; both measured as RadiusRef
    "BendRect": {"RadiusRef": "Centre", "RadiusFactor": 1.0, "Radius": 0.0, "Collar": fittings.COLLAR},
    "BendRound": {"RadiusRef": "Centre", "RadiusFactor": 1.0, "Radius": 0.0, "Collar": fittings.COLLAR},
    # main: the opening plus MainCollar each side, at least MainLength; branch: BranchCollar past the main
    "Tee": {"MainCollar": fittings.COLLAR, "BranchCollar": fittings.COLLAR, "MainLength": 0.0},
    "Tap": {"Collar": fittings.COLLAR},
    # length: Length if > 0, else LengthFactor × the larger change of size, at least MinLength
    "Transition": {"LengthFactor": 1.5, "MinLength": 150.0, "Length": 0.0},
}

LABELS = {"BendRect": "Bend Rect", "BendRound": "Bend Round", "Tee": "Tee", "Tap": "Tap",
          "Transition": "Transition"}


def group(kind, section=None):
    """Settings group of a fitting kind (BEND, TEE, TAP, TRANSITION, CAP)."""
    if kind == "BEND":
        return "BendRound" if section is not None and section.shape == "round" else "BendRect"
    return {"TEE": "Tee", "TAP": "Tap", "TRANSITION": "Transition"}.get(kind)


def merged(defaults=None):
    """Factory values updated by the project's defaults (unknown keys are dropped)."""
    out = copy.deepcopy(FACTORY)
    for g, values in (defaults or {}).items():
        if g in out and isinstance(values, dict):
            for k, v in values.items():
                if k in out[g]:
                    out[g][k] = type(out[g][k])(v)
    return out


def effective(grp, defaults=None, overrides=None):
    """Values of one group for a fitting: its overrides over the project defaults."""
    values = dict(merged(defaults)[grp])
    for k, v in (overrides or {}).items():
        if k in values:
            values[k] = type(values[k])(v)
    return values


def centre_radius(ref, r, width):
    return {"Inner": r + width / 2, "Outer": r - width / 2}.get(ref, r)


def radius_as(ref, centre, width):
    return {"Inner": centre - width / 2, "Outer": centre + width / 2}.get(ref, centre)


def bend_radius(values, width):
    """Centre-line radius (mm) from bend values, for the width that turns."""
    r = values["Radius"] if values["Radius"] > 0 else values["RadiusFactor"] * width
    centre = centre_radius(values["RadiusRef"], r, width)
    if centre < width / 2 - 1e-6:
        raise ValueError(f"bend radius too small: inner radius {centre - width / 2:.0f} mm")
    return centre


def transition_length(values, inlet, outlet, offset_w=0.0, offset_h=0.0):
    if values["Length"] > 0:
        return values["Length"]
    change = max(abs(inlet.width - outlet.width) + abs(offset_w), abs(inlet.height - outlet.height) + abs(offset_h))
    return max(values["MinLength"], round(values["LengthFactor"] * change / 10) * 10)


# --------------------------------------------------------------------------
# packages from settings

def bend(section, angle, defaults=None, overrides=None):
    """section: oriented so that its width is the side that turns."""
    v = effective(group("BEND", section), defaults, overrides)
    return fittings.bend(section, angle, radius=bend_radius(v, section.width), collar=v["Collar"])


def tee(main, branch, angle, offset=0.0, defaults=None, overrides=None):
    v = effective("Tee", defaults, overrides)
    return fittings.tee(main, branch, angle, offset=offset, collar=v["MainCollar"],
                        branch_collar=v["BranchCollar"], main_length=v["MainLength"] or None)


def tap(main, branch, angle, defaults=None, overrides=None):
    v = effective("Tap", defaults, overrides)
    return fittings.tap(main, branch, angle, collar=v["Collar"])


def transition(inlet, outlet, offset_w=0.0, offset_h=0.0, defaults=None, overrides=None):
    v = effective("Transition", defaults, overrides)
    length = transition_length(v, inlet, outlet, offset_w, offset_h)
    return fittings.transition(inlet, outlet, length, offset_w, offset_h)


def round_angle(deg):
    """Angles from a model: to 0.5° (avoids 89.9999° types)."""
    return round(float(deg) * 2) / 2


def tangent(centre_radius_mm, angle):
    """Distance from the corner of the run to the start of the bend's arc."""
    return centre_radius_mm * math.tan(math.radians(angle) / 2)
