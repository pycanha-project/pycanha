from pathlib import Path
from typing import Any

import h5py
import numpy as np
import pytest
from tests.narrow import found

import pycanha as pc

FIXTURE = Path(__file__).resolve().parents[1] / "data" / "esatan" / "DISC" / "DISCTR_TRANSIENT.TMD"


@pytest.mark.parametrize("engine", ["cpp", "python"])
def test_esatan_reader_populates_model(engine: str) -> None:
    tm = pc.ThermalModel(f"reader-{engine}")
    tmm = tm.tmm
    reader = pc.io.ESATANReader(tmm)

    reader.read_tmd(str(FIXTURE), engine=engine, verbose=False)

    assert tmm.nodes.num_nodes == 102
    assert tmm.nodes.num_diff_nodes == 100
    assert tmm.nodes.num_bound_nodes == 2
    assert tmm.nodes.get_T(1000) == pytest.approx(263.15)


@pytest.mark.parametrize("engine", ["cpp", "python"])
def test_what_a_tmd_gives_is_signed_as_read_from_a_file(engine: str) -> None:
    tmm = pc.ThermalModel("signed").tmm
    pc.io.ESATANReader(tmm).read_tmd(str(FIXTURE), engine=engine, verbose=False)

    reader = pc.parameters.Origin.ESATAN_TMM_READER
    assert tmm.nodes.source(1000, pc.tmm.NodeAttribute.T) is reader
    owners = found(tmm.nodes.owners(1000))
    assert owners.file
    assert not owners.user
    for couplings in (tmm.conductive_couplings, tmm.radiative_couplings):
        arrays = couplings.to_arrays()
        pair = int(arrays[0][0]), int(arrays[1][0])
        assert couplings.source(*pair) is reader


def test_esatan_reader_rejects_unknown_engine() -> None:
    tm = pc.ThermalModel("reader-invalid")
    tmm = tm.tmm
    reader = pc.io.ESATANReader(tmm)

    with pytest.raises(ValueError, match="Unsupported ESATAN reader engine"):
        reader.read_tmd(str(FIXTURE), engine="invalid", verbose=False)


def test_python_engine_couplings_match_cpp_engine() -> None:
    models = {}
    for engine in ("cpp", "python"):
        tm = pc.ThermalModel(f"couplings-{engine}")
        pc.io.ESATANReader(tm.tmm).read_tmd(str(FIXTURE), engine=engine, verbose=False)
        models[engine] = tm.tmm

    with h5py.File(FIXTURE, "r") as handle:
        group: Any = handle["AnalysisSet1"]
        node_numbers = np.asarray(group["thermalNodes"])[:, 0]
        pairs = {
            kind: {
                (int(node_numbers[i - 1]), int(node_numbers[j - 1]))
                for i, j in np.asarray(group[f"conductors{kind}"])[:, :2]
            }
            for kind in ("GL", "GR")
        }

    assert pairs["GL"]
    assert pairs["GR"]
    for kind, attr in (("GL", "conductive_couplings"), ("GR", "radiative_couplings")):
        cpp = getattr(models["cpp"], attr)
        python = getattr(models["python"], attr)
        for n1, n2 in pairs[kind]:
            assert python.get_coupling_value(n1, n2) == pytest.approx(
                cpp.get_coupling_value(n1, n2)
            ), f"{kind}({n1},{n2})"


# A minimal TMD with the datasets, dtypes and shapes of the format.
_ALL_COLUMNS = (
    "Temperature",
    "Capacitance",
    "Total_Albedo_Heat_Source",
    "Total_Earth_Heat_Source",
    "Total_Internal_Heat_Source",
    "Total_Rest_Heat_Source",
    "Total_Solar_Heat_Source",
    "Area",
    "Solar_Absorptivity",
    "Infra-Red_Emissivity",
    "Incident_Albedo_Heat_Source",
    "Incident_Earth_Heat_Source",
    "Incident_Solar_Heat_Source",
    "X_Coordinate",
    "Y_Coordinate",
    "Z_Coordinate",
)


