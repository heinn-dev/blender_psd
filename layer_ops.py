"""Editing the PSD's layer stack from the sidebar: moving, adding, deleting and grouping layers, visibility, layer
masks, renaming and layer style switches, plus the New PSD dialog.

Every edit goes the same way (structure_edit): pending paint and property edits are saved first (the reload after
the edit reads every layer back from the file), photoshopapi rewrites the PSD, Photoshop reloads it when syncing
(or is refreshed once sync comes back on, see ui_ops.sync_switched), and the layer list is read again with the
selection kept by layer ID. Blender's undo doesn't reach the file, so Delete asks first.
"""
import os
import json
import bpy
import numpy as np

from . import psd_engine
from . import stack_undo
from . import ps_bridge
from . import sync_prefs
from . import ui_ops
from . import layer_effects
from . import layer_style


# --- helpers ------------------------------------------------------------------------------------------------------

def active_item(props):
    index = props.active_layer_index
    return props.layer_list[index] if 0 <= index < len(props.layer_list) else None


def parent_index(props, index):
    """Index of the group a layer is in, -1 at the top level."""
    indent = props.layer_list[index].indent
    for i in range(index - 1, -1, -1):
        if props.layer_list[i].indent < indent:
            return i
    return -1


def children_end(props, index):
    """One past the last layer inside the group at index (index + 1 for a layer)."""
    indent = props.layer_list[index].indent
    end = index + 1
    while end < len(props.layer_list) and props.layer_list[end].indent > indent:
        end += 1
    return end


def _numbered_name(props, base):
    """Photoshop's naming of new layers: "Layer 4" after the highest numbered "Layer n"."""
    highest = 0
    for item in props.layer_list:
        head, _, tail = item.name.rpartition(" ")
        if head == base and tail.isdigit():
            highest = max(highest, int(tail))
    return f"{base} {highest + 1}"


def _connected(context):
    props = context.scene.bpsd_props
    return bool(props.active_psd_path) and os.path.exists(props.active_psd_path) and len(props.layer_list) > 0


def _select_by_id(context, layer_id, is_mask=False):
    """Select the layer with this ID after a reload, as clicking it does. False if it's gone."""
    props = context.scene.bpsd_props
    for i, item in enumerate(props.layer_list):
        if layer_id > 0 and item.layer_id == layer_id:
            bpy.ops.bpsd.select_layer('EXEC_DEFAULT', index=i, path=item.path, layer_id=item.layer_id,
                                      is_mask=bool(is_mask and item.has_mask))
            return True
    return False


def structure_edit(op, context, what, edit, select_id=None, select_mask=None, pixels=False):
    """Change the PSD with edit(psd_path) and bring Blender and Photoshop up to date.

    edit returns None or False when it changed nothing, or the ID of a layer to select (any other value keeps the
    selection). select_mask: whether to select that layer's mask, default the current choice. pixels: the edit
    changed pixels of layers that may be loaded (a mask), so loaded layers are read again; the rest only move.
    """
    stack_undo.flush()                  # a reload an undo left for later
    props = context.scene.bpsd_props
    psd_path = props.active_psd_path
    if not psd_path or not os.path.exists(psd_path):
        op.report({'ERROR'}, "No PSD is open.")
        return {'CANCELLED'}
    # A direct sync still running would have Photoshop save over this edit
    if ps_bridge.job_in_flight():
        op.report({'WARNING'}, "A sync to Photoshop is still running, try again in a moment.")
        return {'CANCELLED'}
    to_ps = sync_prefs.sync_to_ps(props)
    # Reloading the edited file would throw away Photoshop's unsaved work, saving it later would undo this edit
    if to_ps and ui_ops.is_photoshop_file_unsaved(psd_path) is True:
        op.report({'ERROR'}, f"{what}: Photoshop has unsaved changes to this file, save or revert them there first.")
        return {'CANCELLED'}
    if ui_ops.has_unsaved_changes(props):
        bpy.ops.bpsd.save_all_layers('EXEC_DEFAULT', direct_sync=False)
        if ui_ops.has_unsaved_changes(props):
            op.report({'ERROR'}, f"{what}: could not save the pending changes first.")
            return {'CANCELLED'}

    previous = active_item(props)
    previous_id = previous.layer_id if previous else 0
    was_mask = props.active_is_mask
    # The file as it is now, for Ctrl+Z: the operators push an undo step, stack_undo brings the file back with it
    revision = props.psd_revision
    stack_undo.before_edit(psd_path, revision)
    try:
        result = edit(psd_path)
    except Exception as e:
        stack_undo.no_edit(psd_path, revision)
        op.report({'ERROR'}, f"{what}: {e}")
        return {'CANCELLED'}
    if result is None or result is False:
        stack_undo.no_edit(psd_path, revision)
        return {'CANCELLED'}
    props.psd_revision = stack_undo.after_edit(psd_path, revision, pixels)

    if to_ps:
        ui_ops.run_photoshop_refresh(psd_path)
    else:
        props.ps_stale = True

    bpy.ops.bpsd.connect_psd('EXEC_DEFAULT', reload_pixels=pixels)
    target = select_id if select_id is not None else (result if type(result) is int and result > 0 else previous_id)
    if target:
        _select_by_id(context, target, was_mask if select_mask is None else select_mask)
    from . import psd_preview
    psd_preview.request(props)
    ui_ops.tag_redraw_views(context)
    return {'FINISHED'}


# --- the layer list -----------------------------------------------------------------------------------------------

