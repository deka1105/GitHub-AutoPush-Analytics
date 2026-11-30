# Unslop preview 2 (not installed)

A second, fresh polish pass on the home dashboard and the deep-dive screens. It was
made from the live `dashboard.py` and `deepdive.py`, not from `../unslop/`. The live
dashboard does not use it.

Direction: a steady night-shift instrument panel. Colour has three jobs only:
the accent means "now" (the live dot, today's bar and figure, repos pushed in
the last 24h), amber is a failed push, red is an error. Everything else is ink,
muted or hairline. Panel tints are off by default and `C` turns them back on.

Renders: `home_theme6.png`, `deepdive_theme6.png` (CRT Terminal, the default) and
`home_theme2.png`, `deepdive_theme2.png` (Neo-Brutalism, the saved theme).

Checked: 1,600 frames across all 10 themes, tints on and off, four terminal
sizes, every view, help, command palette and search. None overflowed or came out
the wrong height. Scroll, `C`, `q` and the narrow logs-only mode still work.
`auto_git_push.py` was not changed and still drives these files through the
same functions.

To install: `cp mockup/unslop2/code/*.py .` and restart the watcher.

Method: unslop by Damir Sokolovsky (@heydamir), CC BY 4.0.
