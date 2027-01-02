"""Reading some parts of a ``.d`` file, files with one block, and strings."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

import pytest

import pycanha as pc
from pycanha.io import ESATANReader
from pycanha.io.esatan.errors import EsatanParseError

if TYPE_CHECKING:
    from pathlib import Path

    from pycanha.io.esatan_reader import DeckPart

_LOCALS = "$REAL\n  RHO = 2700.0;\n"
_CONSTANTS = "$REAL\n  K1 = 2.0;\n"
_ARRAYS = "$REAL\n  k(2,2) = 0.0, 1.0, 100.0, 2.0;\n  wide(3,2) = 0.0, 1.0, 5.0, 9.0, 2.0, 6.0;\n"
_NODES = "D1, T = 20.0, C = RHO * 2.0D-03;\nD2, T = 80.0, C = K1;\nB3, T = 0.0;\nX4, T = 0.0;\n"
_CONDUCTORS = (
    "GL(1,2) = CNDFN1(T1, T2, k, 1);\nGL(2,3) = K1 * 3.0;\n"
    "GR(1,3) = 0.25;\nGR(1,4) = 0.5;\nGL(4,1) = K1;\n"
)
_DECK = (
    f"$MODEL MAIN\n$LOCALS\n{_LOCALS}$NODES\n{_NODES}$CONDUCTORS\n{_CONDUCTORS}"
    f"$CONSTANTS\n{_CONSTANTS}$ARRAYS\n{_ARRAYS}$INITIAL\n      QI1 = 5.0\n$ENDMODEL MAIN\n"
)


def _messages(level: pc.LogLevel) -> list[str]:
    return [r.message for r in pc.log.records(200) if r.level is level]


@pytest.fixture
def model() -> pc.ThermalModel:
    pc.log.clear_records()
    return pc.ThermalModel("model")


def _gl(model: pc.ThermalModel, n1: int, n2: int) -> float:
    return float(model.tmm.conductive_couplings.get_coupling_value(n1, n2))


def _gr(model: pc.ThermalModel, n1: int, n2: int) -> float:
    return float(model.tmm.radiative_couplings.get_coupling_value(n1, n2))


def _assert_whole(model: pc.ThermalModel) -> None:
    nodes = model.tmm.nodes
    assert nodes.num_nodes == 3
    assert nodes.get_T(1) == pytest.approx(293.15)
    assert nodes.get_C(1) == pytest.approx(5.4)
    assert nodes.get_C(2) == pytest.approx(2.0)
    assert _gl(model, 1, 2) == pytest.approx(1.5)
    assert _gl(model, 2, 3) == pytest.approx(6.0)
    assert _gr(model, 1, 3) == pytest.approx(0.25)
    assert not _messages(pc.LogLevel.ERROR)


class TestOnly:
    def test_only_the_nodes(self, model: pc.ThermalModel) -> None:
        ESATANReader(model).parse_analysis_text(_DECK, only="nodes")
        assert model.tmm.nodes.num_nodes == 3
        # Their expressions use the constants, so these come too.
        assert model.tmm.nodes.get_C(2) == pytest.approx(2.0)
        assert _gl(model, 2, 3) == 0.0
        assert _gr(model, 1, 3) == 0.0
        # Nothing is said of what was not asked for.
        assert not _messages(pc.LogLevel.WARN)

    @pytest.mark.parametrize(("only", "gl", "gr"), [("GL", 6.0, 0.0), ("GR", 0.0, 0.25)])
    def test_only_one_kind_of_conductor(
        self, model: pc.ThermalModel, only: DeckPart, gl: float, gr: float
    ) -> None:
        for number in (1, 2, 3):
            model.tmm.add_node(number)
        ESATANReader(model).parse_analysis_text(_DECK, only=only)
        assert _gl(model, 2, 3) == pytest.approx(gl)
        assert _gr(model, 1, 3) == pytest.approx(gr)
        assert not _messages(pc.LogLevel.ERROR)

    def test_the_inactive_nodes_are_known_without_the_nodes(self, model: pc.ThermalModel) -> None:
        for number in (1, 2, 3):
            model.tmm.add_node(number)
        ESATANReader(model).parse_analysis_text(_DECK, only=("GL", "GR"))
        assert model.tmm.nodes.num_nodes == 3
        assert _messages(pc.LogLevel.WARN) == [
            "$CONDUCTORS: 2 conductor(s) that reach an inactive node left out of the model"
        ]

    def test_constants_and_arrays(self, model: pc.ThermalModel) -> None:
        reader = ESATANReader(model)
        reader.parse_analysis_text(_DECK, only="arrays")
        assert model.parameters.table_names() == ["k"]
        assert not model.parameters.contains("K1")
        reader.parse_analysis_text(_DECK, only="constants")
        assert model.parameters.contains("K1")
        assert model.tmm.nodes.num_nodes == 0

    def test_a_deck_in_two_parts_is_the_whole_deck(
        self, model: pc.ThermalModel, tmp_path: Path
    ) -> None:
        deck = tmp_path / "deck.d"
        deck.write_text(_DECK, encoding="utf-8")
        reader = ESATANReader(model)
        reader.parse_analysis_file(deck, only="nodes")
        reader.parse_analysis_file(deck, only=["GL", "GR"])
        _assert_whole(model)
        # Not even about the constants, which were read twice.
        assert not [m for m in _messages(pc.LogLevel.WARN) if "inactive" not in m]

    def test_reading_a_deck_again_does_not_add_its_conductors(self, model: pc.ThermalModel) -> None:
        reader = ESATANReader(model)
        reader.parse_analysis_text(_DECK)
        reader.parse_analysis_text(_DECK, only=("GL", "GR"))
        _assert_whole(model)

    @pytest.mark.parametrize("only", ["conductors", "gl", ("nodes", "GX"), ()])
    def test_unknown_part(self, model: pc.ThermalModel, only: object) -> None:
        with pytest.raises(ValueError, match="only must name some of 'constants', 'arrays'"):
            ESATANReader(model).parse_analysis_text(_DECK, only=cast("DeckPart", only))


class TestOneBlock:
    def test_files(self, model: pc.ThermalModel, tmp_path: Path) -> None:
        for name, text in {
            "locals": _LOCALS,
            "constants": _CONSTANTS,
            "arrays": _ARRAYS,
            "nodes": _NODES,
            # The keyword of the block is optional, and a file may include others.
            "conductors": '$CONDUCTORS\n$INCLUDE "more.data"\n',
            "more": _CONDUCTORS,
        }.items():
            (tmp_path / f"{name}.data").write_text(text, encoding="utf-8")
        reader = ESATANReader(model)
        assert reader.parse_locals_file(tmp_path / "locals.data") == {"RHO": "2700.0"}
        reader.parse_constants_file(tmp_path / "constants.data")
        reader.parse_arrays_file(tmp_path / "arrays.data")
        reader.parse_nodes_file(tmp_path / "nodes.data")
        reader.parse_conductors_file(tmp_path / "conductors.data")
        _assert_whole(model)

    def test_one_kind_of_conductor_of_a_file(self, model: pc.ThermalModel, tmp_path: Path) -> None:
        path = tmp_path / "conductors.data"
        path.write_text("GL(1,2) = 1.0;\nGR(1,2) = 0.5D+00;\n", encoding="utf-8")
        for number in (1, 2):
            model.tmm.add_node(number)
        ESATANReader(model).parse_conductors_file(path, conductor_type="GR")
        assert _gl(model, 1, 2) == 0.0
        assert _gr(model, 1, 2) == pytest.approx(0.5)

    def test_strings(self, model: pc.ThermalModel) -> None:
        reader = ESATANReader(model)
        reader.parse_locals(_LOCALS)
        # A string with several blocks gives the one that is asked for.
        reader.parse_constants(_DECK)
        reader.parse_arrays("$ARRAYS\n" + _ARRAYS)
        reader.parse_nodes("$NODES\n" + _NODES)
        reader.parse_conductors(_CONDUCTORS)
        _assert_whole(model)

    def test_a_string_without_the_block(self, model: pc.ThermalModel) -> None:
        with pytest.raises(EsatanParseError, match=r"no \$CONDUCTORS block, but \$NODES"):
            ESATANReader(model).parse_conductors("$NODES\n" + _NODES)

    def test_the_formulas_are_attached(self, model: pc.ThermalModel) -> None:
        reader = ESATANReader(model)
        reader.parse_constants("$REAL\n  k = 0.5;\n")
        reader.parse_nodes("D1, T = 1.0;\nD2, T = 2.0;\n")
        reader.parse_conductors("GL(1,2) = k * 2;", conductor_type="GL")
        assert _gl(model, 1, 2) == pytest.approx(1.0)
        model.parameters.set_parameter("k", 3.0)
        model.formulas.apply_formulas()
        assert _gl(model, 1, 2) == pytest.approx(6.0)

    @pytest.mark.parametrize("call", ["parse_conductors", "parse_analysis_text"])
    def test_an_include_needs_a_file(self, model: pc.ThermalModel, call: str) -> None:
        with pytest.raises(EsatanParseError, match="read the file that has it"):
            getattr(ESATANReader(model), call)('$CONDUCTORS\n$INCLUDE "other.data"\n')

    @pytest.mark.parametrize(
        ("units", "expected"), [("auto", 283.15), ("C", 283.15), ("K", 10.0), (100.0, 110.0)]
    )
    def test_temperature_units_of_the_reader(
        self, model: pc.ThermalModel, units: object, expected: float
    ) -> None:
        # What a file with only nodes does not say.
        reader = ESATANReader(model, temperature_units=cast("float", units))
        reader.parse_nodes("D1, T = 10.0;\nD2, T = 0.0, C = 0.1 * T1;\n")
        assert model.tmm.nodes.get_T(1) == pytest.approx(expected)
        assert model.tmm.nodes.get_C(2) == pytest.approx(1.0)

    def test_temperature_units_of_the_reader_in_a_deck(self, model: pc.ThermalModel) -> None:
        reader = ESATANReader(model, temperature_units="K")
        reader.parse_analysis_text(_DECK)
        assert model.tmm.nodes.get_T(1) == pytest.approx(20.0)


class TestRepeatedBlocks:
    def test_every_block_is_read(self, model: pc.ThermalModel) -> None:
        # Each one from its own start: A2 is a real constant, not a character one.
        reader = ESATANReader(model)
        reader.parse_analysis_text(
            "$CONSTANTS\n$CHARACTER\n  CASE = 'HOT';\n$CONSTANTS\n  A2 = 4.0;\n"
            "$NODES\nD1, T = 0.0, C = A2 * p(5.0) + INTRP1(5.0, q, 1);\n"
            "$ARRAYS\n  p(2,2) = 0.0, 0.0, 10.0, 1.0;\n$ARRAYS\n  q(2,2) = 0.0, 2.0, 10.0, 4.0;\n"
        )
        assert model.parameters.get_parameter("CASE") == "HOT"
        assert model.tmm.nodes.get_C(1) == pytest.approx(4.0 * 0.5 + 3.0)


class TestArraysInTheModel:
    def test_one_place_for_each_array(self, model: pc.ThermalModel) -> None:
        reader = ESATANReader(model)
        reader.parse_arrays(_ARRAYS)
        assert model.parameters.table_names() == ["k"]
        tables = model.tmm.thermal_data.tables
        assert tables.has_table("wide")
        assert not tables.has_table("k")
        assert set(reader.arrays) == {"k", "wide"}
