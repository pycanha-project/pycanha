"""Scene-tree composition sugar (+ / - / &) and model registration/round-trip."""

import operator

import numpy as np
import pytest

import pycanha as pc
from pycanha import gmm
from pycanha.gmm.mesh import ops as mesh_ops


def _rect_item(name: str) -> gmm.GeometryItem:
    return gmm.GeometryItem(name, gmm.Rectangle((0, 0, 0), (1, 0, 0), (0, 1, 0)), gmm.ThermalMesh())


def _cutter(name: str) -> gmm.GeometryItem:
    solid = gmm.Cylinder((0, 0, -1), (0, 0, 1), (0.3, 0, -1), 0.3, 0.0, 2 * np.pi)
    return gmm.GeometryItem(name, solid, gmm.ThermalMesh())


def test_union_builds_flat_group() -> None:
    a, b, c = _rect_item("a"), _rect_item("b"), _rect_item("c")
    group = a + b + c
    assert isinstance(group, gmm.GeometryGroup)
    assert [child.name for child in group.children] == ["a", "b", "c"]


def test_union_does_not_mutate_operands() -> None:
    a, b = _rect_item("a"), _rect_item("b")
    _ = a + b
    # Standalone items have no children of their own.
    assert list(a.children) == []
    assert list(b.children) == []


def test_subtraction_builds_cut_group() -> None:
    cut = _rect_item("panel") - _cutter("hole")
    assert isinstance(cut, gmm.GeometryGroupCutted)
    assert [c.name for c in cut.cutters] == ["hole"]
    assert [t.name for t in cut.targets] == ["panel"]


def test_chained_subtraction_appends_cutters() -> None:
    cut = _rect_item("panel") - _cutter("hole1") - _cutter("hole2")
    assert isinstance(cut, gmm.GeometryGroupCutted)
    assert [c.name for c in cut.cutters] == ["hole1", "hole2"]


def _hole(name: str, radius: float) -> gmm.GeometryItem:
    """A cylinder through the middle of the plate of ``_rect_item``."""
    solid = gmm.Cylinder(
        (0.5, 0.5, -1), (0.5, 0.5, 1), (0.5 + radius, 0.5, -1), radius, 0.0, 2 * np.pi
    )
    return gmm.GeometryItem(name, solid, gmm.ThermalMesh())


def _area(geometry: gmm.Geometry) -> float:
    return float(mesh_ops.compute_areas(geometry.mesh).sum())


def _polygon(radius: float) -> float:
    """Area of the 64-sided section of a cylinder used as a cutter."""
    return 32 * radius**2 * np.sin(2 * np.pi / 64)


def test_ampersand_keeps_what_the_cutter_encloses() -> None:
    kept = _rect_item("panel") & _hole("rim", 0.3)
    assert isinstance(kept, gmm.GeometryGroupCutted)
    assert kept.cut_senses == [gmm.CutSense.KEEP_INSIDE]
    assert _area(kept) == pytest.approx(_polygon(0.3))

    removed = _rect_item("panel") - _hole("rim", 0.3)
    assert removed.cut_senses == [gmm.CutSense.KEEP_OUTSIDE]
    assert _area(kept) + _area(removed) == pytest.approx(1.0)


def test_both_cut_operators_chain_on_one_cut_group() -> None:
    ring = _rect_item("panel") - _hole("hole", 0.1) & _hole("rim", 0.3)
    assert isinstance(ring, gmm.GeometryGroupCutted)
    assert [cutter.name for cutter in ring.cutters] == ["hole", "rim"]
    assert ring.cut_senses == [gmm.CutSense.KEEP_OUTSIDE, gmm.CutSense.KEEP_INSIDE]
    assert _area(ring) == pytest.approx(_polygon(0.3) - _polygon(0.1))


def test_a_group_is_no_cutter() -> None:
    group = _hole("a", 0.1) + _hole("b", 0.2)
    with pytest.raises(TypeError, match="&"):
        operator.and_(_rect_item("panel"), group)


def test_non_closed_solid_cutter_raises() -> None:
    with pytest.raises(ValueError, match="closed"):
        _rect_item("panel") - _rect_item("not_a_solid")


def test_model_registration_roundtrip_keeps_subclass() -> None:
    tm = pc.ThermalModel("scene")
    assert isinstance(tm.gmm, gmm.GeometryModel)

    panel = _rect_item("panel")
    tm.gmm.add(panel)
    assert tm.gmm.contains("panel")

    fetched = tm.gmm.get("panel")
    assert isinstance(fetched, gmm.GeometryItem)
    assert fetched.name == "panel"
    assert [child.name for child in tm.gmm.children] == ["panel"]
