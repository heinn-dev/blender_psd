import bpy
import numpy as np
from . import ui_ops
from . import node_ops

TEMP_BAKE_NAME = "BPSD_Bake_Temp"
TEMP_NODE_TAG = "bpsd_bake_target"


def _active_layer(props):
    idx = props.active_layer_index
    if 0 <= idx < len(props.layer_list):
        return idx, props.layer_list[idx]
    return idx, None


def _bake_objects(context):
    objs = [o for o in context.selected_objects if o.type == 'MESH']
    active = context.active_object
    if active and active.type == 'MESH' and active not in objs:
        objs.append(active)
    return objs


def _linear_to_srgb(x):
    x = np.clip(x, 0.0, 1.0)
    return np.where(x <= 0.0031308, x * 12.92, 1.055 * np.power(x, 1.0 / 2.4) - 0.055).astype(np.float32)


def _set_attr(restore, obj, attr, value):
    """Set obj.attr = value and queue putting the old value back."""
    old = getattr(obj, attr)
    setattr(obj, attr, value)
    restore.append(lambda: setattr(obj, attr, old))


class _BakeToLayer:
    """Shared Cycles bake into the active layer (or its mask).

    Subclasses set bake_type / label and implement prepare() and to_pixels().
    Every scene change made for the bake is undone afterwards, in reverse.
    """
    bake_type = 'AO'
    bake_label = "AO"

    samples: bpy.props.IntProperty(
        name="Samples", default=64, min=1, soft_max=1024,
        description="Cycles samples used for the bake") # type: ignore
    margin: bpy.props.IntProperty(
        name="Margin", default=16, min=0, soft_max=64, subtype='PIXEL',
        description="Pixels to extend the bake past UV island edges") # type: ignore

    @classmethod
    def poll(cls, context):
        props = context.scene.bpsd_props
        _, item = _active_layer(props)
        if item is None or not props.active_psd_path:
            return False
        if not props.active_is_mask and item.layer_type != 'LAYER':
            cls.poll_message_set("Can only bake into pixel layers or masks")
            return False
        if not _bake_objects(context):
            cls.poll_message_set("Select a mesh object to bake from")
            return False
        return True

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(
            self, title=f"Bake {self.bake_label} (replaces layer pixels)")

    # --- hooks ---
    def prepare(self, context, objs, materials, restore):
        """Adjust the scene for this bake; queue undo callables in `restore`."""

    def bake_kwargs(self):
        return {}

    def to_pixels(self, src, is_mask):
        """Baked float RGBA (N, 4), alpha = coverage -> layer RGBA (N, 4)."""
        raise NotImplementedError

    # --- shared ---
    def execute(self, context):
        scene = context.scene
        props = scene.bpsd_props
        idx, item = _active_layer(props)
        is_mask = props.active_is_mask

        if item.temp_channel_active:
            self.report({'WARNING'}, "Finish or cancel the channel edit first.")
            return {'CANCELLED'}

        target = ui_ops.find_loaded_image(props.active_psd_path, idx, is_mask, item.layer_id)
        if not target:
            bpy.ops.bpsd.load_layer('EXEC_DEFAULT', layer_path=item.path, layer_id=item.layer_id)
            target = ui_ops.find_loaded_image(props.active_psd_path, idx, is_mask, item.layer_id)
        if not target:
            self.report({'ERROR'}, "Layer image could not be loaded.")
            return {'CANCELLED'}

        objs = _bake_objects(context)

        # Every material on a baked object needs an active image node, or the bake fails.
        materials = []
        for obj in objs:
            if not obj.data.uv_layers:
                self.report({'ERROR'}, f"'{obj.name}' has no UV map.")
                return {'CANCELLED'}
            mats = [s.material for s in obj.material_slots]
            if not mats or any(m is None for m in mats):
                self.report({'ERROR'}, f"'{obj.name}' needs a material in every slot to bake.")
                return {'CANCELLED'}
            for m in mats:
                if m not in materials:
                    materials.append(m)
        for m in materials:
            if not m.node_tree:
                self.report({'ERROR'}, f"Material '{m.name}' has no node tree.")
                return {'CANCELLED'}

        w, h = target.size
        old = bpy.data.images.get(TEMP_BAKE_NAME)
        if old:
            bpy.data.images.remove(old)
        bake_img = bpy.data.images.new(TEMP_BAKE_NAME, width=w, height=h, alpha=True, float_buffer=True)
        bake_img.colorspace_settings.name = 'Non-Color'
        # Start fully transparent and bake without clearing, so alpha marks
        # exactly the pixels the bake wrote (UV islands + margin).
        bake_img.pixels.foreach_set(np.zeros(w * h * 4, dtype=np.float32))

        view_layer = context.view_layer
        prev_active = view_layer.objects.active
        prev_mode = prev_active.mode if prev_active else 'OBJECT'
        prev_selection = list(context.selected_objects)
        restore = []

        ok = False
        try:
            if prev_mode != 'OBJECT':
                bpy.ops.object.mode_set(mode='OBJECT')

            for o in prev_selection:
                o.select_set(False)
            for o in objs:
                o.select_set(True)
            if prev_active not in objs:
                view_layer.objects.active = objs[0]

            _set_attr(restore, scene.render, "engine", 'CYCLES')
            _set_attr(restore, scene.cycles, "samples", self.samples)

            if item.uv_override:
                for obj in objs:
                    uvs = obj.data.uv_layers
                    if item.uv_override in uvs:
                        old_uv = uvs.active.name
                        uvs.active = uvs[item.uv_override]
                        restore.append(lambda uvs=uvs, n=old_uv: setattr(uvs, "active", uvs[n]) if n in uvs else None)

            self.prepare(context, objs, materials, restore)

            for m in materials:
                nt = m.node_tree
                prev_node = nt.nodes.active
                node = nt.nodes.new('ShaderNodeTexImage')
                node.image = bake_img
                node[TEMP_NODE_TAG] = True
                node.location = (-2000, 0)
                nt.nodes.active = node

                def _undo(nt=nt, node=node, prev_node=prev_node):
                    nt.nodes.remove(node)
                    if prev_node is not None:
                        nt.nodes.active = prev_node
                restore.append(_undo)

            bpy.ops.object.bake(
                'EXEC_DEFAULT',
                type=self.bake_type,
                use_clear=False,
                margin=self.margin,
                target='IMAGE_TEXTURES',
                use_selected_to_active=False,
                **self.bake_kwargs(),
            )
            ok = True
        except Exception as e:
            self.report({'ERROR'}, f"Bake failed: {e}")
        finally:
            for fn in reversed(restore):
                try:
                    fn()
                except Exception as e:
                    print(f"BPSD: bake cleanup step failed: {e}")

            for o in context.selected_objects:
                o.select_set(False)
            for o in prev_selection:
                o.select_set(True)
            view_layer.objects.active = prev_active
            if prev_active and prev_mode != 'OBJECT':
                try:
                    bpy.ops.object.mode_set(mode=prev_mode)
                except Exception:
                    pass

        if not ok:
            bpy.data.images.remove(bake_img)
            return {'CANCELLED'}

        src = np.empty(w * h * 4, dtype=np.float32)
        bake_img.pixels.foreach_get(src)
        bpy.data.images.remove(bake_img)
        src = src.reshape(-1, 4)
        if src[:, 3].max() <= 0.0:
            src[:, 3] = 1.0

        out = self.to_pixels(src, is_mask)
        target.pixels.foreach_set(out.ravel())
        target.update()
        ui_ops.commit_external_pixels(context, [target])

        # Pixels no longer match what was loaded from the PSD.
        if ui_ops.SRC_DIGEST in target:
            del target[ui_ops.SRC_DIGEST]
        item.is_bpsd_dirty = True

        if is_mask:
            # The node builder leaves out masks Photoshop reported blank (and
            # masks that weren't loaded yet), so the material kept ignoring
            # the bake until a reload re-read the PSD. Rebuild with it in -
            # build_psd_tree, not create_psd_nodes, which reloads layers first.
            item.mask_blank = False
            ng = bpy.data.node_groups.get(ui_ops.get_psd_group_name(props.active_psd_path))
            if ng:
                try:
                    node_ops.build_psd_tree(ng, props)
                except Exception as e:
                    print(f"BPSD: could not rebuild nodes after mask bake: {e}")

        ui_ops.focus_image_editor(context, target)
        ui_ops.tag_redraw_views(context)
        self.report({'INFO'}, f"Baked {self.bake_label} into '{item.name}'{' mask' if is_mask else ''}.")
        return {'FINISHED'}


