"""Layer effects (layer styles) as read from the PSD, for the sidebar and the node preview, and edits to them.

photoshopapi hands over the layer's object based effects descriptor as JSON (Layer.effects_json, 0.9.5+), in
the descriptor's to_json form. `read()` turns it into plain settings:

    {"visible": bool,           # False when Photoshop's "Hide All Effects" is on for the layer
     "scale": float,            # Layer Style > Scale Effects, 1.0 = 100%
     "effects": [{"kind": "bevel_emboss", ...}, ...],
     "listing": [{"kind", "key", "index", "enabled", "summary"}, ...]}

"effects" holds the effects that are switched on, in descriptor order; "listing" every effect of the style, on or
off, with its descriptor key and index for switching it (psd_engine.set_effect_enabled). None when the layer has
no effect at all. The kinds the preview draws (Bevel & Emboss,
Drop Shadow, Inner Shadow, Outer and Inner Glow, Stroke) get named fields (`_NAMED`); every other kind keeps its
plain descriptor values under "raw" until the preview draws it. Effects stored by an older version may still carry only "raw": `named()` decodes those.
Percentages become 0..1, colours sRGB 0..1, curves lists of [x, y] in 0..1 (plus a "corners" list of the
indices that are corner points), blend modes the addon's names (node_ops._MODES).

Photoshop stores a layer with several instances of an effect (two strokes, say) as lists such as
'frameFXMulti'; single ones stay plain keys ('FrFX'). Both are read.

`read_global_light()` reads the document's global light angle and altitude from the file's image resources,
which photoshopapi skips. Effects with "use global light" on take their angle and altitude from there.

Editing: each listing entry of a kind with named fields also carries its "settings" (switched on or not) and
"keys", the descriptor keys it has (colours only when they are RGB). `edit()` sets one named field (`FIELDS`) and
returns the descriptor values to write with it, which psd_engine.write_effects (photoshopapi's
Layer.set_effect_values) and push_layers.jsx apply to the PSD. Contours, gradients, patterns and the document's
global light can't be edited.
"""

import colorsys
import json
import struct

# Descriptor key -> effect kind. "...Multi" keys hold lists of the same effect.
EFFECT_KEYS = {
    "DrSh": "drop_shadow", "dropShadowMulti": "drop_shadow",
    "IrSh": "inner_shadow", "innerShadowMulti": "inner_shadow",
    "OrGl": "outer_glow",
    "IrGl": "inner_glow",
    "ebbl": "bevel_emboss",
    "ChFX": "satin",
    "SoFi": "color_overlay", "solidFillMulti": "color_overlay",
    "GrFl": "gradient_overlay", "gradientFillMulti": "gradient_overlay",
    "patternFill": "pattern_overlay",
    "FrFX": "stroke", "frameFXMulti": "stroke",
}

EFFECT_LABELS = {
    "drop_shadow": "Drop Shadow", "inner_shadow": "Inner Shadow", "outer_glow": "Outer Glow",
    "inner_glow": "Inner Glow", "bevel_emboss": "Bevel & Emboss", "satin": "Satin",
    "color_overlay": "Color Overlay", "gradient_overlay": "Gradient Overlay",
    "pattern_overlay": "Pattern Overlay", "stroke": "Stroke",
}

# Photoshop's 'BlnM' enum values (padding stripped) -> the addon's blend mode names
BLEND_MODES = {
    "Nrml": "NORMAL", "Dslv": "DISSOLVE",
    "Drkn": "DARKEN", "Mltp": "MULTIPLY", "CBrn": "COLORBURN", "linearBurn": "LINEARBURN",
    "darkerColor": "DARKERCOLOR",
    "Lghn": "LIGHTEN", "Scrn": "SCREEN", "CDdg": "COLORDODGE", "linearDodge": "LINEARDODGE",
    "lighterColor": "LIGHTERCOLOR",
    "Ovrl": "OVERLAY", "SftL": "SOFTLIGHT", "HrdL": "HARDLIGHT", "vividLight": "VIVIDLIGHT",
    "linearLight": "LINEARLIGHT", "pinLight": "PINLIGHT", "hardMix": "HARDMIX",
    "Dfrn": "DIFFERENCE", "Xclu": "EXCLUSION", "blendSubtraction": "SUBTRACT", "blendDivide": "DIVIDE",
    "H": "HUE", "Strt": "SATURATION", "Clr": "COLOR", "Lmns": "LUMINOSITY",
}

