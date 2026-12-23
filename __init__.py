
bl_info = {
    "name": "BlenderPSD",
    "author": "Heinn",
    "version": (1, 1, 0),
    "blender": (5, 0, 0),
    "location": "View3D > Sidebar",
    "description": "Example addon",
    "category": "3D View",
}


import os
import json
import math
import bpy
from bpy.app.handlers import persistent # type: ignore

# photoshopapi keeps channels blosc2-compressed, and blosc2 starts a pool of one thread per core for every
# channel it touches. Inside Blender that made reading and writing a PSD 2-15x slower than with one thread
# (detail_wood.psd: read 125 -> 8 ms, write 86 -> 14 ms). blosc2 reads this once, when photoshopapi loads,
# so it has to be set before the first import below.
os.environ.setdefault("BLOSC_NTHREADS", "1")

from . import psd_engine
from . import adjust_math
from . import fill_place
from . import layer_effects
from . import fx_preview
from . import ps_bridge
from . import ui_ops
from . import brush_ops
from . import brush_panels
from . import panels
from . import node_ops
from . import channel_ops
from . import bake_ops
from . import paint_mask_ops
from . import gradient_editor
from . import stack_undo
from . import atlas
from . import sync_prefs
from . import layer_ops
from . import gradient_ramp
from . import gpu_comp
from . import effect_props
from . import curves_widget
from . import merged_image
from . import psd_preview

# Dynamic EnumProperty callbacks must keep the strings they return alive:
# Blender holds raw pointers into them after the call, and once Python frees a
# freshly built name the dropdown shows garbage or crashes. Literal strings are
# safe (the code object owns them); names read from datablocks are not.
_psd_image_items = []
_uv_map_items = []

# Adjustment kinds Blender can edit and write back to the PSD
EDITABLE_ADJUSTMENTS = {'gradient_map', 'posterize', 'levels', 'hue_saturation', 'curves', 'threshold',
                        'brightness_contrast', 'exposure', 'color_balance', 'black_and_white', 'solid_color',
                        'gradient_fill'}
# The ones kept as raw tagged blocks, in adjust_math's settings format (Invert has no settings)
BLOCK_ADJUSTMENTS = {'invert', 'threshold', 'brightness_contrast', 'exposure', 'color_balance', 'black_and_white',
                     'solid_color', 'gradient_fill'}

COLOR_BALANCE_TONES = [
    ('SHADOWS', "Shadows", "Balance the shadows"),
    ('MIDTONES', "Midtones", "Balance the midtones"),
    ('HIGHLIGHTS', "Highlights", "Balance the highlights"),
]
_CB_KEYS = {'SHADOWS': "shadows", 'MIDTONES': "midtones", 'HIGHLIGHTS': "highlights"}

GRADIENT_FILL_TYPES = [
    ('linear', "Linear", "Shades from the start point to the end point in a straight line", 'IPO_LINEAR', 0),
    ('radial', "Radial", "Shades from the center outwards in a circle", 'MESH_CIRCLE', 1),
    ('angle', "Angle", "Shades counterclockwise around the center", 'DRIVER_ROTATIONAL_DIFFERENCE', 2),
    ('reflected', "Reflected", "A linear gradient mirrored on both sides of the center", 'MOD_MIRROR', 3),
    ('diamond', "Diamond", "Shades from the center outwards in a diamond", 'MESH_PLANE', 4),
]

# The Hue/Saturation values the sidebar edits: all hues, or one of Photoshop's six ranges
HUE_SAT_CHANNELS = [
    ('MASTER', "Master", "All hues"),
    ('REDS', "Reds", "The red hue range"),
    ('YELLOWS', "Yellows", "The yellow hue range"),
    ('GREENS', "Greens", "The green hue range"),
    ('CYANS', "Cyans", "The cyan hue range"),
    ('BLUES', "Blues", "The blue hue range"),
    ('MAGENTAS', "Magentas", "The magenta hue range"),
]
_HUE_SAT_RANGES = [c[0] for c in HUE_SAT_CHANNELS[1:]]

# The levels record the sidebar edits: one of the colour channels or the composite
LEVELS_CHANNELS = [
    ('RGB', "RGB", "The composite, applied after the colour channels"),
    ('RED', "Red", "The red channel"),
    ('GREEN', "Green", "The green channel"),
    ('BLUE', "Blue", "The blue channel"),
]
_LEVELS_FIELDS = {"input_black": 0, "input_white": 1, "output_black": 2, "output_white": 3, "gamma": 4}


