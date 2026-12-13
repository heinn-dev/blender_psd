import os
import shutil
import zlib
import numpy as np
import photoshopapi as psapi

from . import layer_xmp
from . import layer_effects

# Returned in place of pixels when a layer's source data still matches the
# digest the caller already has, so it can skip the upload and the repack.
UNCHANGED = object()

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
    return kind, None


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


def read_file(path):
    try:
        layered_file = psapi.LayeredFile.read(path)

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
                    layer_type = "ADJUSTMENT"
                    adjustment_type, adjustment_data = _adjustment_info(layer)
                    if isinstance(layer, _GRADIENT_MAP_LAYERS):
                        gradient_curve = _gradient_curve(layer)
                case psapi.SmartObjectLayer_8bit():
                    layer_type = "SMART"
                case psapi.Layer_8bit():
                    layer_type = "LAYER"
                case _:
                    layer_type = "UNKNOWN"

            has_mask = layer.has_mask()

            if layer_name == "":
                layer_type = "UNKNOWN"
                layer_name = "UNKNOWN"

            print(layer.blend_mode)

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
                "effects": layer_effects.read(layer),
                "adjustment_type": adjustment_type,
                "adjustment_data": adjustment_data,
                "gradient_curve": gradient_curve,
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

    except Exception as e:
        print(f"BPSD Engine Error (Read Structure): {e}")
        return [], 0, 0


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

def _read_layer_internal(layered_file, layer_path, target_w, target_h, fetch_mask, layer_id=0, known_digest=None):
    """Returns (pixels, digest).

    pixels is None when the layer is missing, and UNCHANGED when its source
    data still matches known_digest - checking costs a CRC over data already
    in memory, far less than rebuilding, uploading and repacking the image.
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

        return _to_blender_pixels([canvas, canvas, canvas, None], target_w, target_h), digest

    # --- COLOR PATH ---
    else:
        try:
            planar_data = layer.get_image_data()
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

        return _to_blender_pixels([c_r, c_g, c_b, c_a], target_w, target_h), digest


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
    """
    try:
        layered_file = psapi.LayeredFile.read(psd_path)
    except Exception as e:
        print(f"BPSD Batch Read Error: {e}")
        return

    for req in requests:
        try:
            pixels, digest = _read_layer_internal(
                layered_file, req['layer_path'], req['width'], req['height'],
                req['is_mask'], req.get('layer_id', 0), req.get('known_digest'))
        except Exception as e:
            print(f"BPSD Read Error ({req['layer_path']}): {e}")
            continue

        if pixels is not None:
            yield req, pixels, digest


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

def write_to_layered_file(layered_file, layer_path, blender_pixels, canvas_w, canvas_h, is_mask, layer_id=0, blend_mode=None, opacity=None, gradient=None, gradient_curve=None, posterize=None):
    layer = get_layer(layered_file, layer_id, layer_path)
    if not layer:
        print(f"Can't save {layer_path} (ID: {layer_id}) ?")
        return False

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

    # if opacity is not None:
        # layer.opacity = int(opacity * 255)

    if blender_pixels is not None:
        pixels = _prepare_blender_pixels(blender_pixels, canvas_w, canvas_h)

        if is_mask:
            return _write_mask(layer, pixels, canvas_w, canvas_h)
        else:
            return _write_color_channels(layer, pixels, canvas_w, canvas_h)
            
    return True

def _write_psd(layered_file, psd_path):
    """Write to a sibling temp file, then swap it into place.

    photoshopapi writes in place, so a crash or a full disk mid-write left a
    truncated PSD - the user's artwork. The temp name keeps the real extension
    because photoshopapi refuses anything but .psd/.psb.
    """
    root, ext = os.path.splitext(psd_path)
    tmp = f"{root}.bpsd-tmp{ext}"
    try:
        layered_file.write(tmp)
        try:
            os.replace(tmp, psd_path)
        except OSError as e:
            # Windows refuses to replace a file another process has open
            # without delete sharing. Copying over it is the old in-place
            # write; write() itself cannot be retried, it invalidates the file.
            print(f"BPSD: could not swap in {tmp} ({e}); copying over instead")
            shutil.copyfile(tmp, psd_path)
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass

def write_all_layers(psd_path, updates, canvas_w, canvas_h):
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
                                   posterize=data.get('posterize')):
                count += 1

        if count > 0:
            _write_psd(layered_file, psd_path)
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

def create_psd(path, width, height):
    try:
        color_mode = psapi.enum.ColorMode.rgb
        document = psapi.LayeredFile_8bit(color_mode, width, height)

        img_data = np.zeros((3, height, width), np.uint8)
        img_data[0] = 255
        img_data[1] = 255
        img_data[2] = 255

        img_layer = psapi.ImageLayer_8bit(img_data, "Layer 1", width=width, height=height)
        # Despite its docs ("0 indicates the layer is centered"), photoshopapi
        # leaves a new layer centred on the canvas origin, half off-canvas.
        img_layer.center_x = width / 2
        img_layer.center_y = height / 2
        document.add_layer(img_layer)

        document.write(path)
        return True
    except Exception as e:
        print(f"BPSD Create PSD Error: {e}")
        return False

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
