"""The sidebar's settings of one effect of a layer style.

Each layer item keeps a BPSD_EffectEdit per effect it can edit (filled when the PSD is read, see
BPSD_OT_connect_psd.flatten_tree). Its properties read the effect's named settings from the item's effects
(layer_effects.decode) and write through BPSD_LayerItem.edit_effect, which updates the preview and queues the
descriptor values for the next save. Fields map to layer_effects.FIELDS; one the effect's descriptor lacks is shown
greyed out.
"""
import bpy

from . import layer_effects
from . import node_ops

# The style's blend modes in Photoshop's menu order, as the addon names them
BLEND_ITEMS = [(name, node_ops.BLEND_LABELS.get(name, name.title()), "")
               for name in dict.fromkeys(layer_effects.BLEND_MODES.values())]
BEVEL_STYLE_ITEMS = [(v, layer_effects.STYLE_LABELS[v], "") for v in layer_effects.BEVEL_STYLES.values()]
BEVEL_TECHNIQUE_ITEMS = [(v, layer_effects.TECHNIQUE_LABELS[v], "") for v in layer_effects.BEVEL_TECHNIQUES.values()]
GLOW_TECHNIQUE_ITEMS = [("softer", "Softer", ""), ("precise", "Precise", "")]
GLOW_SOURCE_ITEMS = [("center", "Center", "Glow from the middle of the shape"),
                     ("edge", "Edge", "Glow from the inside edges")]
DIRECTION_ITEMS = [("up", "Up", ""), ("down", "Down", "")]
POSITION_ITEMS = [("outside", "Outside", ""), ("inside", "Inside", ""), ("center", "Center", "")]

_parsed = ["", None]


def _effects(item):
    """item.get_effects(), parsed once per change: the properties read it many times per redraw."""
    if item.effects != _parsed[0]:
        _parsed[0] = item.effects
        _parsed[1] = item.get_effects()
    return _parsed[1]


def _owner(editor):
    """The layer item holding editor: usually the selected one."""
    props = editor.id_data.bpsd_props
    pointer = editor.as_pointer()
    index = props.active_layer_index
    candidates = [props.layer_list[index]] if 0 <= index < len(props.layer_list) else []
    for item in candidates + list(props.layer_list):
        if any(e.as_pointer() == pointer for e in item.effect_editors):
            return item
    return None


def _field(editor, name):
    """The layer_effects field a property edits: Spread on outer effects is Choke on inner ones."""
    if name == "spread" and editor.kind in ("inner_shadow", "inner_glow"):
        return "choke"
    return name


def _get(editor, name, default):
    item = _owner(editor)
    entry = layer_effects.entry_of(_effects(item), editor.key, editor.index) if item else None
    if entry is None or "settings" not in entry:
        return default
    value = layer_effects.get_field(entry["settings"], _field(editor, name))
    return default if value is None else value


def _set(editor, name, value):
    item = _owner(editor)
    if item is None or _get(editor, name, None) == value:
        return
    try:
        item.edit_effect(editor.key, editor.index, _field(editor, name), value)
    except (KeyError, ValueError) as e:
        print(f"BPSD: could not edit {name} of {editor.kind}: {e}")


def _percent(name, label, description, lo=0, hi=100):
    return bpy.props.IntProperty(
        name=label, description=description, subtype='PERCENTAGE', min=lo, max=hi,
        get=lambda self: round(float(_get(self, name, 0.0)) * 100),
        set=lambda self, v: _set(self, name, v / 100.0))


def _pixels(name, label, description, lo=0, hi=250, soft_max=None):
    return bpy.props.IntProperty(
        name=label, description=description, subtype='PIXEL', min=lo, max=hi,
        soft_max=hi if soft_max is None else soft_max,
        get=lambda self: round(float(_get(self, name, 0.0))),
        set=lambda self, v: _set(self, name, float(v)))


def _flag(name, label, description):
    return bpy.props.BoolProperty(
        name=label, description=description,
        get=lambda self: bool(_get(self, name, False)),
        set=lambda self, v: _set(self, name, bool(v)))


def _enum(name, label, items, default):
    idents = [i[0] for i in items]
    return bpy.props.EnumProperty(
        name=label, items=items,
        get=lambda self: idents.index(_get(self, name, default)) if _get(self, name, default) in idents else 0,
        set=lambda self, v: _set(self, name, idents[v]))


def _color(name, label):
    return bpy.props.FloatVectorProperty(
        name=label, subtype='COLOR_GAMMA', size=3, min=0.0, max=1.0,
        get=lambda self: [float(c) for c in (_get(self, name, None) or [0.0, 0.0, 0.0])[:3]],
        set=lambda self, v: _set(self, name, [round(float(c), 6) for c in v]))


