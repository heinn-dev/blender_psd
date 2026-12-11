
bl_info = {
    "name": "BlenderPSD",
    "author": "Heinn",
    "version": (1, 1, 0),
    "blender": (4, 0, 0),
    "location": "View3D > Sidebar",
    "description": "Example addon",
    "category": "3D View",
}


import os
import json
import bpy
from bpy.app.handlers import persistent # type: ignore

from . import psd_engine
from . import ui_ops
from . import brush_ops
from . import brush_panels
from . import panels
from . import node_ops
from . import channel_ops

class BPSD_LayerItem(bpy.types.PropertyGroup):
    name: bpy.props.StringProperty() # type: ignore
    path: bpy.props.StringProperty() # type: ignore
    layer_type: bpy.props.StringProperty() # type: ignore
    # For ADJUSTMENT layers: photoshopapi's adjustment type, e.g. "gradient_map", "curves", "unknown"
    adjustment_type: bpy.props.StringProperty() # type: ignore
    def update_gradient(self, context):
        if not context or not context.scene: return
        if context.scene.bpsd_props.is_applying_update: return
        # Saved with the other property changes (Save / Save All), see ui_ops.perform_save_images
        self.is_gradient_dirty = True
        self.is_property_dirty = True

    # For gradient map layers: the decoded gradient (see psd_engine.read_gradient_map) as JSON, empty otherwise.
    # Edits go through set_gradient() (or assigning the JSON) and are written to the PSD on the next save.
    gradient_json: bpy.props.StringProperty(update=update_gradient) # type: ignore
    is_gradient_dirty: bpy.props.BoolProperty(default=False) # type: ignore

    def get_gradient(self):
        """The gradient as a dict (psd_engine.read_gradient_map format), None if this isn't a gradient map layer."""
        return json.loads(self.gradient_json) if self.gradient_json else None

    def set_gradient(self, gradient):
        """Replace the gradient, marking it for the next save."""
        self.gradient_json = json.dumps(gradient)

    def _update_gradient_key(self, key, value):
        gradient = self.get_gradient()
        if gradient is None or gradient.get(key) == value:
            return
        gradient[key] = value
        self.set_gradient(gradient)

    def _gradient_method_index(self):
        method = (self.get_gradient() or {}).get("method", "classic")
        return psd_engine.GRADIENT_METHODS.index(method) if method in psd_engine.GRADIENT_METHODS else 0

    # Settings exposed in the panel, stored in gradient_json rather than separately
    gradient_method: bpy.props.EnumProperty(
        name="Method",
        description="How Photoshop interpolates between the gradient's color stops",
        items=[
            ('classic', "Classic", "Photoshop's original interpolation, with midpoints and smoothness"),
            ('perceptual', "Perceptual", "Interpolate in a perceptual color space"),
            ('linear', "Linear", "Interpolate in linear light"),
            ('smooth', "Smooth", "Smooth interpolation between the stops"),
        ],
        get=lambda self: self._gradient_method_index(),
        set=lambda self, value: self._update_gradient_key("method", psd_engine.GRADIENT_METHODS[value]),
    ) # type: ignore
    gradient_reversed: bpy.props.BoolProperty(
        name="Reverse", description="Reverse the gradient",
        get=lambda self: bool((self.get_gradient() or {}).get("reversed", False)),
        set=lambda self, value: self._update_gradient_key("reversed", bool(value)),
    ) # type: ignore
    gradient_dithered: bpy.props.BoolProperty(
        name="Dither", description="Add noise to reduce banding",
        get=lambda self: bool((self.get_gradient() or {}).get("dithered", False)),
        set=lambda self, value: self._update_gradient_key("dithered", bool(value)),
    ) # type: ignore

    indent: bpy.props.IntProperty(default=0) # type: ignore
    layer_id: bpy.props.IntProperty(default=0) # type: ignore
    has_mask: bpy.props.BoolProperty(default=False) # type: ignore
    is_clipping_mask: bpy.props.BoolProperty(default=False) # type: ignore
    is_visible: bpy.props.BoolProperty(default=False) # type: ignore
    hidden_by_parent: bpy.props.BoolProperty(default=False) # type: ignore
    clip_base_index: bpy.props.IntProperty(default=-1) # type: ignore
    is_property_dirty: bpy.props.BoolProperty(default=False) # type: ignore
    is_bpsd_dirty: bpy.props.BoolProperty(default=False) # type: ignore

    # Channel Editing Properties
    temp_channel_active: bpy.props.BoolProperty(default=False) # type: ignore
    temp_channel_r: bpy.props.BoolProperty(default=True, name="R") # type: ignore
    temp_channel_g: bpy.props.BoolProperty(default=True, name="G") # type: ignore
    temp_channel_b: bpy.props.BoolProperty(default=True, name="B") # type: ignore
    temp_channel_a: bpy.props.BoolProperty(default=True, name="A") # type: ignore

    def update_visuals(self, context):
        if not context or not context.scene: return
        props = context.scene.bpsd_props
        if props.is_applying_update: return
        
        try:
            bpy.ops.bpsd.update_psd_nodes('EXEC_DEFAULT')
        except:
            pass

    # Adjustment Layer Visualization Overrides
    adj_vis_color: bpy.props.FloatVectorProperty(
        name="Vis Color", subtype='COLOR', default=(1.0, 1.0, 1.0), min=0.0, max=1.0,
        update=update_visuals
    ) # type: ignore
    adj_vis_alpha: bpy.props.FloatProperty(
        name="Vis Alpha", default=0.0, min=0.0, max=1.0,
        update=update_visuals
    ) # type: ignore
    
    # We need to access get_blend_mode_items, but it's an instance method.
    # We can use a shared function or just duplicate the items list for the prop, 
    # but since EnumProperty items can be a function taking (self, context), we can use that.
    
    def get_adj_blend_mode_items(self, context):
        return [
            ('NORMAL', "Normal", ""),
            ('MULTIPLY', "Multiply", ""),
            ('SCREEN', "Screen", ""),
            ('OVERLAY', "Overlay", ""),
            ('DARKEN', "Darken", ""),
            ('LIGHTEN', "Lighten", ""),
            ('COLORDODGE', "Color Dodge", ""),
            ('COLORBURN', "Color Burn", ""),
            ('LINEARBURN', "Linear Burn", ""),
            ('LINEARDODGE', "Linear Dodge (Add)", ""),
            ('SOFTLIGHT', "Soft Light", ""),
            ('HARDLIGHT', "Hard Light", ""),
            ('VIVIDLIGHT', "Vivid Light", ""),
            ('LINEARLIGHT', "Linear Light", ""),
            ('PINLIGHT', "Pin Light", ""),
            ('DIFFERENCE', "Difference", ""),
            ('EXCLUSION', "Exclusion", ""),
            ('SUBTRACT', "Subtract", ""),
            ('DIVIDE', "Divide", ""),
            ('HUE', "Hue", ""),
            ('SATURATION', "Saturation", ""),
            ('COLOR', "Color", ""),
            ('LUMINOSITY', "Luminosity", ""),
        ]

    adj_vis_blend_mode: bpy.props.EnumProperty(
        name="Vis Blend Mode",
        items=get_adj_blend_mode_items,
        default=0,
        update=update_visuals
    ) # type: ignore

    def update_blend_mode(self, context):
        if not context or not context.scene: return
        props = context.scene.bpsd_props
        
        if props.is_applying_update: return

        self.is_property_dirty = True

        try:
            bpy.ops.bpsd.update_psd_nodes('EXEC_DEFAULT')
        except:
            pass

    def update_opacity(self, context):
        if not context or not context.scene: return
        props = context.scene.bpsd_props
        
        if props.is_applying_update: return

        self.is_property_dirty = True

        try:
            bpy.ops.bpsd.update_psd_nodes('EXEC_DEFAULT')
        except:
            pass

    opacity: bpy.props.FloatProperty(default=1.0, min=0.0, max=1.0, update=update_opacity) # type: ignore

    def get_blend_mode_items(self, context):
        items = [
            ('NORMAL', "Normal", ""),
            ('MULTIPLY', "Multiply", ""),
            ('SCREEN', "Screen", ""),
            ('OVERLAY', "Overlay", ""),
            ('DARKEN', "Darken", ""),
            ('LIGHTEN', "Lighten", ""),
            ('COLORDODGE', "Color Dodge", ""),
            ('COLORBURN', "Color Burn", ""),
            ('LINEARBURN', "Linear Burn", ""),
            ('LINEARDODGE', "Linear Dodge (Add)", ""),
            ('SOFTLIGHT', "Soft Light", ""),
            ('HARDLIGHT', "Hard Light", ""),
            ('VIVIDLIGHT', "Vivid Light", ""),
            ('LINEARLIGHT', "Linear Light", ""),
            ('PINLIGHT', "Pin Light", ""),
            ('DIFFERENCE', "Difference", ""),
            ('EXCLUSION', "Exclusion", ""),
            ('SUBTRACT', "Subtract", ""),
            ('DIVIDE', "Divide", ""),
            ('HUE', "Hue", ""),
            ('SATURATION', "Saturation", ""),
            ('COLOR', "Color", ""),
            ('LUMINOSITY', "Luminosity", ""),
        ]

        if self.layer_type == 'GROUP':
            items.insert(1, ('PASSTHROUGH', "Pass Through", ""))

        return items

    blend_mode: bpy.props.EnumProperty(
        name="Blend Mode",
        items=get_blend_mode_items,
        default=0,
        update=update_blend_mode
    ) # type: ignore

    visibility_override: bpy.props.EnumProperty(
        name="Visibility Override",
        description="Override the visibility of this layer in the node tree",
        items=[
            ('PSD', "Sync (PSD)", "Use visibility from Photoshop"),
            ('SHOW', "Always Show", "Force visible in Blender"),
            ('HIDE', "Always Hide", "Force hidden in Blender"),
        ],
        default='PSD' # type: ignore
    )