def _gray(value, coverage, is_mask, outside):
    """Single-channel bake -> RGBA. Masks are opaque with `outside` off the UVs."""
    out = np.empty((value.shape[0], 4), dtype=np.float32)
    if is_mask:
        v = value * coverage + outside * (1.0 - coverage)
        out[:, 0] = out[:, 1] = out[:, 2] = v
        out[:, 3] = 1.0
    else:
        out[:, 0] = out[:, 1] = out[:, 2] = value
        out[:, 3] = coverage
    return out


class BPSD_OT_bake_ao(_BakeToLayer, bpy.types.Operator):
    bl_idname = "bpsd.bake_ao"
    bl_label = "Bake AO to Layer"
    bl_description = ("Bake ambient occlusion of the selected mesh(es) into the active layer "
                      "(or its mask) using Cycles. Replaces the layer's pixels")
    bl_options = {'REGISTER'}

    bake_type = 'AO'
    bake_label = "AO"

    distance: bpy.props.FloatProperty(
        name="Distance", default=1.0, min=0.0, soft_max=10.0, subtype='DISTANCE',
        description="How far occluders are looked for") # type: ignore

    def prepare(self, context, objs, materials, restore):
        world = context.scene.world
        if world:
            _set_attr(restore, world.light_settings, "distance", self.distance)

    def to_pixels(self, src, is_mask):
        ao = np.clip(src[:, 0], 0.0, 1.0)
        coverage = np.clip(src[:, 3], 0.0, 1.0)
        # Outside the UVs a mask stays fully revealing.
        return _gray(ao, coverage, is_mask, outside=1.0)


