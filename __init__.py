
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
import bpy
from bpy.app.handlers import persistent # type: ignore

from . import psd_engine
from . import ps_bridge
from . import ui_ops
from . import brush_ops
from . import brush_panels
from . import panels
from . import node_ops
from . import channel_ops

# Dynamic EnumProperty callbacks must keep the strings they return alive:
# Blender holds raw pointers into them after the call, and once Python frees a
# freshly built name the dropdown shows garbage or crashes. Literal strings are
# safe (the code object owns them); names read from datablocks are not.
_psd_image_items = []
_uv_map_items = []

class BPSD_LayerItem(bpy.types.PropertyGroup):
    name: bpy.props.StringProperty() # type: ignore
    path: bpy.props.StringProperty() # type: ignore
    layer_type: bpy.props.StringProperty() # type: ignore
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

    def update_uv_override(self, context):
        if not context or not context.scene: return
        props = context.scene.bpsd_props
        if props.is_applying_update: return

        try:
            bpy.ops.bpsd.create_psd_nodes('EXEC_DEFAULT', wire_material=False)
        except:
            pass

    def get_uv_map_items(self, context):
        global _uv_map_items

        items = [('', "Default (Group Input)", "Use the UV input from the PSD node group")]

        if context and context.active_object and context.active_object.type == 'MESH':
            mesh = context.active_object.data
            if hasattr(mesh, 'uv_layers'):
                for uv_layer in mesh.uv_layers:
                    items.append((uv_layer.name, uv_layer.name, f"Use UV map: {uv_layer.name}"))

        _uv_map_items = items
        return items

    uv_override: bpy.props.EnumProperty(
        name="UV Override",
        description="UV map to use for this layer (empty = use group input)",
        items=get_uv_map_items,
        update=update_uv_override
    ) # type: ignore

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

    use_ps_direct_sync: bpy.props.BoolProperty(
        name="Direct Layer Sync",
        description=(
            "Push only the changed layers into the open Photoshop document via the "
            "BlenderPSD Sync plugin instead of rebuilding the whole PSD. Much faster, "
            "keeps Photoshop's undo history, and leaves text layers untouched. "
            "Falls back automatically when the plugin or the document is unavailable"
        ),
        default=True
    ) # type: ignore

    open_in_ps_on_connect: bpy.props.BoolProperty(
        name="Open in Photoshop",
        description=(
            "When you press Sync file, ask a running Photoshop to open the same "
            "PSD. Photoshop is never launched if it is closed, and focus stays "
            "in Blender. Direct Layer Sync only engages while Photoshop has the "
            "document open, so this keeps the fast save path available"
        ),
        default=True
    ) # type: ignore

    ps_sync_status: bpy.props.StringProperty(
        name="Sync Status",
        default="",
        options={'SKIP_SAVE'}
    ) # type: ignore

    auto_save_on_image_save: bpy.props.BoolProperty(
        name="Auto-Save on Alt-S",
        description="Automatically sync to PSD when saving an image in Blender (Alt-S)",
        default=False
    ) # type: ignore

    auto_save_on_blend_save: bpy.props.BoolProperty(
        name="Auto-Save on Ctrl-S",
        description="Automatically sync to PSD when saving the .blend file (Ctrl-S)",
        default=True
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
        global _psd_image_items

        items = []

        for img in bpy.data.images:
            if img.filepath.lower().endswith('.psd'):
                items.append((img.name, img.name, img.filepath))

        if not items:
            items.append(('NONE', "No Loaded PSDs", "Use Image > Open to load a PSD first"))

        _psd_image_items = items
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

    def draw(self, context):
        layout = self.layout

        layout.prop(self, "show_quick_brushes")
        layout.prop(self, "frequent_brushes")


class BPSD_OT_connect_psd(bpy.types.Operator):
    bl_idname = "bpsd.connect_psd"
    bl_label = "Connect"
    bl_description = "Keep the selected file in sync"

    def invoke(self, context, event):
        """Only the sidebar button reaches here.

        auto_sync_check re-runs this operator with EXEC_DEFAULT on every
        incoming change, which bypasses invoke - so Photoshop is nudged when the
        user actually clicks Sync, and never on a background re-parse.
        """
        result = self.execute(context)

        props = context.scene.bpsd_props
        if 'FINISHED' in result and props.open_in_ps_on_connect and props.active_psd_path:
            ui_ops.open_in_photoshop(props.active_psd_path)

        return result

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
                bpy.ops.bpsd.create_psd_nodes('EXEC_DEFAULT', wire_material=False)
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


# (mtime, size) of a change on disk that auto_sync_check has seen but not acted
# on yet, and how soon it looks again to see whether the file has settled.
_pending_disk_change = None
SETTLE_INTERVAL = 0.5

def auto_sync_check():
    global _pending_disk_change

    context = bpy.context
    if not context.scene: return 1.0

    # A direct-sync job in flight means Photoshop is about to save the file on
    # our behalf. That mtime bump is ours, not an incoming edit, so ignore it
    # until the bridge stamps the new mtime itself.
    if ps_bridge.job_in_flight():
        return 0.5

    # Everything below can reload, repack or remove layer images; never do
    # that under a live paint stroke.
    if ui_ops.paint_stroke_active():
        return 0.5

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
        st = os.stat(path)
        current_mtime = st.st_mtime

        try:
            stored_mtime = float(props.last_known_mtime_str)
        except ValueError:
            stored_mtime = 0.0

        if abs(current_mtime - stored_mtime) <= 0.01:
            _pending_disk_change = None

        else:
            # Act only once the file has stopped changing. The mtime moves as
            # soon as Photoshop starts writing, and photoshopapi is native
            # code: handed a half-written PSD it may crash rather than raise.
            change = (current_mtime, st.st_size)
            if change != _pending_disk_change:
                _pending_disk_change = change
                return SETTLE_INTERVAL
            _pending_disk_change = None

            has_unsaved = False
            for img in bpy.data.images:
                if img.get("bpsd_managed") and img.get("psd_path") == path and img.is_dirty:
                    has_unsaved = True
                    break

            # Unsaved work can also live on the layer list alone: a channel
            # edit merged back, paint "saved" with Alt-S into the .blend, or a
            # blend mode / opacity change. connect_psd rebuilds the list, so
            # syncing now would silently drop those flags and overwrite them.
            if not has_unsaved:
                has_unsaved = any(item.is_bpsd_dirty or item.is_property_dirty
                                  for item in props.layer_list)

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


# The Photoshop status probe in flight, if any, and the conflict alert process
# while it is still up in Photoshop.
_status_probe = None
_alert_proc = None
STATUS_INTERVAL = 2.0
PROBE_POLL_INTERVAL = 0.2

def ps_status_check():
    global _status_probe, _alert_proc

    context = bpy.context
    if not context.scene: return 3.0

    # A probe started now would just queue behind the sync job in Photoshop,
    # and its answer would describe the document mid-push. The job reports
    # ps_was_dirty itself.
    if ps_bridge.job_in_flight():
        return STATUS_INTERVAL

    props = context.scene.bpsd_props
    path = props.active_psd_path

    if not path or not os.path.exists(path):
        return 3.0

    # Only check if we are actually connected
    if props.active_psd_image == 'NONE':
        return STATUS_INTERVAL

    # Our conflict alert is modal in Photoshop; every probe would just hang
    # behind it until the user dismisses it.
    if _alert_proc is not None:
        if _alert_proc.poll() is None:
            return STATUS_INTERVAL
        _alert_proc = None

    # The probe runs in the background and this timer only collects it, so
    # Blender never waits on Photoshop: the blocking version cost ~100ms every
    # 2s, and as long as Photoshop stayed busy.
    if _status_probe is None:
        _status_probe = ui_ops.StatusProbe(path)
        return PROBE_POLL_INTERVAL

    current_is_dirty = _status_probe.poll()
    if current_is_dirty is ui_ops.PROBE_PENDING:
        return PROBE_POLL_INTERVAL

    probed_path = _status_probe.path
    _status_probe = None

    # The user switched files while the probe ran; its answer is for the old one.
    if probed_path != path:
        return PROBE_POLL_INTERVAL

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
                _alert_proc = ui_ops.launch_status_alert(path)

        if props.ps_is_dirty != current_is_dirty:
            props.ps_is_dirty = current_is_dirty
            ui_ops.tag_redraw_views(context)
        props.last_known_ps_dirty_state = current_is_dirty

    return STATUS_INTERVAL


classes = (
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
    ui_ops.BPSD_OT_clean_orphans,
    ui_ops.BPSD_OT_reload_all,
    ui_ops.BPSD_OT_toggle_visibility,
    ui_ops.BPSD_OT_load_all_layers,
    ui_ops.BPSD_OT_debug_rw_test,
    ui_ops.BPSD_OT_create_psd,
    ui_ops.BPSD_OT_rename_layer,
    ui_ops.BPSD_OT_toggle_layer_visibility_psd,
    ui_ops.BPSD_OT_set_clipping_mask,

    panels.BPSD_PT_main_panel,

    brush_ops.BPSD_OT_qb_brush_blend,
    brush_ops.BPSD_OT_qb_brush_falloff,
    brush_ops.BPSD_OT_qb_brush_set,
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
    try:
        for scene in bpy.data.scenes:
            if hasattr(scene, 'bpsd_props'):
                props = scene.bpsd_props
                if props.auto_save_on_blend_save:
                    bpy.ops.bpsd.save_all_layers('EXEC_DEFAULT')
                    break
    except Exception as e:
        print(f"BPSD Save Pre Error: {e}")

def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Scene.bpsd_props = bpy.props.PointerProperty(type=BPSD_SceneProperties)

    ui_ops.init_dirty_cache()
    ps_bridge.cleanup_stale()

    bpy.app.timers.register(ui_ops.image_dirty_watcher, persistent=True)
    bpy.app.timers.register(auto_sync_check, persistent=True)
    bpy.app.timers.register(ps_status_check, persistent=True)
    bpy.app.handlers.load_post.append(bpsd_load_post_handler)
    bpy.app.handlers.save_pre.append(bpsd_save_pre_handler)

def unregister():
    global _status_probe

    if bpsd_load_post_handler in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(bpsd_load_post_handler)
    if bpsd_save_pre_handler in bpy.app.handlers.save_pre:
        bpy.app.handlers.save_pre.remove(bpsd_save_pre_handler)
        
    del bpy.types.Scene.bpsd_props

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

    # Nothing will collect it once the timer is gone.
    if _status_probe is not None:
        _status_probe.cancel()
        _status_probe = None

if __name__ == "__main__":
    register()