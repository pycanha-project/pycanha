"""The submodels of a ``.d``, ``.TMD`` or ``.erg`` file, flattened into its main model.

The number that ``flatten=`` gives for a submodel is added to the numbers of its
nodes, and the names of its constants and arrays start with its own. In a
submodel ``CTR`` with the number 10_000_000, ::

    GL(100, 101) = 0.2 * CNDFN1(T100, T101, k_Al, 1);

becomes this conductor of the main model::

    GL(10000100, 10000101) = 0.2 * CNDFN1(T10000100, T10000101, CTR__k_Al, 1);

:class:`~pycanha.io.esatan_reader.ESATANReader` reads the result as any other
deck. For a deck, this module only works on the text: it divides it into its models,
and finds the submodel that each reference names. For a ``.TMD`` file, it gives the
new number of each node. The reader of ``.erg`` files changes the numbers itself, and
takes from here the checks of ``flatten``.

TODO(submodels): remove this module and the ``flatten`` options when the readers
make real submodels.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from numbers import Integral
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

import h5py
import numpy as np

from pycanha import log
from pycanha.io.esatan.attributes import ESATAN_NODE_ATTRS
from pycanha.io.esatan.errors import EsatanParseError

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = ["DeckModel", "FlatDeck", "checked_offsets", "flat_tmd_numbers", "split_models"]

# Between the names of the submodels, and before the one of a constant or an array.
_SEPARATOR: Final[str] = "__"
# How many conductors a log record names before it says "...".
_SHOWN: Final[int] = 5

# The lines that begin, end or fill a model.
_MODEL_LINE_RE = re.compile(
    r"^[ \t]*\$(MODEL|ENDMODEL|ELEMENT|EXTERNAL|REPEAT|VIRTUAL)\b[ \t]*([^\n#]*)", re.MULTILINE
)
_MODEL_HEADER_RE = re.compile(r"([A-Za-z_]\w*)(.*)")
_VIRTUAL_OPTION_RE = re.compile(r",\s*VIRTUAL\s*(?:,|$)", re.IGNORECASE)

_NODE: Final[str] = r"\s*((?:\w+\s*:\s*)*)(\w+)\s*"
# A conductor, ``GL(1, SUB:2)`` or ``GL:SUB:(1, 2)``, with its value when it is defined there.
_CONDUCTOR_RE = re.compile(
    rf"\b(G[LRFVP]|M)\s*:?((?:\s*\w+\s*:)*)\s*\({_NODE},{_NODE}(,\s*\w+\s*)?\)(\s*=(?!=)[^;]*)?"
)
# A name, or a path of names and a number (``T:SUB:1``), and what tells a function
# or an entity being set. Strings, units, numbers and keywords are matched apart,
# so that nothing in them is taken as a name.
_NAME_RE = re.compile(
    r"'[^']*'|\"[^\"]*\"|\[[^\]]*\]|(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?|\$\w+"
    r"|\b(?:REAL|INTEGER|CHARACTER)\s*\*"
    r"|([A-Za-z_]\w*(?:\s*:\s*\w+)*)(\s*(?:\(|=(?!=)))?"
)
_NODE_ENTITIES: Final[frozenset[str]] = frozenset({*ESATAN_NODE_ATTRS, "QAI", "QEI", "QSI"})
_ENTITY_RE = re.compile(rf"({'|'.join(_NODE_ENTITIES)})(\d+)", re.IGNORECASE)
# The names that are the same in every model: the control constants of the whole
# deck, and an undefined value.
_COMMON_NAMES: Final[frozenset[str]] = frozenset({"TABS", "STEFAN", "U"})


def checked_offsets(flatten: Mapping[str, int]) -> dict[str, int]:
    """The numbers of ``flatten``, by name in upper case; raises ``ValueError`` for a wrong one."""
    offsets: dict[str, int] = {}
    for name, offset in flatten.items():
        if isinstance(offset, bool) or not isinstance(offset, Integral) or offset < 0:
            msg = f"flatten: the number of {name} must be a whole number, 0 or more, not {offset!r}"
            raise ValueError(msg)
        if name.upper() in offsets:
            msg = f"flatten has two numbers for the submodel {name}"
            raise ValueError(msg)
        offsets[name.upper()] = int(offset)
    return offsets


@dataclass
class DeckModel:
    """The main model of a deck, whose path is empty, or one of its submodels."""

    path: tuple[str, ...]
    # The rest of its $MODEL line, and what it has outside its own submodels.
    options: str = ""
    text: str = ""
    # A template, which is not in the solution, or a copy that cannot be read.
    virtual: bool = False
    left_out: bool = False
    # What is added to its node numbers; None when flatten= does not say it.
    offset: int | None = 0
    # Its blocks, the numbers of its nodes, its constants and arrays (each name by
    # the same one in upper case), and its local constants with their values.
    blocks: dict[str, list[str]] = field(default_factory=dict)
    nodes: list[int] = field(default_factory=list)
    names: dict[str, str] = field(default_factory=dict)
    local_constants: dict[str, str] = field(default_factory=dict)

    @property
    def name(self) -> str:
        """Its name in ``flatten=``: ``BOX__INNER``."""
        return _SEPARATOR.join(self.path)

    @property
    def key(self) -> tuple[str, ...]:
        return tuple(name.upper() for name in self.path)

    def flat_name(self, name: str) -> str:
        """The name that one of its constants or arrays has in the main model."""
        return _SEPARATOR.join((*self.path, name))

    def called(self, item: object) -> str:
        """``item`` of this model, for a message."""
        return ":".join((*self.path, str(item))) if self.path else f"{item} of the main model"


def _find(
    models: list[DeckModel], scope: tuple[str, ...], path: tuple[str, ...]
) -> DeckModel | None:
    """The submodel inside ``scope`` that ``path`` names, both in upper case, if it can be read.

    The last names of a submodel are enough (``INNER`` for ``BOX:INNER``) when only
    one ends with them, or when they are the whole path.
    """
    size = len(scope)
    inside = [model for model in models if len(model.path) > size and model.key[:size] == scope]
    found = [model for model in inside if model.key[size:] == path] or [
        model for model in inside if model.key[size:][-len(path) :] == path
    ]
    return found[0] if len(found) == 1 and not found[0].left_out else None


def split_models(text: str, source: str) -> list[DeckModel]:
    """The models of a deck in the order in which they end, so the main one is the last.

    A copy of an earlier submodel (``$REPEAT``) has the text of that one. The other
    copies are left out, and the virtual models are not given.
    """
    models: list[DeckModel] = []
    # The models that have not ended yet.
    begun: list[DeckModel] = []
    position = 0
    for line in _MODEL_LINE_RE.finditer(text):
        keyword, rest = line.group(1), line.group(2).strip()
        if begun:
            begun[-1].text += text[position : line.start()]
        elif models or keyword != "MODEL":
            msg = f"{source}: there is a ${keyword} outside the main model"
            raise EsatanParseError(msg)
        position = line.end()
        if keyword == "MODEL":
            begun.append(_begin_model(rest, begun, models, source))
        elif keyword == "ENDMODEL":
            model = begun.pop()
            if not model.virtual:
                models.append(model)
        else:
            _copy_model(keyword, rest, begun[-1], models, source)
    if begun:
        msg = f"{source}: an $ENDMODEL is missing, the main model does not end"
        raise EsatanParseError(msg)
    return models


def _begin_model(
    header: str, begun: list[DeckModel], models: list[DeckModel], source: str
) -> DeckModel:
    match = _MODEL_HEADER_RE.match(header)
    if match is None:
        msg = f"{source}: $MODEL {header!r} has no name"
        raise EsatanParseError(msg)
    name, options = match.groups()
    if not begun:
        return DeckModel((), options)
    virtual = begun[-1].virtual or _VIRTUAL_OPTION_RE.search(options) is not None
    model = DeckModel((*begun[-1].path, name), options, virtual=virtual)
    if not virtual and any(other.name.upper() == model.name.upper() for other in models):
        msg = f"{source}: two submodels would be called {model.name}"
        raise EsatanParseError(msg)
    return model


def _copy_model(
    keyword: str, name: str, model: DeckModel, models: list[DeckModel], source: str
) -> None:
    """Make ``model`` the copy that ``$REPEAT name`` asks for, or leave it out."""
    if not model.path:
        msg = f"{source}: ${keyword} defines the main model as a copy of another one"
        raise EsatanParseError(msg)
    original: DeckModel | None = None
    if keyword == "REPEAT":
        path = tuple(part.strip().upper() for part in name.split(":"))
        # The one meant is looked for from the model that has the copy outwards.
        for depth in range(len(model.path) - 1, -1, -1):
            original = original or _find(models, model.key[:depth], path)
    if original is None:
        model.left_out = True
        if not model.virtual:
            log.error(
                f"{source}: the submodel {model.name} (${keyword} {name}) is a copy that cannot be "
                "read; it is left out, with the conductors and the expressions that use it"
            )
        return
    size = len(original.path)
    model.options, model.text = original.options, original.text
    models.extend(
        DeckModel(
            (*model.path, *inner.path[size:]), inner.options, inner.text, left_out=inner.left_out
        )
        for inner in list(models)
        if len(inner.path) > size and inner.key[:size] == original.key
    )


class FlatDeck:
    """The models of a deck, and what each thing they name is called in the main model."""

    def __init__(self, models: list[DeckModel], offsets: dict[str, int]) -> None:
        self.main = models[-1]
        # Those that are read, each one after the ones inside it.
        self.submodels = [model for model in models[:-1] if not model.left_out]
        self._all_submodels = models[:-1]
        # The offset for each path of names, as it is written in each model:
        # there can be millions of conductors between a few submodels.
        self._offsets: dict[tuple[tuple[str, ...], str], int | None] = {}
        for model in self._all_submodels:
            model.offset = offsets.get(model.name.upper())

    def check(self) -> None:
        """Raise ``ValueError`` when a number is missing, or two nodes or names would be one."""
        read = [*self.submodels, self.main]
        missing = [model.name for model in read if model.nodes and model.offset is None]
        if missing:
            msg = (
                f"flatten has no number for {', '.join(missing)}: each submodel with nodes "
                "needs the one to add to their numbers"
            )
            raise ValueError(msg)
        flat_items: dict[int | str, tuple[DeckModel, int | str]] = {}
        for model in read:
            items: list[tuple[int | str, int | str]] = [
                *((node + (model.offset or 0), node) for node in model.nodes),
                *((model.flat_name(name).upper(), name) for name in model.names.values()),
            ]
            for flat_item, item in items:
                other, other_item = flat_items.setdefault(flat_item, (model, item))
                if other is not model:
                    kind = "node " if isinstance(flat_item, int) else ""
                    msg = (
                        f"flatten: {other.called(other_item)} and {model.called(item)} would both "
                        f"be {kind}{flat_item}"
                    )
                    raise ValueError(msg)

    # ------------------------------------------------------------ references

    def _submodel(self, scope: DeckModel, path: list[str]) -> DeckModel | None:
        """The model that ``path`` names in ``scope``, or ``None`` when it is not read."""
        if not path:
            return scope
        # A character local constant can stand for a name.
        names = (scope.local_constants.get(name, name).strip("'") for name in path)
        return _find(self._all_submodels, scope.key, tuple(name.upper() for name in names))

    def _node(self, scope: DeckModel, path: str, number: str) -> int | None:
        """The flat number of the node ``number`` of the submodel ``path`` (``A:B:``)."""
        number = scope.local_constants.get(number, number)
        key = (scope.path, path)
        if key not in self._offsets:
            names = [name.strip() for name in path.split(":")]
            model = self._submodel(scope, [name for name in names if name])
            self._offsets[key] = None if model is None else model.offset
        offset = self._offsets[key]
        return None if offset is None or not number.isdigit() else int(number) + offset

    def _reference(self, scope: DeckModel, reference: str) -> str:
        """The flat name of a path: ``T:SUB:1`` is ``T10000001``, and ``SUB:K`` is ``SUB__K``."""
        *path, last = (part.strip() for part in reference.split(":"))
        last = scope.local_constants.get(last, last)
        if last.isdigit():
            node = self._node(scope, ":".join(path[1:]), last)
            if node is not None:
                return f"{path[0]}{node}"
        else:
            model = self._submodel(scope, path)
            if model is not None:
                return model.flat_name(last)
        return _unknown(reference)

    def _name(self, scope: DeckModel, name: str, after: str, *, in_nodes: bool) -> str:
        """The flat name of ``name``, which has a ``(`` or an ``=`` ``after`` it, or nothing."""
        if in_nodes and after.endswith("="):
            # An entity being set.
            return name
        if ":" in name:
            return self._reference(scope, name)
        if scope is self.main or name in scope.local_constants:
            return name
        if name.upper() not in scope.names:
            entity = _ENTITY_RE.fullmatch(name)
            if entity is not None:
                return f"{entity[1]}{int(entity[2]) + (scope.offset or 0)}"
            if after or name.upper() in _COMMON_NAMES:
                return name
        # Also when it is not defined: it must not be taken from the main model.
        return scope.flat_name(name)

    # ------------------------------------------------------------------ text

    def flat_text(self, text: str, model: DeckModel, *, in_nodes: bool = False) -> str:
        """Data of ``model``, with the flat name or number of everything it names.

        A conductor of a submodel that is not found is left out. ``in_nodes`` is for
        ``$NODES``, where ``C = C1`` sets an entity.
        """
        not_found: list[str] = []

        def conductor(match: re.Match[str]) -> str:
            kind, path, path_1, node_1, path_2, node_2, sequence, value = match.groups(default="")
            number_1 = self._node(model, path + path_1, node_1)
            number_2 = self._node(model, path + path_2, node_2)
            if "(" in value:
                value = _CONDUCTOR_RE.sub(conductor, value)
            if number_1 is not None and number_2 is not None:
                return f"{kind}({number_1}, {number_2}{sequence}){value}"
            whole = match.group(0)
            if value and ":" in whole.partition("=")[0]:
                not_found.append(whole.partition("=")[0].strip())
                return ""
            return whole if value else _unknown(whole)

        def name(match: re.Match[str]) -> str:
            if match.group(1) is None:
                return match.group(0)
            after = match.group(2) or ""
            return self._name(model, match.group(1), after, in_nodes=in_nodes) + after

        # Only a path changes in the main model, and nearly all the conductors of a
        # large deck are there. A ';' can also be in a string.
        pieces = [text] if "'" in text or '"' in text else text.split(";")
        everything = model is not self.main
        for index, piece in enumerate(pieces):
            if everything or ":" in piece:
                flat = _CONDUCTOR_RE.sub(conductor, piece)
                pieces[index] = _NAME_RE.sub(name, flat) if everything or ":" in flat else flat
        if not_found:
            shown = ", ".join(not_found[:_SHOWN]) + (", ..." if len(not_found) > _SHOWN else "")
            log.warning(
                f"{len(not_found)} conductor(s) left out of the model, because they name nodes of "
                f"submodels that are not found: {shown}"
            )
        return ";".join(pieces)


def _unknown(reference: str) -> str:
    """A name that nothing has, for a reference to a submodel that is not found."""
    return re.sub(r"\s*:\s*", _SEPARATOR, reference)


def flat_tmd_numbers(filepath: str | Path, flatten: Mapping[str, int] | None) -> np.ndarray | None:
    """The flat number of each node of a ``.TMD`` file, in the order of its ``thermalNodes``.

    ``None`` for a file without nodes in submodels, and for one that cannot be read:
    its reader says why. Raises ``ValueError`` when ``flatten`` does not give a
    number to each submodel with nodes, or gives one number to two nodes.
    """
    offsets = None if flatten is None else checked_offsets(flatten)
    try:
        with h5py.File(filepath, "r") as handle:
            group: Any = handle["AnalysisSet1"]
            # The number of each node, and the row of its model, from 1.
            nodes = np.asarray(group["thermalNodes"], dtype=np.int64)
            paths = np.asarray(group["models"]["modelPath"]).astype("U").tolist()
    except (OSError, KeyError):
        return None
    # The path of a submodel starts with the main model: MAIN:BOX:INNER.
    models = [DeckModel(tuple(path.strip().split(":")[1:])) for path in paths]
    row = nodes[:, 1] - 1
    if not np.array([bool(model.path) for model in models])[row].any():
        return None
    for index, model in enumerate(models):
        model.nodes = nodes[row == index, 0].tolist()
    if offsets is None:
        names = [model.name for model in models if model.path and model.nodes]
        example = ", ".join(f'"{name}": ...' for name in names)
        msg = (
            f"{Path(filepath).name} has nodes in the submodel(s) {', '.join(names)}: read_tmd and "
            f"read_tmd_transient need the number to add to them, flatten={{{example}}}"
        )
        raise ValueError(msg)
    flat = FlatDeck(sorted(models, key=lambda model: not model.path), offsets)
    flat.check()
    added = np.array([model.offset or 0 for model in models], dtype=np.int64)
    numbers: np.ndarray = nodes[:, 0] + added[row]
    return numbers
