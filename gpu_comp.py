"""GPU compositing of the layer stack (the default; the add-on preference "GPU Compositing" switches back to the
shader node tree).

The node tree (node_ops) is one big material that EEVEE compiles again whenever the stack's shape changes: 1-4.7 s
of frozen viewport on 28-40-layer files, and OpenGL caps one material at ~30 textures. Here our own GLSL composites
the layers, with the node tree's maths (node_ops: _BLEND_FUNCS, _composite_body, _composite_normal_body,
_pass_through_body, _unpremultiply_body, the adjustment groups, the sRGB curves), into one float image
(".BPSD Composite <file>"), and the PSD node group only samples that image. Stack edits, visibility, opacity, blend
modes and adjustment settings then never change the shader: they composite again and write the result straight into
the image's GPU texture - every mip level, since EEVEE samples the small ones once the mesh is smaller on screen than
the image - then change a value in the node group so EEVEE draws again (it otherwise keeps showing its accumulated
frame). The image's CPU pixels follow a moment later (_sync_cpu, ~20 ms at 2048 px), and before renders and bakes,
for Cycles and anything that uploads the image again.

The composite is stored premultiplied and scene linear (decoded); the group divides by alpha. Compositing itself
happens in sRGB-encoded straight colour, like the node tree, at texel centres (texelFetch): layer images are
canvas-sized.

Adjustment layers recolour what is under them (a source of kind SRC_ADJUST: the backdrop's colour run through
adjust() in the shader): Curves and Gradient Map through a 1024-entry table made from node_ops' exact functions
(ps_curve, gradient_color), Levels evaluated exactly from node_ops.levels_constants (gammas above 1 start too
steeply for a table), Posterize and Hue/Saturation as GLSL ports of their node groups.

Layer effects use fx_preview's baked maps as they are: the effect pages ("BPSD Effects <psd> <n>") hold each part in
one channel within a rectangle, and every effect is a pass of a solid colour with that channel (windowed to the
rectangle) as coverage, in the order node_ops' fx_unit composites them.

Painting: the paint target (the selected layer or mask) keeps a texture node in the group ("Paint Target", mixed in
by the nudge value, ~0): Material-mode painting needs it as its paint slot. While a stroke is on, a PRE_VIEW draw
handler composites again before EEVEE draws, at most every 1/60 s, starting from a cached copy of what lies under
the painted layer's top-level unit.

Files the GPU can't composite keep the node tree (the sidebar says why): per-layer UV maps, layer images that aren't
canvas-sized.

A composite is described by a recipe (plan()): a JSON-able tree of passes naming the images, kept on the composite
image so a reopened .blend can run it again (generated pixels aren't saved with the file). Command-line renders run
it at load in background mode, after gpu.init().
"""
import json
import os
import threading
import time

import bpy
import numpy as np
from bpy.app.handlers import persistent

from . import adjust_math, node_ops, ui_ops, sync_prefs

try:
    import gpu
    from gpu_extras.batch import batch_for_shader
except Exception:          # no GPU module (some background builds)
    gpu = None

IMAGE_KEY = "bpsd_gpu_psd"          # on a composite image: the PSD it shows
KEEP_KEY = "bpsd_gpu_images"        # on PSD node groups of older files: ID pointers to the PSD's layer images
HOLDER_KEY = "bpsd_image_holder"    # on the node group that holds a PSD's images: the PSD's path (see keep_images)
RECIPE_KEY = "bpsd_gpu_recipe"      # on a composite image: the last recipe run into it (JSON)
TREE_KEY = "bpsd_gpu"               # on the PSD node group: built to sample the composite
NUDGE_KEY = "bpsd_gpu_nudge"        # on the group's Value node that makes EEVEE draw again
PAINT_KEY = "bpsd_gpu_paint"        # on the group's Paint Target texture node

# Tests: True or False in place of the preference
FORCE = None

STROKE_INTERVAL = 1.0 / 60.0
CPU_SYNC_DELAY = 0.4
LUT_SIZE = 1024

_MODES = list(node_ops._BLEND_FUNCS)            # the blend mode's number in the shader is its place here
LUMA = (0.2126, 0.7152, 0.0722)                 # Blender's colour -> float conversion (masks are grey anyway)
CHANNELS = "RGBA"
ZERO = (0.0, 0.0, 0.0, 0.0)

OP_UNIT, OP_CLIP, OP_CONTENT, OP_FADE, OP_OUTPUT, OP_UNPREMUL, OP_OPAQUE, OP_KEEP_ALPHA = range(8)
SRC_IMAGE, SRC_TEX, SRC_SOLID, SRC_ADJUST, SRC_IMAGE8, SRC_GRADIENT = range(6)
(ADJ_NONE, ADJ_CURVES, ADJ_GRADIENT, ADJ_POSTERIZE, ADJ_HUE_SAT, ADJ_COLORIZE, ADJ_LEVELS, ADJ_INVERT, ADJ_THRESHOLD,
 ADJ_EXPOSURE, ADJ_BW) = range(11)


# --- when -------------------------------------------------------------------------------------------------------

def available():
    """Whether GPU trees are built: interactive sessions (background scripts get the node tree)."""
    return gpu is not None and not bpy.app.background


_bg_ready = [None]


def can_run():
    """Whether a composite can run now: in the UI, or in background mode once gpu.init() worked (command-line
    renders of a .blend saved with GPU trees)."""
    if gpu is None:
        return False
    if not bpy.app.background:
        return True
    if _bg_ready[0] is None:
        try:
            gpu.init()
            _bg_ready[0] = True
        except Exception as e:
            # Already initialised (an EEVEE render started it) or no GPU: try drawing anyway
            try:
                gpu.types.GPUTexture((1, 1), format='RGBA8')
                _bg_ready[0] = True
            except Exception:
                print(f"BPSD: no GPU in background mode, composites stay empty: {e}")
                _bg_ready[0] = False
    return _bg_ready[0]


def enabled():
    if FORCE is not None:
        return bool(FORCE) and available()
    return sync_prefs.gpu_composite() and available()


def unsupported(props):
    """Why this file can't be composited on the GPU, or None."""
    w, h = props.psd_width, props.psd_height
    if w <= 0 or h <= 0:
        return "no canvas size"
    for index, item in enumerate(props.layer_list):
        if item.uv_override:
            return "per-layer UV maps"
        for is_mask in (False, True):
            img = ui_ops.find_loaded_image(props.active_psd_path, index, is_mask, item.layer_id)
            if img is not None and tuple(img.size) != (w, h):
                return "layers not canvas-sized"
    return None


def active(props):
    """Whether the PSD's node group should be the GPU composite's."""
    return bool(props.active_psd_path) and enabled() and unsupported(props) is None


def is_gpu_tree(ng):
    return ng is not None and bool(ng.get(TREE_KEY, False))


# --- the recipe -------------------------------------------------------------------------------------------------

def _mode(name):
    return _MODES.index(name) if name in _MODES else 0


def _encode(rgb):
    return [node_ops._srgb_encode(float(c)) for c in rgb]


def _image_source(props, index, item):
    if item.temp_channel_active:
        temp = bpy.data.images.get(f"Temp_LayerID_{item.layer_id}")
        if temp is not None:
            return {"img": temp.name}
    img = ui_ops.find_loaded_image(props.active_psd_path, index, False, item.layer_id)
    if img is not None:
        return {"img": img.name}
    if item.layer_type == 'ADJUSTMENT':
        # The sidebar's stand-in colour (linear), as the node tree's "Adj Color"
        return {"solid": [*_encode(item.adj_vis_color), float(item.adj_vis_alpha)]}
    return {"solid": [1.0, 1.0, 1.0, 1.0]}      # unloaded or unreadable: white, as the node tree's placeholder


def _mask_name(props, index, item):
    if not item.has_mask or not item.mask_enabled:
        return None
    img = ui_ops.find_loaded_image(props.active_psd_path, index, True, item.layer_id)
    if img is None:
        return None
    if item.mask_blank and not img.is_dirty and not node_ops.is_selected_mask(props, index):
        return None
    return img.name


def _shown(item, fx):
    """Whether the unit draws anything: effects are faded by opacity alone (Fill only fades the layer's pixels).
    Hidden units are left out: at opacity 0 every operation here returns its backdrop."""
    if fx is not None:
        return node_ops.effective_opacity(item) > 0.0
    return node_ops.effective_opacity(item) * node_ops.fill_opacity(item) > 0.0


# Adjustment settings being previewed (the gradient editor's drag): (psd path, layer id) -> (the layer's
# adjustment_data they were made against, settings). Dropped once the layer's data changes.
_previews = {}


def preview_adjustment(props, layer_id, settings):
    """Show settings for an adjustment layer without storing them (node_ops.update_*_preview). True if the PSD is
    GPU-composited."""
    ng = bpy.data.node_groups.get(ui_ops.get_psd_group_name(props.active_psd_path))
    if not is_gpu_tree(ng) or not settings:
        return False
    item = next((it for it in props.layer_list if it.layer_id == layer_id), None)
    if item is None:
        return False
    _previews[(props.active_psd_path, layer_id)] = (item.adjustment_data, settings)
    request(props)
    return True