def _swap_surface(materials, restore, build):
    """Temporarily feed each material's Cycles output from build(node_tree),
    which returns the shader output socket to use. Undone via `restore`."""
    for m in materials:
        nt = m.node_tree
        output = nt.get_output_node('CYCLES')
        if output is None:
            output = nt.nodes.new('ShaderNodeOutputMaterial')
            restore.append(lambda nt=nt, n=output: nt.nodes.remove(n))
        surface = output.inputs['Surface']
        old_from = [l.from_socket for l in surface.links]
        for l in list(surface.links):
            nt.links.remove(l)

        before = set(nt.nodes)
        socket = build(nt)
        added = [n for n in nt.nodes if n not in before]
        for i, n in enumerate(added):
            n.location = (output.location.x - 300 * (len(added) - i), output.location.y - 400)
        nt.links.new(socket, surface)

        def _undo(nt=nt, added=added, surface=surface, old_from=old_from):
            for n in added:
                nt.nodes.remove(n)
            for sock in old_from:
                nt.links.new(sock, surface)
        restore.append(_undo)


def _viewport_shading(context):
    """The 3D view shading the bake should match: the one the button was
    clicked in, else the first 3D view on screen."""
    space = getattr(context, "space_data", None)
    if space is not None and space.type == 'VIEW_3D':
        return space.shading
    screen = context.screen
    if screen:
        for area in screen.areas:
            if area.type == 'VIEW_3D':
                return area.spaces.active.shading
    return None


