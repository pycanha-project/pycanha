"""ESATAN readers: ``.tmd`` (HDF5 results) and ``.d`` (analysis source)."""

# pyright: reportMissingTypeStubs=false

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Literal

import h5py
import numpy as np
import pycanha_core as pcc

from pycanha import log
from pycanha.io.esatan.attributes import ESATAN_NODE_ATTRS, FORMULA_ENTITY_ATTRS
from pycanha.io.esatan.codegen import emit_script
from pycanha.io.esatan.errors import EsatanParseError
from pycanha.io.esatan.expressions import SafeEvalError, safe_arithmetic
from pycanha.io.esatan.flattening import (
    DeckModel,
    FlatDeck,
    checked_offsets,
    flat_tmd_numbers,
    split_models,
)
from pycanha.io.esatan.interpolation import calls_as_tables
from pycanha.io.esatan.preprocessor import (
    esatan_float,
    expand_includes,
    include_paths,
    sanitise_d_notation,
    strip_data_comments,
)
from pycanha.io.esatan.statement_translator import code_lines, count_statements, translate_block

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from pycanha.thermalmodel import ThermalModel

_KELVIN_OFFSET: Final[float] = 273.15
# The Stefan-Boltzmann constant of the solvers.
_STEFAN_BOLTZMANN: Final[float] = 5.670374419e-8
_ANALYSIS_GROUP: Final[str] = "AnalysisSet1"
_DATA_GROUP: Final[str] = "DataGroup1"
# Who made the nodes, values, conductors and formulas read from a file: a value
# the user sets replaces them, and one that pycanha computes does not.
_ORIGIN: Final = pcc.parameters.Origin.ESATAN_TMM_READER
_NODE_ATTRIBUTE_INDICES: Final[dict[str, int]] = {
    "T": 0,
    "C": 1,
    "qa": 2,
    "qe": 3,
    "qi": 4,
    "qr": 5,
    "qs": 6,
    "a": 7,
    "aph": 8,
    "eps": 9,
    "fx": 13,
    "fy": 14,
    "fz": 15,
}
# Node attribute of each column name of thermalNodesRealAttributes.
_TMD_COLUMN_ATTRIBUTES: Final[dict[str, str]] = {
    "Temperature": "T",
    "Capacitance": "C",
    "Total_Albedo_Heat_Source": "qa",
    "Total_Earth_Heat_Source": "qe",
    "Total_Internal_Heat_Source": "qi",
    "Total_Rest_Heat_Source": "qr",
    "Total_Solar_Heat_Source": "qs",
    "Area": "a",
    "Solar_Absorptivity": "aph",
    "Infra-Red_Emissivity": "eps",
    "X_Coordinate": "fx",
    "Y_Coordinate": "fy",
    "Z_Coordinate": "fz",
}


def _tmd_node_columns(analysis_group: Any) -> dict[str, int]:
    """Node attribute -> column of ``thermalNodesRealData``.

    DMPTMD can dump a subset of the node entities (``'NODES(T, QI)'``); the
    columns present are named in ``thermalNodesRealAttributes``. A file
    without that dataset is read with the layout of a full dump.
    """
    if "thermalNodesRealAttributes" not in analysis_group:
        return dict(_NODE_ATTRIBUTE_INDICES)
    names = np.asarray(analysis_group["thermalNodesRealAttributes"]).astype("U")
    return {
        _TMD_COLUMN_ATTRIBUTES[name.strip()]: column
        for column, name in enumerate(names)
        if name.strip() in _TMD_COLUMN_ATTRIBUTES
    }


_BLOCK_KEYWORDS: Final[tuple[str, ...]] = (
    "$LOCALS",
    "$NODES",
    "$CONDUCTORS",
    "$CONSTANTS",
    "$ARRAYS",
    "$EVENTS",
    "$SUBROUTINES",
    "$INITIAL",
    "$EXECUTION",
    "$VARIABLES1",
    "$VARIABLES2",
    "$OUTPUTS",
)

_DATA_BLOCKS: Final[frozenset[str]] = frozenset(
    {"$LOCALS", "$NODES", "$CONDUCTORS", "$CONSTANTS", "$ARRAYS"}
)
# The operations blocks that a Python sketch can be made of.
_SKETCHED_BLOCKS: Final[tuple[str, ...]] = (
    "$SUBROUTINES",
    "$INITIAL",
    "$EXECUTION",
    "$VARIABLES1",
    "$VARIABLES2",
)
_OPERATIONS_BLOCKS: Final[tuple[str, ...]] = (
    "$EVENTS",
    "$SUBROUTINES",
    "$INITIAL",
    "$EXECUTION",
    "$VARIABLES1",
    "$VARIABLES2",
    "$OUTPUTS",
)

# A block keyword at the start of a line.
_BLOCK_RE = re.compile(
    r"^\s*(" + "|".join(re.escape(keyword) for keyword in _BLOCK_KEYWORDS) + r")\b", re.MULTILINE
)
_MODEL_RE = re.compile(r"\$MODEL\s+([A-Za-z_][A-Za-z0-9_]*)([^\n]*)")
_ENDMODEL_RE = re.compile(r"\$ENDMODEL\b[^\n]*")
# Keywords that make a model a copy of another one (a template, a preprocessed
# model file, an earlier submodel or a virtual model) instead of defining it.
_IMPLICIT_MODEL_RE = re.compile(
    r"^\s*\$(ELEMENT|EXTERNAL|REPEAT|VIRTUAL)\b", re.MULTILINE | re.IGNORECASE
)
_TYPE_HEADER_RE = re.compile(r"^\s*\$(REAL|INTEGER|CHARACTER|TABLE|CONTROL)\b", re.MULTILINE)
# A $CONSTANTS or $LOCALS definition, with its optional own type
# (``CHARACTER*NAME = 'x';``, ESATAN User Manual, $CONSTANTS); a ';' inside a
# character string is kept.
_CONSTANT_DEF_RE = re.compile(
    r"(?:\b(REAL|INTEGER|CHARACTER)\s*\*\s*)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*"
    r"((?:'(?:[^']|'')*'|[^;'])+?)\s*;",
    re.DOTALL | re.IGNORECASE,
)
# A doubled quote inside the label is one quote: 'O''NEIL'.
_NODE_HEAD_RE = re.compile(r"\b([DBX])\s*(\d+)\s*(?:=\s*'((?:[^']|'')*)'\s*)?", re.IGNORECASE)
# The order of the node entities given by position (ESATAN User Manual, $NODES).
_POSITIONAL_NODE_ATTRS: Final[tuple[str, ...]] = (
    "T",
    "C",
    "QA",
    "QE",
    "QI",
    "QS",
    "QR",
    "A",
    "ALP",
    "EPS",
    "QAI",
    "QEI",
    "QSI",
    "FX",
    "FY",
    "FZ",
)
# An unsigned number, a D exponent allowed.
_UNSIGNED: Final[str] = r"(?:\d+\.?\d*|\.\d+)(?:[eEdD][-+]?\d+)?"
# A conductor given by a number, as nearly all those of a large deck are.
_NUMERIC_CONDUCTOR_RE = re.compile(
    r"\s*(GL|GR)\s*\(\s*(\d+)\s*,\s*(\d+)\s*\)\s*=\s*([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)\s*"
)
_GL_RE = re.compile(r"\bGL\s*\(\s*(\d+)\s*,\s*(\d+)\s*\)\s*=\s*(.+)", re.DOTALL)
_GR_RE = re.compile(r"\bGR\s*\(\s*(\d+)\s*,\s*(\d+)\s*\)\s*=\s*(.+)", re.DOTALL)
_OTHER_COND_RE = re.compile(r"\b(GL|GR|GF|GV|GP|M)\s*\([^)]*\)\s*=", re.IGNORECASE)
# A geometric node entity in an expression (``A12``, ``EPS3``): the formula
# engine has no entity for it, but in a deck its value is fixed data.
_NODE_ATTR_REF_RE = re.compile(r"\b(ALP|EPS|FX|FY|FZ|A)(\d+)\b", re.IGNORECASE)
_ARRAY_DEF_RE = re.compile(
    r"([A-Za-z_][A-Za-z0-9_]*)\s*\(\s*(\d+)\s*,\s*(\d+)\s*\)\s*=\s*(.*?);",
    re.DOTALL,
)
_ARRAY_1D_RE = re.compile(
    r"([A-Za-z_][A-Za-z0-9_]*)\s*\(\s*(\d+)\s*\)\s*=\s*(.*?);",
    re.DOTALL,
)
_TABLE_KEYWORD_RE = re.compile(r"^\s*\$TABLE\b", re.MULTILINE)
# A node temperature in an expression (``T12``).
_NODE_T_REF_RE = re.compile(r"\bT(\d+)\b", re.IGNORECASE)
# The offset of the deck's temperature scale from kelvin, read in an expression.
_TABS_RE = re.compile(r"(?<![\w.])TABS(?![\w.])", re.IGNORECASE)
# A literal with a temperature unit (``72.5[K]``); its sign is found apart.
_DESIGNATED_RE = re.compile(
    r"(?<![\w.])((?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)\s*\[\s*([A-Za-z])\s*\]"
)
# A number in an expression, not a digit of a name.
_LITERAL_RE = re.compile(r"(?<![\w.])\.?\d")
# Any entity of a node in an expression, for the inactive nodes.
_NODE_ENTITY_REF_RE = re.compile(rf"\b({'|'.join(ESATAN_NODE_ATTRS)})(\d+)\b", re.IGNORECASE)
# The value of an entity that the deck leaves undefined (``ALP = U``).
_UNDEFINED: Final[str] = "U"
# A character string or a name, to replace the names outside the strings.
_STRING_OR_NAME_RE = re.compile(r"'[^']*'|\"[^\"]*\"|\b[A-Za-z_]\w*\b")
# A value that can take the place of a name in any expression without parentheses.
_PLAIN_VALUE_RE = re.compile(rf"{_UNSIGNED}|[A-Za-z_]\w*|'(?:[^']|'')*'")
# An expression with a decimal point or an exponent is a real one.
_REAL_LITERAL_RE = re.compile(r"\.|\d[eEdD]")
# How many cases a log record names before it says "...".
_SHOWN: Final[int] = 5
# What may stand before the sign of a literal for the sign to be the literal's.
_UNARY_CONTEXT: Final[str] = "=(,*/"

type TemperatureUnits = Literal["auto", "C", "K"] | float
# The parts of a deck that can be read alone.
type DeckPart = Literal["constants", "arrays", "nodes", "GL", "GR"]
_PARTS: Final[tuple[str, ...]] = ("constants", "arrays", "nodes", "GL", "GR")


