"""The stencil mask: limit painting to a selection, like a selection in Photoshop.

Uses Blender's texture-paint Stencil Mask. The stencil is one greyscale image the size of the PSD canvas, white =
selected; Blender paints where the stencil is *black*, so Invert stays on. It is made empty, from a layer's
transparency or mask (combined with what's there: add, subtract, intersect, exclude) or from the mesh's selected
faces, and it can be painted itself: clicking its name in the sidebar makes it the paint target. Nothing is written
to the PSD; the image is packed so it doesn't count as unsaved.

Painting the stencil while it is the stencil masks every stroke with itself (Blender samples the stencil when a
stroke starts), so while it is the paint target the stencil is switched off, painted in Single Image mode, and the
PSD material shows it instead: the unselected parts tinted red, as Photoshop's Quick Mask does
(node_ops.build_psd_tree's "Stencil" nodes). Its image node only holds the image while it is shown, and only if the
material has a texture slot left (sync_nodes).

Painting a mask or the stencil switches the brush to white / black; the colours from before come back when a
colour layer is the paint target again (update_brush_colors).
"""
import bpy
import numpy as np
from . import ui_ops

MASK_IMAGE_NAME = "BPSD Paint Mask"
SOURCE_KEY = "bpsd_paint_mask_source"
# Tags of the stencil's image node and view switch in the PSD node group
NODE_KEY = "bpsd_stencil_node"
VIEW_KEY = "bpsd_stencil_view"


def stencil_image():
    return bpy.data.images.get(MASK_IMAGE_NAME)


def get_paint_mask(context):
    """The stencil image if one is in use, else None."""
    return stencil_image()


def _stencil_uv_index(mesh, uv_name):
    uvs = mesh.uv_layers
    if uv_name and uv_name in uvs:
        return uvs.find(uv_name)
    # The PSD node group samples with the render-active UV map by default.
    for i, uv in enumerate(uvs):
        if uv.active_render:
            return i
    return uvs.active_index


def _meshes(context):
    objs = [o for o in context.selected_objects if o.type == 'MESH']
    if context.active_object and context.active_object.type == 'MESH' and context.active_object not in objs:
        objs.append(context.active_object)
    return objs


def _psd_group(props):
    return bpy.data.node_groups.get(ui_ops.get_psd_group_name(props.active_psd_path))


def sync_nodes(props):
    """Show the stencil in the PSD node group, tinted red, while it is painted - and only then: its image takes one of
    the material's texture slots, and a material past the GPU's limit draws pink. With no slot left there is no
    tint; the Image Editor still shows the stencil."""
    ng = _psd_group(props)
    if ng is None:
        return
    img = stencil_image()
    show = bool(props.stencil_is_target and img is not None)
    if show:
        from . import node_ops
        limit = node_ops.texture_limit()
        if limit is not None and node_ops.texture_use(ng, exclude={img.name}) + 1 > limit:
            print("BPSD: the material has no texture slot left for the stencil preview")
            show = False
    for node in ng.nodes:
        if node.get(NODE_KEY):
            want = img if show else None
            if node.image != want:
                node.image = want
        elif node.get(VIEW_KEY):
            value = 1.0 if show else 0.0
            if node.outputs[0].default_value != value:
                node.outputs[0].default_value = value


# --- brush colours --------------------------------------------------------------------------------------------------

def _color_owner(context):
    """What holds the brush colours: the unified paint settings when they are shared, else the brush."""
    ts = context.scene.tool_settings
    ip = ts.image_paint
    ups = getattr(ip, "unified_paint_settings", None) or getattr(ts, "unified_paint_settings", None)
    if ups is not None and getattr(ups, "use_unified_color", False):
        return ups
    return ip.brush


