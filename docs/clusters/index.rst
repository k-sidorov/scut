========
Clusters
========

What scut depends on, for each cluster it has been used on: one page per
cluster, facts only, each with its source. How scut uses each fact is on
:doc:`../slurm`, so that page holds what is true everywhere and these hold
what differs.

.. toctree::
   :maxdepth: 1

   delftblue
   m3

Every page answers the same questions under the same headings, so two
clusters can be compared side by side:

- **Nodes and CPUs**: partitions, whether one partition mixes CPU types, how
  to select one, hyper-threading.
- **Accounts, QOS and limits**: whether ``--account`` is needed, which QOS
  jobs run under, the submit, running and wall-time limits and which level of
  Slurm's hierarchy sets them, ``MaxArraySize``.
- **Software**: the system ``python3``, which the wrapper runs under and
  which must be 3.9 or newer.
- **Storage**: home, project, scratch and per-job local disk; their sizes,
  backups, and whether compute nodes see them.
- **Rules and behaviour**: what the login nodes may be used for, what
  ``sbatch`` insists on, Slurm mail, network on compute nodes, the
  scheduler's settings, accounting tools.

Each fact names its source: a documentation page with the date it was read,
or the person who checked it on the machine, with the date. **Unconfirmed**
marks what the documentation does not state, or states inconsistently.

.. _new-cluster:

Is your cluster not here?
=========================

scut does not need a page to run on your cluster: it reads its limits from
Slurm itself, and ``scut doctor`` says what it found. A page is for the next
person, and for the facts ``scut doctor`` cannot ask Slurm about (storage,
login-node rules, mail).

#. **Install scut and run the doctor** (:doc:`../install`):

   .. code-block:: bash

      scut doctor                       # read it: anything to do, or "unknown"?
      scut doctor --json > doctor.json

   It only asks questions; it submits nothing and writes nothing but its
   output. If it reports something you did not expect, see
   :doc:`../troubleshooting`.

#. **Send it.** The least you can do, and already useful: open an issue on
   `GitHub <https://github.com/k-sidorov/scut/issues/new>`__ titled
   "Cluster: <name>", with ``doctor.json`` attached and a link to the
   cluster's user documentation. ``doctor.json`` names your user and account
   and lists the cluster's partitions and QOS, and under ``raw`` it keeps
   what each Slurm command printed, unparsed: that is what lets scut be
   tested against your cluster's real output. If any of that may not be
   shared, remove it first, or send the file privately.

#. **Or write the page yourself**, in a pull request:

   - Copy ``docs/clusters/m3.rst`` to ``docs/clusters/<name>.rst`` and add it
     to the list above. Keep the headings and the order of the facts. Write
     "Not stated" for what the documentation does not say, and
     **Unconfirmed** for what it says but nobody has checked.
   - Take each fact from the cluster's documentation, with a link and the
     date you read it, or from the machine, with your name and the date.
     ``scut doctor`` answers most of the "Accounts, QOS and limits" section.
   - Add your cluster's ``-D`` values as a tab on :doc:`../variables`. If
     installing differs (a ``module load`` for Python, a small home
     directory), add a tab on :doc:`../install` too.
   - If your cluster's limits made scut behave in a way the existing tests
     do not cover, add its Slurm outputs as fixtures in ``tests/fixtures/qos``
     (that directory's README says which query makes each file).

When someone confirms a fact on the machine, replace "Unconfirmed" with
"confirmed by <name>, <date>".
