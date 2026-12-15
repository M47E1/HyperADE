"""Render QR modules as one SVG path with an optional background."""

import re
from xml.sax.saxutils import escape

from .encoder import encode_matrix

_HEX = re.compile(r"#(?:[0-9a-f]{3}|[0-9a-f]{4}|[0-9a-f]{6}|[0-9a-f]{8})", re.I | re.ASCII)
_COLORS = frozenset(("aqua", "black", "blue", "fuchsia", "gray", "green", "lime", "maroon",
                     "navy", "olive", "purple", "red", "silver", "teal", "transparent", "white", "yellow"))
_BAD_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def _color(value):
    if not isinstance(value, str) or not (_HEX.fullmatch(value) or value.lower() in _COLORS):
        raise ValueError("Invalid SVG color")
    return value.lower()


def _render(matrix, *, border=4, module_size=6, dark="#111621", light="transparent", title="HyperADE QR"):
    if type(border) is not int or border < 0 or type(module_size) is not int or module_size <= 0:
        raise ValueError("Invalid QR dimensions")
    if not isinstance(title, str) or _BAD_XML.search(title):
        raise ValueError("Invalid SVG title")
    dark, light = _color(dark), _color(light)
    size = matrix.size + border * 2
    pixels = size * module_size
    runs = []
    for y, row in enumerate(matrix.modules, border):
        start = None
        for x, module in enumerate((*row, False), border):
            if module and start is None:
                start = x
            elif not module and start is not None:
                length = x - start
                runs.append(f"M{start} {y}h{length}v1h-{length}z")
                start = None
    background = "" if light == "transparent" else f'<rect width="{size}" height="{size}" fill="{light}"/>'
    path = "".join(runs)
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {size} {size}" '
            f'width="{pixels}" height="{pixels}" shape-rendering="crispEdges">'
            f'<title>{escape(title)}</title>{background}<path fill="{dark}" d="{path}"/></svg>')


def render_svg(data, *, ec_level="M", border=4, module_size=6, dark="#111621",
               light="transparent", title="HyperADE QR") -> str:
    return _render(encode_matrix(data, ec_level=ec_level), border=border, module_size=module_size,
                   dark=dark, light=light, title=title)