def select_from_list(props, index):
    """The layer list's index was set by a click: select that layer the way the layer buttons used to.

    The setter runs inside the list's click handling, so the selecting (which loads images and may rebuild the node
    tree) waits for a timer; the highlight moves right away."""
    if not (0 <= index < len(props.layer_list)):
        return
    if index == props.active_layer_index and not props.active_is_mask and not props.stencil_is_target:
        return
    item = props.layer_list[index]
    props.active_layer_index = index
    layer_id, path = item.layer_id, item.path
    window = bpy.context.window
    scene = bpy.context.scene

    def run():
        props = scene.bpsd_props
        index_now = next((i for i, it in enumerate(props.layer_list)
                          if (layer_id > 0 and it.layer_id == layer_id) or (layer_id <= 0 and it.path == path)), -1)
        if index_now < 0:
            return None
        try:
            override = {"window": window, "screen": window.screen} if window else {}
            with bpy.context.temp_override(**override):
                bpy.ops.bpsd.select_layer('EXEC_DEFAULT', index=index_now, path=path, layer_id=layer_id, is_mask=False)
        except Exception as e:
            print(f"BPSD: could not select the layer: {e}")
        return None

    bpy.app.timers.register(run, first_interval=0.0)


def request_rename(context, layer_id, path, name):
    """A layer was renamed in the sidebar: write it to the PSD once the text field is done."""
    window = context.window

    def run():
        try:
            override = {"window": window, "screen": window.screen} if window else {}
            with bpy.context.temp_override(**override):
                # True: an undo step, as a click on a stack button makes (Python calls make none)
                bpy.ops.bpsd.rename_layer('EXEC_DEFAULT', True, layer_id=layer_id, layer_path=path, new_name=name)
        except Exception as e:
            print(f"BPSD: could not rename the layer: {e}")
        return None

    bpy.app.timers.register(run, first_interval=0.0)


class BPSD_OT_rename_layer(bpy.types.Operator):
    bl_idname = "bpsd.rename_layer"
    bl_label = "Rename Layer"
    bl_description = "Rename the layer in the PSD"
    bl_options = {'INTERNAL', 'UNDO'}

    layer_id: bpy.props.IntProperty() # type: ignore
    layer_path: bpy.props.StringProperty() # type: ignore
    new_name: bpy.props.StringProperty(name="Name") # type: ignore

    def execute(self, context):
        name = self.new_name.strip()
        result = {'CANCELLED'}
        if not name:
            self.report({'ERROR'}, "A layer needs a name.")
        else:
            result = structure_edit(self, context, "Rename", lambda p: _rename(p, self.layer_id, self.layer_path, name))
        if result != {'FINISHED'} and context.scene.bpsd_props.active_psd_path:
            # Put the PSD's name back in the list
            props = context.scene.bpsd_props
            for item in props.layer_list:
                if (self.layer_id > 0 and item.layer_id == self.layer_id) or (self.layer_id <= 0 and item.path == self.layer_path):
                    props.is_applying_update = True
                    try:
                        item.name = _psd_name(props.active_psd_path, self.layer_id, self.layer_path) or item.name
                    finally:
                        props.is_applying_update = False
        return result


def _rename(psd_path, layer_id, layer_path, name):
    def change(layered_file):
        layer, _, _ = psd_engine._require(layered_file, layer_id, layer_path)
        if layer.name == name:
            return None
        layer.name = name
        return True
    return psd_engine._edit(psd_path, change)


def _psd_name(psd_path, layer_id, layer_path):
    try:
        import photoshopapi as psapi
        layer, _, _ = psd_engine._locate(psapi.LayeredFile.read(psd_path), layer_id, layer_path)
        return layer.name if layer is not None else None
    except Exception:
        return None


class BPSD_UL_layers(bpy.types.UIList):
    """The PSD's layers, nested; collapsed groups hide their layers (filter_items)."""

    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        props = data
        row = layout.row(align=True)
        if item.indent:
            # Narrower than an icon per level, so deep layers keep their names
            pad = row.row(align=True)
            pad.ui_units_x = 0.7 * item.indent
            pad.label(text="")
        # The same width for the disclosure triangle, the clipping arrow and nothing
        gutter = row.row(align=True)
        gutter.ui_units_x = 1.0
        if item.layer_type == 'GROUP':
            gutter.prop(item, "is_expanded", text="", emboss=False,
                        icon='DISCLOSURE_TRI_DOWN' if item.is_expanded else 'DISCLOSURE_TRI_RIGHT')
        elif item.is_clipping_mask:
            gutter.label(text="", icon='TRACKING_FORWARDS')
        else:
            gutter.label(text="", icon='BLANK1')

        from .panels import get_icon
        name = row.row(align=True)
        name.active = item.is_visible and not item.hidden_by_parent
        name.prop(item, "name", text="", emboss=False, icon=get_icon(item))

        tail = row.row(align=True)
        tail.alignment = 'RIGHT'
        if item.has_mask:
            m = tail.row(align=True)
            m.alert = index == props.active_layer_index and props.active_is_mask and not props.stencil_is_target
            m.active = item.mask_enabled
            op = m.operator("bpsd.select_layer", text="", icon='MOD_MASK', emboss=False)
            op.index, op.path, op.layer_id, op.is_mask = index, item.path, item.layer_id, True
        else:
            tail.label(text="", icon='BLANK1')
        effects = item.get_effects() if item.effects else None
        if effects:
            fx = tail.row(align=True)
            fx.active = bool(effects.get("effects")) and effects.get("visible", True)
            fx.label(text="", icon='SHADERFX')
        else:
            tail.label(text="", icon='BLANK1')
        eye = tail.row(align=True)
        eye.active = not item.is_visible
        op = eye.operator("bpsd.toggle_visibility", text="", emboss=False,
                          icon='HIDE_ON' if not item.is_visible else 'HIDE_OFF')
        op.index = index

    def filter_items(self, context, data, propname):
        layers = getattr(data, propname)
        flags = []
        hide_below = None
        for item in layers:
            if hide_below is not None and item.indent > hide_below:
                flags.append(0)
                continue
            hide_below = None
            flags.append(self.bitflag_filter_item)
            if item.layer_type == 'GROUP' and not item.is_expanded:
                hide_below = item.indent
        return flags, []


def visible_row_count(props):
    count, hide_below = 0, None
    for item in props.layer_list:
        if hide_below is not None and item.indent > hide_below:
            continue
        hide_below = None
        count += 1
        if item.layer_type == 'GROUP' and not item.is_expanded:
            hide_below = item.indent
    return count


