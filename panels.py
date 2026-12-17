import bpy
import os
from . import ui_ops
from . import ps_bridge
from . import node_ops
from . import paint_mask_ops
from . import gradient_editor
from . import layer_effects
from . import fx_preview
from . import layer_ops
from . import gradient_ramp

ADJUSTMENT_ICONS = {
    'hue_saturation': 'MOD_HUE_SATURATION',
    'curves': 'FCURVE',
    'gradient_map': 'COLOR',
    'posterize': 'IPO_CONSTANT',
    'levels': 'SEQ_HISTOGRAM',
}


def get_icon(item):
    match item.layer_type:
        case 'GROUP':
            return 'FILE_FOLDER'
        case 'SMART':
            return 'OUTLINER_DATA_LATTICE'
        case 'ADJUSTMENT':
            return ADJUSTMENT_ICONS.get(item.adjustment_type, 'CURVE_DATA')
        case 'UNKNOWN':
            return 'FILE'
    return 'IMAGE_DATA'


# --- the selected layer -----------------------------------------------------------------------------------------

def _strip(layout):
    """Joined icon buttons, drawn like the Reload / Close / Sync row."""
    return layout.row(align=True)


def draw_layer_toolbar(layout, props, item):
    row = layout.row()
    row.prop(item, "name", text="", icon=get_icon(item))
    strip = _strip(row)
    sub = strip.row(align=True)
    sub.enabled = item.layer_type in {'LAYER', 'SMART'} or (props.active_is_mask and item.has_mask)
    sub.operator("bpsd.stencil_from_layer", text="", icon='SELECT_SET')
    sub.menu("BPSD_MT_stencil_from_layer", text="", icon='DOWNARROW_HLT')
    strip.operator("bpsd.set_clipping_mask", text="", icon='TRACKING_FORWARDS', depress=item.is_clipping_mask)
    mask_on = props.active_is_mask and item.has_mask and not props.stencil_is_target
    strip.operator("bpsd.mask_button", text="", icon='MOD_MASK', depress=mask_on)
    strip.menu("BPSD_MT_layer_mask", text="", icon='DOWNARROW_HLT')
    strip.menu("BPSD_MT_layer_style", text="", icon='SHADERFX')


def draw_layer_panel(layout, props, item):
    draw_layer_toolbar(layout, props, item)

    col = layout.column(align=True)
    row = col.row(align=True)
    # Adjustments the preview can compute use their real blend mode; the rest
    # get a stand-in colour with its own mode (Adjustment Visualization below)
    visualized = item.layer_type == 'ADJUSTMENT' and not node_ops.is_live_adjustment(item)
    row.prop(item, "adj_vis_blend_mode" if visualized else "blend_mode", text="")
    row.prop(item, "opacity", text="Opacity", slider=True)
    if item.layer_type == "LAYER":
        op = row.operator("bpsd.load_layer", text="", icon='FILE_REFRESH')
        op.layer_path = item.path
        op.layer_id = item.layer_id

    draw_adjustment(layout, props, item, visualized)
    draw_layer_effects(layout, props, item)

    # A channel edit in progress must stay finishable with the tools collapsed.
    if item.layer_type == 'LAYER' and item.temp_channel_active:
        row = layout.row(align=True)
        row.alert = True
        row.operator("bpsd.save_channels", text="Save Channels", icon='FILE_TICK')
        row.operator("bpsd.cancel_channels", text="Cancel", icon='X')

    # One switch for every layer (a scene property), so it stays open or
    # closed while clicking through the list.
    header, body = layout.panel_prop(props, "show_layer_tools")
    header.label(text="Layer Tools")
    if body is not None:
        draw_layer_tools(body.column(), props, item, visualized)


def draw_levels(col, item):
    """A levels layer's settings, one channel (or the composite) at a time, laid out like Photoshop's."""
    box = col.box()
    box.row().prop(item, "levels_channel", expand=True)
    sub = box.column(align=True)
    sub.label(text="Input Levels")
    row = sub.row(align=True)
    row.prop(item, "levels_input_black", text="")
    row.prop(item, "levels_gamma", text="")
    row.prop(item, "levels_input_white", text="")
    sub = box.column(align=True)
    sub.label(text="Output Levels")
    row = sub.row(align=True)
    row.prop(item, "levels_output_black", text="")
    row.prop(item, "levels_output_white", text="")



