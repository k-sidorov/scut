"""Sphinx configuration for scut's documentation.

reStructuredText only, deliberately: no Markdown plugin, so one markup is used
throughout the site and the docstrings.  agent-help's Markdown chapters are the exception that
proves it: it ships inside the package for agents, and is included here as a
literal block, never parsed.
"""

from __future__ import annotations

from scut import host
from scut._version import __version__

# The CLI reference is generated from `cli.build_argparser()`, whose help marks
# what *this* machine refuses (see `scut.host`).  The docs must not depend on
# the machine that builds them, so the host is pinned, as tests/conftest.py
# pins it for the tests, and described in words that hold on either kind of
# machine.
# "Refused here" marks would describe that pinned machine, not the reader's.
host.has_slurm = lambda: True
host.refused_here = lambda *, needs_slurm: None
host.describe = lambda: (
    "on a machine with Slurm (`sbatch` on PATH), tasks run through `scut submit`; "
    "on one without, through `scut submit --local`"
)

project = "scut"
author = "Konstantin Sidorov"
copyright = "Konstantin Sidorov"  # noqa: A001 -- the name Sphinx reads
release = __version__
version = ".".join(__version__.split(".")[:2])

extensions = ["sphinx_design", "sphinxarg.ext", "sphinxcontrib.bibtex"]

# One .bib for the whole site.  Pages cite with :footcite:p: / :footcite:t:,
# which number each page's sources [1], [2], ... and list them at its foot
# (`.. footbibliography::`), so a reader sees which source a claim rests on
# without leaving the page; references.rst lists everything.  Author-year
# labels were tried and dropped: most sources here are undated web pages by an
# organisation, so every label read "SQLite project, n.d." and told nothing.
# A separate .bib (and page) can hold papers that use scut, once there are some.
bibtex_bibfiles = ["references.bib"]
bibtex_default_style = "plain"
bibtex_foot_reference_style = "foot"

# docs/specs and docs/evaluations are local working notes, excluded from git.
exclude_patterns = ["_build", "specs", "evaluations"]

html_theme = "furo"
html_title = "scut"
# The recordings (and the tape that makes them); view.rst embeds view.mp4 by its path.
html_static_path = ["_static"]

# Double backticks are literals throughout, as in the docstrings.
default_role = "literal"