class _Planner:
    """plan()'s walk over the layer list: units as node_ops._PSDBuilder.stack() and unit() build them."""

    def __init__(self, props, layout):
        self.props = props
        self.layout = layout
        self.path = props.active_psd_path

    def previewed(self, item, settings):
        preview = _previews.get((self.path, item.layer_id))
        if preview is not None:
            if preview[0] == item.adjustment_data:
                return preview[1]
            del _previews[(self.path, item.layer_id)]
        return settings

    def adjust(self, item):
        return {"adj": {"kind": item.adjustment_type, "s": self.previewed(item, node_ops.adjustment_settings(item))}}

    def content(self, index, item):
        """A unit's or clip's own pixels: an image, a solid colour, a gradient fill, an adjustment or a group's
        isolated stack. None if empty."""
        if item.layer_type == 'GROUP':
            units = self.stack(index)
            return {"stack": units} if units else None
        if node_ops.is_live_adjustment(item):
            return self.adjust(item)
        fill = node_ops.fill_settings(item)
        if fill is not None:
            fill = self.previewed(item, fill)
            if item.adjustment_type == 'solid_color':
                return {"solid": [*(float(c) for c in fill.get("color", (0.0, 0.0, 0.0))[:3]), 1.0]}
            return {"fill": {"s": fill, "w": int(self.props.psd_width), "h": int(self.props.psd_height)}}
        return _image_source(self.props, index, item)

    def fx(self, item):
        """The layer's effects as passes (see node_ops' fx_unit), or None if it has no baked parts."""
        from . import fx_preview
        key = fx_preview.layer_key(item)
        assign = self.layout.assign.get(key)
        if not assign:
            return None
        rects = self.layout.rects.get(key, {})
        maps = {}
        for part, (page, chans) in assign.items():
            rect = rects.get(part)
            if rect is not None:
                maps[part] = [{"page": page, "ch": CHANNELS.index(c), "rect": list(rect)} for c in chans]
        kinds = {}
        for fx_id, _, args in fx_preview.drawn_effects(self.props, item):
            kinds.setdefault(args[0].get("kind"), []).append((fx_id, args[0]))

        def op(m, part):
            if part.get("opacity", 0.0) <= 0.0:
                return None
            return {"map": m, "color": [float(c) for c in part.get("color", (0.0, 0.0, 0.0))[:3]],
                    "k": float(part["opacity"]), "mode": _mode(part.get("mode", 'NORMAL'))}

        def add(ops, m, part):
            o = op(m, part)
            if o is not None:
                ops.append(o)

        def layers(ops, kind, suffix=""):
            for fx_id, effect in reversed(kinds.get(kind, [])):
                m = maps.get(fx_id + suffix)
                if m is not None:
                    add(ops, m[0], effect)

        # Under the layer, drop shadows then outer glows. Outside they all go over the backdrop; under the layer only
        # the drop shadows it doesn't knock out. Inside: glows, shadows, the stroke's inside part, the bevel.
        outside, under, inside = [], [], []
        layers(outside, "drop_shadow")
        for fx_id, shadow in reversed(kinds.get("drop_shadow", [])):
            if fx_id in maps and not shadow.get("knocks_out", True):
                add(under, maps[fx_id][0], shadow)
        layers(outside, "outer_glow")
        layers(inside, "inner_glow")
        layers(inside, "inner_shadow")
        layers(inside, "stroke", ".in")
        layers(outside, "stroke", ".out")
        bevel = fx_preview.bevel_settings(self.props, item)
        if bevel is not None:
            for part, ops in (("in", inside), ("out", outside)):
                if part in maps and len(maps[part]) == 2:
                    hi, lo = maps[part]
                    add(ops, lo, bevel[0]["shadow"])
                    add(ops, hi, bevel[0]["highlight"])
        return {"outside": outside, "under": under, "inside": inside,
                "shape": maps["shape"][0] if "shape" in maps else None,
                "fill": float(node_ops.fill_opacity(item)), "fade": float(node_ops.effective_opacity(item)),
                "mode": _mode(node_ops.unit_blend_mode(item))}

    def unit(self, index, item, clips):
        """The unit of a layer with the layers clipped to it ((index, item) pairs), None if it draws nothing."""
        if node_ops.is_drawn_empty(item):
            return None                     # clipped layers included: nothing to clip to
        fx = self.fx(item)
        if not _shown(item, fx):
            return None
        k = node_ops.effective_opacity(item) * node_ops.fill_opacity(item)
        mask = _mask_name(self.props, index, item)
        if not node_ops.is_isolated(item, bool(clips)):
            inner = self.stack(index)
            if fx is not None and fx["shape"] is not None:
                return {"t": "pass", "stack": inner, "mask": mask, "k": k, "fx": fx}
            return {"t": "pass", "stack": inner, "mask": mask, "k": k} if inner else None
        src = self.content(index, item)
        if src is None:
            return None
        unit = {"t": "unit", "src": src, "mask": mask, "k": k, "mode": _mode(node_ops.unit_blend_mode(item)),
                "clips": []}
        if "adj" in src:
            unit["adj"] = True
        if fx is not None:
            unit["fx"] = fx
        for clip_index, clip in clips:
            c = self.clip(clip_index, clip)
            if c is not None:
                unit["clips"].append(c)
        return unit

    def clip(self, index, item):
        """A clipped layer's part of its base's unit, None if it draws nothing."""
        if node_ops.is_drawn_empty(item):
            return None
        fx = self.fx(item)
        if not _shown(item, fx):
            return None
        src = self.content(index, item)
        if src is None:
            return None
        c = {"src": src, "mask": _mask_name(self.props, index, item),
             "k": node_ops.effective_opacity(item) * node_ops.fill_opacity(item),
             "mode": _mode(node_ops.unit_blend_mode(item))}
        if fx is not None:
            c["fx"] = fx
        return c

    def stack(self, parent_index):
        """The units of parent_index's children, bottom up."""
        layers = self.props.layer_list
        units = []
        for index, item in reversed(node_ops.get_immediate_children(layers, parent_index)):
            if item.is_clipping_mask and units:
                units[-1][2].append((index, item))
            else:
                units.append((index, item, []))
        out = []
        for index, item, clips in units:
            unit = self.unit(index, item, clips)
            if unit is not None:
                out.append(unit)
        return out


def plan(props, layout=None):
    """The recipe of the connected PSD. layout: fx_preview's, when the caller has it; otherwise the effect bakes
    are taken from fx_preview's cache (baking only effects whose settings changed)."""
    from . import fx_preview
    if layout is None:
        layout = fx_preview.prepare(props, set())
    ng = bpy.data.node_groups.get(ui_ops.get_psd_group_name(props.active_psd_path))
    if is_gpu_tree(ng):
        # fx_preview's watcher and live updates compare against the assignment the tree was "built" with
        assign = layout.assign_json()
        if ng.get(fx_preview.ASSIGN_KEY) != assign:
            ng[fx_preview.ASSIGN_KEY] = assign
    return {"w": int(props.psd_width), "h": int(props.psd_height), "stack": _Planner(props, layout).stack(-1)}


def merged_pixels(props, lower_index, upper_index):
    """Photoshop's Merge Down of the layer at upper_index into the pixel layer at lower_index (right under it),
    drawn here: the lower layer's own pixels at its opacity times its fill (its blend mode, mask and style it keeps,
    so they're left out), and over them the upper layer as it shows, with its mask, blend mode and effects - or
    clipped to them when it is clipped to the lower layer. Canvas sized straight sRGB float RGBA in Blender's row
    order, or None when the GPU can't draw."""
    if not can_run():
        return None
    from . import fx_preview
    planner = _Planner(props, fx_preview.prepare(props, set()))
    lower, upper = props.layer_list[lower_index], props.layer_list[upper_index]
    base = {"t": "unit", "src": _image_source(props, lower_index, lower), "mask": None,
            "k": float(lower.opacity * node_ops.fill_opacity(lower)), "mode": _mode('NORMAL'), "clips": []}
    units = [base]
    if upper.is_clipping_mask and upper.clip_base_index == lower_index:
        clip = planner.clip(upper_index, upper)
        if clip is not None:
            base["clips"].append(clip)
    else:
        unit = planner.unit(upper_index, upper, [])
        if unit is not None:
            units.append(unit)
    return _stack_pixels(units, int(props.psd_width), int(props.psd_height))


def canvas_pixels(props):
    """The connected PSD's whole composite, as merged_pixels gives it. Every layer needs its image loaded."""
    if not can_run():
        return None
    recipe = plan(props)
    return _stack_pixels(recipe["stack"], recipe["w"], recipe["h"])


def _stack_pixels(units, w, h):
    r = _Run(w, h)
    saved = (gpu.state.blend_get(), gpu.state.depth_test_get(), gpu.state.depth_mask_get())
    gpu.state.blend_set('NONE')
    gpu.state.depth_test_set('NONE')
    gpu.state.depth_mask_set(False)
    try:
        result = r.stack(units, None)
        if result is None:
            return np.zeros(w * h * 4, np.float32)
        buf = result.read()
        buf.dimensions = w * h * 4
        pixels = np.frombuffer(buf, dtype=np.float32).copy()
        _pool.give(result)
        return pixels
    finally:
        gpu.state.blend_set(saved[0])
        gpu.state.depth_test_set(saved[1])
        gpu.state.depth_mask_set(saved[2])


def _walk(node, keys):
    """Every string value under one of keys in a recipe part."""
    found = set()
    if isinstance(node, dict):
        for key, value in node.items():
            if key in keys and isinstance(value, str):
                found.add(value)
            else:
                found |= _walk(value, keys)
    elif isinstance(node, list):
        for value in node:
            found |= _walk(value, keys)
    return found


def _images_in(node):
    """Every layer and mask image name a recipe part uses."""
    return _walk(node, ("img", "mask"))


# --- adjustment tables --------------------------------------------------------------------------------------------