BEVEL_STYLES = {"OtrB": "outer_bevel", "InrB": "inner_bevel", "Embs": "emboss", "PlEb": "pillow_emboss",
                "strokeEmboss": "stroke_emboss"}
BEVEL_TECHNIQUES = {"SfBL": "smooth", "PrBL": "chisel_hard", "Slmt": "chisel_soft"}
GLOW_TECHNIQUES = {"SfBL": "softer", "PrBL": "precise"}
STROKE_POSITIONS = {"OutF": "outside", "InsF": "inside", "CtrF": "center"}
STROKE_FILLS = {"SClr": "color", "GrFl": "gradient", "Ptrn": "pattern"}

STYLE_LABELS = {"outer_bevel": "Outer Bevel", "inner_bevel": "Inner Bevel", "emboss": "Emboss",
                "pillow_emboss": "Pillow Emboss", "stroke_emboss": "Stroke Emboss"}
TECHNIQUE_LABELS = {"smooth": "Smooth", "chisel_hard": "Chisel Hard", "chisel_soft": "Chisel Soft"}

# Photoshop's defaults for a new document
DEFAULT_GLOBAL_ANGLE = 120.0
DEFAULT_GLOBAL_ALTITUDE = 30.0


def plain(node):
    """A descriptor's to_json form as plain Python: descriptors become dicts and lists lists, unit floats their
    value, enums their value, all with Photoshop's 4-character padding stripped from keys and enums."""
    if isinstance(node, list):
        return [plain(v) for v in node]
    if not isinstance(node, dict) or "implementation" not in node:
        return node
    kind = node["implementation"].get("_data_type")
    if kind in ("Descriptor", "ObjectArray"):
        return {k.strip(): plain(v) for k, v in node.get("values", {}).items()}
    if kind in ("List", "Reference"):
        return [plain(v) for v in node.get("values", [])]
    if kind in ("Enumerated", "EnumeratedReference"):
        return str(node.get("enum", "")).strip()
    if kind == "Class":
        return str(node.get("class_id", "")).strip()
    if "value" in node:
        return node["value"]
    return {k: v for k, v in node.items() if k != "implementation"}


def _num(d, key, default=0.0):
    value = d.get(key, default)
    return float(value) if isinstance(value, (int, float)) else default


def _percent(d, key, default=100.0):
    return _num(d, key, default) / 100.0


def color(c):
    """A descriptor colour as sRGB 0..1, None for colour spaces not decoded (Lab, CMYK, book colours)."""
    if not isinstance(c, dict):
        return None
    if "Rd" in c:
        return [_num(c, "Rd") / 255.0, _num(c, "Grn") / 255.0, _num(c, "Bl") / 255.0]
    if "redFloat" in c:
        return [_num(c, "redFloat"), _num(c, "greenFloat"), _num(c, "blueFloat")]
    if "H" in c and "Strt" in c:
        return list(colorsys.hsv_to_rgb(_num(c, "H") / 360.0, _num(c, "Strt") / 100.0, _num(c, "Brgh") / 100.0))
    if "Gry" in c:
        v = 1.0 - _num(c, "Gry") / 100.0
        return [v, v, v]
    return None


def curve(c):
    """A contour ('TrnS', 'MpgS') as {"name", "points": [[x, y], ...] in 0..1, "corners": [i, ...]}."""
    if not isinstance(c, dict):
        return None
    points, corners = [], []
    for i, p in enumerate(c.get("Crv", [])):
        points.append([_num(p, "Hrzn") / 255.0, _num(p, "Vrtc") / 255.0])
        if p.get("Cnty", True) is False:
            corners.append(i)
    return {"name": c.get("Nm", ""), "points": points, "corners": corners}