# --- toolbar: structure -------------------------------------------------------------------------------------------

class BPSD_OT_move_layer(bpy.types.Operator):
    bl_idname = "bpsd.move_layer"
    bl_label = "Move Layer"
    bl_options = {'REGISTER', 'UNDO'}

    direction: bpy.props.EnumProperty(items=[('UP', "Up", ""), ('DOWN', "Down", "")]) # type: ignore

    @classmethod
    def description(cls, context, properties):
        return ("Move the layer up, into an open group above it and out at the top of its group"
                if properties.direction == 'UP' else
                "Move the layer down, into an open group below it and out at the bottom of its group")

    @classmethod
    def poll(cls, context):
        return _connected(context) and active_item(context.scene.bpsd_props) is not None

    def execute(self, context):
        props = context.scene.bpsd_props
        item = active_item(props)
        expanded = {it.layer_id for it in props.layer_list if it.layer_type == 'GROUP' and it.is_expanded}
        return structure_edit(self, context, "Move", lambda p: psd_engine.move_layer_step(
            p, item.layer_id, item.path, self.direction == 'UP', expanded) or None, select_id=item.layer_id)


class BPSD_OT_add_layer(bpy.types.Operator):
    bl_idname = "bpsd.add_layer"
    bl_label = "New Layer"
    bl_options = {'REGISTER', 'UNDO'}

    kind: bpy.props.EnumProperty(items=[('LAYER', "Layer", ""), ('GROUP', "Group", "")]) # type: ignore

    @classmethod
    def description(cls, context, properties):
        what = "an empty layer" if properties.kind == 'LAYER' else "a group"
        return f"Add {what} above the selected layer, at the top of an open group when a group is selected"

    @classmethod
    def poll(cls, context):
        return _connected(context)

    def execute(self, context):
        props = context.scene.bpsd_props
        item = active_item(props)
        name = _numbered_name(props, "Layer" if self.kind == 'LAYER' else "Group")
        into = bool(item and item.layer_type == 'GROUP' and item.is_expanded)
        return structure_edit(self, context, "New Layer", lambda p: psd_engine.add_layer(
            p, self.kind, name, item.layer_id if item else 0, item.path if item else "", into), select_mask=False)


class BPSD_OT_delete_layer(bpy.types.Operator):
    bl_idname = "bpsd.delete_layer"
    bl_label = "Delete Layer"
    bl_description = "Delete the selected layer (a group with its layers) from the PSD. Blender's undo can't bring it back"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return _connected(context) and active_item(context.scene.bpsd_props) is not None

    def invoke(self, context, event):
        item = active_item(context.scene.bpsd_props)
        what = f"group '{item.name}' and its layers" if item.layer_type == 'GROUP' else f"'{item.name}'"
        return context.window_manager.invoke_confirm(self, event, title="Delete Layer",
                                                     message=f"Delete {what} from the PSD?", confirm_text="Delete",
                                                     icon='WARNING')

    def execute(self, context):
        props = context.scene.bpsd_props
        index = props.active_layer_index
        item = props.layer_list[index]
        # Select what Photoshop selects: the layer below, else the one above
        end = children_end(props, index)
        neighbour = props.layer_list[end] if end < len(props.layer_list) else (
            props.layer_list[index - 1] if index > 0 else None)
        neighbour_id = neighbour.layer_id if neighbour else 0
        return structure_edit(self, context, "Delete", lambda p: psd_engine.delete_layer(p, item.layer_id, item.path),
                              select_id=neighbour_id, select_mask=False)


class BPSD_OT_group_layer(bpy.types.Operator):
    bl_idname = "bpsd.group_layer"
    bl_label = "Group / Ungroup"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def description(cls, context, properties):
        item = active_item(context.scene.bpsd_props)
        if item and item.layer_type == 'GROUP':
            return "Ungroup: move the group's layers out in its place and delete the group"
        return "Group: put the selected layer in a new group"

    @classmethod
    def poll(cls, context):
        return _connected(context) and active_item(context.scene.bpsd_props) is not None

    def execute(self, context):
        props = context.scene.bpsd_props
        item = active_item(props)
        if item.layer_type == 'GROUP':
            return structure_edit(self, context, "Ungroup",
                                  lambda p: psd_engine.ungroup(p, item.layer_id, item.path) or True, select_mask=False)
        name = _numbered_name(props, "Group")
        return structure_edit(self, context, "Group",
                              lambda p: psd_engine.group_layer(p, item.layer_id, item.path, name), select_mask=False)


class BPSD_OT_move_to_group(bpy.types.Operator):
    bl_idname = "bpsd.move_to_group"
    bl_label = "Move to Group"
    bl_description = "Move the selected layer to the top of this group"
    bl_options = {'REGISTER', 'UNDO'}

    group_id: bpy.props.IntProperty() # type: ignore
    group_path: bpy.props.StringProperty() # type: ignore

    @classmethod
    def poll(cls, context):
        return _connected(context) and active_item(context.scene.bpsd_props) is not None

    def execute(self, context):
        item = active_item(context.scene.bpsd_props)
        return structure_edit(self, context, "Move to Group", lambda p: psd_engine.move_to_group(
            p, item.layer_id, item.path, self.group_id, self.group_path) or None, select_id=item.layer_id)


class BPSD_OT_duplicate_layer(bpy.types.Operator):
    bl_idname = "bpsd.duplicate_layer"
    bl_label = "Duplicate Layer"
    bl_description = "Copy the selected layer (a group with its layers) right above it, named \"<name> copy\""
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return _connected(context) and active_item(context.scene.bpsd_props) is not None

    def execute(self, context):
        item = active_item(context.scene.bpsd_props)
        return structure_edit(self, context, "Duplicate Layer",
                              lambda p: psd_engine.duplicate_layer(p, item.layer_id, item.path), select_mask=False)