class BPSD_BrushSettings(bpy.types.PropertyGroup):
    name: bpy.props.StringProperty(default="Custom Brush") # type: ignore
    blend: bpy.props.StringProperty(default="MIX") # type: ignore
    strength: bpy.props.FloatProperty(default=1.0, min=0.0, max=1.0) # type: ignore
    color: bpy.props.FloatVectorProperty(subtype='COLOR', default=(1,1,1), size=3) # type: ignore
    secondary_color: bpy.props.FloatVectorProperty(subtype='COLOR', default=(0,0,0), size=3) # type: ignore
    curve_preset: bpy.props.StringProperty(default="SMOOTH") # type: ignore
    stroke_method: bpy.props.StringProperty(default="SPACE") # type: ignore
    use_alpha: bpy.props.BoolProperty(default=False) # type: ignore
    
class BPSD_SceneProperties(bpy.types.PropertyGroup):
    active_psd_path: bpy.props.StringProperty(name="PSD Path", subtype='FILE_PATH') # type: ignore
    layer_list: bpy.props.CollectionProperty(type=BPSD_LayerItem) # type: ignore
    active_layer_index: bpy.props.IntProperty(default=-1) # type: ignore
    active_layer_path: bpy.props.StringProperty() # type: ignore
    active_is_mask: bpy.props.BoolProperty() # type: ignore
    psd_width: bpy.props.IntProperty() # type: ignore
    psd_height: bpy.props.IntProperty() # type: ignore
    auto_load_on_select: bpy.props.BoolProperty(
        name="Auto-Load",
        description="Automatically load texture when selecting a layer",
        default=True
    ) # type: ignore
    auto_purge: bpy.props.BoolProperty(
        name="Auto-Purge",
        description="Automatically remove orphan layers on a sync",
        default=True
    ) # type: ignore
    auto_refresh_ps: bpy.props.BoolProperty(
        name="Auto-Refresh Photoshop",
        description="Run a JS script to reload the file in Photoshop after saving",
        default=True
    ) # type: ignore
    auto_sync_incoming: bpy.props.BoolProperty(
        name="Auto-Sync from Disk",
        description="Automatically reload textures when the PSD file is saved in Photoshop",
        default=True
    ) # type: ignore

    auto_save_on_image_save: bpy.props.BoolProperty(
        name="Auto-Save on Alt-S",
        description="Automatically sync to PSD when saving an image in Blender (Alt-S)",
        default=False
    ) # type: ignore

    use_closest_interpolation: bpy.props.BoolProperty(
        name="Interpolation",
        description="Use Closest interpolation for crisp pixels",
        default=False,
        update=node_ops.update_interpolation_callback
    ) # type: ignore

    last_known_mtime_str: bpy.props.StringProperty(default="0.0") # type: ignore
    structure_signature: bpy.props.StringProperty() # type: ignore

    ps_is_dirty: bpy.props.BoolProperty(default=False) # type: ignore
    last_known_ps_dirty_state: bpy.props.BoolProperty(
        default=False,
        options={'SKIP_SAVE'}
    ) # type: ignore
    ps_disk_conflict: bpy.props.BoolProperty(default=False) # type: ignore
    is_applying_update: bpy.props.BoolProperty(default=False) # type: ignore

    show_cat_math: bpy.props.BoolProperty(name="Math", default=True) # type: ignore
    show_cat_light: bpy.props.BoolProperty(name="Light", default=True) # type: ignore
    show_cat_color: bpy.props.BoolProperty(name="Color", default=True) # type: ignore
    show_cat_alpha: bpy.props.BoolProperty(name="Alpha", default=True) # type: ignore
    show_cat_burn: bpy.props.BoolProperty(name="Burn", default=True) # type: ignore
    show_cat_curves: bpy.props.BoolProperty(name="Curves", default=True) # type: ignore
    show_cat_misc: bpy.props.BoolProperty(name="Misc", default=True) # type: ignore
    show_frequent_only: bpy.props.BoolProperty(
        name="Faves Only",
        description="Only show favourite brushes",
        default=False
    ) # type: ignore

    def get_psd_images(self, context):
        items = []

        for img in bpy.data.images:
            if img.filepath.lower().endswith('.psd'):
                items.append((img.name, img.name, img.filepath))

        if not items:
            items.append(('NONE', "No Loaded PSDs", "Use Image > Open to load a PSD first"))

        return items

    active_psd_image: bpy.props.EnumProperty(
        name="Source PSD",
        description="Select a .psd image currently loaded in Blender",
        items=get_psd_images,
    ) # type: ignore