class BPSD_LayerItem(bpy.types.PropertyGroup):
    def update_name(self, context):
        # Renamed in the sidebar (double-click in the layer list, or the name above the layer toolbar)
        if not context or not context.scene or context.scene.bpsd_props.is_applying_update:
            return
        layer_ops.request_rename(context, self.layer_id, self.path, self.name)

    name: bpy.props.StringProperty(name="Name", update=update_name) # type: ignore
    # Groups only: open in the layer list. Starts as Photoshop saved it, kept across reloads by layer ID
    is_expanded: bpy.props.BoolProperty(name="Expanded", description="Show the layers in the group",
                                        default=True) # type: ignore
    path: bpy.props.StringProperty() # type: ignore
    layer_type: bpy.props.StringProperty() # type: ignore
    indent: bpy.props.IntProperty(default=0) # type: ignore
    layer_id: bpy.props.IntProperty(default=0) # type: ignore
    has_mask: bpy.props.BoolProperty(default=False) # type: ignore
    # False when the mask is switched off in Photoshop: it still loads for painting, but does not mask
    mask_enabled: bpy.props.BoolProperty(default=True) # type: ignore
    # True for an untouched (all white) mask; the node preview skips its texture
    mask_blank: bpy.props.BoolProperty(default=False) # type: ignore
    is_clipping_mask: bpy.props.BoolProperty(default=False) # type: ignore
    is_visible: bpy.props.BoolProperty(default=False) # type: ignore
    # Visibility as the PSD has it: the eye only changes is_visible, saving writes it to the file
    psd_is_visible: bpy.props.BoolProperty(default=False) # type: ignore
    is_visibility_dirty: bpy.props.BoolProperty(default=False) # type: ignore
    hidden_by_parent: bpy.props.BoolProperty(default=False) # type: ignore
    clip_base_index: bpy.props.IntProperty(default=-1) # type: ignore
    is_property_dirty: bpy.props.BoolProperty(default=False) # type: ignore
    is_bpsd_dirty: bpy.props.BoolProperty(default=False) # type: ignore

    def update_adjustment_data(self, context):
        if not context or not context.scene: return
        if context.scene.bpsd_props.is_applying_update: return
        # Gradient maps, posterize and levels layers can be written back; they go out with the next Save / Save All
        if self.adjustment_type not in EDITABLE_ADJUSTMENTS:
            return
        self.is_adjustment_dirty = True
        self.is_property_dirty = True
        # Show it in the node preview right away
        props = context.scene.bpsd_props
        if self.adjustment_type == 'gradient_map':
            node_ops.update_gradient_map_preview(props, self.layer_id, self.get_gradient())
        elif self.adjustment_type == 'levels':
            node_ops.update_levels_preview(props, self.layer_id, self._adjustment_settings())
        elif self.adjustment_type in ('hue_saturation', 'curves') or self.adjustment_type in BLOCK_ADJUSTMENTS:
            node_ops.update_adjustment_preview(props, self.layer_id, self._adjustment_settings())
        else:
            node_ops.update_posterize_preview(props, self.layer_id, self.posterize_levels)

    # Adjustment layers: photoshopapi's type name ("hue_saturation", "curves", ...)
    # and, for the kinds it decodes, the settings as JSON (psd_engine._adjustment_info).
    # Gradient maps are editable through get_gradient() / set_gradient(), posterize through posterize_levels,
    # levels through the levels_* properties (the record of levels_channel), hue/saturation through the hs_*
    # properties and curves through curves_widget.
    adjustment_type: bpy.props.StringProperty() # type: ignore
    adjustment_data: bpy.props.StringProperty(update=update_adjustment_data) # type: ignore
    is_adjustment_dirty: bpy.props.BoolProperty(default=False) # type: ignore

    # Read only, from the PSD. Fill applies to the layer's own pixels but not its effects.
    fill_opacity: bpy.props.FloatProperty(default=1.0, min=0.0, max=1.0) # type: ignore
    # Text and shape layers: whether the PSD has the pixels Photoshop renders for them (drawn transparent without)
    stored_pixels: bpy.props.BoolProperty(default=True) # type: ignore
    # Photoshop's lock flags (psd_engine.LOCK_TRANSPARENCY, ...); lock_transparency edits bit 0, saved with the layer
    lock_flags: bpy.props.IntProperty(default=0) # type: ignore
    is_lock_dirty: bpy.props.BoolProperty(default=False) # type: ignore

    def _set_lock_transparency(self, value):
        flags = (self.lock_flags | psd_engine.LOCK_TRANSPARENCY) if value else (self.lock_flags & ~psd_engine.LOCK_TRANSPARENCY)
        if flags == self.lock_flags:
            return
        self.lock_flags = flags
        if bpy.context.scene and bpy.context.scene.bpsd_props.is_applying_update:
            return
        self.is_lock_dirty = True
        self.is_property_dirty = True
        layer_ops.sync_alpha_lock(bpy.context)

    lock_transparency: bpy.props.BoolProperty(
        name="Lock Transparency",
        description="Keep the layer's transparent areas as they are: painting changes only the color of its pixels",
        get=lambda self: bool(self.lock_flags & psd_engine.LOCK_TRANSPARENCY),
        set=lambda self, value: self._set_lock_transparency(value),
    ) # type: ignore
    # The layer style as JSON (layer_effects.decode), empty when no effect is switched on
    effects: bpy.props.StringProperty() # type: ignore
    # Effect settings changed in the sidebar and not saved yet: {"<key>|<index>": {descriptor key: value}}
    effect_edits: bpy.props.StringProperty() # type: ignore
    # One per effect the sidebar can edit, filled when the PSD is read
    effect_editors: bpy.props.CollectionProperty(type=effect_props.BPSD_EffectEdit) # type: ignore

    def get_effects(self):
        """The layer's effects as layer_effects.decode gives them, None when it has none."""
        try:
            return json.loads(self.effects) if self.effects else None
        except ValueError:
            return None

    def get_effect_edits(self):
        """The effect edits waiting to be saved (see effect_edits), None when there are none."""
        try:
            return json.loads(self.effect_edits) or None if self.effect_edits else None
        except ValueError:
            return None

    def edit_effect(self, key, index, field, value):
        """Set a named field of one of the layer's effects (layer_effects.edit): the preview shows it right away,
        the next save writes it to the PSD."""
        effects, patch = layer_effects.edit(self.get_effects(), key, index, field, value)
        edits = self.get_effect_edits() or {}
        edits.setdefault(f"{key}|{index}", {}).update(patch)
        self.effect_edits = json.dumps(edits, separators=(',', ':'))
        self.effects = json.dumps(effects, separators=(',', ':'))
        self.is_property_dirty = True
        fx_preview.settings_changed(bpy.context.scene)

    def _adjustment_settings(self):
        try:
            return json.loads(self.adjustment_data) if self.adjustment_data else None
        except ValueError:
            return None

    def _set_posterize_levels(self, value):
        settings = self._adjustment_settings()
        if self.adjustment_type != 'posterize' or settings is None or settings.get("levels") == value:
            return
        settings["levels"] = int(value)
        self.adjustment_data = json.dumps(settings, separators=(',', ':'))

    posterize_levels: bpy.props.IntProperty(
        name="Levels", description="Number of tonal levels per color channel",
        min=2, max=255,
        get=lambda self: int((self._adjustment_settings() or {}).get("levels", 4)),
        set=lambda self, value: self._set_posterize_levels(value),
    ) # type: ignore

    levels_channel: bpy.props.EnumProperty(
        name="Channel", description="Channel whose levels are shown", items=LEVELS_CHANNELS, default='RGB',
    ) # type: ignore

    def _levels_record(self):
        """(settings, record) of the levels channel shown, record as psd_engine.DEFAULT_LEVELS_RECORD."""
        settings = self._adjustment_settings() if self.adjustment_type == 'levels' else None
        if settings is None:
            return None, list(psd_engine.DEFAULT_LEVELS_RECORD)
        if self.levels_channel == 'RGB':
            return settings, list(settings.get("master", psd_engine.DEFAULT_LEVELS_RECORD))
        index = ('RED', 'GREEN', 'BLUE').index(self.levels_channel)
        channels = settings.get("channels", [])
        return settings, list(channels[index] if index < len(channels) else psd_engine.DEFAULT_LEVELS_RECORD)

    def _get_levels(self, field):
        value = self._levels_record()[1][_LEVELS_FIELDS[field]]
        return float(value) if field == "gamma" else int(value)

    def _set_levels(self, field, value):
        settings, record = self._levels_record()
        if settings is None:
            return
        i = _LEVELS_FIELDS[field]
        if field == "gamma":
            value = round(min(max(float(value), 0.1), 9.99), 2)
        else:
            value = int(value)
            # Photoshop keeps the input black point at least 2 below the white point
            if field == "input_black":
                value = min(value, record[1] - 2)
            elif field == "input_white":
                value = max(value, record[0] + 2)
        if record[i] == value:
            return
        record[i] = value
        if self.levels_channel == 'RGB':
            settings["master"] = record
        else:
            index = ('RED', 'GREEN', 'BLUE').index(self.levels_channel)
            channels = settings.setdefault("channels", [])
            while len(channels) <= index:
                channels.append(list(psd_engine.DEFAULT_LEVELS_RECORD))
            channels[index] = record
        self.adjustment_data = json.dumps(settings, separators=(',', ':'))

    levels_input_black: bpy.props.IntProperty(
        name="Input Black", description="Input level mapped to the output black point; darker values clip to it",
        min=0, max=253,
        get=lambda self: self._get_levels("input_black"), set=lambda self, v: self._set_levels("input_black", v),
    ) # type: ignore
    levels_input_white: bpy.props.IntProperty(
        name="Input White", description="Input level mapped to the output white point; lighter values clip to it",
        min=2, max=255,
        get=lambda self: self._get_levels("input_white"), set=lambda self, v: self._set_levels("input_white", v),
    ) # type: ignore
    levels_gamma: bpy.props.FloatProperty(
        name="Gamma", description="Midtones: above 1 brightens them, below 1 darkens them",
        min=0.1, max=9.99, soft_min=0.1, soft_max=3.0, step=1, precision=2,
        get=lambda self: self._get_levels("gamma"), set=lambda self, v: self._set_levels("gamma", v),
    ) # type: ignore
    levels_output_black: bpy.props.IntProperty(
        name="Output Black", description="Darkest output level", min=0, max=255,
        get=lambda self: self._get_levels("output_black"), set=lambda self, v: self._set_levels("output_black", v),
    ) # type: ignore
    levels_output_white: bpy.props.IntProperty(
        name="Output White", description="Lightest output level", min=0, max=255,
        get=lambda self: self._get_levels("output_white"), set=lambda self, v: self._set_levels("output_white", v),
    ) # type: ignore

    hs_channel: bpy.props.EnumProperty(
        name="Edit", description="The hues the sliders adjust", items=HUE_SAT_CHANNELS, default='MASTER',
    ) # type: ignore

    def _hue_sat(self):
        return self._adjustment_settings() if self.adjustment_type == 'hue_saturation' else None

    def _hs_record(self, settings):
        """(record, offset of hue/saturation/lightness in it) of the hues shown."""
        if self.hs_channel == 'MASTER':
            return settings["master"], 0
        return settings["ranges"][_HUE_SAT_RANGES.index(self.hs_channel)], 4

    def _get_hs(self, i):
        settings = self._hue_sat()
        if settings is None:
            return 0
        record, offset = self._hs_record(settings)
        return int(record[offset + i])

    def _set_hs(self, i, value):
        settings = self._hue_sat()
        if settings is None:
            return
        record, offset = self._hs_record(settings)
        if int(record[offset + i]) == int(value):
            return
        record[offset + i] = int(value)
        self.adjustment_data = json.dumps(settings, separators=(',', ':'))

    hs_hue: bpy.props.IntProperty(
        name="Hue", description="Shifts the hues around the color wheel, in degrees", min=-180, max=180,
        get=lambda self: self._get_hs(0), set=lambda self, v: self._set_hs(0, v),
    ) # type: ignore
    hs_saturation: bpy.props.IntProperty(
        name="Saturation", min=-100, max=100,
        get=lambda self: self._get_hs(1), set=lambda self, v: self._set_hs(1, v),
    ) # type: ignore
    hs_lightness: bpy.props.IntProperty(
        name="Lightness", min=-100, max=100,
        get=lambda self: self._get_hs(2), set=lambda self, v: self._set_hs(2, v),
    ) # type: ignore

    def _set_hue_sat(self, key, value):
        settings = self._hue_sat()
        if settings is None or settings.get(key) == value:
            return
        settings[key] = value
        self.adjustment_data = json.dumps(settings, separators=(',', ':'))

    hs_colorize: bpy.props.BoolProperty(
        name="Colorize", description="Tint the image with one hue instead of adjusting its hues",
        get=lambda self: bool((self._hue_sat() or {}).get("colorize", False)),
        set=lambda self, v: self._set_hue_sat("colorize", bool(v)),
    ) # type: ignore

    def _get_colorization(self, i):
        values = (self._hue_sat() or {}).get("colorization", [0, 25, 0])
        # The hue is stored from -180 to 180, Photoshop shows it from 0 to 360
        return int(values[0]) % 360 if i == 0 else int(values[i])

    def _set_colorization(self, i, value):
        settings = self._hue_sat()
        if settings is None:
            return
        values = list(settings.get("colorization", [0, 25, 0]))
        values[i] = (int(value) if int(value) <= 180 else int(value) - 360) if i == 0 else int(value)
        self._set_hue_sat("colorization", values)

    hs_colorize_hue: bpy.props.IntProperty(
        name="Hue", description="The hue to tint with, in degrees", min=0, max=360,
        get=lambda self: self._get_colorization(0), set=lambda self, v: self._set_colorization(0, v),
    ) # type: ignore
    hs_colorize_saturation: bpy.props.IntProperty(
        name="Saturation", min=0, max=100,
        get=lambda self: self._get_colorization(1), set=lambda self, v: self._set_colorization(1, v),
    ) # type: ignore
    hs_colorize_lightness: bpy.props.IntProperty(
        name="Lightness", min=-100, max=100,
        get=lambda self: self._get_colorization(2), set=lambda self, v: self._set_colorization(2, v),
    ) # type: ignore

    def _get_hs_range(self):
        settings = self._hue_sat()
        if settings is None or self.hs_channel == 'MASTER':
            return [0, 0, 0, 0]
        return [int(h) for h in self._hs_record(settings)[0][:4]]

    def _set_hs_range(self, value):
        settings = self._hue_sat()
        if settings is None or self.hs_channel == 'MASTER':
            return
        record = self._hs_record(settings)[0]
        hues = [int(h) % 360 for h in value]
        if record[:4] == hues:
            return
        record[:4] = hues
        self.adjustment_data = json.dumps(settings, separators=(',', ':'))

    hs_range: bpy.props.IntVectorProperty(
        name="Range", size=4, min=0, max=359,
        description="The hues the range adjusts, in degrees: fully from the second to the third, fading in from the "
                    "first and out towards the fourth",
        get=lambda self: self._get_hs_range(), set=lambda self, v: self._set_hs_range(v),
    ) # type: ignore

    def get_gradient(self):
        """Gradient map or gradient fill settings as a dict (psd_engine._gradient_map_settings format: method,
        reversed, dithered, smoothness, stops as [location, midpoint, r, g, b]; fills add adjust_math's keys); None
        for other layers and for noise gradients."""
        if self.adjustment_type not in ('gradient_map', 'gradient_fill') or not self.adjustment_data:
            return None
        try:
            return json.loads(self.adjustment_data)
        except ValueError:
            return None

    def set_gradient(self, gradient):
        """Replace the gradient map settings, marking them for the next save."""
        self.adjustment_data = json.dumps(gradient, separators=(',', ':'))

    def _set_gradient_key(self, key, value):
        gradient = self.get_gradient()
        if gradient is None or gradient.get(key) == value:
            return
        gradient[key] = value
        self.set_gradient(gradient)

    def _gradient_method_index(self):
        method = (self.get_gradient() or {}).get("method", "classic")
        return psd_engine.GRADIENT_METHODS.index(method) if method in psd_engine.GRADIENT_METHODS else 0

    # Panel controls, stored in adjustment_data rather than separately
    gradient_method: bpy.props.EnumProperty(
        name="Method",
        description="Interpolation between the gradient's color stops",
        items=[
            ('classic', "Classic", "Photoshop's original interpolation, with midpoints and smoothness"),
            ('perceptual', "Perceptual", "Interpolate in a perceptual color space"),
            ('linear', "Linear", "Interpolate in linear light"),
            ('smooth', "Smooth", "Smooth interpolation between the stops"),
        ],
        get=lambda self: self._gradient_method_index(),
        set=lambda self, value: self._set_gradient_key("method", psd_engine.GRADIENT_METHODS[value]),
    ) # type: ignore
    gradient_reversed: bpy.props.BoolProperty(
        name="Reverse", description="Reverse the gradient",
        get=lambda self: bool((self.get_gradient() or {}).get("reversed", False)),
        set=lambda self, value: self._set_gradient_key("reversed", bool(value)),
    ) # type: ignore
    gradient_dithered: bpy.props.BoolProperty(
        name="Dither", description="Add noise to reduce banding",
        get=lambda self: bool((self.get_gradient() or {}).get("dithered", False)),
        set=lambda self, value: self._set_gradient_key("dithered", bool(value)),
    ) # type: ignore

    # --- Invert ... Gradient Fill: adjust_math's settings in adjustment_data ---
    def _block(self, kind):
        return self._adjustment_settings() if self.adjustment_type == kind else None

    def _get_block(self, kind, key, default, index=None):
        settings = self._block(kind)
        value = settings.get(key, default) if settings is not None else default
        if index is not None:
            value = value[index] if isinstance(value, (list, tuple)) and index < len(value) else default[index]
        return value

    def _set_block(self, kind, key, value, index=None):
        settings = self._block(kind)
        if settings is None:
            return
        if index is not None:
            values = list(settings.get(key) or adjust_math.DEFAULTS[kind][key])
            if values[index] == value:
                return
            values[index] = value
            value = values
        elif settings.get(key) == value:
            return
        settings[key] = value
        self.adjustment_data = json.dumps(settings, separators=(',', ':'))

    threshold_level: bpy.props.IntProperty(
        name="Threshold Level", description="Pixels at least this light turn white, darker ones black",
        min=1, max=255,
        get=lambda self: int(self._get_block('threshold', "level", 128)),
        set=lambda self, v: self._set_block('threshold', "level", int(v)),
    ) # type: ignore

    def _set_bc(self, key, value):
        settings = self._block('brightness_contrast')
        if settings is None:
            return
        if settings.get("legacy"):
            value = min(max(int(value), -100), 100)
        elif key == "contrast":
            value = min(max(int(value), -50), 100)
        self._set_block('brightness_contrast', key, int(value))

    bc_brightness: bpy.props.IntProperty(
        name="Brightness", min=-150, max=150,
        get=lambda self: int(self._get_block('brightness_contrast', "brightness", 0)),
        set=lambda self, v: self._set_bc("brightness", v),
    ) # type: ignore
    bc_contrast: bpy.props.IntProperty(
        name="Contrast", min=-100, max=100,
        get=lambda self: int(self._get_block('brightness_contrast', "contrast", 0)),
        set=lambda self, v: self._set_bc("contrast", v),
    ) # type: ignore

    def _set_bc_legacy(self, value):
        settings = self._block('brightness_contrast')
        if settings is None or bool(settings.get("legacy")) == bool(value):
            return
        settings["legacy"] = bool(value)
        limit = (-100, 100) if value else (-150, 150)
        settings["brightness"] = min(max(int(settings.get("brightness", 0)), limit[0]), limit[1])
        settings["contrast"] = min(max(int(settings.get("contrast", 0)), -100 if value else -50), 100)
        self.adjustment_data = json.dumps(settings, separators=(',', ':'))

    bc_legacy: bpy.props.BoolProperty(
        name="Use Legacy", description="Photoshop's old linear brightness and contrast, which clip",
        get=lambda self: bool(self._get_block('brightness_contrast', "legacy", False)),
        set=lambda self, v: self._set_bc_legacy(v),
    ) # type: ignore

    exposure_exposure: bpy.props.FloatProperty(
        name="Exposure", description="Brightens the highlights most, in stops", min=-20.0, max=20.0,
        soft_min=-5.0, soft_max=5.0, step=10, precision=2,
        get=lambda self: float(self._get_block('exposure', "exposure", 0.0)),
        set=lambda self, v: self._set_block('exposure', "exposure", round(float(v), 4)),
    ) # type: ignore
    exposure_offset: bpy.props.FloatProperty(
        name="Offset", description="Darkens or lightens the shadows and midtones, leaving the highlights",
        min=-0.5, max=0.5, step=0.1, precision=4,
        get=lambda self: float(self._get_block('exposure', "offset", 0.0)),
        set=lambda self, v: self._set_block('exposure', "offset", round(float(v), 4)),
    ) # type: ignore
    exposure_gamma: bpy.props.FloatProperty(
        name="Gamma Correction", description="Gamma applied after exposure and offset", min=0.01, max=9.99,
        soft_max=3.0, step=1, precision=2,
        get=lambda self: float(self._get_block('exposure', "gamma", 1.0)),
        set=lambda self, v: self._set_block('exposure', "gamma", round(float(v), 4)),
    ) # type: ignore

    cb_tone: bpy.props.EnumProperty(
        name="Tone", description="The tones the sliders balance", items=COLOR_BALANCE_TONES, default='MIDTONES',
    ) # type: ignore
    cb_cyan_red: bpy.props.IntProperty(
        name="Cyan / Red", min=-100, max=100,
        get=lambda self: int(self._get_block('color_balance', _CB_KEYS[self.cb_tone], [0, 0, 0], 0)),
        set=lambda self, v: self._set_block('color_balance', _CB_KEYS[self.cb_tone], int(v), 0),
    ) # type: ignore
    cb_magenta_green: bpy.props.IntProperty(
        name="Magenta / Green", min=-100, max=100,
        get=lambda self: int(self._get_block('color_balance', _CB_KEYS[self.cb_tone], [0, 0, 0], 1)),
        set=lambda self, v: self._set_block('color_balance', _CB_KEYS[self.cb_tone], int(v), 1),
    ) # type: ignore
    cb_yellow_blue: bpy.props.IntProperty(
        name="Yellow / Blue", min=-100, max=100,
        get=lambda self: int(self._get_block('color_balance', _CB_KEYS[self.cb_tone], [0, 0, 0], 2)),
        set=lambda self, v: self._set_block('color_balance', _CB_KEYS[self.cb_tone], int(v), 2),
    ) # type: ignore
    cb_preserve_luminosity: bpy.props.BoolProperty(
        name="Preserve Luminosity", description="Keep the brightness of the image while changing its colors",
        get=lambda self: bool(self._get_block('color_balance', "preserve_luminosity", True)),
        set=lambda self, v: self._set_block('color_balance', "preserve_luminosity", bool(v)),
    ) # type: ignore

    def _bw(index, name, description):
        return bpy.props.IntProperty(
            name=name, description=description, min=-200, max=300, subtype='PERCENTAGE',
            get=lambda self: int(self._get_block('black_and_white', "weights", adjust_math.DEFAULTS['black_and_white']["weights"], index)),
            set=lambda self, v: self._set_block('black_and_white', "weights", int(v), index),
        )

    bw_reds: _bw(0, "Reds", "How light reds turn") # type: ignore
    bw_yellows: _bw(1, "Yellows", "How light yellows turn") # type: ignore
    bw_greens: _bw(2, "Greens", "How light greens turn") # type: ignore
    bw_cyans: _bw(3, "Cyans", "How light cyans turn") # type: ignore
    bw_blues: _bw(4, "Blues", "How light blues turn") # type: ignore
    bw_magentas: _bw(5, "Magentas", "How light magentas turn") # type: ignore
    del _bw
    bw_tint: bpy.props.BoolProperty(
        name="Tint", description="Color the grays with the tint color",
        get=lambda self: bool(self._get_block('black_and_white', "tint", False)),
        set=lambda self, v: self._set_block('black_and_white', "tint", bool(v)),
    ) # type: ignore
    bw_tint_color: bpy.props.FloatVectorProperty(
        name="Tint Color", subtype='COLOR_GAMMA', size=3, min=0.0, max=1.0,
        get=lambda self: [float(c) for c in self._get_block('black_and_white', "tint_color", adjust_math.DEFAULTS['black_and_white']["tint_color"])],
        set=lambda self, v: self._set_block('black_and_white', "tint_color", [round(float(c), 5) for c in v]),
    ) # type: ignore

    fill_color: bpy.props.FloatVectorProperty(
        name="Color", subtype='COLOR_GAMMA', size=3, min=0.0, max=1.0,
        get=lambda self: [float(c) for c in self._get_block('solid_color', "color", [0.0, 0.0, 0.0])],
        set=lambda self, v: self._set_block('solid_color', "color", [round(float(c), 5) for c in v]),
    ) # type: ignore

    gradient_fill_type: bpy.props.EnumProperty(
        name="Style", description="The gradient's shape", items=GRADIENT_FILL_TYPES,
        get=lambda self: adjust_math.FILL_TYPES.index(self._get_block('gradient_fill', "type", 'linear'))
        if self._get_block('gradient_fill', "type", 'linear') in adjust_math.FILL_TYPES else 0,
        set=lambda self, v: self._set_block('gradient_fill', "type", adjust_math.FILL_TYPES[v]),
    ) # type: ignore
    gradient_fill_angle: bpy.props.FloatProperty(
        name="Angle", description="The gradient's direction, counterclockwise from the right",
        subtype='ANGLE', min=-math.pi, max=math.pi, step=100, precision=1,
        get=lambda self: math.radians(float(self._get_block('gradient_fill', "angle", 90.0))),
        set=lambda self, v: self._set_block('gradient_fill', "angle",
                                            round((math.degrees(v) + 180.0) % 360.0 - 180.0, 2)),
    ) # type: ignore
    gradient_fill_scale: bpy.props.FloatProperty(
        name="Scale", description="The gradient's length (Photoshop's dialog goes from 10 to 150 %, but it keeps "
                                  "and draws any scale)",
        subtype='PERCENTAGE', min=1.0, max=1000.0, soft_min=10.0, soft_max=150.0, precision=0,
        get=lambda self: float(self._get_block('gradient_fill', "scale", 100.0)),
        set=lambda self, v: self._set_block('gradient_fill', "scale", round(float(v), 2)),
    ) # type: ignore
    gradient_fill_offset: bpy.props.FloatVectorProperty(
        name="Offset", description="Where the gradient's center sits, from the center of the layer or canvas",
        size=2, subtype='XYZ', soft_min=-100.0, soft_max=100.0, precision=1, step=100,
        get=lambda self: [float(c) for c in self._get_block('gradient_fill', "offset", [0.0, 0.0])],
        set=lambda self, v: self._set_block('gradient_fill', "offset", [round(float(c), 3) for c in v]),
    ) # type: ignore
    gradient_fill_align: bpy.props.BoolProperty(
        name="Align with Layer", description="Lay the gradient out in the layer's bounds instead of the canvas",
        get=lambda self: bool(self._get_block('gradient_fill', "align", True)),
        set=lambda self, v: self._set_block('gradient_fill', "align", bool(v)),
    ) # type: ignore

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
    
    def get_adj_blend_mode_items(self, context):
        return node_ops.LAYER_BLEND_ITEMS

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
        if self.layer_type == 'GROUP':
            return node_ops.GROUP_BLEND_ITEMS
        return node_ops.LAYER_BLEND_ITEMS

    blend_mode: bpy.props.EnumProperty(
        name="Blend Mode",
        items=get_blend_mode_items,
        default=0,
        update=update_blend_mode
    ) # type: ignore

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
        description="UV map for this layer. Empty uses the group's UV input",
        items=get_uv_map_items,
        update=update_uv_override
    ) # type: ignore