class BPSD_EffectEdit(bpy.types.PropertyGroup):
    key: bpy.props.StringProperty() # type: ignore
    index: bpy.props.IntProperty() # type: ignore
    kind: bpy.props.StringProperty() # type: ignore

    mode: _enum("mode", "Blend Mode", BLEND_ITEMS, "NORMAL") # type: ignore
    color: _color("color", "Color") # type: ignore
    opacity: _percent("opacity", "Opacity", "Opacity of the effect") # type: ignore
    use_global_light: _flag("use_global_light", "Use Global Light",
                            "Take the angle (and a bevel's altitude) from the document's global light, which other "
                            "effects share. It can only be changed in Photoshop") # type: ignore
    angle: bpy.props.IntProperty(
        name="Angle", description="Direction the light comes from, in degrees", min=-180, max=180,
        get=lambda self: round(float(_get(self, "angle", 120.0))),
        set=lambda self, v: _set(self, "angle", float(v))) # type: ignore
    altitude: bpy.props.IntProperty(
        name="Altitude", description="Height of the light above the surface, in degrees", min=0, max=90,
        get=lambda self: round(float(_get(self, "altitude", 30.0))),
        set=lambda self, v: _set(self, "altitude", float(v))) # type: ignore
    distance: _pixels("distance", "Distance", "How far the shadow is offset", hi=30000, soft_max=100) # type: ignore
    spread: _percent("spread", "Spread", "Hardens the edge before blurring (Choke on inner effects)") # type: ignore
    size: _pixels("size", "Size", "Blur size of the effect") # type: ignore
    noise: _percent("noise", "Noise", "Grain mixed into the effect") # type: ignore
    antialias: _flag("antialias", "Anti-aliased", "Smooth the contour") # type: ignore
    knocks_out: _flag("knocks_out", "Layer Knocks Out Drop Shadow",
                      "Hide the shadow under the layer's own pixels") # type: ignore
    glow_technique: _enum("technique", "Technique", GLOW_TECHNIQUE_ITEMS, "softer") # type: ignore
    source: _enum("source", "Source", GLOW_SOURCE_ITEMS, "edge") # type: ignore
    range: _percent("range", "Range", "Part of the contour the glow uses", lo=1) # type: ignore
    jitter: _percent("jitter", "Jitter", "Varies a gradient glow's colors") # type: ignore
    position: _enum("position", "Position", POSITION_ITEMS, "outside") # type: ignore
    overprint: _flag("overprint", "Overprint", "Blend the stroke with the layer's pixels") # type: ignore
    stroke_size: _pixels("size", "Size", "Width of the stroke", lo=1) # type: ignore
    style: _enum("style", "Style", BEVEL_STYLE_ITEMS, "inner_bevel") # type: ignore
    bevel_technique: _enum("technique", "Technique", BEVEL_TECHNIQUE_ITEMS, "smooth") # type: ignore
    depth: _percent("depth", "Depth", "Strength of the bevel", lo=1, hi=1000) # type: ignore
    direction: _enum("direction", "Direction", DIRECTION_ITEMS, "up") # type: ignore
    soften: _pixels("soften", "Soften", "Blurs the shading", hi=16) # type: ignore
    antialias_gloss: _flag("antialias_gloss", "Anti-aliased", "Smooth the gloss contour") # type: ignore
    highlight_mode: _enum("highlight.mode", "Highlight Mode", BLEND_ITEMS, "SCREEN") # type: ignore
    highlight_color: _color("highlight.color", "Highlight Color") # type: ignore
    highlight_opacity: _percent("highlight.opacity", "Opacity", "Opacity of the highlights") # type: ignore
    shadow_mode: _enum("shadow.mode", "Shadow Mode", BLEND_ITEMS, "MULTIPLY") # type: ignore
    shadow_color: _color("shadow.color", "Shadow Color") # type: ignore
    shadow_opacity: _percent("shadow.opacity", "Opacity", "Opacity of the shading's shadows") # type: ignore


# Property -> the layer_effects field it edits, where they differ
_PROPERTY_FIELDS = {"glow_technique": "technique", "bevel_technique": "technique", "stroke_size": "size",
                    "highlight_mode": "highlight.mode", "highlight_color": "highlight.color",
                    "highlight_opacity": "highlight.opacity", "shadow_mode": "shadow.mode",
                    "shadow_color": "shadow.color", "shadow_opacity": "shadow.opacity"}


