"""Formula collection managed by a thermal model."""

from __future__ import annotations

import weakref
from typing import TYPE_CHECKING

import pycanha_core as pcc

from .formula import GeneralFormula

if TYPE_CHECKING:
    from collections.abc import Callable


class Formulas(pcc.parameters.Formulas):
    def __init__(
        self,
        network: pcc.tmm.ThermalNetwork | None = None,
        parameters: pcc.parameters.Parameters | None = None,
    ) -> None:
        if (network is None) != (parameters is None):
            msg = "network and parameters must be provided together"
            raise ValueError(msg)

        if network is None:
            super().__init__()
        elif parameters is None:
            msg = "network and parameters must be provided together"
            raise ValueError(msg)
        else:
            super().__init__(network, parameters)

        self._general_formulas: list[GeneralFormula] = []
        self._context: weakref.ref[object] | None = None

    def _bind_model(self, context: object) -> None:
        # Weak: the formulas belong to the model.
        self._context = weakref.ref(context)

    def _get_context(self) -> object:
        context = self._context() if self._context is not None else None
        if context is None:
            msg = "formulas are not bound to a model"
            raise RuntimeError(msg)
        return context

    @property
    def general_formulas(self) -> list[GeneralFormula]:
        return [formula for formula in self._general_formulas if formula.entity in self]

    def add_general_formula(
        self,
        entity: pcc.parameters.Entity | str,
        *,
        update: Callable[[object], float],
        initial_value: float = 0.0,
        name: str | None = None,
    ) -> GeneralFormula:
        """Add a formula that writes to ``entity`` what ``update(model)`` returns."""
        formulas = weakref.ref(self)

        def run() -> float:
            owner = formulas()
            if owner is None:
                msg = "the formulas no longer exist"
                raise RuntimeError(msg)
            return float(update(owner._get_context()))

        self.add_callable_formula(entity, run)
        formula = self.find(entity)
        if formula is None:
            msg = f"the formula of {entity} was not added"
            raise RuntimeError(msg)
        target = formula.entity
        target.set_value(float(initial_value))
        general_formula = GeneralFormula(self, target, name=name)
        self._general_formulas = [*self.general_formulas, general_formula]
        return general_formula