class BPSD_SceneProperties(bpy.types.PropertyGroup):
    active_psd_path: bpy.props.StringProperty(name="PSD Path", subtype='FILE_PATH') # type: ignore
    layer_list: bpy.props.CollectionProperty(type=BPSD_LayerItem) # type: ignore
    # Bezier curves behind gradient maps, per PSD and layer ID (gradient_editor.py)
    gradient_curves: bpy.props.CollectionProperty(type=gradient_editor.BPSD_GradientCurve) # type: ignore
    active_layer_index: bpy.props.IntProperty(default=-1) # type: ignore
    # The layer list's (UIList) index: reads the selection, clicking a row selects that layer
    list_index: bpy.props.IntProperty(
        get=lambda self: self.active_layer_index,
        set=lambda self, value: layer_ops.select_from_list(self, value),
    ) # type: ignore
    # The stencil mask (stencil_ops) is what painting draws on, instead of the selected layer
    stencil_is_target: bpy.props.BoolProperty(default=False) # type: ignore
    # Texture paint mode (Material / Single Image) from before the stencil became the paint target
    stencil_paint_mode: bpy.props.StringProperty() # type: ignore
    # Which state of the PSD the layer list shows, for Ctrl+Z of layer stack edits (stack_undo)
    psd_revision: bpy.props.IntProperty(default=0, options={'HIDDEN'}) # type: ignore
    # Brush colours from before a mask or the stencil became the paint target (stencil_ops.target_changed)
    saved_colors_valid: bpy.props.BoolProperty(default=False) # type: ignore
    saved_color: bpy.props.FloatVectorProperty(size=3, subtype='COLOR_GAMMA') # type: ignore
    saved_secondary_color: bpy.props.FloatVectorProperty(size=3, subtype='COLOR_GAMMA') # type: ignore
    # Visibility before an Alt-click on an eye showed one layer alone: JSON {"layer_id": id, "visible": {id: bool}}
    solo_state: bpy.props.StringProperty() # type: ignore
    active_layer_path: bpy.props.StringProperty() # type: ignore
    active_is_mask: bpy.props.BoolProperty() # type: ignore
    psd_width: bpy.props.IntProperty() # type: ignore
    psd_height: bpy.props.IntProperty() # type: ignore
    auto_load_on_select: bpy.props.BoolProperty(
        name="Auto-Load",
        description="Load the layer's image when the layer is selected",
        default=True
    ) # type: ignore
    show_layer_tools: bpy.props.BoolProperty(
        name="Layer Tools",
        description="UV override, clipping, channel editing and bake tools for the selected layer",
        default=False
    ) # type: ignore
    auto_purge: bpy.props.BoolProperty(
        name="Auto-Purge",
        description="Remove images of layers that are no longer in the PSD when syncing",
        default=True
    ) # type: ignore
    def update_sync_enabled(self, context):
        ui_ops.sync_switched(context, self)

    sync_enabled: bpy.props.BoolProperty(
        name="Sync",
        description="Sync with Photoshop: reload layers when the PSD changes on disk and update Photoshop after "
                    "saving (what syncing does is set in the add-on preferences). Off, the PSD is only edited from "
                    "Blender",
        default=True,
        update=update_sync_enabled,
    ) # type: ignore
    # Set when the PSD was written while Photoshop wasn't told, so it is refreshed when sync comes back on
    ps_stale: bpy.props.BoolProperty(default=False, options={'SKIP_SAVE'}) # type: ignore

    ps_sync_status: bpy.props.StringProperty(
        name="Sync Status",
        default="",
        options={'SKIP_SAVE'}
    ) # type: ignore

    use_closest_interpolation: bpy.props.BoolProperty(
        name="Nearest Neighbor",
        description="Toggle nearest neighbor filtering for the layer textures",
        default=False,
        update=node_ops.update_interpolation_callback
    ) # type: ignore

    last_known_mtime_str: bpy.props.StringProperty(default="0.0") # type: ignore
    structure_signature: bpy.props.StringProperty() # type: ignore
    # The document's global light (Layer Style > Global Light), used by effects with "Use Global Light"
    global_light_angle: bpy.props.FloatProperty(default=layer_effects.DEFAULT_GLOBAL_ANGLE) # type: ignore
    global_light_altitude: bpy.props.FloatProperty(default=layer_effects.DEFAULT_GLOBAL_ALTITUDE) # type: ignore
    bevel_live: bpy.props.BoolProperty(
        name="Live While Painting",
        description="Update layer effect previews (bevels, drop shadows) during a stroke, not only when it ends. "
                    "On large canvases this costs some brush responsiveness (it takes at most a quarter of the time)",
        default=True
    ) # type: ignore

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
        description="Show only favourite brushes",
        default=False
    ) # type: ignore

    def get_psd_images(self, context):
        global _psd_image_items

        items = []

        for img in bpy.data.images:
            if img.filepath.lower().endswith('.psd'):
                items.append((img.name, img.name, img.filepath))

        if not items:
            items.append(('NONE', "No Loaded PSDs", "Open a PSD as an image first (Image > Open)"))

        _psd_image_items = items
        return items

    active_psd_image: bpy.props.EnumProperty(
        name="Source PSD",
        description="PSD to sync, from the images loaded in Blender",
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
        description="Show the Quick Brushes panel in the 3D View",
        default=True
    ) # type: ignore

    # What the sidebar's Sync switch turns on (sync_prefs)
    sync_from_ps: bpy.props.BoolProperty(
        name="Sync from Photoshop",
        description="Reload layers when the PSD file changes on disk",
        default=True
    ) # type: ignore
    sync_to_ps: bpy.props.BoolProperty(
        name="Sync to Photoshop",
        description="Update the document in Photoshop after saving",
        default=True
    ) # type: ignore
    push_directly: bpy.props.BoolProperty(
        name="Push Directly",
        description="Push changed layers directly into the document open in Photoshop instead of rewriting the "
                    "PSD file. Rewrites the file when the document isn't open",
        default=True
    ) # type: ignore
    open_in_ps_on_connect: bpy.props.BoolProperty(
        name="Open in Photoshop",
        description="Open the file in Photoshop when connecting, if Photoshop is running",
        default=True
    ) # type: ignore
    save_on_image_save: bpy.props.BoolProperty(
        name="On Image Save",
        description="Save changes to the PSD when a layer image is saved (Alt+S)",
        default=True
    ) # type: ignore
    save_on_blend_save: bpy.props.BoolProperty(
        name="On Blend Save",
        description="Save changes to the PSD when the .blend file is saved (Ctrl+S)",
        default=True
    ) # type: ignore
    gpu_composite: bpy.props.BoolProperty(
        name="GPU Compositing",
        description="Composite the layer stack on the GPU into one image instead of building it as a shader node "
                    "tree: layer edits, visibility, opacity, blend modes and adjustments never recompile the "
                    "material, and there is no texture limit. Files with per-layer UV maps keep the node tree",
        default=True,
        update=sync_prefs.gpu_composite_changed
    ) # type: ignore

    def draw(self, context):
        layout = self.layout

        sync_prefs.draw_preferences(layout, self)
        layout.prop(self, "show_quick_brushes")
        layout.prop(self, "frequent_brushes")