def _prop(layout, editor, entry, name, **kw):
    """layout.prop for an effect setting, greyed out when the effect's descriptor lacks it."""
    row = layout.row(align=True)
    row.enabled = layer_effects.can_edit(entry, _field(editor, _PROPERTY_FIELDS.get(name, name)))
    row.prop(editor, name, **kw)
    return row


def _mode_color(col, editor, entry, mode="mode", color="color", show_color=True):
    row = col.row(align=True)
    sub = _prop(row, editor, entry, mode, text="")
    sub.scale_x = 2.0
    if show_color:
        _prop(row, editor, entry, color, text="")


def _light(col, props, editor, entry, altitude=False):
    use_global = bool(_get(editor, "use_global_light", False))
    if use_global:
        text = f"Angle: {props.global_light_angle:g}°"
        if altitude:
            text += f", Altitude: {props.global_light_altitude:g}°"
        col.label(text=f"{text} (global)", icon='LIGHT_SUN')
    else:
        row = col.row(align=True)
        _prop(row, editor, entry, "angle")
        if altitude:
            _prop(row, editor, entry, "altitude")
    _prop(col, editor, entry, "use_global_light")


def draw(layout, props, editor, entry):
    """The settings of one effect, laid out like Photoshop's Layer Style dialog."""
    settings = layer_effects.named(entry.get("settings") or {})
    kind = entry.get("kind")
    col = layout.column(align=True)
    if kind in ("drop_shadow", "inner_shadow"):
        _mode_color(col, editor, entry)
        _prop(col, editor, entry, "opacity", slider=True)
        col.separator()
        _light(col, props, editor, entry)
        col.separator()
        _prop(col, editor, entry, "distance")
        _prop(col, editor, entry, "spread", text="Spread" if kind == "drop_shadow" else "Choke", slider=True)
        _prop(col, editor, entry, "size")
        _prop(col, editor, entry, "noise", slider=True)
        if kind == "drop_shadow":
            col.separator()
            _prop(col, editor, entry, "knocks_out")
    elif kind in ("outer_glow", "inner_glow"):
        gradient = settings.get("gradient", False)
        _mode_color(col, editor, entry, show_color=not gradient)
        if gradient:
            col.label(text="Gradient glow: edit its colors in Photoshop", icon='INFO')
        _prop(col, editor, entry, "opacity", slider=True)
        _prop(col, editor, entry, "noise", slider=True)
        col.separator()
        _prop(col, editor, entry, "glow_technique", text="")
        if kind == "inner_glow":
            _prop(col, editor, entry, "source", expand=True)
        _prop(col, editor, entry, "spread", text="Spread" if kind == "outer_glow" else "Choke", slider=True)
        _prop(col, editor, entry, "size")
        col.separator()
        _prop(col, editor, entry, "range", slider=True)
        _prop(col, editor, entry, "jitter", slider=True)
    elif kind == "stroke":
        _prop(col, editor, entry, "stroke_size")
        _prop(col, editor, entry, "position", expand=True)
        col.separator()
        _mode_color(col, editor, entry, show_color=settings.get("fill_type", "color") == "color")
        _prop(col, editor, entry, "opacity", slider=True)
        _prop(col, editor, entry, "overprint")
        if settings.get("fill_type", "color") != "color":
            col.label(text=f"{settings['fill_type'].title()} fill: edit it in Photoshop", icon='INFO')
    elif kind == "bevel_emboss":
        _prop(col, editor, entry, "style", text="")
        _prop(col, editor, entry, "bevel_technique", text="")
        _prop(col, editor, entry, "depth")
        _prop(col, editor, entry, "direction", expand=True)
        _prop(col, editor, entry, "size")
        _prop(col, editor, entry, "soften")
        col.separator()
        col.label(text="Shading")
        _light(col, props, editor, entry, altitude=True)
        _prop(col, editor, entry, "antialias_gloss", text="Anti-aliased Gloss")
        col.separator()
        _mode_color(col, editor, entry, "highlight_mode", "highlight_color")
        _prop(col, editor, entry, "highlight_opacity", slider=True)
        _mode_color(col, editor, entry, "shadow_mode", "shadow_color")
        _prop(col, editor, entry, "shadow_opacity", slider=True)
    contour = settings.get("gloss_contour") if kind == "bevel_emboss" else settings.get("contour")
    if isinstance(contour, dict) and contour.get("name"):
        col.label(text=f"{'Gloss ' if kind == 'bevel_emboss' else ''}Contour: {contour['name']} (edit in Photoshop)",
                  icon='IPO_EASE_IN_OUT')
