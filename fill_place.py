"""Placing a gradient fill by dragging in an Image Editor, like Photoshop's Gradient tool: the drag sets the fill's
angle, scale and offset (adjust_math.place_fill), shown live; Esc or right-click puts them back."""
import json

import bpy
import gpu
from gpu_extras.batch import batch_for_shader

from . import adjust_math

_NAVIGATION = {'MIDDLEMOUSE', 'WHEELUPMOUSE', 'WHEELDOWNMOUSE', 'WHEELINMOUSE', 'WHEELOUTMOUSE', 'TRACKPADPAN',
               'TRACKPADZOOM', 'NDOF_MOTION'}


def _active_fill(props):
    index = props.active_layer_index
    if not (0 <= index < len(props.layer_list)):
        return None
    item = props.layer_list[index]
    return item if item.adjustment_type == 'gradient_fill' else None


def _image_editors(window):
    return [a for a in window.screen.areas if a.type == 'IMAGE_EDITOR' and a.spaces.active.image is not None]


def _draw(op):
    """The drag's line, start dot and end dot, in the Image Editor being drawn."""
    region = bpy.context.region
    if op.start is None or region is None or region.type != 'WINDOW':
        return
    props = bpy.context.scene.bpsd_props
    w, h = max(props.psd_width, 1), max(props.psd_height, 1)

    def to_region(p):
        x, y = region.view2d.view_to_region(p[0] / w, 1.0 - p[1] / h, clip=False)
        return (float(x), float(y))
    a, b = to_region(op.start), to_region(op.end)
    gpu.state.blend_set('ALPHA')
    # A white line and dots outlined in black, readable on any texture (the polyline shader: plain lines are one
    # pixel wide on every GPU backend)
    line = gpu.shader.from_builtin('POLYLINE_UNIFORM_COLOR')
    line.uniform_float("viewportSize", (float(region.width), float(region.height)))
    lines = batch_for_shader(line, 'LINES', {"pos": [a, b]})
    dot = gpu.shader.from_builtin('POINT_UNIFORM_COLOR')
    dots = batch_for_shader(dot, 'POINTS', {"pos": [a, b]})
    for color, width, size in (((0.0, 0.0, 0.0, 0.7), 4.0, 12.0), ((1.0, 1.0, 1.0, 1.0), 2.0, 8.0)):
        line.uniform_float("lineWidth", width)
        line.uniform_float("color", color)
        lines.draw(line)
        gpu.state.point_size_set(size)
        dot.uniform_float("color", color)
        dots.draw(dot)
    gpu.state.point_size_set(1.0)
    gpu.state.blend_set('NONE')


class BPSD_OT_place_gradient(bpy.types.Operator):
    bl_idname = "bpsd.place_gradient"
    bl_label = "Place Gradient"
    bl_description = ("Drag in an Image Editor showing the PSD's layers to place the gradient: a Linear gradient "
                      "runs from where the drag starts to where it ends, the other styles are centred on the start. "
                      "Esc or right-click cancels")
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.scene is not None and _active_fill(context.scene.bpsd_props) is not None \
            and context.window is not None

    def invoke(self, context, event):
        props = context.scene.bpsd_props
        if not _image_editors(context.window):
            self.report({'ERROR'}, "Open an Image Editor showing one of the PSD's layers to drag in.")
            return {'CANCELLED'}
        item = _active_fill(props)
        self.layer_id = item.layer_id
        self.original = item.adjustment_data
        self.start = self.end = None
        self.clamped = False
        self.handler = bpy.types.SpaceImageEditor.draw_handler_add(_draw, (self,), 'WINDOW', 'POST_PIXEL')
        for area in _image_editors(context.window):
            area.header_text_set("Place Gradient: drag from the start to the end - Esc or right-click: cancel")
        context.window.cursor_modal_set('CROSSHAIR')
        context.window_manager.modal_handler_add(self)
        return {'RUNNING_MODAL'}

    def _canvas_point(self, context, event):
        """The canvas pixel (top left origin) under the mouse in an Image Editor, or None."""
        props = context.scene.bpsd_props
        for area in _image_editors(context.window):
            for region in area.regions:
                if region.type != 'WINDOW':
                    continue
                x, y = event.mouse_x - region.x, event.mouse_y - region.y
                if 0 <= x < region.width and 0 <= y < region.height:
                    u, v = region.view2d.region_to_view(x, y)
                    return (u * props.psd_width, (1.0 - v) * props.psd_height)
        return None

    def _item(self, context):
        props = context.scene.bpsd_props
        return next((it for it in props.layer_list if it.layer_id == self.layer_id), None)

    def _apply(self, context):
        item = self._item(context)
        if item is None or self.start is None:
            return
        props = context.scene.bpsd_props
        s = json.loads(self.original)
        box = adjust_math.fill_box(s, props.psd_width, props.psd_height, s.get("layer_bounds"))
        placed = adjust_math.place_fill(s, box, self.start, self.end)
        self.clamped = placed["scale"] in adjust_math.FILL_SCALE_RANGE
        s.update(placed)
        text = json.dumps(s, separators=(',', ':'))
        if item.adjustment_data != text:
            item.adjustment_data = text

    def _finish(self, context):
        bpy.types.SpaceImageEditor.draw_handler_remove(self.handler, 'WINDOW')
        for area in _image_editors(context.window):
            area.header_text_set(None)
            area.tag_redraw()
        context.window.cursor_modal_restore()

    def modal(self, context, event):
        if event.type in _NAVIGATION:
            return {'PASS_THROUGH'}
        if event.type in {'ESC', 'RIGHTMOUSE'} and event.value == 'PRESS':
            item = self._item(context)
            if item is not None and item.adjustment_data != self.original:
                item.adjustment_data = self.original
            self._finish(context)
            return {'CANCELLED'}
        if event.type == 'LEFTMOUSE' and event.value == 'PRESS':
            point = self._canvas_point(context, event)
            if point is not None:
                self.start = self.end = point
            return {'RUNNING_MODAL'}
        if event.type == 'MOUSEMOVE' and self.start is not None:
            point = self._canvas_point(context, event)
            if point is not None:
                self.end = point
                self._apply(context)
                for area in _image_editors(context.window):
                    area.tag_redraw()
            return {'RUNNING_MODAL'}
        if event.type == 'LEFTMOUSE' and event.value == 'RELEASE' and self.start is not None:
            self._apply(context)
            self._finish(context)
            if self.clamped:
                self.report({'INFO'}, "The drag is out of range: the scale stops at 1 and 1000 %")
            return {'FINISHED'}
        return {'RUNNING_MODAL'}
