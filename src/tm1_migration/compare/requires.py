"""What an object needs on the Target before it can be deployed (George, 2026-12-16):

    cube     its dimensions                     rules   its cube
    view     its cube and the public subsets its axes name
    subset   its dimension                      chore   its processes
    control cubes their parent: }CellSecurity_X, }PickList_X, }CubeDrill_X, }SecurityOverlayGlobal_X need cube X;
             }ElementAttributes_D and }ElementSecurity_D need dimension D

Dimensions whose names start with } (such as }CubeDrillString or }Cubes) are made by TM1 itself, never deployed.
"""

from __future__ import annotations

from typing import Any

from ..tm1.objects import Ref

CUBE_CONTROL = ("}CellSecurity_", "}PickList_", "}CubeDrill_", "}SecurityOverlayGlobal_")
DIM_CONTROL = ("}ElementAttributes_", "}ElementSecurity_")


def control_parent(cube: str) -> Ref | None:
    """The object a control cube belongs to, or None for a model cube."""
    for p in CUBE_CONTROL:
        if cube.startswith(p) and len(cube) > len(p):
            rest = cube[len(p):]
            return Ref.cube(rest)
    for p in DIM_CONTROL:
        if cube.startswith(p) and len(cube) > len(p):
            return Ref.dim(cube[len(p):])
    return None


def requirements(ref: Ref, body: dict[str, Any] | None) -> list[Ref]:
    b = body or {}
    out: list[Ref] = []
    if ref.type == "cube":
        parent = control_parent(ref.parts[0])
        if parent is not None:
            out.append(parent)
        out += [Ref.dim(d) for d in b.get("Dimensions", []) if d.lower() != "sandboxes"]
    elif ref.type == "rules":
        out.append(Ref.cube(ref.parts[0]))
    elif ref.type == "view":
        out.append(Ref.cube(ref.parts[0]))
        for axis in ("Columns", "Rows", "Titles"):
            for a in b.get(axis) or []:
                if a.get("Subset") and a.get("Dimension"):
                    out.append(Ref.subset(a["Dimension"], a.get("Hierarchy") or a["Dimension"], a["Subset"]))
    elif ref.type == "subset":
        out.append(Ref.dim(ref.parts[0]))
    elif ref.type == "chore":
        out += [Ref.process(t["Process"]) for t in b.get("Tasks") or [] if t.get("Process")]
    seen: set[str] = set()
    uniq = []
    for r in out:
        if r.key.lower() not in seen and r != ref:
            seen.add(r.key.lower())
            uniq.append(r)
    return uniq


def made_by_tm1(ref: Ref) -> bool:
    """Control dimensions (}Cubes, }CubeDrillString, ...) and }ElementAttributes_ cubes: TM1 makes these itself."""
    if ref.type == "dim" and ref.parts[0].startswith("}"):
        return True
    return ref.type == "cube" and ref.parts[0].startswith("}ElementAttributes_")
