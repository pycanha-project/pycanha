"""Tables that formulas call, and tables that follow a parameter such as the time."""

import numpy as np
import pytest

import pycanha as pc


def table(x: list[float], y: list[float]) -> pc.tmm.LookupTable1D:
    return pc.tmm.LookupTable1D(np.array(x), np.array(y))


def test_tables_add_query_remove() -> None:
    parameters = pc.tmm.ThermalMathematicalModel("tables").parameters
    parameters.add_parameter("existing", 1.0)

    parameters.add_table("load", table([0.0, 1.0], [10.0, 20.0]), evaluated_at="time")
    assert parameters.has_table("load")
    assert parameters.table("load").name == "load"

    parameters.add_table("kappa", table([200.0, 300.0], [1.0, 2.0]))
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
    parameters.add_table("schedule", table([0.0, 1.0], [10.0, 20.0]), evaluated_at="time")
    with pytest.raises(ValueError, match="schedule"):
        parameters.add_table("schedule", table([0.0, 1.0], [30.0, 40.0]), evaluated_at="time")

    parameters.add_table("kappa", table([200.0, 300.0], [1.0, 2.0]))
    with pytest.raises(ValueError, match="kappa"):
        parameters.add_table("kappa", table([0.0, 1.0], [1.0, 2.0]), evaluated_at="time")


def test_a_formula_calls_a_table() -> None:
    tmm = pc.tmm.ThermalMathematicalModel("temp")
    tmm.add_node(1)
    tmm.nodes.set_T(1, 350.0)
    tmm.parameters.add_table("kappa", table([200.0, 300.0, 400.0], [2.0, 3.0, 4.0]))
    tmm.formulas.add_formula("QI1", "kappa(T1)")

    tmm.formulas.apply_formulas()

    assert tmm.nodes.get_qi(1) == pytest.approx(3.5)


def test_time_and_table_sync_before_formulas() -> None:
    tmm = pc.tmm.ThermalMathematicalModel("variable-model")
    tmm.add_node(1)
    tmm.nodes.set_qi(1, 0.0)

    tmm.parameters.add_table(
        "load", table([0.0, 5.0, 10.0], [0.0, 50.0, 100.0]), evaluated_at="time"
    )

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