@dataclass(frozen=True)
class _PendingFormula:
    """A NODE/CONDUCTOR expression, read only after the whole network is built
    (the expression may reference other nodes/couplings).

    ``node2 is None`` marks a node attribute (``kind`` is the ESATAN attribute,
    e.g. ``"QI"``); otherwise it is a coupling (``kind`` is ``"GL"`` / ``"GR"``).
    """

    expr: str
    kind: str
    node1: int
    node2: int | None = None

    @property
    def label(self) -> str:
        if self.node2 is None:
            return f"{self.kind}{self.node1}"
        return f"{self.kind}({self.node1},{self.node2})"

    def entity(self, network: Any) -> Any:
        """Build the pycanha-core ``Entity`` this formula targets."""
        if self.node2 is not None:
            factory = pcc.parameters.Entity.gl if self.kind == "GL" else pcc.parameters.Entity.gr
            return factory(network, self.node1, self.node2)
        factory = getattr(pcc.parameters.Entity, ESATAN_NODE_ATTRS[self.kind].lower())
        return factory(network, self.node1)


@dataclass(frozen=True)
class _DeckNode:
    """A node of ``$NODES`` with the attributes the deck gives a number for."""

    number: int
    # None for an inactive node.
    node_type: pcc.NodeType | None
    values: dict[str, float]
    # The attributes given by something else: an expression, or undefined.
    unread: frozenset[str]


@dataclass(frozen=True)
class _DataBlocks:
    """The data blocks of a model of the deck, with what holds only in them."""

    texts: dict[str, list[str]]
    local_constants: dict[str, str]
    # The literal temperatures of $NODES are in kelvin.
    nodes_in_kelvin: bool


@dataclass
class _DeckConductors:
    """The conductors of one kind read so far, to add up the parallel ones.

    A pair of nodes has the smaller number first.
    """

    # The conductors given by a number: (first nodes, second nodes, values) of
    # each block of text.
    numeric: list[tuple[np.ndarray, np.ndarray, np.ndarray]] = field(default_factory=list)
    # The expressions of the other ones, by pair.
    expressions: dict[tuple[int, int], list[str]] = field(default_factory=dict)
    # The sum of the numeric conductors of the pairs that also have expressions.
    numeric_sums: dict[tuple[int, int], float] = field(default_factory=dict)

    def formula(self, pair: tuple[int, int]) -> str:
        """The expression of a pair, with all its parallel conductors."""
        terms = self.expressions[pair]
        if pair in self.numeric_sums:
            return " + ".join([repr(self.numeric_sums[pair]), *(f"({term})" for term in terms)])
        return terms[0] if len(terms) == 1 else " + ".join(f"({term})" for term in terms)


