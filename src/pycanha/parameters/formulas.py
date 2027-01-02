"""Formula collection managed by a thermal model."""

from __future__ import annotations

import weakref
from typing import TYPE_CHECKING, Any

import pycanha_core as pcc

from .formula import GeneralFormula

if TYPE_CHECKING:
    from collections.abc import Callable


class _ModelFunction:
    """What the core runs for a general formula: a function that takes the model."""

    def __init__(
        self, formulas: Formulas, update: Callable[[Any], float], name: str | None
    ) -> None:
        # Weak: the formulas own this object.
        self._formulas = weakref.ref(formulas)
        self._update = update
        self.name = name

    def __call__(self) -> float:
        formulas = self._formulas()
        if formulas is None:
            msg = "the formulas no longer exist"
            raise RuntimeError(msg)
        return float(self._update(formulas._get_context()))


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
        """The general formulas, in the order they run. The objects are new each time."""
        # Read from the core instead of being kept here: an entity keeps its
        # model alive where the garbage collector cannot see it, so a list of
        # them inside the model would never let it go.
        return [
            GeneralFormula(formula.entity, name=formula.function.name)
            for formula in self.formulas
            if isinstance(formula, pcc.parameters.CallableFormula)
            and isinstance(formula.function, _ModelFunction)
        ]

    def add_general_formula(
        self,
        entity: pcc.parameters.Entity | str,
        *,
        update: Callable[[Any], float],
        initial_value: float = 0.0,
        name: str | None = None,
    ) -> GeneralFormula:
        """Add a formula that writes to ``entity`` what ``update(model)`` returns."""
        self.add_callable_formula(entity, _ModelFunction(self, update, name))
        formula = self.find(entity)
        if formula is None:
            msg = f"the formula of {entity} was not added"
            raise RuntimeError(msg)
        target = formula.entity
        target.set_value(float(initial_value))
        return GeneralFormula(target, name=name)
