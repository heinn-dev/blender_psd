import copy
import json
import os
import shutil
import struct
import zlib
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import numpy as np
import photoshopapi as psapi

from . import layer_xmp
from . import layer_effects
from . import adjust_math
from . import layer_style
from . import merged_image

# Returned in place of pixels when a layer's source data still matches the
# digest the caller already has, so it can skip the upload and the repack.
UNCHANGED = object()

# Set by stack_undo: called with the PSD path before a write over the live file (in place) and after any write
before_overwrite = None
after_write = None

def _layer_classes(base):
    """The 8/16/32-bit classes of an adjustment photoshopapi decodes. Older
    wheels have none, and an undecodable layer comes back as a plain
    AdjustmentLayer of the right adjustment_type."""
    return tuple(getattr(psapi, f"{base}_{bits}") for bits in ("8bit", "16bit", "32bit")
                 if hasattr(psapi, f"{base}_{bits}"))


_HUE_SAT_LAYERS = _layer_classes("HueSaturationLayer")
_CURVES_LAYERS = _layer_classes("CurvesLayer")
_GRADIENT_MAP_LAYERS = _layer_classes("GradientMapLayer")
_POSTERIZE_LAYERS = _layer_classes("PosterizeLayer")
_LEVELS_LAYERS = _layer_classes("LevelsLayer")
_TEXT_LAYERS = _layer_classes("TextLayer")
_IMAGE_LAYERS = _layer_classes("ImageLayer")

# Layers photoshopapi doesn't render the pixels of (text, vector shapes): drawn read only from the pixels Photoshop
# stored with them, which are its own render and stay right without Photoshop
STORED_PIXEL_TYPES = ("TEXT", "SHAPE")
# lspf bits (fork 0.9.9 lock_flags)
LOCK_TRANSPARENCY = 0x1

# New layers' names, as Photoshop names them
BLOCK_ADJUSTMENT_NAMES = {
    'invert': "Invert", 'threshold': "Threshold", 'brightness_contrast': "Brightness/Contrast",
    'exposure': "Exposure", 'color_balance': "Color Balance", 'black_and_white': "Black & White",
    'solid_color': "Color Fill", 'gradient_fill': "Gradient Fill",
}

# One channel's levels: [input black, input white, output black, output white, gamma], 0-255 whatever the bit depth
DEFAULT_LEVELS_RECORD = [0, 255, 0, 255, 1.0]


def _levels_settings(layer):
    """{"master": record, "channels": [record per colour channel]} of a LevelsLayer, records as
    DEFAULT_LEVELS_RECORD. Photoshop applies the channels first, then master."""
    def record(r):
        return [int(r.input_floor), int(r.input_ceiling), int(r.output_floor), int(r.output_ceiling),
                round(float(r.gamma), 2)]
    return {"master": record(layer.master), "channels": [record(c) for c in layer.channels]}


def _hue_sat_settings(layer):
    def hsl(v):
        return [v.hue, v.saturation, v.lightness]

    return {
        "colorize": bool(layer.colorize),
        "colorization": hsl(layer.colorization),
        "master": hsl(layer.master),
        # falloff start, range start, range end, falloff end (degrees), then hue, saturation, lightness
        "ranges": [[r.falloff_start, r.range_start, r.range_end, r.falloff_end] + hsl(r.values)
                   for r in layer.ranges],
    }


def _curves_settings(layer):
    def points(curve):
        return [[p.input, p.output] for p in curve]

    # 0-255 in any bit depth. Grayscale documents keep their curve in channels[0].
    return {"master": points(layer.master), "channels": [points(c) for c in layer.channels]}


def _gradient_map_settings(layer):
    # Noise gradients are random; their stops don't describe them
    if layer.is_noise or not layer.color_stops:
        return None
    stops = []
    for s in layer.color_stops:
        if s.color_space != 0:
            return None            # only RGB stop colours are converted
        r, g, b = s.color[:3]
        # midpoint shapes the run from the previous stop into this one (measured in Photoshop)
        stops.append([s.location, s.midpoint, r / 65535, g / 65535, b / 65535])
    # Transparency stops are left out: Photoshop's gradient maps ignore them
    return {
        "method": str(layer.method).rpartition('.')[2],
        "reversed": bool(layer.reversed),
        "dithered": bool(layer.dithered),
        "smoothness": layer.smoothness,
        "stops": stops,
    }


GRADIENT_METHODS = ("classic", "perceptual", "linear", "smooth")
# Photoshop keeps the first 100 colour stops of a gradient and warns about the rest when opening the file
MAX_GRADIENT_STOPS = 100

# Photoshop's default gradient map, black to white
DEFAULT_GRADIENT_MAP = {
    "method": "classic",
    "reversed": False,
    "dithered": False,
    "smoothness": 1.0,
    "stops": [[0.0, 0.5, 0.0, 0.0, 0.0], [1.0, 0.5, 1.0, 1.0, 1.0]],
}


def write_gradient_map(layer, settings):
    """Apply settings in _gradient_map_settings' format to a GradientMapLayer.

    Only "stops" is required, other keys left out keep the layer's value. Transparency stops and the gradient's
    name are left alone. Raises ValueError for anything Photoshop can't take, before changing the layer.
    """
    method = settings.get("method")
    if method is not None and method not in GRADIENT_METHODS:
        raise ValueError(f"Unknown gradient method '{method}', expected one of {GRADIENT_METHODS}")
    stops = settings.get("stops") or []
    if len(stops) < 2:
        raise ValueError(f"A gradient map needs at least 2 color stops, got {len(stops)}")
    if len(stops) > MAX_GRADIENT_STOPS:
        raise ValueError(f"Photoshop allows at most {MAX_GRADIENT_STOPS} color stops in a gradient, got {len(stops)}")

    def to_u16(c):
        return int(round(min(max(float(c), 0.0), 1.0) * 65535))

    color_stops = []
    for stop in stops:
        if len(stop) != 5:
            raise ValueError(f"Expected a stop as [location, midpoint, r, g, b], got {stop}")
        location, midpoint, r, g, b = stop
        color_stops.append(psapi.GradientColorStop(float(location), (to_u16(r), to_u16(g), to_u16(b)), float(midpoint), 0))

    layer.color_stops = color_stops
    if method is not None:
        layer.method = getattr(psapi.enum.GradientMethod, method)
    if "reversed" in settings:
        layer.reversed = bool(settings["reversed"])
    if "dithered" in settings:
        layer.dithered = bool(settings["dithered"])
    if "smoothness" in settings:
        layer.smoothness = float(settings["smoothness"])


def _iter_layers(layers):
    for layer in layers:
        yield layer
        if hasattr(layer, "layers"):
            yield from _iter_layers(layer.layers)


def write_posterize(layer, settings):
    """Apply {"levels": n} to a PosterizeLayer. Raises ValueError for levels outside 2..255."""
    levels = int(settings.get("levels", 0))
    if not 2 <= levels <= 255:
        raise ValueError(f"Posterize levels must be between 2 and 255, got {levels}")
    layer.levels = levels


def levels_record_error(record):
    """Why Photoshop would refuse a levels record (DEFAULT_LEVELS_RECORD format), or None when it's valid."""
    try:
        i0, i1, o0, o1, g = record
    except (TypeError, ValueError):
        return f"expected [input black, input white, output black, output white, gamma], got {record!r}"
    if not (0 <= i0 <= 253 and 2 <= i1 <= 255 and i1 - i0 >= 2):
        return f"input levels {i0}-{i1}: black must be 0-253 and at least 2 below white"
    if not (0 <= o0 <= 255 and 0 <= o1 <= 255):
        return f"output levels {o0}-{o1} must be 0-255"
    if not 0.1 <= round(g, 2) <= 9.99:
        return f"gamma {g} must be 0.1-9.99"
    return None


def write_levels(layer, settings):
    """Apply {"master": record, "channels": [record, ...]} (see _levels_settings) to a LevelsLayer. Raises
    ValueError for values Photoshop refuses."""
    records = [settings.get("master", DEFAULT_LEVELS_RECORD)] + list(settings.get("channels", []))
    for r in records:
        error = levels_record_error(r)
        if error:
            raise ValueError(error)

    def record(r):
        return psapi.LevelsRecord(int(r[0]), int(r[1]), int(r[2]), int(r[3]), float(r[4]))
    try:
        layer.master = record(records[0])
        layer.channels = [record(r) for r in records[1:]]
    except (AttributeError, TypeError) as e:    # photoshopapi before 0.9.6 can only read levels layers
        raise RuntimeError("this photoshopapi version can't write levels") from e


def hue_saturation_error(settings):
    """Why Photoshop would refuse Hue/Saturation settings (_hue_sat_settings format), or None when they're valid."""
    try:
        values = [("colorization", settings["colorization"], 0), ("master", settings["master"], -100)]
        ranges = settings["ranges"]
        if len(ranges) != 6:
            return f"expected 6 hue ranges, got {len(ranges)}"
        for i, r in enumerate(ranges):
            if any(not 0 <= int(h) <= 359 for h in r[:4]):
                return f"the hues of range {i + 1} must be 0-359, got {r[:4]}"
            values.append((f"range {i + 1}", r[4:7], -100))
        for name, (h, s, l), s_min in values:
            if not -180 <= int(h) <= 180:
                return f"the {name} hue must be -180 to 180, got {h}"
            if not s_min <= int(s) <= 100:
                return f"the {name} saturation must be {s_min} to 100, got {s}"
            if not -100 <= int(l) <= 100:
                return f"the {name} lightness must be -100 to 100, got {l}"
    except (KeyError, TypeError, ValueError) as e:
        return f"malformed hue/saturation settings ({e})"
    return None


