"""Shells with both sides ``Inactive``, which do not exist for the format.

Every plate here is 1 x 1, so an area counts the plates that were kept.
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING

import pytest

from pycanha.gmm import GeometryGroupCutted, GeometryModel
from pycanha.gmm.mesh import ops as mesh_ops

if TYPE_CHECKING:
    from pathlib import Path

    from pycanha.io.diagnostics import DiagnosticCollector

OFF = ', side1 = "Inactive", side2 = "Inactive"'

#: The hole of a cylinder of radius 0.2, a polygon of 64 sides.
HOLE = 32 * math.sin(math.tau / 64) * 0.2**2


def plate(name: str, x: float = 0.0, extra: str = "") -> str:
    return (
        f"GEOMETRY {name};\n{name} = SHELL_SCS_RECTANGLE(xmin = {x - 0.5}, xmax = {x + 0.5}, "
        f"ymin = -0.5, ymax = 0.5, nbase1 = 100, nbase2 = 100{extra});\n"
    )


def cutter(name: str = "C", extra: str = "") -> str:
    return (
        f"GEOMETRY {name};\n{name} = SHELL_SCS_CYLINDER(radius = 0.2, hmin = -1.0, hmax = 1.0, "
        f"nbase1 = 200, nbase2 = 200, sense = -1{extra});\n"
    )


def read(tmp_path: Path, body: str) -> tuple[GeometryModel, DiagnosticCollector]:
    path = tmp_path / "model.erg"
    path.write_text(f"BEGIN_MODEL M\n{body}\nEND_MODEL\n", encoding="utf-8")
    model = GeometryModel("M")
    return model, model.io.read_esatan_erg(path, on_diagnostic=lambda _note: None)


def area(model: GeometryModel) -> float:
    return float(mesh_ops.compute_areas(model.mesh).sum())


@pytest.mark.parametrize(
    ("body", "left"),
    [
        pytest.param("M = P + Q;", 1.0, id="in a group"),
        pytest.param(cutter() + "GEOMETRY X;\nX = P + Q - C;", 1.0, id="one of two targets"),
        pytest.param(cutter() + "GEOMETRY X;\nX = P - C;\nM = X + Q;", 1.0, id="only target"),
        pytest.param(
            cutter() + cutter("D") + "GEOMETRY X;\nX = P - C;\nGEOMETRY Y;\nY = X - D;\nM = Y + Q;",
            1.0,
            id="only target of a nested cut",
        ),
    ],
)
def test_a_shell_with_both_sides_inactive_is_left_out(
    tmp_path: Path, body: str, left: float
) -> None:
    model, diagnostics = read(tmp_path, plate("P", extra=OFF) + plate("Q", 3.0) + body)
    assert area(model) == pytest.approx(left)
    assert model.get_item("P") is None
    # A cut with nothing left to cut goes with its target.
    cuts = [node for node in model.children_recursive() if isinstance(node, GeometryGroupCutted)]
    assert all(cut.targets for cut in cuts)
    (note,) = [note for note in diagnostics if note.code == "ERG_INACTIVE_LEFT_OUT"]
    assert note.severity.value == "info"
    assert note.message.startswith("1 shell(s)")
    assert note.message.endswith(": P")


@pytest.mark.parametrize(
    ("body", "left"),
    [
        # Activity is what the whole file leaves, not what the definition says.
        pytest.param(plate("P", extra=OFF) + 'P.side1 = "Active";', 1.0, id="activated later"),
        # One that conducts on both sides blocks rays, so it is there.
        pytest.param(
            plate("P", extra=', side1 = "Conductive", side2 = "Conductive"'), 1.0, id="conductive"
        ),
        pytest.param(plate("P", extra=', side1 = "Inactive"'), 1.0, id="one side"),
        # Without the tool the hole would close.
        pytest.param(
            plate("P") + cutter(extra=OFF) + "GEOMETRY X;\nX = P - C;", 1.0 - HOLE, id="a cutter"
        ),
    ],
)
def test_a_shell_that_still_does_something_is_kept(tmp_path: Path, body: str, left: float) -> None:
    model, diagnostics = read(tmp_path, body)
    assert area(model) == pytest.approx(left, rel=1e-5)
    assert "ERG_INACTIVE_LEFT_OUT" not in diagnostics.codes()


def test_a_shell_left_out_shares_no_node_number(tmp_path: Path) -> None:
    named = ', model1 = "{0}", model2 = "{0}"'
    _, diagnostics = read(
        tmp_path,
        plate("P", extra=OFF + named.format("A")) + plate("Q", 3.0, named.format("B")),
    )
    assert "ERG_SUBMODEL_NODE_CLASH" not in diagnostics.codes()