def _adjust_data(adj):
    """(float32 rows of RGBA, ADJ_ kind) for an adjustment: a LUT_SIZE table over 0..1 for curves and gradient
    maps, a few rows of parameters for the others (levels are evaluated exactly: a gamma above 1 starts too steeply
    for a table). (None, ADJ_NONE) when it changes nothing."""
    kind, s = adj.get("kind"), adj.get("s") or {}
    if kind == "levels":
        chans = s.get("channels") or [[0, 255, 0, 255, 1.0]]
        if len(chans) < 3:                  # grayscale documents: one for all
            chans = [chans[0]] * 3
        rows = []
        for record in [s["master"]] + list(chans[:3]):
            lo, span, out0, out_span, e, x1, s0, s1 = node_ops.levels_constants(record)
            rows += [[lo, span, out0, out_span], [e, x1, s0, s1]]
        return np.array(rows, np.float32), ADJ_LEVELS
    if kind == "curves":
        master = node_ops.ps_curve(s.get("master") or [])
        chans = s.get("channels") or [[]]
        if len(chans) < 3:                  # grayscale documents: one for all
            chans = [chans[0]] * 3
        xs = [i / (LUT_SIZE - 1) for i in range(LUT_SIZE)]
        data = np.ones((LUT_SIZE, 4), np.float32)
        for c, record in enumerate(chans[:3]):
            f = node_ops.ps_curve(record)
            data[:, c] = [master(f(x)) for x in xs]
        if np.abs(data[:, :3] - np.array(xs, np.float32)[:, None]).max() < 1e-6:
            return None, ADJ_NONE             # as the node tree, which leaves such curves out
        return data, ADJ_CURVES
    if kind == "gradient_map":
        if not s.get("stops"):
            return None, ADJ_NONE
        data = np.ones((LUT_SIZE, 4), np.float32)
        for i in range(LUT_SIZE):
            data[i, :3] = _encode(node_ops.gradient_color(s, i / (LUT_SIZE - 1)))
        return data, ADJ_GRADIENT
    if kind == "posterize":
        return np.array([[float(s.get("levels", 4)), 0.0, 0.0, 0.0]], np.float32), ADJ_POSTERIZE
    if kind == "invert":
        return None, ADJ_INVERT
    if kind == "threshold":
        return np.array([[float(s.get("level", 128)), 0.0, 0.0, 0.0]], np.float32), ADJ_THRESHOLD
    if kind == "exposure":
        return np.array([[float(s.get("exposure", 0.0)), float(s.get("offset", 0.0)),
                          max(float(s.get("gamma", 1.0)), 0.01), 0.0]], np.float32), ADJ_EXPOSURE
    if kind == "color_balance":
        # A Levels record per channel (adjust_math.color_balance_levels), evaluated exactly as Levels
        return _adjust_data({"kind": "levels", "s": adjust_math.color_balance_levels(s)})
    if kind == "brightness_contrast":
        xs = np.linspace(0.0, 1.0, LUT_SIZE)
        ys = adjust_math.brightness_contrast_curve(s)(xs)
        if np.abs(ys - xs).max() < 1e-6:
            return None, ADJ_NONE
        data = np.ones((LUT_SIZE, 4), np.float32)
        data[:, :3] = ys[:, None]
        return data, ADJ_CURVES
    if kind == "black_and_white":
        w = [float(v) / 100.0 for v in s.get("weights", adjust_math.DEFAULTS['black_and_white']["weights"])]
        tint = [float(c) for c in s.get("tint_color", (0.0, 0.0, 0.0))[:3]]
        return np.array([w[0:4], [w[4], w[5], 1.0 if s.get("tint") else 0.0, 0.0], [*tint, 0.0]],
                        np.float32), ADJ_BW
    if kind == "hue_saturation":
        if s.get("colorize"):
            h, sat, light = s["colorization"]
            return np.array([[*node_ops.colorize_color(h), 0.0], [sat, light, 0.0, 0.0]], np.float32), ADJ_COLORIZE
        h, sat, light = s["master"]
        ranges = [r for r in s.get("ranges", []) if any(r[4:])]
        if not ranges and not (h or sat or light):
            return None, ADJ_NONE
        rows = [[h, sat, light, len(ranges)]]
        for r in ranges:
            rows += [list(r[0:4]), [r[4], r[5], r[6], 0.0]]
        return np.array(rows, np.float32), ADJ_HUE_SAT
    return None, ADJ_NONE


def _fill_data(fill):
    """A gradient fill's table: LUT_SIZE entries of straight, sRGB-encoded RGBA over the gradient (before
    reversing), then 3 rows of its geometry (see gradient_fill in _ADJUST)."""
    s, w, h = fill["s"], fill["w"], fill["h"]
    lut = adjust_math.fill_lut(s, node_ops.fill_color_at, LUT_SIZE)
    cx, cy, c, si, length = adjust_math.fill_geometry(s, adjust_math.fill_box(s, w, h, s.get("layer_bounds")))
    kind = adjust_math.FILL_TYPES.index(s["type"]) if s.get("type") in adjust_math.FILL_TYPES else 0
    rows = [[cx, cy, c, si], [length, kind, 1.0 if s.get("reversed") else 0.0, h],
            [float(s.get("angle", 90.0)), 0.0, 0.0, 0.0]]
    return np.concatenate([lut, np.array(rows, np.float32)])


_adjust_cache = {}


def _fill(fill):
    """(GPU texture, ADJ_NONE) of a gradient fill's table, cached by its settings."""
    key = json.dumps(["fill", fill], sort_keys=True)
    hit = _adjust_cache.get(key)
    if hit is None:
        data = _fill_data(fill)
        buf = gpu.types.Buffer('FLOAT', data.size, data.ravel().tolist())
        tex = gpu.types.GPUTexture((data.shape[0], 1), format='RGBA32F', data=buf)
        if len(_adjust_cache) > 64:
            _adjust_cache.clear()
        hit = _adjust_cache[key] = (tex, ADJ_NONE)
    return hit


def _adjust(adj):
    """(GPU texture or None, ADJ_ kind) of an adjustment, cached by its settings."""
    key = json.dumps(adj, sort_keys=True)
    hit = _adjust_cache.get(key)
    if hit is None:
        data, kind = _adjust_data(adj)
        tex = None
        if data is not None:
            buf = gpu.types.Buffer('FLOAT', data.size, data.ravel().tolist())
            tex = gpu.types.GPUTexture((data.shape[0], 1), format='RGBA32F', data=buf)
        if len(_adjust_cache) > 64:
            _adjust_cache.clear()
        hit = _adjust_cache[key] = (tex, kind)
    return hit


# --- shaders ------------------------------------------------------------------------------------------------------

_BLEND_GLSL = {
    'NORMAL': "b",
    'DISSOLVE': "b",
    'DARKEN': "min(a, b)",
    'MULTIPLY': "a * b",
    'COLORBURN': "burn(a, b)",
    'LINEARBURN': "max(a + (b - 1.0), 0.0)",
    'DARKERCOLOR': "(lum(b) < lum(a)) ? b : a",
    'LIGHTEN': "max(a, b)",
    'SCREEN': "b * (1.0 - a) + a",
    'COLORDODGE': "dodge(a, b)",
    'LINEARDODGE': "min(a + b, 1.0)",
    'LIGHTERCOLOR': "(lum(b) > lum(a)) ? b : a",
    'OVERLAY': "hard_light(a, b, a)",
    'SOFTLIGHT': "soft_light(a, b)",
    'HARDLIGHT': "hard_light(a, b, b)",
    'VIVIDLIGHT': "mix(burn(a, b * 2.0), dodge(a, b * 2.0 - 1.0), gt(b, 0.5))",
    'LINEARLIGHT': "clamp(a + (b * 2.0 - 1.0), 0.0, 1.0)",
    'PINLIGHT': "mix(min(a, b * 2.0), max(a, b * 2.0 - 1.0), gt(b, 0.5))",
    'HARDMIX': "gt(a + b, 1.0 - 0.5 / 255.0)",
    'DIFFERENCE': "abs(a - b)",
    'EXCLUSION': "(a * b) * -2.0 + (a + b)",
    'SUBTRACT': "max(a - b, 0.0)",
    'DIVIDE': "min(a / max(b, vec3(EPS)), 1.0)",
    'HUE': "set_lum(set_sat(b, sat(a)), lum(a))",
    'SATURATION': "set_lum(set_sat(a, sat(b)), lum(a))",
    'COLOR': "set_lum(b, lum(a))",
    'LUMINOSITY': "set_lum(a, lum(b))",
}

_LIB = """
#define EPS 1e-6
vec3 gt(vec3 x, float edge) { return vec3(greaterThan(x, vec3(edge))); }
float safe_div(float a, float b) { return b != 0.0 ? a / b : 0.0; }
vec3 encode(vec3 c) {
  const float k = 0.0031308;
  vec3 hi = pow(max(c, vec3(k)), vec3(1.0 / 2.4)) * 1.055 + (-0.055 - 12.92 * k);
  return min(c, vec3(k)) * 12.92 + hi;
}
vec3 decode(vec3 c) {
  const float k = 0.04045;
  vec3 hi = pow(max(c, vec3(k)) * (1.0 / 1.055) + 0.055 / 1.055, vec3(2.4));
  return min(c, vec3(k)) * (1.0 / 12.92) + (hi - k / 12.92);
}
float lum(vec3 c) { return dot(c, vec3(0.3, 0.59, 0.11)); }
float min3(vec3 c) { return min(min(c.r, c.g), c.b); }
float max3(vec3 c) { return max(max(c.r, c.g), c.b); }
vec3 burn(vec3 a, vec3 b) { return max(1.0 - (1.0 - a) / max(b, vec3(EPS)), 0.0); }
vec3 dodge(vec3 a, vec3 b) { return min(a / max(1.0 - b, vec3(EPS)), 1.0); }
vec3 hard_light(vec3 a, vec3 b, vec3 cond) {
  vec3 lo = (a * b) * 2.0;
  vec3 hi = ((1.0 - a) * (1.0 - b)) * -2.0 + 1.0;
  return mix(lo, hi, gt(cond, 0.5));
}
vec3 soft_light(vec3 a, vec3 b) {
  vec3 s = b * 2.0 - 1.0;
  vec3 lo = s * (a * (1.0 - a)) + a;
  vec3 poly = ((a * 16.0 - 12.0) * a + 4.0) * a;
  vec3 d = mix(poly, sqrt(max(a, 0.0)), gt(a, 0.25));
  vec3 hi = s * (d - a) + a;
  return mix(lo, hi, gt(b, 0.5));
}
vec3 set_lum(vec3 c, float l) {
  c = c + (l - lum(c));
  float n = min3(c);
  float x = max3(c);
  float f_lo = l / max(l - n, EPS);
  vec3 c_lo = (c - l) * f_lo + l;
  c = (n < 0.0) ? c_lo : c;
  float f_hi = (1.0 - l) / max(x - l, EPS);
  vec3 c_hi = (c - l) * f_hi + l;
  return (x > 1.0) ? c_hi : c;
}
float sat(vec3 c) { return max3(c) - min3(c); }
vec3 set_sat(vec3 c, float s) {
  float n = min3(c);
  float x = max3(c);
  return (c - n) * (s / max(x - n, EPS));
}
/* Blender's Separate / Combine Color in HSL */
vec3 rgb_to_hsl(vec3 c) {
  float cmax = max3(c);
  float cmin = min3(c);
  float h = 0.0;
  float s = 0.0;
  float l = min(1.0, (cmax + cmin) / 2.0);
  if (cmax != cmin) {
    float d = cmax - cmin;
    s = (l > 0.5) ? d / (2.0 - cmax - cmin) : d / (cmax + cmin);
    if (cmax == c.r) {
      h = (c.g - c.b) / d + ((c.g < c.b) ? 6.0 : 0.0);
    }
    else if (cmax == c.g) {
      h = (c.b - c.r) / d + 2.0;
    }
    else {
      h = (c.r - c.g) / d + 4.0;
    }
  }
  return vec3(h / 6.0, s, l);
}
vec3 hsl_to_rgb(vec3 hsl) {
  float h = hsl.x;
  vec3 n = clamp(vec3(abs(h * 6.0 - 3.0) - 1.0, 2.0 - abs(h * 6.0 - 2.0), 2.0 - abs(h * 6.0 - 4.0)), 0.0, 1.0);
  float chroma = (1.0 - abs(2.0 * hsl.z - 1.0)) * hsl.y;
  return (n - 0.5) * chroma + hsl.z;
}
"""