def write_hue_saturation(layer, settings):
    """Apply settings (_hue_sat_settings format) to a HueSaturationLayer. Raises ValueError for values Photoshop
    refuses."""
    error = hue_saturation_error(settings)
    if error:
        raise ValueError(error)

    def values(v):
        return psapi.HueSaturationValues(int(v[0]), int(v[1]), int(v[2]))
    try:
        layer.colorization = values(settings["colorization"])
        layer.master = values(settings["master"])
        layer.ranges = [psapi.HueSaturationRange(int(r[0]), int(r[1]), int(r[2]), int(r[3]), values(r[4:7]))
                        for r in settings["ranges"]]
        layer.colorize = bool(settings.get("colorize", False))
    except (AttributeError, TypeError) as e:          # read-only, without constructors, before 0.9.8
        raise RuntimeError("this photoshopapi version can't write hue/saturation (needs 0.9.8)") from e


# Photoshop's curves hold 2 to 19 points
MAX_CURVE_POINTS = 19


def curve_error(points):
    """Why Photoshop would refuse a curve ([[input, output], ...] in 0-255), or None when it's valid."""
    try:
        if not 2 <= len(points) <= MAX_CURVE_POINTS:
            return f"a curve holds 2 to {MAX_CURVE_POINTS} points, got {len(points)}"
        last = -1
        for x, y in points:
            if not (0 <= int(x) <= 255 and 0 <= int(y) <= 255):
                return f"curve points must be 0-255, got ({x}, {y})"
            if int(x) <= last:
                return "the inputs of a curve must increase"
            last = int(x)
    except (TypeError, ValueError) as e:
        return f"malformed curve ({e})"
    return None


def write_curves(layer, settings):
    """Apply {"master": points, "channels": [points, ...]} (_curves_settings format) to a CurvesLayer. Raises
    ValueError for curves Photoshop refuses."""
    curves = [settings.get("master") or [[0, 0], [255, 255]]] + list(settings.get("channels", []))
    for points in curves:
        error = curve_error(points)
        if error:
            raise ValueError(error)

    def curve(points):
        return [psapi.CurvePoint(int(x), int(y)) for x, y in points]
    try:
        layer.master = curve(curves[0])
        layer.channels = [curve(c) for c in curves[1:]]
    except (AttributeError, TypeError) as e:          # read-only, without constructors, before 0.9.8
        raise RuntimeError("this photoshopapi version can't write curves (needs 0.9.8)") from e


def write_effects(layer, edits):
    """Apply effect edits to a layer: {"<key>|<index>": {descriptor key: value, ...}} (layer_effects.edit's
    patches). Raises ValueError for a value photoshopapi can't set, LookupError for an effect the layer lacks."""
    if not hasattr(layer, "set_effect_values"):
        raise RuntimeError("this photoshopapi version can't edit effects (needs 0.9.8)")
    for name, values in edits.items():
        key, _, index = name.rpartition("|")
        index = int(index)
        patch = json.dumps(values)
        done = [layer.set_effect_values(key, index, patch)]
        # A file may hold a single instance both as the plain key and as the first of its list (see
        # set_effect_enabled)
        if index == 0 and key in _MULTI_EFFECT_KEYS:
            done.append(layer.set_effect_values(_MULTI_EFFECT_KEYS[key], 0, patch))
        elif index == 0:
            alias = next((multi for multi, single in _MULTI_EFFECT_KEYS.items() if single == key), None)
            if alias:
                done.append(layer.set_effect_values(alias, 0, patch))
        if not any(done):
            raise LookupError(f"'{layer.name}' has no effect '{key}' #{index}")


def _new_adjustment(psd_path, make_layer, above_layer_id, above_layer_path):
    """Create a layer with make_layer(bits) and write the PSD. Returns the new layer's id, unique in the file.

    The layer goes directly above the given layer (by id, else index path), in its group, or at the top of the
    file when none is given.
    """
    layered_file = psapi.LayeredFile.read(psd_path)
    bits = type(layered_file).__name__.rpartition("_")[2]          # "LayeredFile_8bit" -> "8bit"
    layer = make_layer(bits)

    layer.layer_id = max((l.layer_id for l in _iter_layers(layered_file.layers)), default=0) + 1

    reference = get_layer(layered_file, above_layer_id, above_layer_path) if (above_layer_id or above_layer_path) else None
    if reference is not None:
        layered_file.insert_layer_above(layer, reference)
    else:
        layered_file.insert_layer(layer, 0)

    new_id = layer.layer_id
    _write_psd(layered_file, psd_path)
    return new_id


def add_gradient_map(psd_path, settings=None, layer_name="Gradient Map", above_layer_id=0, above_layer_path=""):
    """Add a gradient map layer (black to white unless settings are given), see _new_adjustment."""
    def make(bits):
        # Construct with a valid default, then apply the settings the same way edits are
        default_stops = [psapi.GradientColorStop(0.0, (0, 0, 0)), psapi.GradientColorStop(1.0, (65535, 65535, 65535))]
        layer = getattr(psapi, f"GradientMapLayer_{bits}")(default_stops, layer_name=layer_name)
        write_gradient_map(layer, settings or DEFAULT_GRADIENT_MAP)
        return layer
    return _new_adjustment(psd_path, make, above_layer_id, above_layer_path)


def add_posterize(psd_path, levels=4, layer_name="Posterize", above_layer_id=0, above_layer_path=""):
    """Add a posterize layer, see _new_adjustment."""
    def make(bits):
        layer_class = getattr(psapi, f"PosterizeLayer_{bits}")
        try:
            return layer_class(levels=int(levels), layer_name=layer_name)
        except TypeError as e:          # photoshopapi before 0.9.4 can only read posterize layers
            raise RuntimeError("this photoshopapi version can't create posterize layers") from e
    return _new_adjustment(psd_path, make, above_layer_id, above_layer_path)


def add_levels(psd_path, settings=None, layer_name="Levels", above_layer_id=0, above_layer_path=""):
    """Add a levels layer (unchanged levels unless settings are given), see _new_adjustment."""
    def make(bits):
        layer_class = getattr(psapi, f"LevelsLayer_{bits}")
        try:
            layer = layer_class(layer_name=layer_name)
        except TypeError as e:          # photoshopapi before 0.9.6 can only read levels layers
            raise RuntimeError("this photoshopapi version can't create levels layers") from e
        if settings:
            write_levels(layer, settings)
        return layer
    return _new_adjustment(psd_path, make, above_layer_id, above_layer_path)


def add_hue_saturation(psd_path, settings=None, layer_name="Hue/Saturation", above_layer_id=0, above_layer_path=""):
    """Add a hue/saturation layer (changing nothing unless settings are given), see _new_adjustment."""
    def make(bits):
        layer_class = getattr(psapi, f"HueSaturationLayer_{bits}")
        try:
            layer = layer_class(layer_name=layer_name)
        except TypeError as e:          # photoshopapi before 0.9.8 can only read hue/saturation layers
            raise RuntimeError("this photoshopapi version can't create hue/saturation layers (needs 0.9.8)") from e
        if settings:
            write_hue_saturation(layer, settings)
        return layer
    return _new_adjustment(psd_path, make, above_layer_id, above_layer_path)


def add_curves(psd_path, settings=None, layer_name="Curves", above_layer_id=0, above_layer_path=""):
    """Add a curves layer (straight curves unless settings are given), see _new_adjustment."""
    def make(bits):
        layer_class = getattr(psapi, f"CurvesLayer_{bits}")
        try:
            layer = layer_class(layer_name=layer_name)
        except TypeError as e:          # photoshopapi before 0.9.8 can only read curves layers
            raise RuntimeError("this photoshopapi version can't create curves layers (needs 0.9.8)") from e
        if settings:
            write_curves(layer, settings)
        return layer
    return _new_adjustment(psd_path, make, above_layer_id, above_layer_path)


def _blocks(layer, kind):
    """{key: bytes} of the tagged blocks holding a block adjustment's settings (adjust_math.BLOCK_KEYS)."""
    keys = [adjust_math.BLOCK_KEYS[kind]] + (['CgEd'] if kind == 'brightness_contrast' else [])
    blocks = {}
    for key in keys:
        data = layer.tagged_block(key) if hasattr(layer, "tagged_block") else None
        if data is not None:
            blocks[key] = bytes(data)
    return blocks


def _fill_bounds(layer):
    """[x0, y0, x1, y1] a fill layer aligned with its layer is laid out in: its mask's rectangle when the mask hides
    what's outside it (a fill made over a selection), else None (the canvas)."""
    try:
        if not layer.has_mask() or int(getattr(layer, "mask_default_color", 255)) != 0:
            return None
        w, h = layer.mask_width, layer.mask_height          # methods in photoshopapi's binding
        w, h = int(w() if callable(w) else w), int(h() if callable(h) else h)
        if w <= 0 or h <= 0:
            return None
        cx, cy = layer.mask_position.x, layer.mask_position.y
        return [cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2]
    except Exception:
        return None