def update_brush_colors(context):
    """White / black while a mask or the stencil is painted; the colours from before when back on a colour layer."""
    props = context.scene.bpsd_props
    owner = _color_owner(context)
    if owner is None:
        return
    painting_mask = props.stencil_is_target or (
        props.active_is_mask and 0 <= props.active_layer_index < len(props.layer_list))
    try:
        if painting_mask and not props.saved_colors_valid:
            props.saved_color = tuple(owner.color)
            props.saved_secondary_color = tuple(owner.secondary_color)
            props.saved_colors_valid = True
            owner.color = (1.0, 1.0, 1.0)
            owner.secondary_color = (0.0, 0.0, 0.0)
        elif not painting_mask and props.saved_colors_valid:
            owner.color = tuple(props.saved_color)
            owner.secondary_color = tuple(props.saved_secondary_color)
            props.saved_colors_valid = False
    except Exception as e:          # a linked brush that can't be edited
        print(f"BPSD: could not set the brush colours: {e}")


# --- the stencil image ----------------------------------------------------------------------------------------------

def read_stencil():
    """The stencil's selection as an (h, w) array, bottom row first, or None."""
    img = stencil_image()
    if img is None:
        return None
    w, h = img.size
    px = np.empty(w * h * 4, np.float32)
    img.pixels.foreach_get(px)
    return px.reshape(h, w, 4)[:, :, 0].copy()


def combine(old, new, op):
    """Selections a (what's there) and b (new), 0-1, as Photoshop combines selections."""
    if old is None or old.shape != new.shape or op == 'REPLACE':
        return new
    if op == 'ADD':
        return old + new - old * new
    if op == 'SUBTRACT':
        return old * (1.0 - new)
    if op == 'INTERSECT':
        return old * new
    if op == 'EXCLUDE':
        return old + new - 2.0 * old * new
    raise ValueError(op)


def set_stencil(context, selection, source, op='REPLACE'):
    """Make selection ((h, w), 0-1, bottom row first) the stencil, or combine it with the one there."""
    props = context.scene.bpsd_props
    h, w = selection.shape
    selection = np.clip(combine(read_stencil(), selection.astype(np.float32), op), 0.0, 1.0)

    img = stencil_image()
    if img is None or tuple(img.size) != (w, h):
        if img is not None:
            bpy.data.images.remove(img)
        img = bpy.data.images.new(MASK_IMAGE_NAME, width=w, height=h, alpha=True)
    img.colorspace_settings.name = 'Non-Color'
    out = np.empty((h, w, 4), np.float32)
    out[..., 0] = out[..., 1] = out[..., 2] = selection
    out[..., 3] = 1.0
    img.pixels.foreach_set(out.ravel())
    img.update()
    img.pack()                          # keeps it from counting as an unsaved image
    if op == 'REPLACE' or not img.get(SOURCE_KEY):
        img[SOURCE_KEY] = source
    elif source not in img[SOURCE_KEY]:
        img[SOURCE_KEY] = f"{img[SOURCE_KEY]} {'+-&^'['ADD SUBTRACT INTERSECT EXCLUDE'.split().index(op)]} {source}"

    ip = context.scene.tool_settings.image_paint
    ip.stencil_image = img
    ip.use_stencil_layer = not props.stencil_is_target
    ip.invert_stencil = True            # paint where the selection is white

    # The stencil is read through the mesh's stencil UV map: point it at the UVs the layers are drawn with
    index = props.active_layer_index
    uv_name = props.layer_list[index].uv_override if 0 <= index < len(props.layer_list) else ""
    for obj in _meshes(context):
        i = _stencil_uv_index(obj.data, uv_name)
        if i >= 0:
            obj.data.uv_layer_stencil_index = i
    sync_nodes(props)
    ui_ops.tag_redraw_views(context)
    return img


def delete_stencil(context):
    props = context.scene.bpsd_props
    was_target = props.stencil_is_target
    if was_target:
        leave_target(context)
    ip = context.scene.tool_settings.image_paint
    img = stencil_image()
    if img is not None and ip.stencil_image == img:
        ip.stencil_image = None
    ip.use_stencil_layer = False
    if img is not None:
        bpy.data.images.remove(img)
    sync_nodes(props)
    if was_target:
        _back_to_layer(context)
    ui_ops.tag_redraw_views(context)


