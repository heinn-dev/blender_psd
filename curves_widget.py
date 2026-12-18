"""The sidebar's curve editor for a Curves adjustment layer.

Blender draws curve widgets only for curves it owns, so the selected layer's curves are copied into the RGB Curves
node of a hidden helper node group (fill) and edits come back through the depsgraph (on_depsgraph_update), written
to the layer as Photoshop's points: integers from 0 to 255, 2 to 19 per curve. The widget's C curve is Photoshop's
composite (RGB) curve and R, G and B its channels; in a grayscale document C is the gray channel's curve.

Blender draws its own smooth curve through the points. The preview and Photoshop use Photoshop's spline
(node_ops.ps_curve), which passes through the same points but bends a little differently between them.

Draw code can't change data, so the helper is filled from a timer when draw finds it out of date.
"""
import json

import bpy

GROUP_NAME = ".BPSD Curves"
NODE_NAME = "Curves"
SOURCE_KEY = "bpsd_curves_source"
MAX_POINTS = 19
STRAIGHT = [[0, 0], [255, 255]]

_fill_pending = False
_filling = False
# Why the last edit was refused, shown under the widget until the next fill
_warning = [""]


def _node(create=False):
    ng = bpy.data.node_groups.get(GROUP_NAME)
    if ng is None:
        if not create:
            return None
        ng = bpy.data.node_groups.new(GROUP_NAME, 'ShaderNodeTree')
    node = ng.nodes.get(NODE_NAME)
    if node is None and create:
        node = ng.nodes.new('ShaderNodeRGBCurve')
        node.name = NODE_NAME
    return node


def _source_key(props, item):
    return f"{props.active_psd_path}|{item.layer_id}|{item.adjustment_data}"


def active_curves_item(props):
    index = props.active_layer_index
    if not (0 <= index < len(props.layer_list)):
        return None
    item = props.layer_list[index]
    return item if item.adjustment_type == 'curves' and item.adjustment_data else None


def _settings(item):
    try:
        return json.loads(item.adjustment_data)
    except ValueError:
        return None


def _is_gray(settings):
    return len(settings.get("channels") or []) == 1


def _widget_curves(node):
    """The helper's curves in the order the layer's settings list them: C, R, G, B."""
    curves = node.mapping.curves
    return [curves[3], curves[0], curves[1], curves[2]]


def _layer_curves(settings):
    """The layer's curves as C, R, G, B point lists (C is the gray curve in a grayscale document)."""
    channels = list(settings.get("channels") or [])
    if _is_gray(settings):
        return [channels[0], STRAIGHT, STRAIGHT, STRAIGHT]
    channels += [STRAIGHT] * (3 - len(channels))
    return [settings.get("master") or STRAIGHT] + channels[:3]


def fill(props, item):
    """Copy the layer's curves into the helper node."""
    global _filling
    settings = _settings(item)
    if settings is None:
        return
    node = _node(create=True)
    _filling = True
    try:
        for curve, points in zip(_widget_curves(node), _layer_curves(settings)):
            pts = curve.points
            while len(pts) > 2:
                pts.remove(pts[1])
            pts[0].location = (points[0][0] / 255.0, points[0][1] / 255.0)
            pts[1].location = (points[-1][0] / 255.0, points[-1][1] / 255.0)
            for x, y in points[1:-1]:
                pts.new(x / 255.0, y / 255.0)
            for p in pts:
                p.handle_type = 'AUTO'
        node.mapping.use_clip = True
        node.mapping.update()
        node[SOURCE_KEY] = _source_key(props, item)
    finally:
        _filling = False
    _warning[0] = ""


def widget_points(curve):
    """A widget curve as Photoshop points: 0-255 integers with increasing inputs (points that round to the same
    input merge, keeping the later one)."""
    out = []
    for p in sorted(curve.points, key=lambda p: p.location[0]):
        x = round(min(max(p.location[0], 0.0), 1.0) * 255)
        y = round(min(max(p.location[1], 0.0), 1.0) * 255)
        if out and x <= out[-1][0]:
            out[-1] = [out[-1][0], y]
            continue
        out.append([x, y])
    return out


def _fill_later(scene_name):
    def run():
        global _fill_pending
        _fill_pending = False
        scene = bpy.data.scenes.get(scene_name)
        if scene is None:
            return None
        props = scene.bpsd_props
        item = active_curves_item(props)
        if item is not None:
            fill(props, item)
            for window in bpy.context.window_manager.windows:
                for area in window.screen.areas:
                    if area.type == 'VIEW_3D':
                        area.tag_redraw()
        return None
    return run


def draw(layout, props, item):
    """The curve widget for the selected curves layer."""
    global _fill_pending
    node = _node()
    if node is None or node.get(SOURCE_KEY) != _source_key(props, item):
        if not _fill_pending:
            _fill_pending = True
            bpy.app.timers.register(_fill_later(bpy.context.scene.name), first_interval=0.0)
        layout.label(text="Loading curves...")
        return
    settings = _settings(item) or {}
    if _is_gray(settings):
        layout.label(text="Grayscale: the C curve is the gray channel", icon='INFO')
    layout.template_curve_mapping(node, "mapping", type='COLOR')
    if _warning[0]:
        layout.label(text=_warning[0], icon='ERROR')


@bpy.app.handlers.persistent
def on_depsgraph_update(scene, depsgraph):
    """Write widget edits to the selected curves layer."""
    if _filling or not depsgraph.id_type_updated('NODETREE'):
        return
    node = _node()
    if node is None:
        return
    props = scene.bpsd_props
    item = active_curves_item(props)
    if item is None or node.get(SOURCE_KEY) != _source_key(props, item):
        return
    settings = _settings(item)
    if settings is None:
        return
    curves = [widget_points(c) for c in _widget_curves(node)]
    if curves == _layer_curves(settings):
        return
    if any(len(c) > MAX_POINTS for c in curves):
        # Photoshop keeps at most 19 points: take the extra one back out
        fill(props, item)
        _warning[0] = f"Photoshop takes at most {MAX_POINTS} points per curve"
        return
    if any(len(c) < 2 for c in curves):
        return
    if _is_gray(settings):
        settings["channels"] = [curves[0]]
    else:
        settings["master"] = curves[0]
        settings["channels"] = curves[1:]
    _warning[0] = ""
    item.adjustment_data = json.dumps(settings, separators=(',', ':'))
    node[SOURCE_KEY] = _source_key(props, item)       # the widget already shows it


def register():
    if on_depsgraph_update not in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.append(on_depsgraph_update)


def unregister():
    if on_depsgraph_update in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.remove(on_depsgraph_update)