class BPSD_OT_connect_psd(bpy.types.Operator):
    bl_idname = "bpsd.connect_psd"
    bl_label = "Connect"
    bl_description = "Read the selected PSD's layers and keep them in sync"

    # False after an edit that only moved layers around: their images keep their pixels
    reload_pixels: bpy.props.BoolProperty(default=True, options={'SKIP_SAVE', 'HIDDEN'}) # type: ignore

    def invoke(self, context, event):
        """Only the sidebar button reaches here.

        auto_sync_check re-runs this operator with EXEC_DEFAULT on every
        incoming change, which bypasses invoke - so Photoshop is nudged when the
        user actually clicks Sync, and never on a background re-parse.
        """
        result = self.execute(context)

        props = context.scene.bpsd_props
        if 'FINISHED' in result and sync_prefs.open_on_connect(props) and props.active_psd_path:
            ui_ops.open_in_photoshop(props.active_psd_path)

        return result

    def execute(self, context):
        try:
            return self._connect(context)
        finally:
            psd_engine.release_open()

    def _connect(self, context):
        props = context.scene.bpsd_props

        if props.active_psd_image != 'NONE':
            img = bpy.data.images.get(props.active_psd_image)
            if img:
                abs_path = bpy.path.abspath(img.filepath)
                props.active_psd_path = os.path.normpath(abs_path)

        path = props.active_psd_path
        previous_signature = props.structure_signature

        # keep_open: the pixel reads below (reload_all, Make Nodes) use this read instead of reading the file again
        tree_data,w,h = psd_engine.read_file(path, keep_open=True)
        if not tree_data:
            self.report({'ERROR'}, "Could not read PSD.")
            return {'CANCELLED'}

        for layer in tree_data:
            if layer['layer_type'] == "UNKNOWN":
                self.report({'WARNING'}, f"A layer could not be read, this might cause data loss upon save!")

        props.psd_width = w
        props.psd_height = h
        props.global_light_angle, props.global_light_altitude = layer_effects.read_global_light(path)
        props.ps_disk_conflict = False

        # Collapsed groups stay collapsed; groups seen for the first time open as Photoshop has them
        saved_expanded = {item.layer_id: item.is_expanded for item in props.layer_list
                          if item.layer_id > 0 and item.layer_type == 'GROUP'}
        self._saved_expanded = saved_expanded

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
                part = f"{item.layer_id}:{item.layer_type}:{item.indent}:{item.is_clipping_mask}:{item.has_mask}:{item.mask_enabled}:{item.mask_blank}:{item.clip_base_index}"

                if item.layer_type == 'GROUP':
                    part += f":{item.blend_mode}"
                elif item.layer_type == 'ADJUSTMENT':
                    # The settings shape the generated nodes, so a change in Photoshop rebuilds them
                    part += f":{item.adjustment_type}:{item.adjustment_data}"

                if item.effects:
                    # Only layers with effects add to it, so trees without any keep their signature
                    part += f":fx:{item.effects}"
                if not item.stored_pixels:
                    part += ":nopixels"

                sig_parts.append(part)
            if any(item.effects for item in props.layer_list):
                sig_parts.append(f"light:{props.global_light_angle:g}:{props.global_light_altitude:g}")
            props.structure_signature = "|".join(sig_parts)

            gradient_editor.store_psd_curves(props, path, tree_data)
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

        bpy.ops.bpsd.reload_all('EXEC_DEFAULT', read_pixels=self.reload_pixels)

        if os.path.exists(props.active_psd_path):
            props.last_known_mtime_str = str(os.path.getmtime(props.active_psd_path))
            stack_undo.read(props.active_psd_path, previous_signature != props.structure_signature)

        if props.active_psd_image != 'NONE':
            main_img = bpy.data.images.get(props.active_psd_image)
            if main_img:
                main_img.reload()

        target_group_name = ui_ops.get_psd_group_name(props.active_psd_path)
        ng = bpy.data.node_groups.get(target_group_name)
        if ng:
            stored_sig = ng.get("bpsd_structure_signature", "")
            stale = ng.get("bpsd_graph_version") != node_ops.GRAPH_VERSION

            if stale or stored_sig != props.structure_signature:
                print("BPSD: Structure changed, regenerating nodes...")
                bpy.ops.bpsd.create_psd_nodes('EXEC_DEFAULT', wire_material=False,
                                              only_missing=not self.reload_pixels)
            else:
                if gpu_comp.is_gpu_tree(ng):
                    # Layer images a .blend was saved without (nothing to do when they're all here)
                    bpy.ops.bpsd.load_all_layers('EXEC_DEFAULT', only_missing=True)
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
            item.mask_enabled = not node.get('mask_disabled', False)
            item.mask_blank = node.get('mask_blank', False)
            item.indent = indent
            item.is_clipping_mask = node['is_clipping_mask']
            item.is_visible = node['is_visible']
            item.psd_is_visible = item.is_visible
            if item.layer_type == 'GROUP':
                item.is_expanded = getattr(self, "_saved_expanded", {}).get(item.layer_id, not node.get('is_collapsed', False))
            item.hidden_by_parent = node.get('hidden_by_parent', False)
            try:
                item.blend_mode = node.get('blend_mode', 'NORMAL').upper()
            except TypeError:
                # A mode the enum does not know must not abort the whole sync
                print(f"BPSD: Unknown blend mode {node.get('blend_mode')} on {item.name}, using Normal")
                item.blend_mode = 'NORMAL'
            item.opacity = node.get('opacity', 1.0)
            item.fill_opacity = node.get('fill_opacity', 1.0)
            item.stored_pixels = node.get('stored_pixels', True)
            item.lock_flags = node.get('lock_flags', 0)
            effects = node.get('effects')
            item.effects = json.dumps(effects, separators=(',', ':')) if effects else ''
            for entry in (effects or {}).get("listing") or []:
                if "settings" in entry:
                    editor = item.effect_editors.add()
                    editor.key, editor.index, editor.kind = entry["key"], entry["index"], entry["kind"]
            item.adjustment_type = node.get('adjustment_type', '')
            adjustment_data = node.get('adjustment_data')
            item.adjustment_data = json.dumps(adjustment_data, separators=(',', ':')) if adjustment_data else ''

            if node['children']:
                self.flatten_tree(node['children'], collection, indent + 1)


