"""Object references: one string key per TM1 object, used by the tree, the cache, dependencies, compare and packages.

    cube:Sales                  rules:Sales                 view:Sales/Default
    dim:Region                  subset:Region/Region/All    process:D-Sales Load
    chore:Nightly

A dimension object holds all its hierarchies, elements, edges, attribute definitions and attribute values, so
"elements" and "attributes" are not separate objects. Names may contain '/', so the parts are kept in a tuple
and the key is only for display and storage.
"""

from __future__ import annotations

from dataclasses import dataclass

TYPES = ("cube", "rules", "view", "dim", "subset", "process", "chore")
TYPE_LABELS = {"cube": "Cube", "rules": "Rules", "view": "View", "dim": "Dimension", "subset": "Subset",
               "process": "Process", "chore": "Chore"}
# The order a package lists types in (and, in Phase 2, deploys them in, rules after cubes and processes).
TYPE_ORDER = {"dim": 0, "subset": 1, "cube": 2, "view": 3, "process": 4, "rules": 5, "chore": 6}
SEP = "␟"  # unit separator used inside keys so names with '/' survive


@dataclass(frozen=True, order=True)
class Ref:
    type: str
    parts: tuple[str, ...]

    def __post_init__(self) -> None:
        if self.type not in TYPES:
            raise ValueError(f"unknown object type {self.type!r}")

    # ------------------------------------------------------------------ constructors
    @staticmethod
    def cube(name: str) -> Ref:
        return Ref("cube", (name,))

    @staticmethod
    def rules(cube: str) -> Ref:
        return Ref("rules", (cube,))

    @staticmethod
    def view(cube: str, name: str) -> Ref:
        return Ref("view", (cube, name))

    @staticmethod
    def dim(name: str) -> Ref:
        return Ref("dim", (name,))

    @staticmethod
    def subset(dim: str, hier: str, name: str) -> Ref:
        return Ref("subset", (dim, hier or dim, name))

    @staticmethod
    def process(name: str) -> Ref:
        return Ref("process", (name,))

    @staticmethod
    def chore(name: str) -> Ref:
        return Ref("chore", (name,))

    # ------------------------------------------------------------------ text forms
    @property
    def key(self) -> str:
        """Stable storage key, e.g. 'view:Sales␟Default'."""
        return f"{self.type}:{SEP.join(self.parts)}"

    @staticmethod
    def parse(key: str) -> Ref:
        t, _, rest = key.partition(":")
        return Ref(t, tuple(rest.split(SEP)))

    @property
    def name(self) -> str:
        """The object's own name (the last part)."""
        return self.parts[-1]

    @property
    def label(self) -> str:
        """Readable name: 'Sales / Default', 'Region / All' (hierarchy shown only when it differs)."""
        if self.type == "subset":
            d, h, n = self.parts
            return f"{d}:{h} / {n}" if h.lower() != d.lower() else f"{d} / {n}"
        return " / ".join(self.parts)

    @property
    def type_label(self) -> str:
        return TYPE_LABELS[self.type]

    @property
    def is_control(self) -> bool:
        """Control objects start with '}' (the cube or dimension they belong to, for views, rules, subsets)."""
        return any(p.startswith("}") for p in self.parts[:1]) or self.parts[-1].startswith("}")

    def __str__(self) -> str:
        return f"{self.type_label} {self.label}"


def sort_key(r: Ref) -> tuple:
    return (TYPE_ORDER.get(r.type, 9), tuple(p.lower() for p in r.parts))


def safe_filename(name: str) -> str:
    """A file name that Windows accepts, reversible enough to read: forbidden characters become %XX."""
    out = []
    for ch in name:
        if ch in '<>:"/\\|?*%' or ord(ch) < 32:
            out.append(f"%{ord(ch):02X}")
        else:
            out.append(ch)
    s = "".join(out)
    if s.endswith((" ", ".")):
        s = s[:-1] + f"%{ord(s[-1]):02X}"
    if s.upper().split(".")[0] in {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
                                   *(f"LPT{i}" for i in range(1, 10))}:
        s = "_" + s
    return s or "_"


def rel_path(r: Ref) -> str:
    """Relative path for an object's JSON in the cache or a package, e.g. 'view/Sales/Default'."""
    return "/".join([r.type, *(safe_filename(p) for p in r.parts)])