def make_target(context):
    """Paint the stencil itself."""
    props = context.scene.bpsd_props
    img = stencil_image()
    if img is None:
        return False
    props.stencil_is_target = True
    ip = context.scene.tool_settings.image_paint
    ip.use_stencil_layer = False         # else it masks its own strokes
    if ip.mode != 'IMAGE':
        # Painted as a single image, so it needn't be in the material (where it would take a texture slot)
        props.stencil_paint_mode = ip.mode
        ip.mode = 'IMAGE'
    sync_nodes(props)
    ui_ops.focus_paint_image(context, img)
    update_brush_colors(context)
    return True


def leave_target(context):
    """The stencil stops being the paint target (selecting a layer does this) and limits painting again."""
    props = context.scene.bpsd_props
    if not props.stencil_is_target:
        return
    props.stencil_is_target = False
    ip = context.scene.tool_settings.image_paint
    if props.stencil_paint_mode:
        ip.mode = props.stencil_paint_mode
        props.stencil_paint_mode = ""
    img = stencil_image()
    if img is not None:
        ip.stencil_image = img
        ip.use_stencil_layer = True
        ip.invert_stencil = True
    sync_nodes(props)


def paint_through(context):
    """A new stencil from faces or a layer is there to paint the layer through: stop painting the stencil itself."""
    if context.scene.bpsd_props.stencil_is_target:
        leave_target(context)
        _back_to_layer(context)


def _back_to_layer(context):
    props = context.scene.bpsd_props
    index = props.active_layer_index
    if 0 <= index < len(props.layer_list):
        item = props.layer_list[index]
        bpy.ops.bpsd.select_layer('EXEC_DEFAULT', index=index, path=item.path, layer_id=item.layer_id,
                                  is_mask=props.active_is_mask)
    else:
        update_brush_colors(context)


# --- sources ----------------------------------------------------------------------------------------------------------

def _canvas_size(props):
    return max(int(props.psd_width), 1), max(int(props.psd_height), 1)


def layer_selection(context, index, use_mask):
    """A layer's transparency (or its mask), canvas sized, bottom row first; None if it has none."""
    props = context.scene.bpsd_props
    item = props.layer_list[index]
    if not use_mask and item.layer_type not in {'LAYER', 'SMART', 'TEXT', 'SHAPE'}:
        return None
    src = ui_ops.find_loaded_image(props.active_psd_path, index, use_mask, item.layer_id)
    if src is None:
        was_mask = props.active_is_mask
        props.active_is_mask = use_mask           # load_layer loads the colour or the mask by this
        try:
            bpy.ops.bpsd.load_layer('EXEC_DEFAULT', layer_path=item.path, layer_id=item.layer_id)
        finally:
            props.active_is_mask = was_mask
        src = ui_ops.find_loaded_image(props.active_psd_path, index, use_mask, item.layer_id)
    if src is None:
        return None
    w, h = src.size
    px = np.empty(w * h * 4, np.float32)
    src.pixels.foreach_get(px)
    px = px.reshape(h, w, 4)
    return (px[:, :, 0] if use_mask else px[:, :, 3]).copy()


def _face_uv_triangles(context):
    """UV triangles (n, 3, 2) of the selected faces of the selected meshes, in the stencil's UV map."""
    tris = []
    props = context.scene.bpsd_props
    index = props.active_layer_index
    uv_name = props.layer_list[index].uv_override if 0 <= index < len(props.layer_list) else ""
    for obj in _meshes(context):
        if obj.mode == 'EDIT':
            obj.update_from_editmode()
        mesh = obj.data
        uv_index = _stencil_uv_index(mesh, uv_name)
        if uv_index < 0:
            continue
        uv_data = mesh.uv_layers[uv_index].data
        mesh.calc_loop_triangles()
        n_tris = len(mesh.loop_triangles)
        if not n_tris:
            continue
        loops = np.empty(n_tris * 3, np.int32)
        mesh.loop_triangles.foreach_get("loops", loops)
        polys = np.empty(n_tris, np.int32)
        mesh.loop_triangles.foreach_get("polygon_index", polys)
        selected = np.zeros(len(mesh.polygons), bool)
        mesh.polygons.foreach_get("select", selected)
        uvs = np.empty(len(uv_data) * 2, np.float32)
        uv_data.foreach_get("uv", uvs)
        uvs = uvs.reshape(-1, 2)
        keep = selected[polys]
        tris.append(uvs[loops.reshape(-1, 3)[keep]])
    return np.concatenate(tris) if tris else np.zeros((0, 3, 2), np.float32)