class BPSD_OT_stop_sync(bpy.types.Operator):
    bl_idname = "bpsd.stop_sync"
    bl_label = "Close"
    bl_description = "Stop working on this PSD in Blender. The file and Photoshop are left as they are"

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
    bl_description = "Switch the output between Blender's layer composite and the flattened PSD image"

    def execute(self, context):
        props = context.scene.bpsd_props
        target_group_name = ui_ops.get_psd_group_name(props.active_psd_path)
        ng = bpy.data.node_groups.get(target_group_name)
        if ng:
            for node in ng.nodes:
                if node.get("bpsd_output_toggle"):
                    current = node.inputs['Factor'].default_value
                    node.inputs['Factor'].default_value = 0.0 if current > 0.5 else 1.0
                    on = node.inputs['Factor'].default_value > 0.5
                    node_ops.sync_psd_preview(ng, props, on)
                    self.report({'INFO'}, f"Output: {'PSD Preview' if on else 'Composited'}")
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

    # A brush picked while a layer with Lock Transparency is selected
    try:
        layer_ops.sync_alpha_lock(context)
    except Exception as e:
        print(f"BPSD: Lock Transparency: {e}")

    props = context.scene.bpsd_props
    path = props.active_psd_path

    if not sync_prefs.sync_from_ps(props) or not path or not os.path.exists(path):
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
                has_unsaved = any(item.is_bpsd_dirty or item.is_property_dirty or item.is_visibility_dirty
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

    # Only check if we are actually connected, and syncing
    if props.active_psd_image == 'NONE' or not props.sync_enabled:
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
    effect_props.BPSD_EffectEdit,
    BPSDPreferences,
    BPSD_LayerItem,
    gradient_editor.BPSD_GradientCurve,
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
    ui_ops.BPSD_OT_add_posterize,
    ui_ops.BPSD_OT_add_levels,
    ui_ops.BPSD_OT_add_curves,
    ui_ops.BPSD_OT_add_hue_saturation,
    ui_ops.BPSD_OT_add_block_adjustment,
    fill_place.BPSD_OT_place_gradient,
    gradient_editor.BPSD_OT_open_gradient_editor,
    gradient_editor.BPSD_OT_gradient_editor,
    ui_ops.BPSD_OT_clean_orphans,
    ui_ops.BPSD_OT_reload_all,
    ui_ops.BPSD_OT_load_all_layers,
    ui_ops.BPSD_OT_debug_rw_test,
    ui_ops.BPSD_OT_set_clipping_mask,
    *layer_ops.classes,
    *paint_mask_ops.classes,
    panels.BPSD_OT_effect_info,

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
    bake_ops.BPSD_OT_bake_ao,
    bake_ops.BPSD_OT_bake_lighting,
    bake_ops.BPSD_OT_bake_curvature,
)

