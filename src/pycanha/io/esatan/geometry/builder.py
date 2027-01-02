"""Interpret an ESATAN statement stream into a :class:`~pycanha.gmm.GeometryModel`.

The interpretation is a single forward pass with a symbol table, because the
language itself is sequential: a name must be declared before it is assigned,
and a shell must exist before it is combined or cut.

Everything the format can express that pycanha cannot is *dropped with a
diagnostic* rather than guessed at or silently approximated; the diagnostics
carry stable codes so a caller can tell an expected reduction from a surprise.

Three behaviours of the format are not obvious from a file alone and are worth
stating outright, because getting any of them backwards silently misplaces
geometry rather than raising:

* ``ROTATE`` applies three rotations about the **fixed** global axes in the
  order X, Y, Z, and composes with whatever transformation the object already
  carries -- so a rotation after a translation rotates that translation too.
* ``clear = TRUE`` discards the accumulated transformation **entirely**,
  translation included, before applying the new rotation.
* Within a surface, faces run with **parametric direction 1 varying fastest**,
  which is the order both ESATAN and STEP-TAS use, so ``nbase`` and ``ndelta``
  land on the same faces here as they do in the source.
"""

from __future__ import annotations

import bisect
import dataclasses
import itertools
import math
from typing import TYPE_CHECKING, Literal, get_args

import numpy as np
import pycanha_core as pcc

# Imported from the defining modules rather than from `pycanha.gmm`: a model
# reaches this package through its own `io` accessor, so going through the
# package __init__ would close an import cycle.
from pycanha.gmm.materials import Color, OpticalMaterial
from pycanha.gmm.scene import GeometryGroup, GeometryGroupCutted, GeometryItem
from pycanha.gmm.thermalmesh import ThermalMesh, with_side
from pycanha.gmm.transformations import CoordinateTransformation

from ...shapes import HALF_SPACE_SIZE, half_space_placement
from ..flattening import DeckModel, FlatDeck, checked_offsets
from ..includes import IncludeResolver
from ..lang import ast
from ..lang.diagnostics import DiagnosticCollector
from ..lang.evaluate import EvaluationError, as_int, evaluate
from ..lang.parser import INCLUDE_SUFFIXES as _INCLUDE_SUFFIXES
from ..lang.parser import parse_file
from .deferred import (
    DEFERRED_CALLS,
    ConductiveInterface,
    Deferred,
    FaceAttributes,
    GeometryReferenceGroup,
    NonGeometricNode,
    SideLabel,
    SolidPrimitive,
    ThroughThickness,
)
from .mappings import (
    ACTIVITY,
    ACTIVITY_ALIASES,
    BOXES,
    CUTTING_ONLY,
    GEOMETRY_ALTERING_PROCEDURES,
    OPTICAL_PROPERTIES,
    OPTICAL_ROW,
    PRIMITIVES,
    PRISMS,
    UNSET_VALUE,
    UNSUPPORTED_CONSTRUCTS,
    UNSUPPORTED_PRIMITIVES,
    Arguments,
    Note,
    SolidFace,
    box_faces,
    box_solid,
    bulk_from_triple,
    esatan_mesh_to_cuts,
    is_uninitialised_bulk,
    prism_faces,
    prism_solid,
    shell_rows,
    split_thickness,
)
from .palette import DEFAULT_COLOUR, colour_of

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping, Sequence
    from pathlib import Path

    import numpy.typing as npt

    from pycanha.io.diagnostics import Diagnostic

    from ..lang.evaluate import Value
    from .mappings import BoxAxes, FlatFourSided, PrismCorners

__all__ = ["ErgTemperatureUnits", "read_erg_into"]

#: The temperature scale of a geometry file's property tables.
type ErgTemperatureUnits = Literal["C", "K"]

#: Declaration keywords that introduce a geometry symbol.
_GEOMETRY_KINDS = frozenset({"GEOMETRY", "SHELL", "ASSEMBLY"})

#: The fields of a BULK value, as the language names them, and their place in the
#: ``[density, specific heat, conductivity]`` triple.
_BULK_FIELDS = {"density": 0, "sp_heat": 1, "cond": 2, "cond1": 2}

#: The conductivities of an orthotropic bulk that have no place in the triple.
_DROPPED_BULK_FIELDS = frozenset({"cond2", "cond3"})

#: Side attributes the model has no place for, by argument prefix, and their codes.
_SIDE_ATTRIBUTES = (
    ("label", "ERG_DROPPED_LABEL"),
    ("criticality", "ERG_DROPPED_CRITICALITY"),
    ("model", "ERG_DROPPED_SUBMODEL"),
)

#: The arguments of a ``faces = {...}`` selection that set node numbers; the
#: others have no per-face place in a mesh.
_FACE_NUMBER_ARGUMENTS = frozenset({"geometry", "faces", "nbase", "ndelta", "error_code"})


@dataclasses.dataclass
class _FaceNumbers:
    """Node numbers that ``faces = {...}`` selections gave one item.

    ``base`` is each side's numbering before the first selection (None for a
    cell with no number); ``given`` the numbers set since, by (side, cell).
    """

    base: dict[int, list[int | None]]
    given: dict[tuple[int, int], int] = dataclasses.field(default_factory=dict)
    statements: list[FaceAttributes] = dataclasses.field(default_factory=list)
    #: The sides whose numbers no start and increment reproduce.
    irregular: set[int] = dataclasses.field(default_factory=set)


@dataclasses.dataclass(frozen=True)
class _RowStep:
    """The increment along direction 2 of a side that no single increment numbers."""

    step: int
    #: Where the numbers were given, for the diagnostics.
    line: int
    source: str | None


@dataclasses.dataclass
class _PropertyTables:
    """The ``DEFINE_PROPERTY`` tables read, and the bulk values taken from them."""

    #: Every table, by name.
    by_name: dict[str, _Property] = dataclasses.field(default_factory=dict)
    #: "bulk.FIELD = table (value)" for every bulk value taken from one.
    frozen: list[str] = dataclasses.field(default_factory=list)


@dataclasses.dataclass
class _CutterShapes:
    """What a name needs in order to cut, beyond the geometry registered for it."""

    #: The solid a box stands for when it cuts (it is read as six faces).
    box_axes: dict[str, BoxAxes] = dataclasses.field(default_factory=dict)
    #: The solid a triangular prism stands for when it cuts (read as walls).
    prism_corners: dict[str, PrismCorners] = dataclasses.field(default_factory=dict)
    #: SHELL_HALF_SPACE names: cutting tools only, never part of the model.
    half_spaces: set[str] = dataclasses.field(default_factory=set)


@dataclasses.dataclass
class _SideRecords:
    """What the side attributes leave for the end of a read."""

    #: What to add to the node numbers of each sub-model, by its name in upper
    #: case; None to drop the names of the sub-models.
    offsets: dict[str, int] | None
    #: Attributes with nowhere to go, by (code, file): the first line and
    #: every "'name' surface n = value", reported once per file.
    dropped: dict[tuple[str, str | None], tuple[int, list[str]]] = dataclasses.field(
        default_factory=dict
    )
    #: The sub-model each side of an item names, by item name and side.
    submodels: dict[str, dict[int, str]] = dataclasses.field(default_factory=dict)
    #: Node numbers set by ``faces = {...}`` selections, by item.
    face_numbers: dict[str, _FaceNumbers] = dataclasses.field(default_factory=dict)


#: 0 °C in each temperature scale a property table may use.
_ZERO_CELSIUS = {"C": 0.0, "K": 273.15}


@dataclasses.dataclass(frozen=True)
class _Property:
    """A ``DEFINE_PROPERTY``: its dependence, interpolation and rows ``(x, value)``.

    ``rows`` is empty when the data is not a table of pairs.
    """

    dependence: str
    interpolation: str
    rows: tuple[tuple[float, float], ...]

    def problem(self) -> str | None:
        """Why a bulk cannot take a value from this property, or None."""
        if self.dependence.upper() != "TEMPERATURE":
            return f"of dependence '{self.dependence}', where a bulk takes temperature tables only"
        if not self.rows:
            return "whose data is not a table of temperature and value pairs"
        if any(b[0] < a[0] for a, b in itertools.pairwise(self.rows)):
            return "whose temperatures are not in increasing order"
        return None

    def at(self, x: float) -> float:
        """The value at temperature *x*; the end values hold outside the table."""
        xs = [row[0] for row in self.rows]
        ys = [row[1] for row in self.rows]
        if self.interpolation.lower().replace("_", "-") == "step-wise":
            return ys[max(bisect.bisect_right(xs, x) - 1, 0)]
        return float(np.interp(x, xs, ys))

    def covers(self, x: float) -> bool:
        return self.rows[0][0] <= x <= self.rows[-1][0]


#: Declaration keywords whose value is a plain number, string or point.
_VALUE_KINDS = frozenset({"REAL", "INTEGER", "LOGICAL", "STRING", "POINT", "COORDINATE"})

#: Statements that transform an already-built object rather than creating one.
_TRANSFORMS = frozenset({"ROTATE", "TRANSLATE"})

#: Both surfaces, in the order ESATAN numbers them.
_BOTH_SIDES = (1, 2)

#: The two per-calculation activity selectors, in the order ACTIVITY pairs them.
_ACTIVITY_ATTRIBUTES = ("radiative_active_side", "conductive_active_side")

#: DEFINE_GEOMETRY_ATTRIBUTES names its per-surface attributes without a side
#: number and applies them to the surfaces listed in ``shell_surfaces``; these
#: are the side-numbered spellings the primitives use for the same attributes.
_SIDELESS_ATTRIBUTES = {
    "optical": "opt",
    "colour": "colour",
    "activity": "side",
    "label": "label",
    "criticality": "criticality",
    "insulation": "insulation",
    "model": "model",
}


#: The primitives that are flat, and so cut as the plane they lie in.
_FLAT_PRIMITIVES = (pcc.gmm.Rectangle, pcc.gmm.Triangle, pcc.gmm.Quadrilateral, pcc.gmm.Disc)

#: Anything the scene tree holds.
type _Geometry = GeometryItem | GeometryGroup | GeometryGroupCutted


#: The environment of an optical row that names none.
_DEFAULT_ENVIRONMENT = "default"


def _environment_key(environment: str | None) -> str | None:
    """A property environment as compared: stripped and lower-cased."""
    if environment is None:
        return None
    return environment.strip().lower() or None


def _rotation_matrix(x_ang: float, y_ang: float, z_ang: float) -> npt.NDArray[np.float64]:
    """Rotation for ESATAN's three angles, in radians.

    The three rotations are anticlockwise about the **fixed** global axes and
    are applied in the order X, then Y, then Z, so the combined matrix is
    ``Rz @ Ry @ Rx``.  This is not what a naive "XYZ Euler angles" helper
    produces -- most build the reverse product -- so the matrix is written out
    rather than delegated.
    """
    cx, sx = math.cos(x_ang), math.sin(x_ang)
    cy, sy = math.cos(y_ang), math.sin(y_ang)
    cz, sz = math.cos(z_ang), math.sin(z_ang)
    rot_x = np.array([[1.0, 0.0, 0.0], [0.0, cx, -sx], [0.0, sx, cx]])
    rot_y = np.array([[cy, 0.0, sy], [0.0, 1.0, 0.0], [-sy, 0.0, cy]])
    rot_z = np.array([[cz, -sz, 0.0], [sz, cz, 0.0], [0.0, 0.0, 1.0]])
    return np.asarray(rot_z @ rot_y @ rot_x, dtype=np.float64)


def _transformation(
    translation: npt.ArrayLike, rotation: npt.ArrayLike
) -> pcc.gmm.CoordinateTransformation:
    """Build a transformation, meeting the core's array layout requirements."""
    return CoordinateTransformation(
        np.asarray(translation, dtype=np.float64),
        np.asfortranarray(rotation, dtype=np.float64),
    )


