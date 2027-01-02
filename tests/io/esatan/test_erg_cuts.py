"""Cuts in both senses, checked against areas in closed form.

A cutter takes away what it encloses (``sense = -1``) or everything else
(``sense = 1``, which is also what a shell without ``sense`` does).  The two
parts of one plate add up to the plate, and each is a shape whose area is
written out here.
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING

import pytest

from pycanha.gmm import GeometryModel
from pycanha.gmm.mesh import ops as mesh_ops

if TYPE_CHECKING:
    from pathlib import Path

    from pycanha.io.diagnostics import DiagnosticCollector

#: A 1 x 1 plate in z = 0, centred on the origin.
PLATE = (
    "GEOMETRY P;\nP = SHELL_SCS_RECTANGLE(xmin = -0.5, xmax = 0.5, ymin = -0.5, ymax = 0.5, "
    "nodes1 = 4, nodes2 = 4);\n"
)


def cylinder(name: str, radius: float, sense: str = "") -> str:
    return (
        f"GEOMETRY {name};\n{name} = SHELL_SCS_CYLINDER(radius = {radius}, hmin = -1.0, "
        f"hmax = 1.0{sense});\n"
    )


def circle(radius: float) -> float:
    """What a round cutter encloses: a polygon of 64 sides inscribed in its circle."""
    return 32 * math.sin(math.tau / 64) * radius**2


BOX = (
    "GEOMETRY C;\nC = SHELL_BOX(point1 = [-0.1, -0.2, -1.0], point2 = [0.3, -0.2, -1.0], "
    "point3 = [-0.1, 0.1, -1.0], point4 = [-0.1, -0.2, 1.0]{sense});\n"
)
#: A right triangle of legs 0.4 and 0.3, its corners listed either way round.
PRISM = (
    "GEOMETRY C;\nC = SHELL_TRIANGULAR_PRISM(point1 = [-0.2, -0.2, -1.0], "
    "point2 = {second}, point3 = {third}, point4 = [-0.2, -0.2, 1.0]{{sense}});\n"
)
ANTICLOCKWISE = PRISM.format(second="[0.2, -0.2, -1.0]", third="[-0.2, 0.1, -1.0]")
CLOCKWISE = PRISM.format(second="[-0.2, 0.1, -1.0]", third="[0.2, -0.2, -1.0]")


def read(tmp_path: Path, body: str) -> tuple[GeometryModel, DiagnosticCollector]:
    path = tmp_path / "model.erg"
    path.write_text(f"BEGIN_MODEL M\n{body}\nEND_MODEL\n", encoding="utf-8")
    model = GeometryModel("M")
    return model, model.io.read_esatan_erg(path, on_diagnostic=lambda _note: None)


def area(model: GeometryModel) -> float:
    return float(mesh_ops.compute_areas(model.mesh).sum())


@pytest.mark.parametrize(
    ("cutter", "enclosed"),
    [
        pytest.param(cylinder("C", 0.2, "{sense}"), circle(0.2), id="cylinder"),
        pytest.param(BOX, 0.4 * 0.3, id="box"),
        pytest.param(ANTICLOCKWISE, 0.5 * 0.4 * 0.3, id="prism"),
        pytest.param(CLOCKWISE, 0.5 * 0.4 * 0.3, id="prism, clockwise base"),
    ],
)
def test_the_two_senses_leave_the_two_parts_of_the_plate(
    tmp_path: Path, cutter: str, enclosed: float
) -> None:
    for sense, left in (
        (", sense = -1", 1.0 - enclosed),
        (", sense = 1", enclosed),
        ("", enclosed),
    ):
        body = PLATE + cutter.format(sense=sense) + "GEOMETRY X;\nX = P - C;"
        model, diagnostics = read(tmp_path, body)
        assert area(model) == pytest.approx(left, rel=1e-5), sense
        assert diagnostics.codes() <= {"ERG_BOX_CUTTER", "ERG_PRISM_CUTTER"}


KEEP_AND_HOLE = PLATE + cylinder("C", 0.3) + cylinder("D", 0.1, ", sense = -1")


@pytest.mark.parametrize(
    "structure",
    [
        pytest.param("GEOMETRY X;\nX = P - C - D;", id="one cut"),
        pytest.param("GEOMETRY X;\nX = P - D - C;", id="other order"),
        pytest.param("GEOMETRY Y;\nY = P - C;\nGEOMETRY X;\nX = Y - D;", id="nested"),
    ],
)
def test_cutters_of_both_senses_leave_a_ring(tmp_path: Path, structure: str) -> None:
    model, _ = read(tmp_path, KEEP_AND_HOLE + structure)
    assert area(model) == pytest.approx(circle(0.3) - circle(0.1), rel=1e-5)


RING = KEEP_AND_HOLE + "GEOMETRY X;\nX = P - C - D;\n"


@pytest.mark.parametrize(
    ("statement", "left"),
    [
        pytest.param(
            'RENAME(old_name = "X", new_name = "Z");', circle(0.3) - circle(0.1), id="renamed"
        ),
        pytest.param(
            "GEOMETRY Y;\nY = TRANSLATE(object_name = X, x_dist = 5.0);\nM = X + Y;",
            2 * (circle(0.3) - circle(0.1)),
            id="copied",
        ),
        pytest.param(
            "P = SHELL_SCS_RECTANGLE(xmax = 0.5, ymin = -0.5, ymax = 0.5);",
            (circle(0.3) - circle(0.1)) / 2,
            id="target defined again",
        ),
        pytest.param(
            cylinder("C", 0.4).split("\n", 1)[1], circle(0.4) - circle(0.1), id="cutter again"
        ),
        pytest.param(
            cylinder("D", 0.2).split("\n", 1)[1], circle(0.2), id="cutter again, other sense"
        ),
        pytest.param("D.sense = 1;", circle(0.1), id="sense of a cutter in use"),
        pytest.param("DELETE_GEOMETRY(geometry = D);", circle(0.3), id="cutter deleted"),
    ],
)
def test_a_cut_built_again_keeps_the_sense_of_its_cutters(
    tmp_path: Path, statement: str, left: float
) -> None:
    model, _ = read(tmp_path, RING + statement)
    assert area(model) == pytest.approx(left, rel=1e-5)


@pytest.mark.parametrize(
    "statement", ["C.sense = -1;", "DEFINE_GEOMETRY_ATTRIBUTES(geometry = C, sense = -1);"]
)
def test_a_sense_given_after_the_definition_counts(tmp_path: Path, statement: str) -> None:
    body = PLATE + cylinder("C", 0.2) + statement + "\nGEOMETRY X;\nX = P - C;"
    model, _ = read(tmp_path, body)
    assert area(model) == pytest.approx(1.0 - circle(0.2), rel=1e-5)