def write_adjustment(layer, kind, settings):
    """Write a block adjustment's or fill's settings (adjust_math's format) to its layer's tagged blocks. Its other
    descriptor values are kept. A fill's stored pixels are left as they are: Photoshop draws fills anew from their
    settings when it opens the file."""
    if not hasattr(layer, "set_tagged_block"):
        raise RuntimeError("this photoshopapi version can't write these settings (needs 0.9.9)")
    for key, data in adjust_math.encode(kind, settings, _blocks(layer, kind)).items():
        if data is None:
            if layer.tagged_block(key) is not None:
                layer.remove_tagged_block(key)
        else:
            layer.set_tagged_block(key, data)


def add_block_adjustment(psd_path, kind, settings=None, layer_name="", above_layer_id=0, above_layer_path=""):
    """Add an Invert, Threshold, Brightness/Contrast, Exposure, Color Balance or Black & White adjustment or a Solid
    Color or Gradient Fill layer (Photoshop's defaults unless settings are given), see _new_adjustment."""
    if kind not in adjust_math.BLOCK_KEYS:
        raise ValueError(f"Unknown adjustment '{kind}'")
    settings = settings if settings is not None else adjust_math.defaults(kind)

    def make(bits):
        blocks = adjust_math.encode(kind, settings)
        key = adjust_math.BLOCK_KEYS[kind]
        layer_class = getattr(psapi, f"AdjustmentLayer_{bits}")
        try:
            layer = layer_class(key, blocks[key], layer_name=layer_name or BLOCK_ADJUSTMENT_NAMES[kind])
        except TypeError as e:          # before the fork's 0.9.9 adjustment layers could only be read
            raise RuntimeError("this photoshopapi version can't create these layers (needs 0.9.9)") from e
        for other, data in blocks.items():
            if other != key and data is not None:
                layer.set_tagged_block(other, data)
        return layer
    return _new_adjustment(psd_path, make, above_layer_id, above_layer_path)


def _adjustment_info(layer):
    """(adjustment type name, decoded settings or None) of an adjustment layer."""
    kind = str(getattr(layer, 'adjustment_type', '')).rpartition('.')[2]
    if isinstance(layer, _HUE_SAT_LAYERS):
        return kind, _hue_sat_settings(layer)
    if isinstance(layer, _CURVES_LAYERS):
        return kind, _curves_settings(layer)
    if isinstance(layer, _GRADIENT_MAP_LAYERS):
        return kind, _gradient_map_settings(layer)
    if isinstance(layer, _POSTERIZE_LAYERS):
        return kind, {"levels": int(layer.levels)}
    if isinstance(layer, _LEVELS_LAYERS):
        return kind, _levels_settings(layer)
    if kind in adjust_math.BLOCK_KEYS:
        settings = adjust_math.decode(kind, _blocks(layer, kind))
        if settings is not None and kind == 'gradient_fill':
            settings["layer_bounds"] = _fill_bounds(layer)       # derived: not written back
        return kind, settings
    return kind, None


def _pixel_layer_type(layer):
    """LAYER for image layers, TEXT or SHAPE (read only, see STORED_PIXEL_TYPES) for the rest."""
    if isinstance(layer, _TEXT_LAYERS):
        return "TEXT"
    if isinstance(layer, _IMAGE_LAYERS) or not hasattr(layer, "stored_image_data"):
        return "LAYER"
    return "SHAPE"          # vector shapes (vscg/vsms blocks) and anything else photoshopapi keeps unparsed


_VECTOR_MASK_KEYS = ("vmsk", "vsms")
_FILL_KEYS = ("SoCo", "GdFl", "PtFl")


def _is_shape_fill(layer):
    """A fill layer cut out by a vector mask, as Photoshop's shape tools make them: drawn from the pixels Photoshop
    stored (a SHAPE), as the add-on doesn't draw vector masks."""
    try:
        return (any(layer.tagged_block(k) is not None for k in _VECTOR_MASK_KEYS)
                and any(layer.tagged_block(k) is not None for k in _FILL_KEYS))
    except Exception:
        return False


def _has_stored_pixels(layer):
    try:
        return any(a.size for a in layer.stored_image_data().values())
    except Exception:
        return False


def _gradient_curve(layer):
    """The bezier curve kept in a gradient map layer's XMP ({"curve", "fitted"}, see layer_xmp), or None."""
    try:
        return layer_xmp.read_gradient_curve(layer.xmp_metadata)
    except Exception as e:      # an older photoshopapi without xmp_metadata, or a block it can't decode
        print(f"BPSD: Could not read the XMP of '{layer.name}': {e}")
        return None


def write_gradient_curve(layer, curve):
    """Keep a gradient curve ({"curve", "fitted"}) in the layer's XMP. A packet that can't be merged is left
    alone with a warning: the gradient itself still saves, the curve stays in the .blend."""
    try:
        layer.xmp_metadata = layer_xmp.write_gradient_curve(layer.xmp_metadata, curve.get("curve"), curve.get("fitted"))
        return True
    except Exception as e:
        print(f"BPSD: Could not keep the gradient curve in the XMP of '{layer.name}': {e}")
        return False


def _mask_is_blank(layer):
    """A mask with no pixels and a white default masks nothing.

    Photoshop gives every new adjustment layer one of these. Checks the bounds
    only, so no mask data is read.
    """
    try:
        w, h = layer.mask_width, layer.mask_height
        w = w() if callable(w) else w
        h = h() if callable(h) else h
        return (w == 0 or h == 0) and layer.mask_default_color == 255
    except Exception:
        return False


# What Blender knows about a file it has just written with _edit, so reconnecting after a layer stack edit needn't
# read it back: normcase(path) -> {"stat": (mtime_ns, size), "tree": read_file's result, "empty": {(layer_id, is_mask)}
# of layers made empty since}. Good only while the file on disk is still that one.
_written = {}
_new_empty = set()          # filled by an edit's change(), collected by _edit
EMPTY_DIGEST = "empty"


def _stat_key(path):
    try:
        st = os.stat(path)
        return st.st_mtime_ns, st.st_size
    except OSError:
        return None


def _written_entry(path):
    entry = _written.get(os.path.normcase(os.path.abspath(path)))
    if entry is not None and entry["stat"] == _stat_key(path):
        return entry
    return None


# A file connect_psd read, for its pixel reads to use instead of reading it again: (path key, stat, LayeredFile).
# Kept only while connect_psd runs (release_open).
_open = None


def release_open():
    global _open
    _open = None


def _opened(path):
    """The file connect_psd already read, if it is still the one on disk; else read it."""
    if _open is not None and _open[0] == os.path.normcase(os.path.abspath(path)) and _open[1] == _stat_key(path):
        return _open[2]
    return psapi.LayeredFile.read(path)


def read_file(path, keep_open=False):
    """keep_open: hold on to the file for read_all_layers until release_open().

    The result is kept like an edit's (_written), so the same file isn't parsed twice and the next edit can reuse
    its layers' effects."""
    global _open
    entry = _written_entry(path)
    if entry is not None:
        return copy.deepcopy(entry["tree"])
    try:
        stat = _stat_key(path)
        layered_file = psapi.LayeredFile.read(path)
        same = stat is not None and stat == _stat_key(path)
        if keep_open and same:
            _open = (os.path.normcase(os.path.abspath(path)), stat, layered_file)
        tree = _structure(layered_file)
        if same:
            _written[os.path.normcase(os.path.abspath(path))] = {"stat": stat, "tree": copy.deepcopy(tree),
                                                                  "empty": set()}
        return tree
    except Exception as e:
        print(f"BPSD Engine Error (Read Structure): {e}")
        return [], 0, 0


def _walk(tree):
    for node in tree:
        yield node
        yield from _walk(node["children"])


def _structure(layered_file, reuse=None):
    """read_file's result for an open file: ([layer tree], width, height).

    reuse: {layer ID: node} of a tree parsed before, whose effects and adjustment settings are taken as they are for
    the same layers: photoshopapi serialises a layer's effects anew for every look (~0.4 ms a layer), and a layer
    stack edit changes neither."""
    def parse_layer_structure(layer, current_index_path="", child_index=0, parent_visible=True):
        layer_name = layer.name
        index_path = f"{current_index_path}/{child_index}" if current_index_path else str(child_index)

        is_group = False
        adjustment_type, adjustment_data = "", None
        gradient_curve = None

        match layer:
            case psapi.GroupLayer_8bit():
                layer_type = "GROUP"
                is_group = True
            case psapi.AdjustmentLayer_8bit():
                layer_type = "SHAPE" if _is_shape_fill(layer) else "ADJUSTMENT"
            case psapi.SmartObjectLayer_8bit():
                layer_type = "SMART"
            case psapi.Layer_8bit():
                layer_type = _pixel_layer_type(layer)
            case _:
                layer_type = "UNKNOWN"

        prior = reuse.get(layer.layer_id) if reuse and layer.layer_id > 0 else None
        if prior is not None and prior["layer_type"] == layer_type and "stored_pixels" in prior:
            effects = copy.deepcopy(prior["effects"])
            adjustment_type, adjustment_data = prior["adjustment_type"], prior["adjustment_data"]
            gradient_curve = copy.deepcopy(prior["gradient_curve"])
            stored_pixels = prior["stored_pixels"]
        else:
            effects = layer_effects.read(layer)
            if layer_type == "ADJUSTMENT":
                adjustment_type, adjustment_data = _adjustment_info(layer)
                if isinstance(layer, _GRADIENT_MAP_LAYERS):
                    gradient_curve = _gradient_curve(layer)
            stored_pixels = _has_stored_pixels(layer) if layer_type in STORED_PIXEL_TYPES else True

        has_mask = layer.has_mask()

        if layer_name == "":
            layer_type = "UNKNOWN"
            layer_name = "UNKNOWN"

        node = {
            "name": layer_name,
            "path": index_path,
            "layer_type": layer_type,
            "has_mask": has_mask,
            "mask_disabled": bool(has_mask and getattr(layer, 'mask_disabled', False)),
            "mask_blank": bool(has_mask and _mask_is_blank(layer)),
            "is_clipping_mask": layer.clipping_mask,
            "is_visible": layer.is_visible,
            "hidden_by_parent": not parent_visible,
            "layer_id" : layer.layer_id,
            "blend_mode": str(layer.blend_mode).replace("BlendMode.", "").strip(),
            "opacity": layer.opacity,
            # Fill: the layer's own pixels only, effects excluded
            "fill_opacity": float(getattr(layer, 'fill', 1.0)),
            "effects": effects,
            "adjustment_type": adjustment_type,
            "adjustment_data": adjustment_data,
            "gradient_curve": gradient_curve,
            # Text and shape layers without the pixels Photoshop renders for them are drawn transparent
            "stored_pixels": stored_pixels,
            "lock_flags": int(getattr(layer, "lock_flags", 0)),
            # Photoshop's open / closed state of a group in the Layers panel
            "is_collapsed": bool(is_group and getattr(layer, "is_collapsed", False)),
            "children": []
        }

        # if layer_type == "LAYER":
            # print(f"Layer {layer_name} has compression {str(layer.compression)}")

        if is_group:
            is_effectively_visible = parent_visible and layer.is_visible

            for i, child in enumerate(layer.layers):
                node["children"].append(parse_layer_structure(child, index_path, i, is_effectively_visible))

        return node

    structure = []

    for i, layer in enumerate(layered_file.layers):
        structure.append(parse_layer_structure(layer, "", i, True))

    return structure, layered_file.width, layered_file.height