ADJUSTMENT_LABELS = {'gradient_map': "Gradient Map", 'levels': "Levels", 'posterize': "Posterize"}


def draw_adjustment(layout, props, item, visualized):
    """An adjustment layer's settings, in a sub-panel that stays open or closed across layers."""
    if item.layer_type != 'ADJUSTMENT':
        return
    label = ADJUSTMENT_LABELS.get(item.adjustment_type, item.adjustment_type.replace("_", " ").title() or "Adjustment")
    header, body = layout.panel("BPSD_adjustment", default_closed=False)
    header.label(text=label, icon=ADJUSTMENT_ICONS.get(item.adjustment_type, 'CURVE_DATA'))
    if body is None:
        return
    col = body.column()
    if item.adjustment_type == 'gradient_map':
        draw_gradient_map(col, props, item)
    elif item.adjustment_type == 'posterize' and item.adjustment_data:
        col.prop(item, "posterize_levels", slider=True)
    elif item.adjustment_type == 'levels' and item.adjustment_data:
        draw_levels(col, item)
    else:
        col.label(text="Edited in Photoshop only", icon='INFO')
    if visualized:
        col.label(text="Preview stand-in:")
        row = col.row()
        row.prop(item, "adj_vis_color", text="")
        row.prop(item, "adj_vis_alpha", text="Alpha", slider=True)


def draw_gradient_map(col, props, item):
    gradient = item.get_gradient()
    if gradient is None:
        # Noise gradients and non-RGB stops aren't decoded
        col.label(text="Gradient can only be edited in Photoshop", icon='INFO')
        return
    gradient_ramp.draw(col, props, item, gradient)
    row = col.row(align=True)
    row.scale_y = 0.8
    row.prop(item, "gradient_method", text="")
    row.prop(item, "gradient_reversed", toggle=True)
    row.prop(item, "gradient_dithered", toggle=True)
    text = "Edit Oklch Curves..." if gradient_editor.has_curve(props, item) else "Edit as Oklch Curves..."
    col.operator("bpsd.open_gradient_editor", icon='IPO_BEZIER', text=text).layer_id = item.layer_id


class BPSD_OT_effect_info(bpy.types.Operator):
    bl_idname = "bpsd.effect_info"
    bl_label = "Effect"
    bl_options = {'INTERNAL'}

    info: bpy.props.StringProperty(options={'SKIP_SAVE'}) # type: ignore

    @classmethod
    def description(cls, context, properties):
        return properties.info

    def execute(self, context):
        return {'CANCELLED'}


def _effect_rows(item):
    """(listing entry, settings or None for an effect that is off), in the style's order."""
    effects = item.get_effects() or {}
    settings = iter(effects.get("effects", []))
    listing = effects.get("listing")
    if listing is None:          # read before effects were listed
        return [({"kind": e.get("kind"), "key": "", "index": 0, "enabled": True, "summary": layer_effects.summary(e)}, e)
                for e in effects.get("effects", [])]
    return [(entry, next(settings, None) if entry["enabled"] else None) for entry in listing]