class ESATANReader:
    """Read ESATAN results (``.tmd``) and analysis files (``.d``).

    The reader is bound to a :class:`pycanha.ThermalModel` (preferred) or a
    bare :class:`pycanha_core.tmm.ThermalMathematicalModel` (legacy).  It reads
    a whole deck, or some parts of it::

        reader = ESATANReader(tm)
        reader.parse_analysis_file("model.d")
        reader.parse_analysis_file("model.d", only=("nodes", "GL"))

    a file with the contents of one block, as the ones that a deck includes::

        reader.parse_arrays_file("model.ARRAYS.data")
        reader.parse_conductors_file("model.CONDUCTORS.data", conductor_type="GL")

    or a string, with or without the keyword of the block::

        reader.parse_constants("$REAL\\n  k = 0.5;\\n")
        reader.parse_conductors("GL(1,2) = k * 2;")

    The expressions of nodes and conductors are read at the end of each call, so
    what they name has to be in the model by then: constants and arrays first,
    then nodes, then conductors.  The conductors of several calls add up, as
    those of one block do; use another reader to read the same ones again.

    ``temperature_units`` is the scale of the temperatures that are read, as in
    :meth:`parse_analysis_file`.  A file or a string with one block does not say
    it: ``"auto"`` takes there the one of the last deck read, or Celsius.
    """

    def __init__(
        self, tm: ThermalModel | Any, *, temperature_units: TemperatureUnits = "auto"
    ) -> None:
        # Accept either a pycanha ThermalModel (preferred) or a bare TMM.
        # Internally everything goes through ``self._tmm``.
        self._tm = tm
        if hasattr(tm, "tmm"):
            self._tmm: Any = tm.tmm
        else:
            self._tmm = tm

        # Block text cache populated by parse_analysis_file.
        self._block_texts: dict[str, str] = {}
        # Locals dict from the most recent parse_locals call.
        self._locals: dict[str, str] = {}
        # Initial node temperatures (recorded as nodes are parsed).
        self._initial_temps: dict[int, float] = {}
        self._temperature_units: TemperatureUnits = _checked_temperature_units(temperature_units)
        # Kelvin = a temperature of the deck + this offset (the deck's TABS).
        self._temperature_offset = _offset(self._temperature_units)
        # TABS or STEFAN set in $CONSTANTS, which rules out unit designators.
        self._scale_reset = False
        # $MODEL ..., TEMP = K: the literal temperatures of $NODES are in kelvin.
        self._nodes_in_kelvin = False
        # Nodes whose T is an expression with a literal while TEMP = K.
        self._kelvin_expressions: list[int] = []
        # Nodes the deck gives no T for.
        self._nodes_without_t: list[int] = []
        # Parsed $ARRAYS, as they are in the deck.
        self._arrays: dict[str, np.ndarray] = {}
        # The models of the last deck, when it had submodels.
        self._flat_deck: FlatDeck | None = None
        # Inactive (X) nodes: outside the network, but their numbers may be
        # read in expressions.
        self._inactive_nodes: dict[int, _DeckNode] = {}
        # Node expressions, read after the whole network is built (entities
        # need their nodes / couplings to exist).
        self._pending_formulas: list[_PendingFormula] = []
        # The pairs of conductors whose expression is still to be read.
        self._pending_pairs: dict[tuple[str, int, int], None] = {}
        # Conductors declared more than once for the same pair (in either
        # order) are parallel paths and are added.
        self._conductors: dict[str, _DeckConductors] = {
            "GL": _DeckConductors(),
            "GR": _DeckConductors(),
        }

    # --------------------------------------------------- public accessors

    @property
    def locals(self) -> dict[str, str]:
        """Substitution dictionary built by the most recent ``parse_locals``.

        Maps ESATAN ``$LOCALS`` symbol names to their textual value.  Empty
        when ``parse_locals`` has not yet run (or no ``$LOCALS`` block was
        present in the parsed file).
        """
        return dict(self._locals)

    @property
    def arrays(self) -> dict[str, np.ndarray]:
        """Parsed ``$ARRAYS`` keyed by name, as 2-D ``numpy.ndarray``.

        Populated by ``parse_arrays`` / ``parse_analysis_file``.  In the model,
        those of two columns are tables of ``tm.parameters``, and the others
        :class:`pycanha_core.tmm.LookupTableVec1D` entries on
        ``tm.thermal_data.tables``.
        """
        return dict(self._arrays)

    @property
    def block_texts(self) -> dict[str, str]:
        """Raw text for each ESATAN block found by ``parse_analysis_file``.

        Includes the operations blocks (``$EVENTS``, ``$SUBROUTINES``,
        ``$INITIAL``, ``$EXECUTION``, ``$VARIABLES1/2``, ``$OUTPUTS``) so a
        future phase can re-process them.
        """
        return dict(self._block_texts)

    # ------------------------------------------------------------------ TMD

    def read_tmd(
        self,
        filepath: str | Path,
        verbose: bool = False,
        *,
        engine: str = "python",
        flatten: Mapping[str, int] | None = None,
    ) -> None:
        """Read the network of the first dump of a ``.TMD`` file into the model.

        A node that the model already has keeps its values. A conductor of the
        file replaces the coupling that the model has between its two nodes,
        unless the user gave it.

        ``engine="python"`` (default) reads it with h5py; ``engine="cpp"``
        uses the reader of pycanha-core, which keeps only one of several
        conductors between the same two nodes and needs both GL and GR in
        the file.

        A file with nodes in submodels needs ``flatten``, as in
        :meth:`parse_analysis_file`, and the ``"python"`` engine.
        """
        if not isinstance(verbose, bool):
            msg = f"verbose must be True or False, not {verbose!r}; the engine goes as engine=..."
            raise TypeError(msg)
        path = Path(filepath)

        if engine == "cpp":
            if flatten is not None:
                msg = 'flatten needs engine="python"'
                raise ValueError(msg)
            # Raises for a file with submodels, of which this engine would lose nodes.
            flat_tmd_numbers(path, None)
            self._read_tmd_cpp(path, verbose=verbose)
            return
        if engine == "python":
            self._read_tmd_python(path, flatten, verbose=verbose)
            return

        msg = f"Unsupported ESATAN reader engine: {engine!r}"
        raise ValueError(msg)

    def _read_tmd_cpp(self, filepath: Path, *, verbose: bool) -> None:
        reader = pcc.tmm.ESATANReader(self._tmm)
        reader.verbose = verbose
        if verbose:
            log.info(f"Reading ESATAN TMD with C++ engine: {filepath}")
        reader.read_tmd(str(filepath))

    def _read_tmd_python(
        self, filepath: Path, flatten: Mapping[str, int] | None, *, verbose: bool
    ) -> None:
        if verbose:
            log.info(f"Reading ESATAN TMD with Python engine: {filepath}")

        flat_numbers = flat_tmd_numbers(filepath, flatten)
        with h5py.File(filepath, "r") as handle:
            analysis_group: Any = handle[_ANALYSIS_GROUP]
            data_group: Any = analysis_group[_DATA_GROUP]
            # Temperatures are stored relative to the file's TAbs.
            if "TAbs" not in analysis_group.attrs:
                msg = f"{filepath.name} has no TAbs, the offset of its temperatures to kelvin"
                raise ValueError(msg)
            t_abs = float(analysis_group.attrs["TAbs"])

            node_numbers_with_inactive = (
                np.asarray(analysis_group["thermalNodes"])[:, 0]
                if flat_numbers is None
                else flat_numbers
            )
            # Only the first dump is read: indexing the h5py dataset reads
            # that slice alone, where np.asarray would load every dump.
            node_real_data = np.asarray(data_group["thermalNodesRealData"][0])
            node_types = np.asarray(data_group["thermalNodesStringData"][0, :, 0]).astype("U")

            active_node_mask = node_types != "X"
            active_node_numbers = node_numbers_with_inactive[active_node_mask]
            active_node_types = node_types[active_node_mask]
            active_node_real_data = node_real_data[active_node_mask]

            if verbose:
                inactive_numbers = node_numbers_with_inactive[~active_node_mask]
                log.info(
                    "Loaded ESATAN node table: "
                    f"{active_node_numbers.size} active, {inactive_numbers.size} inactive"
                )

            columns = _tmd_node_columns(analysis_group)
            absent = [name.upper() for name in _NODE_ATTRIBUTE_INDICES if name not in columns]
            if absent:
                log.warning(
                    f"TMD: {filepath.name} does not have {', '.join(absent)}: zero in the new nodes"
                )
            in_model, submodels = self._tmm.nodes.node_numbers_sm()
            known = np.isin(active_node_numbers, in_model[submodels == 0])
            if known.any():
                log.warning(
                    f"TMD: {np.count_nonzero(known)} of {known.size} nodes of {filepath.name} are "
                    "already in the model and keep their type, temperature, capacity and loads; "
                    f"only their conductors are read: {_first(active_node_numbers[known])}"
                )
            self._add_tmd_nodes(
                active_node_numbers[~known],
                active_node_types[~known],
                active_node_real_data[~known],
                columns,
                t_abs,
            )
            parallel = self._add_tmd_couplings(
                analysis_group,
                data_group,
                node_numbers_with_inactive,
                active_node_mask,
                "GL",
                self._tmm.conductive_couplings,
            )
            parallel |= self._add_tmd_couplings(
                analysis_group,
                data_group,
                node_numbers_with_inactive,
                active_node_mask,
                "GR",
                self._tmm.radiative_couplings,
            )
            _log_parallel_conductors("TMD", parallel)

    def _add_tmd_nodes(
        self,
        node_numbers: np.ndarray,
        node_types: np.ndarray,
        node_real_data: np.ndarray,
        columns: dict[str, int],
        t_abs: float,
    ) -> None:
        values = {
            name: np.ascontiguousarray(node_real_data[:, column], dtype=np.float64)
            for name, column in columns.items()
        }
        if "T" in values:
            values["T"] = values["T"] + t_abs
        numbers = np.ascontiguousarray(node_numbers, dtype=np.int64)
        boundary = node_types == "B"
        # One bulk insertion per node type.
        for node_type, mask in (
            (pcc.NodeType.DIFFUSIVE, ~boundary),
            (pcc.NodeType.BOUNDARY, boundary),
        ):
            if not mask.any():
                continue
            self._tmm.add_nodes(
                np.ascontiguousarray(numbers[mask]),
                node_type,
                **{name: np.ascontiguousarray(column[mask]) for name, column in values.items()},
                source=_ORIGIN,
            )

    def _add_tmd_couplings(
        self,
        analysis_group: Any,
        data_group: Any,
        node_numbers: np.ndarray,
        active_node_mask: np.ndarray,
        kind: str,
        couplings: Any,
    ) -> dict[tuple[str, int, int], int]:
        """Add the ``kind`` ("GL" / "GR") conductors of the file to ``couplings``.

        Returns the pairs that had parallel conductors, with their count.
        """
        # A model without conductors of this kind has no such datasets.
        if f"conductors{kind}" not in analysis_group or f"conductorData{kind}" not in data_group:
            return {}
        pair_indices = np.asarray(analysis_group[f"conductors{kind}"])[:, :2] - 1
        # First dump only (see _read_tmd_python).
        values = np.asarray(data_group[f"conductorData{kind}"][0, :, 0])

        valid_pair_mask = (
            active_node_mask[pair_indices[:, 0]] & active_node_mask[pair_indices[:, 1]]
        )
        # Several conductors between the same two nodes are parallel paths (one
        # row each, with a sequence number in the third column): they are added
        # here, so that the sum replaces a value that the model already has.
        pairs = np.sort(pair_indices[valid_pair_mask].astype(np.int64), axis=1)
        keys, pair_of_row, counts = np.unique(
            pairs[:, 0] * node_numbers.size + pairs[:, 1], return_inverse=True, return_counts=True
        )
        first, second = np.divmod(keys, node_numbers.size)
        node_1 = node_numbers[first].astype(np.int64)
        node_2 = node_numbers[second].astype(np.int64)
        totals = np.bincount(pair_of_row, weights=values[valid_pair_mask], minlength=keys.size)
        couplings.add_couplings(node_1, node_2, totals, source=_ORIGIN)
        parallel = np.stack([node_1, node_2, counts], axis=1)[counts > 1]
        return {(kind, a, b): count for a, b, count in parallel.tolist()}

    # ------------------------------------------------------------- .d driver

    def parse_analysis_file(
        self,
        filepath: str | Path,
        *,
        only: DeckPart | Iterable[DeckPart] | None = None,
        emit_python_script: bool = False,
        python_script_path: str | Path | None = None,
        relocate_includes: bool = False,
        temperature_units: TemperatureUnits | None = None,
        flatten: Mapping[str, int] | None = None,
    ) -> None:
        """Parse an ESATAN ``.d`` file, whole or in part.

        ``only`` names the parts to add to the model: ``"constants"``,
        ``"arrays"``, ``"nodes"``, ``"GL"`` or ``"GR"``, or several of them.
        The constants and the arrays always come with the nodes and the
        conductors, whose expressions use them.  Conductors need their nodes to
        be in the model.

        The declarative blocks populate the model.  The imperative blocks
        (``$INITIAL``/``$EXECUTION``/``$VARIABLES1``/``$VARIABLES2``/
        ``$SUBROUTINES``) never change it; pass ``emit_python_script=True`` to
        translate them best-effort to Python, written to ``<basename>.py``
        next to the source file (or to ``python_script_path`` if given).

        An expression of a node or a conductor that cannot be read leaves its
        value at zero, or at the sum of the numeric conductors of the pair;
        one error record gives their number.

        An ``$INCLUDE`` that cannot be found raises.  ``relocate_includes=True``
        reads include paths written for another folder from this deck's folder
        (or one above it), with one old -> new folder pair for the whole read.

        The model's temperatures are in kelvin; ``temperature_units`` gives
        the scale of the deck's: ``"C"``, ``"K"`` or the offset to add to
        them (the deck's ``TABS``). ``"auto"`` takes the ``TABS`` the deck
        sets, or 273.15 when it sets none, and raises when the deck sets it
        more than once or to something that is not a number. Without it, the
        reader's own ``temperature_units`` is taken. With an
        explicit scale, a different ``TABS`` in the deck is a warning. The
        scale applies to node temperatures, to ``Tn`` and ``TABS`` in
        expressions, and to temperature formulas; literals with a unit
        (``72.5[K]``) and the literal temperatures of a ``$MODEL`` with
        ``TEMP = K`` are taken in their own unit.

        A deck with submodels needs ``flatten``, with the number to add to the
        nodes of each one, which become nodes of the main model:
        ``flatten={"CTR": 10_000_000}`` reads the node 100 of ``CTR`` as
        10000100, and its constant ``K`` as ``CTR__K``. A submodel ``INNER`` of
        ``BOX`` is ``"BOX__INNER"``. This option is temporary, until the readers
        make submodels.
        """
        path = Path(filepath)
        raw = expand_includes(path, relocate_includes=relocate_includes)
        self._parse_deck(raw, path.name, only, temperature_units, flatten)
        if emit_python_script:
            target = (
                Path(python_script_path)
                if python_script_path is not None
                else path.with_suffix(".py")
            )
            sketch = {
                block: translate_block(block, self._block_texts[block])
                for block in _SKETCHED_BLOCKS
                if block in self._block_texts
            }
            emit_script(target, path.stem, sketch)

    def parse_analysis_text(
        self,
        text: str,
        *,
        only: DeckPart | Iterable[DeckPart] | None = None,
        temperature_units: TemperatureUnits | None = None,
        flatten: Mapping[str, int] | None = None,
    ) -> None:
        """Parse the text of a ``.d`` file, or of some of its blocks.

        As :meth:`parse_analysis_file`, but for ``$INCLUDE``, which needs a file.
        """
        _refuse_includes(text)
        self._parse_deck(text, "text", only, temperature_units, flatten)

    def _parse_deck(
        self,
        raw: str,
        source: str,
        only: DeckPart | Iterable[DeckPart] | None,
        temperature_units: TemperatureUnits | None,
        flatten: Mapping[str, int] | None,
    ) -> None:
        """Read a deck, or the parts of it in ``only``, from its text."""
        parts = _checked_parts(only)
        units: TemperatureUnits = (
            self._temperature_units
            if temperature_units is None
            else _checked_temperature_units(temperature_units)
        )
        sanitised = sanitise_d_notation(raw)
        # Nothing of what was read before belongs to this deck.
        self._inactive_nodes = {}
        self._conductors = {"GL": _DeckConductors(), "GR": _DeckConductors()}

        self._flat_deck = None
        flat = self._divided_deck(sanitised, source, flatten)
        self._kelvin_expressions = []
        submodels = [] if flat is None else self._flat_submodels(flat, source)
        self._nodes_in_kelvin = False
        # Capture model name from the $MODEL header.
        model_match = _MODEL_RE.search(sanitised)
        if model_match is not None:
            self._apply_model_options(model_match.group(1), model_match.group(2) or "")
            # ThermalModel.name is a read-only property that proxies the owned
            # TMM, so set the name on the TMM (which always has a setter).
            self._tmm.name = model_match.group(1)

        blocks = self._split_into_blocks(sanitised) if flat is None else flat.main.blocks
        self._block_texts = {
            keyword: texts[0] if len(texts) == 1 else "\n".join(texts)
            for keyword, texts in blocks.items()
        }

        # Process in fixed order regardless of file order.
        self._locals = {}
        for text in blocks.get("$LOCALS", []):
            self._read_locals(text)
        self._set_temperature_scale(units, source, submodels)
        self._flat_deck = flat
        # The submodels first: the main model can use their constants.
        self._read_data_blocks(
            [*submodels, _DataBlocks(blocks, self._locals, self._nodes_in_kelvin)], parts
        )

        # Now that every node and coupling exists, attach the formulas that
        # were deferred because their entities reference them.
        self._apply_pending_formulas()

        # Imperative blocks: kept, and reported as not applied (no model change).
        if only is None:
            for block in _OPERATIONS_BLOCKS:
                if block in self._block_texts:
                    method = getattr(self, "parse_" + block.lstrip("$").lower())
                    method(self._block_texts[block])
            if flat is not None:
                _report_submodel_operations(flat, source)

    def _read_data_blocks(self, models: list[_DataBlocks], parts: set[str]) -> None:
        """Read the ``parts`` of the data blocks of a deck, a kind of block at a time."""
        network = bool(parts & {"nodes", "GL", "GR"})
        if network or "constants" in parts:
            for model in models:
                for text in model.texts.get("$CONSTANTS", []):
                    self._read_constants(self._flat(text), model.local_constants)
        if network or "arrays" in parts:
            for model in models:
                for text in model.texts.get("$ARRAYS", []):
                    self._read_arrays(self._flat(text), model.local_constants)
        if not network:
            return
        for model in models:
            self._nodes_in_kelvin = model.nodes_in_kelvin
            # The inactive nodes are always needed: their conductors are left out.
            nodes = self._flat("\n".join(model.texts.get("$NODES", [])))
            self._read_nodes(nodes, model.local_constants, only_inactive="nodes" not in parts)
        for model in models:
            conductors = self._flat("\n".join(model.texts.get("$CONDUCTORS", [])))
            self._read_conductors(conductors, model.local_constants, parts & {"GL", "GR"})

    def _divided_deck(
        self, text: str, source: str, flatten: Mapping[str, int] | None
    ) -> FlatDeck | None:
        """The models of a deck with submodels, checked, or ``None`` for one without them."""
        offsets = None if flatten is None else checked_offsets(flatten)
        # Only the lines with a keyword matter here, a few in a large deck.
        uncommented = strip_data_comments(
            "\n".join(line for line in text.splitlines() if "$" in line)
        )
        names = [name for name, _ in _MODEL_RE.findall(uncommented)]
        if len(names) <= 1:
            # A model copied from elsewhere has no blocks of its own: refused,
            # rather than read as an empty model.
            implicit = _IMPLICIT_MODEL_RE.search(uncommented)
            if implicit is not None:
                msg = (
                    f"{source}: ${implicit.group(1).upper()} defines the model as a copy "
                    "of another one, which is not supported"
                )
                raise EsatanParseError(msg)
            return None
        if offsets is None:
            msg = (
                f"{source}: more than one $MODEL ({', '.join(names)}); give the number to add to "
                'the nodes of each submodel, as in flatten={"NAME": 10_000_000}'
            )
            raise EsatanParseError(msg)
        models = split_models(text, source)
        for model in models:
            self._find_definitions(model, source)
        flat = FlatDeck(models, offsets)
        flat.check()
        return flat

    def _find_definitions(self, model: DeckModel, source: str) -> None:
        """Divide a model into its blocks, and find its nodes and the names it defines."""
        model.blocks = self._split_into_blocks(model.text)
        model.text = ""
        if model.path and "$CONSTANTS" in model.blocks:
            # The control constants of a submodel do not count: those that the reader
            # uses hold for the whole deck, and only the main model sets them.
            model.blocks["$CONSTANTS"] = [
                "\n".join(
                    f"${kind}\n{section}"
                    for kind, section in self._split_by_type_header(text)
                    if kind != "CONTROL"
                )
                for text in model.blocks["$CONSTANTS"]
            ]
        self._locals = {}
        for text in model.blocks.get("$LOCALS", []):
            self._read_locals(text)
        model.local_constants = self._locals
        arrays = "\n".join(model.blocks.get("$ARRAYS", []))
        names = [
            *(match.group(1) for match in _ARRAY_DEF_RE.finditer(arrays)),
            *(match.group(1) for match in _ARRAY_1D_RE.finditer(arrays)),
        ]
        for text in model.blocks.get("$CONSTANTS", []):
            names.extend(match.group(2) for match in _CONSTANT_DEF_RE.finditer(text))
        model.names = {name.upper(): name for name in names}
        for definition in _split_definitions("\n".join(model.blocks.get("$NODES", []))):
            node = definition.strip()
            head = _NODE_HEAD_RE.match(node)
            if head is None:
                continue
            if node.startswith("=", head.end()):
                msg = f"{source}: the supernode {node[:60]!r} is not supported"
                raise EsatanParseError(msg)
            model.nodes.append(int(head.group(2)))

    def _flat_submodels(self, flat: FlatDeck, source: str) -> list[_DataBlocks]:
        """The data of the submodels of a deck, as data of the main model."""
        read: list[_DataBlocks] = []
        conductors: list[str] = []
        for model in flat.submodels:
            texts = {
                keyword: [
                    _apply_substitutions(
                        _flat_nodes(text, model, flat)
                        if keyword == "$NODES"
                        else flat.flat_text(text, model),
                        model.local_constants,
                    )
                    for text in model.blocks.get(keyword, [])
                ]
                for keyword in ("$CONSTANTS", "$ARRAYS", "$NODES", "$CONDUCTORS")
            }
            # Those of all the submodels are read at once, which is faster.
            conductors.extend(texts.pop("$CONDUCTORS"))
            self._nodes_in_kelvin = False
            self._apply_model_options(model.name, model.options)
            read.append(_DataBlocks(texts, {}, self._nodes_in_kelvin))
        read.append(_DataBlocks({"$CONDUCTORS": conductors}, {}, nodes_in_kelvin=False))
        added = ", ".join(f"{model.name} (+{model.offset or 0})" for model in flat.submodels)
        log.info(f"{source}: the submodels are read as part of the main model: {added}")
        return read

    def _flat(self, text: str) -> str:
        """Data of the main model, where it can name the submodels of the last deck."""
        return (
            text
            if self._flat_deck is None
            else self._flat_deck.flat_text(text, self._flat_deck.main)
        )

    @staticmethod
    def _split_into_blocks(text: str) -> dict[str, list[str]]:
        """Split a model body into ``{$BLOCK: [text, ...]}``, one text per block.

        A deck may have several blocks of a kind (``$CONSTANTS``, ``$ARRAYS``).
        The original text is kept, so that the operations blocks are retained
        verbatim for later phases; the data blocks lose their comments.
        """
        text = _ENDMODEL_RE.sub("", _MODEL_RE.sub("", text))
        matches = list(_BLOCK_RE.finditer(text))
        out: dict[str, list[str]] = {}
        for i, match in enumerate(matches):
            keyword = match.group(1)
            start = match.end()
            end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
            block_text = text[start:end]
            if keyword in _DATA_BLOCKS:
                block_text = strip_data_comments(block_text)
            out.setdefault(keyword, []).append(block_text)
        return out

    def _texts_of(self, keyword: str, text: str) -> list[str]:
        """The texts of the ``keyword`` blocks in ``text``, or all of it when it names no block."""
        _refuse_includes(text)
        text = sanitise_d_notation(text)
        if _BLOCK_RE.search(text) is None:
            return [self._flat(strip_data_comments(text))]
        blocks = self._split_into_blocks(text)
        if keyword not in blocks:
            msg = f"the text has no {keyword} block, but {', '.join(blocks)}"
            raise EsatanParseError(msg)
        return list(map(self._flat, blocks[keyword]))

    @staticmethod
    def _text_of_file(filepath: str | Path, *, relocate_includes: bool) -> str:
        return expand_includes(Path(filepath), relocate_includes=relocate_includes)

    def _apply_model_options(self, model: str, text: str) -> None:
        """Apply the ``TEMP`` option of the ``$MODEL`` line; the others are warned about."""
        ignored: list[str] = []
        for option in _split_top_level(text, ","):
            key, _, value = option.partition("=")
            if key.strip().upper() != "TEMP":
                ignored.append(option)
                continue
            unit = value.strip().upper()
            if unit not in ("C", "K"):
                msg = f"$MODEL {model}: TEMP = {value.strip()} is not supported; only C and K are"
                raise EsatanParseError(msg)
            self._nodes_in_kelvin = unit == "K"
        if ignored:
            log.warning(f"$MODEL {model}: options {', '.join(ignored)!r} are not applied")

    def _set_temperature_scale(
        self, units: TemperatureUnits, source: str, submodels: list[_DataBlocks]
    ) -> None:
        """Set the offset from the deck's temperatures to kelvin; see ``parse_analysis_file``.

        The one of the main model holds for the whole deck.
        """
        constants = _apply_substitutions(self._block_texts.get("$CONSTANTS", ""), self._locals)
        operations = [
            (block, self._block_texts[block])
            for block in _OPERATIONS_BLOCKS
            if block in self._block_texts
        ]
        tabs = _settings("TABS", constants, operations)
        stefan = _settings("STEFAN", constants, operations)
        self._scale_reset = any(block == "$CONSTANTS" for block, _ in tabs + stefan)
        in_kelvin = self._nodes_in_kelvin or any(model.nodes_in_kelvin for model in submodels)
        if in_kelvin and self._scale_reset:
            msg = (
                f"{source}: the $MODEL option TEMP = K needs the default TABS and STEFAN, "
                "and $CONSTANTS sets one of them"
            )
            raise EsatanParseError(msg)

        retry = 'pass temperature_units ("C", "K" or the offset to kelvin) to set the scale'
        if units == "auto":
            if len(tabs) > 1:
                blocks = ", ".join(block for block, _ in tabs)
                msg = f"{source}: TABS is set {len(tabs)} times ({blocks}); {retry}"
                raise EsatanParseError(msg)
            offset = _KELVIN_OFFSET
            if tabs:
                block, expr = tabs[0]
                value = _number(expr)
                if value is None:
                    msg = f"{source}: TABS = {expr} in {block} is not a number; {retry}"
                    raise EsatanParseError(msg)
                offset = value
        else:
            offset = _offset(units)
            for block, expr in tabs:
                value = _number(expr)
                if value is None or not math.isclose(value, offset, abs_tol=1e-9):
                    log.warning(
                        f"{source}: TABS = {expr} in {block} is not applied; "
                        f"temperature_units = {units!r} reads the temperatures with "
                        f"TABS = {offset!r}"
                    )
        for block, expr in stefan:
            value = _number(expr)
            if value is None or not math.isclose(value, _STEFAN_BOLTZMANN, rel_tol=1e-6):
                log.warning(
                    f"{source}: STEFAN = {expr} in {block} is not applied; the solvers "
                    f"use {_STEFAN_BOLTZMANN!r}"
                )
        self._temperature_offset = offset
        log.info(f"{source}: temperatures read with TABS = {offset!r} (kelvin = value + TABS)")

    def _deck_expression(self, expr: str) -> str:
        """``expr`` with ``TABS`` and the literals with a unit as numbers of the deck's scale.

        ``72.5[K]`` is 72.5 K whatever the scale: it becomes ``72.5 - TABS``.
        """
        offset = self._temperature_offset
        expr = _TABS_RE.sub(f"({offset!r})", expr)
        if _DESIGNATED_RE.search(expr) is None:
            return expr
        if self._scale_reset:
            msg = (
                f"{expr!r}: a temperature with a unit needs the default TABS and STEFAN, "
                "and $CONSTANTS sets one of them"
            )
            raise EsatanParseError(msg)
        out: list[str] = []
        end = 0
        for match in _DESIGNATED_RE.finditer(expr):
            unit = match.group(2).upper()
            if unit not in ("C", "K"):
                msg = f"{match.group(0)!r}: only temperatures in C or K are supported"
                raise EsatanParseError(msg)
            start = match.start()
            value = float(match.group(1))
            before = expr[end:start]
            lead = expr[:start].rstrip()
            if lead[-1:] in ("-", "+"):
                ahead = lead[:-1].rstrip()
                if not ahead or ahead[-1] in _UNARY_CONTEXT:
                    # The sign belongs to the literal: -270[C].
                    value = -value if lead[-1] == "-" else value
                    before = before.rstrip()[:-1]
            kelvin = value + _KELVIN_OFFSET if unit == "C" else value
            out.append(f"{before}({kelvin - offset!r})")
            end = match.end()
        out.append(expr[end:])
        return "".join(out)

    def _deck_temperatures(self, expr: str) -> str:
        """``Tn`` -> ``(Tn - TABS)``: the model's ``Tn`` is in kelvin, the deck's is not.

        A user constant of the same name is left alone.
        """
        offset = self._temperature_offset
        if offset == 0.0:
            return expr
        params = self._tmm.parameters

        def deck(match: re.Match[str]) -> str:
            name = match.group(0)
            if params.contains(name):
                return name
            return f"({name} - {offset!r})"

        return _NODE_T_REF_RE.sub(deck, expr)

    # -------------------------------------------------------- block parsers

    def parse_locals(self, text: str) -> dict[str, str]:
        """Parse a ``$LOCALS`` block; returns and caches the substitution dict.

        A local constant given by an expression of numbers and of the ones
        before it is replaced by its value: ``2 * L`` with ``L = 1 + 2`` is 6.
        """
        self._locals = {}
        for block in self._texts_of("$LOCALS", text):
            self._read_locals(block)
        return dict(self._locals)

    def _read_locals(self, text: str) -> None:
        for type_name, section in self._split_by_type_header(text, default=""):
            for match in _CONSTANT_DEF_RE.finditer(section):
                kind = (match.group(1) or type_name).upper()
                expr = _apply_substitutions(match.group(3).strip(), self._locals)
                self._locals[match.group(2)] = _local_value(expr, kind)

    def parse_constants(
        self,
        text: str,
        subs: dict[str, str] | None = None,
    ) -> None:
        """Parse a ``$CONSTANTS`` block into ``tm.parameters``.

        One that is in the model already keeps its value there.
        """
        for block in self._texts_of("$CONSTANTS", text):
            self._read_constants(block, self._effective_subs(subs))

    def _read_constants(self, text: str, subs: dict[str, str]) -> None:
        text = _apply_substitutions(text, subs)
        # Walk type sections; default to REAL. A definition's own type
        # (``INTEGER*N = 9;``) overrides its section's.
        sections = self._split_by_type_header(text)
        for type_name, section_text in sections:
            for match in _CONSTANT_DEF_RE.finditer(section_text):
                kind = (match.group(1) or type_name).upper()
                name = match.group(2)
                expr = match.group(3).strip()
                if kind == "CHARACTER":
                    # Character constants are literal strings only.
                    string = _character_literal(expr)
                    if string is None:
                        log.warning(
                            f"$CONSTANTS '{name}': {expr!r} is not a character literal; skipping"
                        )
                        continue
                    self._add_constant(name, string)
                    continue
                value = self._safe_constant_value(name, self._deck_expression(expr))
                if value is None:
                    continue
                self._add_constant(name, int(value) if kind == "INTEGER" else float(value))

    def _add_constant(self, name: str, value: float | str) -> None:
        params = self._tmm.parameters
        # A deck read in parts gives its constants each time.
        if not (params.contains(name) and params.get_parameter(name) == value):
            params.add_parameter(name, value)

    def parse_arrays(
        self,
        text: str,
        subs: dict[str, str] | None = None,
    ) -> None:
        """Parse a ``$ARRAYS`` block.

        Each 2-D array (``Name(cols, rows)``) is stored as a numpy array on
        ``self._arrays``.  One of two columns is also a table of
        ``tm.parameters``, which the formulas call by the array's name; one of
        more columns, a :class:`pycanha_core.tmm.LookupTableVec1D` in
        ``tm.thermal_data.tables``.  Higher-dim and 1-D arrays are skipped with
        a log entry.
        """
        for block in self._texts_of("$ARRAYS", text):
            self._read_arrays(block, self._effective_subs(subs))

    def _read_arrays(self, text: str, subs: dict[str, str]) -> None:
        text = _apply_substitutions(text, subs)
        if _TABLE_KEYWORD_RE.search(text):
            log.error(
                "$TABLE blocks are not supported yet; skipping. "
                "# TODO: support $TABLE multi-axis arrays."
            )

        for match in _ARRAY_DEF_RE.finditer(text):
            name = match.group(1)
            cols = int(match.group(2))
            rows = int(match.group(3))
            body = match.group(4)
            try:
                values = _parse_array_values(body, cols * rows)
            except ValueError as exc:
                log.warning(f"$ARRAYS '{name}': could not parse values ({exc}); skipping")
                continue
            if cols < 2:
                log.warning(
                    f"$ARRAYS '{name}': only 2-D+ arrays are supported in this phase; skipping"
                )
                continue
            try:
                table = np.array(values, dtype=float).reshape((rows, cols))
            except ValueError as exc:
                log.warning(f"$ARRAYS '{name}': shape {(rows, cols)} mismatch ({exc}); skipping")
                continue
            self._arrays[name] = table
            if cols == 2:
                self._add_array_table(name, table)
            else:
                self._register_array_table(name, table)

        # 1-D-only arrays: log and ignore (no snapshot use).
        for match in _ARRAY_1D_RE.finditer(text):
            name = match.group(1)
            log.warning(f"$ARRAYS '{name}': 1-D-only arrays are skipped in this phase")

    def _register_array_table(self, name: str, table: np.ndarray) -> None:
        """Register an array of more than two columns as a LookupTableVec1D in ThermalData."""
        thermal_data = getattr(self._tmm, "thermal_data", None)
        if thermal_data is None:
            return
        tables_attr = getattr(thermal_data, "tables", None)
        lookup_cls = getattr(pcc.tmm, "LookupTableVec1D", None)
        if tables_attr is None or lookup_cls is None:
            return
        try:
            x = np.ascontiguousarray(table[:, 0], dtype=float)
            y = np.ascontiguousarray(table[:, 1:], dtype=float)
            lookup = lookup_cls(x, y)
            tables_attr.add_table(name, lookup)
        except Exception as exc:
            log.warning(f"$ARRAYS '{name}': could not register LookupTableVec1D ({exc})")

    def _add_array_table(self, name: str, table: np.ndarray) -> None:
        """Make an array of x, y pairs a table of the model, called by its name in formulas.

        Linear between the points, and the end value outside them. The x stay in
        the deck's scale, as the array and the arguments of its calls are.
        """
        try:
            lookup = pcc.tmm.LookupTable1D(
                np.ascontiguousarray(table[:, 0]), np.ascontiguousarray(table[:, 1])
            )
            self._tmm.parameters.add_generated_table(_ORIGIN, name, lookup)
        except ValueError as exc:
            log.warning(
                f"$ARRAYS '{name}': could not be made a table ({exc}); "
                "an expression that interpolates it is not read"
            )

    def parse_nodes(
        self,
        text: str,
        subs: dict[str, str] | None = None,
    ) -> None:
        """Parse a ``$NODES`` block."""
        self._read_nodes("\n".join(self._texts_of("$NODES", text)), self._effective_subs(subs))
        self._apply_pending_formulas()

    def _read_nodes(self, text: str, subs: dict[str, str], *, only_inactive: bool = False) -> None:
        deck_nodes: dict[int, _DeckNode] = {}
        for definition in _split_definitions(text):
            if only_inactive and definition.lstrip()[0] not in "Xx":
                continue
            node = self._parse_one_node(_apply_substitutions(definition, subs))
            if node is None:
                continue
            if node.number in deck_nodes:
                log.warning(
                    f"$NODES: node {node.number} is defined more than once; "
                    "the first definition is kept"
                )
                continue
            deck_nodes[node.number] = node
        inactive = [node for node in deck_nodes.values() if node.node_type is None]
        if inactive:
            self._inactive_nodes.update((node.number, node) for node in inactive)
            log.info(
                f"$NODES: {len(inactive)} inactive node(s) left out of the model: "
                f"{_first(f'X{node.number}' for node in inactive)}"
            )
        self._add_deck_nodes(node for node in deck_nodes.values() if node.node_type is not None)
        if self._nodes_without_t:
            nodes = self._nodes_without_t
            log.warning(
                f"$NODES: {len(nodes)} node(s) without a temperature, taken as 0 in the deck's "
                f"scale ({self._temperature_offset!r} K): {_first(nodes)}"
            )
            self._nodes_without_t = []
        if self._kelvin_expressions:
            nodes = self._kelvin_expressions
            log.warning(
                f"$NODES: TEMP = K applies to literal temperatures; the T of {len(nodes)} "
                f"node(s) ({_first(nodes)}) is an expression, read in the deck's scale"
            )
            self._kelvin_expressions = []

    def parse_conductors(
        self,
        text: str,
        subs: dict[str, str] | None = None,
        conductor_type: str | Sequence[str] = ("GL", "GR"),
    ) -> None:
        """Parse a ``$CONDUCTORS`` block.

        ``conductor_type`` filters which conductor kinds to ingest.  Pass a
        single string (``"GL"``, ``"GR"``) or a sequence (``("GL", "GR")``).
        Conductors of types not listed are silently dropped.
        """
        if isinstance(conductor_type, str):
            wanted = {conductor_type.upper()}
        else:
            wanted = {ct.upper() for ct in conductor_type}
        blocks = self._texts_of("$CONDUCTORS", text)
        self._read_conductors("\n".join(blocks), self._effective_subs(subs), wanted)
        self._apply_pending_formulas()

    def _read_conductors(self, text: str, subs: dict[str, str], wanted: set[str]) -> None:
        first_nodes: dict[str, list[str | int]] = {"GL": [], "GR": []}
        second_nodes: dict[str, list[str | int]] = {"GL": [], "GR": []}
        values: dict[str, list[str | float]] = {"GL": [], "GR": []}
        symbolic: dict[str, list[tuple[int, int, str]]] = {"GL": [], "GR": []}
        for definition in _split_definitions(text):
            # Nearly all the conductors of a large deck are plain numbers, and
            # there can be millions of them: only the others are read in detail.
            match = _NUMERIC_CONDUCTOR_RE.fullmatch(definition)
            if match is not None:
                kind, node_1, node_2, number = match.groups()
                if kind not in wanted:
                    continue
                first_nodes[kind].append(node_1)
                second_nodes[kind].append(node_2)
                values[kind].append(number)
                continue
            conductor = self._parse_one_conductor(_apply_substitutions(definition, subs), wanted)
            if conductor is None:
                continue
            kind, n1, n2, value = conductor
            if isinstance(value, str):
                symbolic[kind].append((n1, n2, value))
            else:
                first_nodes[kind].append(n1)
                second_nodes[kind].append(n2)
                values[kind].append(value)

        left_out = 0
        parallel: dict[tuple[str, int, int], int] = {}
        for kind in ("GL", "GR"):
            if kind not in wanted:
                continue
            numeric = (
                np.fromiter(map(int, first_nodes[kind]), np.int64, len(first_nodes[kind])),
                np.fromiter(map(int, second_nodes[kind]), np.int64, len(second_nodes[kind])),
                np.fromiter(map(float, values[kind]), np.float64, len(values[kind])),
            )
            left_out += self._add_conductors(kind, numeric, symbolic[kind], parallel)
        if left_out:
            log.warning(
                f"$CONDUCTORS: {left_out} conductor(s) that reach an inactive node "
                "left out of the model"
            )
        _log_parallel_conductors("$CONDUCTORS", parallel)

    # --------------------------------------------- files with one block

    def parse_locals_file(
        self, filepath: str | Path, *, relocate_includes: bool = False
    ) -> dict[str, str]:
        """:meth:`parse_locals` for a file with the contents of a ``$LOCALS`` block."""
        return self.parse_locals(self._text_of_file(filepath, relocate_includes=relocate_includes))

    def parse_constants_file(
        self,
        filepath: str | Path,
        subs: dict[str, str] | None = None,
        *,
        relocate_includes: bool = False,
    ) -> None:
        """:meth:`parse_constants` for a file with the contents of a ``$CONSTANTS`` block."""
        self.parse_constants(
            self._text_of_file(filepath, relocate_includes=relocate_includes), subs
        )

    def parse_arrays_file(
        self,
        filepath: str | Path,
        subs: dict[str, str] | None = None,
        *,
        relocate_includes: bool = False,
    ) -> None:
        """:meth:`parse_arrays` for a file with the contents of a ``$ARRAYS`` block."""
        self.parse_arrays(self._text_of_file(filepath, relocate_includes=relocate_includes), subs)

    def parse_nodes_file(
        self,
        filepath: str | Path,
        subs: dict[str, str] | None = None,
        *,
        relocate_includes: bool = False,
    ) -> None:
        """:meth:`parse_nodes` for a file with the contents of a ``$NODES`` block."""
        self.parse_nodes(self._text_of_file(filepath, relocate_includes=relocate_includes), subs)

    def parse_conductors_file(
        self,
        filepath: str | Path,
        subs: dict[str, str] | None = None,
        conductor_type: str | Sequence[str] = ("GL", "GR"),
        *,
        relocate_includes: bool = False,
    ) -> None:
        """:meth:`parse_conductors` for a file with the contents of a ``$CONDUCTORS`` block."""
        self.parse_conductors(
            self._text_of_file(filepath, relocate_includes=relocate_includes), subs, conductor_type
        )

    # ------------------------------------------- stubs for later phases

    def parse_events(self, text: str, subs: dict[str, str] | None = None) -> None:
        _ = subs
        self._block_texts["$EVENTS"] = text
        # The block is kept but nothing is built from it, and the method
        # returns None either way, so this record is the caller's only signal.
        log.warning("$EVENTS parsing is not implemented yet; the block was stored, not applied")

    def parse_subroutines(self, text: str, subs: dict[str, str] | None = None) -> None:
        _ = subs
        self._keep_operations("$SUBROUTINES", text)

    def parse_initial(self, text: str, subs: dict[str, str] | None = None) -> None:
        _ = subs
        self._keep_operations("$INITIAL", text)

    def parse_execution(self, text: str, subs: dict[str, str] | None = None) -> None:
        _ = subs
        self._keep_operations("$EXECUTION", text)

    def parse_variables1(self, text: str, subs: dict[str, str] | None = None) -> None:
        _ = subs
        self._keep_operations("$VARIABLES1", text)

    def parse_variables2(self, text: str, subs: dict[str, str] | None = None) -> None:
        _ = subs
        self._keep_operations("$VARIABLES2", text)

    def _keep_operations(self, block: str, text: str) -> None:
        """Keep an operations block, and say that it is not applied."""
        self._block_texts[block] = text
        count = count_statements(text)
        if count:
            # The model is built without these statements (loads, boundary
            # temperatures, case switches...), so its results can differ.
            statements = "1 statement" if count == 1 else f"{count} statements"
            log.warning(
                f"{block}: {statements} not applied to the model "
                "(emit_python_script=True writes them as a Python sketch)"
            )

    def parse_outputs(self, text: str, subs: dict[str, str] | None = None) -> None:
        _ = subs
        self._block_texts["$OUTPUTS"] = text
        # As for $EVENTS: stored, not applied, and nothing in the return value
        # says so.
        log.warning("$OUTPUTS parsing is not implemented yet; the block was stored, not applied")

    # -------------------------------------------------- internal helpers

    def _effective_subs(self, subs: dict[str, str] | None) -> dict[str, str]:
        return self._locals if subs is None else subs

    def _safe_constant_value(self, name: str, expr: str) -> float | None:
        try:
            return esatan_float(expr)
        except ValueError:
            pass
        # Allow simple arithmetic over already-registered parameters.
        try:
            return safe_arithmetic(expr, parameters=self._parameter_values())
        except SafeEvalError as exc:
            log.warning(
                f"$CONSTANTS '{name}': expression {expr!r} cannot be evaluated as a "
                f"plain constant ({exc}); skipping"
            )
            return None

    def _parameter_values(self) -> dict[str, float]:
        params = self._tmm.parameters
        # ``data`` exposes the underlying mapping (per pycanha-core API).
        try:
            data = params.data
        except AttributeError:
            return {}
        out: dict[str, float] = {}
        for key, value in data.items():
            if isinstance(value, str):  # $CHARACTER constants
                continue
            try:
                out[key] = float(value)
            except (TypeError, ValueError):
                continue
        return out

    @staticmethod
    def _split_by_type_header(text: str, default: str = "REAL") -> list[tuple[str, str]]:
        """Split text into ``[(type_name, section_text), ...]`` chunks."""
        positions = list(_TYPE_HEADER_RE.finditer(text))
        if not positions:
            return [(default, text)]
        result: list[tuple[str, str]] = []
        # Anything before the first header gets the default type.
        if positions[0].start() > 0:
            head = text[: positions[0].start()].strip()
            if head:
                result.append((default, head))
        for i, match in enumerate(positions):
            type_name = match.group(1).upper()
            start = match.end()
            end = positions[i + 1].start() if i + 1 < len(positions) else len(text)
            result.append((type_name, text[start:end]))
        return result

    def _parse_one_node(self, definition: str) -> _DeckNode | None:
        text = definition.strip()
        if not text:
            return None
        head_match = _NODE_HEAD_RE.match(text)
        if head_match is None:
            log.error(f"$NODES: cannot parse node head in {text!r}; skipping")
            return None
        prefix = head_match.group(1).upper()
        node_num = int(head_match.group(2))

        rest = text[head_match.end() :]
        # Detect supernode merge syntax: "= A:5 + B:12" or any colon path. A
        # colon inside the label is not one ('<model>:<shell>').
        if ":" in _without_strings(text):
            log.error(
                f"$NODES: submodel/supernode references not supported yet in {text!r}; "
                "skipping. # TODO: support submodels."
            )
            return None

        values: dict[str, float] = {}
        unread: set[str] = set()
        first_pending = len(self._pending_formulas)
        for attr_name, expr in _node_entity_assignments(node_num, rest):
            if attr_name not in ESATAN_NODE_ATTRS:
                continue
            python_attr = ESATAN_NODE_ATTRS[attr_name]
            value = self._resolve_node_attribute_value(node_num, attr_name, expr)
            if value is None:
                unread.add(python_attr)
                continue
            values[python_attr] = value
            if attr_name == "T":
                self._initial_temps[node_num] = value

        if prefix == "X":
            # Outside the network there is nothing for a formula to set.
            del self._pending_formulas[first_pending:]
            return _DeckNode(node_num, None, values, frozenset(unread))
        if "T" not in values:
            # The value given by an expression comes once the network is built.
            values["T"] = self._temperature_offset
            if not any(formula.kind == "T" for formula in self._pending_formulas[first_pending:]):
                self._nodes_without_t.append(node_num)
        node_type = pcc.NodeType.BOUNDARY if prefix == "B" else pcc.NodeType.DIFFUSIVE
        return _DeckNode(node_num, node_type, values, frozenset(unread))

    def _add_deck_nodes(self, nodes: Iterable[_DeckNode]) -> None:
        """Add the nodes of a deck, one bulk insertion per type and set of attributes.

        An attribute the deck gives no number for is left out of the insertion,
        so that it counts as a value nobody has given.
        """
        groups: dict[tuple[pcc.NodeType | None, tuple[str, ...]], list[_DeckNode]] = {}
        for node in nodes:
            groups.setdefault((node.node_type, tuple(sorted(node.values))), []).append(node)
        for (node_type, names), members in groups.items():
            self._tmm.add_nodes(
                np.array([node.number for node in members], dtype=np.int64),
                node_type,
                **{
                    name: np.array([node.values[name] for node in members], dtype=np.float64)
                    for name in names
                },
                source=_ORIGIN,
            )

    def _resolve_node_attribute_value(
        self,
        node_num: int,
        attr_name: str,
        expr: str,
    ) -> float | None:
        """Return a numeric value for a node attribute, or ``None``.

        ``None`` is also the value of one that the deck leaves undefined
        (``ALP = U``).  Pure numbers and constant arithmetic (the hot path) are returned
        directly.  Anything referencing a symbol is recorded as a pending
        formula (attached once the network is fully built) and ``None`` is
        returned so the attribute keeps its default until the formula is
        applied.  A temperature is returned in kelvin, and its formula adds
        the offset of the deck's scale.
        """
        clean = sanitise_d_notation(expr).strip().rstrip(";").strip()
        if clean == _UNDEFINED:
            return None
        offset = 0.0
        if attr_name == "T":
            if self._nodes_in_kelvin:
                try:
                    return esatan_float(clean)
                except ValueError:
                    if _LITERAL_RE.search(_DESIGNATED_RE.sub("", clean)):
                        self._kelvin_expressions.append(node_num)
            offset = self._temperature_offset
        clean = self._deck_expression(clean)
        try:
            return esatan_float(clean) + offset
        except ValueError:
            pass
        try:
            return safe_arithmetic(clean) + offset
        except SafeEvalError:
            pass
        if offset != 0.0:
            clean = f"({clean}) + {offset!r}"
        if attr_name in FORMULA_ENTITY_ATTRS:
            self._pending_formulas.append(_PendingFormula(clean, attr_name, node_num))
        else:
            log.warning(
                f"{attr_name}{node_num}: attribute {attr_name!r} cannot carry a "
                f"formula ({clean!r}); no formula attached."
            )
        return None

    def _parse_one_conductor(
        self,
        definition: str,
        wanted: set[str],
    ) -> tuple[str, int, int, float | str] | None:
        """``(kind, node, node, value)`` of a GL or a GR, or ``None``.

        The value is a number, or the expression that gives it.
        """
        text = definition.strip()
        gl_match = _GL_RE.match(text)
        gr_match = _GR_RE.match(text)
        if gl_match is None and gr_match is None:
            other = _OTHER_COND_RE.match(text)
            if other is not None:
                kind = other.group(1).upper()
                if kind in wanted:
                    log.error(
                        f"$CONDUCTORS: unsupported syntax {text[:60]!r}; skipping. "
                        f"# TODO: support {kind} parallel-sequence form."
                    )
            return None

        if gl_match is not None:
            kind = "GL"
            n1, n2, expr = (
                int(gl_match.group(1)),
                int(gl_match.group(2)),
                gl_match.group(3),
            )
        elif gr_match is not None:
            kind = "GR"
            n1, n2, expr = (
                int(gr_match.group(1)),
                int(gr_match.group(2)),
                gr_match.group(3),
            )
        else:
            return None

        if kind not in wanted:
            return None

        # Fast path: pure number or constant arithmetic -> a value.
        clean_expr = self._deck_expression(sanitise_d_notation(expr).rstrip(";").strip())
        try:
            return kind, n1, n2, esatan_float(clean_expr)
        except ValueError:
            pass
        try:
            return kind, n1, n2, safe_arithmetic(clean_expr)
        except SafeEvalError:
            return kind, n1, n2, clean_expr

    def _add_conductors(
        self,
        kind: str,
        numeric: tuple[np.ndarray, np.ndarray, np.ndarray],
        symbolic: list[tuple[int, int, str]],
        parallel: dict[tuple[str, int, int], int],
    ) -> int:
        """Add the conductors of one kind to the model; returns how many are left out.

        Those that reach an inactive node are left out. The ones of a pair,
        also those read before, are added into one coupling, whose value is the
        sum of the numeric ones: 0 when there is none, so that the formula of the
        others has a coupling to write to. ``parallel`` takes the number of
        conductors of each pair that has more than one.
        """
        read = self._conductors[kind]
        first, second, values = numeric
        inactive = np.fromiter(self._inactive_nodes, np.int64, len(self._inactive_nodes))
        active = ~(np.isin(first, inactive) | np.isin(second, inactive))
        left_out = len(active) - int(np.count_nonzero(active))
        first, second, values = first[active], second[active], values[active]
        new_symbolic: set[tuple[int, int]] = set()
        for n1, n2, expr in symbolic:
            if n1 in self._inactive_nodes or n2 in self._inactive_nodes:
                left_out += 1
                continue
            pair = (min(n1, n2), max(n1, n2))
            read.expressions.setdefault(pair, []).append(expr)
            new_symbolic.add(pair)
        if len(first) == 0 and not new_symbolic:
            return left_out

        # One row per numeric conductor, and one per pair with expressions.
        earlier = sum(len(block[2]) for block in read.numeric)
        read.numeric.append((np.minimum(first, second), np.maximum(first, second), values))
        pairs = list(read.expressions)
        low = np.concatenate(
            [block[0] for block in read.numeric] + [np.array([a for a, _ in pairs], np.int64)]
        )
        high = np.concatenate(
            [block[1] for block in read.numeric] + [np.array([b for _, b in pairs], np.int64)]
        )
        value = np.concatenate([block[2] for block in read.numeric] + [np.zeros(len(pairs))])
        rows = len(value) - len(pairs)
        count = np.ones(len(value), np.int64)
        count[rows:] = 0
        is_new = np.ones(len(value), np.bool_)
        is_new[:earlier] = False
        is_new[rows:] = [pair in new_symbolic for pair in pairs]
        formula_of = np.full(len(value), -1, np.int64)
        formula_of[rows:] = np.arange(len(pairs))

        order = np.lexsort((high, low))
        low, high = low[order], high[order]
        start = np.flatnonzero(
            np.concatenate(([True], (low[1:] != low[:-1]) | (high[1:] != high[:-1])))
        )
        low, high = low[start], high[start]
        value = np.add.reduceat(value[order], start)
        count = np.add.reduceat(count[order], start)
        formula_of = np.maximum.reduceat(formula_of[order], start)
        is_new = np.logical_or.reduceat(is_new[order], start)

        for i in np.flatnonzero(formula_of >= 0):
            pair = pairs[formula_of[i]]
            if count[i] > 0:
                read.numeric_sums[pair] = float(value[i])
            count[i] += len(read.expressions[pair])
            if is_new[i]:
                self._pending_pairs[kind, *pair] = None
        for i in np.flatnonzero(is_new & (count > 1)):
            parallel[kind, int(low[i]), int(high[i])] = int(count[i])

        couplings = (
            self._tmm.conductive_couplings if kind == "GL" else self._tmm.radiative_couplings
        )
        couplings.add_couplings(
            low[is_new],
            high[is_new],
            value[is_new],
            pcc.tmm.CouplingMerge.OVERWRITE,
            source=_ORIGIN,
        )
        return left_out

    def _apply_pending_formulas(self) -> None:
        """Read the expressions found since the last call, now their network is built.

        They become formulas of the model. One that interpolates an array
        (``INTRP1``, ``NODFN1``, ``CNDFN1``) calls the table of that array. The
        temperature of a diffusive node is an initial value, which the solution
        changes: its expression gives the value and no formula.

        An expression that cannot be read leaves its entity at the value of its
        numeric conductors, or at zero; one record says how many there are.
        """
        pendings = [
            *self._pending_formulas,
            *(
                _PendingFormula(self._conductors[kind].formula((n1, n2)), kind, n1, n2)
                for kind, n1, n2 in self._pending_pairs
            ),
        ]
        self._pending_formulas = []
        self._pending_pairs = {}
        if not pendings:
            return
        network = self._tmm.network
        formulas = self._tmm.formulas
        generated: list[pcc.parameters.GeneratedFormula] = []
        by_target: dict[str, _PendingFormula] = {}
        initial: dict[int, pcc.parameters.Formula] = {}
        failed: list[tuple[_PendingFormula, str]] = []
        for pending in pendings:
            try:
                entity = pending.entity(network)
                if not entity.exists():
                    # No formula of the model could run with this one in it.
                    failed.append((pending, "a node that is not in the model"))
                    continue
                expr = calls_as_tables(
                    self._inline_node_attributes(self._deck_temperatures(pending.expr))
                )
                if pending.kind == "T" and (
                    self._tmm.nodes.get_type(pending.node1) is pcc.NodeType.DIFFUSIVE
                ):
                    initial[pending.node1] = formulas.create_formula(entity, expr)
                    continue
            except (ValueError, RuntimeError) as exc:
                failed.append((pending, str(exc)))
                continue
            generated.append(pcc.parameters.GeneratedFormula(entity, expr))
            by_target[entity.string_representation()] = pending

        report = formulas.add_generated_formulas(_ORIGIN, generated)
        failed.extend(
            (by_target[refused.target.string_representation()], refused.message)
            for refused in report.failed
        )
        if failed:
            for pending, reason in failed:
                log.debug(f"{pending.label} = {pending.expr}: {reason}")
            shown = "; ".join(f"{pending.label} ({reason})" for pending, reason in failed[:_SHOWN])
            log.error(
                f"{len(failed)} of {len(pendings)} expressions of nodes and conductors could not "
                "be read. These values are zero, or only the sum of the numeric conductors of "
                f"the pair, so the results will be wrong: {shown}"
                f"{'; ...' if len(failed) > _SHOWN else ''}"
            )
        self._set_initial_temperatures(initial)

    def _set_initial_temperatures(self, initial: dict[int, pcc.parameters.Formula]) -> None:
        """Apply the formulas, and give the diffusive nodes in ``initial`` the value of theirs.

        An expression may read other nodes and conductors, which may depend on
        these temperatures in turn: the values are computed until they stay the
        same, which takes one pass more than there are links in the chain.
        """
        formulas = self._tmm.formulas
        numbers = np.fromiter(initial, np.int64, len(initial))
        previous = np.full(len(initial), np.nan)
        changed = numbers
        for _ in range(len(initial) + 1):
            formulas.apply_formulas()
            values = np.array([formula.get_value() for formula in initial.values()])
            if np.array_equal(values, previous, equal_nan=True):
                return
            self._tmm.nodes.set_values(pcc.tmm.NodeAttribute.T, numbers, values, source=_ORIGIN)
            changed, previous = numbers[values != previous], values
        formulas.apply_formulas()
        log.error(
            f"$NODES: the initial temperatures of {len(changed)} node(s) depend on each other, "
            f"so they are not the ones of the deck: {_first(changed)}"
        )

    def _inline_node_attributes(self, expr: str) -> str:
        """Replace ``A``/``ALP``/``EPS``/``FX``/``FY``/``FZ`` of a node by its value.

        The formula engine has entities for T, C, the heat sources and the
        conductors only. These geometric entities are fixed data in a deck,
        so their value can stand in for them; so can the one of any entity of
        an inactive node, which is outside the network. A user constant of the
        same name is left alone.
        """
        nodes = self._tmm.nodes
        params = self._tmm.parameters

        def value(match: re.Match[str]) -> str:
            name = match.group(0)
            num = int(match.group(2))
            if params.contains(name) or not nodes.is_node(num):
                return name
            getter = getattr(nodes, "get_" + ESATAN_NODE_ATTRS[match.group(1).upper()])
            # In parentheses: a negative value must stay one operand (-0.5**2).
            return f"({float(getter(num))!r})"

        def inactive_value(match: re.Match[str]) -> str:
            node = self._inactive_nodes.get(int(match.group(2)))
            attribute = ESATAN_NODE_ATTRS[match.group(1).upper()]
            if node is None or attribute in node.unread or params.contains(match.group(0)):
                return match.group(0)
            return f"({node.values.get(attribute, 0.0)!r})"

        if self._inactive_nodes:
            expr = _NODE_ENTITY_REF_RE.sub(inactive_value, expr)
        return _NODE_ATTR_REF_RE.sub(value, expr)