def blend_mode(value):
    return BLEND_MODES.get(value, "NORMAL")


def _light(d):
    return {
        "use_global_light": bool(d.get("uglg", False)),
        "angle": _num(d, "lagl", DEFAULT_GLOBAL_ANGLE),
        "altitude": _num(d, "Lald", DEFAULT_GLOBAL_ALTITUDE),
    }


def _bevel_emboss(d):
    return {
        "style": BEVEL_STYLES.get(d.get("bvlS"), "inner_bevel"),
        "technique": BEVEL_TECHNIQUES.get(d.get("bvlT"), "smooth"),
        "depth": _percent(d, "srgR"),
        # 'bvlD' In = Up, Out = Down
        "direction": "down" if d.get("bvlD") == "Out" else "up",
        "size": _num(d, "blur", 5.0),
        "soften": _num(d, "Sftn"),
        **_light(d),
        "gloss_contour": curve(d.get("TrnS")),
        "antialias_gloss": bool(d.get("antialiasGloss", False)),
        "highlight": {"mode": blend_mode(d.get("hglM", "Scrn")), "color": color(d.get("hglC")) or [1.0, 1.0, 1.0],
                      "opacity": _percent(d, "hglO", 75.0)},
        "shadow": {"mode": blend_mode(d.get("sdwM", "Mltp")), "color": color(d.get("sdwC")) or [0.0, 0.0, 0.0],
                   "opacity": _percent(d, "sdwO", 75.0)},
        # The Contour sub-panel: shapes the bevel's profile itself
        "contour": {"enabled": bool(d.get("useShape", False)), "curve": curve(d.get("MpgS")),
                    "antialias": bool(d.get("AntA", False)), "range": _percent(d, "Inpr", 50.0)},
        # The Texture sub-panel: not decoded beyond its switch (the pattern lives in the file's pattern data)
        "texture": {"enabled": bool(d.get("useTexture", False))},
    }


def _drop_shadow(d):
    return {
        "mode": blend_mode(d.get("Md", "Mltp")),
        "color": color(d.get("Clr")) or [0.0, 0.0, 0.0],
        "opacity": _percent(d, "Opct", 75.0),
        "use_global_light": bool(d.get("uglg", False)),
        "angle": _num(d, "lagl", DEFAULT_GLOBAL_ANGLE),
        "distance": _num(d, "Dstn", 5.0),
        # 'Ckmt' (choke matte) is the dialog's Spread, a percentage
        "spread": _percent(d, "Ckmt", 0.0),
        "size": _num(d, "blur", 5.0),
        "noise": _percent(d, "Nose", 0.0),
        "contour": curve(d.get("TrnS")),
        "antialias": bool(d.get("AntA", False)),
        # "Layer Knocks Out Drop Shadow"
        "knocks_out": bool(d.get("layerConceals", True)),
    }


def _inner_shadow(d):
    return {
        "mode": blend_mode(d.get("Md", "Mltp")),
        "color": color(d.get("Clr")) or [0.0, 0.0, 0.0],
        "opacity": _percent(d, "Opct", 75.0),
        "use_global_light": bool(d.get("uglg", False)),
        "angle": _num(d, "lagl", DEFAULT_GLOBAL_ANGLE),
        "distance": _num(d, "Dstn", 5.0),
        # 'Ckmt' is the dialog's Choke here
        "choke": _percent(d, "Ckmt", 0.0),
        "size": _num(d, "blur", 5.0),
        "noise": _percent(d, "Nose", 0.0),
        "contour": curve(d.get("TrnS")),
        "antialias": bool(d.get("AntA", False)),
    }


