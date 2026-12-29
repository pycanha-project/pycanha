:mod:`pycanha_core` — Compiled backend
======================================

.. currentmodule:: pycanha_core

The compiled C++ backend. Its classes are the base classes of the pycanha ones.
This page covers the top-level utilities. The submodule pages hold the class
reference.

Logging is re-exported from :mod:`pycanha.log`, so user code does not need to
import this package directly; see that page for the reference.

Utilities
---------

.. autofunction:: pycanha_core.print_package_info

.. autofunction:: pycanha_core.set_threads

.. autofunction:: pycanha_core.set_solver_threads

.. autofunction:: pycanha_core.set_application_threads

.. autofunction:: pycanha_core.solver_threads

.. autofunction:: pycanha_core.application_threads

.. autofunction:: pycanha_core.physical_cores