_ADJUST = """
vec4 param(int i) { return texelFetch(lut, ivec2(i, 0), 0); }
vec4 table(float x) {
  int last = textureSize(lut, 0).x - 1;
  float f = clamp(x, 0.0, 1.0) * float(last);
  float i0 = floor(f);
  vec4 a = texelFetch(lut, ivec2(int(i0), 0), 0);
  vec4 b = texelFetch(lut, ivec2(min(int(i0) + 1, last), 0), 0);
  return mix(a, b, f - i0);
}
float sat_factor(float s, float floor_) { return (s > 0.0) ? 1.0 / max(1.0 - s, floor_) : s + 1.0; }
float lightness(float x, float l) { float up = max(l, 0.0); return x * (1.0 - up + min(l, 0.0)) + up; }
vec3 lightness3(vec3 x, float l) { float up = max(l, 0.0); return x * (1.0 - up + min(l, 0.0)) + up; }
vec3 hue_saturation(vec3 below) {
  vec4 master = param(0);
  int ranges = int(master.w);
  float r_hue = 0.0;
  float r_sat = 0.0;
  float r_light = 0.0;
  if (ranges > 0) {
    float pixel_hue = rgb_to_hsl(below).x;
    for (int i = 0; i < ranges; i++) {
      vec4 r = param(1 + 2 * i);
      vec4 v = param(2 + 2 * i);
      float ch = fract(pixel_hue - (r.x + 0.3) / 360.0);
      float left = fract((r.y - r.x) / 360.0);
      float start = fract((r.z - r.x) / 360.0);
      float end_ = fract((r.w - r.x) / 360.0);
      float rising = 1.0 - (left - ch) / max(left, EPS);
      float falling = 1.0 - (ch - start) / max(end_ - start, EPS);
      float w = clamp(min(rising, falling), 0.0, 1.0);
      r_hue += w * v.x;
      r_sat += w * (sat_factor(v.y / 100.0, 0.02) - 1.0);
      r_light += w * (v.z / 100.0);
    }
  }
  vec3 c = floor(below * 255.0 + 0.5) * (1.0 / 255.0);
  c = lightness3(c, master.z / 100.0);
  float rl = clamp(r_light, -1.0, 1.0);
  float up = max(rl, 0.0);
  float down = min(rl, 0.0);
  c = c * (1.0 - up + down) + (max3(c) * up - min3(c) * down);
  vec3 hsl = rgb_to_hsl(c);
  float h = fract(hsl.x + (master.x + r_hue) / 360.0);
  float factor = sat_factor(master.y / 100.0, 1e-4) * max(r_sat + 1.0, 0.0);
  return hsl_to_rgb(vec3(h, min(hsl.y * factor, 1.0), hsl.z));
}
vec3 colorize(vec3 c) {
  vec4 hue = param(0);
  vec4 sl = param(1);
  float l = lightness((min3(c) + max3(c)) * 0.5, sl.y / 100.0);
  float chroma = (1.0 - abs(l * 2.0 - 1.0)) * (sl.x / 100.0);
  return hue.rgb * chroma + (chroma * -0.5 + l);
}
vec3 posterize(vec3 c) {
  float n = clamp(floor(param(0).x + 0.5), 2.0, 255.0);
  vec3 x = clamp(floor(c * 255.0 + 0.5), 0.0, 255.0);
  vec3 k = floor(x * (n / 256.0));
  return floor(k * (255.0 / (n - 1.0)) + 1e-3) * (1.0 / 255.0);
}
float levels1(float x, int row) {
  vec4 a = param(row);
  vec4 g = param(row + 1);
  float t = clamp((x - a.x) / a.y, 0.0, 1.0);
  float v;
  if (t < g.y) {
    float b = t / g.y;
    float c = (g.y - t) / g.y;
    v = g.z * g.y * b * c * c + (pow(g.y, g.x) * (2.0 - b + c) - g.w * g.y * c) * b * b;
  }
  else {
    v = pow(t, g.x);
  }
  return a.z + a.w * v;
}
vec3 levels(vec3 c) {
  return vec3(levels1(levels1(c.r, 2), 0), levels1(levels1(c.g, 4), 0), levels1(levels1(c.b, 6), 0));
}
float bw_lum(vec3 c) { return dot(c, vec3(0.3, 0.59, 0.11)); }
vec3 bw_set_lum(vec3 c, float l) {
  /* Photoshop's SetLum (the Color blend mode), clipped into gamut */
  c += l - bw_lum(c);
  float y = bw_lum(c);
  float n = min3(c);
  float x = max3(c);
  if (n < 0.0) c = y + (c - y) * y / max(y - n, 1e-9);
  if (x > 1.0) c = y + (c - y) * (1.0 - y) / max(x - y, 1e-9);
  return clamp(c, 0.0, 1.0);
}
vec3 black_and_white(vec3 c) {
  /* adjust_math.black_and_white: weights reds, yellows, greens, cyans / blues, magentas, tint / tint colour */
  vec4 a = param(0);
  vec4 b = param(1);
  float mx = max3(c);
  float mn = min3(c);
  float md = c.r + c.g + c.b - mx - mn;
  float primary = (c.r >= c.g && c.r >= c.b) ? a.x : ((c.g >= c.b) ? a.z : b.x);
  float secondary = (c.r <= c.g && c.r <= c.b) ? a.w : ((c.g <= c.b) ? b.y : a.y);
  float grey = clamp(mn + (md - mn) * secondary + (mx - md) * primary, 0.0, 1.0);
  return (b.z > 0.5) ? bw_set_lum(param(2).rgb, grey) : vec3(grey);
}
vec3 threshold(vec3 c) {
  return vec3((floor(dot(c, vec3(0.3, 0.59, 0.11)) * 255.0 + 0.5) >= param(0).x) ? 1.0 : 0.0);
}
vec3 exposure(vec3 c) {
  /* In gamma 2.2, as Photoshop (adjust_math.exposure_curve) */
  vec4 e = param(0);
  vec3 v = pow(max(pow(clamp(c, 0.0, 1.0), vec3(2.2)) * exp2(e.x) + e.y, vec3(0.0)), vec3(1.0 / e.z));
  return pow(clamp(v, 0.0, 1.0), vec3(1.0 / 2.2));
}
vec4 gradient_fill(ivec2 p) {
  /* adjust_math.fill_t over the table _fill_data makes: its last 3 entries hold the geometry */
  int n = textureSize(lut, 0).x - 3;
  vec4 g0 = texelFetch(lut, ivec2(n, 0), 0);
  vec4 g1 = texelFetch(lut, ivec2(n + 1, 0), 0);
  vec4 g2 = texelFetch(lut, ivec2(n + 2, 0), 0);
  float dx = float(p.x) + 0.5 - g0.x;
  float dy = g1.w - (float(p.y) + 0.5) - g0.y;      /* top-left origin, y down */
  float u = dx * g0.z - dy * g0.w;
  float half_len = g1.x * 0.5;
  int style = int(g1.y + 0.5);
  float t;
  if (style == 1) {
    t = length(vec2(dx, dy)) / half_len;
  }
  else if (style == 2) {
    /* atan(0, 0) is undefined in GLSL: the centre pixel takes direction 0, as numpy's arctan2 does */
    float a = (dx == 0.0 && dy == 0.0) ? 0.0 : degrees(atan(-dy, dx));
    t = mod(g2.x - a, 360.0) / 360.0;
  }
  else if (style == 3) {
    t = abs(u) / half_len;
  }
  else if (style == 4) {
    t = (abs(u) + abs(dx * g0.w + dy * g0.z)) / half_len;
  }
  else {
    t = 0.5 + u / g1.x;
  }
  t = clamp(t, 0.0, 1.0);
  if (g1.z > 0.5) t = 1.0 - t;
  float f = t * float(n - 1);
  float i0 = floor(f);
  vec4 a = texelFetch(lut, ivec2(int(i0), 0), 0);
  vec4 b = texelFetch(lut, ivec2(min(int(i0) + 1, n - 1), 0), 0);
  return mix(a, b, f - i0);
}
vec3 adjust(vec3 c) {
  if (adj_kind == %(ADJ_LEVELS)d) {
    return levels(c);
  }
  if (adj_kind == %(ADJ_INVERT)d) {
    return 1.0 - c;
  }
  if (adj_kind == %(ADJ_THRESHOLD)d) {
    return threshold(c);
  }
  if (adj_kind == %(ADJ_EXPOSURE)d) {
    return exposure(c);
  }
  if (adj_kind == %(ADJ_BW)d) {
    return black_and_white(c);
  }
  if (adj_kind == %(ADJ_CURVES)d) {
    return vec3(table(c.r).r, table(c.g).g, table(c.b).b);
  }
  if (adj_kind == %(ADJ_GRADIENT)d) {
    return table(dot(c, vec3(0.3, 0.59, 0.11))).rgb;
  }
  if (adj_kind == %(ADJ_POSTERIZE)d) {
    return posterize(c);
  }
  if (adj_kind == %(ADJ_HUE_SAT)d) {
    return hue_saturation(c);
  }
  if (adj_kind == %(ADJ_COLORIZE)d) {
    return colorize(c);
  }
  return c;
}
"""