def layer_below(props, index):
    """Index of the layer right under the one at index in the same group, -1 if there is none."""
    end = children_end(props, index)
    if end < len(props.layer_list) and props.layer_list[end].indent == props.layer_list[index].indent:
        return end
    return -1


def merge_problem(props, index):
    """Why the layer at index can't be merged down, None if it can."""
    item = props.layer_list[index]
    if item.layer_type == 'GROUP':
        return "Merge Down merges a layer, not a group"
    below = layer_below(props, index)
    if below < 0:
        return f"There is no layer under '{item.name}' in its group"
    lower = props.layer_list[below]
    if lower.layer_type != 'LAYER':
        return f"'{lower.name}' isn't a pixel layer: a layer merges into a pixel layer"
    if not (item.is_visible and lower.is_visible):
        return "Show both layers first: Photoshop doesn't merge hidden layers"
    return None


def _ensure_loaded(context, index, use_mask=False):
    """Load a layer's colour (or mask) image if it isn't. Whether it is loaded now."""
    props = context.scene.bpsd_props
    item = props.layer_list[index]
    if ui_ops.find_loaded_image(props.active_psd_path, index, use_mask, item.layer_id) is not None:
        return True
    was_mask = props.active_is_mask
    props.active_is_mask = use_mask               # load_layer loads the colour or the mask by this
    try:
        bpy.ops.bpsd.load_layer('EXEC_DEFAULT', layer_path=item.path, layer_id=item.layer_id)
    finally:
        props.active_is_mask = was_mask
    return ui_ops.find_loaded_image(props.active_psd_path, index, use_mask, item.layer_id) is not None


class BPSD_OT_merge_down(bpy.types.Operator):
    bl_idname = "bpsd.merge_down"
    bl_label = "Merge Down"
    bl_description = ("Merge the selected layer into the pixel layer under it, as it shows (its mask, blend mode and "
                      "effects applied). The lower layer keeps its name, blend mode, mask and style")
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        item = active_item(context.scene.bpsd_props)
        return _connected(context) and item is not None and item.layer_type != 'GROUP'

    def execute(self, context):
        from . import gpu_comp
        props = context.scene.bpsd_props
        index = props.active_layer_index
        problem = merge_problem(props, index)
        if problem:
            self.report({'ERROR'}, problem)
            return {'CANCELLED'}
        if not gpu_comp.can_run():
            self.report({'ERROR'}, "Merge Down draws the result on the GPU, which isn't available here.")
            return {'CANCELLED'}
        below = layer_below(props, index)
        upper, lower = props.layer_list[index], props.layer_list[below]
        loaded = _ensure_loaded(context, below)
        if upper.layer_type in {'LAYER', 'SMART', 'TEXT', 'SHAPE'} and upper.stored_pixels:
            loaded = _ensure_loaded(context, index) and loaded
        if upper.has_mask and upper.mask_enabled:
            loaded = _ensure_loaded(context, index, True) and loaded
        if not loaded:
            self.report({'ERROR'}, "Merge Down: could not load the layers' pixels.")
            return {'CANCELLED'}
        ids = (upper.layer_id, upper.path, lower.layer_id, lower.path)

        def merge(psd_path):
            pixels = gpu_comp.merged_pixels(props, below, index)
            if pixels is None:
                raise RuntimeError("the GPU couldn't draw the result")
            return psd_engine.merge_down(psd_path, *ids, pixels)
        return structure_edit(self, context, "Merge Down", merge, select_mask=False, pixels=True)


class BPSD_MT_add_layer(bpy.types.Menu):
    bl_label = "New"

    def draw(self, context):
        layout = self.layout
        from .panels import ADJUSTMENT_ICONS
        split = layout.split()
        col = split.column()
        col.operator("bpsd.add_layer", text="Layer", icon='IMAGE_DATA').kind = 'LAYER'
        col.operator("bpsd.add_layer", text="Group", icon='FILE_FOLDER').kind = 'GROUP'
        col.separator()
        col.label(text="Fill")
        for kind, text in (('solid_color', "Solid Color"), ('gradient_fill', "Gradient")):
            col.operator("bpsd.add_block_adjustment", text=text, icon=ADJUSTMENT_ICONS[kind]).kind = kind
        col = split.column()
        col.label(text="Adjustment")
        col.operator("bpsd.add_block_adjustment", text="Brightness/Contrast",
                     icon=ADJUSTMENT_ICONS['brightness_contrast']).kind = 'brightness_contrast'
        col.operator("bpsd.add_levels", text="Levels", icon=ADJUSTMENT_ICONS['levels'])
        col.operator("bpsd.add_curves", text="Curves", icon=ADJUSTMENT_ICONS['curves'])
        col.operator("bpsd.add_block_adjustment", text="Exposure", icon=ADJUSTMENT_ICONS['exposure']).kind = 'exposure'
        col.separator()
        col.operator("bpsd.add_hue_saturation", text="Hue/Saturation", icon=ADJUSTMENT_ICONS['hue_saturation'])
        for kind, text in (('color_balance', "Color Balance"), ('black_and_white', "Black & White")):
            col.operator("bpsd.add_block_adjustment", text=text, icon=ADJUSTMENT_ICONS[kind]).kind = kind
        col.separator()
        col.operator("bpsd.add_block_adjustment", text="Invert", icon=ADJUSTMENT_ICONS['invert']).kind = 'invert'
        col.operator("bpsd.add_posterize", text="Posterize", icon=ADJUSTMENT_ICONS['posterize'])
        col.operator("bpsd.add_block_adjustment", text="Threshold", icon=ADJUSTMENT_ICONS['threshold']).kind = 'threshold'
        col.operator("bpsd.add_gradient_map", text="Gradient Map", icon=ADJUSTMENT_ICONS['gradient_map'])


