Radiative couplings from the geometry
=====================================

:class:`~pycanha.radiative.RadiativeRetracer` traces rays from the faces of the
Geometrical Mathematical Model (GMM) and writes the radiative couplings
[m\ :sup:`2`] into the Thermal Mathematical Model (TMM). When the emissivity of a
coating is a table against temperature, it traces again while a solver runs, so
the couplings follow the temperatures.

The trace covers the infrared band. Solar, albedo and Earth IR heat loads are
not changed.

Requirements
------------

The rays are traced on the graphics card: Vulkan with ray queries on Windows and
Linux, Metal on macOS (GPU family Apple9 or newer).
:func:`~pycanha.radiative.is_available` tells whether the machine has one that
works.

The TMM needs a node for every number on a radiatively active side, and a node
for space. The nodes can come from :meth:`~pycanha.ThermalModel.build_tmm_from_gmm`,
from a file, or be added one by one. Space is usually a boundary node:

.. code-block:: python

   import pycanha as pc

   space = pc.tmm.Node(99)
   space.type = pc.tmm.NodeType.BOUNDARY
   space.T = 3.0                                # [K]
   tm.tmm.add_node(space)

Computing the couplings
-----------------------

.. code-block:: python

   device = pc.radiative.Device.create()
   retracer = pc.radiative.RadiativeRetracer(device, tm.gmm, tm.tmm, space_node=99)
   retracer.initialize()

``initialize()`` traces the geometry, adds the couplings between the nodes that
see each other, directly or through reflections, and writes their values. The
model can then be solved with any solver.

The geometry is read when the retracer is made. After a change of shape,
position or thermo-optical properties, make a new one.

Rays and noise
--------------

The couplings are statistical. Four times more rays halve the noise:

.. code-block:: python

   options = pc.radiative.RetracerOptions()
   options.trace.rays_per_face = 100_000        # 10 000 by default
   options.trace.seed = 1

   retracer = pc.radiative.RadiativeRetracer(device, tm.gmm, tm.tmm, 99, options)

The same seed gives the same rays. To see how much the noise matters in a model,
solve it with two seeds and compare the temperatures. The nodes most affected are
those with little conduction that see the rest of the model through a small
opening.

:meth:`~pycanha.radiative.RadiativeRetracer.statistics` sums up the last trace:

.. code-block:: python

   s = retracer.statistics()
   s.space_total        # couplings to space [m^2]
   s.inactive_total     # absorbed by faces that do not radiate [m^2], not in the model
   s.intra_node_total   # between faces of the same node [m^2], not in the model

Couplings that are already in the model
---------------------------------------

Radiative couplings set by hand or read from a file keep their value.
``options.existing.values`` changes that. To replace the couplings of a file by
the ones of the trace:

.. code-block:: python

   options.existing.values = pc.tmm.ExistingValues.REPLACE_ALL

Couplings between nodes that no ray connects stay in both cases, such as the
ones between the layers of an MLI blanket.

.. _emissivity-against-temperature:

Emissivity against temperature
------------------------------

A table of ``tm.tmm.parameters`` gives the emissivity, and the coating names it:

.. code-block:: python

   tm.tmm.parameters.add_table("eps_al", [4.2, 78.0, 300.0], [0.018, 0.023, 0.05])
   aluminium.emissivity_ir_table = "eps_al"

Each face takes the emissivity at the temperature of its own node. Beyond its
ends the table keeps the end values. Only the retracer reads the table:
``emissivity_ir`` is still the value for everything else, such as
``tm.gmm.plot(scalars="emissivity")``.

At every point of the table, the emissivity plus the specular reflectance and the
transmissivity in the infrared cannot exceed 1. ``initialize()`` raises
``ValueError`` otherwise.

In a model read from a file, the shells with the same coating share one object.
Naming the table on one of them is enough:

.. code-block:: python

   mesh = tm.gmm.get_item("shield 1").thermal_mesh
   mesh.side1_optical.emissivity_ir_table = "eps_al"

The retracer has to be attached to the solver, which then traces when the
temperatures change:

.. code-block:: python

   retracer = pc.radiative.RadiativeRetracer(device, tm.gmm, tm.tmm, 99, options)
   retracer.initialize()

   solver = tm.solvers.steady.steady_state
   solver.max_iterations = 50
   solver.set_retracer(retracer)
   solver.initialize()
   solver.solve()

   solver.report().retraces

:class:`~pycanha.solvers.transient.CrankNicolson` takes a retracer in the same
way. Some points to consider:

* **Time.** By default any change of temperature traces again.
  ``options.retrace_dT = 0.5`` waits until a node has moved 0.5 K, which saves
  most of the traces of a transient.
* **Tolerance.** Each trace changes the couplings slightly, so a very small
  ``tolerance`` is never met. The default is adequate.
* **Steep tables.** An emissivity that changes much within a few kelvin can make
  the iterations oscillate. The solvers damp them by default, see
  :ref:`relaxation`.
* **Formulas.** A formula on a radiative coupling runs after the retracer, and its
  value is the one used.

Example: radiation shields
--------------------------

Three aluminium shields separate a panel at 300 K from a cold plate that
dissipates 0.1 W. They open towards space, and their emissivity falls when they
are cold: 0.05 at 300 K and 0.023 at 78 K. The model is solved twice, with the
value at 300 K and with the table.

.. code-block:: python

   import numpy as np

   import pycanha as pc
   import pycanha.tmm as pm
   from pycanha import gmm, radiative

   SPACE = 99


   def shields(with_table: bool) -> pc.ThermalModel:
       tm = pc.ThermalModel("shields")
       black = gmm.OpticalMaterial("black", 0.9, 0.9)
       # IR emissivity, specular and transmitted parts, then the same three in the solar band
       aluminium = gmm.OpticalMaterial("aluminium", [0.05, 0.85, 0.0, 0.1, 0.8, 0.0])
       if with_table:
           tm.tmm.parameters.add_table("eps_al", [4.2, 78.0, 300.0], [0.018, 0.023, 0.05])
           aluminium.emissivity_ir_table = "eps_al"

       # One panel per node, hinged along y, each more inclined than the one below
       panels = [  # node, name, inclination [deg], lower side, upper side
           (1, "warm panel", 0.0, None, black),
           (2, "shield 1", 8.0, aluminium, aluminium),
           (3, "shield 2", 16.0, aluminium, aluminium),
           (4, "shield 3", 24.0, aluminium, aluminium),
           (5, "cold plate", 32.0, aluminium, black),
       ]
       for node, name, inclination, below, above in panels:
           z = 0.06 * (node - 1)
           rise = np.tan(np.radians(inclination))
           mesh = gmm.ThermalMesh()
           mesh.side1_optical, mesh.side2_optical = above, below
           mesh.radiative_active_side = gmm.ActiveSide.BOTH if below else gmm.ActiveSide.SIDE1
           mesh.node1_start = mesh.node2_start = node
           corners = (0.0, 0.0, z), (1.0, 0.0, z + rise), (0.0, 1.0, z)
           tm.gmm.add(gmm.GeometryItem(name, gmm.Rectangle(*corners), mesh))

           tm.tmm.add_node(pm.Node(node))
           tm.tmm.nodes.set_T(node, 300.0)

       tm.tmm.nodes.set_type(1, pm.NodeType.BOUNDARY)  # the warm panel stays at 300 K
       tm.tmm.nodes.set_qi(5, 0.1)  # dissipation of the cold plate [W]

       space = pm.Node(SPACE)
       space.type = pm.NodeType.BOUNDARY
       space.T = 3.0
       tm.tmm.add_node(space)
       return tm


   def solve(tm: pc.ThermalModel) -> None:
       options = radiative.RetracerOptions()
       options.trace.rays_per_face = 100_000
       device = radiative.Device.create()
       retracer = radiative.RadiativeRetracer(device, tm.gmm, tm.tmm, SPACE, options)
       retracer.initialize()

       solver = tm.solvers.steady.steady_state
       solver.max_iterations = 50
       solver.set_retracer(retracer)
       solver.initialize()
       solver.solve()


   for with_table in (False, True):
       tm = shields(with_table)
       solve(tm)
       print([round(tm.tmm.nodes.get_T(node), 1) for node in range(1, 6)])

The temperatures [K] are:

.. list-table::
   :header-rows: 1
   :widths: 30 35 35

   * - Node
     - Emissivity 0.05
     - Emissivity from the table
   * - Shield 1
     - 237.0
     - 236.7
   * - Shield 2
     - 111.3
     - 107.0
   * - Shield 3
     - 52.4
     - 43.4
   * - Cold plate
     - 35.7
     - 35.7

.. figure:: /_static/radiation_shields.png
   :alt: Five stacked panels that open to one side, colored by temperature from
         300 K at the bottom to 36 K at the top.

   Temperatures with the table.

The value at 300 K is too high for the colder shields, and leaves the third one
9 K too warm. The temperature of the cold plate depends almost only on its
dissipation and its black side, which faces space.