class BPSDPreferences(bpy.types.AddonPreferences):
    bl_idname = __name__

    frequent_brushes: bpy.props.StringProperty(
        name="Frequent Brushes",
        description="Comma-separated list of frequent blend modes",
        default="MIX,SCREEN,MUL,OVERLAY,LIGHTEN,DARKEN,SATURATION,ERASE_ALPHA"
    ) # type: ignore

    show_quick_brushes: bpy.props.BoolProperty(
        name="Show Quick Brushes Panel",
        description="Enable the Quick Brushes panel in the 3D View",
        default=True
    ) # type: ignore

    paint_slot: bpy.props.PointerProperty(type=BPSD_BrushSettings) # type: ignore
    erase_slot: bpy.props.PointerProperty(type=BPSD_BrushSettings) # type: ignore

    def draw(self, context):
        layout = self.layout

        layout.prop(self, "show_quick_brushes")
        layout.prop(self, "frequent_brushes")


class BPSD_OT_connect_psd(bpy.types.Operator):
    bl_idname = "bpsd.connect_psd"
    bl_label = "Connect"
    bl_description = "Keep the selected file in sync"

    def execute(self, context):
        props = context.scene.bpsd_props

        if props.active_psd_image != 'NONE':
            img = bpy.data.images.get(props.active_psd_image)
            if img:
                abs_path = bpy.path.abspath(img.filepath)
                props.active_psd_path = os.path.normpath(abs_path)

        path = props.active_psd_path

        tree_data,w,h = psd_engine.read_file(path)
        if not tree_data:
            self.report({'ERROR'}, "Could not read PSD.")
            return {'CANCELLED'}

        for layer in tree_data:
            if layer['layer_type'] == "UNKNOWN":
                self.report({'WARNING'}, f"A layer could not be read, this might cause data loss upon save!")

        props.psd_width = w
        props.psd_height = h
        props.ps_disk_conflict = False

        saved_overrides = {}
        for item in props.layer_list:
            if item.layer_id > 0 and item.visibility_override != 'PSD':
                saved_overrides[item.layer_id] = item.visibility_override

        saved_active_layer_id = 0
        if props.active_layer_index >= 0 and props.active_layer_index < len(props.layer_list):
            saved_active_layer_id = props.layer_list[props.active_layer_index].layer_id
        saved_active_is_mask = props.active_is_mask

        props.layer_list.clear()
        
        props.is_applying_update = True
        try:
            self.flatten_tree(tree_data, props.layer_list, indent=0)

            indent_map = {}
            for i in range(len(props.layer_list) - 1, -1, -1):
                item = props.layer_list[i]

                if item.is_clipping_mask:
                    if item.indent in indent_map:
                        item.clip_base_index = indent_map[item.indent]
                else:
                    indent_map[item.indent] = i

            sig_parts = []
            for item in props.layer_list:
                part = f"{item.layer_id}:{item.layer_type}:{item.indent}:{item.is_clipping_mask}:{item.has_mask}:{item.clip_base_index}"

                if item.layer_type == 'GROUP':
                    part += f":{item.blend_mode}"

                sig_parts.append(part)
            props.structure_signature = "|".join(sig_parts)

            for item in props.layer_list:
                if item.layer_id in saved_overrides:
                    item.visibility_override = saved_overrides[item.layer_id]
        finally:
            props.is_applying_update = False

        props.active_layer_index = -1
        props.active_layer_path = ""
        if saved_active_layer_id > 0:
            for i, item in enumerate(props.layer_list):
                if item.layer_id == saved_active_layer_id:
                    props.active_layer_index = i
                    props.active_layer_path = item.path
                    props.active_is_mask = saved_active_is_mask
                    break

        if props.auto_purge:
            bpy.ops.bpsd.clean_orphans('EXEC_DEFAULT')

        bpy.ops.bpsd.reload_all('EXEC_DEFAULT')

        if os.path.exists(props.active_psd_path):
            props.last_known_mtime_str = str(os.path.getmtime(props.active_psd_path))

        if props.active_psd_image != 'NONE':
            main_img = bpy.data.images.get(props.active_psd_image)
            if main_img:
                main_img.reload()

        target_group_name = ui_ops.get_psd_group_name(props.active_psd_path)
        ng = bpy.data.node_groups.get(target_group_name)
        if ng:
            stored_sig = ng.get("bpsd_structure_signature", "")

            if stored_sig != props.structure_signature:
                print("BPSD: Structure changed, regenerating nodes...")
                bpy.ops.bpsd.create_psd_nodes('EXEC_DEFAULT')
            else:
                print("BPSD: Structure match, updating node values...")
                bpy.ops.bpsd.update_psd_nodes('EXEC_DEFAULT')

        self.report({'INFO'}, "Connected!")
        return {'FINISHED'}

    @classmethod
    def poll(cls, context):
        props = context.scene.bpsd_props
        return props.active_psd_image != 'NONE' and props.active_psd_image in bpy.data.images

    def flatten_tree(self, nodes, collection, indent):
        for node in nodes:
            item = collection.add()
            item.name = node['name']
            item.path = node['path']
            item.layer_type = node['layer_type']
            item.adjustment_type = node.get('adjustment_type', "")
            gradient = node.get('gradient')
            item.gradient_json = json.dumps(gradient) if gradient else ""
            item.layer_id = node.get('layer_id', 0)
            item.has_mask = node.get('has_mask', False)
            item.indent = indent
            item.is_clipping_mask = node['is_clipping_mask']
            item.is_visible = node['is_visible']
            item.hidden_by_parent = node.get('hidden_by_parent', False)
            item.blend_mode = node.get('blend_mode', 'NORMAL').upper()
            item.opacity = node.get('opacity', 1.0)

            if node['children']:
                self.flatten_tree(node['children'], collection, indent + 1)