class BPSD_MT_move_to_group(bpy.types.Menu):
    bl_label = "Move to Group"

    def draw(self, context):
        layout = self.layout
        props = context.scene.bpsd_props
        index = props.active_layer_index
        if not (0 <= index < len(props.layer_list)):
            layout.label(text="Select a layer first")
            return
        own_end = children_end(props, index)
        op = layout.operator("bpsd.move_to_group", text="(Top Level)", icon='FILE_PARENT')
        op.group_id, op.group_path = 0, ""
        for i, item in enumerate(props.layer_list):
            if item.layer_type != 'GROUP':
                continue
            if index <= i < own_end:          # the layer itself, or a group inside it
                continue
            op = layout.operator("bpsd.move_to_group", text="   " * item.indent + item.name, icon='FILE_FOLDER')
            op.group_id, op.group_path = item.layer_id, item.path


# --- visibility -----------------------------------------------------------------------------------------------------

def update_hidden_by_parent(props):
    """Dim the layers inside hidden groups, the way read_file does for the file."""
    groups = []                      # (indent, hidden) of the groups around the current item
    for item in props.layer_list:
        while groups and groups[-1][0] >= item.indent:
            groups.pop()
        hidden = bool(groups) and groups[-1][1]
        if item.hidden_by_parent != hidden:
            item.hidden_by_parent = hidden
        if item.layer_type == 'GROUP':
            groups.append((item.indent, hidden or not item.is_visible))


def set_visibilities(context, props, changes):
    """changes: [(layer_id, layer_path, visible)]. A pending edit like opacity: the nodes show it now, saving
    writes it to the PSD, and Ctrl+Z takes it back until then."""
    for layer_id, path, visible in changes:
        item = next((it for it in props.layer_list
                     if (layer_id > 0 and it.layer_id == layer_id) or (layer_id <= 0 and it.path == path)), None)
        if item is None:
            continue
        item.is_visible = visible
        item.is_visibility_dirty = item.is_visible != item.psd_is_visible
    update_hidden_by_parent(props)
    if bpy.data.node_groups.get(ui_ops.get_psd_group_name(props.active_psd_path)):
        bpy.ops.bpsd.update_psd_nodes('EXEC_DEFAULT')
    ui_ops.tag_redraw_views(context)


class BPSD_OT_toggle_visibility(bpy.types.Operator):
    bl_idname = "bpsd.toggle_visibility"
    bl_label = "Toggle Visibility"
    bl_description = ("Show or hide the layer; saving writes it to the PSD. "
                      "Alt-click: show only this layer, Alt-click again: show the rest again")
    bl_options = {'REGISTER', 'UNDO'}

    index: bpy.props.IntProperty() # type: ignore
    solo: bpy.props.BoolProperty(options={'SKIP_SAVE', 'HIDDEN'}) # type: ignore

    def invoke(self, context, event):
        self.solo = event.alt
        return self.execute(context)

    def execute(self, context):
        props = context.scene.bpsd_props
        if not (0 <= self.index < len(props.layer_list)):
            return {'CANCELLED'}
        item = props.layer_list[self.index]
        if self.solo:
            changes = self._solo_changes(props)
        else:
            changes = [(item.layer_id, item.path, not item.is_visible)]
            props.solo_state = ""
        if not changes:
            return {'CANCELLED'}
        set_visibilities(context, props, changes)
        return {'FINISHED'}

    def _solo_changes(self, props):
        item = props.layer_list[self.index]
        try:
            state = json.loads(props.solo_state) if props.solo_state else None
        except ValueError:
            state = None
        by_id = {it.layer_id: it for it in props.layer_list if it.layer_id > 0}
        if state and state.get("layer_id") == item.layer_id:
            props.solo_state = ""
            return [(int(i), by_id[int(i)].path, v) for i, v in state.get("visible", {}).items() if int(i) in by_id]
        # Show the layer and the groups it is in, hide the other layers next to each of them
        keep, chain = set(), self.index
        while chain >= 0:
            keep.add(chain)
            chain = parent_index(props, chain)
        changes, before = [], {}
        for i, other in enumerate(props.layer_list):
            if parent_index(props, i) not in keep and parent_index(props, i) != -1:
                continue                       # inside a group that isn't on the way to the layer
            want = i in keep
            if other.is_visible != want:
                changes.append((other.layer_id, other.path, want))
                before[str(other.layer_id)] = other.is_visible
        props.solo_state = json.dumps({"layer_id": item.layer_id, "visible": before})
        return changes


# --- layer masks ----------------------------------------------------------------------------------------------------

MASK_MODES = [
    ('REVEAL', "Reveal All", "Add a white mask: everything shows"),
    ('HIDE', "Hide All", "Add a black mask: nothing shows"),
    ('ALPHA', "From Transparency", "A mask from the layer's transparency"),
    ('CLIP', "From Clipping Base", "A mask from the transparency of the layer this one is clipped to"),
    ('DELETE', "Delete Mask", "Delete the layer mask"),
]


def _layer_alpha(context, index):
    """The canvas sized alpha of a pixel layer (top row first), loading the layer if it isn't. None if it can't."""
    from . import paint_mask_ops
    alpha = paint_mask_ops.layer_selection(context, index, False)
    return None if alpha is None else np.flipud(alpha).copy()


