import numpy as np
import photoshopapi as psapi


def _enum_name(value):
    # "GradientMethod.perceptual" -> "perceptual"
    return str(value).split(".")[-1].strip()


def read_gradient_map(layer):
    """Decode the settings of a GradientMapLayer into plain python data (json serializable).

    Color stops in RGB get a "color" of floats from 0 to 1 (sRGB, as stored by Photoshop). Stops in any other
    color space keep their raw 16-bit components in "components" along with the photoshop "color_space" id.
    """
    color_stops = []
    for stop in layer.color_stops:
        entry = {
            "location": stop.location,
            "midpoint": stop.midpoint,
            "color_space": stop.color_space,
        }
        if stop.color_space == 0:
            entry["color"] = [c / 65535.0 for c in stop.color[:3]]
        else:
            entry["components"] = list(stop.color)
        color_stops.append(entry)

    return {
        "name": layer.gradient_name,
        "method": _enum_name(layer.method),
        "reversed": layer.reversed,
        "dithered": layer.dithered,
        "smoothness": layer.smoothness,
        "is_noise": layer.is_noise,
        "color_stops": color_stops,
        "transparency_stops": [
            {"location": s.location, "midpoint": s.midpoint, "opacity": s.opacity}
            for s in layer.transparency_stops
        ],
    }


GRADIENT_METHODS = ("classic", "perceptual", "linear", "smooth")

DEFAULT_GRADIENT = {
    "name": "",
    "method": "classic",
    "reversed": False,
    "dithered": False,
    "smoothness": 1.0,
    "is_noise": False,
    "color_stops": [
        {"location": 0.0, "midpoint": 0.5, "color_space": 0, "color": [0.0, 0.0, 0.0]},
        {"location": 1.0, "midpoint": 0.5, "color_space": 0, "color": [1.0, 1.0, 1.0]},
    ],
    "transparency_stops": [
        {"location": 0.0, "midpoint": 0.5, "opacity": 1.0},
        {"location": 1.0, "midpoint": 0.5, "opacity": 1.0},
    ],
}


def _color_stop_from_dict(stop):
    location = float(stop["location"])
    midpoint = float(stop.get("midpoint", 0.5))
    color_space = int(stop.get("color_space", 0))
    if "color" in stop and color_space == 0:
        color = tuple(int(round(min(max(float(c), 0.0), 1.0) * 65535)) for c in stop["color"][:3])
    elif "components" in stop:
        color = tuple(int(c) for c in stop["components"])
    else:
        raise ValueError(f"Gradient color stop at {location} has neither an RGB 'color' nor raw 'components'")
    return psapi.GradientColorStop(location, color, midpoint, color_space)


def write_gradient_map(layer, gradient):
    """Apply gradient settings (in the format returned by read_gradient_map) to a GradientMapLayer.

    Keys other than the stops are optional and leave the current value alone when missing. Raises ValueError for
    data Photoshop can't take (noise gradients, fewer than 2 color stops, unknown methods).
    """
    if gradient.get("is_noise"):
        raise ValueError("Noise gradients can't be written, only stop based ones")
    method = gradient.get("method")
    if method is not None and method not in GRADIENT_METHODS:
        raise ValueError(f"Unknown gradient method '{method}', expected one of {GRADIENT_METHODS}")

    color_stops = [_color_stop_from_dict(s) for s in gradient["color_stops"]]
    transparency_stops = [
        psapi.GradientTransparencyStop(float(s["location"]), float(s.get("opacity", 1.0)), float(s.get("midpoint", 0.5)))
        for s in gradient.get("transparency_stops", [])
    ]

    # Everything that can fail is checked above or here, before the first assignment, so a failure leaves the layer as is
    if len(color_stops) < 2:
        raise ValueError(f"A gradient needs at least 2 color stops, got {len(color_stops)}")
    layer.color_stops = color_stops
    layer.transparency_stops = transparency_stops
    if method is not None:
        layer.method = getattr(psapi.enum.GradientMethod, method)
    if "name" in gradient:
        layer.gradient_name = str(gradient["name"])
    if "reversed" in gradient:
        layer.reversed = bool(gradient["reversed"])
    if "dithered" in gradient:
        layer.dithered = bool(gradient["dithered"])
    if "smoothness" in gradient:
        layer.smoothness = float(gradient["smoothness"])


def _bit_suffix(layered_file):
    # "LayeredFile_16bit" -> "16bit"
    return type(layered_file).__name__.rsplit("_", 1)[-1]


def _iter_layers(layers):
    for layer in layers:
        yield layer
        if hasattr(layer, "layers"):
            yield from _iter_layers(layer.layers)


def add_gradient_map(psd_path, gradient=None, layer_name="Gradient Map", above_layer_id=0, above_layer_path=""):
    """Create a gradient map layer in the PSD and write the file.

    The layer goes directly above the given layer (found by id first, then by index path, in the same group), or at
    the top of the file when none is given. Returns the new layer's id, which is unique in the file.
    """
    layered_file = psapi.LayeredFile.read(psd_path)
    gradient = gradient or DEFAULT_GRADIENT

    layer_class = getattr(psapi, f"GradientMapLayer_{_bit_suffix(layered_file)}")
    # Start from a valid default and apply the settings through the same path as edits
    layer = layer_class([psapi.GradientColorStop(0.0, (0, 0, 0)), psapi.GradientColorStop(1.0, (65535, 65535, 65535))],
                        layer_name=layer_name)
    write_gradient_map(layer, gradient)

    layer_id = max((l.layer_id for l in _iter_layers(layered_file.layers)), default=0) + 1
    layer.layer_id = layer_id

    reference = get_layer(layered_file, above_layer_id, above_layer_path) if (above_layer_id or above_layer_path) else None
    if reference is not None:
        layered_file.insert_layer_above(layer, reference)
    else:
        layered_file.insert_layer(layer, 0)

    layered_file.write(psd_path)
    return layer_id