def _raster_gpu(tris, w, h):
    import gpu
    from gpu_extras.batch import batch_for_shader
    from mathutils import Matrix
    offscreen = gpu.types.GPUOffScreen(w, h)
    try:
        with offscreen.bind():
            fb = gpu.state.active_framebuffer_get()
            fb.clear(color=(0.0, 0.0, 0.0, 1.0))
            with gpu.matrix.push_pop(), gpu.matrix.push_pop_projection():
                gpu.matrix.load_matrix(Matrix.Identity(4))
                gpu.matrix.load_projection_matrix(Matrix.Identity(4))
                pos = np.zeros((len(tris) * 3, 3), np.float32)
                pos[:, :2] = tris.reshape(-1, 2) * 2.0 - 1.0
                shader = gpu.shader.from_builtin('UNIFORM_COLOR')
                batch = batch_for_shader(shader, 'TRIS', {"pos": pos})
                shader.uniform_float("color", (1.0, 1.0, 1.0, 1.0))
                gpu.state.blend_set('NONE')
                batch.draw(shader)
            buffer = fb.read_color(0, 0, w, h, 4, 0, 'FLOAT')
        buffer.dimensions = w * h * 4
        px = np.array(buffer, dtype=np.float32)
    finally:
        offscreen.free()
    return px.reshape(h, w, 4)[:, :, 0].copy()


def _raster_numpy(tris, w, h):
    out = np.zeros((h, w), np.float32)
    for tri in tris:
        p = tri * (w, h)
        x0, y0 = np.floor(p.min(axis=0)).astype(int)
        x1, y1 = np.ceil(p.max(axis=0)).astype(int)
        x0, y0, x1, y1 = max(x0, 0), max(y0, 0), min(x1, w), min(y1, h)
        if x0 >= x1 or y0 >= y1:
            continue
        xs, ys = np.meshgrid(np.arange(x0, x1) + 0.5, np.arange(y0, y1) + 0.5)
        (ax, ay), (bx, by), (cx, cy) = p
        d = (by - cy) * (ax - cx) + (cx - bx) * (ay - cy)
        if abs(d) < 1e-12:
            continue
        l1 = ((by - cy) * (xs - cx) + (cx - bx) * (ys - cy)) / d
        l2 = ((cy - ay) * (xs - cx) + (ax - cx) * (ys - cy)) / d
        inside = (l1 >= 0) & (l2 >= 0) & (l1 + l2 <= 1)
        out[y0:y1, x0:x1][inside] = 1.0
    return out


def faces_selection(context):
    props = context.scene.bpsd_props
    w, h = _canvas_size(props)
    tris = _face_uv_triangles(context)
    if not len(tris):
        return None
    if not bpy.app.background:
        try:
            return _raster_gpu(tris, w, h)
        except Exception as e:
            print(f"BPSD: GPU raster failed, using the slow path: {e}")
    return _raster_numpy(tris, w, h)


# --- operators --------------------------------------------------------------------------------------------------------

STENCIL_OPS = [
    ('REPLACE', "Replace", "Make the stencil from this", 'SELECT_SET'),
    ('ADD', "Add", "Add this to the stencil (Shift-click)", 'SELECT_EXTEND'),
    ('SUBTRACT', "Subtract", "Take this out of the stencil (Ctrl-click)", 'SELECT_SUBTRACT'),
    ('INTERSECT', "Intersect", "Keep the stencil only where this is too (Shift+Ctrl-click)", 'SELECT_INTERSECT'),
    ('EXCLUDE', "Exclude", "Keep the parts where only one of the two is", 'SELECT_DIFFERENCE'),
]


