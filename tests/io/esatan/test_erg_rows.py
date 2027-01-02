"""A flat shell numbered with an increment per direction is read as one shell per row.

Face (i, j) of a side has the number ``nbase + i * ndelta1_1 + j * ndelta1_2``.
A mesh numbers a side with one increment, so the shell is cut into its rows
along direction 1, each with its own first number.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from tests.narrow import found

from pycanha.gmm import GeometryModel
from pycanha.gmm.mesh import ops as mesh_ops

if TYPE_CHECKING:
    from pathlib import Path

    import pycanha_core as pcc

    from pycanha.io.diagnostics import DiagnosticCollector

#: A 2 x 3 grid on a trapezoid of parallel sides 3 and 1.5, 3 high.
TRAPEZOID = (
    "GEOMETRY W;\nW = SHELL_QUADRILATERAL(point1 = [0.0, 0.0, 0.0], point2 = [3.0, 0.0, 0.0], "
    "point3 = [1.5, 3.0, 0.0], point4 = [0.0, 3.0, 0.0], nodes1 = 2, nodes2 = 3, "
    "nbase1 = 100, ndelta1_1 = -1, ndelta1_2 = 10, nbase2 = 500, ndelta2 = 2);\n"
)
SIDE_1 = [100, 99, 110, 109, 120, 119]
SIDE_2 = [500, 502, 504, 506, 508, 510]


def read(tmp_path: Path, body: str) -> tuple[GeometryModel, DiagnosticCollector]:
    path = tmp_path / "model.erg"
    path.write_text(f"BEGIN_MODEL M\n{body}\nEND_MODEL\n", encoding="utf-8")
    model = GeometryModel("M")
    return model, model.io.read_esatan_erg(path, on_diagnostic=lambda _note: None)


def rows(model: GeometryModel, name: str = "W") -> list[pcc.gmm.GeometryItem]:
    count = len(found(model.get_group(name)).children)
    return [found(model.get_item(f"{name}_row{row + 1}")) for row in range(count)]


def numbers(shells: list[pcc.gmm.GeometryItem], side: int) -> list[int]:
    return [
        shell.thermal_mesh.node_of(cell, 0, side)
        for shell in shells
        for cell in range(len(shell.thermal_mesh.dir1_mesh) - 1)
    ]


def test_each_row_has_its_own_first_number(tmp_path: Path) -> None:
    model, diagnostics = read(tmp_path, TRAPEZOID)
    shells = rows(model)
    assert numbers(shells, 1) == SIDE_1
    assert numbers(shells, 2) == SIDE_2
    # The widths at the cuts are 3, 2.5, 2 and 1.5, and each row is 1 high.
    assert [shell.primitive.surface_area() for shell in shells] == pytest.approx([2.75, 2.25, 1.75])
    (note,) = [note for note in diagnostics if note.code == "ERG_PER_DIRECTION_NDELTA"]
    assert note.severity.value == "info"
    assert "3 shells" in note.message


@pytest.mark.parametrize("suffix", ["erg", "stp"])
def test_the_numbers_survive_a_file(tmp_path: Path, suffix: str) -> None:
    model, _ = read(tmp_path, "GEOMETRY Q;\nQ = SHELL_SCS_DISC(rmax = 1.0);\n" + TRAPEZOID)
    target = tmp_path / f"written.{suffix}"
    again = GeometryModel("BACK")
    if suffix == "erg":
        model.io.write_esatan_erg(target, name="M", on_diagnostic=lambda _note: None)
        again.io.read_esatan_erg(target, on_diagnostic=lambda _note: None)
    else:
        model.io.write_steptas(target, on_diagnostic=lambda _note: None)
        again.io.read_steptas(target, on_diagnostic=lambda _note: None)
    assert numbers(rows(again), 1) == SIDE_1
    assert numbers(rows(again), 2) == SIDE_2


@pytest.mark.parametrize(
    ("statements", "name"),
    [
        ("W = TRANSLATE(object_name = W, z_dist = 2.0);", "W"),
        ("GEOMETRY V;\nV = TRANSLATE(object_name = W, z_dist = 2.0);", "V"),
        (
            "W = TRANSLATE(object_name = W, z_dist = 2.0);\n"
            'RENAME(old_name = "W", new_name = "Z");',
            "Z",
        ),
    ],
)
def test_a_moved_copied_or_renamed_shell_is_split_too(
    tmp_path: Path, statements: str, name: str
) -> None:
    model, _ = read(tmp_path, TRAPEZOID + statements)
    assert numbers(rows(model, name), 1) == SIDE_1
    assert all(shell.transform.translation[2] == pytest.approx(2.0) for shell in rows(model, name))


def test_a_split_shell_is_cut_as_one(tmp_path: Path) -> None:
    # The box takes away x < 1: 1 x 3 of the 6.75 of the trapezoid.
    box = (
        "GEOMETRY C;\nC = SHELL_BOX(point1 = [-1.0, -1.0, -1.0], point2 = [1.0, -1.0, -1.0], "
        "point3 = [-1.0, 4.0, -1.0], point4 = [-1.0, -1.0, 1.0], sense = -1);\n"
    )
    model, _ = read(tmp_path, TRAPEZOID + box + "GEOMETRY X;\nX = W - C;")
    cut = found(model.get_cut_group("X"))
    assert float(mesh_ops.compute_areas(cut.mesh).sum()) == pytest.approx(3.75)
    assert numbers(rows(model), 1) == SIDE_1


def test_numbers_given_again_with_one_increment_leave_the_shell_whole(tmp_path: Path) -> None:
    model, diagnostics = read(
        tmp_path, TRAPEZOID + "DEFINE_GEOMETRY_ATTRIBUTES(geometry = W, nbase = 7);"
    )
    mesh = found(model.get_item("W")).thermal_mesh
    assert (mesh.node1_start, mesh.node1_step) == (7, 1)
    assert "ERG_PER_DIRECTION_NDELTA" not in diagnostics.codes()


def test_a_shell_defined_again_without_numbers_is_whole(tmp_path: Path) -> None:
    model, diagnostics = read(
        tmp_path, TRAPEZOID + "W = SHELL_SCS_RECTANGLE(xmax = 1.0, ymax = 1.0, nodes2 = 3);"
    )
    assert found(model.get_item("W")).thermal_mesh.node1_start == -1
    assert "ERG_PER_DIRECTION_NDELTA" not in diagnostics.codes()


def test_a_shell_of_another_shape_is_reported(tmp_path: Path) -> None:
    model, diagnostics = read(
        tmp_path,
        "GEOMETRY W;\nW = SHELL_SCS_CYLINDER(radius = 1.0, hmax = 1.0, nodes1 = 2, nodes2 = 3, "
        "nbase1 = 100, ndelta1_1 = 1, ndelta1_2 = 10);\n",
    )
    mesh = found(model.get_item("W")).thermal_mesh
    assert (mesh.node1_start, mesh.node1_step) == (100, 1)
    (note,) = [note for note in diagnostics if note.code == "ERG_PER_DIRECTION_NDELTA"]
    assert note.severity.value == "warning"
    assert note.line is not None
