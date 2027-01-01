=======
Install
=======

scut is installed once per machine, into your own account: no root, no
system packages, nothing to ask the HPC staff for. `uv
<https://docs.astral.sh/uv/>`__ is the only prerequisite, and it installs
into your home directory too (some clusters have it already: try ``uv
--version`` first):

.. code-block:: bash

   curl -LsSf https://astral.sh/uv/install.sh | sh         # once; puts uv in ~/.local/bin
   uv tool install scut-cli                                # scut, in its own environment
   uv tool update-shell                                    # once: ~/.local/bin on PATH
   scut --version
   scut doctor                                             # what scut makes of this machine

The package on PyPI is called ``scut-cli``; the command it installs is ``scut``.
The package named ``scut`` is only an alias that installs ``scut-cli``; prefer
``scut-cli``, which ``pip install -U`` upgrades directly.
(``pip install scut-cli`` works too, inside a virtual environment of your own,
but ``uv tool`` keeps scut out of the way of your experiments' packages.)

**The full-screen viewer and the build form.** ``scut view`` (see :doc:`view`) and
``scut build``'s form for missing values (see :doc:`variables`) need `Textual
<https://textual.textualize.io/>`__, which is an optional extra, so that the plain
install stays small and every other command starts fast. To have them, install the
extra instead of the plain package:

.. code-block:: bash

   uv tool install "scut-cli[tui]"          # instead of the plain install
   pip install "scut-cli[tui]"              # in your own virtual environment

Without it ``scut view`` says so and stops; ``scut status --watch`` shows the same
campaign as plain text and needs nothing extra, and ``scut build`` asks for missing
values one line at a time. Install the extra where you look at
campaigns (a login node, or your own machine for local runs): it is not needed on
the compute nodes.

To try a change that is not released yet, install from the repository: ``uv
tool install git+https://github.com/k-sidorov/scut``. If you already have a
full checkout on the Linux machine, run ``uv tool install .`` from its
directory instead. To work on the checkout itself, follow the development
setup in the repository README.

``uv tool install`` puts the ``scut`` command in ``~/.local/bin``, which is not
on ``PATH`` everywhere (M3's login shells leave it out); ``uv tool
update-shell`` adds it to your shell's startup file, and takes effect in the
next shell.

If the machine you install on cannot reach PyPI or GitHub (a login node
behind a strict firewall), copy a clone over from a machine that can, and
install that instead; keep its ``.git``, since scut's version comes from its
git tags:

.. code-block:: bash

   rsync -a scut/ <cluster>:scut-src/                  # from a machine with a clone
   uv tool install ./scut-src                          # on the cluster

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

      **Load it at every login.** The module is gone from a new session, and
      ``scut build`` (and ``scut doctor``) then see the old 3.6. Put the
      ``module load`` line in ``~/.bashrc`` on DelftBlue, once, and every
      session has it:

      .. code-block:: bash

         echo 'module load 2026 cpu python' >> ~/.bashrc

      Name the stack as above, rather than a bare ``python``, so that what you
      get does not change under you when the default does. ``module avail
      python`` shows the versions the stack has; pin one (``python/<version>``)
      if you want a campaign's interpreter to stay the same from one build to
      the next. Only the login session needs it: a campaign records the
      interpreter's full path when it is built, and the compute nodes use that
      path whatever the module state of the job.

      **Is the recorded Python still there?** ``scut plan`` prints it on its
      ``wrapper`` line, and ``scut submit`` and ``scut submit --local`` check it
      before queueing anything. If a stack has been retired and the path is
      gone, they refuse once, saying so, and the fix is to load a current
      Python and run ``scut build`` again (a new numbered campaign).

   .. tab-item:: Monash M3
      :sync: m3

      **Home** is 15 GB soft, 20 GB hard (`storage quotas
      <https://docs.erc.monash.edu/Compute/HPC/M3/Files/StorageQuotas/>`__),
      and a week over the soft limit blocks writes. Keep uv's cache and tools
      in your project directory instead (``nq46`` stands for your project
      ID):

      .. code-block:: bash

         mkdir -p /projects/nq46/$USER       # not there until you make it
         # in ~/.bashrc, before uv is used
         export UV_CACHE_DIR=/projects/nq46/$USER/uv-cache
         export UV_TOOL_DIR=/projects/nq46/$USER/uv-tools
         export UV_PYTHON_INSTALL_DIR=/projects/nq46/$USER/uv-python

      M3 has uv already (``/usr/local/bin/uv``), so the ``curl`` step above
      is not needed there. ``wrap.py`` then lives under ``/projects``, which
      ``scut doctor`` reports as "not under $HOME". Compute nodes mount
      ``/projects`` (Jip Dekker, 2026-11-13), so that is fine.

      **Python.** The OS ``/usr/bin/python3`` is 3.9.25 (Jip Dekker,
      2026-11-13), which the wrapper accepts; nothing to load.

Updating
========

.. code-block:: bash

   uv tool upgrade scut-cli          # the package's name; the command is scut

For an install from a copied clone, update the clone and run ``uv tool
install --reinstall ./scut-src`` instead.

A campaign records the scut and wrapper it was built with. If ``wrap.py``
changes under a campaign that is still running, its runs halt rather than run
against a different wrapper; see ``scut agent-help halts``.