class _Builder:
    """One pass over the statements of one model."""

    def __init__(
        self,
        model: pcc.gmm.GeometryModel,
        diagnostics: DiagnosticCollector,
        *,
        prop_env: str | None = None,
        temperature_units: ErgTemperatureUnits = "C",
        offsets: dict[str, int] | None = None,
    ) -> None:
        self.model = model
        self.diagnostics = diagnostics
        #: The property environment whose optical rows are used, lower-cased;
        #: None for the default rows.
        selected = _environment_key(prop_env)
        self.prop_env = None if selected == _DEFAULT_ENVIRONMENT else selected
        #: The temperature scale of the property tables, "C" or "K".
        self.temperature_units = temperature_units
        self.properties = _PropertyTables()
        #: Variables read by anything but another variable's value since they
        #: were last set: redefining one of these changes what was built.
        self._used_variables: set[str] = set()
        self._sides = _SideRecords(offsets)
        self.geometries: dict[str, GeometryItem | GeometryGroup | GeometryGroupCutted] = {}
        self.bulks: dict[str, pcc.gmm.BulkMaterial | None] = {}
        #: Every bulk's ``[density, specific heat, conductivity]`` as last set,
        #: so that one field can be assigned (``X.COND = ...``) or read.
        self.bulk_values: dict[str, list[float]] = {}
        self.opticals: dict[str, OpticalMaterial] = {}
        #: Every optical row read, by optical and then by environment (lower-cased,
        #: "default" for the default row), as the six values a material holds.
        self._optical_rows: dict[str, dict[str, list[float]]] = {}
        #: Rows of an environment other than the selected one, as written.
        self._unused_rows: list[str] = []
        self.variables: dict[str, Value] = {}
        self.declared: dict[str, str] = {}
        #: Arrays under construction, as ``name -> elements``.  Held as lists so
        #: an element write stays O(1); frozen into the tuple :attr:`variables`
        #: holds each time one changes, which is what expressions read.
        self.arrays: dict[str, list[Value]] = {}
        #: Elements of each array that no assignment has reached yet, so that
        #: reading one can be reported.
        self.unassigned: dict[str, set[int]] = {}
        #: Arrays declared with more than one dimension.  Usable whole, but not
        #: indexable, so a write to one is refused rather than left to overwrite
        #: the whole table.
        self.multi_dim: set[str] = set()
        self.senses: dict[str, int] = {}
        #: The sides that one increment cannot number, by item name and side.
        self._row_steps: dict[str, dict[int, _RowStep]] = {}
        self.tools = _CutterShapes()
        self.consumed: set[str] = set()
        self.unhandled: list[ast.Statement] = []
        self._order: list[str] = []
        self._unnumbered: list[str] = []
        self._boxes: dict[str, tuple[int, bool, str | None]] = {}
        """Boxes still read as geometry, as (definition line, is meshed, file)."""
        self._prisms: dict[str, tuple[int, int, bool, str | None]] = {}
        """Prisms still read as geometry, as (line, wall count, is meshed, file)."""
        self._skipped: dict[str, str] = {}
        """Names deliberately not built, and the construct that each one was."""
        self._removed: list[_Geometry] = []
        """Geometries taken out: by REMOVE_FACE (whole face pairs), or inactive
        on both sides, with the cut that had nothing else to cut.  The objects
        themselves are kept: an id() of a dropped wrapper can be reused."""
        self._faces: dict[str, list[GeometryItem]] = {}
        """The faces of each decomposed box / prism, in ESATAN's order, as built
        (REMOVE_FACE counts face pairs over all of them, removed or not)."""
        self._released: set[str] = set()
        """Parts DELETE_GEOMETRY moved out of the hierarchy: free to be used
        again, but outside the model geometry until they are."""
        self._deleted: list[GeometryItem | GeometryGroup | GeometryGroupCutted] = []
        """Geometries DELETE_GEOMETRY took out, kept alive but never attached."""
        self._rebound: list[object] = []
        """Group members replaced by a later definition of their name (kept alive)."""
        self._retired: list[object] = []
        """Objects replaced by a renamed copy (kept alive, never attached)."""
        self.deferred = Deferred()
        """Statements understood but not applied to the model, kept as records."""
        self._core_names: dict[str, str] = {}
        """The name in the model of each name the file uses (see _core_name)."""
        self._taken_names: set[str] = set()
        """Every name given in the model so far, lower-cased."""

    # -- entry point -------------------------------------------------------

    def run(self, parsed: ast.ModelFile) -> None:
        """Interpret every statement, then attach whatever ended up at the top."""
        for statement in parsed.statements:
            # Diagnostics name the file each statement comes from.
            self.diagnostics.current_source = statement.source or None
            self._statement(statement)
        self.diagnostics.current_source = None
        self._leave_out_inactive()
        self._split_rows()
        self._attach_roots(parsed.name)
        for name, (line, _meshed, source) in self._boxes.items():
            # Reported here rather than where the box was built, because until
            # every statement has been seen it is not known whether the box was
            # geometry or a cutting tool -- and a cutter's faces never exist.
            # The faces and their cells are numbered in ESATAN's order
            # (box_faces), so no node-order warning is needed.
            self.diagnostics.info(
                "ERG_BOX_DECOMPOSED",
                f"'{name}' is a box; it becomes a group of six flat faces, one geometry each, "
                "so a reference to the box as a single primitive will not resolve",
                line=line,
                source=source,
            )
        for name, (line, walls, _meshed, source) in self._prisms.items():
            # Deferred for the same reason as the box above: a prism used as a
            # cutter is read as a closed solid, and never had these walls.  The
            # walls P1P2, P2P3, P3P1 with the height second are ESATAN's order.
            self.diagnostics.info(
                "ERG_PRISM_DECOMPOSED",
                f"'{name}' is a triangular prism; it becomes a group of {walls} side walls, "
                "with no end caps -- the prism has none",
                line=line,
                source=source,
            )
        if self._unnumbered:
            # ESATAN would number these itself, continuing from the last
            # automatically numbered primitive.  Inventing numbers here would
            # produce a model that looks correlated with the source and is not.
            self.diagnostics.warning(
                "ERG_NO_NODE_NUMBERS",
                f"{len(self._unnumbered)} surface(s) have no base node number and were left "
                f"unnumbered: {', '.join(self._unnumbered[:5])}"
                + (" ..." if len(self._unnumbered) > 5 else ""),
            )
        self._report_face_numbers()
        self._report_side_attributes()
        self._report_submodel_clashes()
        self._report_environments()
        self._report_frozen()
        self.deferred.apply(self.diagnostics)
        self._report_unhandled()

    def _report_frozen(self) -> None:
        """Say which bulk values came from a property table, and check the tables' scale."""
        if not self.properties.frozen:
            return
        zero = _ZERO_CELSIUS[self.temperature_units]
        self.diagnostics.warning(
            "ERG_PROPERTY_FROZEN",
            f"{len(self.properties.frozen)} bulk value(s) are the value of a property table "
            f"at 0 °C (x = {zero:g} in its {self.temperature_units} scale); the temperature "
            f"dependence is not kept: {', '.join(self.properties.frozen[:5])}"
            + (" ..." if len(self.properties.frozen) > 5 else ""),
        )
        tables = {
            name: table
            for name, table in self.properties.by_name.items()
            if table.dependence.upper() == "TEMPERATURE" and table.rows
        }
        below_zero = sorted(name for name, table in tables.items() if table.rows[0][0] < 0.0)
        if self.temperature_units == "C" and tables and not below_zero:
            self.diagnostics.warning(
                "ERG_PROPERTY_SCALE",
                f"none of the {len(tables)} temperature table(s) goes below 0, as one in "
                "Celsius usually does; if they are in kelvin, read with "
                'temperature_units="K"',
            )
        elif self.temperature_units == "K" and below_zero:
            self.diagnostics.warning(
                "ERG_PROPERTY_SCALE",
                f"{len(below_zero)} temperature table(s) go below 0, which kelvin cannot: "
                f"{', '.join(below_zero[:5])}" + (" ..." if len(below_zero) > 5 else ""),
            )

    def _report_environments(self) -> None:
        """Say which optical rows went unused, and whether the selection matched any."""
        if self._unused_rows:
            selected = f"'{self.prop_env}'" if self.prop_env else "the default rows"
            self.diagnostics.info(
                "ERG_PROPERTY_ENVIRONMENT",
                f"{len(self._unused_rows)} optical row(s) of another environment are not used "
                f"(prop_env selects {selected}): {', '.join(self._unused_rows[:5])}"
                + (" ..." if len(self._unused_rows) > 5 else ""),
            )
        if self.prop_env and not any(self.prop_env in rows for rows in self._optical_rows.values()):
            self.diagnostics.warning(
                "ERG_PROPERTY_ENVIRONMENT_MISSING",
                f"no optical has a row for the environment '{self.prop_env}'; every optical "
                "uses its default row",
            )

    def _report_unhandled(self) -> None:
        """Name every statement the dispatch had no branch for.

        Without this the list is collected and forgotten, which is the one
        outcome the reader is not allowed to produce: a statement that changes
        the model, skipped in silence.  Naming them is also how an unrecognised
        construct becomes a mapping to write rather than a mystery.
        """
        if not self.unhandled:
            return
        kinds = sorted({_describe_statement(statement) for statement in self.unhandled})
        self.diagnostics.warning(
            "ERG_UNHANDLED_STATEMENT",
            f"{len(self.unhandled)} statement(s) had no reader mapping and were ignored: "
            f"{', '.join(kinds)}",
        )

    def _attach_roots(self, model_name: str) -> None:
        """Register the model's geometry.

        That is the geometry named like the model, when the file defines one.
        A file without it gets every geometry nothing else took ownership of.
        A plain alias (``A = B;``) gives one object two names, and both are
        unconsumed, so the same object can reach here twice.  Attaching it twice
        is an error in the core, and the file that produced it is perfectly
        legal, so the second name is skipped rather than allowed to raise.
        """
        # A half-space only cuts, so one that nothing used is not geometry.
        roots = [
            name
            for name in self._order
            if name not in self.consumed
            and name not in self._released
            and name not in self.tools.half_spaces
        ]
        main = self.geometries.get(model_name) if model_name else None
        if main is not None and not self._is_removed(main):
            # The model is what the geometry named like it reaches; everything
            # else the file builds stays out of it.
            self._flatten_submodels([main])
            self.model.add(main)
            unreached = [name for name in roots if self.geometries[name] is not main]
            if unreached:
                count = (
                    "1 top-level geometry is"
                    if len(unreached) == 1
                    else f"{len(unreached)} top-level geometries are"
                )
                self.diagnostics.info(
                    "ERG_UNREACHED_GEOMETRY",
                    f"{count} not part of '{model_name}', the geometry named like the model, "
                    f"and left out: {', '.join(unreached[:5])}"
                    + (" ..." if len(unreached) > 5 else ""),
                )
            return
        attached: dict[int, _Geometry] = {}
        for name in roots:
            geometry = self.geometries[name]
            if not self._is_removed(geometry):
                attached.setdefault(id(geometry), geometry)
        self._flatten_submodels(attached.values())
        for geometry in attached.values():
            self.model.add(geometry)
        if len(roots) > 1:
            self.diagnostics.info(
                "ERG_MULTIPLE_ROOTS",
                f"{model_name or 'the model'} has {len(roots)} unreferenced top-level "
                f"geometries, all attached to the root: {', '.join(roots)}",
            )

    def _flatten_submodels(self, roots: Iterable[_Geometry]) -> None:
        """Add the number of its sub-model to the node numbers of each surface.

        Raises ``ValueError``, with nothing in the model yet, when a sub-model with
        nodes has no number, or when two nodes would have the same one.
        """
        if self._sides.offsets is None:
            return
        main = DeckModel(())
        submodels: dict[str, DeckModel] = {}
        surfaces: list[tuple[pcc.gmm.ThermalMesh, str, DeckModel]] = []
        pending: list[object] = list(roots)
        while pending:
            part = pending.pop()
            if isinstance(part, GeometryGroupCutted):
                # What cuts has no faces in the model.
                pending.extend(part.targets)
            elif isinstance(part, GeometryGroup):
                pending.extend(part.children)
            elif isinstance(part, GeometryItem):
                mesh = part.thermal_mesh
                for side in _BOTH_SIDES:
                    path = self._sides.submodels.get(part.name, {}).get(side, "")
                    owner = main
                    if path:
                        names = tuple(name.strip() for name in path.split(":"))
                        owner = submodels.setdefault(":".join(names).upper(), DeckModel(names))
                    surfaces.append((mesh, f"node{side}_start", owner))
                    if mesh.is_radiative_active(side) or mesh.is_conductive_active(side):
                        owner.nodes.extend(
                            number for number in _side_numbers(mesh, side) if number is not None
                        )
        FlatDeck([*submodels.values(), main], self._sides.offsets).check()
        for mesh, attribute, owner in surfaces:
            start = getattr(mesh, attribute)
            if start >= 0 and owner.offset:
                setattr(mesh, attribute, start + owner.offset)

    # -- statement dispatch ------------------------------------------------

    def _statement(self, statement: ast.Statement) -> None:
        if isinstance(statement, ast.Declaration):
            self._declaration(statement)
        elif isinstance(statement, ast.Assignment):
            self._assignment(statement)
        elif isinstance(statement, ast.CallStmt):
            self._call_statement(statement)
        elif isinstance(statement, ast.Include):
            # parse_file already spliced the included statements in.
            pass
        elif isinstance(statement, ast.Define):
            self.diagnostics.unsupported(
                "ERG_DEFINE",
                f"DEFINE {statement.symbol} needs a textual substitution pass, which is not "
                "performed; occurrences of the symbol will not be replaced",
                line=statement.line,
            )
        else:
            self.unhandled.append(statement)

    def _declaration(self, statement: ast.Declaration) -> None:
        kind = statement.kind.upper()
        if statement.name in self.declared:
            self.diagnostics.warning(
                "ERG_REDECLARED",
                f"'{statement.name}' is declared more than once",
                line=statement.line,
            )
        self.declared[statement.name] = kind
        if statement.dims and kind in _VALUE_KINDS:
            self._declare_array(statement, kind)
            return
        if statement.init is None:
            return
        init = statement.init
        if kind in _VALUE_KINDS:
            self._store_value(statement.name, init, statement.line)
        elif kind == "BULK":
            self._store_bulk(statement.name, init, statement.line)
        elif kind == "OPTICAL":
            environment = (
                statement.dims[0].name
                if len(statement.dims) == 1
                and isinstance(statement.dims[0], ast.Ref)
                and len(statement.dims[0].path) == 1
                else None
            )
            self._store_optical(statement.name, init, environment, statement.line)
        elif kind == "GROUP":
            self._defer_group(statement.name, init)
        elif isinstance(init, ast.Call) and init.name.upper() in DEFERRED_CALLS:
            self._assign_call(statement.name, init, statement.line)
        else:
            self.unhandled.append(statement)

    def _assignment(self, statement: ast.Assignment) -> None:
        target = statement.target
        if target.attribute is not None:
            self._dotted_override(statement)
            return
        if target.subscript and self._subscripted_assignment(statement):
            return

        name = target.name
        kind = self.declared.get(name, "")
        value = statement.value

        if kind == "BULK":
            self._store_bulk(name, value, statement.line)
        elif kind == "OPTICAL":
            self._store_optical(name, value, None, statement.line)
        elif kind == "GROUP":
            self._defer_group(name, value)
        elif isinstance(value, ast.Call):
            self._assign_call(name, value, statement.line)
        elif isinstance(value, ast.BinOp) and value.op in "+-":
            self._assign_composition(name, value, statement.line)
        elif isinstance(value, ast.Ref) and value.name in self.geometries:
            # `MODEL = X;` and other plain aliases name an existing object
            # rather than creating one; ESATAN drops such names on export too.
            # The new name takes the old one's place: whatever the alias ends up
            # inside, the object is inside it, and leaving the old name looking
            # like a top-level geometry would attach that object a second time.
            self._register(name, self.geometries[value.name])
            self.consumed.add(value.name)
        elif kind in _GEOMETRY_KINDS:
            self.diagnostics.unsupported(
                "ERG_UNKNOWN_GEOMETRY_VALUE",
                f"cannot build geometry '{name}' from this expression",
                line=statement.line,
            )
        else:
            self._store_value(name, value, statement.line)

    def _subscripted_assignment(self, statement: ast.Assignment) -> bool:
        """``X[...] = value``: an array element, or a row of a property environment.

        The two are spelled identically and only the declaration separates
        them: an array element where the name was declared as an array, a
        property environment everywhere else.  Returns False for a subscript
        that is neither, which is then read as a plain assignment.
        """
        target = statement.target
        if target.name in self.arrays:
            self._assign_element(statement, target.name)
        elif target.name in self.multi_dim:
            self.diagnostics.unsupported(
                "ERG_ARRAY_DIMENSIONS",
                f"'{target.name}' is a multi-dimensional array; only one-dimensional arrays "
                "can be indexed, so the assignment was skipped",
                line=statement.line,
            )
        elif target.environment is not None and self.declared.get(target.name) == "OPTICAL":
            self._store_optical(target.name, statement.value, target.environment, statement.line)
        elif target.environment is not None:
            # Only optical properties have environments.
            self.diagnostics.warning(
                "ERG_PROPERTY_ENVIRONMENT",
                f"property environment '{target.environment}' on '{target.name}' ignored: "
                "only an OPTICAL has environments",
                line=statement.line,
            )
        else:
            return False
        return True

    def _assign_call(self, name: str, call: ast.Call, line: int) -> None:
        function = call.name.upper()
        if function in PRIMITIVES:
            self._build_item(name, call, line)
        elif function in BOXES:
            self._build_box(name, call, line)
        elif function in PRISMS:
            self._build_prism(name, call, line)
        elif function in CUTTING_ONLY:
            self._build_half_space(name, call)
        elif function in UNSUPPORTED_PRIMITIVES:
            self._skipped[name] = call.name
            self.diagnostics.unsupported(
                "ERG_UNSUPPORTED_PRIMITIVE",
                f"{call.name} ('{name}') was skipped: {UNSUPPORTED_PRIMITIVES[function]}",
                line=line,
            )
        elif function in _TRANSFORMS:
            self._apply_transform(function, call, line, result=name)
        elif function == "SINGLE_COMBINATION":
            self._single_combination(name, call, line)
        elif function == "ASSEMBLE":
            self._assemble(name, call, line)
        elif function in UNSUPPORTED_CONSTRUCTS:
            self._skipped[name] = call.name
            self.diagnostics.unsupported(
                "ERG_UNSUPPORTED_CONSTRUCT",
                f"{call.name} ('{name}') was skipped: {UNSUPPORTED_CONSTRUCTS[function]}",
                line=line,
            )
            self._defer_construct(name, call, line)
        elif function in DEFERRED_CALLS:
            if function == "DEFINE_PROPERTY":
                self._define_property(name, call)
            self.deferred.add_call(
                name, call.name, self._record_arguments(call), source=call.source, line=line
            )
        else:
            self._store_value(name, call, line)

    def _defer_construct(self, name: str, call: ast.Call, line: int) -> None:
        """Keep a non-geometric node or a solid as a record."""
        function = call.name.upper()
        arguments = self._record_arguments(call)
        if function == "NON_GEOMETRIC_THERMAL_NODE":
            number = arguments.get("node_number")
            self.deferred.non_geometric_nodes.append(
                NonGeometricNode(
                    name=name,
                    function=call.name,
                    arguments=arguments,
                    source=call.source,
                    line=line,
                    node_number=int(number)
                    if isinstance(number, int | float) and not isinstance(number, bool)
                    else None,
                )
            )
        elif function.startswith("SOLID_"):
            self.deferred.solid_primitives.append(
                SolidPrimitive(
                    name=name,
                    function=call.name,
                    arguments=arguments,
                    source=call.source,
                    line=line,
                )
            )

    def _defer_group(self, name: str, value: ast.Expr) -> None:
        """``GROUP g = {"a", "b:face2", ...};``: keep the references as a record."""
        items = value.items if isinstance(value, ast.Array | ast.Vector) else (value,)
        self.deferred.groups.append(
            GeometryReferenceGroup(
                name=name,
                function="GROUP",
                arguments={},
                source=value.source,
                line=value.line,
                members=tuple(_name_of(item) for item in items),
            )
        )

    def _record_arguments(self, call: ast.Call) -> dict[str, Value]:
        """*call*'s arguments for a record: evaluated, or the name an argument gives.

        An argument that names a geometry, a property or a bulk does not
        evaluate to a value; the record keeps the name, as written.
        """
        values: dict[str, Value] = {}
        for key, expr in call.args.items():
            is_name = isinstance(expr, ast.Ref)
            value = self._evaluate(expr, call.line, quiet=is_name)
            if value is None and is_name:
                value = _name_of(expr)
            if value is not None:
                values[key] = value
        return values

    def _call_statement(self, statement: ast.CallStmt) -> None:
        function = statement.name.upper()
        call = ast.Call(
            statement.name,
            statement.args,
            statement.positional,
            line=statement.line,
            end_line=statement.end_line,
            source=statement.source,
        )
        if function == "DEFINE_OPTICAL":
            self._define_optical(call)
        elif function == "DEFINE_BULK":
            self._define_bulk(call)
        elif function in ("DEFINE_GEOMETRY_ATTRIBUTES", "SET_ATTRIBUTE_RECURSIVE"):
            self._override(call)
        elif function in _TRANSFORMS:
            self._apply_transform(function, call, statement.line)
        elif function in ("DELETE_GEOMETRY", "DELETE_SHELL"):
            self._delete_geometry(call)
        elif function in ("RENAME", "RENAME_GEOMETRY"):
            self._rename(call)
        elif function in ("INCLUDE_MODEL", "INCLUDE_GEOMETRY"):
            target = _name_of(call.args.get("as"))
            self.diagnostics.unsupported(
                "ERG_INCLUDE_MODEL",
                f"{statement.name} was not applied: the geometry of another model is not "
                f"read this way, so '{target}' stays empty",
                line=statement.line,
            )
        elif function == "DEFINE_CONDUCTIVE_INTERFACE":
            self.deferred.conductive_interfaces.append(
                ConductiveInterface(
                    name=_name_of(call.args.get("conductive_interface")),
                    function=call.name,
                    arguments=self._record_arguments(call),
                    source=call.source,
                    line=call.line,
                    primitive_a=_name_of(call.args.get("primitivea")),
                    primitive_b=_name_of(call.args.get("primitiveb")),
                )
            )
        elif function in GEOMETRY_ALTERING_PROCEDURES:
            if function == "REMOVE_FACE" and self._remove_face(call):
                return
            self.diagnostics.error(
                "ERG_FACE_EDIT",
                f"{statement.name} was not applied: {GEOMETRY_ALTERING_PROCEDURES[function]}",
                line=statement.line,
            )
        else:
            self.unhandled.append(statement)

    def _remove_face(self, call: ast.Call) -> bool:
        """``REMOVE_FACE(face = "shell:faceN")``: take a face pair out of the model.

        REMOVE_FACE removes the named face and the one behind it, and the pair "takes
        no part in any calculations"; ``faceN`` counts the faces of the shell
        side 1 / side 2 alternately, so face pair ``(N - 1) // 2`` in the
        shell's own face order (for a box, across its six faces in ESATAN's
        order).  A face pair that is a whole geometry here -- a face of a box
        meshed 1 x 1, or an unmeshed shell -- is dropped from its group.  Making
        it transparent instead is not equivalent: a transparent face lying in
        the plane of a kept face hides that face from rays.  Returns False when
        the pair is one cell of a meshed face, which needs a per-face-pair mask
        in the core; the caller then reports the statement as not applied.
        """
        args = self._arguments(call)
        name, _, face = args.text("face", "").partition(":")
        name = name.strip()
        number = face.strip().lower().removeprefix("face")
        geometry = self.geometries.get(name)
        if geometry is None or not number.isdigit() or int(number) < 1:
            return False
        pair = (int(number) - 1) // 2
        items = self._faces.get(name) or list(_items_of(geometry))
        for item in items:
            count = item.thermal_mesh.num_face_pairs
            if pair >= count:
                pair -= count
                continue
            if count != 1:
                return False
            if self._is_removed(item):
                return True
            holder = self._holder_of(item)
            if isinstance(holder, GeometryGroupCutted) and _is_last_target(holder, item):
                # The cut would be left with nothing to cut.
                return False
            self._replace_part(item, None)
            self._removed.append(item)
            self.diagnostics.info(
                "ERG_FACE_REMOVED",
                f"'{name}:face{number}' removed: geometry '{item.name}' is left out",
                line=call.line,
            )
            return True
        return False

    def _leave_out_inactive(self) -> None:
        """Take out the shells with both sides inactive, which do not exist for the format.

        Done at the end of the read, since a later statement can activate a
        side.  A shell that cuts stays as the tool it is, and a cut left with
        nothing to cut goes with its only target.
        """
        names: list[str] = []
        for geometry in list(self.geometries.values()):
            for item in _items_of(geometry):
                if _is_active(item.thermal_mesh) or self._is_removed(item):
                    continue
                part: _Geometry = item
                holder = self._holder_of(part)
                while isinstance(holder, GeometryGroupCutted) and _is_last_target(holder, part):
                    part, holder = holder, self._holder_of(holder)
                if isinstance(holder, GeometryGroupCutted) and any(
                    cutter is part for cutter in holder.cutters
                ):
                    continue
                self._replace_part(part, None)
                self._removed.extend([item, part])
                names.append(item.name)
        if names:
            self.diagnostics.info(
                "ERG_INACTIVE_LEFT_OUT",
                f"{len(names)} shell(s) with both sides inactive are left out: "
                f"{', '.join(names[:5])}" + (" ..." if len(names) > 5 else ""),
            )

    def _split_rows(self) -> None:
        """Read a flat shell numbered with two increments as one shell per row.

        A mesh numbers a side with one increment, and a row along direction 1
        needs no more than that.  A shell of another shape keeps the increment
        along direction 1 and is reported.
        """
        items = {
            item.name: item for geometry in self.geometries.values() for item in _items_of(geometry)
        }
        solid_faces = [face for faces in self._faces.values() for face in faces]
        for name, row_steps in self._row_steps.items():
            item = items.get(name)
            if item is None or not row_steps or self._is_removed(item):
                continue
            mesh = item.thermal_mesh
            where = next(iter(row_steps.values()))
            rows: list[FlatFourSided] = []
            if name not in self._sides.face_numbers and not any(
                face is item for face in solid_faces
            ):
                rows = shell_rows(item.primitive, mesh.dir2_mesh)
            if not rows:
                sides = " and ".join(str(side) for side in sorted(row_steps))
                self.diagnostics.warning(
                    "ERG_PER_DIRECTION_NDELTA",
                    f"'{name}' surface {sides} has a node increment along each direction, which "
                    "one increment cannot reproduce; the one along direction 1 is used, and "
                    "faces past the first row are misnumbered",
                    line=where.line,
                    source=where.source,
                )
                continue
            shells: list[pcc.gmm.Geometry] = []
            for row, primitive in enumerate(rows):
                shell = GeometryItem(
                    self._fresh_name(f"{name}_row{row + 1}"), primitive, mesh, item.transform
                )
                shell.mesh_options_override = item.mesh_options_override
                shell.thermal_mesh.dir2_mesh = [0.0, 1.0]
                for side in _BOTH_SIDES:
                    start = getattr(mesh, f"node{side}_start")
                    if start < 0:
                        continue
                    step = getattr(mesh, f"node{side}_step") * (len(mesh.dir1_mesh) - 1)
                    if side in row_steps:
                        step = row_steps[side].step
                    setattr(shell.thermal_mesh, f"node{side}_start", start + row * step)
                _copy_key(self._sides.submodels, name, shell.name)
                shells.append(shell)
            group = GeometryGroup(name, shells)
            self._replace_part(item, group)
            self._retired.append(item)
            for known_name, known in self.geometries.items():
                if known is item:
                    self.geometries[known_name] = group
            self.diagnostics.info(
                "ERG_PER_DIRECTION_NDELTA",
                f"'{name}' has a node increment along each direction; it is read as "
                f"{len(shells)} shells, one per row, and no conduction is built between them",
                line=where.line,
                source=where.source,
            )

    def _is_removed(self, geometry: object) -> bool:
        return any(geometry is removed for removed in self._removed)

    def _replace_part(
        self, old: _Geometry, new: _Geometry | None, sense: pcc.gmm.CutSense | None = None
    ) -> None:
        """Put *new* where *old* is in the hierarchy, or take *old* out when None.

        A group swaps the child.  A cut group fixes its targets and cutters when
        it is built, so it is built again with the part replaced, and the new
        cut group takes the old one's place in turn: in its own holder and
        under every name that held it.  Nothing is in the model yet, so no
        part is registered twice.  A cutter's place keeps its sense, unless
        *sense* gives another.
        """
        holder = self._holder_of(old)
        if isinstance(holder, GeometryGroupCutted):
            targets = [new if part is old else part for part in holder.targets]
            cutters = [
                (new, sense or held) if part is old else (part, held)
                for part, held in zip(holder.cutters, holder.cut_senses, strict=True)
            ]
            kept = [
                (part, held) for part, held in cutters if isinstance(part, pcc.gmm.GeometryItem)
            ]
            rebuilt = GeometryGroupCutted(
                holder.name,
                [part for part in targets if part is not None],
                [part for part, _ in kept],
                holder.transform,
                [held for _, held in kept],
            )
            self._replace_part(holder, rebuilt)
            for name, known in self.geometries.items():
                if known is holder:
                    self.geometries[name] = rebuilt
            self._retired.append(holder)
        elif holder is not None:
            holder.remove_child(old)
            if new is not None:
                holder.add(new)

    def _holder_of(self, geometry: object) -> GeometryGroup | GeometryGroupCutted | None:
        """The group or cut group that holds *geometry* directly, if any.

        Searched under every registered geometry, so a holder without a name
        (the combination ``A + B`` that ``A + B - C`` cuts) is found too.
        """
        seen: set[int] = set()
        for root in self.geometries.values():
            for node in _subtree(root):
                if id(node) in seen:
                    continue
                seen.add(id(node))
                if isinstance(node, GeometryGroup | GeometryGroupCutted) and any(
                    part is geometry for part in _parts_of(node)
                ):
                    return node
        return None

    def _delete_geometry(self, call: ast.Call) -> None:
        """``DELETE_GEOMETRY(geometry = X [, recursive = L] [, unassign = L])``.

        DELETE_GEOMETRY takes X out of the model hierarchy. By default its constituent
        parts go with it; with ``recursive = FALSE`` they move to the top of the
        hierarchy, outside the model geometry, where they can be used again;
        with ``unassign = TRUE`` X keeps its name but loses its definition.
        Either way nothing X held gets a node. ``DELETE_SHELL`` is the older
        spelling, with ``shell =``.
        """
        expr = call.args.get("geometry", call.args.get("shell"))
        if not isinstance(expr, ast.Ref) or expr.name not in self.geometries:
            self.diagnostics.warning(
                "ERG_DELETE_TARGET",
                f"{call.name} names no geometry that exists",
                line=call.line,
            )
            return
        args = self._arguments(call)
        recursive = bool(args.raw("recursive")) if "recursive" in args else True
        name = expr.name
        holder = self._holder_of(self.geometries[name])
        refusal = _deletion_refusal(holder, self.geometries[name])
        if refusal is not None:
            self.diagnostics.warning(
                "ERG_DELETE_REFUSED",
                f"{call.name} was not applied: '{name}' is {refusal}, which a deletion "
                "has to leave in place",
                line=call.line,
            )
            return
        geometry = self.geometries.pop(name)
        if name in self._order:
            self._order.remove(name)
        self.consumed.discard(name)
        self._released.discard(name)
        self._deleted.append(geometry)
        self._replace_part(geometry, None)
        if recursive or isinstance(geometry, GeometryItem):
            return
        parts = _parts_of(geometry)
        if isinstance(geometry, GeometryGroup):
            for part in parts:
                geometry.remove_child(part)
        # A cut group keeps its parts, but it is out of the hierarchy for good.
        for known_name, known in self.geometries.items():
            if any(known is part for part in parts):
                self.consumed.discard(known_name)
                self._released.add(known_name)

    def _rename(self, call: ast.Call) -> None:
        """``RENAME(old_name = "X", new_name = "Y")``, and the older
        ``RENAME_GEOMETRY(geometry = X, new_name = "Y")``.

        RENAME renames the symbol: from there on the object is Y -- moved,
        combined and labelled under that name -- and X no longer exists.  A
        geometry is rebuilt under the new name, since the core fixes a name at
        construction, and put back where the old object was; any other symbol
        keeps its value under the new name.
        """
        args = self._arguments(call)
        if call.name.upper() == "RENAME_GEOMETRY":
            ref = call.args.get("geometry")
            old = ref.name if isinstance(ref, ast.Ref) else ""
        else:
            old = args.text("old_name", "")
        new = args.text("new_name", "")
        known = any(
            old in table
            for table in (self.geometries, self.declared, self.variables, self.opticals, self.bulks)
        )
        if not old or not new or not known:
            self.diagnostics.warning(
                "ERG_RENAME_TARGET",
                f"{call.name} names a symbol that does not exist ('{old}' -> '{new}')",
                line=call.line,
            )
            return
        _move_key(self.variables, old, new)
        _move_key(self.opticals, old, new)
        _move_key(self._optical_rows, old, new)
        _move_key(self.bulks, old, new)
        _move_key(self.bulk_values, old, new)
        _move_key(self.arrays, old, new)
        _move_key(self.unassigned, old, new)
        _move_key(self.declared, old, new)
        if old in self.geometries:
            self._rename_geometry(old, new)

    def _rename_geometry(self, old: str, new: str) -> None:
        geometry = self.geometries.pop(old)
        name = self._core_name(new)
        renamed: _Geometry
        if isinstance(geometry, GeometryItem):
            renamed = GeometryItem(
                name, geometry.primitive, geometry.thermal_mesh, geometry.transform
            )
            renamed.mesh_options_override = geometry.mesh_options_override
        elif isinstance(geometry, GeometryGroup):
            children = list(geometry.children)
            for child in children:
                geometry.remove_child(child)
            renamed = GeometryGroup(name, children, geometry.transform)
        else:
            renamed = GeometryGroupCutted(
                name,
                list(geometry.targets),
                list(geometry.cutters),
                geometry.transform,
                geometry.cut_senses,
            )
        self._replace_part(geometry, renamed)
        self._retired.append(geometry)
        self.geometries[new] = renamed
        self._order[self._order.index(old)] = new
        for names in (self.consumed, self._released, self.tools.half_spaces):
            if old in names:
                names.discard(old)
                names.add(new)
        _move_key(self._faces, old, new)
        _move_key(self._row_steps, geometry.name, name)
        _move_key(self._sides.submodels, geometry.name, name)
        _move_key(self.senses, old, new)
        _move_key(self.tools.box_axes, old, new)
        _move_key(self.tools.prism_corners, old, new)
        _move_key(self._boxes, old, new)
        _move_key(self._prisms, old, new)
        _move_key(self._skipped, old, new)

    # -- values and materials ----------------------------------------------

    def _evaluate(
        self, expr: ast.Expr, line: int, *, quiet: bool = False, use: bool = True
    ) -> Value | None:
        """*expr*'s value, or None (reported unless *quiet*).

        With *use*, the variables read count as used by what is being built;
        a variable's own value (``B = A * 2``) does not use A.
        """
        if use:
            self._used_variables.update(_names_in(expr))
        if not quiet:
            self._report_unassigned_reads(expr, line)
        try:
            return evaluate(self._with_bulk_fields(expr), self.variables)
        except EvaluationError as exc:
            if not quiet:
                self.diagnostics.warning("ERG_UNRESOLVED_VALUE", str(exc), line=line)
            return None

    def _with_bulk_fields(self, expr: ast.Expr) -> ast.Expr:
        """*expr* with every read of a bulk's field (``AL.COND``) replaced by its value.

        The evaluator resolves plain names only; a field of a bulk is the one
        dotted read a model needs while it is being read, typically to build a
        sandwich's properties from those of its layers.
        """
        if isinstance(expr, ast.Ref):
            return self._bulk_field_number(expr) or expr
        result: ast.Expr = expr
        if isinstance(expr, ast.BinOp):
            left, right = self._with_bulk_fields(expr.left), self._with_bulk_fields(expr.right)
            if left is not expr.left or right is not expr.right:
                result = dataclasses.replace(expr, left=left, right=right)
        elif isinstance(expr, ast.UnaryOp):
            operand = self._with_bulk_fields(expr.operand)
            if operand is not expr.operand:
                result = dataclasses.replace(expr, operand=operand)
        elif isinstance(expr, ast.Vector | ast.Array):
            items = tuple(self._with_bulk_fields(item) for item in expr.items)
            result = dataclasses.replace(expr, items=items)
        elif isinstance(expr, ast.Call):
            result = dataclasses.replace(
                expr,
                args={key: self._with_bulk_fields(arg) for key, arg in expr.args.items()},
                positional=tuple(self._with_bulk_fields(arg) for arg in expr.positional),
            )
        return result

    def _bulk_field_number(self, ref: ast.Ref) -> ast.Num | None:
        """``AL.COND`` as a number, when AL is a bulk whose field is set."""
        if len(ref.path) != 2 or ref.path[0] not in self.bulk_values:
            return None
        place = _BULK_FIELDS.get(ref.path[1].lower())
        if place is None:
            return None
        value = self.bulk_values[ref.path[0]][place]
        if value == UNSET_VALUE:
            return None
        return ast.Num(value, line=ref.line, end_line=ref.end_line, source=ref.source)

    def _report_unassigned_reads(self, expr: ast.Expr, line: int) -> None:
        """Name array elements read before anything assigned them.

        The value still comes back as the zero the declaration left there, so
        the model loads; but a corner silently at the origin is a mistake that
        shows up much later as degenerate geometry, if at all.
        """
        for index in _iter_indices(expr):
            pending = self.unassigned.get(index.name)
            if pending is None or len(index.indices) != 1:
                continue
            position = self._evaluate(index.indices[0], line, quiet=True)
            if position is None:
                continue
            try:
                which = as_int(position)
            except EvaluationError:
                continue
            if which in pending:
                zero = self.arrays[index.name][which - 1]
                self.diagnostics.warning(
                    "ERG_ARRAY_UNASSIGNED",
                    f"'{index.name}[{which}]' is read but never assigned; it holds {zero}, "
                    "which is what the source format would also use",
                    line=line,
                )

    def _declare_array(self, statement: ast.Declaration, kind: str) -> None:
        """Reserve ``TYPE name[n];`` so its elements can be written and read.

        An array is also usable whole -- a mesh-position list and a material
        property table are both passed by name -- so the value under
        :attr:`variables` stays whatever the declaration or the elements say,
        and only :attr:`arrays` knows it can be indexed.

        Without an initialiser every element starts at the type's zero, which
        is what the language does; reading one that nothing assigned is
        reported by :meth:`_report_unassigned_reads` rather than refused, since
        a corner silently at the origin is a modelling mistake worth naming.
        """
        name = statement.name
        initial = (
            None
            if statement.init is None
            else self._evaluate(statement.init, statement.line, use=False)
        )

        # Multi-dimensional arrays keep their initialiser and stay usable whole;
        # only indexing one is refused, because the element order is what this
        # reader does not know.  Reported there, not here, so the far commoner
        # pass-the-whole-table use costs nothing.
        if len(statement.dims) != 1:
            self.multi_dim.add(name)
            if initial is not None:
                self.variables[name] = initial
            return

        size = self._evaluate(statement.dims[0], statement.line)
        if size is None:
            return
        try:
            count = as_int(size)
        except EvaluationError as exc:
            self.diagnostics.warning("ERG_UNRESOLVED_VALUE", str(exc), line=statement.line)
            return

        if isinstance(initial, tuple) and len(initial) == count:
            self.arrays[name] = list(initial)
            self.unassigned[name] = set()
        else:
            zero: Value = (0.0, 0.0, 0.0) if kind in ("POINT", "COORDINATE") else 0.0
            self.arrays[name] = [zero] * count
            self.unassigned[name] = set(range(1, count + 1))
            if initial is not None:
                # Kept whole rather than spread over elements, since how it maps
                # onto them is exactly what the length disagreement leaves open.
                self.variables[name] = initial
                return
        self.variables[name] = tuple(self.arrays[name])

    def _assign_element(self, statement: ast.Assignment, name: str) -> None:
        """Write one element of a declared array."""
        target = statement.target
        line = statement.line
        elements = self.arrays[name]

        if len(target.indices) != 1:
            self.diagnostics.unsupported(
                "ERG_ARRAY_DIMENSIONS",
                f"'{name}' is written with {len(target.indices)} subscripts; only "
                "one-dimensional arrays can be indexed, so the assignment was skipped",
                line=line,
            )
            return

        position = self._evaluate(target.indices[0], line, use=False)
        value = self._evaluate(statement.value, line, use=False)
        if position is None or value is None:
            return
        try:
            index = as_int(position)
        except EvaluationError as exc:
            self.diagnostics.warning("ERG_UNRESOLVED_VALUE", str(exc), line=line)
            return

        if not 1 <= index <= len(elements):
            self.diagnostics.error(
                "ERG_ARRAY_INDEX_RANGE",
                f"'{name}[{index}]' is outside the declared {name}[1..{len(elements)}]; "
                "the assignment was skipped",
                line=line,
            )
            return

        elements[index - 1] = value
        self.unassigned[name].discard(index)
        self.variables[name] = tuple(elements)

    def _store_value(self, name: str, expr: ast.Expr, line: int) -> None:
        value = self._evaluate(expr, line, use=False)
        if value is None:
            return
        used = name in self._used_variables
        self._used_variables.discard(name)
        if used and name in self.variables and self.variables[name] != value:
            # The source format keeps the *reference*, not the number: a surface
            # given `semi_ang = S` follows S wherever it goes, so redefining a
            # variable changes every surface already written in terms of it.
            # This reader evaluates where it reads, which is the one place the
            # two disagree, and a redefinition is where that shows -- so it is
            # reported with the value that would have been used instead.
            self.diagnostics.warning(
                "ERG_REBOUND_VARIABLE",
                f"'{name}' is redefined as {value}; geometry already built from it keeps the "
                f"earlier {self.variables[name]}, where the source model would follow the "
                "redefinition",
                line=line,
            )
        self.variables[name] = value

    def _store_bulk(self, name: str, expr: ast.Expr, line: int) -> None:
        if isinstance(expr, ast.Ref) and len(expr.path) == 1 and expr.name in self.bulk_values:
            # `X = AL;` copies another bulk's values; X is its own bulk from
            # here on, so a later `X.COND = ...` does not change AL.
            self._set_bulk(name, list(self.bulk_values[expr.name]))
            return
        if isinstance(expr, ast.Vector | ast.Array) and len(expr.items) == len(_BULK_FIELDS) - 1:
            # A field may name a property table: [2700.0, cp, 167.0].
            fields = ("DENSITY", "SP_HEAT", "COND")
            items = tuple(
                self._from_property(name, field, item, line)
                for field, item in zip(fields, expr.items, strict=True)
            )
            expr = dataclasses.replace(expr, items=items)
        value = self._evaluate(expr, line)
        if value is None:
            return
        try:
            values = _numbers(value)
            bulk_from_triple(name, values)  # validates the triple
            self._set_bulk(name, values)
        except (EvaluationError, TypeError, ValueError) as exc:
            self.diagnostics.warning("ERG_BAD_BULK", f"bulk '{name}': {exc}", line=line)

    def _set_bulk(self, name: str, values: Sequence[float]) -> None:
        """Record a bulk's triple and update its material, in place when it exists.

        Shells hold the material object itself, so an update made after they
        were built reaches them too: material values are resolved when the
        model is calculated, not when the shell is defined.
        """
        self.bulk_values[name] = list(values)
        if is_uninitialised_bulk(values) or UNSET_VALUE in values:
            # Not usable until every field is set (`BULK X; X.DENSITY = ...`).
            self.bulks.setdefault(name, None)
            return
        density, specific_heat, conductivity = values
        existing = self.bulks.get(name)
        if existing is None:
            self.bulks[name] = bulk_from_triple(name, values)
            return
        existing.density = density
        existing.specific_heat = specific_heat
        existing.conductivity = conductivity

    def _bulk_field(self, name: str, field: str, expr: ast.Expr, line: int) -> None:
        """``X.COND = <expr>;``: one field of a bulk."""
        place = _BULK_FIELDS.get(field.lower())
        if field.lower() in _DROPPED_BULK_FIELDS:
            self.diagnostics.warning(
                "ERG_ORTHOTROPIC_BULK",
                f"bulk '{name}': {field} is dropped; only cond1 is kept as its conductivity",
                line=line,
            )
            return
        if place is None:
            self.diagnostics.warning(
                "ERG_BAD_BULK",
                f"bulk '{name}' has no field '{field}'; the assignment was skipped",
                line=line,
            )
            return
        value = self._evaluate(self._from_property(name, field.upper(), expr, line), line)
        if value is None:
            return
        if isinstance(value, tuple):
            # An orthotropic conductivity: the first component is kept, as for
            # DEFINE_BULK.
            numbers = _numbers(value)
            if not numbers:
                return
            value = numbers[0]
        try:
            number = float(value)
        except (TypeError, ValueError):
            self.diagnostics.warning(
                "ERG_BAD_BULK", f"bulk '{name}': {field} = {value!r} is not a number", line=line
            )
            return
        values = list(self.bulk_values.get(name, [UNSET_VALUE] * 3))
        values[place] = number
        self._set_bulk(name, values)

    def _store_optical(self, name: str, expr: ast.Expr, environment: str | None, line: int) -> None:
        value = self._evaluate(expr, line)
        if not isinstance(value, tuple):
            return
        row: dict[str, float] = dict(zip(OPTICAL_ROW, _numbers(value), strict=False))
        if len(value) != len(OPTICAL_ROW):
            self.diagnostics.warning(
                "ERG_BAD_OPTICAL",
                f"optical '{name}' has {len(value)} values, expected {len(OPTICAL_ROW)}",
                line=line,
            )
            return
        if self._is_used_environment(environment):
            # A row of another environment is not used, so its values are not
            # worth a warning.
            self._check_optical_consistency(name, row, line)
        self._set_optical_row(name, environment, [row[key] for key in OPTICAL_PROPERTIES])

    def _is_used_environment(self, environment: str | None) -> bool:
        """Whether rows of *environment* can be used: the default or the selected one."""
        key = _environment_key(environment) or _DEFAULT_ENVIRONMENT
        return key in (_DEFAULT_ENVIRONMENT, self.prop_env)

    def _set_optical_row(self, name: str, environment: str | None, values: list[float]) -> None:
        """Keep one row of an optical, and give the material the row that applies.

        The selected environment's row is used when the optical has one, and
        the default row otherwise, whatever order the file gives them in.  A
        material is created once and updated in place from then on, so a shell
        defined before a later assignment follows it, as in the source model.
        """
        key = _environment_key(environment) or _DEFAULT_ENVIRONMENT
        self._optical_rows.setdefault(name, {})[key] = values
        if not self._is_used_environment(environment):
            self._unused_rows.append(f"{name}[{environment}]")
            return
        rows = self._optical_rows[name]
        chosen = rows.get(self.prop_env) if self.prop_env else None
        applied = chosen if chosen is not None else rows.get(_DEFAULT_ENVIRONMENT)
        if applied is None:
            return
        material = self.opticals.get(name)
        if material is None:
            self.opticals[name] = OpticalMaterial(name, applied)
        else:
            material.th_optical_properties = applied

    def _check_optical_consistency(self, name: str, row: Mapping[str, float], line: int) -> None:
        """Warn when a file's diffuse reflectivities contradict the other values.

        Diffuse reflectivity is derivable (``1 - emissivity - transmissivity -
        specular reflectivity``) and is therefore not stored; a row where the
        stated value disagrees is internally inconsistent and the source is
        worth telling about.
        """
        for band, emiss, transm, refl, spec in (
            ("IR", "ir_emiss", "ir_transm", "ir_refl", "ir_spec_refl"),
            ("solar", "solar_absorb", "solar_transm", "solar_refl", "solar_spec_refl"),
        ):
            expected = 1.0 - row[emiss] - row[transm] - row[spec]
            if abs(expected - row[refl]) > 1e-6:
                self.diagnostics.warning(
                    "ERG_OPTICAL_INCONSISTENT",
                    f"optical '{name}': {band} diffuse reflectivity {row[refl]} does not match "
                    f"1 - {row[emiss]} - {row[transm]} - {row[spec]} = {expected:.6g}; "
                    f"{expected:.6g} is used",
                    line=line,
                )

    def _define_optical(self, call: ast.Call) -> None:
        name = self._symbol_argument(call, "optical")
        if name is None:
            return
        args = self._arguments(call)
        row: dict[str, float] = {key: args.real(key, 0.0) for key in OPTICAL_ROW}
        environment = args.text("prop_env", "") or None
        self._set_optical_row(name, environment, [row[key] for key in OPTICAL_PROPERTIES])

    def _define_bulk(self, call: ast.Call) -> None:
        name = self._symbol_argument(call, "bulk")
        if name is None:
            return
        args = self._arguments(call)
        kind = args.text("type", "Isotropic")
        cond = "cond"
        if kind.lower() != "isotropic":
            # An orthotropic bulk carries a conductivity per direction; the
            # first is kept as the shell's single one.
            cond = "cond1" if "cond1" in call.args else "cond"
            dropped = ", ".join(
                f"{key} = {_written(call.args[key])}"
                for key in ("cond2", "cond3")
                if key in call.args
            )
            self.diagnostics.warning(
                "ERG_ORTHOTROPIC_BULK",
                f"bulk '{name}' is {kind}; {cond} is kept as its conductivity"
                + (f", {dropped} dropped" if dropped else ""),
                line=call.line,
            )
        try:
            values = [
                self._bulk_argument(name, call, key, field)
                for key, field in (("density", "DENSITY"), ("sp_heat", "SP_HEAT"), (cond, "COND"))
            ]
            bulk_from_triple(name, values)  # validates the triple
            self._set_bulk(name, values)
        except (EvaluationError, TypeError, ValueError) as exc:
            self.diagnostics.warning("ERG_BAD_BULK", f"bulk '{name}': {exc}", line=call.line)

    def _bulk_argument(self, bulk: str, call: ast.Call, key: str, field: str) -> float:
        """One value of a DEFINE_BULK: a number, or a property table's value at 0 °C.

        A value that is neither is reported and taken as 0, never silently.
        """
        expr = call.args.get(key)
        if expr is None:
            self.diagnostics.warning(
                "ERG_BAD_BULK", f"bulk '{bulk}' has no {key}; 0 is used", line=call.line
            )
            return 0.0
        expr = self._from_property(bulk, field, expr, call.line)
        value = self._evaluate(expr, call.line, quiet=isinstance(expr, ast.Ref))
        if isinstance(value, tuple):
            # cond = [k1, k2, k3]: the first direction's.
            value = next(iter(_numbers(value)), None)
        if isinstance(value, int | float) and not isinstance(value, bool):
            return float(value)
        self.diagnostics.warning(
            "ERG_BAD_BULK",
            f"bulk '{bulk}': {key} = {_written(expr)} is not a number or a property table; "
            "0 is used",
            line=call.line,
        )
        return 0.0

    def _define_property(self, name: str, call: ast.Call) -> None:
        """Keep a ``DEFINE_PROPERTY`` table, for the bulks that name it."""
        args = self._arguments(call)
        numbers = _flat_numbers(args.raw("data"))
        rows: tuple[tuple[float, float], ...] = ()
        if numbers and len(numbers) % 2 == 0:
            rows = tuple(zip(numbers[0::2], numbers[1::2], strict=True))
        self.properties.by_name[name] = _Property(
            dependence=args.text("dependence", ""),
            interpolation=args.text("interpolation", "linear"),
            rows=rows,
        )

    def _from_property(self, bulk: str, field: str, expr: ast.Expr, line: int) -> ast.Expr:
        """*expr*, or -- when it names a property -- that property's value at 0 °C.

        A bulk's specific heat and conductivity may be a temperature table.  The
        model holds one number, so the table's value at 0 °C is used and
        reported once per read; a property that gives no value is an error.
        """
        if not isinstance(expr, ast.Ref) or len(expr.path) != 1:
            return expr
        prop = expr.name
        if prop not in self.properties.by_name and self.declared.get(prop) != "PROPERTY":
            return expr
        table = self.properties.by_name.get(prop)
        if field == "DENSITY":
            problem: str | None = "for a density, which the source format refuses"
        elif table is None:
            problem = "that is declared but has no DEFINE_PROPERTY before this bulk"
        else:
            problem = table.problem()
        if table is None or problem is not None:
            self.diagnostics.error(
                "ERG_PROPERTY_UNUSABLE",
                f"bulk '{bulk}': {field} = {prop}, a property {problem}; 0 is used",
                line=line,
            )
            return ast.Num(0.0, line=expr.line, end_line=expr.end_line, source=expr.source)
        zero = _ZERO_CELSIUS[self.temperature_units]
        value = table.at(zero)
        outside = "" if table.covers(zero) else ", end of the table"
        self.properties.frozen.append(f"{bulk}.{field} = {prop} ({value:g}{outside})")
        return ast.Num(value, line=expr.line, end_line=expr.end_line, source=expr.source)

    def _symbol_argument(self, call: ast.Call, name: str) -> str | None:
        """The bare symbol an argument names, e.g. ``optical = Low_e``."""
        expr = call.args.get(name)
        if isinstance(expr, ast.Ref):
            return expr.name
        self.diagnostics.warning(
            "ERG_MISSING_SYMBOL",
            f"{call.name} needs a '{name}' symbol",
            line=call.line,
        )
        return None

    def _arguments(self, call: ast.Call) -> Arguments:
        """Evaluate a call's named arguments into typed values.

        A bare name that does not resolve is left out rather than reported: it
        is how the language refers to materials, colours and geometries, which
        are looked up in their own tables instead.
        """
        values: dict[str, Value] = {}
        for name, expr in call.args.items():
            value = self._evaluate(expr, call.line, quiet=isinstance(expr, ast.Ref))
            if value is not None:
                values[name] = value
        return Arguments(call.name, values)

    # -- primitives --------------------------------------------------------

    def _build_item(self, name: str, call: ast.Call, line: int) -> None:
        args = self._arguments(call)
        notes: list[Note] = []
        try:
            primitive = PRIMITIVES[call.name.upper()](args, notes)
        except EvaluationError as exc:
            self.diagnostics.error(
                "ERG_BAD_PRIMITIVE",
                f"could not build '{name}' from {call.name}: {exc}",
                line=line,
            )
            return
        for code, message in notes:
            self.diagnostics.warning(code, f"'{name}': {message}", line=line)

        item = GeometryItem(self._core_name(name), primitive, ThermalMesh())
        _colour_unset_sides(item.thermal_mesh, args)
        # A name defined again starts without the numbers and sub-models it had.
        self._row_steps.pop(item.name, None)
        self._sides.submodels.pop(item.name, None)
        self._apply_attributes(name, item, call, args, _BOTH_SIDES, line)
        self.senses[name] = args.integer("sense", 1)
        self._register(name, item)

    def _build_box(self, name: str, call: ast.Call, line: int) -> None:
        """Build a box as its six faces, keeping the solid reading in reserve.

        Which reading is right depends on where the box is *used*, and the cut
        statement comes later in the file, so both are prepared here: the group
        is registered now and swapped for the solid if the name turns up after a
        ``-``.
        """
        args = self._arguments(call)
        try:
            axes = BOXES[call.name.upper()](args)
            faces = box_faces(axes)
        except EvaluationError as exc:
            self.diagnostics.error(
                "ERG_BAD_PRIMITIVE",
                f"could not build '{name}' from {call.name}: {exc}",
                line=line,
            )
            return
        self.tools.box_axes[name] = axes
        meshed = self._register_faces(name, faces, call, args, line)
        self._boxes[name] = (line, meshed, self.diagnostics.current_source)
        self.senses[name] = args.integer("sense", 1)

    def _build_prism(self, name: str, call: ast.Call, line: int) -> None:
        """Build a triangular prism as its three side walls, solid in reserve.

        Like a box, which reading is right depends on where the prism is *used*
        and the cut statement comes later in the file, so both are prepared
        here: the group of walls is registered now and swapped for the closed
        solid if the name turns up after a ``-``.  The triangular ends are
        genuinely absent from the walls rather than merely undecomposed -- they
        exist only in the solid.
        """
        args = self._arguments(call)
        try:
            corners = PRISMS[call.name.upper()](args)
            faces = prism_faces(corners)
        except EvaluationError as exc:
            self.diagnostics.error(
                "ERG_BAD_PRIMITIVE",
                f"could not build '{name}' from {call.name}: {exc}",
                line=line,
            )
            return
        self.tools.prism_corners[name] = corners
        meshed = self._register_faces(name, faces, call, args, line)
        self._prisms[name] = (line, len(faces), meshed, self.diagnostics.current_source)
        self.senses[name] = args.integer("sense", 1)

    def _build_half_space(self, name: str, call: ast.Call) -> None:
        """A half-space: the plane z = ``height``, which only ever cuts.

        It is held as a flat shell in that plane with surface 1 facing +Z, so
        that a TRANSLATE or ROTATE moves the plane and a cut by it takes the
        flat-cutter path: ``sense = 1`` (the default) takes away what lies on
        the +Z side, ``sense = -1`` what lies on the -Z side.  The shell's extent
        does not matter, since a flat cutter cuts as its whole plane, and it is
        never attached to the model itself.
        """
        args = self._arguments(call)
        height = args.real("height", 0.0)
        half = 0.5 * HALF_SPACE_SIZE
        corner = np.array([-half, -half, height])
        plane = pcc.gmm.Rectangle(
            corner,
            corner + np.array([HALF_SPACE_SIZE, 0.0, 0.0]),
            corner + np.array([0.0, HALF_SPACE_SIZE, 0.0]),
        )
        self.tools.half_spaces.add(name)
        self.senses[name] = args.integer("sense", 1)
        self._register(name, GeometryItem(self._core_name(name), plane, ThermalMesh()))

    def _register_faces(
        self,
        name: str,
        faces: Sequence[SolidFace],
        call: ast.Call,
        args: Arguments,
        line: int,
    ) -> bool:
        """Build one item per face and register them as a group under *name*.

        Returns whether any face ended up with more than one cell, which is what
        makes the face ordering observable in the node numbers.
        """
        items: list[GeometryItem] = []
        offset = 0
        for face in faces:
            item = GeometryItem(
                self._core_name(f"{name}_{face.suffix}"), face.primitive, ThermalMesh()
            )
            _colour_unset_sides(item.thermal_mesh, args)
            self._sides.submodels.pop(item.name, None)
            self._apply_attributes(
                item.name, item, call, args, _BOTH_SIDES, line, directions=face.directions
            )
            # The faces of one solid share a node sequence in ESATAN; each face
            # here continues where the previous one stopped, in the order
            # box_faces / prism_faces give them, which is ESATAN's.
            self._offset_nodes(item.thermal_mesh, offset)
            offset += item.thermal_mesh.num_face_pairs
            items.append(item)
        self._register(name, GeometryGroup(self._core_name(name), list(items)))
        self._faces[name] = items
        return offset > len(faces)

    @staticmethod
    def _offset_nodes(mesh: pcc.gmm.ThermalMesh, offset: int) -> None:
        """Advance a face's node numbering by *offset* whole faces."""
        for side in _BOTH_SIDES:
            start = getattr(mesh, f"node{side}_start")
            if start >= 0:
                step = getattr(mesh, f"node{side}_step")
                setattr(mesh, f"node{side}_start", start + offset * step)

    def _core_name(self, name: str) -> str:
        """The name the model gives the object of symbol *name*.

        Symbols are case-sensitive in the format and names in the model are
        not, so a symbol that differs from an earlier one only in case would
        collide with it.  It gets a suffixed name instead; the symbol itself is
        unchanged, and the same symbol always gets the same name.
        """
        known = self._core_names.get(name)
        if known is not None:
            return known
        core = name
        count = 0
        while core.lower() in self._taken_names:
            count += 1
            core = f"{name}__case{count}"
        self._taken_names.add(core.lower())
        self._core_names[name] = core
        if core != name:
            self.diagnostics.info(
                "ERG_NAME_CASE",
                f"'{name}' differs from another name only in case; it is '{core}' in the model",
            )
        return core

    def _register(
        self, name: str, geometry: GeometryItem | GeometryGroup | GeometryGroupCutted
    ) -> None:
        if name not in self.geometries:
            self._order.append(name)
        else:
            self._rebind_member(name, self.geometries[name], geometry)
        self.geometries[name] = geometry

    def _rebind_member(
        self,
        name: str,
        old: GeometryItem | GeometryGroup | GeometryGroupCutted,
        new: GeometryItem | GeometryGroup | GeometryGroupCutted,
    ) -> None:
        """A name assigned again after it joined a group: the group follows the name.

        Combinations hold their members by name, so ``G = P1 + P2;``
        followed later by ``P1 = SHELL_...(...)`` makes G hold the new P1,
        placed by G's own transformations.  The old object is swapped for the
        new one in the group that holds it -- unless the new object contains
        the old one (``C = C + D``), which is a new group, not a redefinition.
        """
        if old is new or any(node is old for node in _subtree(new)):
            return
        known = self._holder_of(old)
        if known is None:
            return
        if (
            isinstance(known, GeometryGroupCutted)
            and any(part is old for part in known.cutters)
            and not (isinstance(new, GeometryItem) and pcc.gmm.is_closed_solid(new.primitive))
        ):
            self.diagnostics.unsupported(
                "ERG_MEMBER_REDEFINED",
                f"'{name}' is assigned again after it joined the cut group "
                f"'{known.name}' as a cutter, and the new definition is not a closed "
                "primitive; the cut keeps the earlier definition",
            )
        else:
            self._replace_part(old, new, self._cut_sense(name))
            self._rebound.append(old)
            self.diagnostics.info(
                "ERG_MEMBER_REDEFINED",
                f"'{name}' is assigned again after it joined '{known.name}'; "
                f"'{known.name}' now holds the new definition, as in the source model",
            )

    # -- attributes --------------------------------------------------------

    def _apply_attributes(
        self,
        name: str,
        item: GeometryItem,
        call: ast.Call,
        args: Arguments,
        sides: Sequence[int],
        line: int,
        *,
        directions: tuple[int, int] = (1, 2),
    ) -> None:
        """Apply every shell attribute present in *call* to *item*'s thermal mesh.

        ``directions`` says which of the source primitive's parametric
        directions this object's two are; it differs from the identity only for
        the faces of a decomposed box, which each span two of the box's three.
        """
        mesh = item.thermal_mesh
        self._apply_mesh(name, mesh, args, line, directions)
        self._apply_activity(mesh, args, sides, line)
        self._apply_materials(mesh, call, args, sides, line)
        self._apply_thickness(mesh, args, sides, line)
        self._apply_nodes(name, item, args, sides, line, directions)
        for side in sides:
            submodel = args.raw(f"model{side}")
            if isinstance(submodel, str) and submodel:
                self._sides.submodels.setdefault(item.name, {})[side] = submodel
            elif submodel == "":
                # Back to the main model.
                self._sides.submodels.get(item.name, {}).pop(side, None)
        self._report_dropped(name, args, sides, line)
        self._defer_attributes(name, call, args, sides, line)

    def _defer_attributes(
        self, name: str, call: ast.Call, args: Arguments, sides: Sequence[int], line: int
    ) -> None:
        """Keep the side labels and through-thickness settings of *name* as records."""
        for side in sides:
            labels: dict[str, Value] = {}
            for prefix in ("label", "model", "criticality"):
                value = args.raw(f"{prefix}{side}")
                if value is not None:
                    labels[prefix] = value
            if labels:
                self.deferred.side_labels.append(
                    SideLabel(
                        name=name,
                        function=call.name,
                        arguments=labels,
                        source=call.source,
                        line=line,
                        side=side,
                    )
                )
        through: dict[str, Value] = {}
        for key in ("through_cond", "conductance", "emittance"):
            value = args.raw(key)
            if value is not None:
                through[key] = value
        # conductance / emittance only count with EFFECTIVE, so a BULK shell
        # (the default) has nothing left unapplied.
        if str(through.get("through_cond", "BULK")).upper() != "BULK":
            self.deferred.through_thickness.append(
                ThroughThickness(
                    name=name, function=call.name, arguments=through, source=call.source, line=line
                )
            )

    def _apply_mesh(
        self,
        name: str,
        mesh: pcc.gmm.ThermalMesh,
        args: Arguments,
        line: int,
        directions: tuple[int, int],
    ) -> None:
        """Set the cut vectors from ESATAN's face counts, ratios or positions.

        ESATAN's parametric direction 1 is pycanha's, for every primitive the
        reader supports: both run around the circumference of a surface of
        revolution and along the first edge of a planar one.
        """
        for setter, signed in zip(("dir1_mesh", "dir2_mesh"), directions, strict=True):
            source = abs(signed)
            if not any(
                f"{key}{source}" in args for key in ("nodes", "ratio", "meshtype", "meshpositions")
            ):
                continue
            try:
                cuts = esatan_mesh_to_cuts(
                    nodes=args.integer(f"nodes{source}", 1),
                    ratio=args.real(f"ratio{source}", 1.0),
                    mesh_type=args.text(f"meshtype{source}", "regular"),
                    positions=args.reals(f"meshpositions{source}"),
                )
            except EvaluationError as exc:
                self.diagnostics.warning(
                    "ERG_BAD_MESH", f"'{name}' direction {source}: {exc}", line=line
                )
                continue
            if signed < 0:
                # A box face that runs this direction backwards: the cuts stay
                # where the box puts them, measured from the face's own start.
                cuts = tuple(1.0 - cut for cut in reversed(cuts))
            setattr(mesh, setter, list(cuts))

    def _apply_activity(
        self, mesh: pcc.gmm.ThermalMesh, args: Arguments, sides: Sequence[int], line: int
    ) -> None:
        for side in sides:
            if f"side{side}" not in args:
                continue
            raw = args.text(f"side{side}", "Active").strip().lower()
            raw = ACTIVITY_ALIASES.get(raw, raw)
            if raw not in ACTIVITY:
                self.diagnostics.warning(
                    "ERG_UNKNOWN_ACTIVITY", f"unknown surface activity '{raw}'", line=line
                )
                continue
            for attribute, active in zip(_ACTIVITY_ATTRIBUTES, ACTIVITY[raw], strict=True):
                setattr(mesh, attribute, with_side(getattr(mesh, attribute), side, active=active))

    def _apply_materials(
        self,
        mesh: pcc.gmm.ThermalMesh,
        call: ast.Call,
        args: Arguments,
        sides: Sequence[int],
        line: int,
    ) -> None:
        for side in sides:
            optical = self._lookup_optical(call, f"opt{side}", line)
            if optical is not None:
                setattr(mesh, f"side{side}_optical", optical)
            colour = self._lookup_colour(args, f"colour{side}", line)
            if colour is not None:
                setattr(mesh, f"side{side}_color", colour)

        composition = args.text("composition", "SINGLE").upper()
        if composition == "DUAL":
            for side in sides:
                bulk = self._lookup_bulk(call, args, f"bulk{side}", line)
                if bulk is not None:
                    setattr(mesh, f"side{side}_material", bulk)
            return
        bulk = self._lookup_bulk(call, args, "bulk", line)
        if bulk is not None:
            for side in sides:
                setattr(mesh, f"side{side}_material", bulk)

    def _lookup_optical(self, call: ast.Call, key: str, line: int) -> OpticalMaterial | None:
        expr = call.args.get(key)
        if not isinstance(expr, ast.Ref):
            return None
        optical = self.opticals.get(expr.name)
        if optical is None:
            self.diagnostics.warning(
                "ERG_UNKNOWN_OPTICAL", f"no optical named '{expr.name}'", line=line
            )
        return optical

    def _lookup_bulk(
        self, call: ast.Call, args: Arguments, key: str, line: int
    ) -> pcc.gmm.BulkMaterial | None:
        expr = call.args.get(key)
        if isinstance(expr, ast.Ref):
            bulk = self.bulks.get(expr.name)
            if bulk is None and expr.name not in self.bulks:
                self.diagnostics.warning(
                    "ERG_UNKNOWN_BULK", f"no bulk named '{expr.name}'", line=line
                )
            return bulk
        raw = args.raw(key)
        if not isinstance(raw, tuple):
            return None
        try:
            values = _numbers(raw)
        except (TypeError, ValueError):
            return None
        if is_uninitialised_bulk(values):
            return None
        try:
            return bulk_from_triple(f"{call.name}_{key}", values)
        except EvaluationError as exc:
            self.diagnostics.warning("ERG_BAD_BULK", str(exc), line=line)
            return None

    def _lookup_colour(self, args: Arguments, key: str, line: int) -> Color | None:
        """Resolve a palette name to the colour it stands for.

        Through the format's own palette rather than the core's: the names are
        an ESATAN concept, and resolving them here is what lets the writer find
        its way back to a name exactly.
        """
        if key not in args:
            return None
        name = args.text(key, DEFAULT_COLOUR)
        colour = colour_of(name)
        if colour is None:
            self.diagnostics.warning(
                "ERG_UNKNOWN_COLOUR",
                f"colour '{name}' is not in the palette; using {DEFAULT_COLOUR}",
                line=line,
            )
            return colour_of(DEFAULT_COLOUR)
        return colour

    def _apply_thickness(
        self, mesh: pcc.gmm.ThermalMesh, args: Arguments, sides: Sequence[int], line: int
    ) -> None:
        _ = line
        composition = args.text("composition", "SINGLE").upper()
        if composition == "DUAL":
            for side in sides:
                if f"thick{side}" in args:
                    setattr(mesh, f"side{side}_thick", args.real(f"thick{side}", 0.0))
            return
        if "thick" not in args:
            return
        first, second = split_thickness(args.real("thick", 0.0))
        if 1 in sides:
            mesh.side1_thick = first
        if 2 in sides:
            mesh.side2_thick = second

    def _apply_nodes(
        self,
        name: str,
        item: GeometryItem,
        args: Arguments,
        sides: Sequence[int],
        line: int,
        directions: tuple[int, int] = (1, 2),
    ) -> None:
        """Map ``nbase`` / ``ndelta`` onto the per-side start and step.

        A missing or zero ``nbase`` asks ESATAN to number the surface itself,
        continuing from whatever it numbered last.  That sequence cannot be
        reconstructed from the file, so the surface is left unnumbered and
        listed in one summary diagnostic instead.
        """
        mesh = item.thermal_mesh
        for side in sides:
            base_key = f"nbase{side}" if f"nbase{side}" in args else "nbase"
            if base_key not in args:
                if f"opt{side}" in args or f"side{side}" in args:
                    self._unnumbered.append(f"{name}:surface{side}")
                continue
            self._row_steps.get(item.name, {}).pop(side, None)
            base = args.integer(base_key, 0)
            if base == 0:
                self._unnumbered.append(f"{name}:surface{side}")
                setattr(mesh, f"node{side}_start", -1)
                continue
            setattr(mesh, f"node{side}_start", base)
            cells = (max(len(mesh.dir1_mesh) - 1, 1), max(len(mesh.dir2_mesh) - 1, 1))
            step, row_step = self._node_steps(args, side, cells, directions)
            setattr(mesh, f"node{side}_step", step)
            if row_step is not None:
                self._row_steps.setdefault(item.name, {})[side] = _RowStep(
                    row_step, line, self.diagnostics.current_source
                )

    @staticmethod
    def _node_steps(
        args: Arguments, side: int, cells: tuple[int, int], directions: tuple[int, int]
    ) -> tuple[int, int | None]:
        """The node-number increment, and the one from row to row when it takes two.

        The source numbers face (i, j) ``nbase + i * d1 + j * d2``, with ``d1``
        the side's single increment (1 by default) and ``d2`` ``d1 * n1`` when
        not given (n1, n2 the face counts along each direction).  pycanha
        numbers face ``k = i + j * n1`` as ``start + k * step``, so one step is
        exact when ``d2`` is ``d1 * n1``, when there is a single row (n2 = 1,
        step ``d1``) or a single column (n1 = 1, step ``d2``).  Any other pair
        comes back whole, for :meth:`_split_rows`.
        """
        keys = [f"ndelta{side}_{abs(direction)}" for direction in directions]
        single_key = f"ndelta{side}" if f"ndelta{side}" in args else "ndelta"
        single = args.integer(single_key, 1)
        if not any(key in args for key in keys):
            return single, None
        n1, n2 = cells
        first = args.integer(keys[0], single)
        second = args.integer(keys[1], first * n1)
        if n2 == 1 or second == first * n1:
            return first, None
        if n1 == 1:
            return second, None
        return first, second

    def _report_dropped(self, name: str, args: Arguments, sides: Sequence[int], line: int) -> None:
        """Emit one diagnostic per attribute that has nowhere to go."""
        if args.text("analysis_type", "Lumped Parameter").lower().startswith("finite"):
            self.diagnostics.error(
                "ERG_FINITE_ELEMENT",
                f"'{name}' is a finite-element primitive; it is imported as lumped parameter, "
                "which changes its meaning",
                line=line,
            )
        self._report_through_thickness(name, args, line)
        # Labels, criticalities and sub-models are on nearly every surface of
        # a large model; they are reported once per file with a count.
        source = self.diagnostics.current_source
        for prefix, code in _SIDE_ATTRIBUTES:
            if prefix == "model" and self._sides.offsets is not None:
                # The node numbers tell the sub-model.
                continue
            for side in sides:
                # An empty one (model1 = "", the top model) loses nothing.
                if args.raw(f"{prefix}{side}") not in (None, ""):
                    entries = self._sides.dropped.setdefault((code, source), (line, []))[1]
                    entries.append(f"'{name}' surface {side} = {args.raw(f'{prefix}{side}')!r}")
        for side in sides:
            if f"insulation{side}" in args:
                self.diagnostics.warning(
                    "ERG_DROPPED_INSULATION",
                    f"'{name}' surface {side}: insulation layer "
                    f"({args.raw(f'insulation{side}')!r}) is dropped",
                    line=line,
                )

    def _report_side_attributes(self) -> None:
        """One warning per file and kind of dropped side attribute, with a count."""
        what = {
            "ERG_DROPPED_LABEL": "node label",
            "ERG_DROPPED_CRITICALITY": "radiative criticality",
            "ERG_DROPPED_SUBMODEL": "sub-model name",
        }
        for (code, source), (line, entries) in self._sides.dropped.items():
            self.diagnostics.warning(
                code,
                f"{len(entries)} surface(s) in this file drop their {what[code]}: "
                f"{', '.join(entries[:3])}" + (" ..." if len(entries) > 3 else ""),
                line=line,
                source=source,
            )

    def _report_through_thickness(self, name: str, args: Arguments, line: int) -> None:
        """``through_cond`` other than BULK: the model still links the sides through the bulk.

        ``conductance`` and ``emittance`` only count with ``EFFECTIVE``; under
        ``BULK`` the source format ignores them too, so they are not reported.
        """
        if "through_cond" not in args:
            return
        setting = str(args.raw("through_cond")).upper()
        if setting == "BULK":
            return
        if setting == "NONE":
            self.diagnostics.error(
                "ERG_THROUGH_THICKNESS",
                f"'{name}': through_cond = NONE asks for no conductor through the thickness; "
                "the two sides are linked through the bulk conductivity instead",
                line=line,
            )
        elif setting == "EFFECTIVE":
            given = ", ".join(
                f"{key} = {args.raw(key)!r}" for key in ("conductance", "emittance") if key in args
            )
            self.diagnostics.error(
                "ERG_THROUGH_THICKNESS",
                f"'{name}': through_cond = EFFECTIVE"
                + (f" ({given})" if given else "")
                + " is not applied; the two sides are linked through the bulk conductivity "
                "instead",
                line=line,
            )
        else:
            self.diagnostics.warning(
                "ERG_THROUGH_THICKNESS",
                f"'{name}': through_cond = {args.raw('through_cond')!r} is not a known setting; "
                "the two sides are linked through the bulk conductivity",
                line=line,
            )

    # -- composition -------------------------------------------------------

    def _assign_composition(self, name: str, expr: ast.BinOp, line: int) -> None:
        """Build one ``a + b - c`` expression: everything added, less everything cut.

        The two operators may be mixed, and a mixed expression cuts the *whole*
        combination rather than only its first operand -- ESATAN's own
        documentation reaches that form by adding to an existing cut, writing
        ``c = a - b; c = c + d;`` back out as ``c = a + d - b``.  So the
        operands are split by their operator and not by their position.
        """
        terms, operators = _flatten(expr)
        # The leading term has no operator of its own; it is always combined.
        signs = ["+", *operators]
        # A term that cannot be resolved -- most often a primitive this reader
        # skipped -- must not take its siblings down with it: the surviving
        # operands are still combined, and only the missing one is reported.
        triples = [
            (sign, term, self._operand(sign, term, name, line))
            for sign, term in zip(signs, terms, strict=True)
        ]
        kept = [(sign, term, child) for sign, term, child in triples if child is not None]
        if not kept:
            return
        for _, term, _child in kept:
            if isinstance(term, ast.Ref):
                self.consumed.add(term.name)
        targets = [child for sign, _, child in kept if sign == "+"]
        cutters = [(term, child) for sign, term, child in kept if sign == "-"]
        if not cutters:
            self._combine(name, targets, line)
            return
        if not targets:
            # Every added operand went missing, so there is nothing left for the
            # cutters to act on and a cut group would be registered with no
            # target at all.  The reason each one went is already reported.
            self.diagnostics.error(
                "ERG_NO_CUT_TARGET",
                f"'{name}' has no geometry left to cut; the statement was skipped",
                line=line,
            )
            return
        self._cut(name, targets, cutters, line)

    def _operand(
        self, sign: str, term: ast.Expr, owner: str, line: int
    ) -> GeometryItem | GeometryGroup | GeometryGroupCutted | None:
        """One operand of a composition; a half-space counts only after a ``-``."""
        if sign == "+" and isinstance(term, ast.Ref) and term.name in self.tools.half_spaces:
            self.diagnostics.warning(
                "ERG_HALF_SPACE_ADDED",
                f"'{owner}' adds '{term.name}', a SHELL_HALF_SPACE, which only cuts; "
                "it is left out",
                line=line,
            )
            return None
        return self._geometry_operand(term, owner, line)

    def _geometry_operand(
        self, expr: ast.Expr, owner: str, line: int
    ) -> GeometryItem | GeometryGroup | GeometryGroupCutted | None:
        """Resolve one operand of a composition, without taking ownership of it."""
        if not isinstance(expr, ast.Ref):
            self.diagnostics.error(
                "ERG_BAD_OPERAND",
                f"'{owner}' combines something that is not a geometry name",
                line=line,
            )
            return None
        geometry = self.geometries.get(expr.name)
        if geometry is None:
            # A name this reader skipped on purpose has already been reported,
            # with the reason.  Raising a second error here would double-count
            # one reduction and hide the genuinely unknown names among them.
            if expr.name in self._skipped:
                self.diagnostics.info(
                    "ERG_SKIPPED_OPERAND",
                    f"'{owner}' combines '{expr.name}', a {self._skipped[expr.name]} that was "
                    "skipped; the remaining operands are combined without it",
                    line=line,
                )
            elif self.declared.get(expr.name) in _GEOMETRY_KINDS:
                # Declared and never given a shape: an empty geometry, which a
                # model uses as a placeholder.
                self.diagnostics.info(
                    "ERG_EMPTY_GEOMETRY",
                    f"'{owner}' combines '{expr.name}', which is declared but never defined; "
                    "it counts as empty",
                    line=line,
                )
            else:
                self.diagnostics.error(
                    "ERG_UNKNOWN_GEOMETRY",
                    f"'{owner}' refers to '{expr.name}', which was never built",
                    line=line,
                )
            return None
        if self._is_removed(geometry):
            # Its only face pair was removed: nothing of it takes part.
            return None
        if expr.name in self.consumed and expr.name not in self.tools.half_spaces:
            # A shell may take part in the hierarchy only once; reusing one
            # would put the same object under two parents.  A half-space never
            # enters it: each cut builds a solid of its own from it.
            self.diagnostics.error(
                "ERG_REUSED_GEOMETRY",
                f"'{expr.name}' is already part of the hierarchy and cannot also be used "
                f"in '{owner}'",
                line=line,
            )
            return None
        return geometry

    def _combine(
        self,
        name: str,
        children: Sequence[GeometryItem | GeometryGroup | GeometryGroupCutted],
        line: int,
    ) -> None:
        _ = line
        self._register(name, GeometryGroup(self._core_name(name), list(children)))

    def _cut(
        self,
        name: str,
        targets: Sequence[GeometryItem | GeometryGroup | GeometryGroupCutted],
        candidates: Sequence[tuple[ast.Expr, GeometryItem | GeometryGroup | GeometryGroupCutted]],
        line: int,
    ) -> None:
        """Build a cut group, leaving out the cutters that bound no solid.

        Every added operand is a target: the cut takes the combination, and a
        cut group holds the several targets that expresses directly, so the
        expression survives a round trip through the writer unchanged.
        """
        cutters: list[GeometryItem] = []
        senses: list[pcc.gmm.CutSense] = []
        for term, candidate in candidates:
            cutter_name = term.name if isinstance(term, ast.Ref) else "<expression>"
            # A box arrives here as its six faces and a prism as its three walls;
            # a group cannot cut, so it is re-read as the closed solid the same
            # statement describes.
            cutter = (
                candidate
                if isinstance(candidate, GeometryItem)
                else self._solid_form(cutter_name, line)
            )
            if cutter is None:
                self.diagnostics.error(
                    "ERG_CUTTER_NOT_PRIMITIVE",
                    f"'{cutter_name}' is not a single primitive and cannot cut '{name}'",
                    line=line,
                )
                continue
            if isinstance(cutter.primitive, _FLAT_PRIMITIVES):
                # The half-space is the part taken away, whatever the sense.
                cutters.append(self._plane_cutter(cutter_name, cutter))
                senses.append(pcc.gmm.CutSense.KEEP_OUTSIDE)
                continue
            if not pcc.gmm.is_closed_solid(cutter.primitive):
                self.diagnostics.error(
                    "ERG_CUTTER_NOT_SOLID",
                    f"'{cutter_name}' does not bound a solid and cannot be used as a cutter",
                    line=line,
                )
                continue
            cutters.append(cutter)
            senses.append(self._cut_sense(cutter_name))
        if not cutters:
            self._combine(name, targets, line)
            return
        self._register(
            name,
            GeometryGroupCutted(self._core_name(name), list(targets), cutters, cut_senses=senses),
        )

    def _cut_sense(self, name: str) -> pcc.gmm.CutSense:
        """What *name* keeps when it cuts: what it encloses, unless its ``sense`` is -1."""
        if self.senses.get(name, 1) == -1:
            return pcc.gmm.CutSense.KEEP_OUTSIDE
        return pcc.gmm.CutSense.KEEP_INSIDE

    def _plane_cutter(self, name: str, flat: GeometryItem) -> GeometryItem:
        """A flat shell used as a cutter: the half-space on one of its sides.

        A flat cutter cuts as the infinite plane it lies in, whatever its own
        extent: ``sense = 1`` (the default) takes away everything on its
        surface 1 side, ``sense = -1`` everything on its surface 2 side.  That
        half-space is a closed solid -- a box far larger than any model, with
        one face in the plane -- placed by the flat shell's own transformation,
        so a ROTATE / TRANSLATE of the shell moves the plane with it.  Each use
        gets its own box, since a cutter belongs to one cut.
        """
        primitive = flat.primitive
        middle = np.array([0.5, 0.5])
        point = np.asarray(primitive.to_cartesian(middle), dtype=np.float64)
        normal = np.asarray(primitive.normal_at_uv(middle), dtype=np.float64)
        removed = normal if self.senses.get(name, 1) != -1 else -normal
        placement = _transformation(*half_space_placement(point, removed))
        return GeometryItem(
            self._fresh_name(f"{flat.name}_half_space"),
            pcc.gmm.Cube(np.zeros(3), np.full(3, HALF_SPACE_SIZE)),
            ThermalMesh(),
            placement.compose(flat.transform),
        )

    def _fresh_name(self, base: str) -> str:
        """A name nothing in the model has, for an object the file does not name."""
        name = base
        count = 1
        while name.lower() in self._taken_names:
            count += 1
            name = f"{base}_{count}"
        self._taken_names.add(name.lower())
        return name

    def _solid_form(self, name: str, line: int) -> GeometryItem | None:
        """Re-read a decomposed shape as a closed solid, since a group cannot cut.

        A cutting tool needs no mesh, optical properties or node numbers, so the
        flat faces built for the geometry reading are dropped and the registered
        object is replaced -- the shape was only ever going to be one of the two.
        Boxes and prisms are the two that have a solid reading; anything else
        has none, and ``None`` is what tells the caller to report that.
        """
        return self._box_solid_form(name, line) or self._prism_solid_form(name, line)

    def _box_solid_form(self, name: str, line: int) -> GeometryItem | None:
        """The closed-solid reading of a box, if *name* is one."""
        axes = self.tools.box_axes.get(name)
        if axes is None:
            return None
        notes: list[Note] = []
        try:
            solid = box_solid(axes, notes)
        except EvaluationError as exc:
            self.diagnostics.error("ERG_BAD_PRIMITIVE", f"'{name}': {exc}", line=line)
            return None
        for code, message in notes:
            self.diagnostics.warning(code, f"'{name}': {message}", line=line)
        # The solid sits where the box's own points put it, and then wherever
        # ROTATE / TRANSLATE moved the box (its group of faces) since.
        placement = _transformation(solid.centre, solid.rotation)
        moved = self.geometries.get(name)
        item = GeometryItem(
            self._core_name(name),
            solid.primitive,
            ThermalMesh(),
            placement if moved is None else placement.compose(moved.transform),
        )
        self.geometries[name] = item
        self._boxes.pop(name, None)
        self.diagnostics.info(
            "ERG_BOX_CUTTER",
            f"'{name}' is a box used as a cutting tool, so it is read as a single closed "
            "solid rather than as its six faces",
            line=line,
        )
        return item

    def _prism_solid_form(self, name: str, line: int) -> GeometryItem | None:
        """The closed-solid reading of a triangular prism, if *name* is one.

        The prism's two triangular ends exist only in this reading, where they
        close the volume being subtracted and are never meshed or radiated.
        """
        corners = self.tools.prism_corners.get(name)
        if corners is None:
            return None
        try:
            solid = prism_solid(corners)
        except EvaluationError as exc:
            self.diagnostics.error("ERG_BAD_PRIMITIVE", f"'{name}': {exc}", line=line)
            return None
        # Moved wherever ROTATE / TRANSLATE moved the prism (its group of walls).
        moved = self.geometries.get(name)
        item = GeometryItem(self._core_name(name), solid, ThermalMesh())
        if moved is not None:
            item.transform = moved.transform
        self.geometries[name] = item
        self._prisms.pop(name, None)
        self.diagnostics.info(
            "ERG_PRISM_CUTTER",
            f"'{name}' is a triangular prism used as a cutting tool, so it is read as a "
            "single closed solid -- with the two triangular ends its shell form has not",
            line=line,
        )
        return item

    def _single_combination(self, name: str, call: ast.Call, line: int) -> None:
        expr = call.args.get("geometry")
        child = self._geometry_operand(expr, name, line) if expr is not None else None
        if child is None or not isinstance(expr, ast.Ref):
            return
        self.consumed.add(expr.name)
        # A one-element combination exists precisely so it stays distinguishable
        # from an alias, so it is kept as a group rather than collapsed.
        self._register(name, GeometryGroup(self._core_name(name), [child]))

    def _assemble(self, name: str, call: ast.Call, line: int) -> None:
        """Bind two components with a relative placement.

        A static assembly -- no automatic orientation and no spin -- is exactly a
        group with the moving component transformed, and is imported without
        loss.  Anything kinematic is imported in its initial pose with the
        motion dropped.
        """
        args = self._arguments(call)
        orientation = args.text("orientation", "NO_ORIENTATION").upper()
        rotation_rate = args.real("rotation_rate", 0.0)
        if orientation != "NO_ORIENTATION" or rotation_rate != 0.0:
            self.diagnostics.unsupported(
                "ERG_KINEMATIC_ASSEMBLY",
                f"'{name}' is a kinematic assembly (orientation {orientation!r}, rate "
                f"{rotation_rate}); it is imported in its initial pose and the motion is dropped",
                line=line,
            )
        reference = call.args.get("ref_comp")
        moving = call.args.get("moving_comp")
        if reference is None or moving is None:
            self.diagnostics.error(
                "ERG_BAD_ASSEMBLY", f"'{name}' needs ref_comp and moving_comp", line=line
            )
            return
        first = self._geometry_operand(reference, name, line)
        second = self._geometry_operand(moving, name, line)
        if first is None or second is None:
            return
        for expr in (reference, moving):
            if isinstance(expr, ast.Ref):
                self.consumed.add(expr.name)
        placement = _transformation(
            [args.real("xt", 0.0), args.real("yt", 0.0), args.real("zt", 0.0)],
            _rotation_matrix(args.angle("xr", 0.0), args.angle("yr", 0.0), args.angle("zr", 0.0)),
        )
        second.transform = second.transform.compose(placement)
        self._register(name, GeometryGroup(self._core_name(name), [first, second]))

    # -- transformations ---------------------------------------------------

    def _apply_transform(
        self, function: str, call: ast.Call, line: int, *, result: str | None = None
    ) -> None:
        """``ROTATE`` / ``TRANSLATE`` of ``object_name``, called alone or assigned to *result*.

        Assigned to another name (``Y = TRANSLATE(object_name = X, ...)``) the call
        returns a moved copy and X stays where it is; assigned to the same
        name, or called alone, it moves the object itself.
        """
        target = call.args.get("object_name")
        if (
            isinstance(target, ast.Ref)
            and target.name in self._skipped
            and target.name not in self.geometries
        ):
            # Skipped on purpose, and reported once already; a copy of it is
            # skipped too.
            skipped = self._skipped[target.name]
            if result is not None:
                self._skipped[result] = skipped
            self.diagnostics.info(
                "ERG_SKIPPED_TRANSFORM",
                f"{function} of '{target.name}', a {skipped} that was skipped, was not applied",
                line=line,
            )
            return
        if not isinstance(target, ast.Ref) or target.name not in self.geometries:
            self.diagnostics.error(
                "ERG_TRANSFORM_TARGET",
                f"{function} names an object that does not exist",
                line=line,
            )
            return
        args = self._arguments(call)
        if function == "ROTATE":
            change = _transformation(
                np.zeros(3),
                _rotation_matrix(
                    args.angle("x_ang", 0.0),
                    args.angle("y_ang", 0.0),
                    args.angle("z_ang", 0.0),
                ),
            )
        else:
            change = CoordinateTransformation.from_translation(
                np.array(
                    [
                        args.real("x_dist", 0.0),
                        args.real("y_dist", 0.0),
                        args.real("z_dist", 0.0),
                    ]
                )
            )
        geometry = (
            self._copy(target.name, result, line)
            if result is not None and result != target.name
            else self.geometries[target.name]
        )
        clear = bool(args.raw("clear"))
        # `clear` discards the whole accumulated placement -- the translation as
        # well as the rotation -- rather than only the part this call sets.
        geometry.transform = change if clear else geometry.transform.compose(change)

    def _copy(self, source: str, name: str, line: int) -> _Geometry:
        """Make *name* a copy of *source*, which is left as it was.

        The copy has everything the source has -- shape, placement, mesh,
        materials and node numbers -- so a model that does not number it again
        has the same node numbers on both.  The parts of a copied group have no
        name in the file, so each one is named after the copy.
        """
        original = self.geometries[source]
        parts: dict[int, GeometryItem] = {}
        copy = self._copied(original, self._core_name(name), parts)
        self._register(name, copy)
        if source in self.tools.half_spaces:
            self.tools.half_spaces.add(name)
        _copy_key(self.senses, source, name)
        _copy_key(self.tools.box_axes, source, name)
        _copy_key(self.tools.prism_corners, source, name)
        _copy_key(self._boxes, source, name)
        _copy_key(self._prisms, source, name)
        faces = self._faces.get(source)
        if faces is not None and all(id(face) in parts for face in faces):
            self._faces[name] = [parts[id(face)] for face in faces]
        if not isinstance(original, GeometryItem):
            self.diagnostics.info(
                "ERG_COPY_PART_NAMES",
                f"'{name}' is a copy of '{source}'; its parts are named "
                f"'{copy.name}_<part>' in the model",
                line=line,
            )
        return copy

    def _copied(
        self, geometry: pcc.gmm.Geometry, name: str, parts: dict[int, GeometryItem]
    ) -> _Geometry:
        """A copy of the subtree *geometry*, named *name*; *parts* maps each item to its copy."""
        if isinstance(geometry, pcc.gmm.GeometryItem):
            return self._copied_item(geometry, name, parts)
        if isinstance(geometry, pcc.gmm.GeometryGroupCutted):
            return GeometryGroupCutted(
                name,
                [
                    self._copied(part, self._part_name(name, part), parts)
                    for part in geometry.targets
                ],
                [
                    self._copied_item(part, self._part_name(name, part), parts)
                    for part in geometry.cutters
                ],
                geometry.transform,
                geometry.cut_senses,
            )
        return GeometryGroup(
            name,
            [self._copied(part, self._part_name(name, part), parts) for part in geometry.children],
            geometry.transform,
        )

    def _copied_item(
        self, item: pcc.gmm.GeometryItem, name: str, parts: dict[int, GeometryItem]
    ) -> GeometryItem:
        # The mesh is held by value, so building the item copies it.
        copy = GeometryItem(name, item.primitive, item.thermal_mesh, item.transform)
        copy.mesh_options_override = item.mesh_options_override
        if item.name in self._row_steps:
            self._row_steps[name] = dict(self._row_steps[item.name])
        self._sides.submodels[name] = dict(self._sides.submodels.get(item.name, {}))
        parts[id(item)] = copy
        return copy

    def _part_name(self, copy: str, part: pcc.gmm.Geometry) -> str:
        return self._fresh_name(f"{copy}_{part.name}")

    # -- attribute overrides -----------------------------------------------

    def _dotted_override(self, statement: ast.Assignment) -> None:
        """``X.NBASE1 = 1000;`` -- one attribute of one object."""
        target = statement.target
        attribute = target.attribute
        if attribute is None:
            return
        geometry = self.geometries.get(target.name)
        if geometry is None:
            if self.declared.get(target.name) == "BULK" or target.name in self.bulk_values:
                self._bulk_field(target.name, attribute, statement.value, statement.line)
                return
            self._store_value(".".join(target.path), statement.value, statement.line)
            return
        call = ast.Call(
            "attribute assignment",
            {attribute: statement.value},
            line=statement.line,
            end_line=statement.end_line,
            source=statement.source,
        )
        self._override_object(target.name, call, _BOTH_SIDES, statement.line)

    def _override(self, call: ast.Call) -> None:
        """``DEFINE_GEOMETRY_ATTRIBUTES`` / ``SET_ATTRIBUTE_RECURSIVE``."""
        expr = call.args.get("geometry")
        if not isinstance(expr, ast.Ref) or expr.name not in self.geometries:
            self.diagnostics.warning(
                "ERG_OVERRIDE_TARGET",
                f"{call.name} names an object that does not exist",
                line=call.line,
            )
            return
        # Both forms reach the whole subtree: an attribute definition applied to
        # a group, a cut or an assembly affects everything inside it, which is
        # what the recursive form does explicitly.
        sides = self._selected_sides(call)
        if call.name.upper() == "DEFINE_GEOMETRY_ATTRIBUTES":
            selection = [key for key in ("faces", "solid_surfaces", "volumes") if key in call.args]
            if selection and selection[0] == "faces" and self._number_faces(expr.name, call):
                return
            if selection:
                # Per-face and per-solid selections have no counterpart on a
                # mesh, which holds one value per side; applying them to the
                # whole surface would change faces the statement does not name.
                self.diagnostics.unsupported(
                    "ERG_ATTRIBUTE_SELECTION",
                    f"{call.name} with {selection[0]} was not applied: only shell_surfaces "
                    "selections are supported",
                    line=call.line,
                )
                self.deferred.face_attributes.append(
                    FaceAttributes(
                        name=expr.name,
                        function=call.name,
                        arguments=self._record_arguments(call),
                        source=call.source,
                        line=call.line,
                        selection=selection[0],
                    )
                )
                return
            call = _per_side(call, sides)
        self._override_object(expr.name, call, sides, call.line)

    def _number_faces(self, name: str, call: ast.Call) -> bool:
        """``faces = {...}, nbase = n`` on one cell: number it, if the side still runs in step.

        Faces ``2k - 1`` and ``2k`` are the two sides of a primitive's k-th
        cell, cells running direction 1 fastest.  The model numbers a side by a
        start and an increment, so the number is applied while the side, with
        it, still forms one; a side that does not is reported at the end of the
        read.  Returns False -- the selection stays unapplied and is reported as
        before -- for anything but node numbers on the faces of one cell of a
        single primitive.
        """
        item = self.geometries.get(name)
        faces = call.args.get("faces")
        if (
            not isinstance(item, GeometryItem)
            or "nbase" not in call.args
            or set(call.args) - _FACE_NUMBER_ARGUMENTS
            or not isinstance(faces, ast.Array)
        ):
            return False
        mesh = item.thermal_mesh
        count = mesh.num_face_pairs
        numbers = [int(face.value) for face in faces.items if isinstance(face, ast.Num)]
        if (
            not numbers
            or len(numbers) != len(faces.items)
            or any(not 1 <= face <= 2 * count for face in numbers)
            or len({(face - 1) // 2 for face in numbers}) != 1
        ):
            return False
        try:
            base = self._arguments(call).integer("nbase")
        except (EvaluationError, TypeError, ValueError):
            return False
        record = self._sides.face_numbers.get(name)
        if record is None:
            record = _FaceNumbers(base={side: _side_numbers(mesh, side) for side in _BOTH_SIDES})
            self._sides.face_numbers[name] = record
        cell = (numbers[0] - 1) // 2
        touched = sorted({1 + (face - 1) % 2 for face in numbers})
        for side in touched:
            record.given[side, cell] = base
        record.statements.append(
            FaceAttributes(
                name=name,
                function=call.name,
                arguments=self._record_arguments(call),
                source=call.source,
                line=call.line,
                selection="faces",
            )
        )
        for side in touched:
            numbering = [
                record.given.get((side, position), number)
                for position, number in enumerate(record.base[side])
            ]
            fitted = _start_and_step(numbering)
            if fitted is None:
                record.irregular.add(side)
                continue
            record.irregular.discard(side)
            setattr(mesh, f"node{side}_start", fitted[0])
            setattr(mesh, f"node{side}_step", fitted[1])
        return True

    def _report_face_numbers(self) -> None:
        """The items whose ``faces = {...}`` numbers no start and increment reproduce."""
        for name, record in self._sides.face_numbers.items():
            if not record.irregular:
                continue
            first = record.statements[0]
            sides = " and ".join(str(side) for side in sorted(record.irregular))
            self.diagnostics.unsupported(
                "ERG_ATTRIBUTE_SELECTION",
                f"'{name}': the node numbers its {len(record.statements)} faces selection(s) "
                f"give surface {sides} do not run as one start and increment, which is all a "
                "surface's numbering can be; the surface keeps its last numbering that did",
                line=first.line,
                source=first.source,
            )
            self.deferred.face_attributes.extend(record.statements)

    def _report_submodel_clashes(self) -> None:
        """Node numbers that two sub-models use: one node once the names are dropped."""
        if self._sides.offsets is not None:
            return
        items = {
            item.name: item
            for geometry in self.geometries.values()
            for item in _items_of(geometry)
            if not self._is_removed(item)
        }
        owners: dict[int, set[str]] = {}
        for name, sides in self._sides.submodels.items():
            item = items.get(name)
            if item is None:
                continue
            for side, submodel in sides.items():
                for number in _side_numbers(item.thermal_mesh, side):
                    if number is not None:
                        owners.setdefault(number, set()).add(submodel)
        shared = sorted(number for number, names in owners.items() if len(names) > 1)
        if shared:
            self.diagnostics.error(
                "ERG_SUBMODEL_NODE_CLASH",
                f"{len(shared)} node number(s) are used by more than one sub-model; the "
                "sub-model names are dropped, so each becomes a single node: "
                + ", ".join(
                    f"{number} ({', '.join(sorted(owners[number]))})" for number in shared[:5]
                )
                + (" ..." if len(shared) > 5 else ""),
            )

    def _selected_sides(self, call: ast.Call) -> Sequence[int]:
        raw = call.args.get("shell_surfaces")
        if not isinstance(raw, ast.Array):
            return _BOTH_SIDES
        chosen = [
            int(item.value)
            for item in raw.items
            if isinstance(item, ast.Num) and int(item.value) in _BOTH_SIDES
        ]
        return tuple(chosen) or _BOTH_SIDES

    def _override_object(self, name: str, call: ast.Call, sides: Sequence[int], line: int) -> None:
        args = self._arguments(call)
        geometry = self.geometries[name]
        for item in _items_of(geometry):
            self._apply_attributes(item.name, item, call, args, sides, line)
        if "sense" in args:
            self.senses[name] = args.integer("sense")
            if isinstance(self._holder_of(geometry), GeometryGroupCutted):
                self._replace_part(geometry, geometry, self._cut_sense(name))


def _per_side(call: ast.Call, sides: Sequence[int]) -> ast.Call:
    """DEFINE_GEOMETRY_ATTRIBUTES with its side-less attributes spelled per side.

    The statement writes ``optical = X`` for the surfaces it selects where a
    primitive writes ``opt1`` / ``opt2``; respelling it once here lets the one
    attribute path serve both.  Its ``ndelta1`` / ``ndelta2`` are the steps
    along each direction of every selected surface, which a primitive spells
    ``ndelta1_1``, ``ndelta2_1`` and so on -- not the steps of surfaces 1 and 2.
    """
    args = dict(call.args)
    for key, prefix in _SIDELESS_ATTRIBUTES.items():
        expr = args.pop(key, None)
        if expr is None:
            continue
        for side in sides:
            args.setdefault(f"{prefix}{side}", expr)
    for direction in (1, 2):
        expr = args.pop(f"ndelta{direction}", None)
        if expr is None:
            continue
        for side in sides:
            args.setdefault(f"ndelta{side}_{direction}", expr)
    return dataclasses.replace(call, args=args)


def _colour_unset_sides(mesh: pcc.gmm.ThermalMesh, args: Arguments) -> None:
    """Give the format's default colour to each side a definition does not colour.

    A new mesh has a colour of its own on each side, and on side 2 it is not
    the one the format gives an uncoloured surface.  Display only.
    """
    default = colour_of(DEFAULT_COLOUR)
    for side in _BOTH_SIDES:
        if f"colour{side}" not in args:
            setattr(mesh, f"side{side}_color", default)


def _name_of(expr: ast.Expr | None) -> str:
    """The name an argument gives: a symbol as written, or the text of a string."""
    if isinstance(expr, ast.Ref):
        return ".".join(expr.path)
    if isinstance(expr, ast.Str):
        return expr.value
    return ""


def _move_key[V](table: dict[str, V], old: str, new: str) -> None:
    """Re-key *table*'s entry for *old* under *new*, if it has one."""
    if old in table:
        table[new] = table.pop(old)


def _copy_key[V](table: dict[str, V], source: str, name: str) -> None:
    """Give *name* the entry *table* has for *source*, if it has one."""
    if source in table:
        table[name] = table[source]


def _is_active(mesh: pcc.gmm.ThermalMesh) -> bool:
    """Whether any side of *mesh* radiates or conducts."""
    return any(
        mesh.is_radiative_active(side) or mesh.is_conductive_active(side) for side in _BOTH_SIDES
    )


def _parts_of(geometry: GeometryGroup | GeometryGroupCutted) -> list[pcc.gmm.Geometry]:
    """The parts a group or a cut group holds directly: children, or targets and cutters."""
    if isinstance(geometry, GeometryGroupCutted):
        return [*geometry.targets, *geometry.cutters]
    return list(geometry.children)


def _is_last_target(holder: GeometryGroupCutted, geometry: object) -> bool:
    """Whether *geometry* is the only thing *holder* cuts."""
    targets = holder.targets
    return len(targets) == 1 and targets[0] is geometry


def _deletion_refusal(
    holder: GeometryGroup | GeometryGroupCutted | None, geometry: object
) -> str | None:
    """Why *geometry* may not be deleted from *holder*, or None when it may.

    A deletion has to leave a consistent hierarchy: a combination or a cut
    keeps at least two parts, and a cut keeps at least one part to cut.
    """
    if holder is None:
        return None
    if len(_parts_of(holder)) < 3:
        return f"one of the last two parts of '{holder.name}'"
    if isinstance(holder, GeometryGroupCutted) and _is_last_target(holder, geometry):
        return f"the only part '{holder.name}' cuts"
    return None


def _items_of(
    geometry: GeometryItem | GeometryGroup | GeometryGroupCutted,
) -> Iterable[GeometryItem]:
    """Every leaf primitive in a subtree.

    An override applied to a group or a cut reaches everything inside it, so the
    three override forms differ only in which objects they start from.
    """
    if isinstance(geometry, GeometryItem):
        yield geometry
        return
    children: list[object] = list(geometry.children)
    if isinstance(geometry, GeometryGroupCutted):
        children = [*geometry.targets, *geometry.cutters]
    for child in children:
        if isinstance(child, GeometryItem | GeometryGroup | GeometryGroupCutted):
            yield from _items_of(child)


def _subtree(geometry: object) -> Iterable[object]:
    """*geometry* and every group, cut and item under it."""
    pending = [geometry]
    while pending:
        node = pending.pop()
        yield node
        if isinstance(node, GeometryGroupCutted):
            pending.extend([*node.targets, *node.cutters])
        elif isinstance(node, GeometryGroup):
            pending.extend(node.children)


def _numbers(value: object) -> list[float]:
    """Read a vector literal as plain floats, rejecting anything else."""
    if not isinstance(value, tuple):
        return []
    return [float(item) for item in value if isinstance(item, int | float)]


def _side_numbers(mesh: pcc.gmm.ThermalMesh, side: int) -> list[int | None]:
    """The node number of every cell of one side, None throughout when it has none."""
    start = getattr(mesh, f"node{side}_start")
    if start < 0:
        return [None] * mesh.num_face_pairs
    step = getattr(mesh, f"node{side}_step")
    return [start + position * step for position in range(mesh.num_face_pairs)]


def _start_and_step(numbers: Sequence[int | None]) -> tuple[int, int] | None:
    """The start and increment that give *numbers*, or None if none does.

    The increment may be negative: a surface may number its cells downwards.
    """
    if not numbers or any(number is None for number in numbers):
        return None
    values = [number for number in numbers if number is not None]
    start = values[0]
    step = values[1] - start if len(values) > 1 else 1
    if any(value != start + position * step for position, value in enumerate(values)):
        return None
    return start, step


def _flat_numbers(value: object) -> list[float]:
    """Every number of a (possibly nested) vector literal, in order; [] if any item is not one."""
    if not isinstance(value, tuple):
        return []
    numbers: list[float] = []
    for item in value:
        if isinstance(item, tuple):
            inner = _flat_numbers(item)
            if not inner:
                return []
            numbers.extend(inner)
        elif isinstance(item, int | float) and not isinstance(item, bool):
            numbers.append(float(item))
        else:
            return []
    return numbers


def _written(expr: ast.Expr) -> str:
    """A short rendering of *expr* for a diagnostic."""
    if isinstance(expr, ast.Num):
        return f"{expr.value:g}"
    if isinstance(expr, ast.Str):
        return f'"{expr.value}"'
    if isinstance(expr, ast.Ref):
        return ".".join(expr.path)
    if isinstance(expr, ast.Vector | ast.Array):
        return "[" + ", ".join(_written(item) for item in expr.items) + "]"
    return "an expression"


def _names_in(expr: ast.Expr) -> set[str]:
    """Every symbol *expr* reads, by its leading name."""
    names: set[str] = set()
    pending: list[ast.Expr] = [expr]
    while pending:
        current = pending.pop()
        if isinstance(current, ast.Ref):
            names.add(current.name)
        elif isinstance(current, ast.Index):
            names.add(current.name)
            pending.extend(current.indices)
        elif isinstance(current, ast.BinOp):
            pending.extend((current.left, current.right))
        elif isinstance(current, ast.UnaryOp):
            pending.append(current.operand)
        elif isinstance(current, ast.Vector | ast.Array):
            pending.extend(current.items)
        elif isinstance(current, ast.Call):
            pending.extend(current.args.values())
            pending.extend(current.positional)
    return names


def _iter_indices(expr: ast.Expr) -> Iterable[ast.Index]:
    """Every array read inside *expr*, however deeply nested."""
    pending: list[ast.Expr] = [expr]
    while pending:
        current = pending.pop()
        if isinstance(current, ast.Index):
            yield current
            pending.extend(current.indices)
        elif isinstance(current, ast.Vector | ast.Array):
            pending.extend(current.items)
        elif isinstance(current, ast.BinOp):
            pending.extend((current.left, current.right))
        elif isinstance(current, ast.UnaryOp):
            pending.append(current.operand)
        elif isinstance(current, ast.Call):
            pending.extend(current.args.values())
            pending.extend(current.positional)


def _describe_statement(statement: ast.Statement) -> str:
    """Name a statement the way a reader of the source file would recognise it."""
    if isinstance(statement, ast.CallStmt):
        return statement.name.upper()
    if isinstance(statement, ast.Declaration):
        return f"{statement.kind.upper()} declaration"
    return type(statement).__name__


def _flatten(expr: ast.Expr) -> tuple[list[ast.Expr], list[str]]:
    """Unpick a left-associated ``+``/``-`` chain into its operands and operators."""
    terms: list[ast.Expr] = []
    operators: list[str] = []
    node = expr
    while isinstance(node, ast.BinOp) and node.op in "+-":
        terms.append(node.right)
        operators.append(node.op)
        node = node.left
    terms.append(node)
    terms.reverse()
    operators.reverse()
    return terms, operators


def read_erg_into(
    model: pcc.gmm.GeometryModel,
    path: str | Path,
    *,
    strict: bool = False,
    on_diagnostic: Callable[[Diagnostic], None] | None = None,
    prop_env: str | None = None,
    relocate_includes: bool = False,
    temperature_units: ErgTemperatureUnits = "C",
    flatten: Mapping[str, int] | None = None,
) -> DiagnosticCollector:
    """Read ESATAN geometry from *path* into an existing model.

    *prop_env* selects the property environment (``"EOL"``, say) whose optical
    rows are used; an optical without a row for it, and every optical when it
    is None, uses its default row.

    An included file that cannot be found raises.  With *relocate_includes*,
    include paths written for another folder are moved to this one: see
    :mod:`pycanha.io.esatan.includes`.

    *temperature_units* is the scale (``"C"`` or ``"K"``) of the temperature
    axis of the file's property tables.  A bulk that names a table takes its
    value at 0 °C, which is x = 0 or x = 273.15 depending on it.

    *flatten* is the number to add to the nodes of each sub-model.

    Returns the diagnostics produced, which is how a caller finds out what the
    source expressed that the model does not.
    """
    if temperature_units not in get_args(ErgTemperatureUnits.__value__):
        msg = f'temperature_units must be "C" or "K", not {temperature_units!r}'
        raise ValueError(msg)
    offsets = None if flatten is None else checked_offsets(flatten)
    collector = DiagnosticCollector(
        source=str(path),
        strict=strict,
        operation="Read ESATAN geometry",
        on_diagnostic=on_diagnostic,
    )

    def relocated(old: str, new: Path) -> None:
        collector.info(
            "ERG_INCLUDE_RELOCATED",
            f"includes under '{old}' are read from '{new}'",
        )

    resolver = IncludeResolver(
        path, relocate=relocate_includes, suffixes=_INCLUDE_SUFFIXES, on_relocated=relocated
    )
    parsed = parse_file(path, collector=collector, resolver=resolver)
    if parsed.name and parsed.name != model.name:
        collector.info(
            "ERG_MODEL_NAME",
            f"the file declares model '{parsed.name}'; it was read into '{model.name}'",
        )
    builder = _Builder(
        model, collector, prop_env=prop_env, temperature_units=temperature_units, offsets=offsets
    )
    builder.run(parsed)
    collector._deferred = builder.deferred
    collector.report()
    return collector