# ---------------------------------------------------------- module helpers


def _flat_nodes(text: str, model: DeckModel, flat: FlatDeck) -> str:
    """The ``$NODES`` block of a submodel, as one of the main model."""
    definitions: list[str] = []
    for definition in _split_definitions(text):
        node = definition.strip()
        head = _NODE_HEAD_RE.match(node)
        if head is not None:
            number = int(head.group(2)) + (model.offset or 0)
            rest = flat.flat_text(node[head.end(2) :], model, in_nodes=True)
            node = f"{head.group(1)}{number}{rest}"
        definitions.append(node)
    return ";\n".join(definitions)


def _report_submodel_operations(flat: FlatDeck, source: str) -> None:
    """Say that the operations blocks of the submodels are not applied."""
    statements = {
        model.name: sum(
            count_statements(text)
            for block in _OPERATIONS_BLOCKS
            for text in model.blocks.get(block, [])
        )
        for model in flat.submodels
    }
    count = sum(statements.values())
    if count:
        names = _first(name for name, number in statements.items() if number)
        log.warning(
            f"{source}: {count} statement(s) in the operations blocks of the submodels not "
            f"applied to the model: {names}"
        )


def _without_strings(text: str) -> str:
    """``text`` with the content of its quoted strings removed."""
    return re.sub(r"'[^']*'|\"[^\"]*\"", "''", text)


