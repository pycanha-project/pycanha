"""Tests for the per-block parsers exposed by ESATANReader.

These tests construct a bare :class:`pycanha.tmm.ThermalMathematicalModel`
and pass it to ``ESATANReader``.  ``ESATANReader`` accepts both
``ThermalModel`` (preferred) and ``ThermalMathematicalModel`` (legacy) so we
can exercise the parsers without depending on pycanha's wrappers.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

import pytest
from tests.narrow import found

import pycanha as pc
from pycanha.io.esatan.errors import EsatanParseError
from pycanha.io.esatan_reader import ESATANReader, _split_top_level

if TYPE_CHECKING:
    from pathlib import Path

    from pycanha.io.esatan_reader import TemperatureUnits


def _messages(level: pc.LogLevel) -> list[str]:
    return [r.message for r in pc.log.records(200) if r.level is level]


@pytest.fixture
def reader() -> ESATANReader:
    tmm = pc.tmm.ThermalMathematicalModel("test")
    return ESATANReader(tmm)


# ---------------------------------------------------------------- $LOCALS


class TestParseLocals:
    def test_real_section(self, reader: ESATANReader) -> None:
        text = "$REAL\n  k = 0.5;  density = 1800.0;\n"
        out = reader.parse_locals(text)
        assert out == {"k": "0.5", "density": "1800.0"}
        assert reader._locals == out

    def test_locals_property_exposes_parsed_dict(self, reader: ESATANReader) -> None:
        reader.parse_locals("$REAL\n  k = 0.5;\n")
        assert reader.locals == {"k": "0.5"}
        # Property returns a copy: mutating it does not corrupt the reader.
        reader.locals["k"] = "999"
        assert reader.locals == {"k": "0.5"}

    def test_multiple_type_sections(self, reader: ESATANReader) -> None:
        text = "$INTEGER\n  N = 32;\n$REAL\n  Cp = 2900.0;\n$CHARACTER\n  CMOD = 'PANEL:1';\n"
        out = reader.parse_locals(text)
        assert out["N"] == "32"
        assert out["Cp"] == "2900.0"
        # $CHARACTER is parsed but type-agnostic for substitution.
        assert "CMOD" in out

    def test_expressions_are_computed(self, reader: ESATANReader) -> None:
        out = reader.parse_locals(
            "$REAL\n  L = 1.0 + 2.0;\n  L2 = 2.0 * L;\n  NEG = -L;\n"
            "$INTEGER\n  I1 = 16;  I2 = 19;  MEAN = (I1 + I2) / 2;\n  REAL * X = 2.0D+02;\n"
        )
        assert out == {
            "L": "3.0",
            "L2": "6.0",
            "NEG": "-3.0",
            "I1": "16",
            "I2": "19",
            "MEAN": "17",
            "X": "2.0e+02",
        }

    def test_a_reference_takes_the_value(self, reader: ESATANReader) -> None:
        reader.parse_locals("L = 1.0 + 2.0; NEG = -3.0; N = 1 + 1; PANEL = 5.0;")
        reader.parse_nodes(
            "D1 = 'L PANEL', T = NEG, C = 2.0*L;\nD2, T = 10.0;\n"
            "D3, T = 1.0, C = NEG**2, A = 5.0 - NEG;\n"
        )
        reader.parse_conductors("GL(1,N) = 4.0/L;\nGL(N,3) = L;\n")
        nodes = reader._tmm.nodes
        assert nodes.get_C(1) == pytest.approx(6.0)
        assert nodes.get_T(1) == pytest.approx(270.15)
        assert nodes.get_C(3) == pytest.approx(9.0)
        assert nodes.get_a(3) == pytest.approx(8.0)
        couplings = reader._tmm.conductive_couplings
        assert couplings.get_coupling_value(1, 2) == pytest.approx(4.0 / 3.0)
        assert couplings.get_coupling_value(2, 3) == pytest.approx(3.0)

    def test_expression_given_by_the_caller(self, reader: ESATANReader) -> None:
        reader.parse_nodes("D1, T = 0.0, C = 2.0*L;", subs={"L": "1.0 + 2.0"})
        assert reader._tmm.nodes.get_C(1) == pytest.approx(6.0)


# -------------------------------------------------------------- $CONSTANTS


class TestParseConstants:
    def test_simple_real(self, reader: ESATANReader) -> None:
        reader.parse_constants("$REAL\n  k = 0.5;\n  q = 25.0;\n")
        params = reader._tmm.parameters
        assert params.contains("k")
        assert params.get_parameter("k") == pytest.approx(0.5)
        assert params.get_parameter("q") == pytest.approx(25.0)

    def test_with_locals_substitution(self, reader: ESATANReader) -> None:
        reader.parse_locals("$REAL\n  base = 0.5;\n")
        reader.parse_constants("$REAL\n  k = base;\n")
        assert reader._tmm.parameters.get_parameter("k") == pytest.approx(0.5)

    def test_arithmetic_with_existing_parameter(self, reader: ESATANReader) -> None:
        reader.parse_constants("$REAL\n  k = 2.0;\n  k_doubled = k * 2;\n")
        assert reader._tmm.parameters.get_parameter("k_doubled") == pytest.approx(4.0)

    def test_unknown_symbol_skipped(
        self, reader: ESATANReader, caplog: pytest.LogCaptureFixture
    ) -> None:
        reader.parse_constants("$REAL\n  bad = unknown_symbol;\n  good = 1.0;\n")
        params = reader._tmm.parameters
        assert not params.contains("bad")
        assert params.contains("good")

    def test_character_section(self, reader: ESATANReader) -> None:
        reader.parse_constants(
            "$CHARACTER\n  SET_CASE = 'HOT';\n  NOTE = 'A;B';\n  QUOTE = 'IT''S';\n"
            "$REAL\n  k = 2.0;\n"
        )
        params = reader._tmm.parameters
        assert params.get_parameter("SET_CASE") == "HOT"
        assert params.get_parameter("NOTE") == "A;B"
        assert params.get_parameter("QUOTE") == "IT'S"
        # A character constant does not enter the arithmetic of the others.
        reader.parse_constants("$REAL\n  k2 = k * 2;\n")
        assert params.get_parameter("k2") == pytest.approx(4.0)

    def test_own_type_overrides_section(self, reader: ESATANReader) -> None:
        # ESATAN User Manual, $CONSTANTS example.
        reader.parse_constants(
            "INTEGER*ILNRST= 99;REAL*QWERTY= 15.62;\n"
            "REAL*AB23= 4.56E03;CHARACTER*ZPROCESS= 'HELLO';\n"
        )
        params = reader._tmm.parameters
        assert params.get_parameter("ILNRST") == 99
        assert isinstance(params.get_parameter("ILNRST"), int)
        assert params.get_parameter("QWERTY") == pytest.approx(15.62)
        assert params.get_parameter("AB23") == pytest.approx(4.56e03)
        assert params.get_parameter("ZPROCESS") == "HELLO"

    def test_character_constant_must_be_a_literal(self, reader: ESATANReader) -> None:
        reader.parse_constants("$CHARACTER\n  BAD = OTHER;\n")
        assert not reader._tmm.parameters.contains("BAD")

    def test_expression_over_several_lines(self, reader: ESATANReader) -> None:
        reader.parse_constants("$REAL\n  K1 = 2.0\n    * 3.0;\n")
        reader.parse_nodes("D1, T = 1.0, C = K1\n   * 2.0;\n")
        assert reader._tmm.parameters.get_parameter("K1") == pytest.approx(6.0)
        assert reader._tmm.nodes.get_C(1) == pytest.approx(12.0)


# ----------------------------------------------------------------- $ARRAYS


class TestParseArrays:
    def test_2d_array(self, reader: ESATANReader) -> None:
        reader.parse_arrays("$REAL\nCp(2,2) = 0.0, 1000.0,\n           100.0, 1100.0;\n")
        assert "Cp" in reader._arrays
        table = reader._arrays["Cp"]
        assert table.shape == (2, 2)
        assert table[0, 1] == pytest.approx(1000.0)
        assert table[1, 0] == pytest.approx(100.0)

    def test_d_notation_in_values(self, reader: ESATANReader) -> None:
        reader.parse_arrays("$REAL\nk(2,2) = 0.D0, 1.0D0, 100.0D0, 2.0D0;\n")
        table = reader._arrays["k"]
        assert table[1, 1] == pytest.approx(2.0)

    def test_shorthand_repeat(self, reader: ESATANReader) -> None:
        # m@value shorthand: 2@5.0 expands to two repetitions, so the row
        # ``5.0, 1.0`` plus ``2@7.0`` yields ``5.0, 1.0, 7.0, 7.0``.
        reader.parse_arrays("$REAL\nshort(2,2) = 5.0, 1.0,\n              2@7.0;\n")
        table = reader._arrays["short"]
        assert table.shape == (2, 2)
        assert table[1, 0] == pytest.approx(7.0)
        assert table[1, 1] == pytest.approx(7.0)


# ----------------------------------------------------------------- $NODES


class TestParseNodes:
    def test_diffusive_with_attrs(self, reader: ESATANReader) -> None:
        # The deck's temperatures are in Celsius by default; the model's in kelvin.
        reader.parse_nodes("D1 = 'a', T = 300.0, C = 100.0;\n")
        node = reader._tmm.nodes.get_node_from_node_num(1)
        assert pytest.approx(573.15) == node.T
        assert pytest.approx(100.0) == node.C
        assert node.type == pc.NodeType.DIFFUSIVE

    def test_boundary(self, reader: ESATANReader) -> None:
        reader.parse_nodes("B5 = 'bnd', T = 250.0;\n")
        node = reader._tmm.nodes.get_node_from_node_num(5)
        assert node.type == pc.NodeType.BOUNDARY

    def test_inactive_left_out(self, reader: ESATANReader) -> None:
        pc.log.clear_records()
        reader.parse_nodes("X9 = 'inactive', T = 0.0, C = K1 * 2.0;\nD1, T = 1.0;\nD2, T = 2.0;\n")
        reader.parse_conductors(
            "GL(1,9) = 1.0;\nGL(9,2) = K1;\nGR(9,1) = 0.5;\nGL(1,2) = 3.0;\nGR(1,2) = 0.25;\n"
        )
        tmm = reader._tmm
        assert tmm.nodes.num_nodes == 2
        assert tmm.conductive_couplings.get_coupling_value(1, 2) == 3.0
        assert tmm.radiative_couplings.get_coupling_value(1, 2) == 0.25
        # One record for all the conductors, and nothing about K1, which only they read.
        assert [m for m in _messages(pc.LogLevel.WARN) if "inactive" in m] == [
            "$CONDUCTORS: 3 conductor(s) that reach an inactive node left out of the model"
        ]
        assert not _messages(pc.LogLevel.ERROR)

    def test_an_expression_reads_an_inactive_node(self, reader: ESATANReader) -> None:
        pc.log.clear_records()
        # Its numbers are fixed data; 20.0 is in the scale of the deck.
        reader.parse_nodes(
            "X9, T = 20.0, QI = 1.5, C = K1;\nD1, T = 1.0, QI = QI9 * 2.0, C = 0.1 * T9;\n"
            "D2, T = 1.0, C = C9, QI = 1.0 + QR9;\n"
        )
        nodes = reader._tmm.nodes
        assert nodes.get_qi(1) == pytest.approx(3.0)
        assert nodes.get_C(1) == pytest.approx(2.0)
        # Not given in the deck, so zero.
        assert nodes.get_qi(2) == pytest.approx(1.0)
        # Given by an expression, which nothing evaluates.
        assert "1 of 4 expressions" in " ".join(_messages(pc.LogLevel.ERROR))

    def test_undefined_value(self, reader: ESATANReader) -> None:
        pc.log.clear_records()
        reader.parse_nodes("D1, T = 5.0, ALP = U, EPS = U, C = U;\n")
        nodes = reader._tmm.nodes
        attribute = pc.tmm.NodeAttribute
        for undefined in (attribute.APH, attribute.EPS, attribute.C):
            assert nodes.source(1, undefined) is pc.parameters.Origin.NONE
        assert not _messages(pc.LogLevel.WARN)
        assert not _messages(pc.LogLevel.ERROR)

    @pytest.mark.parametrize("definition", ["D1, C = 1.0;", "D1, T = U, C = 1.0;", "D1, , 1.0;"])
    def test_without_a_temperature(self, reader: ESATANReader, definition: str) -> None:
        # Zero in the scale of the deck, Celsius here.
        pc.log.clear_records()
        reader.parse_nodes(f"{definition}\nB2, T = 4.0;\n")
        assert reader._tmm.nodes.get_T(1) == pytest.approx(273.15)
        assert (
            "$NODES: 1 node(s) without a temperature, taken as 0 in the deck's scale (273.15 K): 1"
            in _messages(pc.LogLevel.WARN)
        )

    def test_a_capacity_at_the_start_of_a_line(self, reader: ESATANReader) -> None:
        reader.parse_nodes("D1, T = 1.0,\nC = 7.0;\nD2, T = 2.0, C = 3.0\n* 2.0;\nC a comment\n")
        nodes = reader._tmm.nodes
        assert nodes.num_nodes == 2
        assert nodes.get_C(1) == pytest.approx(7.0)
        assert nodes.get_C(2) == pytest.approx(6.0)

    def test_d_notation_attribute(self, reader: ESATANReader) -> None:
        reader.parse_nodes("D2 = 'b', T = 0.D+00, C = 9.76D-06;\n")
        node = reader._tmm.nodes.get_node_from_node_num(2)
        assert pytest.approx(273.15) == node.T
        assert pytest.approx(9.76e-06) == node.C

    def test_with_locals(self, reader: ESATANReader) -> None:
        reader.parse_locals("$REAL\n  Cp = 2900.0;  Dens = 1400.0;\n")
        reader.parse_nodes("D3 = 'c', T = 25.0, C = 1.0e-7 * Cp * Dens;\n")
        node = reader._tmm.nodes.get_node_from_node_num(3)
        assert pytest.approx(1.0e-7 * 2900.0 * 1400.0) == node.C

    def test_colon_in_label(self, reader: ESATANReader) -> None:
        # A label may name a shell as '<model>:<shell>'.
        reader.parse_nodes("D7 = 'MODEL:SHELL', T = 0.0, C = 1.0;\n")
        node = reader._tmm.nodes.get_node_from_node_num(7)
        assert pytest.approx(1.0) == node.C

    @pytest.mark.parametrize("label", ["PANEL;A", "PANEL(A", "PANEL)A", "PANEL,A", "O''NEIL"])
    def test_separator_or_paren_in_label(self, reader: ESATANReader, label: str) -> None:
        # Neither the node nor the next one may be lost, and the label must
        # not take a position: 1.0 is T and 2.0 is C.
        reader.parse_nodes(f"D7 = '{label}', 1.0, 2.0;\nD8 = 'next', T = 3.0, C = 4.0;\n")
        nodes = reader._tmm.nodes
        assert nodes.num_nodes == 2
        assert pytest.approx(2.0) == nodes.get_node_from_node_num(7).C
        assert pytest.approx(4.0) == nodes.get_node_from_node_num(8).C

    def test_split_ignores_double_quoted_strings(self) -> None:
        text = "D7 = \"a;(b\", T = 1.0; D8 = 'c', T = 2.0;"
        assert _split_top_level(text, ";") == ['D7 = "a;(b", T = 1.0', "D8 = 'c', T = 2.0"]

    def test_an_unclosed_string_keeps_the_nodes_before(self, reader: ESATANReader) -> None:
        reader.parse_nodes("D1 = 'a;b', T = 1.0;\nD2, T = 2.0;\nD3 = 'c, T = 3.0;\nD4, T = 4.0;\n")
        assert reader._tmm.nodes.is_node(1)
        assert reader._tmm.nodes.is_node(2)

    def test_supernode_reference_skipped(self, reader: ESATANReader) -> None:
        reader.parse_nodes("D8 = SUB:5 + SUB:12;\n")
        assert reader._tmm.nodes.num_nodes == 0

    def test_entities_by_position(self, reader: ESATANReader) -> None:
        # ESATAN's order: T, C, QA, QE, QI, QS, QR, A, ALP, EPS, ...
        reader.parse_nodes("D4, 15.0, 3.0;\nD5 = 'p', 20.0, 2.0, 0.0, 0.0, 7.5, 0.0, 0.0, 0.25;\n")
        node4 = reader._tmm.nodes.get_node_from_node_num(4)
        assert pytest.approx(288.15) == node4.T
        assert pytest.approx(3.0) == node4.C
        node5 = reader._tmm.nodes.get_node_from_node_num(5)
        assert pytest.approx(7.5) == node5.qi
        assert pytest.approx(0.25) == node5.a

    def test_entities_by_position_then_by_name(self, reader: ESATANReader) -> None:
        reader.parse_nodes("D6 = 'p', 10.0, 4.0, EPS = 0.8, A = 0.5;\n")
        node = reader._tmm.nodes.get_node_from_node_num(6)
        assert pytest.approx(283.15) == node.T
        assert pytest.approx(4.0) == node.C
        assert pytest.approx(0.8) == node.eps
        assert pytest.approx(0.5) == node.a


# ------------------------------------------------------------ $CONDUCTORS


class TestParseConductors:
    def _setup_nodes(self, reader: ESATANReader) -> None:
        for nn in (1, 2, 3):
            n = pc.tmm.Node(nn)
            n.T = 25.0
            reader._tmm.add_node(n)

    def test_pure_numeric_gl(self, reader: ESATANReader) -> None:
        self._setup_nodes(reader)
        reader.parse_conductors("GL(1,2) = 1.5;\n")
        assert reader._tmm.conductive_couplings.get_coupling_value(1, 2) == 1.5

    def test_pure_numeric_gr(self, reader: ESATANReader) -> None:
        self._setup_nodes(reader)
        reader.parse_conductors("GR(1,2) = 0.05D-01;\n")
        assert reader._tmm.radiative_couplings.get_coupling_value(1, 2) == pytest.approx(0.005)

    def test_filter_only_gl(self, reader: ESATANReader) -> None:
        self._setup_nodes(reader)
        reader.parse_conductors(
            "GL(1,2) = 1.5;\nGR(1,2) = 0.5;\n",
            conductor_type="GL",
        )
        assert reader._tmm.conductive_couplings.get_coupling_value(1, 2) == 1.5
        # GR is filtered out: value remains the default (0.0).
        assert reader._tmm.radiative_couplings.get_coupling_value(1, 2) == 0.0

    def test_filter_tuple(self, reader: ESATANReader) -> None:
        self._setup_nodes(reader)
        reader.parse_conductors(
            "GL(1,2) = 1.5;\nGR(1,2) = 0.5;\n",
            conductor_type=("GL",),
        )
        assert reader._tmm.conductive_couplings.get_coupling_value(1, 2) == 1.5
        assert reader._tmm.radiative_couplings.get_coupling_value(1, 2) == 0.0

    def test_unsupported_kind_skipped(
        self, reader: ESATANReader, caplog: pytest.LogCaptureFixture
    ) -> None:
        self._setup_nodes(reader)
        # GF is not in the supported set; nothing added.
        reader.parse_conductors("GF(1,2) = 1.5;\n")
        # No GL/GR coupling added; default lookup returns 0.0.
        assert reader._tmm.conductive_couplings.get_coupling_value(1, 2) == 0.0

    def test_param_formula_attached(self, reader: ESATANReader) -> None:
        self._setup_nodes(reader)
        reader.parse_constants("$REAL\n  k = 2.0;\n")
        reader.parse_conductors("GL(1,2) = k;\n")
        assert len(list(reader._tmm.formulas.formulas)) == 1
        assert reader._tmm.conductive_couplings.get_coupling_value(1, 2) == pytest.approx(2.0)

    def test_expression_formula_attached(self, reader: ESATANReader) -> None:
        self._setup_nodes(reader)
        reader.parse_constants("$REAL\n  k = 2.0;\n")
        reader.parse_conductors("GL(1,2) = k * 7.0 + 5.3;\n")
        assert len(list(reader._tmm.formulas.formulas)) == 1
        assert reader._tmm.conductive_couplings.get_coupling_value(1, 2) == pytest.approx(
            2.0 * 7.0 + 5.3
        )

    def test_parallel_numeric_conductors_summed(self, reader: ESATANReader) -> None:
        # Conductors declared more than once for the same pair, in either
        # node order, are added.
        self._setup_nodes(reader)
        reader.parse_conductors(
            "GL(1,2) = 0.5;\nGL(1,2) = 0.3;\nGL(2,3) = 1.0;\nGL(3,2) = 0.4;\n"
            "GR(1,3) = 0.02;\nGR(3,1) = 0.06;\n"
        )
        gl = reader._tmm.conductive_couplings
        assert gl.get_coupling_value(1, 2) == pytest.approx(0.8)
        assert gl.get_coupling_value(2, 3) == pytest.approx(1.4)
        assert reader._tmm.radiative_couplings.get_coupling_value(1, 3) == pytest.approx(0.08)

    def test_parallel_symbolic_conductors_summed(self, reader: ESATANReader) -> None:
        self._setup_nodes(reader)
        reader.parse_constants("$REAL\n  k = 2.0;\n")
        reader.parse_conductors(
            "GL(1,2) = 0.5;\nGL(2,1) = k * 3.0;\nGL(1,2) = 0.25;\n"
            "GL(2,3) = k;\nGL(3,2) = k * 2.0;\n"
        )
        # One formula per pair, which also carries the pair's numeric conductors.
        assert len(list(reader._tmm.formulas.formulas)) == 2
        gl = reader._tmm.conductive_couplings
        assert gl.get_coupling_value(1, 2) == pytest.approx(0.5 + 6.0 + 0.25)
        assert gl.get_coupling_value(2, 3) == pytest.approx(6.0)

    def test_parallel_conductors_of_two_calls_summed(self, reader: ESATANReader) -> None:
        self._setup_nodes(reader)
        reader.parse_constants("$REAL\n  k = 2.0;\n")
        reader.parse_conductors("GL(1,2) = 0.5;\nGL(2,3) = k;\n")
        reader.parse_conductors("GL(2,1) = 0.25;\nGL(2,3) = 1.0;\n")
        gl = reader._tmm.conductive_couplings
        assert gl.get_coupling_value(1, 2) == pytest.approx(0.75)
        assert gl.get_coupling_value(2, 3) == pytest.approx(3.0)

    def test_geometric_node_entities_in_expression(self, reader: ESATANReader) -> None:
        # A, ALP, EPS and FX/FY/FZ of a node are fixed data: their value is used.
        for nn, area in ((1, 0.5), (2, 0.25)):
            n = pc.tmm.Node(nn)
            n.T = 25.0
            n.a = area
            n.eps = 0.8
            reader._tmm.add_node(n)
        reader.parse_constants("$REAL\n  KFAC = 4.0;\n")
        reader.parse_conductors("GL(1, 2) = A1 * 2.0;\nGR(1, 2) = A2 * EPS2 * KFAC;\n")
        assert reader._tmm.conductive_couplings.get_coupling_value(1, 2) == pytest.approx(1.0)
        assert reader._tmm.radiative_couplings.get_coupling_value(1, 2) == pytest.approx(0.8)

    def test_user_constant_named_like_a_node_entity(self, reader: ESATANReader) -> None:
        self._setup_nodes(reader)
        reader.parse_constants("$REAL\n  A1 = 3.0;\n")
        reader.parse_conductors("GL(1, 2) = A1 * 2.0;\n")
        assert reader._tmm.conductive_couplings.get_coupling_value(1, 2) == pytest.approx(6.0)


# ------------------------------------------------------- who wrote the model


class TestSignedAsReadFromAFile:
    DECK = (
        "$MODEL SIGNED\n$NODES\nD1, T = 20.0, C = 5.0;\nD2, C = K1;\nB3, T = 10.0;\n"
        "$CONSTANTS\n$REAL\nK1 = 2.0;\n"
        "$CONDUCTORS\nGL(1,2) = 3.0;\nGL(2,3) = K1 * 2.0;\nGR(1,3) = 0.5;\n$ENDMODEL\n"
    )

    def _read(self, tmp_path: Path, reader: ESATANReader) -> pc.tmm.ThermalMathematicalModel:
        path = tmp_path / "signed.d"
        path.write_text(self.DECK, encoding="utf-8")
        reader.parse_analysis_file(path)
        return cast("pc.tmm.ThermalMathematicalModel", reader._tmm)

    def test_nodes_conductors_and_formulas(self, tmp_path: Path, reader: ESATANReader) -> None:
        tmm = self._read(tmp_path, reader)
        origin = pc.parameters.Origin
        attribute = pc.tmm.NodeAttribute
        for number in (1, 2, 3):
            owners = found(tmm.nodes.owners(number))
            assert owners.file
            assert not owners.user
        assert tmm.nodes.source(1, attribute.T) is origin.ESATAN_TMM_READER
        # What the deck does not give is nobody's.
        assert tmm.nodes.source(1, attribute.QI) is origin.NONE
        assert tmm.conductive_couplings.source(1, 2) is origin.ESATAN_TMM_READER
        assert tmm.radiative_couplings.source(1, 3) is origin.ESATAN_TMM_READER
        assert {formula.origin for formula in tmm.formulas.formulas} == {origin.ESATAN_TMM_READER}
        assert tmm.nodes.get_C(2) == pytest.approx(2.0)
        assert tmm.conductive_couplings.get_coupling_value(2, 3) == pytest.approx(4.0)

    def test_a_value_the_user_set_before_stays(self, reader: ESATANReader) -> None:
        for number in (1, 2):
            reader._tmm.add_node(number)
        reader._tmm.add_conductive_coupling(1, 2, 7.0)
        reader.parse_conductors("GL(1,2) = 3.0;\n")
        assert reader._tmm.conductive_couplings.get_coupling_value(1, 2) == 7.0

    def test_a_node_defined_twice_keeps_the_first(self, reader: ESATANReader) -> None:
        pc.log.clear_records()
        reader.parse_nodes("D1, T = 20.0;\nD1, T = 30.0;\nD2, T = 40.0;\n")
        assert reader._tmm.nodes.num_nodes == 2
        assert reader._tmm.nodes.get_T(1) == pytest.approx(293.15)
        assert any("node 1 is defined more than once" in m for m in _messages(pc.LogLevel.WARN))


# ----------------------------------------------- expressions that are not read


class TestUnreadExpressions:
    def test_one_error_with_their_number(self, reader: ESATANReader) -> None:
        reader.parse_constants("$REAL\n  K1 = 2.0;\n")
        reader.parse_nodes("D1, T = 1.0;\nD2, T = 2.0;\nD3, T = 3.0;\n")
        pc.log.clear_records()
        reader.parse_conductors(
            "GL(1,2) = 0.5;\nGL(1,2) = MYFUN(T1);\nGL(2,3) = K1;\nGR(1,2) = INTRP1(T1, TAB, 2);\n"
        )
        errors = _messages(pc.LogLevel.ERROR)
        assert len(errors) == 1
        assert errors[0].startswith("2 of 3 expressions of nodes and conductors could not be read")
        assert "GL(1,2) (" in errors[0]
        assert "INTRP1 of order 2" in errors[0]
        # The numeric conductor of the pair stays, and so does the readable one.
        gl = reader._tmm.conductive_couplings
        assert gl.get_coupling_value(1, 2) == pytest.approx(0.5)
        assert gl.get_coupling_value(2, 3) == pytest.approx(2.0)

    def test_a_conductor_to_a_missing_node_does_not_stop_the_others(
        self, reader: ESATANReader
    ) -> None:
        reader.parse_constants("$REAL\n  K1 = 2.0;\n")
        reader.parse_nodes("D1, T = 1.0;\nD2, T = 2.0;\n")
        pc.log.clear_records()
        reader.parse_conductors("GL(1,7) = K1;\nGL(1,2) = K1 * 3.0;\n")
        assert reader._tmm.conductive_couplings.get_coupling_value(1, 2) == pytest.approx(6.0)
        assert "GL(1,7) (a node that is not in the model)" in _messages(pc.LogLevel.ERROR)[0]


class TestInitialTemperature:
    """The T of a diffusive node is an initial value, also when an expression gives it."""

    def _read(self, reader: ESATANReader, nodes: str) -> None:
        reader.parse_constants("$REAL\n  TINIT = 20.0;\n")
        pc.log.clear_records()
        reader.parse_nodes(nodes)

    def test_a_diffusive_node_is_not_held(self, reader: ESATANReader) -> None:
        self._read(reader, "D1, T = TINIT;\nB2, T = TINIT;\n")
        tmm = reader._tmm
        assert tmm.nodes.get_T(1) == pytest.approx(293.15)
        assert tmm.nodes.source(1, pc.tmm.NodeAttribute.T) is (
            pc.parameters.Origin.ESATAN_TMM_READER
        )
        # Only the boundary node keeps a formula.
        assert [f.entity.string_representation() for f in tmm.formulas.formulas] == ["T2"]

    def test_the_order_of_the_nodes_does_not_matter(self, reader: ESATANReader) -> None:
        self._read(
            reader,
            "D1, T = T2 + 1.0;\nD2, T = T3 + 1.0;\nB3, T = T4 * 2.0;\nD4, T = TINIT;\n"
            "D5, T = 0.0, C = T1;\n",
        )
        nodes = reader._tmm.nodes
        assert [nodes.get_T(n) - 273.15 for n in (1, 2, 3, 4)] == pytest.approx(
            [42.0, 41.0, 40.0, 20.0]
        )
        assert nodes.get_C(5) == pytest.approx(42.0)
        assert not _messages(pc.LogLevel.ERROR)

    def test_temperatures_that_depend_on_each_other(self, reader: ESATANReader) -> None:
        self._read(reader, "D1, T = T2 + 1.0;\nD2, T = T1 + 1.0;\nD3, T = TINIT;\n")
        assert reader._tmm.nodes.get_T(3) == pytest.approx(293.15)
        assert any("depend on each other" in m for m in _messages(pc.LogLevel.ERROR))


# ------------------------------------------------------- stage 4 additions


class TestNodeValues:
    def test_empty_position_is_left_unset(self, reader: ESATANReader) -> None:
        pc.log.clear_records()
        reader.parse_nodes("D4, 1.0, , 3.0;\n")
        nodes = reader._tmm.nodes
        # The empty position is C; 3.0 keeps its own position, QA.
        assert nodes.source(4, pc.tmm.NodeAttribute.C) is pc.parameters.Origin.NONE
        assert nodes.get_qa(4) == pytest.approx(3.0)
        assert any("empty value at position 2" in m for m in _messages(pc.LogLevel.WARN))

    def test_negative_attribute_in_expression(self, reader: ESATANReader) -> None:
        reader.parse_nodes("D1 = 'a', T = 1.0, FX = 0.1;\nD2 = 'b', T = 2.0, FX = -0.5;\n")
        reader.parse_conductors("GL(1,2) = FX2**2;\nGR(1,2) = FX1 - FX2;\n")
        tmm = reader._tmm
        assert tmm.conductive_couplings.get_coupling_value(1, 2) == pytest.approx(0.25)
        assert tmm.radiative_couplings.get_coupling_value(1, 2) == pytest.approx(0.6)


class TestParallelConductorRecord:
    def _nodes(self, reader: ESATANReader) -> None:
        reader.parse_nodes("D1, 1.0;\nD2, 2.0;\nD3, 3.0;\n")

    def test_one_info_record_per_block(self, reader: ESATANReader) -> None:
        self._nodes(reader)
        pc.log.clear_records()
        reader.parse_conductors(
            "GL(1,2) = 0.5; GL(2,1) = 0.3; GL(1,2) = 0.2;\nGR(2,3) = 0.1; GR(2,3) = 0.1;\n"
            "GL(2,3) = 1.0;\n"
        )
        records = [m for m in _messages(pc.LogLevel.INFO) if "parallel conductors" in m]
        assert records == [
            "$CONDUCTORS: 2 node pairs have parallel conductors, added into one coupling "
            "each: GL(1,2) x3, GR(2,3) x2"
        ]
        assert reader._tmm.conductive_couplings.get_coupling_value(1, 2) == pytest.approx(1.0)

    def test_no_record_without_parallel_conductors(self, reader: ESATANReader) -> None:
        self._nodes(reader)
        pc.log.clear_records()
        reader.parse_conductors("GL(1,2) = 0.5; GL(2,3) = 0.3;\n")
        assert not [m for m in _messages(pc.LogLevel.INFO) if "parallel conductors" in m]

    def test_symbolic_parallel_conductor_counted(self, reader: ESATANReader) -> None:
        self._nodes(reader)
        reader.parse_constants("$REAL\n  k = 2.0;\n")
        pc.log.clear_records()
        reader.parse_conductors("GL(1,2) = k; GL(1,2) = 0.5;\n")
        assert (
            "$CONDUCTORS: 1 node pair has parallel conductors, added into one coupling "
            "each: GL(1,2) x2" in _messages(pc.LogLevel.INFO)
        )


class TestOperationsBlocks:
    def test_one_warning_per_block_with_its_count(self, reader: ESATANReader) -> None:
        pc.log.clear_records()
        reader.parse_initial("C a comment\n      T1 = 5.0\n      QI2 = 1.0  # load\n\n")
        reader.parse_variables1("      QR4 = 0.05 * T1\n")
        warnings = _messages(pc.LogLevel.WARN)
        assert "$INITIAL: 2 statements not applied to the model" in " ".join(warnings)
        assert "$VARIABLES1: 1 statement not applied to the model" in " ".join(warnings)

    def test_no_warning_for_a_block_of_comments(self, reader: ESATANReader) -> None:
        pc.log.clear_records()
        reader.parse_execution("C nothing here\n# nor here\n")
        assert not [m for m in _messages(pc.LogLevel.WARN) if "$EXECUTION" in m]


class TestModelHeader:
    _BODY = "$NODES\nD1 = 'a', T = 1.0, C = 1.0;\n"

    def test_second_model_raises(self, reader: ESATANReader, tmp_path: Path) -> None:
        deck = tmp_path / "two.d"
        deck.write_text(
            f"$MODEL MAIN\n{self._BODY}$MODEL SUBA\n{self._BODY}$ENDMODEL SUBA\n$ENDMODEL MAIN\n"
        )
        with pytest.raises(EsatanParseError, match="more than one \\$MODEL"):
            reader.parse_analysis_file(deck)

    @pytest.mark.parametrize(
        ("copy", "keyword"),
        [
            ("$ELEMENT TEMPLATE\n$SUBSTITUTIONS\nA = 1.0;\n", "ELEMENT"),
            ("$EXTERNAL OTHER\n", "EXTERNAL"),
            ("$REPEAT OTHER\n", "REPEAT"),
            ("$VIRTUAL OTHER\n", "VIRTUAL"),
        ],
    )
    def test_model_copied_from_another_raises(
        self, reader: ESATANReader, tmp_path: Path, copy: str, keyword: str
    ) -> None:
        deck = tmp_path / "copy.d"
        deck.write_text(f"$MODEL MAIN\n{copy}$ENDMODEL MAIN\n")
        with pytest.raises(EsatanParseError, match=f"\\${keyword} defines the model as a copy"):
            reader.parse_analysis_file(deck)

    def test_commented_copy_keyword_is_ignored(self, reader: ESATANReader, tmp_path: Path) -> None:
        deck = tmp_path / "one.d"
        deck.write_text(f"$MODEL MAIN\n# $REPEAT OLD\n{self._BODY}$ENDMODEL MAIN\n")
        reader.parse_analysis_file(deck)
        assert reader._tmm.nodes.num_nodes == 1

    def test_commented_second_model_is_ignored(self, reader: ESATANReader, tmp_path: Path) -> None:
        deck = tmp_path / "one.d"
        deck.write_text(f"$MODEL MAIN\n# $MODEL OLD\n{self._BODY}$ENDMODEL MAIN\n")
        reader.parse_analysis_file(deck)
        assert reader._tmm.nodes.num_nodes == 1

    def test_model_options_are_reported(self, reader: ESATANReader, tmp_path: Path) -> None:
        deck = tmp_path / "acd.d"
        deck.write_text(f"$MODEL MAIN, ACDFILE\n{self._BODY}$ENDMODEL MAIN\n")
        pc.log.clear_records()
        reader.parse_analysis_file(deck)
        assert "$MODEL MAIN: options 'ACDFILE' are not applied" in _messages(pc.LogLevel.WARN)


# ------------------------------------------------------ temperature scale


def _read_deck(
    reader: ESATANReader,
    tmp_path: Path,
    body: str,
    header: str = "$MODEL MAIN",
    temperature_units: object = "auto",
) -> ESATANReader:
    deck = tmp_path / "units.d"
    deck.write_text(f"{header}\n{body}$ENDMODEL MAIN\n")
    pc.log.clear_records()
    # Invalid values are passed on purpose, to be refused.
    units = cast("TemperatureUnits", temperature_units)
    reader.parse_analysis_file(deck, temperature_units=units)
    return reader


def _t(reader: ESATANReader, node: int) -> float:
    return float(reader._tmm.nodes.get_T(node))


class TestTemperatureScale:
    _NODES = "$NODES\nD1 = 'a', T = 20.0, C = 1.0;\n"
    _K_DECK = "$EXECUTION\n      TABS = 0.0\n      CALL SOLVFM\n"

    def test_default_scale_is_celsius(self, reader: ESATANReader, tmp_path: Path) -> None:
        _read_deck(reader, tmp_path, self._NODES)
        assert _t(reader, 1) == pytest.approx(293.15)
        assert any("TABS = 273.15" in m for m in _messages(pc.LogLevel.INFO))

    @pytest.mark.parametrize(
        "setting",
        ["$EXECUTION\n      TABS = 0.0\n", "$CONSTANTS\n$CONTROL\n  TABS = 0.0;\n"],
        ids=["execution", "constants"],
    )
    def test_auto_takes_the_tabs_of_the_deck(
        self, reader: ESATANReader, tmp_path: Path, setting: str
    ) -> None:
        _read_deck(reader, tmp_path, self._NODES + setting)
        assert _t(reader, 1) == pytest.approx(20.0)

    def test_a_read_or_a_comment_is_not_a_setting(
        self, reader: ESATANReader, tmp_path: Path
    ) -> None:
        body = (
            "$EXECUTION\nC     TABS = 0.0\n      X = 200.0 + TABS  # TABS = 0.0\n"
            "      IF (TABS .EQ. 0.0) CALL SOLVFM\n      Y = 'TABS = 0.0'\n"
        )
        _read_deck(reader, tmp_path, self._NODES + body)
        assert _t(reader, 1) == pytest.approx(293.15)

    def test_auto_refuses_tabs_set_twice(self, reader: ESATANReader, tmp_path: Path) -> None:
        body = (
            "$EXECUTION\n      IF (ACASE .EQ. 1) THEN\n       TABS = 0.0\n      ENDIF\n"
            "      IF (ACASE .EQ. 2) THEN\n       TABS = 0.0\n      ENDIF\n"
        )
        with pytest.raises(EsatanParseError, match="TABS is set 2 times"):
            _read_deck(reader, tmp_path, self._NODES + body)

    def test_auto_refuses_a_tabs_that_is_not_a_number(
        self, reader: ESATANReader, tmp_path: Path
    ) -> None:
        with pytest.raises(EsatanParseError, match="TABS = OFFSET in \\$EXECUTION is not a number"):
            _read_deck(reader, tmp_path, self._NODES + "$EXECUTION\n      TABS = OFFSET\n")

    @pytest.mark.parametrize(
        ("units", "expected"), [("C", 293.15), ("K", 20.0), (100.0, 120.0), (0, 20.0)]
    )
    def test_explicit_scale(
        self, reader: ESATANReader, tmp_path: Path, units: object, expected: float
    ) -> None:
        _read_deck(reader, tmp_path, self._NODES, temperature_units=units)
        assert _t(reader, 1) == pytest.approx(expected)
        assert not _messages(pc.LogLevel.WARN)

    def test_explicit_scale_wins_over_the_deck(self, reader: ESATANReader, tmp_path: Path) -> None:
        _read_deck(reader, tmp_path, self._NODES + self._K_DECK, temperature_units="C")
        assert _t(reader, 1) == pytest.approx(293.15)
        assert any(
            "TABS = 0.0 in $EXECUTION is not applied" in m for m in _messages(pc.LogLevel.WARN)
        )

    def test_explicit_scale_reads_tabs_set_twice(
        self, reader: ESATANReader, tmp_path: Path
    ) -> None:
        body = "$EXECUTION\n      TABS = 0.0\n      TABS = 0.0\n"
        _read_deck(reader, tmp_path, self._NODES + body, temperature_units="K")
        assert _t(reader, 1) == pytest.approx(20.0)
        assert not [m for m in _messages(pc.LogLevel.WARN) if "TABS" in m]

    @pytest.mark.parametrize("units", ["F", "c", "kelvin", True, float("nan")])
    def test_invalid_option(self, reader: ESATANReader, tmp_path: Path, units: object) -> None:
        with pytest.raises(ValueError, match="temperature_units must be"):
            _read_deck(reader, tmp_path, self._NODES, temperature_units=units)

    def test_tabs_in_expressions(self, reader: ESATANReader, tmp_path: Path) -> None:
        # 200.0 - TABS is 200 K in a deck of any scale.
        body = (
            "$CONSTANTS\n  TK = 250.0 - TABS;\n"
            "$NODES\nD1 = 'a', T = 200.0 - TABS;\nD2 = 'b', T = TK;\n"
            "$CONDUCTORS\nGL(1,2) = 0.001 * TABS;\n"
        )
        _read_deck(reader, tmp_path, body)
        assert _t(reader, 1) == pytest.approx(200.0)
        assert _t(reader, 2) == pytest.approx(250.0)
        couplings = reader._tmm.conductive_couplings
        assert couplings.get_coupling_value(1, 2) == pytest.approx(0.27315)

    def test_temperatures_in_formulas(self, reader: ESATANReader, tmp_path: Path) -> None:
        # The deck reads T1 = 20, so GL = 0.2 and T3 = 25 in its scale.
        body = (
            "$CONSTANTS\n  TSINK = -270.0;\n"
            "$NODES\nD1 = 'a', T = 20.0;\nB2 = 'b', T = TSINK;\nD3 = 'c', T = T1 + 5.0;\n"
            "$CONDUCTORS\nGL(1,3) = 0.01 * T1;\n"
        )
        _read_deck(reader, tmp_path, body)
        assert _t(reader, 2) == pytest.approx(3.15)
        assert _t(reader, 3) == pytest.approx(298.15)
        couplings = reader._tmm.conductive_couplings
        assert couplings.get_coupling_value(1, 3) == pytest.approx(0.2)

    def test_temperatures_in_formulas_of_a_kelvin_deck(
        self, reader: ESATANReader, tmp_path: Path
    ) -> None:
        body = (
            "$NODES\nD1 = 'a', T = 20.0;\nD3 = 'c', T = T1 + 5.0;\n"
            "$CONDUCTORS\nGL(1,3) = 0.01 * T1;\n"
        )
        _read_deck(reader, tmp_path, body + self._K_DECK)
        assert _t(reader, 3) == pytest.approx(25.0)
        couplings = reader._tmm.conductive_couplings
        assert couplings.get_coupling_value(1, 3) == pytest.approx(0.2)

    @pytest.mark.parametrize(
        ("deck", "expected"),
        [
            ("", [72.5, 3.15, 293.15]),
            ("$EXECUTION\n      TABS = 0.0\n", [72.5, 3.15, 293.15]),
        ],
        ids=["celsius deck", "kelvin deck"],
    )
    def test_literals_with_a_unit(
        self, reader: ESATANReader, tmp_path: Path, deck: str, expected: list[float]
    ) -> None:
        body = "$NODES\nD1 = 'a', T = 72.5[K];\nD2 = 'b', T = -270.0 [C];\nD3 = 'c', T = 20[c];\n"
        _read_deck(reader, tmp_path, body + deck)
        assert [_t(reader, n) for n in (1, 2, 3)] == pytest.approx(expected)

    def test_a_unit_in_an_expression_keeps_a_binary_minus(
        self, reader: ESATANReader, tmp_path: Path
    ) -> None:
        # Each literal is converted on its own: 26.85 - (-253.15) = 280 in the
        # deck's Celsius, so 553.15 K.
        body = "$NODES\nD1 = 'a', T = 300.0[K] - 20.0[K];\nD2 = 'b', T = 2.0*-20.0[C];\n"
        _read_deck(reader, tmp_path, body)
        assert _t(reader, 1) == pytest.approx(553.15)
        assert _t(reader, 2) == pytest.approx(233.15)

    @pytest.mark.parametrize("unit", ["F", "R"])
    def test_fahrenheit_and_rankine_are_refused(
        self, reader: ESATANReader, tmp_path: Path, unit: str
    ) -> None:
        with pytest.raises(EsatanParseError, match="only temperatures in C or K"):
            _read_deck(reader, tmp_path, f"$NODES\nD1 = 'a', T = 100.0[{unit}];\n")

    @pytest.mark.parametrize("constant", ["TABS = 0.0", "STEFAN = 5.67E-8"])
    def test_a_unit_needs_the_default_scale(
        self, reader: ESATANReader, tmp_path: Path, constant: str
    ) -> None:
        body = f"$CONSTANTS\n$CONTROL\n  {constant};\n$NODES\nD1 = 'a', T = 72.5[K];\n"
        with pytest.raises(EsatanParseError, match="needs the default TABS and STEFAN"):
            _read_deck(reader, tmp_path, body)

    def test_model_temperatures_in_kelvin(self, reader: ESATANReader, tmp_path: Path) -> None:
        # TEMP = K covers the literal temperatures of $NODES, not $CONSTANTS.
        body = (
            "$CONSTANTS\n  TSINK = -270.0;\n"
            "$NODES\nD1 = 'a', T = 300.0;\nB2 = 'b', T = TSINK;\nD3 = 'c', T = 10.0 + TSINK;\n"
            "D4 = 'd', T = 20.0[C];\n"
        )
        _read_deck(reader, tmp_path, body, header="$MODEL MAIN, TEMP = K, ACDFILE")
        assert [_t(reader, n) for n in (1, 2, 3, 4)] == pytest.approx([300.0, 3.15, 13.15, 293.15])
        warnings = _messages(pc.LogLevel.WARN)
        assert "$MODEL MAIN: options 'ACDFILE' are not applied" in warnings
        assert any("the T of 1 node(s) (3) is an expression" in m for m in warnings)

    def test_model_temperatures_in_celsius(self, reader: ESATANReader, tmp_path: Path) -> None:
        _read_deck(reader, tmp_path, self._NODES, header="$MODEL MAIN, TEMP = C")
        assert _t(reader, 1) == pytest.approx(293.15)
        assert not _messages(pc.LogLevel.WARN)

    @pytest.mark.parametrize("unit", ["F", "R"])
    def test_model_temperatures_in_fahrenheit_or_rankine_are_refused(
        self, reader: ESATANReader, tmp_path: Path, unit: str
    ) -> None:
        with pytest.raises(EsatanParseError, match=f"TEMP = {unit} is not supported"):
            _read_deck(reader, tmp_path, self._NODES, header=f"$MODEL MAIN, TEMP = {unit}")

    def test_model_temperatures_in_kelvin_need_the_default_scale(
        self, reader: ESATANReader, tmp_path: Path
    ) -> None:
        body = self._NODES + "$CONSTANTS\n$CONTROL\n  TABS = 0.0;\n"
        with pytest.raises(EsatanParseError, match="TEMP = K needs the default TABS"):
            _read_deck(reader, tmp_path, body, header="$MODEL MAIN, TEMP = K")

    @pytest.mark.parametrize(
        ("value", "warned"), [("5.6686E-8", True), ("5.670374419184429E-8", False)]
    )
    def test_stefan_of_the_deck(
        self, reader: ESATANReader, tmp_path: Path, value: str, warned: bool
    ) -> None:
        _read_deck(reader, tmp_path, self._NODES + f"$EXECUTION\n      STEFAN = {value}\n")
        stefan = [m for m in _messages(pc.LogLevel.WARN) if "STEFAN" in m]
        assert bool(stefan) is warned