def _glow(d, inner):
    glow = {
        "mode": blend_mode(d.get("Md", "Scrn")),
        "color": color(d.get("Clr")) or [1.0, 1.0, 1.0],
        # A gradient glow: not decoded, the preview draws the colour
        "gradient": isinstance(d.get("Grad"), dict) and "Clr" not in d,
        "opacity": _percent(d, "Opct", 75.0),
        "technique": GLOW_TECHNIQUES.get(d.get("GlwT"), "softer"),
        # 'Ckmt' is the dialog's Spread on an outer glow, its Choke on an inner one
        ("choke" if inner else "spread"): _percent(d, "Ckmt", 0.0),
        "size": _num(d, "blur", 5.0),
        "range": _percent(d, "Inpr", 50.0),
        "jitter": _percent(d, "ShdN", 0.0),
        "noise": _percent(d, "Nose", 0.0),
        "contour": curve(d.get("TrnS")),
        "antialias": bool(d.get("AntA", False)),
    }
    if inner:
        glow["source"] = "center" if d.get("glwS") == "SrcC" else "edge"
    return glow


def _stroke(d):
    return {
        "position": STROKE_POSITIONS.get(d.get("Styl"), "outside"),
        "fill_type": STROKE_FILLS.get(d.get("PntT"), "color"),
        "mode": blend_mode(d.get("Md", "Nrml")),
        "opacity": _percent(d, "Opct", 100.0),
        "size": _num(d, "Sz", 3.0),
        "color": color(d.get("Clr")) or [0.0, 0.0, 0.0],
        "overprint": bool(d.get("overprint", False)),
    }


_NAMED = {"bevel_emboss": _bevel_emboss, "drop_shadow": _drop_shadow, "inner_shadow": _inner_shadow,
          "outer_glow": lambda d: _glow(d, inner=False), "inner_glow": lambda d: _glow(d, inner=True),
          "stroke": _stroke}


def _effect(kind, d):
    if kind in _NAMED:
        settings = _NAMED[kind](d)
    else:
        settings = {"raw": {k: v for k, v in d.items() if k not in ("enab", "present", "showInDialog")}}
    return {"kind": kind, **settings}


def named(effect):
    """effect with its named fields, decoding them from "raw" when it was stored before its kind had any."""
    if "raw" in effect and effect.get("kind") in _NAMED:
        return {"kind": effect["kind"], **_NAMED[effect["kind"]](effect["raw"])}
    return effect


def _keys(d):
    """The descriptor keys an effect has that edit() can write: colours only when they are RGB."""
    return sorted(k for k, v in d.items() if not isinstance(v, (dict, list)) or (isinstance(v, dict) and "Rd" in v))


def decode(effects_json):
    """The plain settings (see the module docstring) of a Layer.effects_json string, None if the layer has no
    effect switched on."""
    if not effects_json:
        return None
    root = plain(json.loads(effects_json))
    if not isinstance(root, dict):
        return None
    effects, listing = [], []
    for key, value in root.items():
        kind = EFFECT_KEYS.get(key)
        if kind is None:
            continue
        for index, d in enumerate(value if isinstance(value, list) else [value]):
            # 'present' is False for an instance that was never added (Photoshop lists every kind)
            if not isinstance(d, dict) or not d.get("present", True):
                continue
            effect = _effect(kind, d)
            # 'enab' is the effect's own eye in the Layers panel
            enabled = bool(d.get("enab", False))
            entry = {"kind": kind, "key": key, "index": index, "enabled": enabled, "summary": summary(effect)}
            if kind in _NAMED:
                entry["settings"] = effect
                entry["keys"] = _keys(d)
            listing.append(entry)
            if enabled:
                effects.append(effect)
    if not listing:
        return None
    return {
        "visible": bool(root.get("masterFXSwitch", True)),
        "scale": _percent(root, "Scl"),
        # the switched on effects, in their settings
        "effects": effects,
        # every effect of the style, switched on or not, for the sidebar: kind, its descriptor key and index (for
        # Layer.set_effect_enabled), enabled and a one line summary
        "listing": listing,
    }


def read(layer):
    """The plain effects settings of a photoshopapi layer, None when it has none switched on, or when this
    photoshopapi predates effects_json or can't decode the block."""
    try:
        return decode(getattr(layer, "effects_json", ""))
    except Exception as e:
        print(f"BPSD: Could not read the effects of '{layer.name}': {e}")
        return None