def _node_entity_assignments(node_num: int, rest: str) -> list[tuple[str, str]]:
    """``(ENTITY, expression)`` pairs of a node definition after its head.

    Entities may be given by position, in ESATAN's order, until the first
    one given by name; the rest must be given by name (ESATAN User Manual,
    ``$NODES``): ``D4, 15.0, 3.0;`` is T = 15.0, C = 3.0.
    """
    assignments: list[tuple[str, str]] = []
    by_name = False
    fragments = _split_top_level(rest, ",", keep_empty=True)
    if fragments and not fragments[0]:
        # What precedes the comma after the head.
        fragments = fragments[1:]
    for position, raw_assignment in enumerate(fragments):
        if not raw_assignment:
            # Not legal; taken as "not given", so the later values keep
            # their positions.
            log.warning(
                f"$NODES: empty value at position {position + 1} in the definition "
                f"of node {node_num}; left unset"
            )
            continue
        if "=" in raw_assignment:
            by_name = True
            attr_text, expr = raw_assignment.split("=", 1)
            assignments.append((attr_text.strip().upper(), expr.strip()))
        elif not by_name and position < len(_POSITIONAL_NODE_ATTRS):
            assignments.append((_POSITIONAL_NODE_ATTRS[position], raw_assignment.strip()))
        else:
            log.warning(
                f"$NODES: value {raw_assignment.strip()!r} after an entity given by name "
                f"in the definition of node {node_num}; ignored"
            )
    return assignments


