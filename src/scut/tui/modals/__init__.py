"""The screens `scut.tui.app` pushes over the table, one module each.

They hold no campaign state: a modal is given what it shows and hands back
what was asked (a yes, the form's values), and `ViewApp` decides what that
means.  Like `scut.tui.app`, they import Textual, so only ``scut view`` may
import them.
"""