@persistent
def bpsd_load_post_handler(dummy):
    layer_ops.release_alpha_lock(restore=False)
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
    stack_undo.reset()
    psd_preview.reset()
    ui_ops.subscribe_mode_change()
    # The atlases' tile files (temp folder) may be gone or hold another file's layers
    atlas.forget_disk()
    atlas.sync_all()

# Selecting a layer isn't an undo step (it would sit between every stroke), so an undo that restores the scene
# from an older step used to bring back that step's selected layer and paint target. Undo / redo keep the
# selection instead: it's taken before and put back after, by layer ID.
_undo_selection = None


def _selection_of(scene):
    props = scene.bpsd_props
    index = props.active_layer_index
    item = props.layer_list[index] if 0 <= index < len(props.layer_list) else None
    return {
        "scene": scene.name, "psd": props.active_psd_path, "index": index,
        "layer_id": item.layer_id if item else 0, "path": props.active_layer_path, "is_mask": props.active_is_mask,
    }


@persistent
def bpsd_undo_pre_handler(scene, *args):
    global _undo_selection
    try:
        _undo_selection = _selection_of(scene)
    except Exception:
        _undo_selection = None


@persistent
def bpsd_undo_post_handler(scene, *args):
    try:
        stack_undo.sync(scene)
    except Exception as e:
        print(f"BPSD: Could not bring the PSD back with the undo: {e}")
    try:
        atlas.sync_all()
    except Exception as e:
        print(f"BPSD: Could not bring the atlases back with the undo: {e}")
    fx_preview.request_refresh()
    want = _undo_selection
    try:
        if want is None or want["index"] < 0 or scene.name != want["scene"]:
            return
        props = scene.bpsd_props
        if props.active_psd_path != want["psd"] or _selection_of(scene) == want:
            return
        index = -1
        for i, item in enumerate(props.layer_list):
            if (want["layer_id"] > 0 and item.layer_id == want["layer_id"]) or \
                    (want["layer_id"] == 0 and item.path == want["path"]):
                index = i
                break
        if index < 0:
            return
        props.active_layer_index = index
        props.active_layer_path = props.layer_list[index].path
        props.active_is_mask = want["is_mask"]
        # The paint target came back from the older step too
        img = ui_ops.find_loaded_image(props.active_psd_path, index, want["is_mask"], props.layer_list[index].layer_id)
        if img:
            ui_ops.focus_image_editor(bpy.context, img)
    except Exception as e:
        print(f"BPSD: Could not keep the selected layer through undo: {e}")