def _character_literal(expr: str) -> str | None:
    """``'text'`` -> ``text`` (a doubled quote is one quote); otherwise ``None``."""
    expr = expr.strip()
    if len(expr) >= 2 and expr[0] == expr[-1] == "'":
        return expr[1:-1].replace("''", "'")
    return None


def _checked_temperature_units(units: object) -> TemperatureUnits:
    """``units`` if it is a valid ``temperature_units``; raises ``ValueError`` otherwise."""
    if units == "auto":
        return "auto"
    if units == "C":
        return "C"
    if units == "K":
        return "K"
    if isinstance(units, int | float) and not isinstance(units, bool) and math.isfinite(units):
        return float(units)
    msg = f'temperature_units must be "auto", "C", "K" or a finite offset to kelvin, not {units!r}'
    raise ValueError(msg)


def _offset(units: TemperatureUnits) -> float:
    """What to add to a temperature in ``units`` to have it in kelvin."""
    if units == "K":
        return 0.0
    return units if isinstance(units, float) else _KELVIN_OFFSET


def _checked_parts(only: DeckPart | Iterable[DeckPart] | None) -> set[str]:
    """The parts of a deck to read: all of them for ``None``."""
    if only is None:
        return set(_PARTS)
    parts: set[str] = {only} if isinstance(only, str) else set(only)
    unknown = parts.difference(_PARTS)
    if unknown or not parts:
        msg = f"only must name some of {', '.join(map(repr, _PARTS))}, not {only!r}"
        raise ValueError(msg)
    return parts


