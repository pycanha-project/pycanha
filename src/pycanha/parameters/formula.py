"""Formula types linking parameters to thermal entities."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pycanha_core as pcc

if TYPE_CHECKING:
    from .formulas import Formulas

# These add nothing on top of the pycanha-core versions, so they are
# re-exported rather than subclassed: an object handed back by the core is then
# already an instance of the ``pycanha.parameters`` name, which an empty
# subclass would not be.
CallableFormula = pcc.parameters.CallableFormula
DerivativeParameterRegistry = pcc.parameters.DerivativeParameterRegistry
ExpressionFormula = pcc.parameters.ExpressionFormula
FailedFormula = pcc.parameters.FailedFormula
Formula = pcc.parameters.Formula
FormulaDependencies = pcc.parameters.FormulaDependencies
FormulaIterator = pcc.parameters.FormulaIterator
FormulaKind = pcc.parameters.FormulaKind
FormulaTemplate = pcc.parameters.FormulaTemplate
GeneratedFormula = pcc.parameters.GeneratedFormula
GenerationReport = pcc.parameters.GenerationReport
NodeSlot = pcc.parameters.NodeSlot
NumberSlot = pcc.parameters.NumberSlot
Origin = pcc.parameters.Origin
OriginRank = pcc.parameters.OriginRank
may_overwrite = pcc.parameters.may_overwrite
rank = pcc.parameters.rank


class GeneralFormula:
    """A Python function of the model that writes one entity.

    It is a callable formula of the core with a name: the function takes the
    model the formulas belong to, runs at its place in the insertion order, and
    what it returns is written to the entity.
    """

    def __init__(
        self,
        formulas: Formulas,
        entity: pcc.parameters.Entity,
        name: str | None = None,
    ) -> None:
        self._formulas = formulas
        self._entity = entity
        self.name = name if name is not None else entity.string_representation()

    @property
    def entity(self) -> pcc.parameters.Entity:
        return self._entity

    def get_value(self) -> float:
        """The last value written."""
        return self._entity.get_value()

    def __repr__(self) -> str:
        return f"<GeneralFormula {self.name} -> {self._entity.string_representation()}>"