def draw_layer_effects(layout, props, item):
    """The layer style: each effect with its own eye, details in the name's tooltip."""
    effects = item.get_effects()
    if not effects and item.fill_opacity >= 0.999:
        return
    header, body = layout.panel("BPSD_layer_style", default_closed=False)
    header.label(text="Layer Style", icon='SHADERFX')
    if effects:
        visible = effects.get("visible", True)
        header.operator("bpsd.toggle_effects_visible", text="", emboss=False,
                        icon='HIDE_OFF' if visible else 'HIDE_ON')
    if body is None:
        return
    col = body.column(align=True)
    if item.fill_opacity < 0.999:
        col.label(text=f"Fill: {round(item.fill_opacity * 100)}%", icon='MOD_OPACITY')
    if not effects:
        return
    hidden = not effects.get("visible", True)
    drawn = fx_preview.drawn_effect_dicts(props, item)
    any_drawn = False
    for entry, settings in _effect_rows(item):
        row = col.row(align=True)
        row.active = entry["enabled"] and not hidden
        eye = row.operator("bpsd.toggle_effect", text="", emboss=False,
                           icon='HIDE_OFF' if entry["enabled"] else 'HIDE_ON')
        eye.key, eye.index, eye.enabled = entry["key"], entry["index"], not entry["enabled"]
        row.enabled = bool(entry["key"])
        info = entry.get("summary", "")
        note = None
        if settings is not None:
            if settings in drawn:
                any_drawn = True
                missing = _missing_in_preview(settings)
                if missing:
                    note = f"The preview leaves out: {', '.join(missing)}"
            elif item.layer_type == 'ADJUSTMENT' and not (item.has_mask and item.mask_enabled):
                note = "An adjustment layer without a mask has no edges: Photoshop draws none of its effects"
            else:
                note = "Not drawn in the preview"
        label = layer_effects.EFFECT_LABELS.get(entry["kind"], str(entry["kind"]).replace("_", " ").title())
        name = row.row(align=True)
        name.alignment = 'LEFT'
        op = name.operator("bpsd.effect_info", text=label, emboss=False)
        op.info = info + (f"\n{note}" if note else "")
        if note and entry["enabled"] and not hidden:
            warn = row.row(align=True)
            warn.alignment = 'RIGHT'
            warn.label(text="", icon='ERROR')
    if any_drawn:
        body.prop(props, "bevel_live", text="Live While Painting")


def _missing_in_preview(effect):
    """Names of the parts of a drawn effect's settings that the preview leaves out."""
    effect = layer_effects.named(effect)
    if effect.get("kind") == "bevel_emboss":
        return [name for name, key in (("Contour", "contour"), ("Texture", "texture"))
                if effect.get(key, {}).get("enabled")]
    kind = effect.get("kind")
    missing = []
    if kind in ("drop_shadow", "inner_shadow", "outer_glow", "inner_glow") and effect.get("noise", 0.0) > 0.0:
        missing.append("Noise")
    if kind in ("outer_glow", "inner_glow") and effect.get("gradient"):
        missing.append("Gradient")
    if kind == "stroke":
        fill = effect.get("fill_type", "color")
        if fill != "color":
            missing.append(f"{fill.title()} Fill")
        if effect.get("overprint"):
            missing.append("Overprint")
    return missing



def draw_layer_tools(col, props, item, visualized):
    row = col.row()
    row.prop(item, "uv_override", text="UV Override")
    row.scale_y = 0.8

    if item.layer_type == 'LAYER' and not item.temp_channel_active:
        col.separator(factor=0.5)
        row = col.row(align=True)
        row.scale_y = 0.8
        row.prop(item, "temp_channel_r", toggle=True)
        row.prop(item, "temp_channel_g", toggle=True)
        row.prop(item, "temp_channel_b", toggle=True)
        row.prop(item, "temp_channel_a", toggle=True)
        row = col.row()
        row.scale_y = 0.8
        all_selected = item.temp_channel_r and item.temp_channel_g and item.temp_channel_b and item.temp_channel_a
        none_selected = not (item.temp_channel_r or item.temp_channel_g or item.temp_channel_b or item.temp_channel_a)
        row.enabled = not (all_selected or none_selected)
        row.operator("bpsd.edit_channels", text="Edit Channels", icon='IMAGE_DATA')

    if item.layer_type == 'LAYER' or props.active_is_mask:
        col.separator(factor=0.5)
        col.label(text="Bake to Mask:" if props.active_is_mask else "Bake to Layer:")
        grid = col.grid_flow(row_major=True, columns=3, even_columns=True, align=True)
        grid.scale_y = 0.8
        grid.operator("bpsd.bake_ao", text="AO")
        op = grid.operator("bpsd.bake_lighting", text="Gloss")
        op.kind = 'GLOSSY'
        op = grid.operator("bpsd.bake_lighting", text="Diffuse")
        op.kind = 'DIFFUSE'
        grid = col.grid_flow(row_major=True, columns=2, even_columns=True, align=True)
        grid.scale_y = 0.8
        for kind, text, dist, contrast in (
            ('CONCAVE', "Concavity", 0.1, 2.0),
            ('CONVEX', "Convexity", 0.1, 2.0),
            ('THICKNESS', "Thickness", 0.5, 1.0),
            ('EDGES', "Sharp Edges", 0.02, 4.0),
        ):
            op = grid.operator("bpsd.bake_curvature", text=text)
            op.kind = kind
            op.distance, op.contrast, op.invert = dist, contrast, False


