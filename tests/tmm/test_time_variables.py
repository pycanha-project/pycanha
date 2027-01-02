"""Tables that formulas call, and tables that follow a parameter such as the time."""

import numpy as np
import pytest

import pycanha as pc


@pytest.mark.parametrize("points", [list, tuple, np.array])
def test_a_table_is_given_by_its_points(points: type) -> None:
    parameters = pc.ThermalModel("points").parameters
    parameters.add_table("kappa", points([200, 300]), points([1.0, 2.0]))
    assert parameters.table("kappa").evaluate(250.0) == pytest.approx(1.5)
    # The end values hold outside the points.
    assert parameters.table("kappa").evaluate(400.0) == pytest.approx(2.0)


def test_how_a_table_goes_between_and_beyond_its_points() -> None:
    parameters = pc.ThermalModel("methods").parameters
    parameters.add_table(
        "beyond", [0.0, 1.0], [0.0, 2.0], extrapolation=pc.tmm.ExtrapolationMethod.LINEAR
    )
    parameters.add_table(
        "between", [0.0, 1.0], [0.0, 2.0], interpolation=pc.tmm.InterpolationMethod.NEAREST_LOWER
    )
    assert parameters.table("beyond").evaluate(3.0) == pytest.approx(6.0)
    assert parameters.table("between").evaluate(0.9) == pytest.approx(0.0)


def test_a_table_is_also_given_as_a_lookup_table() -> None:
    parameters = pc.ThermalModel("lookup").parameters
    lookup = pc.tmm.LookupTable1D(np.array([0.0, 1.0]), np.array([10.0, 20.0]))
    parameters.add_table("first", lookup)
    parameters.add_table("second", lookup, "time")
    parameters.add_table("third", lookup_table=lookup, evaluated_at="time")
    assert parameters.table("first").evaluate(0.5) == pytest.approx(15.0)
    assert parameters.table("first").evaluated_at == ""
    assert parameters.table("second").evaluated_at == "time"
    assert parameters.table("third").evaluated_at == "time"


def test_points_that_make_no_table_raise() -> None:
    parameters = pc.ThermalModel("refused").parameters
    with pytest.raises(ValueError, match="1-D"):
        parameters.add_table("square", [[0.0, 1.0]], [[0.0, 1.0]])
    with pytest.raises(ValueError, match="size mismatch"):
        parameters.add_table("uneven", [0.0, 1.0], [0.0])
    assert not parameters.has_table("square")
    assert not parameters.has_table("uneven")


def test_tables_add_query_remove() -> None:
    parameters = pc.tmm.ThermalMathematicalModel("tables").parameters
    parameters.add_parameter("existing", 1.0)

    parameters.add_table("load", [0.0, 1.0], [10.0, 20.0], evaluated_at="time")
    assert parameters.has_table("load")
    assert parameters.table("load").name == "load"

    parameters.add_table("kappa", [200.0, 300.0], [1.0, 2.0])
    assert parameters.has_table("kappa")

    parameters.remove_table("load")
    parameters.remove_table("kappa")
    assert not parameters.has_table("load")
    assert not parameters.has_table("kappa")


def test_missing_table_raises() -> None:
    parameters = pc.tmm.ThermalMathematicalModel("m").parameters
    with pytest.raises(IndexError):
        parameters.table("missing")
    assert parameters.find_table("missing") is None


def test_duplicate_and_clashing_names_raise() -> None:
    parameters = pc.tmm.ThermalMathematicalModel("dup").parameters
    parameters.add_table("schedule", [0.0, 1.0], [10.0, 20.0], evaluated_at="time")
    with pytest.raises(ValueError, match="schedule"):
        parameters.add_table("schedule", [0.0, 1.0], [30.0, 40.0], evaluated_at="time")

    parameters.add_table("kappa", [200.0, 300.0], [1.0, 2.0])
    with pytest.raises(ValueError, match="kappa"):
        parameters.add_table("kappa", [0.0, 1.0], [1.0, 2.0], evaluated_at="time")


def test_a_formula_calls_a_table() -> None:
    tmm = pc.tmm.ThermalMathematicalModel("temp")
    tmm.add_node(1)
    tmm.nodes.set_T(1, 350.0)
    tmm.parameters.add_table("kappa", [200.0, 300.0, 400.0], [2.0, 3.0, 4.0])
    tmm.formulas.add_formula("QI1", "kappa(T1)")

    tmm.formulas.apply_formulas()

    assert tmm.nodes.get_qi(1) == pytest.approx(3.5)


def test_time_and_table_sync_before_formulas() -> None:
    tmm = pc.tmm.ThermalMathematicalModel("variable-model")
    tmm.add_node(1)
    tmm.nodes.set_qi(1, 0.0)

    tmm.parameters.add_table("load", [0.0, 5.0, 10.0], [0.0, 50.0, 100.0], evaluated_at="time")

    formula = tmm.formulas.create_formula(tmm.entity("QI1"), "load + time")
    tmm.formulas.add_formula(formula)
    tmm.formulas.validate_for_execution()
    tmm.formulas.compile_formulas()
    tmm.formulas.lock_parameters_for_execution()

    tmm.time = 6.0
    tmm.callback_solver_loop()

    assert tmm.parameters.get_parameter("time") == pytest.approx(6.0)
    assert tmm.parameters.get_parameter("load") == pytest.approx(60.0)
    assert tmm.nodes.get_qi(1) == pytest.approx(66.0)

    tmm.formulas.unlock_parameters()