def summary(effect):
    """One line for the sidebar."""
    effect = named(effect)
    label = EFFECT_LABELS.get(effect.get("kind"), effect.get("kind", "?"))
    if effect.get("kind") == "drop_shadow":
        return (f"{label}: {effect['size']:g} px, {effect['distance']:g} px away, "
                f"{round(effect['opacity'] * 100)}%")
    if effect.get("kind") == "bevel_emboss":
        return (f"{label}: {STYLE_LABELS.get(effect['style'], effect['style'])}, "
                f"{TECHNIQUE_LABELS.get(effect['technique'], effect['technique'])}, {effect['size']:g} px")
    if effect.get("kind") == "inner_shadow":
        return (f"{label}: {effect['size']:g} px, {effect['distance']:g} px away, "
                f"{round(effect['opacity'] * 100)}%")
    if effect.get("kind") in ("outer_glow", "inner_glow"):
        source = f"{effect['source']}, " if effect.get("kind") == "inner_glow" else ""
        return f"{label}: {source}{effect['size']:g} px, {round(effect['opacity'] * 100)}%"
    if effect.get("kind") == "stroke":
        return f"{label}: {effect['size']:g} px {effect['position']}, {round(effect['opacity'] * 100)}%"
    return label


def read_global_light(path):
    """(angle, altitude) in degrees from the PSD's image resources 1037 and 1049, Photoshop's defaults for
    whichever is missing or unreadable."""
    angle, altitude = DEFAULT_GLOBAL_ANGLE, DEFAULT_GLOBAL_ALTITUDE
    try:
        with open(path, "rb") as f:
            header = f.read(26)
            if len(header) < 26 or header[:4] != b"8BPS":
                return angle, altitude
            color_mode_length = struct.unpack(">I", f.read(4))[0]
            f.seek(color_mode_length, 1)
            resources_length = struct.unpack(">I", f.read(4))[0]
            data = f.read(resources_length)
        pos = 0
        while pos + 12 <= len(data) and data[pos:pos + 4] in (b"8BIM", b"MeSa", b"AgHg", b"PHUT", b"DCSR"):
            resource_id = struct.unpack_from(">H", data, pos + 4)[0]
            name_length = data[pos + 6]
            pos += 6 + ((name_length + 2) & ~1)    # Pascal string, padded to an even size
            size = struct.unpack_from(">I", data, pos)[0]
            pos += 4
            if resource_id == 1037 and size >= 4:
                angle = float(struct.unpack_from(">i", data, pos)[0])
            elif resource_id == 1049 and size >= 4:
                altitude = float(struct.unpack_from(">i", data, pos)[0])
            pos += (size + 1) & ~1
    except (OSError, struct.error) as e:
        print(f"BPSD: Could not read the global light of {path}: {e}")
    return angle, altitude


# --- editing ------------------------------------------------------------------------------------------------------

# The addon's blend mode names -> Photoshop's enum values
BLEND_ENUMS = {name: enum for enum, name in BLEND_MODES.items()}


def _pct(v):
    return round(float(v) * 100.0, 6)


def _rgb(c):
    r, g, b = (min(max(float(x), 0.0), 1.0) for x in c[:3])
    return {"Rd": r * 255.0, "Grn": g * 255.0, "Bl": b * 255.0}


def _choice(table):
    """An encoder for an enum: the addon's name -> Photoshop's value, from a decoding table."""
    reverse = {name: enum for enum, name in table.items()}

    def encode(value):
        if value not in reverse:
            raise ValueError(f"unknown value {value!r}, expected one of {sorted(reverse)}")
        return reverse[value]
    return encode


_blend = _choice(BLEND_MODES)
_LIGHT = {"use_global_light": ("uglg", bool), "angle": ("lagl", float)}
_SHADOW = {"mode": ("Md", _blend), "color": ("Clr", _rgb), "opacity": ("Opct", _pct), **_LIGHT,
           "distance": ("Dstn", float), "size": ("blur", float), "noise": ("Nose", _pct),
           "antialias": ("AntA", bool)}