# --- the panel ----------------------------------------------------------------------------------------------------

def draw_layers_header(layout, props):
    """"Layers", the stack's toolbar, then the stencil button (kept apart: it is about painting, not the PSD)."""
    from . import paint_mask_ops
    row = layout.row()
    row.label(text="Layers")
    strip = _strip(row)
    strip.operator("bpsd.move_layer", text="", icon='TRIA_UP').direction = 'UP'
    strip.operator("bpsd.move_layer", text="", icon='TRIA_DOWN').direction = 'DOWN'
    strip.operator("bpsd.add_layer", text="", icon='ADD').kind = 'LAYER'
    strip.menu("BPSD_MT_add_layer", text="", icon='DOWNARROW_HLT')
    strip.operator("bpsd.delete_layer", text="", icon='TRASH')
    strip.operator("bpsd.group_layer", text="", icon='NEWFOLDER')
    strip.menu("BPSD_MT_move_to_group", text="", icon='FILE_PARENT')
    row.separator(factor=1.0)
    has_stencil = paint_mask_ops.stencil_image() is not None
    stencil = _strip(row)
    stencil.operator("bpsd.stencil_button", text="", icon='SELECT_SET', depress=has_stencil)
    stencil.menu("BPSD_MT_new_stencil", text="", icon='DOWNARROW_HLT')


