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
from . import curves_widget
from . import effect_props

ADJUSTMENT_ICONS = {
    'hue_saturation': 'MOD_HUE_SATURATION',
    'curves': 'FCURVE',
    'gradient_map': 'COLOR',
    'posterize': 'IPO_CONSTANT',
    'levels': 'SEQ_HISTOGRAM',
    'invert': 'SELECT_DIFFERENCE',
    'threshold': 'IMAGE_ZDEPTH',
    'brightness_contrast': 'LIGHT_SUN',
    'exposure': 'LIGHT',
    'color_balance': 'MOD_TINT',
    'black_and_white': 'SEQ_LUMA_WAVEFORM',
    'solid_color': 'SNAP_FACE',
    'gradient_fill': 'NODE_TEXTURE',
}


def get_icon(item):
    match item.layer_type:
        case 'GROUP':
            return 'FILE_FOLDER'
        case 'SMART':
            return 'OUTLINER_DATA_LATTICE'
        case 'TEXT':
            return 'OUTLINER_OB_FONT'
        case 'SHAPE':
            return 'OUTLINER_OB_CURVE'
        case 'ADJUSTMENT':
            return ADJUSTMENT_ICONS.get(item.adjustment_type, 'CURVE_DATA')
        case 'UNKNOWN':
            return 'FILE'
    return 'IMAGE_DATA'


# --- the selected layer -----------------------------------------------------------------------------------------

# Toolbars are packed pills: each group of buttons a joined row ("pill"), the pills of a toolbar PILL_GAP apart.
# A separator inside one joined row splits it into pills that keep their rounded ends; a plain row would put
# Blender's own gap between them (about 15 px at UI scale 1.25), and a separator under ~0.15 joins them again.
PILL_GAP = 0.35
ARROW_UNITS = 0.6           # a dropdown arrow, joined to its button
PAIR = 1 + ARROW_UNITS      # a button with its dropdown arrow


def _pills(row, widths):
    """Pills of the given widths in units. Fixed widths keep them from stretching in a wide sidebar: an icon-only
    button one unit wide never stretches, but the arrow's sub-row would."""
    bar = row.row(align=True)
    pills = []
    for i, units in enumerate(widths):
        if i:
            bar.separator(factor=PILL_GAP)
        pill = bar.row(align=True)
        pill.ui_units_x = units
        pills.append(pill)
    return pills


def _dropdown(pill, menu):
    """A narrow dropdown arrow, joined to the button before it so the two read as one."""
    sub = pill.row(align=True)
    sub.ui_units_x = ARROW_UNITS
    sub.menu(menu, text="", icon='DOWNARROW_HLT')


# The selected layer's name row, a little taller than the rows under it: the layer is what they belong to
NAME_ROW_SCALE = 1.15


def draw_layer_toolbar(layout, props, item):
    """The name, then clipping / mask / style / lock as packed pills; "stencil from layer" last, at Blender's own
    gap (painting, not the PSD), like the stencil button of the Layers toolbar."""
    row = layout.row()
    row.scale_y = NAME_ROW_SCALE
    row.prop(item, "name", text="", icon=get_icon(item))
    clip, mask, style, lock = _pills(row, (1, PAIR, 1, 1))
    clip.operator("bpsd.set_clipping_mask", text="", icon='TRACKING_FORWARDS', depress=item.is_clipping_mask)
    mask_on = props.active_is_mask and item.has_mask and not props.stencil_is_target
    mask.operator("bpsd.mask_button", text="", icon='MOD_MASK', depress=mask_on)
    _dropdown(mask, "BPSD_MT_layer_mask")
    style.menu("BPSD_MT_layer_style", text="", icon='SHADERFX')
    # Photoshop locks the transparency of pixel layers only
    lock.enabled = item.layer_type == 'LAYER'
    lock.prop(item, "lock_transparency", text="", icon='IMAGE_ALPHA', toggle=True)
    (stencil,) = _pills(row, (PAIR,))
    stencil.enabled = item.layer_type in {'LAYER', 'SMART', 'TEXT', 'SHAPE'} or (props.active_is_mask and item.has_mask)
    stencil.operator("bpsd.stencil_from_layer", text="", icon='SELECT_SET')
    _dropdown(stencil, "BPSD_MT_stencil_from_layer")