def _connected(context):
    props = context.scene.bpsd_props
    return bool(props.active_psd_path) and len(props.layer_list) > 0


class BPSD_OT_stencil_button(bpy.types.Operator):
    bl_idname = "bpsd.stencil_button"
    bl_label = "Stencil Mask"
    bl_options = {'REGISTER'}

    @classmethod
    def description(cls, context, properties):
        if stencil_image() is not None:
            return "Delete the stencil mask"
        return "New stencil mask: an empty selection to paint (white = paint here), which then limits painting"

    @classmethod
    def poll(cls, context):
        return _connected(context) or stencil_image() is not None

    def execute(self, context):
        if stencil_image() is not None:
            delete_stencil(context)
            return {'FINISHED'}
        return bpy.ops.bpsd.new_stencil('EXEC_DEFAULT', source='EMPTY')


class BPSD_OT_new_stencil(bpy.types.Operator):
    bl_idname = "bpsd.new_stencil"
    bl_label = "New Stencil"
    bl_options = {'REGISTER'}

    source: bpy.props.EnumProperty(items=[
        ('EMPTY', "Empty", "An empty stencil to paint (white = paint here)"),
        ('FACES', "From Selected Faces", "Select the mesh's selected faces"),
        ('LAYER', "From Layer", "Select where the selected layer is opaque (for a mask, white)"),
    ]) # type: ignore

    @classmethod
    def description(cls, context, properties):
        return {"EMPTY": "New empty stencil mask, to paint (white = paint here)",
                "FACES": "New stencil mask from the selected faces of the selected meshes",
                "LAYER": "New stencil mask from where the selected layer is opaque (for a mask, white)",
                }[properties.source]

    @classmethod
    def poll(cls, context):
        return _connected(context)

    def execute(self, context):
        props = context.scene.bpsd_props
        w, h = _canvas_size(props)
        if self.source == 'EMPTY':
            set_stencil(context, np.zeros((h, w), np.float32), "Stencil")
            make_target(context)
            return {'FINISHED'}
        if self.source == 'FACES':
            selection = faces_selection(context)
            if selection is None:
                self.report({'ERROR'}, "No faces are selected on the selected meshes.")
                return {'CANCELLED'}
            set_stencil(context, selection, "Selected Faces")
            paint_through(context)
            return {'FINISHED'}
        return bpy.ops.bpsd.stencil_from_layer('EXEC_DEFAULT', op='REPLACE')


class BPSD_OT_stencil_from_layer(bpy.types.Operator):
    bl_idname = "bpsd.stencil_from_layer"
    bl_label = "Stencil from Layer"
    bl_options = {'REGISTER'}

    op: bpy.props.EnumProperty(items=[i[:3] for i in STENCIL_OPS], default='REPLACE',
                               options={'SKIP_SAVE'}) # type: ignore

    @classmethod
    def description(cls, context, properties):
        if properties.op == 'REPLACE':
            return ("Stencil mask from where this layer is opaque (from a mask, white): limits painting to it.\n"
                    "Shift: add to the stencil, Ctrl: subtract, Shift+Ctrl: intersect")
        return next(i[2] for i in STENCIL_OPS if i[0] == properties.op)

    @classmethod
    def poll(cls, context):
        props = context.scene.bpsd_props
        index = props.active_layer_index
        if not (0 <= index < len(props.layer_list)):
            return False
        item = props.layer_list[index]
        if not (props.active_is_mask and item.has_mask) and item.layer_type not in {'LAYER', 'SMART', 'TEXT', 'SHAPE'}:
            cls.poll_message_set("Select a pixel layer or a mask")
            return False
        return True

    def invoke(self, context, event):
        if self.op == 'REPLACE':
            if event.shift and event.ctrl:
                self.op = 'INTERSECT'
            elif event.shift:
                self.op = 'ADD'
            elif event.ctrl:
                self.op = 'SUBTRACT'
        return self.execute(context)

    def execute(self, context):
        props = context.scene.bpsd_props
        index = props.active_layer_index
        item = props.layer_list[index]
        use_mask = bool(props.active_is_mask and item.has_mask and not props.stencil_is_target)
        selection = layer_selection(context, index, use_mask)
        if selection is None:
            self.report({'ERROR'}, "The layer could not be loaded.")
            return {'CANCELLED'}
        set_stencil(context, selection, f"{item.name} (mask)" if use_mask else item.name, self.op)
        if self.op == 'REPLACE':
            paint_through(context)
        return {'FINISHED'}