_GLOW = {"mode": ("Md", _blend), "color": ("Clr", _rgb), "opacity": ("Opct", _pct),
         "technique": ("GlwT", _choice(GLOW_TECHNIQUES)), "size": ("blur", float), "range": ("Inpr", _pct),
         "jitter": ("ShdN", _pct), "noise": ("Nose", _pct), "antialias": ("AntA", bool)}

# kind -> named field ("highlight.mode" for a nested one) -> (descriptor key, encoder of the field's value)
FIELDS = {
    "drop_shadow": {**_SHADOW, "spread": ("Ckmt", _pct), "knocks_out": ("layerConceals", bool)},
    "inner_shadow": {**_SHADOW, "choke": ("Ckmt", _pct)},
    "outer_glow": {**_GLOW, "spread": ("Ckmt", _pct)},
    "inner_glow": {**_GLOW, "choke": ("Ckmt", _pct), "source": ("glwS", _choice({"SrcC": "center", "SrcE": "edge"}))},
    "stroke": {"position": ("Styl", _choice(STROKE_POSITIONS)), "mode": ("Md", _blend), "opacity": ("Opct", _pct),
               "size": ("Sz", float), "color": ("Clr", _rgb), "overprint": ("overprint", bool)},
    "bevel_emboss": {
        "style": ("bvlS", _choice(BEVEL_STYLES)), "technique": ("bvlT", _choice(BEVEL_TECHNIQUES)),
        "depth": ("srgR", _pct), "direction": ("bvlD", _choice({"In": "up", "Out": "down"})),
        "size": ("blur", float), "soften": ("Sftn", float), **_LIGHT, "altitude": ("Lald", float),
        "antialias_gloss": ("antialiasGloss", bool),
        "highlight.mode": ("hglM", _blend), "highlight.color": ("hglC", _rgb), "highlight.opacity": ("hglO", _pct),
        "shadow.mode": ("sdwM", _blend), "shadow.color": ("sdwC", _rgb), "shadow.opacity": ("sdwO", _pct),
    },
}


def entry_of(effects, key, index):
    """The listing entry of the effect at key and index, None if the style has no such effect."""
    for entry in (effects or {}).get("listing") or []:
        if entry.get("key") == key and entry.get("index") == index:
            return entry
    return None


def can_edit(entry, field):
    """Whether edit() can set field of the effect: a named field whose descriptor key the effect has."""
    spec = FIELDS.get(entry.get("kind"), {}).get(field)
    return spec is not None and "settings" in entry and spec[0] in entry.get("keys", ())


def get_field(settings, field):
    head, _, tail = field.partition(".")
    value = settings.get(head)
    return value.get(tail) if tail and isinstance(value, dict) else value


def _set_field(settings, field, value):
    head, _, tail = field.partition(".")
    if tail:
        settings[head] = dict(settings.get(head) or {}, **{tail: value})
    else:
        settings[head] = value


def edit(effects, key, index, field, value):
    """Set a named field of the effect at key and index: (the effects with it set, {descriptor key: value} to write
    to the PSD). Both the listing entry and, for an effect that is on, the drawn settings change. Raises KeyError
    for an effect or field that can't be edited, ValueError for a value its field doesn't take."""
    effects = json.loads(json.dumps(effects))            # a copy: the caller's dict stays as it was
    entry = entry_of(effects, key, index)
    if entry is None:
        raise KeyError(f"no effect {key} #{index}")
    if not can_edit(entry, field):
        raise KeyError(f"{field} of {entry.get('kind')} can't be edited")
    descriptor_key, encode = FIELDS[entry["kind"]][field]
    if field.endswith("color"):
        value = [float(x) for x in value[:3]]
    patch = {descriptor_key: encode(value)}

    # The effect that is on and drawn: the one at the same place among the switched on effects
    switched_on = [e for e in effects["listing"] if e["enabled"]]
    position = next((i for i, e in enumerate(switched_on) if e is entry), None)
    _set_field(entry["settings"], field, value)
    entry["summary"] = summary(entry["settings"])
    if position is not None and position < len(effects.get("effects", [])):
        drawn = named(effects["effects"][position])
        _set_field(drawn, field, value)
        effects["effects"][position] = drawn
    return effects, patch