@persistent
def bpsd_save_pre_handler(dummy):
    layer_ops.release_alpha_lock()
    try:
        for scene in bpy.data.scenes:
            if hasattr(scene, 'bpsd_props'):
                props = scene.bpsd_props
                if sync_prefs.save_on_blend_save():
                    bpy.ops.bpsd.save_all_layers('EXEC_DEFAULT')
                    break
        psd_preview.flush()
    except Exception as e:
        print(f"BPSD Save Pre Error: {e}")

@persistent
def bpsd_save_post_handler(dummy):
    layer_ops.sync_alpha_lock(bpy.context)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Scene.bpsd_props = bpy.props.PointerProperty(type=BPSD_SceneProperties)

    ui_ops.init_dirty_cache()
    ps_bridge.cleanup_stale()

    bpy.app.timers.register(ui_ops.image_dirty_watcher, persistent=True)
    bpy.app.timers.register(auto_sync_check, persistent=True)
    bpy.app.timers.register(ps_status_check, persistent=True)
    fx_preview.register()
    gradient_ramp.register()
    curves_widget.register()
    stack_undo.register()
    gpu_comp.register()
    bpy.app.handlers.load_post.append(bpsd_load_post_handler)
    bpy.app.handlers.save_pre.append(bpsd_save_pre_handler)
    bpy.app.handlers.save_post.append(bpsd_save_post_handler)
    bpy.app.handlers.undo_pre.append(bpsd_undo_pre_handler)
    bpy.app.handlers.redo_pre.append(bpsd_undo_pre_handler)
    bpy.app.handlers.undo_post.append(bpsd_undo_post_handler)
    bpy.app.handlers.redo_post.append(bpsd_undo_post_handler)
    ui_ops.subscribe_mode_change()

def unregister():
    global _status_probe

    ui_ops.unsubscribe_mode_change()
    if bpsd_load_post_handler in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(bpsd_load_post_handler)
    if bpsd_save_pre_handler in bpy.app.handlers.save_pre:
        bpy.app.handlers.save_pre.remove(bpsd_save_pre_handler)
    if bpsd_save_post_handler in bpy.app.handlers.save_post:
        bpy.app.handlers.save_post.remove(bpsd_save_post_handler)
    layer_ops.release_alpha_lock()
    for handlers, fn in ((bpy.app.handlers.undo_pre, bpsd_undo_pre_handler),
                         (bpy.app.handlers.redo_pre, bpsd_undo_pre_handler),
                         (bpy.app.handlers.undo_post, bpsd_undo_post_handler),
                         (bpy.app.handlers.redo_post, bpsd_undo_post_handler)):
        if fn in handlers:
            handlers.remove(fn)
    stack_undo.unregister()
    gpu_comp.unregister()
    psd_preview.unregister()

    del bpy.types.Scene.bpsd_props

    gradient_editor.shutdown()
    gradient_ramp.unregister()
    curves_widget.unregister()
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

    fx_preview.unregister()

    # Nothing will collect it once the timer is gone.
    if _status_probe is not None:
        _status_probe.cancel()
        _status_probe = None

if __name__ == "__main__":
    register()