class BPSD_OT_stencil_target(bpy.types.Operator):
    bl_idname = "bpsd.stencil_target"
    bl_label = "Paint Stencil"
    bl_description = "Paint the stencil mask (white = paint here). Select a layer to paint through it again"
    bl_options = {'REGISTER'}

    def execute(self, context):
        if not make_target(context):
            return {'CANCELLED'}
        return {'FINISHED'}


class BPSD_OT_clear_paint_mask(bpy.types.Operator):
    bl_idname = "bpsd.clear_paint_mask"
    bl_label = "Delete Stencil"
    bl_description = "Delete the stencil mask: paint everywhere again"
    bl_options = {'REGISTER'}

    def execute(self, context):
        delete_stencil(context)
        return {'FINISHED'}


class BPSD_OT_invert_paint_mask(bpy.types.Operator):
    bl_idname = "bpsd.invert_paint_mask"
    bl_label = "Invert Stencil"
    bl_description = "Invert the stencil mask: paint outside the selection instead of inside it"
    bl_options = {'REGISTER'}

    @classmethod
    def poll(cls, context):
        return stencil_image() is not None

    def execute(self, context):
        img = stencil_image()
        w, h = img.size
        px = np.empty(w * h * 4, np.float32)
        img.pixels.foreach_get(px)
        px = px.reshape(-1, 4)
        px[:, :3] = 1.0 - px[:, :3]
        img.pixels.foreach_set(px.ravel())
        img.update()
        img.pack()
        ui_ops.tag_redraw_views(context)
        return {'FINISHED'}


class BPSD_MT_new_stencil(bpy.types.Menu):
    bl_label = "New Stencil"

    def draw(self, context):
        layout = self.layout
        layout.operator("bpsd.new_stencil", text="Empty", icon='SELECT_SET').source = 'EMPTY'
        layout.operator("bpsd.new_stencil", text="From Selected Faces", icon='FACESEL').source = 'FACES'
        layout.operator("bpsd.new_stencil", text="From Layer", icon='IMAGE_ALPHA').source = 'LAYER'


class BPSD_MT_stencil_from_layer(bpy.types.Menu):
    bl_label = "Stencil from Layer"

    def draw(self, context):
        layout = self.layout
        for op, text, _, icon in STENCIL_OPS:
            layout.operator("bpsd.stencil_from_layer", text=text, icon=icon).op = op


def draw_stencil_bar(layout, context, props):
    """The stencil, below the layer toolbar while there is one: its name paints it, then invert and delete."""
    img = stencil_image()
    if img is None:
        return
    row = layout.row(align=True)
    row.alert = props.stencil_is_target         # red while painting it, like a selected mask
    label = f"Stencil: {img.get(SOURCE_KEY, '')}" if img.get(SOURCE_KEY) not in (None, "", "Stencil") else "Stencil"
    row.operator("bpsd.stencil_target", text=label, icon='SELECT_SET', depress=props.stencil_is_target)
    row.operator("bpsd.invert_paint_mask", text="", icon='ARROW_LEFTRIGHT')
    row.operator("bpsd.clear_paint_mask", text="", icon='X')


classes = (
    BPSD_OT_stencil_button,
    BPSD_OT_new_stencil,
    BPSD_OT_stencil_from_layer,
    BPSD_OT_stencil_target,
    BPSD_OT_clear_paint_mask,
    BPSD_OT_invert_paint_mask,
    BPSD_MT_new_stencil,
    BPSD_MT_stencil_from_layer,
)
