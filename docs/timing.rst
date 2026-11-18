==========================
Timing on mixed partitions
==========================

scut's ordering protects a comparison *within* an input: an input's arms are
adjacent in one array, submitted together, and mostly run on one node, so
whatever the node was doing slows every arm alike (:ref:`invariant 1
<invariants>`). That holds on any partition.

It does not make inputs comparable *with each other* when the partition mixes
CPU types. If input A's arms ran on an AMD EPYC node and input B's on an Intel
Xeon, "A takes twice as long as B" may be the CPU, not the input. And a
binary built for one may not run on the other at all ("illegal instruction").

Find out
========

.. code-block:: bash

   scut doctor        # the "Partitions" table: node counts and features per partition

A partition listed with more than one feature set (``amd,EPYC9534`` and
``cascadelake,intel`` on the same partition) is mixed. The doctor also says
so, as a "node kinds" finding, for each mixed partition your accounts, QOS
and groups may use (by the partition's ``AllowAccounts``, ``AllowQos``,
``AllowGroups`` and their ``Deny`` lists); a feature every kind has, such as
M3's ``r9``, is named once rather than in each kind.

Choose
======

- **Pin one CPU type** when absolute times matter, or when inputs are
  compared with each other. Add the feature to ``[slurm]``; it reaches
  ``sbatch --constraint``:

  .. code-block:: toml

     [slurm]
     partition = "comp"
     constraint = "amd"      # a feature name from `scut doctor`

  Pinning shrinks the pool, so the queue may be slower.

- **Leave it mixed** when only arms are compared within an input. Then
  condition on hardware in the analysis: ``nodes.tsv`` has a ``features``
  column, and ``scut nodes`` warns with the number of inputs whose arms ran on
  different kinds (normally few, since an input's arms mostly share a node).

.. tab-set::
   :sync-group: cluster

   .. tab-item:: DelftBlue
      :sync: delftblue

      Each CPU partition has one kind of node (``compute-p1``, ``compute-p2``),
      so choosing the partition chooses the CPU. No constraint is needed.

   .. tab-item:: Monash M3
      :sync: m3

      M3's partitions mix Intel and AMD nodes, ``comp`` and FIT's ``fitc``
      included, and node features name CPU vendor and model (e.g.
      ``amd,EPYC9534,r9``), which ``--constraint`` selects. Pin one type:
      ``constraint = "Xeon-Gold-6338"`` on ``fitc``, for example
      (:doc:`clusters/m3`). ``scut doctor`` lists a partition's kinds of node
      before a campaign ("node kinds"), and the ``features`` column of ``scut
      nodes`` shows what each run had after one.

``scut nodes`` reads each node's features at report time, with one ``sinfo``
call. Run it on the cluster soon after the campaign, while the nodes are
labelled as they were when the tasks ran.
