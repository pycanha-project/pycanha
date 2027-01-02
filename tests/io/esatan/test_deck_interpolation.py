"""Interpolation calls of a ``.d`` file, read as calls of the model's tables."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from tests.narrow import found

import pycanha as pc
from pycanha.io.esatan.interpolation import InterpolationError, calls_as_tables
from pycanha.io.esatan_reader import ESATANReader

if TYPE_CHECKING:
    from pathlib import Path

_ORIGIN = pc.parameters.Origin.ESATAN_TMM_READER


def _messages(level: pc.LogLevel) -> list[str]:
    return [r.message for r in pc.log.records(200) if r.level is level]


def _read(tmp_path: Path, body: str) -> pc.ThermalModel:
    deck = tmp_path / "deck.d"
    deck.write_text(f"$MODEL MAIN\n{body}$ENDMODEL MAIN\n", encoding="utf-8")
    model = pc.ThermalModel("deck")
    pc.log.clear_records()
    ESATANReader(model).parse_analysis_file(deck)
    return model


class TestCallsAsTables:
    @pytest.mark.parametrize(
        ("expr", "expected"),
        [
            ("2.0 * k1", "2.0 * k1"),
            ("INTRP1(T1, Cp, 1)", "Cp(T1)"),
            ("3.0 * nodfn1 (T1,Cp,1) * rho", "3.0 * Cp(T1) * rho"),
            ("CNDFN1(T1, T2, k, 1)", "k(((T1) + (T2)) / 2.0)"),
            ("INTRP1((T3 + T4)/2.0, k, 1)/DX", "k((T3 + T4)/2.0)/DX"),
            ("INTRP1(INTRP1(T1, a, 1), b, 1)", "b(a(T1))"),
            ("1.0/(1.0/INTRP1(T1, k, 1) + 1.0/INTRP1(T2, k, 1))", "1.0/(1.0/k(T1) + 1.0/k(T2))"),
        ],
    )
    def test_rewritten(self, expr: str, expected: str) -> None:
        assert calls_as_tables(expr) == expected

    @pytest.mark.parametrize(
        ("expr", "message"),
        [
            ("INTRP1(T1, k, 0)", "INTRP1 of order 0"),
            ("CNDFN1(T1, T2, k, 2)", "CNDFN1 of order 2"),
            ("INTRP1(T1, k)", "INTRP1 takes 3 arguments, not 2"),
            ("CNDFN1(T1, k, 1)", "CNDFN1 takes 4 arguments, not 3"),
            ("INTRP1(T1, k, 1", "unbalanced parentheses"),
        ],
    )
    def test_refused(self, expr: str, message: str) -> None:
        with pytest.raises(InterpolationError, match=message):
            calls_as_tables(expr)


class TestDeckWithTables:
    # k and Cp are given against the temperature in Celsius, the deck's scale.
    _ARRAYS = (
        "$ARRAYS\n$REAL\n  k(2,3) = 0.0, 1.0, 100.0, 2.0, 200.0, 4.0;\n"
        "  Cp(2,2) = 0.0, 1000.0, 100.0, 1100.0;\n"
    )

    def test_values_follow_the_temperatures(self, tmp_path: Path) -> None:
        model = _read(
            tmp_path,
            "$NODES\nD1, T = 25.0, C = 2.0D-03 * NODFN1(T1, Cp, 1);\nD2, T = 50.0;\n"
            "$CONDUCTORS\nGL(1,2) = CNDFN1(T1, T2, k, 1) * 2.0;\n"
            "GR(1,2) = 1.0 / (1.0/INTRP1(T1, k, 1) + 1.0/INTRP1(T2, k, 1));\n" + self._ARRAYS,
        )
        nodes = model.tmm.nodes
        couplings = model.tmm.conductive_couplings
        assert nodes.get_C(1) == pytest.approx(2.0e-3 * 1025.0)
        assert couplings.get_coupling_value(1, 2) == pytest.approx(1.375 * 2.0)
        assert model.tmm.radiative_couplings.get_coupling_value(1, 2) == pytest.approx(
            1.0 / (1.0 / 1.25 + 1.0 / 1.5)
        )
        assert not _messages(pc.LogLevel.ERROR)

        # 150 and 250 Celsius: the mean is the last point, and Cp keeps its end value.
        nodes.set_T(1, 423.15)
        nodes.set_T(2, 523.15)
        model.formulas.apply_formulas()
        assert nodes.get_C(1) == pytest.approx(2.0e-3 * 1100.0)
        assert couplings.get_coupling_value(1, 2) == pytest.approx(4.0 * 2.0)

    def test_two_columns_are_a_table_of_the_model(self, tmp_path: Path) -> None:
        model = _read(tmp_path, self._ARRAYS + "  wide(3,2) = 0.0, 1.0, 5.0, 100.0, 2.0, 6.0;\n")
        parameters = model.parameters
        assert sorted(parameters.table_names()) == ["Cp", "k"]
        table = found(parameters.find_table("k"))
        assert table.origin is _ORIGIN
        # In the scale of the deck, as the array.
        assert table.evaluate(50.0) == pytest.approx(1.5)

    def test_steady_state(self, tmp_path: Path) -> None:
        # 75 W through k(T2) = 1 + T2/100 to a boundary at 0 Celsius: T2 = 50.
        model = _read(
            tmp_path,
            "$NODES\nB1, T = 0.0;\nD2, T = 10.0, QI = 75.0;\n"
            "$CONDUCTORS\nGL(1,2) = INTRP1(T2, k, 1);\n" + self._ARRAYS,
        )
        solver = model.solvers.steady.steady_state
        solver.initialize()
        solver.solve()
        assert model.tmm.nodes.get_T(2) == pytest.approx(323.15, abs=1e-4)

    def test_parallel_with_a_number(self, tmp_path: Path) -> None:
        model = _read(
            tmp_path,
            "$NODES\nD1, T = 25.0;\nD2, T = 75.0;\n$CONDUCTORS\nGL(1,2) = 0.5;\n"
            "GL(1,2) = CNDFN1(T1, T2, k, 1);\nGL(2,1) = 0.25;\nGL(2,1) = 2.0 * INTRP1(T1, k, 1);\n"
            + self._ARRAYS,
        )
        couplings = model.tmm.conductive_couplings
        assert couplings.get_coupling_value(1, 2) == pytest.approx(0.75 + 1.5 + 2.5)

    def test_an_array_that_cannot_be_a_table(self, tmp_path: Path) -> None:
        # The x must increase. Only the conductor that uses it is lost.
        model = _read(
            tmp_path,
            "$NODES\nD1, T = 25.0;\nD2, T = 75.0;\nD3, T = 0.0;\n"
            "$CONDUCTORS\nGL(1,2) = INTRP1(T1, bad, 1);\nGL(2,3) = INTRP1(T1, k, 1);\n"
            + self._ARRAYS
            + "  bad(2,3) = 0.0, 1.0, 0.0, 2.0, 5.0, 3.0;\n",
        )
        assert model.tmm.conductive_couplings.get_coupling_value(2, 3) == pytest.approx(1.25)
        assert any("$ARRAYS 'bad'" in m for m in _messages(pc.LogLevel.WARN))
        assert "1 of 2 expressions" in " ".join(_messages(pc.LogLevel.ERROR))