def get_layer_by_index_path(layered_file, index_path):
    indices = [int(i) for i in index_path.split("/")]
    current_layers = layered_file.layers

    layer = None
    for idx in indices:
        if idx < len(current_layers):
            layer = current_layers[idx]
            if hasattr(layer, 'layers'):
                current_layers = layer.layers
        else:
            return None

    return layer

def get_layer(layered_file, layer_id=0, layer_path=""):
    if layer_id and layer_id > 0:
        def search(layers):
            for layer in layers:
                if hasattr(layer, 'layer_id') and layer.layer_id == layer_id:
                    return layer
                if hasattr(layer, 'layers'):
                    found = search(layer.layers)
                    if found: return found
            return None

        found_layer = search(layered_file.layers)
        if found_layer:
            return found_layer

    if layer_path:
        return get_layer_by_index_path(layered_file, layer_path)

    return None


def calculate_union_bounds(layer_x, layer_y, layer_w, layer_h, canvas_w, canvas_h):
    c_x, c_y = 0, 0

    u_x = min(layer_x, c_x)
    u_y = min(layer_y, c_y)
    u_r = max(layer_x + layer_w, c_x + canvas_w)
    u_b = max(layer_y + layer_h, c_y + canvas_h)

    u_w = int(u_r - u_x)
    u_h = int(u_b - u_y)

    offset_l_x = int(layer_x - u_x)
    offset_l_y = int(layer_y - u_y)

    offset_c_x = int(c_x - u_x)
    offset_c_y = int(c_y - u_y)

    return (u_x, u_y, u_w, u_h), (offset_l_x, offset_l_y), (offset_c_x, offset_c_y)

# --- READ LOGIC ---

def paste_to_canvas(canvas, source_arr, canvas_w, canvas_h, offset_x, offset_y):
    src_h, src_w = source_arr.shape

    dst_x1 = max(0, offset_x)
    dst_y1 = max(0, offset_y)
    dst_x2 = min(canvas_w, offset_x + src_w)
    dst_y2 = min(canvas_h, offset_y + src_h)

    src_x1 = dst_x1 - offset_x
    src_y1 = dst_y1 - offset_y
    src_x2 = src_x1 + (dst_x2 - dst_x1)
    src_y2 = src_y1 + (dst_y2 - dst_y1)

    if dst_x2 > dst_x1 and dst_y2 > dst_y1:
        canvas[dst_y1:dst_y2, dst_x1:dst_x2] = source_arr[src_y1:src_y2, src_x1:src_x2]

def _source_digest(header, arrays):
    """Fingerprint of a layer's raw channel data plus whatever places it on the
    canvas. A hex string because ID properties only hold signed 32-bit ints."""
    crc = zlib.crc32(header.encode())
    for arr in arrays:
        crc = zlib.crc32(np.ascontiguousarray(arr), crc)
    return f"{crc:08x}"

def _to_blender_pixels(channels, target_w, target_h):
    """Four (H, W) canvases, top-left origin -> flat float32 RGBA, bottom-left.

    None for a channel means fully opaque. Fills one preallocated buffer: the
    old stack / astype / divide / flatten chain made three full-size float
    copies per layer (~800MB at 4096^2).
    """
    out = np.empty((target_h, target_w, 4), dtype=np.float32)
    for i, ch in enumerate(channels):
        if ch is None:
            out[:, :, i] = 1.0
        else:
            np.divide(ch[::-1], 255.0, out=out[:, :, i], dtype=np.float32)
    return out.reshape(-1)

class PNG:
    """A layer as the bytes of an 8-bit RGBA PNG file, for a new image to pack as it is (see read_all_layers)."""
    __slots__ = ("data",)

    def __init__(self, data):
        self.data = data


class _Canvas:
    """A layer's four (H, W) uint8 canvases, top row first; None for a channel means opaque."""
    __slots__ = ("channels",)

    def __init__(self, channels):
        self.channels = channels


PNG_LEVEL = 3       # zlib level: 6 made the noisiest layers 4x slower for 10% less


def _png_bytes(channels, w, h):
    """PNG file bytes of four (H, W) uint8 canvases (None: 255), every row Sub-filtered.

    Packing an image makes Blender encode it, one at a time: ~100-200 ms per 2048 px layer, most of a first load.
    zlib lets go of the GIL, so read_all_layers encodes these on several threads."""
    rgba = np.empty((h, w, 4), np.uint8)
    for i, ch in enumerate(channels):
        if ch is None:
            rgba[:, :, i] = 255
        else:
            rgba[:, :, i] = ch
    row = rgba.reshape(h, w * 4)
    raw = np.empty((h, w * 4 + 1), np.uint8)
    raw[:, 0] = 1                                           # Sub: each byte minus the pixel's to its left
    raw[:, 1:5] = row[:, :4]
    np.subtract(row[:, 4:], row[:, :-4], out=raw[:, 5:])    # uint8 wraps around, as the filter wants

    def chunk(tag, body):
        return struct.pack(">I", len(body)) + tag + body + struct.pack(">I", zlib.crc32(tag + body) & 0xffffffff)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, PNG_LEVEL)) + chunk(b"IEND", b""))


def _result(channels, target_w, target_h, as_png):
    if as_png and all(ch is None or ch.dtype == np.uint8 for ch in channels):
        return _Canvas(channels)
    return _to_blender_pixels(channels, target_w, target_h)


def _read_layer_internal(layered_file, layer_path, target_w, target_h, fetch_mask, layer_id=0, known_digest=None,
                         as_png=False):
    """Returns (pixels, digest).

    pixels is None when the layer is missing, and UNCHANGED when its source
    data still matches known_digest - checking costs a CRC over data already
    in memory, far less than rebuilding, uploading and repacking the image.
    as_png: a _Canvas instead of Blender's float pixels, when the layer is 8-bit.
    """
    layer = get_layer(layered_file, layer_id, layer_path)
    if not layer: return None, None

    # --- MASK PATH ---
    if fetch_mask:
        mask_bg = getattr(layer, 'mask_default_color', 255)

        try:
            mask_arr = layer.mask
        except:
            mask_arr = None

        has_mask_data = mask_arr is not None and mask_arr.size > 0

        header = f"mask|{target_w}x{target_h}|{mask_bg}"
        if has_mask_data:
            header += f"|{mask_arr.shape}|{layer.mask_position.x},{layer.mask_position.y}"
        digest = _source_digest(header, [mask_arr] if has_mask_data else [])
        if digest == known_digest:
            return UNCHANGED, digest

        canvas = np.full((target_h, target_w), mask_bg, dtype=np.uint8)

        if has_mask_data:
            mh, mw = mask_arr.shape
            center_x = layer.mask_position.x
            center_y = layer.mask_position.y
            mask_left = int(center_x - (mw / 2))
            mask_top = int(center_y - (mh / 2))

            paste_to_canvas(canvas, mask_arr, target_w, target_h, mask_left, mask_top)

        return _result([canvas, canvas, canvas, None], target_w, target_h, as_png), digest

    # --- COLOR PATH ---
    else:
        try:
            # Text and shape layers: the pixels Photoshop stored, see STORED_PIXEL_TYPES
            planar_data = layer.get_image_data() if hasattr(layer, "get_image_data") else layer.stored_image_data()
        except ValueError as e:
            # A masked layer whose pixels were cleared: Photoshop writes empty
            # pixel channels, and photoshopapi sizes them from the mask's bounds
            # and refuses ("...expected these to sum up to 0..."). Read it as
            # the empty layer it is; anything else is a real error.
            if layer.has_mask() and "sum up to 0" in str(e):
                planar_data = {}
            else:
                raise

        if not planar_data:
            digest = _source_digest(f"empty|{target_w}x{target_h}", [])
            if digest == known_digest:
                return UNCHANGED, digest
            if as_png:
                zero = np.zeros((target_h, target_w), np.uint8)
                return _Canvas([zero, zero, zero, zero]), digest
            return np.zeros(target_w * target_h * 4, dtype=np.float32), digest

        keys = sorted(planar_data.keys())
        header = (f"color|{target_w}x{target_h}|{layer.width}x{layer.height}"
                  f"|{layer.center_x},{layer.center_y}|{keys}")
        digest = _source_digest(header, [planar_data[k] for k in keys])
        if digest == known_digest:
            return UNCHANGED, digest

        first_key = next(iter(planar_data))
        dtype = planar_data[first_key].dtype

        c_r = np.zeros((target_h, target_w), dtype=dtype)
        c_g = np.zeros((target_h, target_w), dtype=dtype)
        c_b = np.zeros((target_h, target_w), dtype=dtype)
        c_a = np.zeros((target_h, target_w), dtype=dtype)

        l_w = layer.width
        l_h = layer.height
        layer_left = int(layer.center_x - (l_w / 2))
        layer_top = int(layer.center_y - (l_h / 2))

        if 0 in planar_data: paste_to_canvas(c_r, planar_data[0], target_w, target_h, layer_left, layer_top)
        if 1 in planar_data: paste_to_canvas(c_g, planar_data[1], target_w, target_h, layer_left, layer_top)
        if 2 in planar_data: paste_to_canvas(c_b, planar_data[2], target_w, target_h, layer_left, layer_top)

        if -1 in planar_data:
            paste_to_canvas(c_a, planar_data[-1], target_w, target_h, layer_left, layer_top)
        else:
            fill_val = 1.0
            if np.issubdtype(dtype, np.integer):
                fill_val = np.iinfo(dtype).max

            opaque_block = np.full((l_h, l_w), fill_val, dtype=dtype)
            paste_to_canvas(c_a, opaque_block, target_w, target_h, layer_left, layer_top)

        return _result([c_r, c_g, c_b, c_a], target_w, target_h, as_png), digest