def _blend_switch():
    lines = ["vec3 blend(int mode, vec3 a, vec3 b) {", "  switch (mode) {"]
    for i, name in enumerate(_MODES):
        lines.append(f"    case {i}: return {_BLEND_GLSL[name]};")
    lines += ["  }", "  return b;", "}"]
    return "\n".join(lines)


_MAIN = """
vec4 fetch_src(ivec2 p, vec3 cb) {
  if (src_kind == %(SRC_IMAGE)d) {
    vec4 t = texelFetch(src, p, 0);          /* a layer image: linear, straight */
    return vec4(encode(t.rgb), t.a);
  }
  if (src_kind == %(SRC_IMAGE8)d) {
    /* An 8-bit layer image: the GPU's sRGB decode is off by up to 0.3/255, which steep adjustments multiply;
       back to its exact byte values */
    vec4 t = texelFetch(src, p, 0);
    return vec4(floor(encode(t.rgb) * 255.0 + 0.5) * (1.0 / 255.0), t.a);
  }
  if (src_kind == %(SRC_TEX)d) {
    return texelFetch(src, p, 0);            /* one of ours: encoded, straight */
  }
  if (src_kind == %(SRC_ADJUST)d) {
    return vec4(adjust(cb), 1.0);            /* the backdrop, adjusted */
  }
  if (src_kind == %(SRC_GRADIENT)d) {
    return gradient_fill(p);                 /* encoded, straight */
  }
  return solid;
}
void main() {
  ivec2 p = ivec2(gl_FragCoord.xy);
  vec4 bk = (use_back != 0) ? texelFetch(back, p, 0) : vec4(0.0);
  vec3 cb = bk.rgb;
  float ab = bk.a;
  vec4 s = fetch_src(p, cb);
  float m = 1.0;
  if (use_mask != 0) {
    vec4 mv = texelFetch(mask, p, 0);
    m = (mask_chan < 0) ? dot(mv.rgb, vec3(%(luma)s)) : mv[mask_chan];
    /* An effect part: only inside its rectangle of the page */
    if (mask_rect.z > mask_rect.x &&
        (p.x < mask_rect.x || p.x >= mask_rect.z || p.y < mask_rect.y || p.y >= mask_rect.w)) {
      m = 0.0;
    }
  }
  if (op == %(OP_CONTENT)d) {
    fragColor = vec4(s.rgb, s.a * m);
  }
  else if (op == %(OP_UNIT)d) {
    float as_ = ((src_alpha != 0) ? s.a : 1.0) * m * opacity;
    if (use_back == 0) {
      fragColor = vec4(s.rgb, as_);
    }
    else if (neutral >= 0.0) {
      /* An effect in one of Photoshop's special modes (node_ops.EFFECT_NEUTRAL): its colour fades towards the
         neutral colour and blends at full strength wherever there is a backdrop */
      vec3 over = blend(mode, cb, mix(vec3(neutral), s.rgb, as_));
      float ao = ab + as_ * (1.0 - ab);
      fragColor = vec4((over * ab + s.rgb * as_ * (1.0 - ab)) * safe_div(1.0, ao), ao);
    }
    else if (mode == 0) {
      float ao = as_ + ab * (1.0 - as_);
      fragColor = vec4(mix(cb, s.rgb, clamp(safe_div(as_, ao), 0.0, 1.0)), ao);
    }
    else {
      vec3 cs = mix(s.rgb, blend(mode, cb, s.rgb), ab);
      float wb = ab * (1.0 - as_);
      float ao = as_ + wb;
      fragColor = vec4((cs * as_ + cb * wb) * safe_div(1.0, ao), ao);
    }
  }
  else if (op == %(OP_CLIP)d) {
    /* Recolour the backdrop, coverage unchanged: clipped layers and adjustments */
    float k = clamp(s.a * m * opacity, 0.0, 1.0);
    fragColor = vec4(mix(cb, blend(mode, cb, s.rgb), k), ab);
  }
  else if (op == %(OP_FADE)d) {
    float t = m * opacity;
    float wb = (1.0 - t) * ab;
    float wg = t * s.a;
    float ao = wb + wg;
    fragColor = vec4((cb * wb + s.rgb * wg) * safe_div(1.0, ao), ao);
  }
  else if (op == %(OP_UNPREMUL)d) {
    /* A Pass Through group's children as one layer of their merged coverage (m), times its mask (m2) */
    float m2 = (use_mask2 != 0) ? dot(texelFetch(mask2, p, 0).rgb, vec3(%(luma)s)) : 1.0;
    float k = m2 / max(m, 1.0 / 1024.0);
    vec3 pb = cb * ab;
    vec3 pg = s.rgb * s.a;
    float ao = clamp(ab + (s.a - ab) * k, 0.0, 1.0);
    vec3 num = pb + (pg - pb) * k;
    fragColor = vec4(clamp(num * (1.0 / max(ao, EPS)), 0.0, 1.0), ao);
  }
  else if (op == %(OP_OPAQUE)d) {
    fragColor = vec4(s.rgb, 1.0);
  }
  else if (op == %(OP_KEEP_ALPHA)d) {
    fragColor = vec4(s.rgb, ab);
  }
  else {
    /* OP_OUTPUT: scene linear, premultiplied */
    fragColor = vec4(decode(s.rgb) * s.a, s.a);
  }
}
"""

_MIP = """
void main() {
  ivec2 p = ivec2(gl_FragCoord.xy) * 2;
  ivec2 hi = textureSize(src, 0) - 1;
  vec4 c = texelFetch(src, min(p, hi), 0) + texelFetch(src, min(p + ivec2(1, 0), hi), 0)
         + texelFetch(src, min(p + ivec2(0, 1), hi), 0) + texelFetch(src, min(p + ivec2(1, 1), hi), 0);
  fragColor = c * 0.25;
}
"""

_COPY = """
void main() { fragColor = texelFetch(src, ivec2(gl_FragCoord.xy), 0); }
"""

_VERT = "void main() { gl_Position = vec4(pos, 0.0, 1.0); }"

_shaders = {}


def _make(frag, uniforms=(), samplers=("src",)):
    info = gpu.types.GPUShaderCreateInfo()
    for kind, uname in uniforms:
        info.push_constant(kind, uname)
    for slot, sname in enumerate(samplers):
        info.sampler(slot, 'FLOAT_2D', sname)
    info.vertex_in(0, 'VEC2', 'pos')
    info.fragment_out(0, 'VEC4', 'fragColor')
    info.vertex_source(_VERT)
    info.fragment_source(frag)
    return gpu.shader.create_from_info(info)


def _shader(name):
    if not _shaders:
        consts = {"luma": ", ".join(str(v) for v in LUMA)}
        for prefix in ("OP_", "SRC_", "ADJ_"):
            consts.update({k: v for k, v in globals().items() if k.startswith(prefix) and isinstance(v, int)})
        main = _LIB + (_ADJUST % consts) + _blend_switch() + (_MAIN % consts)
        _shaders["main"] = _make(main,
                                 uniforms=(('INT', 'op'), ('INT', 'src_kind'), ('INT', 'use_mask'),
                                           ('INT', 'use_back'), ('INT', 'mode'), ('FLOAT', 'opacity'),
                                           ('VEC4', 'solid'), ('INT', 'mask_chan'), ('IVEC4', 'mask_rect'),
                                           ('INT', 'use_mask2'), ('INT', 'src_alpha'), ('INT', 'adj_kind'),
                                           ('FLOAT', 'neutral')),
                                 samplers=("src", "mask", "back", "lut", "mask2"))
        _shaders["mip"] = _make(_MIP)
        _shaders["copy"] = _make(_COPY)
        _shaders["quad"] = batch_for_shader(_shaders["main"], 'TRIS', {
            "pos": [(-1, -1), (1, -1), (1, 1), (-1, -1), (1, 1), (-1, 1)]})
        _shaders["dummy"] = gpu.types.GPUTexture((1, 1), format='RGBA32F')
    return _shaders[name]


# --- running a recipe ---------------------------------------------------------------------------------------------

class _Pool:
    """Canvas-sized float textures to composite in, kept between runs. Textures are shared between GPU contexts;
    framebuffers aren't (the draw handler runs in another context than timers, and binding a framebuffer there
    silently does nothing, then fails on leaving the with-block, leaking a framebuffer stack slot), so they're
    made per run (_Run.fb)."""

    def __init__(self):
        self.free = {}

    def take(self, w, h):
        stack = self.free.setdefault((w, h), [])
        if stack:
            return stack.pop()
        return gpu.types.GPUTexture((w, h), format='RGBA32F')

    def give(self, tex):
        if tex is not None:
            self.free.setdefault((tex.width, tex.height), []).append(tex)

    def clear(self):
        self.free.clear()


_pool = None


