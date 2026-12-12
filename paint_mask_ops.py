"""Paint inside another layer, like Ctrl-clicking a layer in Photoshop.

Uses Blender's texture-paint Stencil Mask: a temporary greyscale image made
from a layer's alpha (or a layer mask) limits where brushes paint. Nothing is
written to the PSD; the image is not managed or saved by the add-on.

Blender paints where the stencil is *black*; Invert paints where it is white.
The selection is stored white = selected, with Invert on, so the image looks
like the selection it is.
"""
import bpy
import numpy as np
from . import ui_ops

MASK_IMAGE_NAME = "BPSD Paint Mask"
SOURCE_KEY = "bpsd_paint_mask_source"


def get_paint_mask(context):
    """The stencil image if a BPSD paint mask is active, else None."""
    ip = context.scene.tool_settings.image_paint
    img = ip.stencil_image
    if ip.use_stencil_layer and img is not None and img.get(SOURCE_KEY):
        return img
    return None


def _stencil_uv_index(mesh, uv_name):
    uvs = mesh.uv_layers
    if uv_name and uv_name in uvs:
        return uvs.find(uv_name)
    # The PSD node group samples with the render-active UV map by default.
    for i, uv in enumerate(uvs):
        if uv.active_render:
            return i
    return uvs.active_index


class BPSD_OT_set_paint_mask(bpy.types.Operator):
    bl_idname = "bpsd.set_paint_mask"
    bl_label = "Paint Inside Layer"
    bl_description = ("Only allow painting where this layer is opaque (or, for a mask, white), "
                      "replacing any current paint mask. Works when painting in the 3D viewport. "
                      "Not saved to the PSD")
    bl_options = {'REGISTER'}

    @classmethod
    def poll(cls, context):
        props = context.scene.bpsd_props
        idx = props.active_layer_index
        if not (0 <= idx < len(props.layer_list)):
            return False
        item = props.layer_list[idx]
        if not props.active_is_mask and item.layer_type not in {'LAYER', 'SMART'}:
            cls.poll_message_set("Select a pixel layer or a mask")
            return False
        return True

    def execute(self, context):
        props = context.scene.bpsd_props
        idx = props.active_layer_index
        item = props.layer_list[idx]
        is_mask = props.active_is_mask

        src = ui_ops.find_loaded_image(props.active_psd_path, idx, is_mask, item.layer_id)
        if not src:
            bpy.ops.bpsd.load_layer('EXEC_DEFAULT', layer_path=item.path, layer_id=item.layer_id)
            src = ui_ops.find_loaded_image(props.active_psd_path, idx, is_mask, item.layer_id)
        if not src:
            self.report({'ERROR'}, "Layer image could not be loaded.")
            return {'CANCELLED'}

        w, h = src.size
        px = np.empty(w * h * 4, dtype=np.float32)
        src.pixels.foreach_get(px)
        px = px.reshape(-1, 4)
        sel = px[:, 0] if is_mask else px[:, 3]

        out = np.empty_like(px)
        out[:, 0] = out[:, 1] = out[:, 2] = sel
        out[:, 3] = 1.0

        img = bpy.data.images.get(MASK_IMAGE_NAME)
        if img is None or tuple(img.size) != (w, h):
            if img is not None:
                bpy.data.images.remove(img)
            img = bpy.data.images.new(MASK_IMAGE_NAME, width=w, height=h, alpha=True)
        img.colorspace_settings.name = 'Non-Color'
        img.pixels.foreach_set(out.ravel())
        img.update()
        img.pack()  # keeps it from counting as an unsaved image
        img[SOURCE_KEY] = f"{item.name} (mask)" if is_mask else item.name

        ip = context.scene.tool_settings.image_paint
        ip.stencil_image = img
        ip.use_stencil_layer = True
        ip.invert_stencil = True   # paint where the selection is white

        # The stencil is read through the mesh's stencil UV map: point it at
        # the UVs this layer is drawn with.
        meshes = {o.data for o in context.selected_objects if o.type == 'MESH'}
        if context.active_object and context.active_object.type == 'MESH':
            meshes.add(context.active_object.data)
        for mesh in meshes:
            i = _stencil_uv_index(mesh, item.uv_override)
            if i >= 0:
                mesh.uv_layer_stencil_index = i

        ui_ops.tag_redraw_views(context)
        self.report({'INFO'}, f"Painting limited to '{img[SOURCE_KEY]}'.")
        return {'FINISHED'}


class BPSD_OT_clear_paint_mask(bpy.types.Operator):
    bl_idname = "bpsd.clear_paint_mask"
    bl_label = "Clear Paint Mask"
    bl_description = "Paint everywhere again"
    bl_options = {'REGISTER'}

    def execute(self, context):
        ip = context.scene.tool_settings.image_paint
        img = bpy.data.images.get(MASK_IMAGE_NAME)
        if ip.stencil_image == img:
            ip.stencil_image = None
            ip.use_stencil_layer = False
            ip.invert_stencil = False
        if img is not None:
            bpy.data.images.remove(img)
        ui_ops.tag_redraw_views(context)
        return {'FINISHED'}


class BPSD_OT_invert_paint_mask(bpy.types.Operator):
    bl_idname = "bpsd.invert_paint_mask"
    bl_label = "Invert Paint Mask"
    bl_description = "Paint outside the selection instead of inside it"
    bl_options = {'REGISTER'}

    def execute(self, context):
        ip = context.scene.tool_settings.image_paint
        ip.invert_stencil = not ip.invert_stencil
        ui_ops.tag_redraw_views(context)
        return {'FINISHED'}


def draw_paint_mask(layout, context, props):
    ip = context.scene.tool_settings.image_paint
    img = get_paint_mask(context)

    if img is not None:
        row = layout.row(align=True)
        row.scale_y = 0.8
        row.alert = True
        inside = ip.invert_stencil
        row.label(text=f"Painting {'inside' if inside else 'outside'}: {img[SOURCE_KEY]}", icon='SELECT_SET')
        row.operator("bpsd.invert_paint_mask", text="", icon='ARROW_LEFTRIGHT')
        row.operator("bpsd.clear_paint_mask", text="", icon='X')

    row = layout.row(align=True)
    row.scale_y = 0.8
    text = "Paint Inside This Mask" if props.active_is_mask else "Paint Inside This Layer"
    row.operator("bpsd.set_paint_mask", text=text, icon='SELECT_SET')