class BPSD_OT_layer_mask(bpy.types.Operator):
    bl_idname = "bpsd.layer_mask"
    bl_label = "Layer Mask"
    bl_options = {'REGISTER', 'UNDO'}

    mode: bpy.props.EnumProperty(items=MASK_MODES) # type: ignore

    @classmethod
    def description(cls, context, properties):
        return next(m[2] for m in MASK_MODES if m[0] == properties.mode)

    @classmethod
    def poll(cls, context):
        return _connected(context) and active_item(context.scene.bpsd_props) is not None

    def execute(self, context):
        props = context.scene.bpsd_props
        index = props.active_layer_index
        item = props.layer_list[index]
        w, h = props.psd_width, props.psd_height
        if self.mode == 'DELETE':
            if not item.has_mask:
                return {'CANCELLED'}
            return structure_edit(self, context, "Delete Mask",
                                  lambda p: psd_engine.set_layer_mask(p, item.layer_id, item.path, None),
                                  select_mask=False, pixels=True)
        if self.mode == 'REVEAL':
            mask, default = np.ones((h, w), np.float32), 255
        elif self.mode == 'HIDE':
            mask, default = np.zeros((h, w), np.float32), 0
        else:
            source = index if self.mode == 'ALPHA' else item.clip_base_index
            if self.mode == 'CLIP' and (not item.is_clipping_mask or source < 0):
                self.report({'ERROR'}, f"'{item.name}' isn't clipped to a layer.")
                return {'CANCELLED'}
            mask, default = _layer_alpha(context, source), 0
            if mask is None:
                self.report({'ERROR'}, f"'{props.layer_list[source].name}' has no pixels to make a mask from.")
                return {'CANCELLED'}
        return structure_edit(self, context, "Layer Mask",
                              lambda p: psd_engine.set_layer_mask(p, item.layer_id, item.path, mask, default),
                              select_mask=True, pixels=True)


class BPSD_OT_mask_button(bpy.types.Operator):
    bl_idname = "bpsd.mask_button"
    bl_label = "Layer Mask"
    bl_options = {'INTERNAL'}

    @classmethod
    def description(cls, context, properties):
        item = active_item(context.scene.bpsd_props)
        if item and item.has_mask:
            return "Paint the layer mask (click again for the layer)"
        return "Add a layer mask (Reveal All)"

    @classmethod
    def poll(cls, context):
        return _connected(context) and active_item(context.scene.bpsd_props) is not None

    def execute(self, context):
        props = context.scene.bpsd_props
        index = props.active_layer_index
        item = props.layer_list[index]
        if not item.has_mask:
            return bpy.ops.bpsd.layer_mask('EXEC_DEFAULT', True, mode='REVEAL')     # True: an undo step
        return bpy.ops.bpsd.select_layer('EXEC_DEFAULT', index=index, path=item.path, layer_id=item.layer_id,
                                         is_mask=not (props.active_is_mask and not props.stencil_is_target))


MASK_EDITS = [
    ('INVERT', "Invert Mask", "Invert the layer mask: what it hid shows, what showed is hidden"),
    ('TOGGLE', "Disable / Enable Mask", "Switch the layer mask off, or on again, keeping it"),
    ('APPLY', "Apply Mask", "Multiply the layer's transparency by its mask, then delete the mask"),
]


class BPSD_OT_mask_edit(bpy.types.Operator):
    bl_idname = "bpsd.mask_edit"
    bl_label = "Layer Mask"
    bl_options = {'REGISTER', 'UNDO'}

    action: bpy.props.EnumProperty(items=MASK_EDITS) # type: ignore

    @classmethod
    def description(cls, context, properties):
        return next(m[2] for m in MASK_EDITS if m[0] == properties.action)

    @classmethod
    def poll(cls, context):
        item = active_item(context.scene.bpsd_props)
        return _connected(context) and item is not None and item.has_mask

    def execute(self, context):
        props = context.scene.bpsd_props
        item = active_item(props)
        layer_id, path = item.layer_id, item.path
        if self.action == 'INVERT':
            return structure_edit(self, context, "Invert Mask",
                                  lambda p: psd_engine.invert_mask(p, layer_id, path), pixels=True)
        if self.action == 'TOGGLE':
            enabled = not item.mask_enabled
            return structure_edit(self, context, "Disable Mask" if not enabled else "Enable Mask",
                                  lambda p: psd_engine.set_mask_enabled(p, layer_id, path, enabled))
        if item.layer_type != 'LAYER':
            self.report({'ERROR'}, "Apply Mask: only a pixel layer's mask can be applied.")
            return {'CANCELLED'}
        w, h = props.psd_width, props.psd_height

        def apply(psd_path):
            color = psd_engine.read_layer(psd_path, path, w, h, False, layer_id)[0]
            mask = psd_engine.read_layer(psd_path, path, w, h, True, layer_id)[0]
            if color is None or mask is None:
                raise RuntimeError("could not read the layer")
            pixels = np.asarray(color, np.float32).reshape(-1, 4).copy()
            pixels[:, 3] *= np.asarray(mask, np.float32).reshape(-1, 4)[:, 0]
            pixels[:, 3] = np.round(pixels[:, 3] * 255.0) / 255.0       # written as bytes by truncation
            return psd_engine.apply_mask(psd_path, layer_id, path, pixels)
        return structure_edit(self, context, "Apply Mask", apply, select_mask=False, pixels=True)


class BPSD_MT_layer_mask(bpy.types.Menu):
    bl_label = "Layer Mask"

    def draw(self, context):
        layout = self.layout
        item = active_item(context.scene.bpsd_props)
        for mode, text, _ in MASK_MODES[:-1]:
            row = layout.row()
            if mode == 'ALPHA':
                row.enabled = bool(item and item.layer_type in {'LAYER', 'SMART', 'TEXT', 'SHAPE'})
            elif mode == 'CLIP':
                row.enabled = bool(item and item.is_clipping_mask and item.clip_base_index >= 0)
            icon = {'REVEAL': 'MOD_MASK', 'HIDE': 'MOD_MASK', 'ALPHA': 'IMAGE_ALPHA', 'CLIP': 'TRACKING_FORWARDS'}[mode]
            row.operator("bpsd.layer_mask", text=text, icon=icon).mode = mode
        layout.separator()
        has_mask = bool(item and item.has_mask)
        col = layout.column()
        col.enabled = has_mask
        col.operator("bpsd.mask_edit", text="Invert Mask", icon='ARROW_LEFTRIGHT').action = 'INVERT'
        disabled = has_mask and not item.mask_enabled
        col.operator("bpsd.mask_edit", text="Enable Mask" if disabled else "Disable Mask",
                     icon='HIDE_OFF' if disabled else 'HIDE_ON').action = 'TOGGLE'
        row = col.row()
        row.enabled = bool(item and item.layer_type == 'LAYER')
        row.operator("bpsd.mask_edit", text="Apply Mask", icon='CHECKMARK').action = 'APPLY'
        layout.separator()
        row = layout.row()
        row.enabled = has_mask
        row.operator("bpsd.layer_mask", text="Delete Mask", icon='TRASH').mode = 'DELETE'


