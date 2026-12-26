"""Named parameter storage."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, overload

import numpy as np
import pycanha_core as pcc

if TYPE_CHECKING:
    import numpy.typing as npt

Table = pcc.parameters.Table
TableGeneration = pcc.parameters.TableGeneration
TableRange = pcc.parameters.TableRange

LookupTable1D = pcc.tmm.LookupTable1D
InterpolationMethod = pcc.tmm.InterpolationMethod
ExtrapolationMethod = pcc.tmm.ExtrapolationMethod


def _as_1d(values: npt.ArrayLike) -> npt.NDArray[np.float64]:
    array = np.ascontiguousarray(values, dtype=np.float64)
    if array.ndim != 1:
        msg = f"expected a 1-D sequence, got shape {array.shape}"
        raise ValueError(msg)
    return array


class Parameters(pcc.parameters.Parameters):
    def __init__(self) -> None:
        super().__init__()

    @overload
    def add_table(
        self, name: str, lookup_table: pcc.tmm.LookupTable1D, evaluated_at: str = ""
    ) -> None: ...

    @overload
    def add_table(
        self,
        name: str,
        x: npt.ArrayLike,
        y: npt.ArrayLike,
        *,
        interpolation: pcc.tmm.InterpolationMethod = InterpolationMethod.LINEAR,
        extrapolation: pcc.tmm.ExtrapolationMethod = ExtrapolationMethod.CONSTANT,
        evaluated_at: str = "",
    ) -> None: ...

    def add_table(self, name: str, *args: Any, **kwargs: Any) -> None:
        """Add a table, which formulas then call as ``name(argument)``.

        It is given by its points, as any two sequences of numbers, or by a
        :class:`~pycanha_core.tmm.LookupTable1D`.

        With ``evaluated_at`` (a parameter, usually ``"time"``) the table is
        looked up at that parameter every time the formulas are applied, and its
        value is a parameter with the table's name.

        Tables and parameters share their names, whatever the case. Raises
        ``ValueError`` for a name that is taken or reserved.
        """
        if "lookup_table" in kwargs or (args and isinstance(args[0], LookupTable1D)):
            super().add_table(name, *args, **kwargs)
        else:
            self._add_table_from_points(name, *args, **kwargs)

    def _add_table_from_points(
        self,
        name: str,
        x: npt.ArrayLike,
        y: npt.ArrayLike,
        *,
        interpolation: pcc.tmm.InterpolationMethod = InterpolationMethod.LINEAR,
        extrapolation: pcc.tmm.ExtrapolationMethod = ExtrapolationMethod.CONSTANT,
        evaluated_at: str = "",
    ) -> None:
        table = LookupTable1D(_as_1d(x), _as_1d(y), interpolation, extrapolation)
        super().add_table(name, table, evaluated_at)