def _write_tmd(
    path: Path,
    nodes: list[int],
    types: str,
    columns: dict[str, list[float]],
    gl: list[tuple[int, int, int, float]] | None,
    gr: list[tuple[int, int, int, float]] | None,
    t_abs: float = 273.15,
    all_columns: tuple[str, ...] = _ALL_COLUMNS,
) -> None:
    """Write a TMD; conductor rows are (node index 1, node index 2, sequence, value)."""
    real = np.zeros((1, len(nodes), len(all_columns)))
    for name, values in columns.items():
        real[0, :, all_columns.index(name)] = values
    with h5py.File(path, "w") as handle:
        group = handle.create_group("AnalysisSet1")
        group.attrs["TAbs"] = t_abs
        data = group.create_group("DataGroup1")
        group["thermalNodes"] = np.array([[n, 1] for n in nodes], dtype=np.int32)
        group["thermalNodesRealAttributes"] = np.array(
            [name.encode() for name in all_columns], dtype="S32"
        )
        data["thermalNodesRealData"] = real
        data["thermalNodesStringData"] = np.array([[[t.encode()] for t in types]], dtype="S24")
        data["times"] = np.array([0.0])
        for kind, rows in (("GL", gl), ("GR", gr)):
            if rows:
                group[f"conductors{kind}"] = np.array(
                    [[i, j, seq, 1] for i, j, seq, _ in rows], dtype=np.int32
                )
                data[f"conductorData{kind}"] = np.array([[[v, 1.0] for *_, v in rows]])


def _read_python(path: Path) -> pc.tmm.ThermalMathematicalModel:
    tm = pc.ThermalModel("synthetic")
    pc.io.ESATANReader(tm.tmm).read_tmd(str(path), engine="python", verbose=False)
    return tm.tmm


def test_python_engine_sums_parallel_conductors(tmp_path: Path) -> None:
    # A TMD lists each of several conductors between the same two nodes as a
    # row with its sequence number; they are added.
    path = tmp_path / "dup.TMD"
    _write_tmd(
        path,
        nodes=[1, 2, 3, 98, 99],
        types="DDDBB",
        columns={"Temperature": [11.4, -9.0, -21.9, 0.0, -270.0]},
        gl=[(1, 2, 1, 0.5), (1, 2, 2, 0.3), (2, 3, 1, 1.0), (2, 3, 2, 0.4), (2, 4, 1, 0.2)],
        gr=[(1, 5, 1, 0.01), (3, 5, 1, 0.02), (3, 5, 2, 0.06)],
    )
    tmm = _read_python(path)
    gl, gr = tmm.conductive_couplings, tmm.radiative_couplings
    assert gl.get_coupling_value(1, 2) == pytest.approx(0.8)
    assert gl.get_coupling_value(2, 3) == pytest.approx(1.4)
    assert gl.get_coupling_value(2, 98) == pytest.approx(0.2)
    assert gr.get_coupling_value(1, 99) == pytest.approx(0.01)
    assert gr.get_coupling_value(3, 99) == pytest.approx(0.08)


def test_python_engine_uses_file_tabs(tmp_path: Path) -> None:
    # A deck run with TABS = 0.0 stores absolute temperatures.
    path = tmp_path / "kelvin.TMD"
    _write_tmd(
        path,
        nodes=[1, 2],
        types="DB",
        columns={"Temperature": [300.0, 3.15]},
        gl=[(1, 2, 1, 1.0)],
        gr=[(1, 2, 1, 0.1)],
        t_abs=0.0,
    )
    tmm = _read_python(path)
    assert tmm.nodes.get_T(1) == pytest.approx(300.0)
    assert tmm.nodes.get_T(2) == pytest.approx(3.15)


def test_python_engine_reads_partial_node_dump(tmp_path: Path) -> None:
    # DMPTMD(' ', 'NODES(QI, T), CONDUCTORS', ...) writes only those columns.
    path = tmp_path / "partial.TMD"
    _write_tmd(
        path,
        nodes=[1, 2, 99],
        types="DDB",
        columns={
            "Temperature": [20.0, 1.5, -270.0],
            "Total_Internal_Heat_Source": [10.0, 0.0, 0.0],
        },
        gl=[(1, 2, 1, 1.0)],
        gr=[(2, 3, 1, 0.05)],
        all_columns=("Temperature", "Total_Internal_Heat_Source"),
    )
    tmm = _read_python(path)
    assert tmm.nodes.get_T(1) == pytest.approx(293.15)
    assert tmm.nodes.get_qi(1) == pytest.approx(10.0)
    assert tmm.nodes.get_qi(2) == pytest.approx(0.0)