class BPSD_OT_stop_sync(bpy.types.Operator):
    bl_idname = "bpsd.stop_sync"
    bl_label = "Stop Sync"
    bl_description = "Stop syncing the current file"

    def execute(self, context):
        props = context.scene.bpsd_props
        props.layer_list.clear()
        props.active_psd_path = ""
        props.active_layer_index = -1
        props.active_layer_path = ""
        props.last_known_mtime_str = "0.0"

        self.report({'INFO'}, "Sync stopped")
        return {'FINISHED'}


class BPSD_OT_highlight_psd(bpy.types.Operator):
    bl_idname = "bpsd.highlight_psd"
    bl_label = "Highlight PSD"
    bl_description = "Show the PSD file in the Image Editor"

    def execute(self, context):
        props = context.scene.bpsd_props

        if props.active_psd_image == 'NONE':
            self.report({'WARNING'}, "No PSD file loaded.")
            return {'CANCELLED'}

        img = bpy.data.images.get(props.active_psd_image)
        if not img:
            self.report({'ERROR'}, "Image not found.")
            return {'CANCELLED'}

        ui_ops.focus_image_editor(context, img)
        props.active_layer_index = -1

        return {'FINISHED'}


class BPSD_OT_toggle_output_mode(bpy.types.Operator):
    bl_idname = "bpsd.toggle_output_mode"
    bl_label = "Toggle Output"
    bl_description = "Toggle between Composited Output and raw PSD Preview"

    def execute(self, context):
        props = context.scene.bpsd_props
        target_group_name = ui_ops.get_psd_group_name(props.active_psd_path)
        ng = bpy.data.node_groups.get(target_group_name)
        if ng:
            for node in ng.nodes:
                if node.get("bpsd_output_toggle"):
                    current = node.inputs['Factor'].default_value
                    node.inputs['Factor'].default_value = 0.0 if current > 0.5 else 1.0
                    mode = "PSD Preview" if node.inputs['Factor'].default_value > 0.5 else "Composited"
                    self.report({'INFO'}, f"Output: {mode}")
                    break
        else:
             self.report({'WARNING'}, "Node Group not found.")
        
        return {'FINISHED'}