class _Run:
    """One run of a recipe. Every texture a method returns is the caller's to give back to the pool, except a
    backdrop passed in and returned unchanged (nothing drew)."""

    def __init__(self, w, h):
        global _pool
        if _pool is None:
            _pool = _Pool()
        self.w, self.h = w, h
        self.passes = 0
        self.images = {}
        self.fbs = {}               # id(texture) -> (texture, framebuffer), this run's GPU context only

    def take(self):
        return _pool.take(self.w, self.h)

    def give(self, tex):
        _pool.give(tex)

    def fb(self, tex):
        fb = self.fbs.get(id(tex))
        if fb is None or fb[0] is not tex:
            fb = (tex, gpu.types.GPUFrameBuffer(color_slots=tex))
            self.fbs[id(tex)] = fb
        return fb[1]

    def tex_of(self, name):
        tex = self.images.get(name)
        if tex is None:
            img = bpy.data.images.get(name)
            if img is None or tuple(img.size) != (self.w, self.h):
                return None
            tex = gpu.texture.from_image(img)
            self.images[name] = tex
        return tex

    def mask(self, name):
        return self.tex_of(name) if name else None

    def draw(self, op, out, back=None, src=None, kind=SRC_IMAGE, solid=ZERO, mask=None, k=1.0, mode=0,
             mask_chan=-1, rect=None, mask2=None, src_alpha=True, adj=None, neutral=-1.0):
        sh = _shader("main")
        dummy = _shader("dummy")
        lut, adj_kind = adj if adj is not None else (None, ADJ_NONE)
        with self.fb(out).bind():
            gpu.state.viewport_set(0, 0, self.w, self.h)
            sh.bind()
            sh.uniform_int("op", op)
            sh.uniform_int("src_kind", kind)
            sh.uniform_int("use_mask", 1 if mask is not None else 0)
            sh.uniform_int("use_back", 1 if back is not None else 0)
            sh.uniform_int("mode", mode)
            sh.uniform_float("opacity", k)
            sh.uniform_float("solid", solid)
            sh.uniform_int("mask_chan", mask_chan)
            sh.uniform_int("mask_rect", rect if rect is not None else (0, 0, 0, 0))
            sh.uniform_int("use_mask2", 1 if mask2 is not None else 0)
            sh.uniform_int("src_alpha", 1 if src_alpha else 0)
            sh.uniform_int("adj_kind", adj_kind)
            sh.uniform_float("neutral", neutral)
            sh.uniform_sampler("src", src if src is not None else dummy)
            sh.uniform_sampler("mask", mask if mask is not None else dummy)
            sh.uniform_sampler("back", back if back is not None else dummy)
            sh.uniform_sampler("lut", lut if lut is not None else dummy)
            sh.uniform_sampler("mask2", mask2 if mask2 is not None else dummy)
            _shader("quad").draw(sh)
        self.passes += 1

    def source(self, src, back):
        """(texture, kind, solid, owned, adjust) of a recipe source, or None if it draws nothing. back: what an
        adjustment adjusts."""
        if "img" in src:
            tex = self.tex_of(src["img"])
            if tex is None:
                return None, SRC_SOLID, (1.0, 1.0, 1.0, 1.0), False, None
            return tex, SRC_IMAGE8 if tex.format == 'SRGB8_A8' else SRC_IMAGE, ZERO, False, None
        if "solid" in src:
            return None, SRC_SOLID, tuple(src["solid"]), False, None
        if "fill" in src:
            return None, SRC_GRADIENT, ZERO, False, _fill(src["fill"])
        if "adj" in src:
            if back is None:
                return None
            return None, SRC_ADJUST, ZERO, False, _adjust(src["adj"])
        tex = self.stack(src["stack"], None)
        if tex is None:
            return None
        return tex, SRC_TEX, ZERO, True, None

    def content(self, src, mask_name, back):
        """A source on its own, its coverage times its mask: a texture, or None if it draws nothing."""
        got = self.source(src, back)
        if got is None:
            return None
        tex, kind, solid, owned, adj = got
        out = self.take()
        self.draw(OP_CONTENT, out, back=back if kind == SRC_ADJUST else None, src=tex, kind=kind, solid=solid,
                  mask=self.mask(mask_name), adj=adj)
        if owned:
            self.give(tex)
        return out

    def stack(self, units, backdrop, start=0, mark=None):
        """Composite units[start:] onto backdrop (a texture, or None for transparent); returns the result, which
        is backdrop itself if nothing drew. mark: (unit index, callback) - the callback gets the backdrop texture
        under that unit."""
        cur = backdrop
        for i in range(start, len(units)):
            if mark is not None and mark[0] == i:
                mark[1](cur)
            nxt = self.unit(units[i], cur)
            if nxt is not cur:
                if cur is not backdrop:
                    self.give(cur)
                cur = nxt
        return cur

    def unit(self, u, cur):
        """One unit over cur: a new texture, or cur if it drew nothing."""
        if u["t"] == "pass":
            if u.get("fx"):
                return self.fx(u["fx"], None, cur, children=u["stack"], group_mask=u["mask"])
            inner = self.stack(u["stack"], cur)
            if inner is None or inner is cur:
                return cur
            out = self.take()
            self.draw(OP_FADE, out, back=cur, src=inner, kind=SRC_TEX, mask=self.mask(u["mask"]), k=u["k"])
            self.give(inner)
            return out
        adjusts = u.get("adj", False)
        if adjusts and cur is None:
            return cur                      # nothing underneath to adjust
        fx = u.get("fx")
        op = OP_CLIP if adjusts else OP_UNIT
        if not u["clips"] and not fx:
            got = self.source(u["src"], cur)
            if got is None:
                return cur
            tex, kind, solid, owned, adj = got
            out = self.take()
            self.draw(op, out, back=cur, src=tex, kind=kind, solid=solid, mask=self.mask(u["mask"]), k=u["k"],
                      mode=u["mode"], adj=adj)
            if owned:
                self.give(tex)
            return out
        base = self.content(u["src"], u["mask"], cur)
        if base is None:
            return cur
        for clip in u["clips"]:
            nxt = self.clip(clip, base)
            if nxt is not base:
                self.give(base)
                base = nxt
        if fx:
            out = self.fx(fx, base, cur)
        else:
            out = self.take()
            self.draw(op, out, back=cur, src=base, kind=SRC_TEX, k=u["k"], mode=u["mode"])
        self.give(base)
        return out

    def clip(self, c, base):
        """A clipped layer over its base's content (coverage kept): a new texture, or base."""
        if c.get("fx"):
            # Effects and all, over the base's colour as if opaque (node_ops' unit())
            content = self.content(c["src"], c["mask"], base)
            if content is None:
                return base
            opaque = self.take()
            self.draw(OP_OPAQUE, opaque, src=base, kind=SRC_TEX)
            done = self.fx(c["fx"], content, opaque)
            self.give(content)
            self.give(opaque)
            out = self.take()
            self.draw(OP_KEEP_ALPHA, out, back=base, src=done, kind=SRC_TEX)
            self.give(done)
            return out
        got = self.source(c["src"], base)
        if got is None:
            return base
        tex, kind, solid, owned, adj = got
        out = self.take()
        self.draw(OP_CLIP, out, back=base, src=tex, kind=kind, solid=solid, mask=self.mask(c["mask"]), k=c["k"],
                  mode=c["mode"], adj=adj)
        if owned:
            self.give(tex)
        return out

    def effects(self, state, ops):
        """Effect passes over state: a new texture, or state."""
        cur = state
        for o in ops:
            m = o["map"]
            page = self.tex_of(m["page"])
            if page is None:
                continue
            out = self.take()
            self.draw(OP_UNIT, out, back=cur, kind=SRC_SOLID, solid=(*o["color"], 1.0), mask=page,
                      mask_chan=m["ch"], rect=m["rect"], k=o["k"], mode=o["mode"],
                      neutral=node_ops.EFFECT_NEUTRAL.get(_MODES[o["mode"]], -1.0))
            if cur is not state:
                self.give(cur)
            cur = out
        return cur

    def fx(self, fx, content, backdrop, children=None, group_mask=None):
        """A unit with effects (node_ops' fx_unit): content (colour, coverage) over backdrop; for a Pass Through
        group, children (its units) are composited onto the backdrop in place of content. A new texture."""
        outside = self.effects(backdrop, fx["outside"])
        under = self.effects(backdrop, fx["under"])
        shape = fx.get("shape")
        inside = self.take()
        if children is not None:
            shape_tex = self.tex_of(shape["page"])
            merged = self.stack(children, under)
            each = self.take()
            self.draw(OP_UNPREMUL, each, back=under, src=merged, kind=SRC_TEX if merged is not None else SRC_SOLID,
                      mask=shape_tex, mask_chan=shape["ch"], rect=shape["rect"], mask2=self.mask(group_mask))
            if merged is not under:
                self.give(merged)
            self.draw(OP_FADE, inside, back=under, src=each, kind=SRC_TEX, k=fx["fill"])
            self.give(each)
        else:
            self.draw(OP_UNIT, inside, back=under, src=content, kind=SRC_TEX, k=fx["fill"], mode=fx["mode"],
                      src_alpha=False)
        nxt = self.effects(inside, fx["inside"])
        if nxt is not inside:
            self.give(inside)
            inside = nxt
        # Inside over the layer's coverage, outside over the rest
        mixed = self.take()
        if children is not None:
            self.draw(OP_FADE, mixed, back=outside, src=inside, kind=SRC_TEX, mask=shape_tex, mask_chan=shape["ch"],
                      rect=shape["rect"])
        else:
            self.draw(OP_FADE, mixed, back=outside, src=inside, kind=SRC_TEX, mask=content, mask_chan=3)
        self.give(inside)
        for tex in (under, outside):
            if tex is not backdrop and tex is not None:
                self.give(tex)
        out = self.take()
        self.draw(OP_FADE, out, back=backdrop, src=mixed, kind=SRC_TEX, k=fx["fade"])
        self.give(mixed)
        return out

    def copy(self, src, dst):
        sh = _shader("copy")
        with self.fb(dst).bind():
            gpu.state.viewport_set(0, 0, dst.width, dst.height)
            sh.bind()
            sh.uniform_sampler("src", src)
            _shader("quad").draw(sh)
        self.passes += 1


class _Live:
    """A PSD's composite on the GPU: its final texture, the stroke cache and when its CPU pixels are due."""

    def __init__(self, path):
        self.path = path
        self.final = None           # scene linear premultiplied, our own texture
        self.recipe_json = None
        self.cache = None           # (recipe json, unit index, texture): the backdrop under the painted unit
        self.last_stroke = 0.0
        self.stroked = False
        self.cpu_due = None
        self.mips = None            # the pyramid for the image's mip levels
        self.recipe = None          # the last recipe run: strokes reuse it (only the painted pixels change)


_live = {}


