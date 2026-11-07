==========
Linux only
==========

scut runs on Linux, and refuses to start anywhere else. This page says why,
and what to do instead: on Windows, run it inside `WSL2
<https://learn.microsoft.com/windows/wsl/>`__, which is Linux; on macOS, wait
for v2. scut does not run on Windows itself, and is not going to.

You may not need another machine
================================

For a Slurm campaign, scut does not run on your laptop at all. It runs on the
cluster's login node, which you reach over ssh: from Windows or macOS, the
built-in ``ssh`` in a terminal, or VS Code's Remote-SSH. Everything on
:doc:`install` and :doc:`campaign` then applies unchanged.

Only **local runs** (``scut submit --local``, ``--at``, ``scut schedule``)
use your own machine. Those are what WSL2 is for.

Local runs on Windows, under WSL2
=================================

#. Install WSL2 with a Linux distribution (``wsl --install`` in an
   administrator PowerShell, once; Ubuntu is the default).
#. Turn on systemd, which scheduled runs need, in ``/etc/wsl.conf`` inside
   the distribution, then restart it with ``wsl --shutdown``:

   .. code-block:: ini

      [boot]
      systemd=true

#. Install uv and scut inside the distribution, as on :doc:`install`.
   ``scut doctor`` should report a machine without Slurm.

Three things differ from a Linux laptop:

**Keep the campaign in the Linux filesystem** (under ``~``), not under
``/mnt/c``. Windows drives are reached through a translation layer that is
much slower for many small files, which is what a campaign is, and that does
not give every Linux file operation its Linux meaning.

**WSL stops when nothing uses it.** When the last terminal attached to the
distribution closes, WSL shuts it down after a while, and its systemd timers
stop with it: a run scheduled for tonight does not fire. Leave a WSL terminal
open while a scheduled run is due, or look up the idle settings in
Microsoft's documentation for ``.wslconfig``. A timer that never fired shows
up as ``missed`` in ``scut schedule list`` and in the alert banner, so this
fails loudly, not silently.

**Times are measured inside a virtual machine.** They are fine for comparing
the arms of one campaign run on one machine, which is what scut is for. They
are not numbers to quote next to someone else's bare-metal results.

Why not Windows itself
======================

A native port looks like a few ``if sys.platform == "win32"`` branches. It is
not, because the places that would need branches are the places where scut's
guarantees live (see :doc:`design`). Each of these is a separate reason; any
one of them would be enough.

A killed run would lose its data
--------------------------------

When a run is stopped (``--until``, Ctrl-C, a schedule cancelled with
``--stop``), scut sends the program SIGTERM and gives it a grace period to
write its last events and results, then kills it. On Windows there is no
SIGTERM to send another process: Python's ``terminate()`` and ``os.kill``
both end it at once (``TerminateProcess``), with no handler run and nothing
flushed. The runs cut off by a deadline are the ones whose last lines you most
need.

Its children would live on
--------------------------

scut starts each task in its own process group and signals the group, so a
solver started by a script dies with the script. Windows has no process groups
in that sense: ending a parent leaves its children running. The equivalent
(Job Objects) is not in Python's standard library, and ``wrap.py``, which runs
every task, must stay standard-library only.

The argv a program sees would not be the argv scut built
--------------------------------------------------------

scut never runs anything through a shell: a command is a list of tokens, and
the program receives exactly those tokens. On Windows a process receives one
command-line string, and each program splits it by its own rules. Python
quotes the list for the most common rules, and a program that parses
differently sees different arguments. A ``.bat`` or ``.cmd`` file is run
through ``cmd.exe`` whether or not you asked for a shell, which is how the
2024 "BatBadBut" vulnerabilities in several languages' process APIs came
about :footcite:p:`batbadbut,cert-vu123335`; Rust's, for one, was CVE-2024-24576
:footcite:p:`rust-cve-2024-24576`.

The lock and the files would behave differently
-----------------------------------------------

``tasks.json`` is protected by an ``fcntl`` lock, which does not exist on
Windows. Its replacement locks differently (mandatory, per byte range), so
the code that keeps two runs from claiming the same task would be new code
under a different contract. Replacing a file fails while another process has
it open, and on Windows something often does (an indexer, an antivirus
scanner), so a write that never fails on Linux fails now and then.
The ``latest`` symlink needs Developer Mode or administrator rights.

Run names could collide
-----------------------

A run's name is its input's path relative to the glob, so two inputs can
never share a run directory. On a case-insensitive filesystem ``Hard.cnf`` and
``hard.cnf`` are the same directory, and names such as ``CON`` or ``aux.cnf``
cannot be created at all. scut would have to refuse such inputs, so a config
that builds on Linux would not build on Windows.

The scheduler would have to be written again
---------------------------------------------

Scheduled runs are systemd user timers, and scut asks systemd what happened to
each one. Task Scheduler could take their place, but it would be another
adapter to write and test. It also starts tasks below normal priority unless
told otherwise, and Windows slows down background processes to save power.
Both work against a measurement.

What this adds up to
--------------------

Each item above is solvable. Solving them all means a second implementation
of the parts of scut that are hardest to get right, tested on a platform its
users' clusters do not run, for programs (solvers, mostly) that are often
built for Linux only. WSL2 gives Windows users the Linux implementation,
tested, today.

For the same reason, ``scut`` started on Windows refuses before it reads its
arguments, and points to WSL2. A pull request that makes it *start* on
Windows by skipping a lock, a signal or a process group will be declined: it
would turn a clear "not supported" into runs that look fine and are not.

And macOS?
==========

macOS has everything above except systemd, so it is a much smaller step:
local runs, plus a launchd adapter for scheduled ones. It is planned for
scut v2 (`#38 <https://github.com/k-sidorov/scut/issues/38>`__). Until then,
``scut`` on macOS refuses to start and says so. The case-insensitive
filesystem (macOS's default) applies there too.

.. rubric:: Sources

.. footbibliography::
