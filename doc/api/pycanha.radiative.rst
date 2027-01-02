:mod:`pycanha.radiative` — Ray tracing
======================================

.. currentmodule:: pycanha.radiative

Radiative computations on the geometry, traced on the graphics card. See
:doc:`/user_guide/radiation` for the radiative couplings of a model, which
:class:`RadiativeRetracer` writes in one call.

The other classes give the results of a trace before they become couplings: view
factors, exchange factors and absorbed solar loads. They work on faces, and the
functions of `Faces to nodes`_ bring them to the nodes. Everything here is
re-exported from ``pycanha_core.radiative`` unchanged.

.. code-block:: python

   from pycanha import radiative

   device = radiative.Device.create()
   scene = radiative.RadiativeScene(device, tm.gmm.mesh_parts(), tm.gmm.material_table())

   accumulator = radiative.VfAccumulator(scene)
   scene.accumulate_vf(accumulator, radiative.TraceSettings(rays_per_face=100_000))
   result = accumulator.result()
   result.vf            # scipy.sparse.csr_matrix, one row per face

The matrices hold the upper triangle of the symmetric quantity
:math:`A_i F_{ij}` [m\ :sup:`2`]. The last three columns are not faces: they hold
what goes to space, to inactive faces and to the residue of the trace, at
``space_column_offset``, ``inactive_column_offset`` and ``lost_column_offset``
after the last face.

Device
------

.. autofunction:: is_available

.. autofunction:: enumerate_devices

.. autoclass:: Device
   :members:

.. autoclass:: DeviceInfo
   :members:

Radiative couplings of a model
------------------------------

.. autoclass:: RadiativeRetracer
   :members:

.. autoclass:: RetracerOptions
   :members:

.. autoclass:: RetracerStatistics
   :members:

.. autoclass:: PatternState
   :members:
   :undoc-members:

Scene
-----

.. autoclass:: RadiativeScene
   :members:

.. autoclass:: ScenePart
   :members:

.. autoclass:: MaterialTable
   :members:

.. autoclass:: PartKind
   :members:
   :undoc-members:

Traces
------

.. autoclass:: TraceSettings
   :members:

.. autoclass:: AccumConfig
   :members:

.. autoclass:: TriangulationConfig
   :members:

.. autoclass:: AccumLayout
   :members:
   :undoc-members:

.. autoclass:: TriangulationMode
   :members:
   :undoc-members:

.. autoclass:: Band
   :members:
   :undoc-members:

.. autoclass:: VfAccumulator
   :members:

.. autoclass:: ExchangeAccumulator
   :members:

.. autoclass:: SolarAccumulator
   :members:

.. autoclass:: SolarState
   :members:

.. autofunction:: estimate_memory

.. autoclass:: MemoryEstimate
   :members:

Results
-------

.. autoclass:: VfResult
   :members:

.. autoclass:: ExchangeResult
   :members:

.. autoclass:: SolarResult
   :members:

.. autoclass:: TraceStats
   :members:

Gebhart method
--------------

Exchange factors from view factors, for diffuse surfaces and without tracing
again.

.. autofunction:: gebhart_factors

.. autofunction:: gebhart_node_factors

Faces to nodes
--------------

.. autofunction:: aggregate_nodes

.. autofunction:: aggregate_matrix

.. autofunction:: aggregate_flux

.. autoclass:: AggregateResult
   :members:
