# Bundled system icons

These are original drawings made for this repository: simple single-colour SVG outlines of a machine's shape
(a console, a handheld, an arcade cabinet, or a joystick). They are not logos and carry no wordmark, lettering
or trademarked symbol, and nothing here was traced from, or copied out of, a photograph, a product render, an
icon set or another project. Each one is a handful of rectangles, circles and paths.

They are drawn in white (`#fff`) on a transparent background so the page can use them on its dark surface. The
pressed ribbon chip darkens them with a CSS filter. Add a new one the same way: 64 by 64, no fill, one colour,
and no script, style, image or external reference (`tests/test_icons.py` checks this).

`../../icons.py` maps a system id to a file; any id not in that table gets `generic.svg`. To use your own
pictures on an install, see "Icons" in the project README: nothing needs to be committed.
