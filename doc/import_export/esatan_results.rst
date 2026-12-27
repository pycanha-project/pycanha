ESATAN-TMS results and analysis files
=====================================

Two ESATAN-TMS file types build or fill a TMM. A ``.TMD`` file holds the
results of a run and the network they were computed on. A ``.d`` file holds the
analysis source: the declarative blocks that define the network, and the
imperative blocks that drive it.

Neither is written by pycanha.

.. important::

   Both readers are in active development. The APIs are not stable.


Building a model from a TMD file
--------------------------------

:meth:`~pycanha.ThermalModel.from_esatan_tmd` builds a complete TMM: the nodes
with their temperatures, thermal capacities and heat loads, and both the
conductive and the radiative couplings. The result is solvable.

.. code-block:: python

   import pycanha as pc

   model = pc.ThermalModel.from_esatan_tmd("DISCTR_STEADY.TMD", name="disc")

   print(model.tmm.nodes.num_nodes)
   print(model.tmm.conductive_couplings.get_coupling_value(1000, 1001))

The temperatures stored in the file are the solution of the run that produced
it, and they are loaded as they are.

To read into a model that already exists, use
:meth:`~pycanha.ThermalModel.read_tmd`, or
:meth:`~pycanha.ThermalModel.load_tmd` for the same call returning the model:

.. code-block:: python

   model = pc.ThermalModel("disc")
   model.read_tmd("DISCTR_STEADY.TMD")

A node that the model already has keeps its values, with a warning. A conductor
of the file replaces the coupling that the model has between its two nodes,
unless the user gave it.

Two engines read the same file:

``engine="python"``
   The default. The h5py reader in :class:`~pycanha.io.ESATANReader`. Several
   conductors between the same two nodes are added. A warning names the node
   quantities that the file does not have, which are zero in the model.

``engine="cpp"``
   The reader in the compiled core. It keeps only one of several conductors
   between the same two nodes, and the file must have both GLs and GRs.

Nodes marked inactive in the file are skipped by both engines.


Reading transient results without building a model
--------------------------------------------------

:meth:`~pycanha.tmm.ThermalMathematicalModel.read_tmd_transient` reads the time
dependent results into a named data model inside
:class:`~pycanha.tmm.ThermalData`. It does not create nodes or couplings.

.. code-block:: python

   model = pc.ThermalModel("disc")
   node_numbers = model.tmm.read_tmd_transient("DISCTR_TRANSIENT.TMD", "transient")

   data = model.tmm.thermal_data.models.get_model("transient")
   times = data.T.times                 # time samples [s]
   temperatures = data.T.values         # (n_steps, n_nodes)

The returned list gives the node number of every column, in column order. The
ESATAN-TMS user-defined time dependent constants come with the results, in
their three types:

.. code-block:: python

   constants = data.constants

   constants.real_names
   constants.int_names
   constants.char_names
   constants.times                      # [s]

   constants.real_values                # (n_steps, n_real)
   constants.char_value(step, index)

``model_name`` names the data model. ``overwrite=True`` replaces one that
already exists. ``attributes`` selects what to read, by the names of
``DataModelAttribute``. By default, the temperature, the thermal capacity and the
five heat loads.

Reading only the loads is enough to use them in a solve, from
:doc:`a callback </user_guide/callbacks>`:

.. code-block:: python

   numbers = np.array(
       model.tmm.read_tmd_transient("DISCTR_TRANSIENT.TMD", "loads", attributes=["QI"])
   )
   loads = model.tmm.thermal_data.models.get_model("loads")
   active = np.isin(numbers, model.tmm.nodes.node_numbers())

   def read_loads(ctx):
       values = loads.QI.interpolate(ctx.time)
       ctx.tmm.nodes.set_values(pc.tmm.NodeAttribute.QI, numbers[active], values[active])

   model.callbacks.time_change = read_loads
   model.callbacks.active = True

The columns include the inactive nodes of the file, which the model does not
have; ``active`` leaves them out. ``interpolate`` extrapolates outside the times
of the file, so keep the solve inside them.


Reading an analysis file
------------------------

:class:`~pycanha.io.ESATANReader` parses a ``.d`` file. The declarative blocks
populate the model. The imperative blocks never change it; they can be
translated to Python on a best effort basis.

.. code-block:: python

   from pycanha.io import ESATANReader

   model = pc.ThermalModel()
   reader = ESATANReader(model)
   reader.parse_analysis_file("model.d")

``$LOCALS``, ``$CONSTANTS``, ``$ARRAYS``, ``$NODES`` and ``$CONDUCTORS`` are
processed in that fixed order, whatever order the file uses. Node and conductor
values that are expressions instead of numbers become parameters and formulas,
attached once the whole network exists.