# --- Lock Transparency --------------------------------------------------------------------------------------------

# Brushes whose Affect Alpha a locked layer switched off: brush name_full -> the value to put back
_alpha_restore = {}


def release_alpha_lock(restore=True):
    """Put back the brushes' Affect Alpha (restore=False: forget them, after loading another file). Before saving,
    so a .blend never keeps a brush with Affect Alpha off because of a lock."""
    for name, value in list(_alpha_restore.items()):
        other = next((b for b in bpy.data.brushes if b.name_full == name), None) if restore else None
        if other is not None:
            other.use_alpha = value
    _alpha_restore.clear()


def sync_alpha_lock(context):
    """Lock Transparency while painting. Blender's brush has no such lock, but with its Affect Alpha off
    (Brush.use_alpha) painting keeps the alpha as it is, which is the same. Switched off while the colour of a layer
    with Lock Transparency is the paint target, put back as it was otherwise. Cheap: the selection, the lock and
    the add-on's timer call it."""
    scene = getattr(context, "scene", None)
    props = getattr(scene, "bpsd_props", None) if scene is not None else None
    if props is None:
        return
    item = active_item(props) if len(props.layer_list) else None
    lock = bool(item is not None and item.lock_transparency and item.layer_type == 'LAYER'
                and not props.active_is_mask and not props.stencil_is_target)
    paint = scene.tool_settings.image_paint if scene.tool_settings else None
    brush = paint.brush if paint is not None else None
    if lock and brush is not None and brush.name_full not in _alpha_restore and brush.use_alpha:
        _alpha_restore[brush.name_full] = True
        brush.use_alpha = False
    for name in list(_alpha_restore):
        if lock and brush is not None and name == brush.name_full:
            continue
        other = next((b for b in bpy.data.brushes if b.name_full == name), None)
        if other is not None:
            other.use_alpha = _alpha_restore[name]
        del _alpha_restore[name]


# --- layer style ----------------------------------------------------------------------------------------------------

class BPSD_OT_toggle_effect(bpy.types.Operator):
    bl_idname = "bpsd.toggle_effect"
    bl_label = "Toggle Effect"
    bl_description = "Switch this effect on or off in the PSD"
    bl_options = {'REGISTER', 'UNDO'}

    key: bpy.props.StringProperty() # type: ignore
    index: bpy.props.IntProperty() # type: ignore
    enabled: bpy.props.BoolProperty() # type: ignore

    def execute(self, context):
        item = active_item(context.scene.bpsd_props)
        if item is None:
            return {'CANCELLED'}
        return structure_edit(self, context, "Layer Style", lambda p: psd_engine.set_effect_enabled(
            p, item.layer_id, item.path, self.key, self.index, self.enabled))


class BPSD_OT_toggle_effects_visible(bpy.types.Operator):
    bl_idname = "bpsd.toggle_effects_visible"
    bl_label = "Show / Hide Layer Style"
    bl_description = "Show or hide the layer's whole style in the PSD, keeping each effect's own switch"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        item = active_item(context.scene.bpsd_props)
        return _connected(context) and item is not None and bool(item.effects)

    def execute(self, context):
        item = active_item(context.scene.bpsd_props)
        effects = item.get_effects() or {}
        visible = not effects.get("visible", True)
        return structure_edit(self, context, "Layer Style", lambda p: psd_engine.set_effects_visible(
            p, item.layer_id, item.path, visible))


EFFECT_KINDS = [(kind, layer_effects.EFFECT_LABELS[kind], "") for kind in layer_style.KINDS]

EFFECT_ICONS = {"drop_shadow": 'MOD_SHRINKWRAP', "inner_shadow": 'MOD_SOLIDIFY', "outer_glow": 'LIGHT_SUN',
                "inner_glow": 'LIGHT_POINT', "bevel_emboss": 'MOD_BEVEL', "stroke": 'MESH_CIRCLE'}


def _present_effect_kinds(item):
    effects = item.get_effects() or {} if item else {}
    return {entry.get("kind") for entry in effects.get("listing") or effects.get("effects") or []}


class BPSD_OT_add_effect(bpy.types.Operator):
    bl_idname = "bpsd.add_effect"
    bl_label = "Add Effect"
    bl_options = {'REGISTER', 'UNDO'}

    kind: bpy.props.EnumProperty(items=EFFECT_KINDS) # type: ignore

    @classmethod
    def description(cls, context, properties):
        label = layer_effects.EFFECT_LABELS.get(properties.kind, "effect")
        return f"Add a {label} with Photoshop's default settings to the layer's style"

    @classmethod
    def poll(cls, context):
        return _connected(context) and active_item(context.scene.bpsd_props) is not None

    def execute(self, context):
        item = active_item(context.scene.bpsd_props)
        if layer_style.KINDS[self.kind][1] is None and self.kind in _present_effect_kinds(item):
            label = layer_effects.EFFECT_LABELS[self.kind]
            self.report({'ERROR'}, f"'{item.name}' has a {label} already: Photoshop allows one")
            return {'CANCELLED'}
        return structure_edit(self, context, "Add Effect", lambda p: psd_engine.add_effect(
            p, item.layer_id, item.path, self.kind), select_id=item.layer_id)


class BPSD_OT_remove_effect(bpy.types.Operator):
    bl_idname = "bpsd.remove_effect"
    bl_label = "Remove Effect"
    bl_description = "Remove this effect from the layer's style"
    bl_options = {'REGISTER', 'UNDO'}

    key: bpy.props.StringProperty() # type: ignore
    index: bpy.props.IntProperty() # type: ignore

    @classmethod
    def poll(cls, context):
        return _connected(context) and active_item(context.scene.bpsd_props) is not None

    def execute(self, context):
        item = active_item(context.scene.bpsd_props)
        return structure_edit(self, context, "Remove Effect", lambda p: psd_engine.remove_effect(
            p, item.layer_id, item.path, self.key, self.index), select_id=item.layer_id)