def _layer_notes(col, item):
    """What the sidebar can't change about the layer."""
    if item.layer_type in {'TEXT', 'SHAPE'}:
        what = "text" if item.layer_type == 'TEXT' else "shape"
        if item.stored_pixels:
            col.label(text=f"Read only: edit the {what} in Photoshop", icon='INFO')
        else:
            col.label(text="No pixels stored: drawn transparent", icon='ERROR')
    elif item.layer_type == 'SMART':
        col.label(text="Smart Object: read only", icon='INFO')


def draw_layer_header(layout, props, item, visualized):
    """The selected layer itself: name, toolbar, blend mode, opacity and fill, in a box its properties and style
    hang under."""
    box = layout.box()
    draw_layer_toolbar(box, props, item)
    col = box.column(align=True)
    row = col.row(align=True)
    # Adjustments the preview can compute use their real blend mode; the rest
    # get a stand-in colour with its own mode (Adjustment Visualization below)
    row.prop(item, "adj_vis_blend_mode" if visualized else "blend_mode", text="")
    row.prop(item, "opacity", text="Opacity", slider=True)
    if item.layer_type == "LAYER":
        op = row.operator("bpsd.load_layer", text="", icon='FILE_REFRESH')
        op.layer_path = item.path
        op.layer_id = item.layer_id
    if item.fill_opacity < 0.999:
        col.label(text=f"Fill: {round(item.fill_opacity * 100)}% (set in Photoshop)", icon='MOD_OPACITY')
    _layer_notes(col, item)


def draw_layer_panel(layout, props, item):
    # Fill layers are drawn too: no stand-in
    visualized = (item.layer_type == 'ADJUSTMENT' and not node_ops.is_live_adjustment(item)
                  and not node_ops.is_fill(item))
    draw_layer_header(layout, props, item, visualized)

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



# Whether an effect's settings start folded (Blender then keeps each sub-panel's state per kind)
EFFECT_SETTINGS_CLOSED = True

ADJUSTMENT_LABELS = {'gradient_map': "Gradient Map", 'levels': "Levels", 'posterize': "Posterize",
                     'hue_saturation': "Hue/Saturation", 'curves': "Curves", 'invert': "Invert",
                     'threshold': "Threshold", 'brightness_contrast': "Brightness/Contrast", 'exposure': "Exposure",
                     'color_balance': "Color Balance", 'black_and_white': "Black & White",
                     'solid_color': "Solid Color", 'gradient_fill': "Gradient Fill"}


def draw_block_adjustment(col, props, item):
    """The settings of Invert ... Gradient Fill (adjust_math's kinds), laid out like Photoshop's. False when the
    kind isn't one of them."""
    kind = item.adjustment_type
    if kind == 'invert':
        col.label(text="No settings", icon='INFO')
    elif kind == 'threshold':
        col.prop(item, "threshold_level", slider=True)
    elif kind == 'brightness_contrast':
        sub = col.column(align=True)
        sub.prop(item, "bc_brightness", slider=True)
        sub.prop(item, "bc_contrast", slider=True)
        col.prop(item, "bc_legacy")
    elif kind == 'exposure':
        sub = col.column(align=True)
        sub.prop(item, "exposure_exposure", slider=True)
        sub.prop(item, "exposure_offset", slider=True)
        sub.prop(item, "exposure_gamma", slider=True)
    elif kind == 'color_balance':
        col.row().prop(item, "cb_tone", expand=True)
        sub = col.column(align=True)
        sub.prop(item, "cb_cyan_red", slider=True)
        sub.prop(item, "cb_magenta_green", slider=True)
        sub.prop(item, "cb_yellow_blue", slider=True)
        col.prop(item, "cb_preserve_luminosity")
    elif kind == 'black_and_white':
        sub = col.column(align=True)
        for name in ("bw_reds", "bw_yellows", "bw_greens", "bw_cyans", "bw_blues", "bw_magentas"):
            sub.prop(item, name, slider=True)
        row = col.row()
        row.prop(item, "bw_tint")
        tint = row.row()
        tint.enabled = item.bw_tint
        tint.prop(item, "bw_tint_color", text="")
    elif kind == 'solid_color':
        col.prop(item, "fill_color", text="")
    elif kind == 'gradient_fill':
        draw_gradient_fill(col, props, item)
    else:
        return False
    return True


