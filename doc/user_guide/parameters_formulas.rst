Parameters and formulas
=======================

The parameter and formula system links model quantities to named values, so a
sweep or a sensitivity study changes one number instead of many.

.. important::

   This system is in active development. The API described here is not stable
   and will change.

Concepts
--------

**Parameter**
   A named value. It can be changed between solver calls.

**Entity**
   A handle to one scalar quantity in the model, a node attribute or a coupling
   value.

**Formula**
   A rule that gives the value of an entity: an expression, a number or a Python
   function.

.. note::

   A solver applies the formulas: ``initialize()`` compiles them and ``solve()``
   evaluates them before every linear solve. Call
   ``tmm.formulas.apply_formulas()`` to propagate a parameter change into the
   model without solving.

Creating entities
-----------------

.. code-block:: python

   qi_entity = tmm.entities.internal_heat(1)          # internal heat load of node 1
   g_entity = tmm.entities.conductive_coupling(1, 2)
   r_entity = tmm.entities.radiative_coupling(2, 3)

:class:`~pycanha_core.tmm.EntitiesHelper` covers every node attribute:
``temperature``, ``capacity``, ``internal_heat``, ``solar_heat``,
``albedo_heat``, ``earth_ir`` and ``other_heat``, all taking a node number.
``attribute(token, node_num)`` takes the attribute token directly.

Each entity has ``get_value()`` and ``set_value()`` to read and write the model
quantity directly, and ``string_representation()`` for its label.

.. note::

   Entities also have a text form, ``"QI1"`` for the internal heat load of node
   1 and ``"GL(1, 2)"`` for a conductive coupling. That spelling is inherited
   from ESATAN-TMS. It may change, and other input languages may be added, so
   prefer the typed accessors above. ``add_formula`` currently takes the text
   form.

Linking parameters to entities
------------------------------

.. code-block:: python

   tmm.parameters.add_parameter("k", 1.0)
   tmm.formulas.add_formula("GL(1,2)", "k")

The second argument is an expression, which can also read entities:
``"2.0*k + 0.1*T1"``. An entity has one formula at most. ``add_formula`` raises
``ValueError`` when it already has one, and ``remove_formula`` removes it.

Sweeping a parameter
--------------------

.. code-block:: python

   import numpy as np

   solver = tm.solvers.steady.steady_state
   solver.initialize()

   k_values = np.linspace(0.5, 10.0, 50)
   temperatures = []

   for k in k_values:
       tmm.parameters.set_parameter("k", k)
       solver.solve()
       temperatures.append(tmm.nodes.get_T(1))

   solver.deinitialize()

Fixed values
------------

A number in place of the expression holds an entity at a constant:

.. code-block:: python

   tmm.formulas.add_formula("QI1", 42.0)

Tables
------

A table is a function of one variable given by its points. Formulas call it by
its name, with any expression as its argument:

.. code-block:: python

   # Conductivity [W/(m K)] against temperature [K]
   tmm.parameters.add_table("k_al", [200.0, 300.0, 400.0], [150.0, 165.0, 172.0])
   tmm.formulas.add_formula("GL(1,2)", "0.02 * k_al((T1 + T2) / 2)")

With ``evaluated_at="time"`` the table is looked up at the simulation time, and
formulas read its value as a parameter:

.. code-block:: python

   tmm.parameters.add_table("dissipation", [0.0, 3600.0], [0.0, 50.0], evaluated_at="time")
   tmm.formulas.add_formula("QI1", "dissipation")

``interpolation`` and ``extrapolation`` choose how a table goes between its
points and beyond them. By default it is linear between them and keeps the end
values outside.

Python functions
----------------

``add_general_formula`` writes what a Python function returns. The function takes
the model:

.. code-block:: python

   def heater(model):
       return 10.0 if model.tmm.nodes.get_T(1) < 293.15 else 0.0

   tmm.formulas.add_general_formula("QI1", update=heater)

Order
-----

Formulas run in the order they were added. A formula that reads an entity written
by a later formula reads its previous value. ``move_formula`` and ``move_formula_to_end`` change the order.
