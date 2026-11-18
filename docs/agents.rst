=====================
For agents using scut
=====================

An AI agent operating scut on someone's experiment runs ``scut agent-help``
first. It prints a short onboarding page (what scut is, and the rules that
always hold), an index that names the chapter to read for each situation, and
a briefing on the checkout it runs in: the configs there, the campaigns built
from them and how far they got, and what needs attention. ``scut agent-help
<chapter>`` prints one chapter, ``scut agent-help brief`` the briefing alone,
and ``--json`` gives either as data. All of it is versioned with the installed
scut.

The text is split so that an agent reads all of what it needs: harnesses cut
long output, and agents act on the first screen. Tests hold the onboarding page
to 80 lines and each chapter to 150, so it cannot grow back unnoticed (#43).

``scut agent-help --install-skill`` adds a Claude Code skill that says to run
``scut agent-help`` at the start of a session, and lists the same index, so an
agent reaches for the right chapter before each step. When an upgrade changes
the manual, scut reports the installed skill as stale.

The briefing finds campaigns that live outside the checkout through the
campaign registry (:doc:`user/campaigns`).

The onboarding page
===================

.. literalinclude:: ../src/scut/agents/manual/onboarding.md
   :language: markdown

The chapters
============

``scut agent-help run``
-----------------------

.. literalinclude:: ../src/scut/agents/manual/chapters/run.md
   :language: markdown
   :lines: 8-


``scut agent-help config``
--------------------------

.. literalinclude:: ../src/scut/agents/manual/chapters/config.md
   :language: markdown
   :lines: 8-


``scut agent-help dependencies``
--------------------------------

.. literalinclude:: ../src/scut/agents/manual/chapters/dependencies.md
   :language: markdown
   :lines: 8-


``scut agent-help products``
----------------------------

.. literalinclude:: ../src/scut/agents/manual/chapters/products.md
   :language: markdown
   :lines: 8-


``scut agent-help refusals``
----------------------------

.. literalinclude:: ../src/scut/agents/manual/chapters/refusals.md
   :language: markdown
   :lines: 8-


``scut agent-help halts``
-------------------------

.. literalinclude:: ../src/scut/agents/manual/chapters/halts.md
   :language: markdown
   :lines: 8-


``scut agent-help alerts``
--------------------------

.. literalinclude:: ../src/scut/agents/manual/chapters/alerts.md
   :language: markdown
   :lines: 8-


``scut agent-help files``
-------------------------

.. literalinclude:: ../src/scut/agents/manual/chapters/files.md
   :language: markdown
   :lines: 8-
