"""The sidebar's color ramp for editing a gradient map's stops in RGB.

Blender draws color ramps only for ramps it owns, so the selected gradient map's stops are copied into the ramp
of a hidden helper texture (fill) and edits to it come back through the depsgraph (on_depsgraph_update), written
to the layer as stops with 50% midpoints. Blender ramps take at most 32 stops and have no midpoints, so a gradient
with more stops, moved midpoints or Oklch curves is shown read only; the Oklch curve editor handles those.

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


def read_only_reason(props, item, gradient):
    """Why the ramp can't edit this gradient, or None."""
    stops = gradient.get("stops", [])
    if gradient_editor.has_curve(props, item):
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
    return item if item.adjustment_type == 'gradient_map' else None


def fill(props, item):
    """Copy the layer's stops into the helper ramp."""
    global _filling
    gradient = item.get_gradient()
    if gradient is None:
        return
    stops = sorted(gradient.get("stops", []), key=lambda s: s[0])[:MAX_STOPS]
    if len(stops) < 2:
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
        rgb = _to_linear([s[2:5] for s in stops])
        elements[0].position = stops[0][0]
        elements[0].color = (*rgb[0], 1.0)
        for stop, color in zip(stops[1:], rgb[1:]):
            element = elements.new(stop[0])
            element.color = (*color, 1.0)
        tex[SOURCE_KEY] = _source_key(props, item)
    finally:
        _filling = False


def ramp_stops(tex):
    elements = sorted(tex.color_ramp.elements, key=lambda e: e.position)
    rgb = _to_srgb([tuple(e.color)[:3] for e in elements])
    return [[float(e.position), 0.5, *map(float, c)] for e, c in zip(elements, rgb)]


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