def auto_sync_check():
    context = bpy.context
    if not context.scene: return 1.0

    props = context.scene.bpsd_props
    path = props.active_psd_path

    if not props.auto_sync_incoming or not path or not os.path.exists(path):
        return 2.0

    if props.active_psd_image != 'NONE':
        main_img = bpy.data.images.get(props.active_psd_image)
        if main_img and main_img.is_dirty:
            print(f"BPSD: Reverting accidental changes to {main_img.name}")
            main_img.reload()

    # this is clunky...
    # for img in bpy.data.images:
    #     if img.is_dirty and img.get("bpsd_managed") and not img.get("psd_is_mask", False):
    #         l_id = img.get("psd_layer_id", 0)
    #         if l_id > 0:
    #             for item in props.layer_list:
    #                 if item.layer_id == l_id:
    #                     if item.layer_type == 'SMART':
    #                         print(f"BPSD: Reverting changes to Smart Object {img.name}")
    #                         img.reload()
    #                     break

    try:
        current_mtime = os.path.getmtime(path)

        try:
            stored_mtime = float(props.last_known_mtime_str)
        except ValueError:
            stored_mtime = 0.0

        if abs(current_mtime - stored_mtime) > 0.01:
            has_unsaved = False
            for img in bpy.data.images:
                if img.get("bpsd_managed") and img.get("psd_path") == path and img.is_dirty:
                    has_unsaved = True
                    break

            if has_unsaved:
                print("BPSD: Photoshop file updated, but Auto-Sync skipped due to unsaved changes in Blender.")
                props.last_known_mtime_str = str(current_mtime)
                props.ps_disk_conflict = True
                return 1.0

            props.last_known_mtime_str = str(current_mtime)
            props.ps_disk_conflict = False

            if context.window:
                bpy.ops.bpsd.connect_psd('EXEC_DEFAULT')

    except Exception as e:
        print(f"BPSD Watcher Error: {e}")

    return 1.0