def _refuse_includes(text: str) -> None:
    paths = include_paths(text)
    if paths:
        msg = f"$INCLUDE {paths[0]!r} in a text: read the file that has it instead"
        raise EsatanParseError(msg)


def _settings(
    name: str, constants: str, operations: list[tuple[str, str]]
) -> list[tuple[str, str]]:
    """Each place where the deck sets the control constant ``name``: ``(block, expression)``.

    A setting is a definition in ``$CONSTANTS`` or an assignment in an
    operations block; ``200.0 + TABS`` reads it and does not count.
    """
    found = [
        ("$CONSTANTS", match.group(3).strip())
        for match in _CONSTANT_DEF_RE.finditer(constants)
        if match.group(2).upper() == name
    ]
    assignment = re.compile(rf"(?<![\w.]){name}\s*=(?!=)\s*([^;]+)", re.IGNORECASE)
    for block, text in operations:
        for line in code_lines(text):
            found.extend(
                (block, match.group(1).strip())
                for match in assignment.finditer(_without_strings(line))
            )
    return found


def _number(expr: str) -> float | None:
    """The value of a constant expression, or ``None``."""
    try:
        return esatan_float(expr)
    except ValueError:
        pass
    try:
        return safe_arithmetic(expr)
    except SafeEvalError:
        return None


