=======
Install
=======

scut is installed once per machine, into your own account: no root, no
system packages, nothing to ask the HPC staff for. `uv
<https://docs.astral.sh/uv/>`__ is the only prerequisite, and it installs
into your home directory too:

.. code-block:: bash

   curl -LsSf https://astral.sh/uv/install.sh | sh     # once; puts uv in ~/.local/bin
   uv tool install git+ssh://<host>/scut               # scut, in its own environment
   scut --version
   scut doctor                                         # what scut makes of this machine

Two things differ per cluster: **where uv keeps its files**, which matters
where the home directory is small, and **which python3 the wrapper runs
under**. scut starts every task through ``wrap.py`` under a *system* python3
(the first ``python3`` on ``PATH`` that is not scut's own environment), and
that Python must be 3.9 or newer. ``scut build`` refuses an older one, and
``scut doctor`` shows which one it would pick.

.. tab-set::
   :sync-group: cluster

   .. tab-item:: DelftBlue
      :sync: delftblue

      **Home** is 30 GB (`policies
      <https://doc.dhpc.tudelft.nl/delftblue/DHPC-Policies/>`__), enough for
      uv's defaults (``~/.local/share/uv``, ``~/.cache/uv``).

      **Python.** The system ``python3`` is 3.6.8 (`DelftBlue Python
      <https://doc.dhpc.tudelft.nl/delftblue/Python/>`__), too old for the
      wrapper. Load a newer one from the software stack before ``scut
      build``; since the 2026 stack the architecture has to be named:

      .. code-block:: bash

         module load 2026 cpu python
         python3 --version          # 3.13 in the 2026 stack
         scut doctor                # "wrapper python3" should now say ok

      The module's Python lives on the shared software filesystem, so the
      compute nodes see the same path that ``tasks.json`` records.

   .. tab-item:: Monash M3
      :sync: m3

      **Home** is 15 GB soft, 20 GB hard (`storage quotas
      <https://docs.erc.monash.edu/Compute/HPC/M3/Files/StorageQuotas/>`__),
      and a week over the soft limit blocks writes. Keep uv's cache and tools
      in your project directory instead (``nq46`` stands for your project
      ID):

      .. code-block:: bash

         # in ~/.bashrc, before uv is used
         export UV_CACHE_DIR=/projects/nq46/$USER/uv-cache
         export UV_TOOL_DIR=/projects/nq46/$USER/uv-tools
         export UV_PYTHON_INSTALL_DIR=/projects/nq46/$USER/uv-python

      ``wrap.py`` then lives under ``/projects``, which ``scut doctor``
      reports as "not under $HOME"; that is fine as long as the compute nodes
      mount ``/projects``, which they are expected to (unconfirmed, see
      :doc:`clusters/m3`).

      **Python.** M3's documentation says the OS ``/usr/bin/python3`` "should
      be sufficient" (`M3 Python
      <https://docs.erc.monash.edu/Compute/HPC/M3/Software/Python/>`__) but
      does not give its version. Run ``scut doctor``: if "wrapper python3" is
      below 3.9, load a newer Python with ``module avail python`` / ``module
      load`` and check again.

Updating
========

.. code-block:: bash

   uv tool upgrade scut

A campaign records the scut and wrapper it was built with. If ``wrap.py``
changes under a campaign that is still running, its runs halt rather than run
against a different wrapper; see "Halted campaigns" in ``scut agent-help``.
