"""Top-level Thermal Mathematical Model."""

from __future__ import annotations

from typing import TYPE_CHECKING, Self

import pycanha_core as pcc

from pycanha.io import ESATANReader
from pycanha.io.esatan.flattening import flat_tmd_numbers
from pycanha.parameters.formulas import Formulas
from pycanha.parameters.parameters import Parameters
from pycanha.tmm.conductivecouplings import ConductiveCouplings
from pycanha.tmm.nodes import Nodes
from pycanha.tmm.radiativecouplings import RadiativeCouplings
from pycanha.tmm.thermaldata import ThermalData
from pycanha.tmm.thermalnetwork import ThermalNetwork

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path


def _data_attribute(item: pcc.tmm.DataModelAttribute | str) -> pcc.tmm.DataModelAttribute:
    if not isinstance(item, str):
        return item
    names = pcc.tmm.DataModelAttribute.__members__
    if item not in names:
        msg = f"{item!r} is not an attribute of the thermal data: {', '.join(names)}"
        raise ValueError(msg)
    return names[item]


class ThermalMathematicalModel(pcc.tmm.ThermalMathematicalModel):
    def __init__(
        self,
        name: str = "",
        nodes: Nodes | None = None,
        conductive: ConductiveCouplings | None = None,
        radiative: RadiativeCouplings | None = None,
        parameters: Parameters | None = None,
        formulas: Formulas | None = None,
        thermal_data: ThermalData | None = None,
    ) -> None:
        if nodes is None and (conductive is not None or radiative is not None):
            msg = "nodes must be provided when reusing coupling containers"
            raise ValueError(msg)

        nodes = nodes if nodes is not None else Nodes()
        conductive = conductive if conductive is not None else ConductiveCouplings(nodes)
        radiative = radiative if radiative is not None else RadiativeCouplings(nodes)
        parameters = parameters if parameters is not None else Parameters()
        network = ThermalNetwork(nodes, conductive, radiative)
        formulas = formulas if formulas is not None else Formulas(network, parameters)
        thermal_data = thermal_data if thermal_data is not None else ThermalData(network)

        if hasattr(conductive, "_nodes") and conductive._nodes is not nodes:
            msg = "conductive couplings must reference the same nodes container"
            raise ValueError(msg)
        if hasattr(radiative, "_nodes") and radiative._nodes is not nodes:
            msg = "radiative couplings must reference the same nodes container"
            raise ValueError(msg)

        self._nodes = nodes
        self._conductive = conductive
        self._radiative = radiative
        self._network = network
        self._parameters = parameters
        self._formulas = formulas
        self._thermal_data = thermal_data

        formulas.associate(network, parameters)
        thermal_data.associate(network)

        super().__init__(
            name,
            network,
            parameters,
            formulas,
            thermal_data,
        )

        self._root_model: object = self
        self._formulas._bind_model(self)

    # The compiled base declares these as returning the pycanha-core classes.
    # They are the objects handed to its constructor, so a caller always gets
    # the pycanha subclass.
    @property
    def parameters(self) -> Parameters:
        return self._parameters

    @property
    def formulas(self) -> Formulas:
        return self._formulas

    def _set_root_model(self, root_model: object) -> None:
        self._root_model = root_model
        self._formulas._bind_model(root_model)

    def read_tmd(
        self,
        filepath: str | Path,
        verbose: bool = False,
        *,
        engine: str = "python",
        flatten: Mapping[str, int] | None = None,
    ) -> None:
        """Read the network of a ``.TMD`` file: see :meth:`pycanha.io.ESATANReader.read_tmd`."""
        ESATANReader(self).read_tmd(filepath, verbose, engine=engine, flatten=flatten)

    def load_tmd(
        self,
        filepath: str | Path,
        *,
        engine: str = "python",
        verbose: bool = False,
    ) -> Self:
        self.read_tmd(filepath, engine=engine, verbose=verbose)
        return self

    def read_tmd_transient(
        self,
        filepath: str | Path,
        model_name: str = "transient",
        *,
        overwrite: bool = False,
        attributes: Sequence[pcc.tmm.DataModelAttribute | str] | None = None,
        flatten: Mapping[str, int] | None = None,
    ) -> list[int]:
        """Read ESATAN TMD transient results into a named DataModel.

        ``attributes`` are members of ``DataModelAttribute`` or their names:
        ``["QI", "QR"]`` reads two heat loads and nothing else.  By default, the
        temperature, the thermal capacity and the five heat loads.

        A file with nodes in submodels needs ``flatten``, as in
        :meth:`pycanha.io.ESATANReader.parse_analysis_file`.

        Returns the list of node numbers found in the file.
        """
        path, thermal_data = str(filepath), self.thermal_data
        flat_numbers = flat_tmd_numbers(path, flatten)
        if attributes is None:
            numbers = pcc.tmm.read_tmd_transient(path, thermal_data, model_name, overwrite)
        else:
            # A text alone is one name, not a sequence of letters.
            given = [attributes] if isinstance(attributes, str) else attributes
            members = [_data_attribute(item) for item in given]
            numbers = pcc.tmm.read_tmd_transient(path, thermal_data, model_name, overwrite, members)
        if flat_numbers is not None:
            numbers = flat_numbers.tolist()
            thermal_data.models.get_model(model_name).set_node_numbers(numbers)
        return numbers

    @classmethod
    def from_esatan_tmd(
        cls,
        filepath: str | Path,
        name: str = "",
        *,
        engine: str = "python",
        verbose: bool = False,
    ) -> Self:
        model = cls(name=name)
        return model.load_tmd(filepath, engine=engine, verbose=verbose)
