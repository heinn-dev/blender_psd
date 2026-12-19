"""The sidebar's color ramp for editing a gradient map's or gradient fill's stops in RGB.

Blender draws color ramps only for ramps it owns, so the selected gradient's stops are copied into the ramp of a
hidden helper texture (fill) and edits to it come back through the depsgraph (on_depsgraph_update), written to the
layer as stops with 50% midpoints. Blender ramps take at most 32 stops and have no midpoints, so a gradient with
more stops, moved midpoints or Oklch curves is shown read only; the Oklch curve editor handles gradient maps.

A gradient fill's opacity stops are the ramp's alpha. Photoshop keeps colour and opacity stops apart and Blender's
ramp doesn't, so the ramp gets an element wherever either has a stop (colour and opacity interpolated linearly
there); edits come back as both, without the stops that only continue a straight line (the ones this added).

Stops are sRGB in the PSD and scene linear in the ramp. Draw code can't change data, so the ramp is filled from a
timer when draw finds it out of date.
"""
import bpy
import numpy as np

from . import gradient_editor

TEX_NAME = ".BPSD Gradient Ramp"
SOURCE_KEY = "bpsd_ramp_source"
MAX_STOPS = 32

_fill_pending = False
_filling = False


def _texture(create=False):
    tex = bpy.data.textures.get(TEX_NAME)
    if tex is None and create:
        tex = bpy.data.textures.new(TEX_NAME, 'BLEND')
        tex.use_color_ramp = True
    return tex


def _source_key(props, item):
    return f"{props.active_psd_path}|{item.layer_id}|{item.adjustment_data}"


def _to_linear(c):
    c = np.asarray(c, dtype=np.float64)
    return np.where(c <= 0.04045, c / 12.92, ((c + 0.055) / 1.055) ** 2.4)


def _to_srgb(c):
    c = np.clip(np.asarray(c, dtype=np.float64), 0.0, 1.0)
    return np.where(c <= 0.0031308, c * 12.92, 1.055 * c ** (1 / 2.4) - 0.055)


DEFAULT_OPACITY = [[0.0, 0.5, 1.0], [1.0, 0.5, 1.0]]


def _is_fill(item):
    return item.adjustment_type == 'gradient_fill'


def _at(stops, t):
    """The values of [location, midpoint, values...] stops (sorted) at t, linearly between them."""
    if t <= stops[0][0]:
        return list(stops[0][2:])
    for a, b in zip(stops, stops[1:]):
        if t <= b[0]:
            f = (t - a[0]) / (b[0] - a[0]) if b[0] > a[0] else 1.0
            return [x + (y - x) * f for x, y in zip(a[2:], b[2:])]
    return list(stops[-1][2:])


def elements_of(gradient, with_alpha):
    """(position, sRGB colour, alpha) of the ramp's elements for a gradient."""
    stops = sorted(gradient.get("stops", []), key=lambda s: s[0])
    if not with_alpha:
        return [(float(s[0]), list(s[2:5]), 1.0) for s in stops]
    opacity = sorted(gradient.get("opacity_stops") or DEFAULT_OPACITY, key=lambda s: s[0])
    places = sorted({round(float(s[0]), 4) for s in stops} | {round(float(s[0]), 4) for s in opacity})
    return [(t, _at(stops, t), _at(opacity, t)[0]) for t in places]


def _simplified(stops, tolerance=0.5 / 255):
    """Stops without the ones in between that only continue the straight line from their neighbours."""
    out = list(stops)
    i = 1
    while i < len(out) - 1:
        a, b, c = out[i - 1], out[i], out[i + 1]
        f = (b[0] - a[0]) / (c[0] - a[0]) if c[0] > a[0] else 0.0
        if all(abs(a[k] + (c[k] - a[k]) * f - b[k]) <= tolerance for k in range(2, len(b))):
            del out[i]
        else:
            i += 1
    return out


def read_only_reason(props, item, gradient):
    """Why the ramp can't edit this gradient, or None."""
    stops = gradient.get("stops", [])
    if not _is_fill(item) and gradient_editor.has_curve(props, item):
        return "Shaped with Oklch curves"
    count = len(elements_of(gradient, _is_fill(item)))
    if count > MAX_STOPS:
        return f"{count} stops (the ramp takes {MAX_STOPS})"
    if any(abs(s[1] - 0.5) > 0.005 for s in stops + list(gradient.get("opacity_stops") or [])):
        return "Has moved midpoints"
    return None


def active_gradient_item(props):
    index = props.active_layer_index
    if not (0 <= index < len(props.layer_list)):
        return None
    item = props.layer_list[index]
    return item if item.adjustment_type in ('gradient_map', 'gradient_fill') else None


def fill(props, item):
    """Copy the layer's stops into the helper ramp."""
    global _filling
    gradient = item.get_gradient()
    if gradient is None:
        return
    elements_in = elements_of(gradient, _is_fill(item))[:MAX_STOPS]
    if len(elements_in) < 2:
        return
    tex = _texture(create=True)
    _filling = True
    try:
        ramp = tex.color_ramp
        ramp.interpolation = 'LINEAR'
        ramp.color_mode = 'RGB'
        elements = ramp.elements
        while len(elements) > 1:
            elements.remove(elements[-1])
        rgb = _to_linear([e[1] for e in elements_in])
        elements[0].position = elements_in[0][0]
        elements[0].color = (*rgb[0], elements_in[0][2])
        for (position, _, alpha), color in zip(elements_in[1:], rgb[1:]):
            element = elements.new(position)
            element.color = (*color, alpha)
        tex[SOURCE_KEY] = _source_key(props, item)
    finally:
        _filling = False


def ramp_stops(tex):
    elements = sorted(tex.color_ramp.elements, key=lambda e: e.position)
    rgb = _to_srgb([tuple(e.color)[:3] for e in elements])
    return [[float(e.position), 0.5, *map(float, c)] for e, c in zip(elements, rgb)]


def ramp_fill_stops(tex):
    """(colour stops, opacity stops) of the ramp for a gradient fill."""
    elements = sorted(tex.color_ramp.elements, key=lambda e: e.position)
    rgb = _to_srgb([tuple(e.color)[:3] for e in elements])
    stops = [[float(e.position), 0.5, *map(float, c)] for e, c in zip(elements, rgb)]
    opacity = [[float(e.position), 0.5, float(e.color[3])] for e in elements]
    return _simplified(stops), _simplified(opacity)


def _ramp_matches(tex, gradient):
    """Whether the ramp still shows the fill's gradient (fill() wrote it, nothing was edited since)."""
    elements = sorted(tex.color_ramp.elements, key=lambda e: e.position)
    expected = elements_of(gradient, True)
    if len(elements) != len(expected):
        return False
    rgb = _to_srgb([tuple(e.color)[:3] for e in elements])
    return all(abs(e.position - x[0]) < 1e-4 and abs(e.color[3] - x[2]) < 1e-3
               and all(abs(a - b) < 1e-3 for a, b in zip(c, x[1])) for e, c, x in zip(elements, rgb, expected))


def _fill_later(scene_name):
    def run():
        global _fill_pending
        _fill_pending = False
        scene = bpy.data.scenes.get(scene_name)
        if scene is None:
            return None
        props = scene.bpsd_props
        item = active_gradient_item(props)
        if item is not None:
            fill(props, item)
            for window in bpy.context.window_manager.windows:
                for area in window.screen.areas:
                    if area.type == 'VIEW_3D':
                        area.tag_redraw()
        return None
    return run


def draw(layout, props, item, gradient):
    """The ramp for the selected gradient map, read only (with the reason) when it can't edit it."""
    global _fill_pending
    tex = _texture()
    if tex is None or tex.get(SOURCE_KEY) != _source_key(props, item):
        if not _fill_pending:
            _fill_pending = True
            bpy.app.timers.register(_fill_later(bpy.context.scene.name), first_interval=0.0)
        layout.label(text="Loading gradient...")
        return
    reason = read_only_reason(props, item, gradient)
    col = layout.column()
    col.enabled = reason is None
    col.template_color_ramp(tex, "color_ramp", expand=True)
    if reason:
        layout.label(text=f"{reason}: edit as curves", icon='INFO')


@bpy.app.handlers.persistent
def on_depsgraph_update(scene, depsgraph):
    """Write ramp edits to the selected gradient map."""
    if _filling or not depsgraph.id_type_updated('TEXTURE'):
        return
    tex = _texture()
    if tex is None:
        return
    props = scene.bpsd_props
    item = active_gradient_item(props)
    if item is None or tex.get(SOURCE_KEY) != _source_key(props, item):
        return
    gradient = item.get_gradient()
    if gradient is None or read_only_reason(props, item, gradient) is not None:
        return
    if _is_fill(item):
        if _ramp_matches(tex, gradient):
            return
        stops, opacity = ramp_fill_stops(tex)
        if len(stops) < 2 or len(opacity) < 2:
            return
        old_opacity = sorted(gradient.get("opacity_stops") or DEFAULT_OPACITY, key=lambda s: s[0])
        if gradient_editor.stops_match(stops, sorted(gradient.get("stops", []), key=lambda s: s[0])) and \
                len(opacity) == len(old_opacity) and all(abs(a[0] - b[0]) < 1e-3 and abs(a[2] - b[2]) < 1.5 / 255
                                                         for a, b in zip(opacity, old_opacity)):
            return
        gradient = dict(gradient, stops=stops, opacity_stops=opacity)
    else:
        stops = ramp_stops(tex)
        if len(stops) < 2 or gradient_editor.stops_match(stops, gradient.get("stops")):
            return
        gradient = dict(gradient, stops=stops)
    item.set_gradient(gradient)
    tex[SOURCE_KEY] = _source_key(props, item)       # the ramp already shows it


def register():
    if on_depsgraph_update not in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.append(on_depsgraph_update)


def unregister():
    if on_depsgraph_update in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.remove(on_depsgraph_update)