def _viewport_hdri(context):
    """(studio light, rotation, intensity) of the viewport's Material Preview HDRI."""
    prefs = context.preferences
    worlds = {sl.name: sl for sl in prefs.studio_lights if sl.type == 'WORLD'}
    shading = _viewport_shading(context)
    rot, strength, name = 0.0, 1.0, ""
    if shading is not None:
        rot = shading.studiolight_rotate_z
        strength = shading.studiolight_intensity
        # studio_light names the HDRI only in Material Preview / Rendered;
        # in Solid mode it names a solid-shading studio light instead.
        name = shading.studio_light
    light = worlds.get(name) or worlds.get("forest.exr") or next(iter(worlds.values()), None)
    return light, rot, strength


class BPSD_OT_bake_lighting(_BakeToLayer, bpy.types.Operator):
    bl_idname = "bpsd.bake_lighting"
    bl_label = "Bake Lighting to Layer"
    bl_description = ("Bake glossy or diffuse light from the scene's lights and/or the world onto "
                      "the selected mesh(es), into the active layer (or its mask) using Cycles. "
                      "Other objects are ignored. Replaces the layer's pixels")
    bl_options = {'REGISTER'}

    kind: bpy.props.EnumProperty(
        name="Type",
        items=[
            ('GLOSSY', "Gloss", "Glossy reflections"),
            ('DIFFUSE', "Diffuse", "Diffuse lighting"),
        ],
        default='GLOSSY') # type: ignore
    light_source: bpy.props.EnumProperty(
        name="Light From",
        items=[
            ('BOTH', "Lights + World", "Scene lights and the world"),
            ('LIGHTS', "Lights", "Only the scene's lights"),
            ('WORLD', "World", "Only the world"),
        ],
        default='BOTH') # type: ignore
    world_source: bpy.props.EnumProperty(
        name="World",
        items=[
            ('VIEWPORT', "Viewport HDRI", "The HDRI Material Preview uses in the 3D view, "
                                          "with its rotation and strength"),
            ('SCENE', "Scene World", "The scene's own World, as Cycles renders it"),
        ],
        default='VIEWPORT') # type: ignore
    roughness: bpy.props.FloatProperty(
        name="Roughness", default=0.3, min=0.0, max=1.0, subtype='FACTOR',
        description="Roughness of the glossy surface baked (sharp highlights at 0)") # type: ignore
    use_shadows: bpy.props.BoolProperty(
        name="Self Shadowing", default=False,
        description="Let the baked mesh(es) shadow and occlude themselves") # type: ignore
    exposure: bpy.props.FloatProperty(
        name="Exposure", default=0.0, soft_min=-5.0, soft_max=5.0,
        description="Brighten (+) or darken (-) the result, in stops") # type: ignore

    @property
    def bake_type(self):
        return self.kind

    @property
    def bake_label(self):
        return "Gloss" if self.kind == 'GLOSSY' else "Diffuse"

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.prop(self, "light_source")
        row = layout.row()
        row.prop(self, "world_source")
        row.enabled = self.light_source != 'LIGHTS'
        if self.kind == 'GLOSSY':
            layout.prop(self, "roughness")
        layout.prop(self, "use_shadows")
        layout.prop(self, "exposure")
        layout.prop(self, "samples")
        layout.prop(self, "margin")

    def _make_viewport_world(self, context, restore):
        light, rot, strength = _viewport_hdri(context)
        if light is None:
            self.report({'WARNING'}, "No viewport HDRI found; using the scene World.")
            return
        existing = {img.name for img in bpy.data.images}
        img = bpy.data.images.load(light.path, check_existing=True)
        if img.name not in existing:
            restore.append(lambda img=img: bpy.data.images.remove(img))

        world = bpy.data.worlds.new("BPSD_Bake_World")
        restore.append(lambda world=world: bpy.data.worlds.remove(world))
        world.use_nodes = True
        nt = world.node_tree
        nt.nodes.clear()
        coord = nt.nodes.new('ShaderNodeTexCoord')
        mapping = nt.nodes.new('ShaderNodeMapping')
        mapping.inputs['Rotation'].default_value[2] = rot
        env = nt.nodes.new('ShaderNodeTexEnvironment')
        env.image = img
        bg = nt.nodes.new('ShaderNodeBackground')
        bg.inputs['Strength'].default_value = strength
        out = nt.nodes.new('ShaderNodeOutputWorld')
        nt.links.new(coord.outputs['Generated'], mapping.inputs['Vector'])
        nt.links.new(mapping.outputs['Vector'], env.inputs['Vector'])
        nt.links.new(env.outputs['Color'], bg.inputs['Color'])
        nt.links.new(bg.outputs['Background'], out.inputs['Surface'])

        # Queued after the removals, so it runs first: unassign, then delete.
        _set_attr(restore, context.scene, "world", world)

    def prepare(self, context, objs, materials, restore):
        scene = context.scene
        baked = set(objs)

        for obj in context.view_layer.objects:
            if obj.type == 'LIGHT':
                if self.light_source == 'WORLD':
                    _set_attr(restore, obj, "hide_render", True)
                continue
            if obj in baked:
                # A mirror-like bake should not see the mesh reflected in itself.
                if self.kind == 'GLOSSY':
                    _set_attr(restore, obj, "visible_glossy", False)
                if not self.use_shadows:
                    _set_attr(restore, obj, "visible_shadow", False)
                    _set_attr(restore, obj, "visible_diffuse", False)
                continue
            # Everything else is invisible to bake rays: no reflections of
            # other props (missing textures there showed up magenta), no
            # bounce light or shadows from them.
            for attr in ("visible_diffuse", "visible_glossy", "visible_transmission",
                         "visible_volume_scatter", "visible_shadow"):
                if hasattr(obj, attr):
                    _set_attr(restore, obj, attr, False)

        if self.light_source == 'LIGHTS':
            if scene.world is not None:
                _set_attr(restore, scene, "world", None)
        elif self.world_source == 'VIEWPORT':
            self._make_viewport_world(context, restore)

        # Bake a plain white BSDF rather than the material: the result is the
        # light alone, ready to paint with.
        def build(nt):
            if self.kind == 'GLOSSY':
                bsdf = nt.nodes.new('ShaderNodeBsdfGlossy')
                bsdf.inputs['Roughness'].default_value = self.roughness
            else:
                bsdf = nt.nodes.new('ShaderNodeBsdfDiffuse')
            bsdf.inputs['Color'].default_value = (1.0, 1.0, 1.0, 1.0)
            return bsdf.outputs[0]
        _swap_surface(materials, restore, build)

    def bake_kwargs(self):
        # Light only, not multiplied by the BSDF colour.
        return {"pass_filter": {'DIRECT', 'INDIRECT'}}

    def to_pixels(self, src, is_mask):
        rgb = src[:, :3] * (2.0 ** self.exposure)
        coverage = np.clip(src[:, 3], 0.0, 1.0)
        if is_mask:
            lum = rgb @ np.array([0.2126, 0.7152, 0.0722], dtype=np.float32)
            return _gray(_linear_to_srgb(lum), coverage, True, outside=0.0)
        out = np.empty((rgb.shape[0], 4), dtype=np.float32)
        out[:, :3] = _linear_to_srgb(rgb)
        out[:, 3] = coverage
        return out