def test_python_engine_reads_model_without_gl(tmp_path: Path) -> None:
    # A model with no GL conductor has no conductorsGL / conductorDataGL.
    path = tmp_path / "nogl.TMD"
    _write_tmd(
        path,
        nodes=[1, 99],
        types="DB",
        columns={"Temperature": [20.0, -270.0]},
        gl=None,
        gr=[(1, 2, 1, 0.1)],
    )
    tmm = _read_python(path)
    assert tmm.radiative_couplings.get_coupling_value(1, 99) == pytest.approx(0.1)


def _parallel_records() -> list[str]:
    return [
        r.message
        for r in pc.log.records(200)
        if r.level is pc.LogLevel.INFO and "parallel conductors" in r.message
    ]


def test_python_engine_records_parallel_conductors(tmp_path: Path) -> None:
    path = tmp_path / "dup.TMD"
    _write_tmd(
        path,
        nodes=[1, 2, 3, 99],
        types="DDDB",
        columns={"Temperature": [1.0, 2.0, 3.0, -270.0]},
        gl=[(1, 2, 1, 0.5), (2, 1, 2, 0.3), (2, 3, 1, 1.0)],
        gr=[(1, 4, 1, 0.01), (4, 1, 2, 0.02)],
    )
    pc.log.clear_records()
    _read_python(path)
    assert _parallel_records() == [
        "TMD: 2 node pairs have parallel conductors, added into one coupling each: "
        "GL(1,2) x2, GR(1,99) x2"
    ]


def test_python_engine_reads_the_first_dump(tmp_path: Path) -> None:
    path = tmp_path / "dumps.TMD"
    _write_tmd(
        path,
        nodes=[1, 2],
        types="DB",
        columns={"Temperature": [10.0, 20.0]},
        gl=[(1, 2, 1, 1.0)],
        gr=None,
    )
    # A second dump with other values, as a transient run writes.
    with h5py.File(path, "a") as handle:
        data: Any = handle["AnalysisSet1/DataGroup1"]
        real = np.asarray(data["thermalNodesRealData"])
        strings = np.asarray(data["thermalNodesStringData"])
        cond = np.asarray(data["conductorDataGL"])
        for name, first, second in (
            ("thermalNodesRealData", real, real + 50.0),
            ("thermalNodesStringData", strings, strings),
            ("conductorDataGL", cond, cond * 3.0),
        ):
            del data[name]
            data[name] = np.concatenate([first, second])
    tmm = _read_python(path)
    assert tmm.nodes.get_T(1) == pytest.approx(283.15)
    assert tmm.conductive_couplings.get_coupling_value(1, 2) == pytest.approx(1.0)


def test_python_engine_keeps_node_types(tmp_path: Path) -> None:
    path = tmp_path / "types.TMD"
    _write_tmd(
        path,
        nodes=[5, 3, 99, 7],
        types="DBBD",
        columns={"Temperature": [1.0, 2.0, 3.0, 4.0]},
        gl=[(1, 2, 1, 1.0)],
        gr=None,
    )
    tmm = _read_python(path)
    assert tmm.nodes.num_nodes == 4
    assert tmm.nodes.get_type(3) == pc.NodeType.BOUNDARY
    assert tmm.nodes.get_type(99) == pc.NodeType.BOUNDARY
    assert tmm.nodes.get_type(7) == pc.NodeType.DIFFUSIVE
    assert tmm.nodes.get_T(7) == pytest.approx(277.15)


def test_default_engine_is_python(tmp_path: Path) -> None:
    # A file without GL: read by the default engine.
    path = tmp_path / "nogl.TMD"
    _write_tmd(
        path,
        nodes=[1, 99],
        types="DB",
        columns={"Temperature": [20.0, -270.0]},
        gl=None,
        gr=[(1, 2, 1, 0.1)],
    )
    model = pc.ThermalModel.from_esatan_tmd(str(path))
    assert model.tmm.radiative_couplings.get_coupling_value(1, 99) == pytest.approx(0.1)


def _write_chain(path: Path, **options: Any) -> None:
    """1 - 2 - 99, with two parallel conductors between 1 and 2 (0.8 W/K in all)."""
    _write_tmd(
        path,
        nodes=[1, 2, 99],
        types="DDB",
        columns={"Temperature": [20.0, 10.0, -270.0]},
        gl=[(1, 2, 1, 0.5), (2, 1, 2, 0.3), (2, 3, 1, 1.0)],
        gr=[(1, 3, 1, 0.1)],
        **options,
    )