def composite_image(path, w, h, create=True):
    for img in bpy.data.images:
        if img.get(IMAGE_KEY) == path:
            if tuple(img.size) != (w, h) and w > 0 and h > 0:
                img.scale(w, h)
            return img
    if not create:
        return None
    name = f".BPSD Composite {os.path.basename(path)}"
    img = bpy.data.images.new(name, w, h, alpha=True, float_buffer=True)
    img.alpha_mode = 'CHANNEL_PACKED'
    img[IMAGE_KEY] = path
    return img


def _target_unit(recipe, image_name):
    """The top-level unit the image is drawn in, or None."""
    if not image_name:
        return None
    for i, unit in enumerate(recipe["stack"]):
        if image_name in _images_in(unit):
            return i
    return None


def run(path, recipe, image, stroke_target=None):
    """Composite recipe into image's GPU texture. stroke_target: the image being painted - start from the cached
    backdrop under its unit when there is one."""
    w, h = recipe["w"], recipe["h"]
    live = _live.setdefault(path, _Live(path))
    recipe_json = json.dumps(recipe, sort_keys=True)
    r = _Run(w, h)
    t0 = time.perf_counter()
    saved = (gpu.state.blend_get(), gpu.state.depth_test_get(), gpu.state.depth_mask_get())
    gpu.state.blend_set('NONE')
    gpu.state.depth_test_set('NONE')
    gpu.state.depth_mask_set(False)
    try:
        target = _target_unit(recipe, stroke_target) if stroke_target else None
        if live.cache is not None and (live.cache[0] != recipe_json or live.cache[1] != target
                                       or live.cache[2].width != w or live.cache[2].height != h):
            live.cache = None
        start, backdrop, mark = 0, None, None
        if target is not None and live.cache is not None:
            start, backdrop = target, live.cache[3]
        elif target is not None:
            def keep(tex, target=target):
                saved_tex = gpu.types.GPUTexture((w, h), format='RGBA32F')
                if tex is None:
                    saved_tex.clear(format='FLOAT', value=(0.0, 0.0, 0.0, 0.0))
                    live.cache = (recipe_json, target, saved_tex, None)
                else:
                    r.copy(tex, saved_tex)
                    live.cache = (recipe_json, target, saved_tex, saved_tex)
            mark = (target, keep)
        result = r.stack(recipe["stack"], backdrop, start=start, mark=mark)
        if live.final is None or live.final.width != w or live.final.height != h:
            live.final = gpu.types.GPUTexture((w, h), format='RGBA32F')
            live.mips = None
        if result is None:
            live.final.clear(format='FLOAT', value=(0.0, 0.0, 0.0, 0.0))
        else:
            r.draw(OP_OUTPUT, live.final, src=result, kind=SRC_TEX)
            if result is not backdrop:
                _pool.give(result)
        _deliver(r, live, image)
    finally:
        gpu.state.blend_set(saved[0])
        gpu.state.depth_test_set(saved[1])
        gpu.state.depth_mask_set(saved[2])
    live.recipe_json = recipe_json
    return r.passes, time.perf_counter() - t0