_SHAPE_LABELS = {
    'CONCAVE': "Concavity",
    'CONVEX': "Convexity",
    'THICKNESS': "Thickness",
    'EDGES': "Sharp Edges",
}


class BPSD_OT_bake_curvature(_BakeToLayer, bpy.types.Operator):
    bl_idname = "bpsd.bake_curvature"
    bl_label = "Bake Shape Mask to Layer"
    bl_description = ("Bake a mask from the selected mesh(es)' shape - concavity, convexity, "
                      "thickness or sharp edges - into the active layer (or its mask) using "
                      "Cycles. Other objects are ignored. Replaces the layer's pixels")
    bl_options = {'REGISTER'}

    kind: bpy.props.EnumProperty(
        name="Type",
        items=[
            ('CONCAVE', "Concavity", "White in creases and crevices"),
            ('CONVEX', "Convexity", "White on edges and ridges"),
            ('THICKNESS', "Thickness", "White where the mesh is thin (ears, fingers, cloth edges)"),
            ('EDGES', "Sharp Edges", "White along sharp edges and creases, convex or concave"),
        ],
        default='CONCAVE') # type: ignore
    distance: bpy.props.FloatProperty(
        name="Distance", default=0.1, min=0.0001, soft_max=2.0, subtype='DISTANCE',
        description="Size of the features picked up: small for sharp detail, large for broad "
                    "shapes. For Thickness, how thick counts as fully thick. For Sharp Edges, "
                    "the width of the edge line") # type: ignore
    contrast: bpy.props.FloatProperty(
        name="Contrast", default=2.0, min=0.0, soft_max=10.0,
        description="Multiplies the result before clamping to white") # type: ignore
    invert: bpy.props.BoolProperty(
        name="Invert", default=False,
        description="Swap black and white (e.g. Thickness: white where thick)") # type: ignore
    samples: bpy.props.IntProperty(
        name="Samples", default=16, min=1, soft_max=256,
        description="Cycles samples used for the bake") # type: ignore

    bake_type = 'EMIT'

    @property
    def bake_label(self):
        return _SHAPE_LABELS[self.kind]

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.prop(self, "distance", text="Edge Width" if self.kind == 'EDGES' else "Distance")
        layout.prop(self, "contrast")
        layout.prop(self, "invert")
        layout.prop(self, "samples")
        layout.prop(self, "margin")

    def prepare(self, context, objs, materials, restore):
        kind = self.kind

        # Each shader emits an "openness" value: 1 = flat/open/thick, lower =
        # the feature being baked. to_pixels turns that into the mask.
        def build(nt):
            emit = nt.nodes.new('ShaderNodeEmission')
            emit.inputs['Strength'].default_value = 1.0
            if kind == 'EDGES':
                # How far a rounded-off (bevelled) normal strays from the real
                # one: zero on flat areas, large across edges of either kind.
                geo = nt.nodes.new('ShaderNodeNewGeometry')
                bevel = nt.nodes.new('ShaderNodeBevel')
                bevel.samples = 16
                bevel.inputs['Radius'].default_value = self.distance
                dot = nt.nodes.new('ShaderNodeVectorMath')
                dot.operation = 'DOT_PRODUCT'
                nt.links.new(geo.outputs['Normal'], dot.inputs[0])
                nt.links.new(bevel.outputs['Normal'], dot.inputs[1])
                nt.links.new(dot.outputs['Value'], emit.inputs['Color'])
            else:
                ao = nt.nodes.new('ShaderNodeAmbientOcclusion')
                # Inward rays hit the far side quickly on ridges (short
                # distance) and in thin parts (long distance).
                ao.inside = kind in {'CONVEX', 'THICKNESS'}
                ao.only_local = True     # this object only; neighbours don't count
                ao.samples = 16
                ao.inputs['Distance'].default_value = self.distance
                nt.links.new(ao.outputs['AO'], emit.inputs['Color'])
            return emit.outputs[0]
        _swap_surface(materials, restore, build)

    def to_pixels(self, src, is_mask):
        value = np.clip((1.0 - src[:, 0]) * self.contrast, 0.0, 1.0)
        if self.invert:
            value = 1.0 - value
        coverage = np.clip(src[:, 3], 0.0, 1.0)
        return _gray(value, coverage, is_mask, outside=0.0)