def _warnings() -> list[str]:
    return [r.message for r in pc.log.records(200) if r.level is pc.LogLevel.WARN]


def test_reading_a_file_twice_does_not_add_its_conductors_again(tmp_path: Path) -> None:
    path = tmp_path / "twice.TMD"
    _write_chain(path)
    tm = pc.ThermalModel("twice")
    tm.read_tmd(path)
    tm.read_tmd(path)
    gl, gr = tm.tmm.conductive_couplings, tm.tmm.radiative_couplings
    assert gl.get_coupling_value(1, 2) == pytest.approx(0.8)
    assert gl.get_coupling_value(2, 99) == pytest.approx(1.0)
    assert gr.get_coupling_value(1, 99) == pytest.approx(0.1)


def test_a_file_replaces_the_couplings_of_a_deck_but_not_the_user_s(tmp_path: Path) -> None:
    path = tmp_path / "over.TMD"
    _write_chain(path)
    tm = pc.ThermalModel("over")
    pc.io.ESATANReader(tm).parse_analysis_text(
        "$NODES\nD1, T = 5.0, C = 7.0;\nD2, T = 5.0;\nB99, T = 0.0;\n"
        "$CONDUCTORS\nGL(1,2) = 4.0;\nGR(1,99) = 0.4;\n"
    )
    tm.tmm.conductive_couplings.add_coupling(2, 99, 6.0)
    pc.log.clear_records()
    tm.read_tmd(path)
    gl, gr = tm.tmm.conductive_couplings, tm.tmm.radiative_couplings
    assert gl.get_coupling_value(1, 2) == pytest.approx(0.8)
    assert gr.get_coupling_value(1, 99) == pytest.approx(0.1)
    assert gl.get_coupling_value(2, 99) == pytest.approx(6.0)
    # The nodes stay as they were, and the log says so.
    assert tm.tmm.nodes.get_T(1) == pytest.approx(278.15)
    assert tm.tmm.nodes.get_C(1) == pytest.approx(7.0)
    assert [m for m in _warnings() if m.startswith("TMD")] == [
        "TMD: 3 of 3 nodes of over.TMD are already in the model and keep their type, temperature, "
        "capacity and loads; only their conductors are read: 1, 2, 99"
    ]


def test_new_nodes_are_read_next_to_the_ones_of_the_model(tmp_path: Path) -> None:
    path = tmp_path / "next.TMD"
    _write_chain(path)
    tm = pc.ThermalModel("next")
    tm.tmm.nodes.add_node(pc.tmm.Node(2))
    panel = tm.tmm.nodes.add_submodel("panel")
    tm.tmm.add_nodes(np.array([1]), submodel=panel)
    pc.log.clear_records()
    tm.read_tmd(path)
    assert tm.tmm.nodes.get_T(1) == pytest.approx(293.15)
    assert tm.tmm.nodes.get_T(2) == pytest.approx(0.0)
    assert tm.tmm.conductive_couplings.get_coupling_value(1, 2) == pytest.approx(0.8)
    # Node 1 of the submodel is another node.
    assert ["1 of 3 nodes" in m for m in _warnings()] == [True]


def test_quantities_that_the_file_lacks_are_named(tmp_path: Path) -> None:
    path = tmp_path / "lacks.TMD"
    _write_chain(path, all_columns=(*_ALL_COLUMNS[:1], *_ALL_COLUMNS[2:]))
    pc.log.clear_records()
    _read_python(path)
    assert _warnings() == ["TMD: lacks.TMD does not have C: zero in the new nodes"]


def test_a_file_without_tabs_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "tabs.TMD"
    _write_chain(path)
    with h5py.File(path, "a") as handle:
        del handle["AnalysisSet1"].attrs["TAbs"]
    tm = pc.ThermalModel("tabs")
    with pytest.raises(ValueError, match="has no TAbs"):
        tm.read_tmd(path)
    assert tm.tmm.nodes.num_nodes == 0


def test_the_engine_cannot_be_taken_for_verbose() -> None:
    tm = pc.ThermalModel("engine")
    text: Any = "cpp"
    for read in (tm.read_tmd, tm.tmm.read_tmd, pc.io.ESATANReader(tm).read_tmd):
        with pytest.raises(TypeError, match="verbose must be True or False"):
            read(FIXTURE, text)
    assert tm.tmm.nodes.num_nodes == 0