class BPSD_PT_main_panel(bpy.types.Panel):
    bl_label = "Photoshop Sync"
    bl_idname = "BPSD_PT_main_panel"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'BPSD'

    def draw(self, context):
        layout = self.layout
        props = context.scene.bpsd_props
        from . import paint_mask_ops

        col = layout.column(align=True)
        row = col.row(align=True)
        row.prop(props, "active_psd_image", text="")
        row.operator("bpsd.new_psd", text="", icon='ADD')
        is_valid = props.active_psd_image != "NONE" and props.active_psd_image in bpy.data.images

        is_already_synced = False
        if is_valid and props.active_psd_path and len(props.layer_list) > 0:
            img = bpy.data.images.get(props.active_psd_image)
            if img:
                selected_path = os.path.normpath(bpy.path.abspath(img.filepath))
                synced_path = os.path.normpath(props.active_psd_path)
                is_already_synced = (selected_path == synced_path)

        row = col.row(align=True)
        row.enabled = is_valid
        row.operator("bpsd.connect_psd", icon='FILE_REFRESH', text="Reload" if is_already_synced else "Open")
        if is_already_synced:
            row.operator("bpsd.stop_sync", text="Close", icon='X')
            row.prop(props, "sync_enabled", text="Sync", icon='UV_SYNC_SELECT', toggle=True)

        # Only what needs attention: a fallback, a skipped layer, something Photoshop did differently
        if ui_ops.sync_status_is_notable(props.ps_sync_status):
            col.label(text=props.ps_sync_status, icon='INFO')
        if is_already_synced and not props.sync_enabled:
            col.label(text="Sync paused: Photoshop isn't updated", icon='PAUSE')

        if not is_valid or len(props.layer_list) == 0:
            return

        layout.separator(factor=0.5)
        draw_layers_header(layout, props)
        paint_mask_ops.draw_stencil_bar(layout, context, props)
        rows = layer_ops.visible_row_count(props)
        layout.template_list("BPSD_UL_layers", "", props, "layer_list", props, "list_index",
                             rows=max(min(rows, 24), 3), maxrows=max(rows, 3), sort_lock=True)

        if 0 <= props.active_layer_index < len(props.layer_list):
            draw_layer_panel(layout, props, props.layer_list[props.active_layer_index])

        layout.separator(factor=0.5)
        psd_name = os.path.basename(props.active_psd_path.replace("\\", "/"))
        row_hl = layout.box().row(align=True)
        row_hl.operator("bpsd.highlight_psd", text=f"{psd_name}", icon='IMAGE_DATA', emboss=False)
        is_preview = False
        ng = bpy.data.node_groups.get(ui_ops.get_psd_group_name(props.active_psd_path))
        if ng:
            for node in ng.nodes:
                if node.get("bpsd_output_toggle"):
                    is_preview = node.inputs['Factor'].default_value > 0.5
                    break
        row_hl.operator("bpsd.toggle_output_mode", text="",
                        icon='SHADING_TEXTURE' if is_preview else 'SHADING_RENDERED', depress=is_preview)

        row = layout.row(align=True)
        row.operator("bpsd.create_psd_nodes", icon='SHADING_RENDERED', text="Make Nodes")
        row.operator("bpsd.update_psd_nodes", icon='FILE_REFRESH', text="Update Nodes")
        row.prop(props, "use_closest_interpolation", text="", toggle=True,
                 icon='ALIASED' if props.use_closest_interpolation else 'ANTIALIASED')

        row = layout.row(align=True)
        row.alert = props.ps_is_dirty or props.ps_disk_conflict
        row.operator("bpsd.save_all_layers", text="Save", icon='FILE_TICK')
        if props.ps_is_dirty:
            row = layout.row(align=True)
            row.alert = True
            row.label(text="Photoshop has unsaved changes!", icon='ERROR')
        if props.ps_disk_conflict:
            row = layout.row(align=True)
            row.alert = True
            row.label(text="Disk file changed! Save will overwrite.", icon='ERROR')


class BPSD_PT_layer_context(bpy.types.Panel):
    bl_label = "Debug"
    bl_idname = "BPSD_PT_layer_context"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'BPSD'
    bl_parent_id = "BPSD_PT_main_panel"
    bl_options = {"DEFAULT_CLOSED"}

    @classmethod
    def poll(cls, context):
        return context.scene.bpsd_props is not None

    def draw(self, context):
        layout = self.layout
        props = context.scene.bpsd_props

        has_active_layer = (props.active_layer_index >= 0 and
                            props.active_layer_index < len(props.layer_list) and
                            props.active_layer_path != "")

        col = layout.column()
        col.operator("bpsd.reload_all", text="Reload All Synced", icon='FILE_REFRESH')
        col.operator("bpsd.clean_orphans", text="Purge Old Layers", icon='TRASH')

        if has_active_layer:
            item = props.layer_list[props.active_layer_index]
            layout.label(text=f"Selected: {item.name}", icon='PREFERENCES')
        else:
            layout.label(text="Selected: None", icon='PREFERENCES')

        box = layout.box()
        box = box.row()
        box.enabled = has_active_layer

        row = box.row()
        op = row.operator("bpsd.load_layer", text="Force Load", icon='TEXTURE')
        if has_active_layer:
            op.layer_path = props.layer_list[props.active_layer_index].path

        row = box.row()
        op = row.operator("bpsd.save_layer", text="Force Save", icon='FILE_TICK')

        layout.separator()
        layout.label(text="Node Operations")

        col = layout.column()
        col.enabled = has_active_layer
        col.operator("bpsd.create_layer_node", icon='NODETREE')
        col.operator("bpsd.create_layer_frame", icon='FRAME_PREV')

        col = layout.column()
        col.operator("bpsd.create_group_nodes", icon='FILE_FOLDER')

        layout.separator()
        layout.operator("bpsd.debug_rw_test", icon='FILE_REFRESH', text="Debug RW Test")