def _local_value(expr: str, kind: str) -> str:
    """The text that stands for a local constant: its value, or ``expr`` if it has none."""
    try:
        esatan_float(expr)
    except ValueError:
        pass
    else:
        return expr
    try:
        value = safe_arithmetic(sanitise_d_notation(expr))
    except SafeEvalError:
        return expr
    # Without a declared type, a constant has the one of its value.
    if kind == "INTEGER" or (not kind and _REAL_LITERAL_RE.search(expr) is None):
        return str(int(value))
    return repr(value)


def _apply_substitutions(text: str, subs: dict[str, str]) -> str:
    """Each name of ``subs`` outside a character string replaced by its value.

    A value that is an expression or a negative number goes in parentheses,
    unless it stands alone (``T = L;``, ``GL(L, 2)``, ``L[C]``).
    """
    if not subs:
        return text

    def value_of(match: re.Match[str]) -> str:
        value = subs.get(match.group(0))
        if value is None:
            return match.group(0)
        if _PLAIN_VALUE_RE.fullmatch(value):
            return value
        before = text[: match.start()].rstrip()[-1:]
        after = text[match.end() :].lstrip()[:1]
        if before in ("", "=", ",", "(") and after in ("", ",", ";", ")", "["):
            return value
        return f"({value})"

    return _STRING_OR_NAME_RE.sub(value_of, text)


def _first(items: Iterable[object]) -> str:
    """The first items, separated by commas, and "..." when there are more."""
    shown = list(map(str, items))
    return ", ".join(shown[:_SHOWN]) + (", ..." if len(shown) > _SHOWN else "")


def _split_definitions(text: str) -> list[str]:
    """The definitions of a data block, cut at each ``;`` outside a quoted string."""
    definitions: list[str] = []
    held: list[str] = []
    quote = ""
    for piece in text.split(";"):
        if quote or "'" in piece or '"' in piece:
            for char in piece:
                if char == quote:
                    quote = ""
                elif not quote and char in ("'", '"'):
                    quote = char
        if quote:
            # The ';' belongs to a string.
            held.append(piece)
            continue
        definition = ";".join([*held, piece]) if held else piece
        held = []
        if definition and not definition.isspace():
            definitions.append(definition)
    if held:
        definitions.append(";".join(held))
    return definitions


def _split_top_level(text: str, sep: str, *, keep_empty: bool = False) -> list[str]:
    """Split ``text`` on top-level occurrences of ``sep``, respecting parens and strings.

    A separator inside ``GL(1,2)`` or ``CNDFN1(...)`` does not split, and
    neither a separator nor a parenthesis inside a quoted string counts:
    ``D7 = 'PANEL;A(1', T = 0.0;`` is one definition.  Each fragment is
    stripped and empty fragments are dropped, unless ``keep_empty``.
    """
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    quote = ""
    for ch in text:
        if quote:
            if ch == quote:
                quote = ""
            buf.append(ch)
            continue
        if ch in ("'", '"'):
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == sep and depth == 0:
            parts.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    parts.append("".join(buf).strip())
    if keep_empty:
        return parts
    return [p for p in parts if p]


def _log_parallel_conductors(source: str, counts: dict[tuple[str, int, int], int]) -> None:
    """One INFO record for the parallel conductors added into one coupling."""
    if not counts:
        return
    shown = _first(f"{k}({a},{b}) x{c}" for (k, a, b), c in counts.items())
    pairs = "1 node pair has" if len(counts) == 1 else f"{len(counts)} node pairs have"
    log.info(f"{source}: {pairs} parallel conductors, added into one coupling each: {shown}")


_ARRAY_SHORTHAND_RE = re.compile(r"(\d+)\s*@\s*(.+)")


def _parse_array_values(body: str, expected: int) -> list[float]:
    """Parse the comma-separated value list of a ``$ARRAYS`` declaration."""
    raw_tokens = _split_top_level(body, ",")
    out: list[float] = []
    for raw_token in raw_tokens:
        token = raw_token.strip()
        if not token:
            continue
        match = _ARRAY_SHORTHAND_RE.match(token)
        if match:
            count = int(match.group(1))
            value = esatan_float(match.group(2).strip())
            out.extend([value] * count)
            continue
        out.append(esatan_float(token))
    if len(out) != expected:
        msg = f"expected {expected} values, parsed {len(out)}"
        raise ValueError(msg)
    return out