class BPSD_OT_clear_layer_style(bpy.types.Operator):
    bl_idname = "bpsd.clear_layer_style"
    bl_label = "Clear Layer Style"
    bl_description = "Remove every effect of the layer's style"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        item = active_item(context.scene.bpsd_props)
        return _connected(context) and item is not None and bool(item.effects)

    def execute(self, context):
        item = active_item(context.scene.bpsd_props)
        return structure_edit(self, context, "Clear Layer Style", lambda p: psd_engine.clear_style(
            p, item.layer_id, item.path), select_id=item.layer_id)


class BPSD_MT_layer_style(bpy.types.Menu):
    bl_label = "Add Layer Effect"

    def draw(self, context):
        layout = self.layout
        item = active_item(context.scene.bpsd_props)
        present = _present_effect_kinds(item)
        for kind, label, _ in EFFECT_KINDS:
            row = layout.row()
            # Photoshop allows several shadows and strokes, one of each other kind
            row.enabled = layer_style.KINDS[kind][1] is not None or kind not in present
            row.operator("bpsd.add_effect", text=label, icon=EFFECT_ICONS[kind]).kind = kind
        layout.separator()
        layout.operator("bpsd.clear_layer_style", text="Clear Layer Style", icon='TRASH')


# --- New PSD ----------------------------------------------------------------------------------------------------------

def _default_folder():
    props = bpy.context.scene.bpsd_props
    if props.active_psd_path:
        return os.path.dirname(props.active_psd_path)
    if bpy.data.filepath:
        return os.path.dirname(bpy.data.filepath)
    return os.path.join(os.path.expanduser("~"), "Desktop")


class BPSD_OT_new_psd(bpy.types.Operator):
    bl_idname = "bpsd.new_psd"
    bl_label = "New PSD"
    bl_description = "Create a new PSD and work on it"
    bl_options = {'REGISTER'}

    name: bpy.props.StringProperty(name="Name", default="untitled") # type: ignore
    folder: bpy.props.StringProperty(name="Folder", subtype='DIR_PATH') # type: ignore
    width: bpy.props.IntProperty(name="Width", default=2048, min=1, max=30000, subtype='PIXEL') # type: ignore
    height: bpy.props.IntProperty(name="Height", default=2048, min=1, max=30000, subtype='PIXEL') # type: ignore
    depth: bpy.props.EnumProperty(name="Bit Depth", items=[('8bit', "8 bit", ""), ('16bit', "16 bit", ""),
                                                           ('32bit', "32 bit", "")]) # type: ignore
    fill: bpy.props.EnumProperty(name="Background", items=[('TRANSPARENT', "Transparent", ""), ('WHITE', "White", ""),
                                                           ('BLACK', "Black", "")]) # type: ignore
    make_nodes: bpy.props.BoolProperty(name="Make Nodes on Active Object", default=True,
                                       description="Put the PSD's node group in the active object's material") # type: ignore

    def invoke(self, context, event):
        if not self.folder:
            self.folder = _default_folder()
        return context.window_manager.invoke_props_dialog(self, width=360, confirm_text="Create")

    def draw(self, context):
        col = self.layout.column()
        col.prop(self, "name")
        col.prop(self, "folder")
        row = col.row(align=True)
        row.prop(self, "width")
        row.prop(self, "height")
        col.prop(self, "depth")
        col.prop(self, "fill")
        row = col.row()
        row.enabled = bool(context.active_object and context.active_object.type == 'MESH')
        row.prop(self, "make_nodes")

    def execute(self, context):
        name = self.name.strip()
        if not name:
            self.report({'ERROR'}, "The PSD needs a name.")
            return {'CANCELLED'}
        if not name.lower().endswith((".psd", ".psb")):
            name += ".psd"
        folder = bpy.path.abspath(self.folder or _default_folder())
        path = os.path.normpath(os.path.join(folder, name))
        if os.path.exists(path):
            self.report({'ERROR'}, f"'{path}' already exists.")
            return {'CANCELLED'}
        try:
            os.makedirs(folder, exist_ok=True)
            psd_engine.create_psd(path, self.width, self.height, self.depth, self.fill)
        except Exception as e:
            self.report({'ERROR'}, f"Could not create the PSD: {e}")
            return {'CANCELLED'}

        img = bpy.data.images.load(path, check_existing=True)
        props = context.scene.bpsd_props
        props.active_psd_image = img.name
        bpy.ops.bpsd.connect_psd('INVOKE_DEFAULT')
        if self.make_nodes and context.active_object and context.active_object.type == 'MESH':
            bpy.ops.bpsd.create_psd_nodes('EXEC_DEFAULT')
        if props.layer_list:
            _select_by_id(context, props.layer_list[0].layer_id)
        self.report({'INFO'}, f"Created {path}")
        return {'FINISHED'}


classes = (
    BPSD_UL_layers,
    BPSD_OT_rename_layer,
    BPSD_OT_move_layer,
    BPSD_OT_add_layer,
    BPSD_OT_delete_layer,
    BPSD_OT_group_layer,
    BPSD_OT_move_to_group,
    BPSD_OT_duplicate_layer,
    BPSD_OT_merge_down,
    BPSD_MT_add_layer,
    BPSD_MT_move_to_group,
    BPSD_OT_toggle_visibility,
    BPSD_OT_layer_mask,
    BPSD_OT_mask_button,
    BPSD_OT_mask_edit,
    BPSD_MT_layer_mask,
    BPSD_OT_toggle_effect,
    BPSD_OT_toggle_effects_visible,
    BPSD_OT_add_effect,
    BPSD_OT_remove_effect,
    BPSD_OT_clear_layer_style,
    BPSD_MT_layer_style,
    BPSD_OT_new_psd,
)