def ps_status_check():
    context = bpy.context
    if not context.scene: return 3.0

    props = context.scene.bpsd_props
    path = props.active_psd_path

    if not path or not os.path.exists(path):
        return 3.0

    # Only check if we are actually connected
    if props.active_psd_image != 'NONE':
        current_is_dirty = ui_ops.is_photoshop_file_unsaved(path)
        
        if current_is_dirty is not None:
            # Check for conflict: Clean -> Dirty transition while Blender has changes
            if current_is_dirty and not props.last_known_ps_dirty_state:
                blender_is_dirty = False
                for img in bpy.data.images:
                    if img.get("bpsd_managed") and img.get("psd_path") == path and img.is_dirty:
                        blender_is_dirty = True
                        break
                
                if blender_is_dirty:
                    print(f"BPSD: Conflict detected for {path}. Alerting Photoshop...")
                    # Trigger the alert (fire and forget result, but it returns status too)
                    ui_ops.is_photoshop_file_unsaved(path, trigger_alert=True)

            props.ps_is_dirty = current_is_dirty
            props.last_known_ps_dirty_state = current_is_dirty

    return 2.0


classes = (
    BPSD_BrushSettings,
    BPSDPreferences,
    BPSD_LayerItem,
    BPSD_SceneProperties,
    BPSD_OT_connect_psd,
    BPSD_OT_stop_sync,
    BPSD_OT_highlight_psd,
    BPSD_OT_toggle_output_mode,
    ui_ops.BPSD_OT_select_layer,
    ui_ops.BPSD_OT_load_layer,
    ui_ops.BPSD_OT_save_layer,
    ui_ops.BPSD_OT_save_all_layers,
    ui_ops.BPSD_OT_add_gradient_map,
    ui_ops.BPSD_OT_clean_orphans,
    ui_ops.BPSD_OT_reload_all,
    ui_ops.BPSD_OT_toggle_visibility,
    ui_ops.BPSD_OT_load_all_layers,
    ui_ops.BPSD_OT_debug_rw_test,

    panels.BPSD_PT_main_panel,

    brush_ops.BPSD_OT_qb_brush_blend,
    brush_ops.BPSD_OT_qb_brush_falloff,
    brush_ops.BPSD_OT_qb_brush_set,
    brush_ops.BPSD_OT_qb_select_brush,
    brush_ops.BPSD_OT_qb_assign_brush,
    brush_ops.BPSD_OT_toggle_frequent,
    brush_panels.BPSD_PT_quick_brushes,
    # panels.BPSD_PT_layer_context,
    node_ops.BPSD_OT_create_layer_node,
    node_ops.BPSD_OT_create_layer_frame,
    node_ops.BPSD_OT_create_group_nodes,
    node_ops.BPSD_OT_create_psd_nodes,
    node_ops.BPSD_OT_update_psd_nodes,
    channel_ops.BPSD_OT_edit_channels,
    channel_ops.BPSD_OT_save_channels,
    channel_ops.BPSD_OT_cancel_channels,
)