def read_layer(psd_path, layer_path, target_w, target_h, fetch_mask=False, layer_id=0):
    """Returns (pixels, width, height, digest); pixels is None on failure."""
    try:
        layered_file = psapi.LayeredFile.read(psd_path)
        flat_data, digest = _read_layer_internal(layered_file, layer_path, target_w, target_h, fetch_mask, layer_id)
        if flat_data is None: return None, 0, 0, None
        return flat_data, target_w, target_h, digest
    except Exception as e:
        print(f"BPSD Read Error: {e}")
        return None, 0, 0, None

def read_all_layers(psd_path, requests):
    """Yield (request, pixels, digest) for each layer that could be read.

    A generator so each float buffer can be handed to Blender and dropped
    before the next one is built: collecting them all first held ~270MB per
    4096^2 layer at once. pixels is UNCHANGED when the request's known_digest
    still matches. A layer that fails to read is skipped rather than failing
    the whole batch.

    A request with 'png' set gets a PNG instead of float pixels when the layer is 8-bit: for a new image, which
    packs it as it is. Those are encoded on a few threads while the next layers are read.
    """
    # Layers Blender made empty and hasn't saved pixels to since need no reading
    entry = _written_entry(psd_path)
    empty = entry["empty"] if entry else set()
    rest = []
    for req in requests:
        if (req.get('layer_id', 0), bool(req['is_mask'])) in empty and not req['is_mask']:
            w, h = int(req['width']), int(req['height'])
            if req.get('known_digest') == EMPTY_DIGEST:
                yield req, UNCHANGED, EMPTY_DIGEST
            elif req.get('png'):
                zero = np.zeros((h, w), np.uint8)
                yield req, PNG(_png_bytes([zero, zero, zero, zero], w, h)), EMPTY_DIGEST
            else:
                yield req, np.zeros(w * h * 4, np.float32), EMPTY_DIGEST
        else:
            rest.append(req)
    if not rest:
        return

    try:
        layered_file = _opened(psd_path)
    except Exception as e:
        print(f"BPSD Batch Read Error: {e}")
        return

    workers = min(16, os.cpu_count() or 4)
    pool = ThreadPoolExecutor(max_workers=workers) if any(r.get('png') for r in rest) else None
    pending = deque()           # (request, future, digest), at most 2 per thread: each holds a canvas

    def finished(entry):
        req, future, digest = entry
        try:
            return req, PNG(future.result()), digest
        except Exception as e:
            print(f"BPSD PNG Error ({req['layer_path']}): {e}")
            return None

    try:
        for req in rest:
            try:
                pixels, digest = _read_layer_internal(
                    layered_file, req['layer_path'], req['width'], req['height'],
                    req['is_mask'], req.get('layer_id', 0), req.get('known_digest'), as_png=bool(req.get('png')))
            except Exception as e:
                print(f"BPSD Read Error ({req['layer_path']}): {e}")
                continue

            if isinstance(pixels, _Canvas):
                pending.append((req, pool.submit(_png_bytes, pixels.channels, int(req['width']), int(req['height'])),
                                digest))
                while len(pending) > 2 * workers:
                    done = finished(pending.popleft())
                    if done:
                        yield done
            elif pixels is not None:
                yield req, pixels, digest
        while pending:
            done = finished(pending.popleft())
            if done:
                yield done
    finally:
        if pool is not None:
            pool.shutdown(wait=True, cancel_futures=True)


# --- WRITE LOGIC ---

def _prepare_blender_pixels(blender_pixels, width, height):
    # asarray so an already-float32 buffer from foreach_get isn't copied again
    pixels = np.asarray(blender_pixels, dtype=np.float32).reshape((height, width, 4))
    pixels = np.flipud(pixels)
    return (pixels * 255).astype(np.uint8)

def _write_mask(layer, pixels, canvas_w, canvas_h):
    try:
        mask_data = pixels[:, :, 0] # Red Channel as Mask
        layer.mask = mask_data
        layer.mask_position = psapi.geometry.Point2D(canvas_w / 2, canvas_h / 2)
        return True
    except Exception as e:
        print(f"BPSD Mask Write Error: {e}")
        return False

def _write_color_channels(layer, pixels, canvas_w, canvas_h):
    planar_data = layer.get_image_data()

    b_data = {
        0: pixels[:, :, 0],
        1: pixels[:, :, 1],
        2: pixels[:, :, 2],
        -1: pixels[:, :, 3]
    }

    if not planar_data:
        layer.set_image_data(b_data, width=canvas_w, height=canvas_h)
        layer.center_x = canvas_w / 2
        layer.center_y = canvas_h / 2
        return True

    l_w = layer.width
    l_h = layer.height
    l_x = int(layer.center_x - (l_w / 2))
    l_y = int(layer.center_y - (l_h / 2))

    (u_x, u_y, u_w, u_h), (offset_l_x, offset_l_y), (offset_c_x, offset_c_y) = calculate_union_bounds(
        l_x, l_y, l_w, l_h, canvas_w, canvas_h
    )

    new_planar_data = {}
    all_channels = set(planar_data.keys()) | set(b_data.keys())
    valid_channels = {k for k in all_channels if k >= -1}

    dtype = np.uint8
    if planar_data:
        dtype = next(iter(planar_data.values())).dtype

    for ch in valid_channels:
        union_arr = np.zeros((u_h, u_w), dtype=dtype)

        if ch in planar_data:
            old_arr = planar_data[ch]
            h, w = old_arr.shape
            if h <= u_h and w <= u_w:
                union_arr[offset_l_y:offset_l_y+h, offset_l_x:offset_l_x+w] = old_arr

        if ch in b_data:
            new_arr = b_data[ch]
            if new_arr.dtype != dtype:
                new_arr = new_arr.astype(dtype)

            union_arr[offset_c_y:offset_c_y+canvas_h, offset_c_x:offset_c_x+canvas_w] = new_arr

        new_planar_data[ch] = union_arr

    try:
        layer.set_image_data(new_planar_data, width=u_w, height=u_h)
        layer.center_x = u_x + (u_w / 2)
        layer.center_y = u_y + (u_h / 2)
        return True
    except Exception as e:
        print(f"BPSD Write Union Error: {e}")
        return False