An array of two columns becomes a table of ``model.parameters``, and the
interpolation calls of an expression become calls of that table. (One of more
columns goes to ``model.tmm.thermal_data.tables``.) For a conductivity
``k(2, n)`` given against the temperature,

* ``INTRP1(T1, k, 1)`` and ``NODFN1(T1, k, 1)`` are the table at ``T1``;
* ``CNDFN1(T1, T2, k, 1)`` is the table at the mean of ``T1`` and ``T2``.

The last argument is the order of the interpolation. Only order 1 (linear) is
read. The nearest value is taken outside the data. The table keeps the
temperatures in the deck's scale, as they are in the array.

What the reader makes of some particular cases:

* An expression that it cannot read, such as a call of a function of the deck,
  leaves the value at zero, or at the sum of the numeric conductors of the same
  pair. One error record gives their number and names the first ones.
* The temperature of a diffusive node is an initial value, also when an
  expression gives it: the expression is evaluated once. The one of a boundary
  node becomes a formula.
* A node without a temperature starts at 0 in the deck's scale, with a warning.
* An inactive node (``X``) and the conductors that reach it are left out of the
  model. An expression may still read the values the deck gives for it.
* A value given as undefined (``ALP = U``) is left as if the deck did not give
  it.

The model's temperatures are in kelvin. ``temperature_units`` gives the scale
of the deck's, which is set by its ``TABS``, the offset to kelvin:

.. code-block:: python

   reader.parse_analysis_file("model.d")                           # TABS of the deck
   reader.parse_analysis_file("model.d", temperature_units="K")    # or "C", or an offset

With the default ``"auto"``, the reader takes the ``TABS`` the deck sets, or
273.15 (Celsius) when it sets none. A deck that sets ``TABS`` more than once,
for instance in two ``IF`` branches of ``$EXECUTION``, raises: the reader does
not follow the branches, so pass the scale. An explicit scale wins over the
deck's ``TABS``, with a warning when they differ. The scale applies to node
temperatures, to ``Tn`` and ``TABS`` inside expressions and to temperature
formulas. Literals with a unit (``72.5[K]``, ``-270[C]``) and the literal node
temperatures of ``$MODEL name, TEMP = K`` are taken in their own unit;
Fahrenheit and Rankine raise. A ``STEFAN`` different from the solvers' value is
a warning.

The statements of ``$SUBROUTINES``, ``$INITIAL``, ``$EXECUTION``,
``$VARIABLES1`` and ``$VARIABLES2`` are not applied to the model, with a warning
that gives their number. ``emit_python_script=True`` translates them to Python
and writes the result next to the source file. ``$EVENTS`` and ``$OUTPUTS`` are
only kept as text.

.. code-block:: python

   reader.parse_analysis_file("model.d", emit_python_script=True)

Submodels and supernodes raise :class:`~pycanha.io.esatan.errors.EsatanParseError`.


Reading a part of an analysis file
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

``only`` names the parts to read: ``"constants"``, ``"arrays"``, ``"nodes"``,
``"GL"`` and ``"GR"``. The constants and the arrays always come with the nodes
and the conductors, whose expressions use them:

.. code-block:: python

   reader.parse_analysis_file("model.d", only="nodes")
   reader.parse_analysis_file("model.d", only=("nodes", "GL"))

A file with the contents of one block, such as the ones that a ``.d`` file
includes, has a method of its own. It may have the keyword of the block or not:

.. code-block:: python

   reader = ESATANReader(model, temperature_units="K")
   reader.parse_locals_file("model.LOCALS.data")
   reader.parse_constants_file("model.CONSTANTS.data")
   reader.parse_arrays_file("model.ARRAYS.data")
   reader.parse_nodes_file("model.NODES.data")
   reader.parse_conductors_file("model.CONDUCTORS.data", conductor_type="GL")

These files do not say the scale of their temperatures, so give it to the reader
when it is not Celsius. The expressions are read at the end of each call, so
follow that order: what an expression names must be in the model by then. The
conductors of several calls add up, as those of one block do.

The same methods without ``_file`` take a string, and
:meth:`~pycanha.io.ESATANReader.parse_analysis_text` takes one with several
blocks:

.. code-block:: python

   reader.parse_constants("$REAL\n  k = 0.5;\n")
   reader.parse_conductors("GL(1,2) = k * 2;")
   reader.parse_analysis_text("$NODES\nD7, T = 20.0;\n$CONDUCTORS\nGL(1,7) = 0.3;\n")

Three accessors expose what the last parse produced: ``reader.locals``,
``reader.arrays`` and ``reader.block_texts``, the last holding the raw text of
every block found.