@persistent
def bpsd_load_post_handler(dummy):
    for scene in bpy.data.scenes:
        if hasattr(scene, 'bpsd_props'):
            props = scene.bpsd_props
            props.active_psd_path = ""
            props.layer_list.clear()
            props.active_layer_index = -1
            props.active_layer_path = ""
            props.active_is_mask = False
            props.psd_width = 0
            props.psd_height = 0
            props.last_known_mtime_str = "0.0"
            props.structure_signature = ""

@persistent
def bpsd_save_pre_handler(dummy):
    # Auto-save layers to PSD before saving the .blend file
    try:
        bpy.ops.bpsd.save_all_layers('EXEC_DEFAULT')
    except Exception as e:
        print(f"BPSD Save Pre Error: {e}")

def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Scene.bpsd_props = bpy.props.PointerProperty(type=BPSD_SceneProperties)

    ui_ops.init_dirty_cache()

    bpy.app.timers.register(ui_ops.image_dirty_watcher, persistent=True)
    bpy.app.timers.register(auto_sync_check, persistent=True)
    bpy.app.timers.register(ps_status_check, persistent=True)
    bpy.app.handlers.load_post.append(bpsd_load_post_handler)
    bpy.app.handlers.save_pre.append(bpsd_save_pre_handler)
    
    # Initialize Default Brush Settings
    try:
        prefs = bpy.context.preferences.addons[__name__].preferences
        # Check if "virgin" (default name is "Custom Brush")
        if prefs.paint_slot.name == "Custom Brush":
             prefs.paint_slot.name = "Paint Hard"
             prefs.paint_slot.blend = "MIX"
             prefs.paint_slot.strength = 1.0
             prefs.paint_slot.curve_preset = "SMOOTH"
             prefs.paint_slot.use_alpha = False
             
        if prefs.erase_slot.name == "Custom Brush":
             prefs.erase_slot.name = "Erase Hard"
             prefs.erase_slot.blend = "ERASE_ALPHA"
             prefs.erase_slot.strength = 1.0
             prefs.erase_slot.curve_preset = "CONSTANT"
             prefs.erase_slot.use_alpha = True
    except:
        pass

    # Register Keymaps
    wm = bpy.context.window_manager
    kc = wm.keyconfigs.addon
    if kc:
        km = kc.keymaps.new(name='Image Paint', space_type='EMPTY', region_type='WINDOW')
        kmi = km.keymap_items.new("bpsd.qb_select_brush", 'E', 'PRESS')
        kmi.properties.mode = 'ERASE'
        addon_keymaps.append((km, kmi))
        
        kmi = km.keymap_items.new("bpsd.qb_select_brush", 'B', 'PRESS')
        kmi.properties.mode = 'PAINT'
        addon_keymaps.append((km, kmi))

addon_keymaps = []

def unregister():
    if bpsd_load_post_handler in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(bpsd_load_post_handler)
    if bpsd_save_pre_handler in bpy.app.handlers.save_pre:
        bpy.app.handlers.save_pre.remove(bpsd_save_pre_handler)
        
    del bpy.types.Scene.bpsd_props
    
    # Unregister Keymaps
    for km, kmi in addon_keymaps:
        km.keymap_items.remove(kmi)
    addon_keymaps.clear()
    
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)

    try:
        bpy.app.timers.unregister(ui_ops.image_dirty_watcher)
    except:
        pass

    try:
        bpy.app.timers.unregister(auto_sync_check)
    except:
        pass
        
    try:
        bpy.app.timers.unregister(ps_status_check)
    except:
        pass

if __name__ == "__main__":
    register()