def write_to_layered_file(layered_file, layer_path, blender_pixels, canvas_w, canvas_h, is_mask, layer_id=0, blend_mode=None, opacity=None, gradient=None, gradient_curve=None, posterize=None, levels=None, visible=None, hue_saturation=None, curves=None, effects=None, adjustment=None, lock_transparency=None):
    layer = get_layer(layered_file, layer_id, layer_path)
    if not layer:
        print(f"Can't save {layer_path} (ID: {layer_id}) ?")
        return False

    if visible is not None:
        layer.is_visible = bool(visible)

    if lock_transparency is not None:
        if not hasattr(layer, "lock_flags"):
            raise ValueError("this photoshopapi version can't lock layers (needs 0.9.9)")
        flags = int(layer.lock_flags)
        layer.lock_flags = (flags | LOCK_TRANSPARENCY) if lock_transparency else (flags & ~LOCK_TRANSPARENCY)

    if adjustment is not None:
        # (kind, settings) of an Invert ... Gradient Fill layer, see adjust_math
        kind, settings = adjustment
        if str(getattr(layer, 'adjustment_type', '')).rpartition('.')[2] != kind:
            raise ValueError(f"Can't write {kind} settings to '{layer.name}', it is not a {kind} layer")
        try:
            write_adjustment(layer, kind, settings)
        except Exception as e:
            raise ValueError(f"Could not write the settings of '{layer.name}': {e}") from e

    if gradient is not None:
        # Raised, not returned, so write_all_layers abandons the whole batch and the edit stays unsaved
        if not isinstance(layer, _GRADIENT_MAP_LAYERS):
            raise ValueError(f"Can't write a gradient to '{layer.name}', it is not a gradient map layer")
        try:
            write_gradient_map(layer, gradient)
        except Exception as e:
            raise ValueError(f"Could not write the gradient of '{layer.name}': {e}") from e
        if gradient_curve:
            write_gradient_curve(layer, gradient_curve)

    if posterize is not None:
        if not isinstance(layer, _POSTERIZE_LAYERS):
            raise ValueError(f"Can't write posterize levels to '{layer.name}', it is not a posterize layer")
        try:
            write_posterize(layer, posterize)
        except Exception as e:
            raise ValueError(f"Could not write the posterize levels of '{layer.name}': {e}") from e

    if levels is not None:
        if not isinstance(layer, _LEVELS_LAYERS):
            raise ValueError(f"Can't write levels to '{layer.name}', it is not a levels layer")
        try:
            write_levels(layer, levels)
        except Exception as e:
            raise ValueError(f"Could not write the levels of '{layer.name}': {e}") from e

    if hue_saturation is not None:
        if not isinstance(layer, _HUE_SAT_LAYERS):
            raise ValueError(f"Can't write hue/saturation to '{layer.name}', it is not a hue/saturation layer")
        try:
            write_hue_saturation(layer, hue_saturation)
        except Exception as e:
            raise ValueError(f"Could not write the hue/saturation of '{layer.name}': {e}") from e

    if curves is not None:
        if not isinstance(layer, _CURVES_LAYERS):
            raise ValueError(f"Can't write curves to '{layer.name}', it is not a curves layer")
        try:
            write_curves(layer, curves)
        except Exception as e:
            raise ValueError(f"Could not write the curves of '{layer.name}': {e}") from e

    if effects:
        try:
            write_effects(layer, effects)
        except Exception as e:
            raise ValueError(f"Could not write the layer style of '{layer.name}': {e}") from e

    if blend_mode:
        # euuoghghghh
        BM = type(layer.blend_mode)
        
        mode_map = {
            'NORMAL': BM.normal,
            'DISSOLVE': BM.dissolve,
            'DARKERCOLOR': BM.darkercolor,
            'LIGHTERCOLOR': BM.lightercolor,
            'HARDMIX': BM.hardmix,
            'PASSTHROUGH': BM.passthrough,
            'MULTIPLY': BM.multiply,
            'SCREEN': BM.screen,
            'OVERLAY': BM.overlay,
            'DARKEN': BM.darken,
            'LIGHTEN': BM.lighten,
            'COLORDODGE': BM.colordodge,
            'COLORBURN': BM.colorburn,
            'LINEARBURN': BM.linearburn,
            'LINEARDODGE': BM.lineardodge,
            'SOFTLIGHT': BM.softlight,
            'HARDLIGHT': BM.hardlight,
            'VIVIDLIGHT': BM.vividlight,
            'LINEARLIGHT': BM.linearlight,
            'PINLIGHT': BM.pinlight,
            'DIFFERENCE': BM.difference,
            'EXCLUSION': BM.exclusion,
            'SUBTRACT': BM.subtract,
            'DIVIDE': BM.divide,
            'HUE': BM.hue,
            'SATURATION': BM.saturation,
            'COLOR': BM.color,
            'LUMINOSITY': BM.luminosity,
        }
        target_val = mode_map.get(blend_mode, BM.normal)
        layer.blend_mode = target_val

    if opacity is not None:
        layer.opacity = min(max(float(opacity), 0.0), 1.0)

    if blender_pixels is not None:
        pixels = _prepare_blender_pixels(blender_pixels, canvas_w, canvas_h)

        if is_mask:
            return _write_mask(layer, pixels, canvas_w, canvas_h)
        else:
            return _write_color_channels(layer, pixels, canvas_w, canvas_h)
            
    return True

def _write_psd(layered_file, psd_path, picture=None):
    """Write to a sibling temp file, then swap it into place. picture: the merged image and thumbnail to put in
    (merged_image.bake); without one the file keeps those it has.

    photoshopapi writes in place, so a crash or a full disk mid-write left a
    truncated PSD - the user's artwork. The temp name keeps the real extension
    because photoshopapi refuses anything but .psd/.psb.
    """
    root, ext = os.path.splitext(psd_path)
    tmp = f"{root}.bpsd-tmp{ext}"
    try:
        layered_file.write(tmp)
        for write in ((lambda: merged_image.bake(tmp, *picture, old_path=psd_path)) if picture is not None else None,
                      (lambda: merged_image.carry(tmp, psd_path)) if os.path.exists(psd_path) else None):
            if write is not None:
                try:
                    write()
                    break
                except Exception as e:
                    print(f"BPSD: the PSD's merged image could not be written: {e}")
        _swap_in(tmp, psd_path)
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


def write_merged(psd_path, pixels, thumbnail):
    """Replace only the merged image and thumbnail of a PSD."""
    root, ext = os.path.splitext(psd_path)
    tmp = f"{root}.bpsd-tmp{ext}"
    entry = _written_entry(psd_path)
    try:
        shutil.copyfile(psd_path, tmp)
        merged_image.bake(tmp, pixels, thumbnail)
        _swap_in(tmp, psd_path)
        if entry is not None:
            entry["stat"] = _stat_key(psd_path)         # the layers are the same
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def _swap_in(tmp, psd_path):
    try:
        os.replace(tmp, psd_path)
    except OSError as e:
        # Windows refuses to replace a file another process has open
        # without delete sharing. Copying over it is the old in-place
        # write; write() itself cannot be retried, it invalidates the file.
        print(f"BPSD: could not swap in {tmp} ({e}); copying over instead")
        if before_overwrite is not None:
            before_overwrite(psd_path)
        shutil.copyfile(tmp, psd_path)
    if after_write is not None:
        after_write(psd_path)


def write_all_layers(psd_path, updates, canvas_w, canvas_h, picture=None):
    try:
        layered_file = psapi.LayeredFile.read(psd_path)
        count = 0
        for data in updates:
            w = data.get('width', canvas_w)
            h = data.get('height', canvas_h)
            pix = data.get('pixels')
            
            if write_to_layered_file(layered_file, data['layer_path'], pix,
                                   w, h, data['is_mask'], data.get('layer_id', 0),
                                   blend_mode=data.get('blend_mode'),
                                   opacity=data.get('opacity'),
                                   gradient=data.get('gradient'),
                                   gradient_curve=data.get('gradient_curve'),
                                   posterize=data.get('posterize'),
                                   levels=data.get('levels'),
                                   visible=data.get('visible'),
                                   hue_saturation=data.get('hue_saturation'),
                                   curves=data.get('curves'),
                                   effects=data.get('effects'),
                                   adjustment=data.get('adjustment'),
                                   lock_transparency=data.get('lock_transparency')):
                count += 1

        if count > 0:
            _write_psd(layered_file, psd_path, picture)
            return True
        return False

    except Exception as e:
        print(f"BPSD Batch Save Error: {e}")
        return False

def write_layer(psd_path, layer_path, blender_pixels, width, height, is_mask=False, layer_id=0):
    update = {
        'layer_path': layer_path,
        'pixels': blender_pixels,
        'width': width,
        'height': height,
        'is_mask': is_mask,
        'layer_id': layer_id
    }
    return write_all_layers(psd_path, [update], width, height)

def create_psd(path, width, height, bits="8bit", fill="TRANSPARENT"):
    """Write a new RGB PSD with one layer, "Layer 1": transparent, or filled with fill "WHITE" / "BLACK".

    The layer gets ID 1: photoshopapi leaves new layers at 0 until Photoshop saves the file, and the node preview
    tells layers apart by ID. Raises on failure.
    """
    document = getattr(psapi, f"LayeredFile_{bits}")(psapi.enum.ColorMode.rgb, width, height)
    value = {"WHITE": 1.0, "BLACK": 0.0}.get(fill)
    color = _from_unit(np.full((height, width), value if value is not None else 0.0), bits)
    alpha = _from_unit(np.full((height, width), 1.0 if value is not None else 0.0), bits)
    channels = {0: color, 1: color.copy(), 2: color.copy(), -1: alpha}
    layer = getattr(psapi, f"ImageLayer_{bits}")(channels, "Layer 1", width=width, height=height)
    # Despite its docs ("0 indicates the layer is centered"), photoshopapi
    # leaves a new layer centred on the canvas origin, half off-canvas.
    layer.center_x = width / 2
    layer.center_y = height / 2
    layer.layer_id = 1
    document.add_layer(layer)
    pixels = np.zeros((height, width, 4), np.float32)
    if value is not None:
        pixels[..., :3], pixels[..., 3] = value, 1.0
    _write_psd(document, path, (pixels, None) if bits in ("8bit", "16bit") else None)

def rename_layer(psd_path, layer_id, new_name):
    try:
        layered_file = psapi.LayeredFile.read(psd_path)

        def find_and_rename(layer, target_id, new_name):
            if layer.layer_id == target_id:
                layer.name = new_name
                return True

            if hasattr(layer, 'layers'):
                for child in layer.layers:
                    if find_and_rename(child, target_id, new_name):
                        return True
            return False

        for layer in layered_file.layers:
            if find_and_rename(layer, layer_id, new_name):
                _write_psd(layered_file, psd_path)
                return True

        return False
    except Exception as e:
        print(f"BPSD Rename Layer Error: {e}")
        return False