def draw_gradient_fill(col, props, item):
    gradient = item.get_gradient()
    if gradient is None:
        col.label(text="Gradient can only be edited in Photoshop", icon='INFO')
        return
    sub = col.column(align=True)
    sub.label(text="Color")
    gradient_ramp.draw(sub, props, item, gradient, 'COLOR')
    sub = col.column(align=True)
    sub.label(text="Opacity")
    gradient_ramp.draw(sub, props, item, gradient, 'OPACITY')
    row = col.row(align=True)
    row.prop(item, "gradient_fill_type", text="")
    row.prop(item, "gradient_method", text="")
    sub = col.column(align=True)
    sub.prop(item, "gradient_fill_angle")
    sub.prop(item, "gradient_fill_scale")
    row = col.row(align=True)
    row.prop(item, "gradient_fill_offset", index=0, text="Offset X")
    row.prop(item, "gradient_fill_offset", index=1, text="Y")
    row = col.row(align=True)
    row.scale_y = 0.8
    row.prop(item, "gradient_reversed", toggle=True)
    row.prop(item, "gradient_dithered", toggle=True)
    row.prop(item, "gradient_fill_align", text="Align", toggle=True)
    col.operator("bpsd.place_gradient", text="Place in Image Editor", icon='IPO_LINEAR')


