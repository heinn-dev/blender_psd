"""The sidebar's colour ramps for editing a gradient map's or gradient fill's stops.

Blender draws color ramps only for ramps it owns, so the selected gradient's stops are copied into the ramp of a
hidden helper texture (fill) and edits to it come back through the depsgraph (on_depsgraph_update), written to the
layer as stops with 50% midpoints. Blender ramps take at most 32 stops and have no midpoints, so a gradient with
more stops, moved midpoints or Oklch curves is shown read only; the Oklch curve editor handles gradient maps.

A gradient fill gets a second ramp for its opacity stops, kept apart from the colour stops as in Photoshop: grey,
white opaque and black transparent (the opacity is the grey's sRGB value, so the bar reads linearly). Gradient maps
get none: Photoshop ignores a gradient map's opacity stops (measured in Photoshop 2023, a 100-0% ramp draws the same
as an opaque one).

Stops are sRGB in the PSD and scene linear in the ramp. Draw code can't change data, so a ramp is filled from a
timer when draw finds it out of date. A ramp's source key holds only its own stops: the fill's other settings
(angle, scale, type...) change adjustment_data on every slider step, and refilling then made the panel flicker.
"""
import json

import bpy
import numpy as np

from . import gradient_editor

TEXTURES = {'COLOR': ".BPSD Gradient Ramp", 'OPACITY': ".BPSD Opacity Ramp"}
SOURCE_KEY = "bpsd_ramp_source"
MAX_STOPS = 32
DEFAULT_OPACITY = [[0.0, 0.5, 1.0], [1.0, 0.5, 1.0]]

_fill_pending = False


def _texture(kind, create=False):
    tex = bpy.data.textures.get(TEXTURES[kind])
    if tex is None and create:
        tex = bpy.data.textures.new(TEXTURES[kind], 'BLEND')
        tex.use_color_ramp = True
    return tex


def _to_linear(c):
    c = np.asarray(c, dtype=np.float64)
    return np.where(c <= 0.04045, c / 12.92, ((c + 0.055) / 1.055) ** 2.4)


def _to_srgb(c):
    c = np.clip(np.asarray(c, dtype=np.float64), 0.0, 1.0)
    return np.where(c <= 0.0031308, c * 12.92, 1.055 * c ** (1 / 2.4) - 0.055)


def _is_fill(item):
    return item.adjustment_type == 'gradient_fill'


def kinds(item):
    """The ramps a gradient layer gets."""
    return ('COLOR', 'OPACITY') if _is_fill(item) else ('COLOR',)


def stops_of(kind, gradient):
    """A gradient's colour ([location, midpoint, r, g, b]) or opacity ([location, midpoint, opacity]) stops."""
    if kind == 'COLOR':
        stops = gradient.get("stops") or []
    else:
        stops = gradient.get("opacity_stops") or DEFAULT_OPACITY
    return sorted(stops, key=lambda s: s[0])


def _gradient_key(kind):
    return "stops" if kind == 'COLOR' else "opacity_stops"


def _source_key(props, item, kind, gradient):
    stops = stops_of(kind, gradient)
    return f"{props.active_psd_path}|{item.layer_id}|{json.dumps(stops, separators=(',', ':'))}"


def read_only_reason(props, item, gradient, kind='COLOR'):
    """Why a ramp can't edit this gradient, or None."""
    stops = stops_of(kind, gradient)
    if kind == 'COLOR' and not _is_fill(item) and gradient_editor.has_curve(props, item):
        return "Shaped with Oklch curves"
    if len(stops) > MAX_STOPS:
        return f"{len(stops)} stops (the ramp takes {MAX_STOPS})"
    if any(abs(s[1] - 0.5) > 0.005 for s in stops):
        return "Has moved midpoints"
    return None


def active_gradient_item(props):
    index = props.active_layer_index
    if not (0 <= index < len(props.layer_list)):
        return None
    item = props.layer_list[index]
    return item if item.adjustment_type in ('gradient_map', 'gradient_fill') else None


def fill(props, item, kind='COLOR'):
    """Copy the layer's colour or opacity stops into their helper ramp."""
    gradient = item.get_gradient()
    if gradient is None:
        return
    stops = stops_of(kind, gradient)[:MAX_STOPS]
    if len(stops) < 2:
        return
    if kind == 'COLOR':
        rgb = _to_linear([s[2:5] for s in stops])
    else:
        rgb = _to_linear([[s[2]] * 3 for s in stops])
    tex = _texture(kind, create=True)
    ramp = tex.color_ramp
    ramp.interpolation = 'LINEAR'
    ramp.color_mode = 'RGB'
    elements = ramp.elements
    while len(elements) > 1:
        elements.remove(elements[-1])
    elements[0].position = stops[0][0]
    elements[0].color = (*rgb[0], 1.0)
    for stop, color in zip(stops[1:], rgb[1:]):
        elements.new(stop[0]).color = (*color, 1.0)
    tex[SOURCE_KEY] = _source_key(props, item, kind, gradient)


def ramp_stops(tex, kind='COLOR'):
    """The ramp's elements as stops with 50% midpoints."""
    elements = sorted(tex.color_ramp.elements, key=lambda e: e.position)
    if kind == 'COLOR':
        rgb = _to_srgb([tuple(e.color)[:3] for e in elements])
        return [[round(float(e.position), 6), 0.5, *(round(float(x), 6) for x in c)] for e, c in zip(elements, rgb)]
    # Any colour the picker gives counts by its brightest channel, as the picker's Value does
    opacity = _to_srgb([max(tuple(e.color)[:3]) for e in elements])
    return [[round(float(e.position), 6), 0.5, round(float(o), 6)] for e, o in zip(elements, opacity)]


def _fill_later(scene_name):
    def run():
        global _fill_pending
        _fill_pending = False
        scene = bpy.data.scenes.get(scene_name)
        if scene is None:
            return None
        props = scene.bpsd_props
        item = active_gradient_item(props)
        gradient = item.get_gradient() if item is not None else None
        if gradient is None:
            return None
        for kind in kinds(item):
            tex = _texture(kind)
            if tex is None or tex.get(SOURCE_KEY) != _source_key(props, item, kind, gradient):
                fill(props, item, kind)
        for window in bpy.context.window_manager.windows:
            for area in window.screen.areas:
                if area.type == 'VIEW_3D':
                    area.tag_redraw()
        return None
    return run


def draw(layout, props, item, gradient, kind='COLOR'):
    """A ramp for the selected gradient's colour or opacity stops, read only (with the reason) when it can't edit
    them. Out of date, it shows the ramp it has until the timer refills it, so the panel keeps its height."""
    global _fill_pending
    tex = _texture(kind)
    if tex is None or tex.get(SOURCE_KEY) != _source_key(props, item, kind, gradient):
        if not _fill_pending:
            _fill_pending = True
            bpy.app.timers.register(_fill_later(bpy.context.scene.name), first_interval=0.0)
        if tex is None:
            layout.label(text="Loading gradient...")
            return
    reason = read_only_reason(props, item, gradient, kind)
    col = layout.column()
    col.enabled = reason is None
    col.template_color_ramp(tex, "color_ramp", expand=True)
    if reason:
        where = "edit as curves" if kind == 'COLOR' and not _is_fill(item) else "edit in Photoshop"
        layout.label(text=f"{reason}: {where}", icon='INFO')


@bpy.app.handlers.persistent
def on_depsgraph_update(scene, depsgraph):
    """Write ramp edits to the selected gradient."""
    if not depsgraph.id_type_updated('TEXTURE'):
        return
    props = scene.bpsd_props
    item = active_gradient_item(props)
    gradient = item.get_gradient() if item is not None else None
    if gradient is None:
        return
    changed = []
    for kind in kinds(item):
        tex = _texture(kind)
        if tex is None or tex.get(SOURCE_KEY) != _source_key(props, item, kind, gradient):
            continue
        if read_only_reason(props, item, gradient, kind) is not None:
            continue
        stops = ramp_stops(tex, kind)
        # A ramp fill() just wrote reads back as the same stops
        if len(stops) < 2 or gradient_editor.stops_match(stops, stops_of(kind, gradient)):
            continue
        changed.append((kind, tex, stops))
    if not changed:
        return
    gradient = dict(gradient)
    for kind, _, stops in changed:
        gradient[_gradient_key(kind)] = stops
    item.set_gradient(gradient)
    for kind, tex, _ in changed:
        tex[SOURCE_KEY] = _source_key(props, item, kind, gradient)      # the ramp already shows it


def register():
    if on_depsgraph_update not in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.append(on_depsgraph_update)


def unregister():
    if on_depsgraph_update in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.remove(on_depsgraph_update)