def set_layer_visibility(psd_path, layer_id, is_visible):
    try:
        layered_file = psapi.LayeredFile.read(psd_path)

        def find_and_set_visibility(layer, target_id, visible):
            if layer.layer_id == target_id:
                layer.is_visible = visible
                return True

            if hasattr(layer, 'layers'):
                for child in layer.layers:
                    if find_and_set_visibility(child, target_id, visible):
                        return True
            return False

        for layer in layered_file.layers:
            if find_and_set_visibility(layer, layer_id, is_visible):
                _write_psd(layered_file, psd_path)
                return True

        return False
    except Exception as e:
        print(f"BPSD Set Visibility Error: {e}")
        return False

def set_clipping_mask(psd_path, layer_id, is_clipping):
    try:
        layered_file = psapi.LayeredFile.read(psd_path)

        def find_and_set_clipping(layer, target_id, clipping):
            if layer.layer_id == target_id:
                layer.clipping_mask = clipping
                return True

            if hasattr(layer, 'layers'):
                for child in layer.layers:
                    if find_and_set_clipping(child, target_id, clipping):
                        return True
            return False

        for layer in layered_file.layers:
            if find_and_set_clipping(layer, layer_id, is_clipping):
                _write_psd(layered_file, psd_path)
                return True

        return False
    except Exception as e:
        print(f"BPSD Set Clipping Mask Error: {e}")
        return False


# --- Layer structure edits ----------------------------------------------------------------------------------------
# Each reads the PSD, changes it with photoshopapi and writes it back (see _write_psd). Layers are found by id, else
# by index path, as get_layer does. Errors are raised for the operator to report.

_GROUP_LAYERS = _layer_classes("GroupLayer")

# Effect list keys in an 'lmfx' block and the key of their first instance in the 'lfx2' block Photoshop writes next
# to it, so switching one instance off switches it off in both
_MULTI_EFFECT_KEYS = {"dropShadowMulti": "DrSh", "innerShadowMulti": "IrSh", "solidFillMulti": "SoFi",
                      "gradientFillMulti": "GrFl", "frameFXMulti": "FrFX"}


def bits_of(layered_file):
    """"8bit", "16bit" or "32bit"."""
    return type(layered_file).__name__.rpartition("_")[2]


def _depth(bits):
    """(dtype, value of white) of a bit depth's channels."""
    return {"8bit": (np.uint8, 255), "16bit": (np.uint16, 65535), "32bit": (np.float32, 1.0)}[bits]


def _from_unit(values, bits):
    """0-1 floats as channel values of the bit depth."""
    dtype, white = _depth(bits)
    values = np.clip(np.asarray(values, dtype=np.float32), 0.0, 1.0) * white
    if dtype != np.float32:
        values = np.rint(values)
    return values.astype(dtype)


def next_layer_id(layered_file):
    return max((l.layer_id for l in _iter_layers(layered_file.layers)), default=0) + 1


def _find(layered_file, layer_id=0, layer_path=""):
    """(layer, parent group or None, index among the parent's layers, index path), by id, else index path."""
    def walk(layers, parent, prefix, by_id):
        for i, layer in enumerate(layers):
            path = f"{prefix}/{i}" if prefix else str(i)
            if (by_id and layer.layer_id == layer_id) or (not by_id and path == layer_path):
                return layer, parent, i, path
            if isinstance(layer, _GROUP_LAYERS):
                found = walk(layer.layers, layer, path, by_id)
                if found:
                    return found
        return None
    found = None
    if layer_id and layer_id > 0:
        found = walk(layered_file.layers, None, "", True)
    if found is None and layer_path:
        found = walk(layered_file.layers, None, "", False)
    return found or (None, None, -1, "")


def _locate(layered_file, layer_id=0, layer_path=""):
    """(layer, parent group or None for the top level, index among the parent's layers), by id, else index path.
    (None, None, -1) when there is no such layer."""
    return _find(layered_file, layer_id, layer_path)[:3]


def _require(layered_file, layer_id, layer_path):
    layer, parent, index = _locate(layered_file, layer_id, layer_path)
    if layer is None:
        raise LookupError("the layer is no longer in the PSD")
    return layer, parent, index


def _siblings(layered_file, parent):
    return list(parent.layers) if parent is not None else list(layered_file.layers)


def _edit(psd_path, change, reuse=True):
    """Read the PSD, run change(layered_file) and write the file if it returns a result other than None.

    Keeps the written file's layer tree (see _written), parsed before writing: write() leaves the file unusable.
    reuse: the layers' effects and adjustment settings are as the last parse found them (False for an edit of
    those)."""
    previous = _written_entry(psd_path)
    layered_file = psapi.LayeredFile.read(psd_path)
    _new_empty.clear()
    result = change(layered_file)
    if result is not None:
        try:
            known = {n["layer_id"]: n for n in _walk(previous["tree"][0])} if previous and reuse else None
            tree = _structure(layered_file, known)
        except Exception as e:
            print(f"BPSD: could not keep the layer tree, it is read back instead: {e}")
            tree = None
        empty = (previous["empty"] if previous else set()) | _new_empty
        _write_psd(layered_file, psd_path)
        key = os.path.normcase(os.path.abspath(psd_path))
        stat = _stat_key(psd_path)
        if tree is not None and stat is not None:
            _written[key] = {"stat": stat, "tree": tree, "empty": empty}
        else:
            _written.pop(key, None)
    _new_empty.clear()
    return result


def move_layer_step(psd_path, layer_id, layer_path, up, expanded_group_ids=()):
    """Move a layer one step up or down the way Photoshop's Bring Forward / Send Backward does: past the next layer,
    into an expanded group next to it (its bottom going up, its top going down), and out of its group at the group's
    edge. Returns False when it can't move any further (the file is left alone)."""
    def change(layered_file):
        layer, parent, index = _require(layered_file, layer_id, layer_path)
        siblings = _siblings(layered_file, parent)
        other_index = index - 1 if up else index + 1
        if 0 <= other_index < len(siblings):
            other = siblings[other_index]
            if isinstance(other, _GROUP_LAYERS) and other.layer_id and other.layer_id in expanded_group_ids:
                layered_file.insert_layer(layer, len(other.layers) if up else 0, other)
            elif up:
                layered_file.insert_layer_above(layer, other)
            else:
                layered_file.insert_layer_below(layer, other)
            return True
        if parent is None:
            return None
        if up:
            layered_file.insert_layer_above(layer, parent)
        else:
            layered_file.insert_layer_below(layer, parent)
        return True
    return bool(_edit(psd_path, change))


def _place_new(layered_file, layer, above_layer_id, above_layer_path, into_group):
    """Insert a new layer above the reference layer (at the top of it when it is a group and into_group), at the top
    of the file without one. Returns the layer that ends up directly above it, None if none."""
    reference, parent, index = _locate(layered_file, above_layer_id, above_layer_path) \
        if (above_layer_id or above_layer_path) else (None, None, -1)
    if reference is None:
        layered_file.insert_layer(layer, 0)
        return None
    if into_group and isinstance(reference, _GROUP_LAYERS):
        layered_file.insert_layer(layer, 0, reference)
        return None
    siblings = _siblings(layered_file, parent)
    layered_file.insert_layer_above(layer, reference)
    return siblings[index - 1] if index > 0 else None


def add_layer(psd_path, kind="LAYER", name="Layer 1", above_layer_id=0, above_layer_path="", into_group=False):
    """Add an empty pixel layer (kind "LAYER") or group ("GROUP") above the given layer, see _place_new. A pixel layer
    put between a clipped layer and what it clips to is clipped too, as in Photoshop. Returns the new layer's id."""
    def change(layered_file):
        bits = bits_of(layered_file)
        w, h = layered_file.width, layered_file.height
        if kind == "GROUP":
            layer = getattr(psapi, f"GroupLayer_{bits}")(layer_name=name, is_collapsed=False)
        else:
            dtype, _ = _depth(bits)
            channels = {c: np.zeros((h, w), dtype) for c in (0, 1, 2, -1)}
            layer = getattr(psapi, f"ImageLayer_{bits}")(channels, name, width=w, height=h)
            layer.center_x, layer.center_y = w / 2, h / 2
        layer.layer_id = next_layer_id(layered_file)
        above = _place_new(layered_file, layer, above_layer_id, above_layer_path, into_group)
        if kind != "GROUP" and above is not None and above.clipping_mask:
            layer.clipping_mask = True
        if kind != "GROUP":
            _new_empty.add((layer.layer_id, False))     # loads as a blank image, without reading the file
        return layer.layer_id
    return _edit(psd_path, change)


def delete_layer(psd_path, layer_id, layer_path):
    def change(layered_file):
        layer, _, _ = _require(layered_file, layer_id, layer_path)
        layered_file.remove_layer(layer)
        return True
    return _edit(psd_path, change)


def group_layer(psd_path, layer_id, layer_path, name="Group 1"):
    """Put a layer in a new group in its place (Photoshop's Group Layers). Returns the group's id."""
    def change(layered_file):
        layer, _, _ = _require(layered_file, layer_id, layer_path)
        group = getattr(psapi, f"GroupLayer_{bits_of(layered_file)}")(layer_name=name, is_collapsed=False)
        group.layer_id = next_layer_id(layered_file)
        layered_file.insert_layer_above(group, layer)
        layered_file.insert_layer(layer, 0, group)
        return group.layer_id
    return _edit(psd_path, change)