def draw_hue_saturation(col, item):
    """A hue/saturation layer's settings, laid out like Photoshop's."""
    col.prop(item, "hs_colorize")
    sub = col.column(align=True)
    if item.hs_colorize:
        sub.prop(item, "hs_colorize_hue", slider=True)
        sub.prop(item, "hs_colorize_saturation", slider=True)
        sub.prop(item, "hs_colorize_lightness", slider=True)
        return
    col.prop(item, "hs_channel", text="")
    sub = col.column(align=True)
    sub.prop(item, "hs_hue", slider=True)
    sub.prop(item, "hs_saturation", slider=True)
    sub.prop(item, "hs_lightness", slider=True)
    if item.hs_channel != 'MASTER':
        sub = col.column(align=True)
        sub.label(text="Range (degrees)")
        sub.row(align=True).prop(item, "hs_range", text="")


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
    elif item.adjustment_type == 'hue_saturation' and item.adjustment_data:
        draw_hue_saturation(col, item)
    elif item.adjustment_type == 'curves' and item.adjustment_data:
        curves_widget.draw(col, props, item)
    elif item.adjustment_data and draw_block_adjustment(col, props, item):
        pass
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
    """The layer style: each effect with its own eye and, for the effects the preview draws, its settings in a
    sub-panel (effect_props), details in the name's tooltip."""
    effects = item.get_effects()
    if not effects:
        return                      # the toolbar's style menu adds the first effect
    header, body = layout.panel("BPSD_layer_style", default_closed=False)
    header.label(text="Layer Style", icon='SHADERFX')
    header.menu("BPSD_MT_layer_style", text="", icon='ADD')
    visible = effects.get("visible", True)
    header.operator("bpsd.toggle_effects_visible", text="", emboss=False, icon='HIDE_OFF' if visible else 'HIDE_ON')
    if body is None:
        return
    col = body.column(align=True)
    hidden = not effects.get("visible", True)
    drawn = fx_preview.drawn_effect_dicts(props, item)
    any_drawn = False
    editors = {(e.key, e.index): e for e in item.effect_editors}
    for entry, settings in _effect_rows(item):
        editor = editors.get((entry["key"], entry["index"]))
        sub_body = None
        if editor is not None and "settings" in entry:
            # Open or closed per kind, across layers
            row, sub_body = col.panel(f"BPSD_fx_{entry['kind']}_{entry['index']}",
                                      default_closed=EFFECT_SETTINGS_CLOSED)
        else:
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
        if entry["key"]:
            x = row.row(align=True)
            x.alignment = 'RIGHT'
            remove = x.operator("bpsd.remove_effect", text="", icon='X', emboss=False)
            remove.key, remove.index = entry["key"], entry["index"]
        if sub_body is not None:
            box = sub_body.box()
            box.active = entry["enabled"] and not hidden
            effect_props.draw(box, props, editor, entry)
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
    """The stack's toolbar as packed pills, then the stencil button at the right edge (kept apart: it is about
    painting, not the PSD)."""
    from . import paint_mask_ops
    row = layout.row()
    left = row.row()
    left.alignment = 'LEFT'         # the pills at their own widths
    order, add, group, copy, delete = _pills(left, (2, PAIR, PAIR, 2, 1))
    order.operator("bpsd.move_layer", text="", icon='TRIA_UP').direction = 'UP'
    order.operator("bpsd.move_layer", text="", icon='TRIA_DOWN').direction = 'DOWN'
    add.operator("bpsd.add_layer", text="", icon='ADD').kind = 'LAYER'
    _dropdown(add, "BPSD_MT_add_layer")
    group.operator("bpsd.group_layer", text="", icon='NEWFOLDER')
    _dropdown(group, "BPSD_MT_move_to_group")
    copy.operator("bpsd.duplicate_layer", text="", icon='DUPLICATE')
    copy.operator("bpsd.merge_down", text="", icon='AUTOMERGE_ON')
    delete.operator("bpsd.delete_layer", text="", icon='TRASH')
    right = row.row()
    right.alignment = 'RIGHT'
    (stencil,) = _pills(right, (PAIR,))
    stencil.operator("bpsd.stencil_button", text="", icon='SELECT_SET',
                     depress=paint_mask_ops.stencil_image() is not None)
    _dropdown(stencil, "BPSD_MT_new_stencil")


class BPSD_PT_main_panel(bpy.types.Panel):
    bl_label = "Blender PSD"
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

        layout.separator(type='LINE')
        draw_layers_header(layout, props)
        paint_mask_ops.draw_stencil_bar(layout, context, props)
        rows = layer_ops.visible_row_count(props)
        layout.template_list("BPSD_UL_layers", "", props, "layer_list", props, "list_index",
                             rows=max(min(rows, 24), 3), maxrows=max(rows, 3), sort_lock=True)

        if 0 <= props.active_layer_index < len(props.layer_list):
            layout.separator(type='LINE')
            draw_layer_panel(layout, props, props.layer_list[props.active_layer_index])

        layout.separator(type='LINE')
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
        from . import gpu_comp
        # GPU compositing is the default, so only the node-tree fallback gets a line
        if ng and not gpu_comp.is_gpu_tree(ng) and gpu_comp.enabled():
            reason = gpu_comp.unsupported(props)
            if reason:
                layout.label(text=f"Node tree: GPU compositing can't do {reason}", icon='INFO')
        if ng and not gpu_comp.is_gpu_tree(ng):
            limit = node_ops.texture_limit()
            used = node_ops.texture_use(ng)
            if limit is not None and used > limit:
                col = layout.column(align=True)
                col.alert = True
                col.label(text=f"Preview: {used} textures, GPU max {limit}", icon='ERROR')
                col.label(text="per material. It shows pink.", icon='BLANK1')
            else:
                shared = len(node_ops._plan_of(ng))
                if shared:
                    # Past the GPU's texture limit (node_ops ATLAS_KEY)
                    layout.label(text=f"{shared} layers in UDIM atlases", icon='UV')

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