def _deliver(r, live, image):
    """live.final into every mip level of image's GPU texture."""
    tex = gpu.texture.from_image(image)
    w, h = live.final.width, live.final.height
    if tex.width != w or tex.height != h:
        return
    if live.mips is None:
        live.mips = []
        lw, lh = w, h
        while lw > 1 or lh > 1:
            lw, lh = max(1, lw // 2), max(1, lh // 2)
            live.mips.append(gpu.types.GPUTexture((lw, lh), format='RGBA16F'))
    _write_level(r, live.final, tex, 0)
    src = live.final
    sh = _shader("mip")
    for level, dst in enumerate(live.mips, 1):
        with r.fb(dst).bind():
            gpu.state.viewport_set(0, 0, dst.width, dst.height)
            sh.bind()
            sh.uniform_sampler("src", src)
            _shader("quad").draw(sh)
        if not _write_level(r, dst, tex, level):
            break
        src = dst


def _write_level(r, src, tex, level):
    try:
        fb = gpu.types.GPUFrameBuffer(color_slots={"texture": tex, "mip": level})
    except Exception:
        return False
    sh = _shader("copy")
    with fb.bind():
        gpu.state.viewport_set(0, 0, src.width, src.height)
        sh.bind()
        sh.uniform_sampler("src", src)
        _shader("quad").draw(sh)
    return True


# --- requests -----------------------------------------------------------------------------------------------------

_pending = set()
stats = {"runs": 0, "stroke_runs": 0, "last_ms": 0.0, "last_passes": 0, "cpu_syncs": 0, "cpu_ms": 0.0}


def _schedule():
    if _pending and not bpy.app.timers.is_registered(_flush):
        bpy.app.timers.register(_flush, first_interval=0.0)
    if _pending:
        _ensure_tick()


def request(props):
    """Composite the connected PSD again, soon (a timer: after the operator that asked, before the next draw)."""
    if not props.active_psd_path or not available():
        return
    _pending.add(props.active_psd_path)
    _schedule()


def request_images(images):
    """Images got new pixels from Python (reloads): composite the PSDs that show them."""
    if not available():
        return
    for img in images:
        path = img.get("psd_path") if img is not None else None
        if path and _group_is_gpu(path):
            _pending.add(path)
    _schedule()


def request_all():
    if not available():
        return
    for img in bpy.data.images:
        path = img.get(IMAGE_KEY)
        if path and _group_is_gpu(path):
            _pending.add(path)
    _schedule()


def effects_changed(path):
    """fx_preview rewrote effect pages mid-stroke (rectangles may have grown): plan again before the next stroke
    composite. Called from its timer, never a draw handler."""
    live = _live.get(path)
    props = _props_for(path)
    if live is None or props is None or not _group_is_gpu(path):
        return
    try:
        live.recipe = plan(props)
    except Exception as e:
        print(f"BPSD: could not plan the GPU composite: {e}")


def _holder(path):
    return next((g for g in bpy.data.node_groups if g.get(HOLDER_KEY) == path), None)


def keep_images(ng, path, pages=()):
    """No node samples the layer images or effect pages in a GPU tree, and Blender doesn't save an image nobody
    uses: a node group of their own, used by no material (a fake user saves it), has an unlinked texture node for
    every layer and mask image of the PSD and the pages its recipe uses. A saved .blend then keeps them (packed)
    and its composite can be run again from the recipe after opening it.

    They must not hang from the PSD's group: ID pointers in its custom properties lost their users to drawing
    (Blender 5.2 copies a drawn material's node groups without counting those users, but uncounts them when it
    frees the copy), so the images reached 0 users and the next save dropped them."""
    if KEEP_KEY in ng:
        del ng[KEEP_KEY]            # first: it takes the images' old users with it
    images = {img.name: img for img in bpy.data.images
              if img.get("psd_path") == path and (img.get("bpsd_managed") or img.name in pages)}
    holder = _holder(path)
    if holder is None:
        if not images:
            return
        holder = bpy.data.node_groups.new(f".BPSD Images {os.path.basename(path)}", 'ShaderNodeTree')
        holder[HOLDER_KEY] = path
    if not holder.use_fake_user:
        holder.use_fake_user = True
    held = set()
    for node in list(holder.nodes):
        name = node.image.name if node.image is not None else None
        if name in images and name not in held:
            held.add(name)
        else:
            holder.nodes.remove(node)
    for name in sorted(images.keys() - held):
        holder.nodes.new('ShaderNodeTexImage').image = images[name]


def release_images(path):
    """The PSD's group is a node tree now, whose own nodes hold the images."""
    holder = _holder(path)
    if holder is not None:
        bpy.data.node_groups.remove(holder)


def _saved_recipe(path):
    img = composite_image(path, 0, 0, create=False)
    try:
        return json.loads(img.get(RECIPE_KEY, "")) if img is not None else None
    except ValueError:
        return None


@persistent
def _hold_images(*_args):
    """Before a save and after loading a .blend: every GPU tree's images are held, and those of a tree that is gone
    or that nothing uses aren't. After loading this also moves files with KEEP_KEY over, before anything is drawn."""
    try:
        paths = {img.get(IMAGE_KEY) for img in bpy.data.images if img.get(IMAGE_KEY)}
        for path in paths:
            ng = bpy.data.node_groups.get(ui_ops.get_psd_group_name(path))
            if is_gpu_tree(ng) and ng.users > 0:
                keep_images(ng, path, _walk(_saved_recipe(path), ("page",)))
        for holder in [g for g in bpy.data.node_groups if g.get(HOLDER_KEY)]:
            ng = bpy.data.node_groups.get(ui_ops.get_psd_group_name(holder[HOLDER_KEY]))
            if not is_gpu_tree(ng) or ng.users == 0:
                bpy.data.node_groups.remove(holder)
    except Exception as e:
        print(f"BPSD: could not hold the layer images for the .blend: {e}")


def _group_is_gpu(path):
    return is_gpu_tree(bpy.data.node_groups.get(ui_ops.get_psd_group_name(path)))


def _props_for(path):
    for scene in bpy.data.scenes:
        props = getattr(scene, "bpsd_props", None)
        if props is not None and props.active_psd_path == path and len(props.layer_list):
            return props
    return None


def composite_now(path, nudge_tree=True, stroke_target=None):
    """Plan (from the connected layer list, else the recipe kept on the image), run and deliver."""
    if not can_run():
        return None
    props = _props_for(path)
    ng = bpy.data.node_groups.get(ui_ops.get_psd_group_name(path))
    if not is_gpu_tree(ng):
        return None
    live = _live.get(path)
    if stroke_target is not None:
        if live is None or live.recipe is None:
            return None             # a full run comes first (never plan in a draw handler)
        recipe = live.recipe
    elif props is not None:
        recipe = plan(props)
    else:
        recipe = _saved_recipe(path)
        if recipe is None:
            return None
        missing = [n for n in _walk(recipe, ("img", "mask", "page")) if n not in bpy.data.images]
        if missing:
            # They would draw white: the composite saved with the file is right
            print(f"BPSD: {len(missing)} layer images aren't in this file, showing the saved composite of "
                  f"{os.path.basename(path)}. Open the PSD in the sidebar to load them.")
            return None
    image = composite_image(path, recipe["w"], recipe["h"])
    passes, seconds = run(path, recipe, image, stroke_target=stroke_target)
    stats["last_ms"], stats["last_passes"] = seconds * 1000.0, passes
    if stroke_target is None:
        stats["runs"] += 1
        if props is not None:
            keep_images(ng, path, _walk(recipe, ("page",)))
        text = json.dumps(recipe, sort_keys=True)
        if image.get(RECIPE_KEY) != text:
            image[RECIPE_KEY] = text
    else:
        stats["stroke_runs"] += 1
    live = _live[path]
    live.recipe = recipe
    live.cpu_due = time.perf_counter() + CPU_SYNC_DELAY
    if nudge_tree:
        nudge(ng)
    if not bpy.app.background:
        _ensure_tick()
    return passes


def _flush():
    paths = list(_pending)
    _pending.clear()
    for path in paths:
        try:
            composite_now(path)
        except Exception as e:
            print(f"BPSD: GPU compositing failed for {path}: {e}")
    return None


def nudge(ng):
    """A value change in the group: EEVEE draws again (a new uniform, no new shader)."""
    for node in ng.nodes:
        if node.get(NUDGE_KEY):
            sock = node.outputs[0]
            sock.default_value = 1e-9 if sock.default_value == 0.0 else 0.0
            return


def _sync_cpu(live):
    """The composite into the image's CPU pixels: renders, bakes and re-uploads see it."""
    image = composite_image(live.path, 0, 0, create=False)
    if image is None or live.final is None or tuple(image.size) != (live.final.width, live.final.height):
        return
    t = time.perf_counter()
    buf = live.final.read()
    buf.dimensions = live.final.width * live.final.height * 4
    image.pixels.foreach_set(buf)
    stats["cpu_syncs"] += 1
    stats["cpu_ms"] = (time.perf_counter() - t) * 1000.0


def sync_cpu_now(due_only=False):
    """Write the composites' CPU pixels now (tests, renders, bakes). due_only: only those not written since their
    last composite."""
    for live in _live.values():
        if live.final is not None and (live.cpu_due is not None or not due_only):
            _sync_cpu(live)
            live.cpu_due = None


def up_to_date():
    """Composite what's pending and write the CPU pixels renders and bakes read, now (main thread only). The render
    and bake handlers call it; a script that bakes with bpy.ops.object.bake() in the same tick as an edit must call
    it first: Blender runs no bake handler for a bake that isn't a job."""
    try:
        if _pending:
            _flush()
        sync_cpu_now(due_only=True)
    except Exception as e:
        print(f"BPSD: could not bring the GPU composite up to date for the render: {e}")


# A render job's request to _tick: (asked, done)
_render_sync = [False, threading.Event()]


@persistent
def _before_render(*_args):
    """Renders and bakes read the composite's CPU pixels: composite what's pending and write them now. Renders run
    from Python call this on the main thread; F12 renders and bakes run it on their job's thread, which must not
    touch the GPU, so _tick does it on the main thread while the job waits (it reads no image before this returns)."""
    if not _live and not _pending:
        return
    if threading.current_thread() is threading.main_thread():
        up_to_date()
        return
    if not _pending and all(live.cpu_due is None for live in _live.values()):
        return
    done = _render_sync[1]
    done.clear()
    _render_sync[0] = True
    if not done.wait(2.0):
        print("BPSD: the GPU composite could not be brought up to date for the render in time")


# --- painting -----------------------------------------------------------------------------------------------------

def _draw_pre_view():
    """While a stroke is on, composite the painted PSD before EEVEE draws."""
    if not _live:
        return
    try:
        if not ui_ops.paint_stroke_active():
            return
        scene = bpy.context.scene
        props = getattr(scene, "bpsd_props", None) if scene else None
        if props is None or props.active_psd_path not in _live or not _group_is_gpu(props.active_psd_path):
            return
        live = _live[props.active_psd_path]
        now = time.perf_counter()
        if now - live.last_stroke < STROKE_INTERVAL:
            return
        target = ui_ops.paint_target_image(props)
        if target is None:
            return
        live.last_stroke = now
        live.stroked = True
        composite_now(props.active_psd_path, nudge_tree=False, stroke_target=target.name)
    except Exception as e:
        print(f"BPSD: GPU compositing during the stroke failed: {e}")


def _tick():
    """After a stroke: composite once more (with a nudge, so EEVEE draws it); CPU pixels when they're due, or now
    when a render job waits for them."""
    if _render_sync[0]:
        _render_sync[0] = False
        up_to_date()
        _render_sync[1].set()
    if not _live:
        return 0.1 if _pending else 0.5
    stroke = ui_ops.paint_stroke_active()
    now = time.perf_counter()
    for path, live in list(_live.items()):
        if live.stroked and not stroke:
            live.stroked = False
            try:
                composite_now(path)
            except Exception as e:
                print(f"BPSD: GPU compositing after the stroke failed: {e}")
        if live.cpu_due is not None and now >= live.cpu_due and not stroke:
            live.cpu_due = None
            try:
                _sync_cpu(live)
            except Exception as e:
                print(f"BPSD: could not copy the GPU composite to its image: {e}")
    return 0.1


def _ensure_tick():
    if not bpy.app.timers.is_registered(_tick):
        bpy.app.timers.register(_tick, first_interval=0.1, persistent=True)


# --- the node group -----------------------------------------------------------------------------------------------

def build_nodes(b, props, uv):
    """The GPU tree's part of node_ops._build_psd_tree: (colour, alpha) sockets of the composite, colour straight
    and scene linear. b is the _PSDBuilder."""
    image = composite_image(props.active_psd_path, props.psd_width, props.psd_height)
    tex = b.new('ShaderNodeTexImage', b.x, 0, label="GPU Composite")
    node_ops._set(tex, "image", image)
    node_ops._set(tex, "interpolation", node_ops.get_interpolation_mode(props))
    b.links.new(uv, tex.inputs['Vector'])
    b.x += b.COLUMN + 60
    straight = b.new('ShaderNodeVectorMath', b.x, 0, role="Unpremultiply")
    node_ops._set(straight, "operation", 'DIVIDE')
    b.links.new(tex.outputs['Color'], straight.inputs[0])
    b.links.new(tex.outputs['Alpha'], straight.inputs[1])
    b.x += b.COLUMN

    paint = b.new('ShaderNodeTexImage', b.x - 2 * b.COLUMN, -400, label="Paint Target")
    paint[PAINT_KEY] = True
    target = _paint_image(props)
    node_ops._set(paint, "image", target)
    node_ops._set(paint, "interpolation", node_ops.get_interpolation_mode(props))
    b.links.new(uv, paint.inputs['Vector'])
    value = b.new('ShaderNodeValue', b.x - b.COLUMN, -250, label="Nudge")
    value[NUDGE_KEY] = True
    mix = b.new('ShaderNodeMix', b.x, 0, label="Paint Slot")
    node_ops._set(mix, "data_type", 'RGBA')
    b.links.new(value.outputs[0], node_ops._sock(mix.inputs, 'Factor_Float'))
    b.links.new(straight.outputs[0], node_ops._sock(mix.inputs, 'A_Color'))
    b.links.new(paint.outputs['Color'], node_ops._sock(mix.inputs, 'B_Color'))
    b.x += b.COLUMN
    return node_ops._sock(mix.outputs, 'Result_Color'), tex.outputs['Alpha']


def _paint_image(props):
    img = ui_ops.paint_target_image(props)
    if img is not None and img.get("psd_path") == props.active_psd_path:
        return img
    return None


def set_paint_target(props, image):
    """The GPU tree's Paint Target node holds image (Material-mode painting finds its slot there)."""
    if image is None or not image.get("bpsd_managed") or image.get("psd_path") != props.active_psd_path:
        return
    ng = bpy.data.node_groups.get(ui_ops.get_psd_group_name(props.active_psd_path))
    if not is_gpu_tree(ng):
        return
    for node in ng.nodes:
        if node.get(PAINT_KEY) and node.image != image:
            node.image = image


# --- registration -------------------------------------------------------------------------------------------------

_draw_handle = None


def _reset():
    global _pool
    _live.clear()
    _pending.clear()
    _adjust_cache.clear()
    _previews.clear()
    _pool = None


@persistent
def _load_post(*_args):
    _reset()
    _hold_images()
    if available():
        bpy.app.timers.register(lambda: (request_all(), None)[1], first_interval=0.5)
    elif bpy.app.background:
        # Command-line renders: no timers run, so composite now (Cycles and EEVEE read the CPU pixels)
        paths = {img.get(IMAGE_KEY) for img in bpy.data.images if img.get(IMAGE_KEY) and img.get(RECIPE_KEY)}
        paths = [p for p in paths if _group_is_gpu(p)]
        if paths and can_run():
            for path in paths:
                try:
                    composite_now(path, nudge_tree=False)
                except Exception as e:
                    print(f"BPSD: GPU compositing failed for {path}: {e}")
            sync_cpu_now()


@persistent
def _undo_post(*_args):
    request_all()


_HANDLERS = (("load_post", _load_post), ("save_pre", _hold_images), ("undo_post", _undo_post), ("redo_post", _undo_post),
             ("render_init", _before_render), ("render_pre", _before_render), ("object_bake_pre", _before_render))


def register():
    global _draw_handle
    if gpu is None:
        return
    if _draw_handle is None and not bpy.app.background:
        _draw_handle = bpy.types.SpaceView3D.draw_handler_add(_draw_pre_view, (), 'WINDOW', 'PRE_VIEW')
    for name, fn in _HANDLERS:
        handlers = getattr(bpy.app.handlers, name, None)
        if handlers is not None and fn not in handlers:
            handlers.append(fn)


def unregister():
    global _draw_handle
    if _draw_handle is not None:
        bpy.types.SpaceView3D.draw_handler_remove(_draw_handle, 'WINDOW')
        _draw_handle = None
    for name, fn in _HANDLERS:
        handlers = getattr(bpy.app.handlers, name, None)
        if handlers is not None and fn in handlers:
            handlers.remove(fn)
    for fn in (_tick, _flush):
        if bpy.app.timers.is_registered(fn):
            bpy.app.timers.unregister(fn)
    _reset()
    _shaders.clear()