def ungroup(psd_path, group_id, group_path):
    """Move a group's layers out in its place and delete the group (Photoshop's Ungroup Layers). Returns the id of
    the layer that was its top one, 0 when it was empty."""
    def change(layered_file):
        group, _, _ = _require(layered_file, group_id, group_path)
        if not isinstance(group, _GROUP_LAYERS):
            raise ValueError(f"'{group.name}' is not a group")
        children = list(group.layers)
        for child in children:          # each lands right above the group: the order is kept
            layered_file.insert_layer_above(child, group)
        layered_file.remove_layer(group)
        return children[0].layer_id if children else 0
    return _edit(psd_path, change)


def move_to_group(psd_path, layer_id, layer_path, group_id=0, group_path=""):
    """Move a layer to the top of a group, or with no group out to the top level, right above the top level group
    it was in. Returns False when it is already there."""
    def change(layered_file):
        layer, parent, index = _require(layered_file, layer_id, layer_path)
        if not (group_id or group_path):
            if parent is None:
                return None
            path = _find(layered_file, layer_id, layer_path)[3]
            top = layered_file.layers[int(path.split("/")[0])]       # the top level group it is in
            layered_file.insert_layer_above(layer, top)
            return True
        group, _, _ = _require(layered_file, group_id, group_path)
        if not isinstance(group, _GROUP_LAYERS):
            raise ValueError(f"'{group.name}' is not a group")
        if parent is not None and parent.layer_id == group.layer_id and index == 0:
            return None
        layered_file.insert_layer(layer, 0, group)     # ValueError for the layer itself or a group inside it
        return True
    return bool(_edit(psd_path, change))


def duplicate_layer(psd_path, layer_id, layer_path):
    """Photoshop's Duplicate Layer: a copy named "<name> copy" right above the layer (a group with all it holds),
    with new ids. Returns the copy's id."""
    def change(layered_file):
        layer, _, _ = _require(layered_file, layer_id, layer_path)
        # A second read of the file is a copy of every layer, independent of the one being edited
        duplicate, _, _ = _require(psapi.LayeredFile.read(psd_path), layer_id, layer_path)
        next_id = next_layer_id(layered_file)
        for item in _iter_layers([duplicate]):
            item.layer_id = next_id
            next_id += 1
        duplicate.name = f"{layer.name} copy"
        layered_file.insert_layer_above(duplicate, layer)
        return duplicate.layer_id
    return _edit(psd_path, change)


def merge_down(psd_path, upper_id, upper_path, lower_id, lower_path, pixels):
    """Photoshop's Merge Down once Blender has drawn the result: pixels (canvas sized float RGBA, Blender's row
    order) become the lower layer's, which keeps its name, blend mode, fill, mask and style and goes to 100%
    opacity (it was drawn in), and the upper layer is deleted. Returns the lower layer's id."""
    def change(layered_file):
        upper, _, _ = _require(layered_file, upper_id, upper_path)
        lower, _, _ = _require(layered_file, lower_id, lower_path)
        w, h = layered_file.width, layered_file.height
        if not _write_color_channels(lower, _prepare_blender_pixels(pixels, w, h), w, h):
            raise RuntimeError(f"could not write the pixels of '{lower.name}'")
        lower.opacity = 1.0
        layered_file.remove_layer(upper)
        return lower.layer_id
    return _edit(psd_path, change)


def apply_mask(psd_path, layer_id, layer_path, pixels):
    """Photoshop's Apply Layer Mask once Blender has multiplied it into the layer: pixels (canvas sized float RGBA,
    Blender's row order) replace the layer's and its mask is deleted."""
    def change(layered_file):
        layer, _, _ = _require(layered_file, layer_id, layer_path)
        if not hasattr(layer, "remove_mask"):
            raise RuntimeError("this photoshopapi version can't delete masks (needs 0.9.7)")
        w, h = layered_file.width, layered_file.height
        if not _write_color_channels(layer, _prepare_blender_pixels(pixels, w, h), w, h):
            raise RuntimeError(f"could not write the pixels of '{layer.name}'")
        layer.remove_mask()
        return True
    return _edit(psd_path, change)


def set_layer_mask(psd_path, layer_id, layer_path, mask, default_color=255):
    """Give a layer a pixel mask: mask is a canvas sized 0-1 array, top row first. None deletes the mask.
    default_color is the mask's value outside its pixels, 0-255."""
    def change(layered_file):
        layer, _, _ = _require(layered_file, layer_id, layer_path)
        if mask is None:
            if not hasattr(layer, "remove_mask"):
                raise RuntimeError("this photoshopapi version can't delete masks (needs 0.9.7)")
            layer.remove_mask()
            return True
        bits = bits_of(layered_file)
        h, w = mask.shape
        layer.mask = _from_unit(mask, bits)
        layer.mask_position = psapi.geometry.Point2D(w / 2, h / 2)
        layer.mask_default_color = int(default_color)
        layer.mask_disabled = False
        return True
    return _edit(psd_path, change)


def invert_mask(psd_path, layer_id, layer_path):
    """Photoshop's Invert on a layer mask: its pixels and the value it has outside them."""
    def change(layered_file):
        layer, _, _ = _require(layered_file, layer_id, layer_path)
        if not layer.has_mask():
            raise LookupError(f"'{layer.name}' has no layer mask")
        _, white = _depth(bits_of(layered_file))
        data = layer.mask
        if data is not None and data.size > 0:
            position = layer.mask_position
            layer.mask = (white - data).astype(data.dtype)
            layer.mask_position = position
        layer.mask_default_color = 255 - int(layer.mask_default_color)
        return True
    return _edit(psd_path, change)


def set_mask_enabled(psd_path, layer_id, layer_path, enabled):
    """Switch a layer mask off (Photoshop's Disable Layer Mask) or on again."""
    def change(layered_file):
        layer, _, _ = _require(layered_file, layer_id, layer_path)
        if not layer.has_mask():
            raise LookupError(f"'{layer.name}' has no layer mask")
        layer.mask_disabled = not enabled
        return True
    return _edit(psd_path, change)


def set_effect_enabled(psd_path, layer_id, layer_path, key, index, enabled):
    """Switch one effect of a layer's style on or off. key and index as layer_effects.decode lists them."""
    def change(layered_file):
        layer, _, _ = _require(layered_file, layer_id, layer_path)
        if not hasattr(layer, "set_effect_enabled"):
            raise RuntimeError("this photoshopapi version can't switch effects (needs 0.9.7)")
        done = [layer.set_effect_enabled(key, index, bool(enabled))]
        if index == 0 and key in _MULTI_EFFECT_KEYS:
            done.append(layer.set_effect_enabled(_MULTI_EFFECT_KEYS[key], 0, bool(enabled)))
        if not any(done):
            raise LookupError(f"'{layer.name}' has no effect '{key}'")
        return True
    return _edit(psd_path, change, reuse=False)


def _style_blocks(layer):
    """{key: bytes} of a layer's style blocks (layer_style.BLOCK_KEYS)."""
    if not hasattr(layer, "tagged_block"):
        raise RuntimeError("this photoshopapi version can't add or remove effects (needs 0.9.9)")
    return {key: bytes(data) for key in layer_style.BLOCK_KEYS if (data := layer.tagged_block(key)) is not None}


def _set_blocks(layer, blocks):
    for key, data in blocks.items():
        if data is None:
            layer.remove_tagged_block(key)
        else:
            layer.set_tagged_block(key, data)


def add_effect(psd_path, layer_id, layer_path, kind):
    """Add an effect (one of layer_style.KINDS) with Photoshop's default settings to a layer's style, after the
    effects it has; a layer without a style gets one."""
    def change(layered_file):
        layer, _, _ = _require(layered_file, layer_id, layer_path)
        _set_blocks(layer, layer_style.add(_style_blocks(layer), kind))
        return True
    return _edit(psd_path, change, reuse=False)


def remove_effect(psd_path, layer_id, layer_path, key, index):
    """Take one effect out of a layer's style (key and index as layer_effects.decode lists them), the whole style
    when it was the last."""
    def change(layered_file):
        layer, _, _ = _require(layered_file, layer_id, layer_path)
        _set_blocks(layer, layer_style.remove(_style_blocks(layer), key, index))
        return True
    return _edit(psd_path, change, reuse=False)


def clear_style(psd_path, layer_id, layer_path):
    """Remove a layer's whole style (Photoshop's Clear Layer Style)."""
    def change(layered_file):
        layer, _, _ = _require(layered_file, layer_id, layer_path)
        if not _style_blocks(layer):
            return None
        _set_blocks(layer, layer_style.clear())
        return True
    return _edit(psd_path, change, reuse=False)


def set_effects_visible(psd_path, layer_id, layer_path, visible):
    """Show or hide a layer's whole style, keeping the effects' own switches."""
    def change(layered_file):
        layer, _, _ = _require(layered_file, layer_id, layer_path)
        if not hasattr(layer, "set_effects_visible"):
            raise RuntimeError("this photoshopapi version can't switch effects (needs 0.9.7)")
        if not layer.set_effects_visible(bool(visible)):
            raise LookupError(f"'{layer.name}' has no layer style")
        return True
    return _edit(psd_path, change, reuse=False)