def read_file(path):
    try:
        layered_file = psapi.LayeredFile.read(path)

        def parse_layer_structure(layer, current_index_path="", child_index=0, parent_visible=True):
            layer_name = layer.name
            index_path = f"{current_index_path}/{child_index}" if current_index_path else str(child_index)

            is_group = False
            adjustment_type = ""
            gradient = None

            match layer:
                case psapi.GroupLayer_8bit():
                    layer_type = "GROUP"
                    is_group = True
                case psapi.AdjustmentLayer_8bit():
                    layer_type = "ADJUSTMENT"
                    adjustment_type = _enum_name(layer.adjustment_type)
                    if isinstance(layer, psapi.GradientMapLayer_8bit):
                        try:
                            gradient = read_gradient_map(layer)
                        except Exception as e:
                            print(f"BPSD Engine: could not read gradient map '{layer_name}': {e}")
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
                "is_clipping_mask": layer.clipping_mask,
                "is_visible": layer.is_visible,
                "hidden_by_parent": not parent_visible,
                "layer_id" : layer.layer_id,
                "blend_mode": str(layer.blend_mode).replace("BlendMode.", "").strip(),
                "opacity": layer.opacity,
                "adjustment_type": adjustment_type,
                "gradient": gradient,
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

def _read_layer_internal(layered_file, layer_path, target_w, target_h, fetch_mask, layer_id=0):
    layer = get_layer(layered_file, layer_id, layer_path)
    if not layer: return None

    # --- MASK PATH ---
    if fetch_mask:
        mask_bg = getattr(layer, 'mask_default_color', 255)
        canvas = np.full((target_h, target_w), mask_bg, dtype=np.uint8)

        try:
            mask_arr = layer.mask
        except:
            mask_arr = None

        if mask_arr is not None and mask_arr.size > 0:
            mh, mw = mask_arr.shape
            center_x = layer.mask_position.x
            center_y = layer.mask_position.y
            mask_left = int(center_x - (mw / 2))
            mask_top = int(center_y - (mh / 2))

            paste_to_canvas(canvas, mask_arr, target_w, target_h, mask_left, mask_top)

        canvas = np.flipud(canvas)
        ones = np.full_like(canvas, 255)
        img_stack = np.stack([canvas, canvas, canvas, ones], axis=-1)
        return (img_stack.astype(np.float32) / 255.0).flatten()

    # --- COLOR PATH ---
    else:
        planar_data = layer.get_image_data()

        if not planar_data:
            return np.zeros(target_w * target_h * 4, dtype=np.float32)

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

        img_stack = np.stack([c_r, c_g, c_b, c_a], axis=-1)
        img_stack = np.flipud(img_stack)

        return (img_stack.astype(np.float32) / 255.0).flatten()


def read_layer(psd_path, layer_path, target_w, target_h, fetch_mask=False, layer_id=0):
    try:
        layered_file = psapi.LayeredFile.read(psd_path)
        flat_data = _read_layer_internal(layered_file, layer_path, target_w, target_h, fetch_mask, layer_id)
        if flat_data is None: return None, 0, 0
        return flat_data, target_w, target_h
    except Exception as e:
        print(f"BPSD Read Error: {e}")
        return None, 0, 0

def read_all_layers(psd_path, requests):
    results = {}
    try:
        layered_file = psapi.LayeredFile.read(psd_path)

        for req in requests:
            path = req['layer_path']
            layer_index = req.get('layer_index')
            w = req['width']
            h = req['height']
            mask = req['is_mask']
            layer_id = req.get('layer_id', 0)

            pixels = _read_layer_internal(layered_file, path, w, h, mask, layer_id)

            if pixels is not None:
                results[(layer_index, mask)] = pixels

        return results
    except Exception as e:
        print(f"BPSD Batch Read Error: {e}")
        return {}


# --- WRITE LOGIC ---

def _prepare_blender_pixels(blender_pixels, width, height):
    pixels = np.array(blender_pixels).reshape((height, width, 4))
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

def write_to_layered_file(layered_file, layer_path, blender_pixels, canvas_w, canvas_h, is_mask, layer_id=0, blend_mode=None, opacity=None, gradient=None):
    layer = get_layer(layered_file, layer_id, layer_path)
    if not layer:
        print(f"Can't save {layer_path} (ID: {layer_id}) ?")
        return False

    if gradient is not None:
        # Raised rather than returned so the whole batch is abandoned and the change stays marked unsaved
        if not isinstance(layer, (psapi.GradientMapLayer_8bit, psapi.GradientMapLayer_16bit, psapi.GradientMapLayer_32bit)):
            raise ValueError(f"Can't write a gradient to '{layer.name}', it is not a gradient map layer")
        try:
            write_gradient_map(layer, gradient)
        except Exception as e:
            raise ValueError(f"Could not write the gradient of '{layer.name}': {e}") from e

    if blend_mode:
        # euuoghghghh
        BM = type(layer.blend_mode)
        
        mode_map = {
            'NORMAL': BM.normal,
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
                                   gradient=data.get('gradient')):
                count += 1

        if count > 0:
            layered_file.write(psd_path)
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
