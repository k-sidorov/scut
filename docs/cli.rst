=============
CLI reference
=============

Generated from scut's own argument parser. ``scut <command> --help`` on a
machine also marks the commands that machine refuses (see
:doc:`design`, "One way of running per machine").

.. argparse::
   :module: scut.cli
   :func: build_argparser
   :prog: scut
   :noepilog:
