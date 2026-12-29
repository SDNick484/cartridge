# The bundled font

`InterVariable.woff2` is a subset of Inter 4.001 from the [rsms/inter](https://github.com/rsms/inter) v4.1
release, under the SIL Open Font License (`OFL.txt`). It keeps the `wght` and `opsz` axes, the default layout
features, and `tnum`, which `style.css` turns on. It covers Latin (with Extended-A and B and combining marks),
punctuation, currency, arrows, and the symbols the UI uses. Other scripts fall back to the system font.

To make it again, with `fonttools` and `brotli` installed (neither is a dependency of Cartridge) and the
release's `InterVariable.woff2` saved as `Inter-full.woff2`:

```sh
pyftsubset Inter-full.woff2 --flavor=woff2 --layout-features+=tnum --output-file=InterVariable.woff2 \
  --unicodes="U+0020-007E,U+00A0-024F,U+0300-036F,U+2000-206F,U+20A0-20CF,U+2122,U+2190-21FF,U+2212,U+2605-2606,U+FFFD"
```

A character added to the static files outside these ranges fails `tests/test_fonts.py`.
