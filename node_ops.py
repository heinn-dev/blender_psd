import bisect
import json
import math
import os
import bpy
import numpy as np
from . import adjust_math, atlas, fx_preview, psd_engine, ui_ops

# How the PSD node graph reproduces Photoshop's composite.
#
# Photoshop blends 8-bit documents on the sRGB-encoded values, while Blender's
# shader nodes work in scene-linear. Blending linear values is why Overlay,
# Soft Light, Screen and friends - and even Normal over soft edges - drifted
# from Photoshop. So every layer colour is encoded back to sRGB right after its
# texture, the whole stack is composited in that space, and the result is
# decoded to linear once at the output.
#
# The compositing follows Photoshop rather than Blender's Mix node, all of it
# checked pixel-for-pixel against Photoshop renders (within 2/255 in EEVEE):
#   - Blend modes use Photoshop's formulas (Soft Light is the W3C one, Hue,
#     Saturation, Color and Luminosity use Photoshop's luminosity model, not HSV).
#   - A layer is composited with the general formula, so a blend mode only
#     applies where there is something underneath: over transparent pixels a
#     layer shows its own colour, as in Photoshop.
#   - Clipped layers are applied on top of their base layer without growing its
#     coverage. The base layer's opacity, visibility and blend mode then apply
#     to the clipping group as a whole ("Blend Clipped Layers as Group").
#   - Groups that are not Pass Through are composited in isolation and then
#     blended as a single layer.
#   - Pass Through groups composite their children straight onto what is
#     below, then fade that result against the backdrop by the group's opacity
#     and mask - the group fades as one, not child by child.
#   - A Pass Through group that has clipped layers on it is treated as an
#     isolated Normal group. That is exact when its children are Normal; with
#     other modes inside Photoshop does something in between.
#   - Hue/Saturation, Curves, Levels, Gradient Map and Posterize layers recolour what is below
#     them and are then blended back over it by their blend mode, opacity and
#     mask. They never add coverage: over transparent pixels they do nothing.
#     Other adjustment kinds show the sidebar's stand-in colour instead.
#   - Fill opacity scales a layer's own pixels like opacity, but not its effects.
#   - Layer effects (fx_preview bakes their maps; see fx_unit). A layer with
#     effects is composited twice: "inside", the layer content at fill over the
#     backdrop, then (bottom to top) its inner glows, inner shadows, the inside
#     parts of its strokes and the bevel's inside part; and "outside", the bare
#     backdrop, then the outside parts of its strokes and the bevel's. The two
#     are mixed by the layer's coverage (alpha x mask) and the result faded
#     against the backdrop by opacity. Drop shadows, then outer glows, go under
#     both, except that the layer knocks out outer glows, and drop shadows when
#     "Layer Knocks Out Drop Shadow" is on (the default), keeping them off the
#     inside: that is how Photoshop shows a shadow through partly transparent
#     pixels in full but not through fill. Each effect part is a layer of its
#     own colour, mode and opacity; of several effects of a kind the first is
#     on top. Measured against Photoshop: bevels within 2.4/255, shadows, glows
#     and inner shadows within 2/255 (99th percentile), strokes within 1/255
#     but for some edge pixels (see matte_bake).
#   - Effects on a clipped layer are computed from its own pixels and
#     composited over its base's colour like those of any layer; the clipping
#     group keeps the base's coverage. The base's own effects go over its
#     clipped layers.
#   - A group's effects are computed from its merged result: the alpha of its
#     children on transparency (their opacity, fill, masks and effects count,
#     clipped and adjustment layers don't), times the group mask, in 8 bits
#     (fx_preview). An isolated group with effects renders exactly like one
#     layer of its merged pixels with them (Photoshop renders match pixel for
#     pixel). A Pass Through group's children still go straight onto the
#     backdrop (onto the drop shadows it doesn't knock out); for its effects
#     that result is divided back by the merged alpha, as if it were a layer of
#     that colour, which is then faded by fill and mixed by coverage like a
#     layer's content (within 2/255, p99, of Photoshop's renders).
#   - A group's Fill fades its content like a layer's, its effects excepted;
#     without effects it acts as opacity. Isolated or Pass Through alike.
#
# Each blend mode is a shared node group (".BPSD Blend <Mode>"), so changing a
# layer's mode only swaps the node_tree of one group node.
#
# Rebuilds happen in place (build_psd_tree): Blender runs an update of the whole
# tree for every node, link or value it is given from Python, so each costs time
# in proportion to the tree's size (detail_wood, 238 nodes: a link ~0.6 ms, a
# value ~0.25 ms; labels, parents and ID properties nothing), and building a few
# hundred nodes from scratch grows with the square of the stack (~240 ms). The
# builder takes back the previous build's nodes by role - layer, label and node
# group, in order - writes only values that differ (_set), sets every position in
# one call and changes only the links that differ. A layer's nodes carry two keys,
# each with a count for the nodes of the same role: its ID ("bpsd_key") and its
# place in the stack ("bpsd_place"). Where a group
# (or the root) holds the same layers as at the last build, only reordered, nodes
# are taken back by place: moving a layer past one made of the same nodes then
# changes values (images, opacities) and no link. Elsewhere - layers moved in or
# out, added, deleted - by ID, which keeps the most nodes where they were. EEVEE
# compiles only when the generated shader code changes, which values don't (~1 s
# for detail_wood with OpenGL when it does).

# Cycles before 5.1 needs the "Sequence" gates (see sequenced_uv); later Blenders build without them: fewer nodes
# and links, and EEVEE compiles a little faster.
SEQUENCE_GATES = bpy.app.version < (5, 1, 0)

# Bump when the generated graph changes shape: trees built by an older version
# are rebuilt instead of patched by the update operator. A tree built with the
# gates and one without count as different versions.
GRAPH_VERSION = 15 + (0 if SEQUENCE_GATES else 1000)

# EEVEE compiles a material that can be see-through several times over (its depth and shadow passes evaluate the
# whole tree for the alpha), an opaque one once: on colors28, ~2 s of frozen viewport against ~0.5 s for each new
# stack. Out Shader leaves out its Transparent mix when nothing in the stack can be see-through (composite_opaque),
# which makes a material wired to it opaque.
OPAQUE_KEY = "bpsd_opaque"
# On an image: {"source": what its pixels came from, "opaque": all opaque} (see image_opaque)
IMAGE_OPAQUE_KEY = "bpsd_all_opaque"

# Bump when a shared group's contents change; stale groups are rebuilt in place.
SHARED_GROUP_VERSION = 2

EPS = 1e-6

# (identifier, label, number). The number is what .blend files store, so it
# must never change; it matches the position each mode had in the old list.
_MODES = (
    ('NORMAL', "Normal", 0),
    ('DISSOLVE', "Dissolve", 23),
    None,
    ('DARKEN', "Darken", 4),
    ('MULTIPLY', "Multiply", 1),
    ('COLORBURN', "Color Burn", 7),
    ('LINEARBURN', "Linear Burn", 8),
    ('DARKERCOLOR', "Darker Color", 24),
    None,
    ('LIGHTEN', "Lighten", 5),
    ('SCREEN', "Screen", 2),
    ('COLORDODGE', "Color Dodge", 6),
    ('LINEARDODGE', "Linear Dodge (Add)", 9),
    ('LIGHTERCOLOR', "Lighter Color", 25),
    None,
    ('OVERLAY', "Overlay", 3),
    ('SOFTLIGHT', "Soft Light", 10),
    ('HARDLIGHT', "Hard Light", 11),
    ('VIVIDLIGHT', "Vivid Light", 12),
    ('LINEARLIGHT', "Linear Light", 13),
    ('PINLIGHT', "Pin Light", 14),
    ('HARDMIX', "Hard Mix", 26),
    None,
    ('DIFFERENCE', "Difference", 15),
    ('EXCLUSION', "Exclusion", 16),
    ('SUBTRACT', "Subtract", 17),
    ('DIVIDE', "Divide", 18),
    None,
    ('HUE', "Hue", 19),
    ('SATURATION', "Saturation", 20),
    ('COLOR', "Color", 21),
    ('LUMINOSITY', "Luminosity", 22),
)

# Built once: dynamic enum callbacks must return strings that stay alive.
LAYER_BLEND_ITEMS = [None if m is None else (m[0], m[1], "", m[2]) for m in _MODES]

# Groups used to have Pass Through inserted second, which shifted every later
# mode up by one. Keep those numbers so saved files read back the same.
GROUP_BLEND_ITEMS = (
    [('NORMAL', "Normal", "", 0), ('PASSTHROUGH', "Pass Through", "", 1)]
    + [None if m is None else (m[0], m[1], "", m[2] + 1) for m in _MODES[1:]]
)

BLEND_LABELS = {m[0]: m[1] for m in _MODES if m}


def get_effective_visibility(item):
    return item.is_visible


def effective_opacity(item):
    if item.layer_type == 'UNKNOWN':
        return 0.0
    return item.opacity if get_effective_visibility(item) else 0.0


def fill_opacity(item):
    """Photoshop's Fill: fades a layer's own pixels (a group's content) but not its effects."""
    return item.fill_opacity


def image_opaque(img):
    """Whether every pixel of img is fully opaque. Kept on the image for what its pixels came from (the source
    digest, or Blender's own pixels): reading them costs ~40 ms at 2048 px. Paint on it keeps the verdict until it's
    saved or reloaded, so erasing on what was opaque shows once it's saved."""
    if img is None:
        return False
    source = img.get(ui_ops.SRC_DIGEST, "")
    cached = img.get(IMAGE_OPAQUE_KEY)
    if cached is not None and "opaque" in cached and (img.is_dirty or cached.get("source") == source):
        return bool(cached["opaque"])
    try:
        w, h = img.size
        if w * h == 0:
            return False
        px = np.empty(w * h * 4, dtype=np.float32)
        img.pixels.foreach_get(px)
        opaque = bool(px[3::4].min() >= 1.0 - 1.0 / 512)
    except Exception:
        return False
    img[IMAGE_OPAQUE_KEY] = {"source": source, "opaque": opaque}
    return opaque


def composite_opaque(props, parent_index=-1):
    """Whether the composite of parent_index's children (the whole stack at -1) is opaque everywhere: its lowest
    shown unit is an opaque, full-canvas layer (or a group like that) at full opacity and fill with no mask in the
    graph. Every layer above can only add coverage. (Knockout could take it away; it isn't drawn.)"""
    layers = props.layer_list
    for index, item in reversed(get_immediate_children(layers, parent_index)):
        if item.is_clipping_mask or not get_effective_visibility(item) or is_live_adjustment(item):
            continue
        if item.opacity < 1.0 or fill_opacity(item) < 1.0:
            return False
        if item.has_mask and item.mask_enabled:
            mask = ui_ops.find_loaded_image(props.active_psd_path, index, True, item.layer_id)
            if mask is not None and not (item.mask_blank and not mask.is_dirty and not is_selected_mask(props, index)):
                return False
        if item.layer_type == 'GROUP':
            return composite_opaque(props, index)
        if item.layer_type != 'LAYER':
            return False
        return image_opaque(ui_ops.find_loaded_image(props.active_psd_path, index, False, item.layer_id))
    return False


def get_immediate_children(layer_list, parent_index):
    children = []

    if parent_index == -1:
        target_indent = 0
        start_i = 0
    else:
        target_indent = layer_list[parent_index].indent + 1
        start_i = parent_index + 1

    for i in range(start_i, len(layer_list)):
        item = layer_list[i]
        if parent_index != -1 and item.indent <= layer_list[parent_index].indent:
            break
        if item.indent == target_indent:
            children.append((i, item))

    return children


def has_clipped_layers(layer_list, index):
    """Whether the sibling directly above layer_list[index] clips onto it."""
    indent = layer_list[index].indent
    for i in range(index - 1, -1, -1):
        item = layer_list[i]
        if item.indent > indent:
            continue                   # inside an upper sibling group
        if item.indent < indent:
            return False               # reached the parent
        return item.is_clipping_mask
    return False


def is_isolated(item, has_clips):
    """Pass Through groups composite into their backdrop unless something clips onto them."""
    return not (item.layer_type == 'GROUP' and item.blend_mode == 'PASSTHROUGH' and not has_clips)


# Adjustment kinds the preview computes (photoshopapi's adjustment_type names)
LIVE_ADJUSTMENTS = {'hue_saturation', 'curves', 'levels', 'gradient_map', 'posterize', 'invert', 'threshold',
                    'brightness_contrast', 'exposure', 'color_balance', 'black_and_white'}
# Fill layers the preview draws: content of their own, not a recolouring of what is under them
FILL_ADJUSTMENTS = {'solid_color', 'gradient_fill'}


def adjustment_settings(item):
    """Decoded settings of an adjustment layer the preview computes, else None."""
    if item.layer_type != 'ADJUSTMENT' or item.adjustment_type not in LIVE_ADJUSTMENTS:
        return None
    if item.adjustment_type == 'invert':
        return {}                       # nothing to set
    if not item.adjustment_data:
        return None
    try:
        return json.loads(item.adjustment_data)
    except ValueError:
        return None


def is_live_adjustment(item):
    return adjustment_settings(item) is not None


def fill_settings(item):
    """Decoded settings of a Solid Color or Gradient Fill layer (adjust_math's format), else None."""
    if item.layer_type != 'ADJUSTMENT' or item.adjustment_type not in FILL_ADJUSTMENTS or not item.adjustment_data:
        return None
    try:
        return json.loads(item.adjustment_data)
    except ValueError:
        return None


def is_fill(item):
    return fill_settings(item) is not None


def is_drawn_empty(item):
    """A text or shape layer the PSD has no pixels for: drawn transparent, its effects and clipped layers left
    out (as they would draw nothing on it anyway)."""
    return item.layer_type in psd_engine.STORED_PIXEL_TYPES and not item.stored_pixels


def fill_color_at(settings, t):
    """sRGB-encoded colour of a gradient at t, as gradient maps draw it (adjust_math.fill_lut's color_at)."""
    return [_srgb_encode(c) for c in gradient_color(settings, t)]


def fill_image(props, item, settings):
    """A gradient fill drawn into a canvas-sized image for the node tree (numpy, adjust_math.render_fill), drawn
    again when its settings change."""
    w, h = max(int(props.psd_width), 1), max(int(props.psd_height), 1)
    name = f"BPSD Fill {item.layer_id} {os.path.basename(props.active_psd_path)}"[:63]
    key = json.dumps([settings, w, h], sort_keys=True)
    img = bpy.data.images.get(name)
    if img is not None and (tuple(img.size) != (w, h) or img.get("bpsd_fill_key") == key):
        if tuple(img.size) == (w, h):
            return img
        bpy.data.images.remove(img)
        img = None
    if img is None:
        img = bpy.data.images.new(name, width=w, height=h, alpha=True)
    pixels = adjust_math.render_fill(settings, w, h, fill_color_at, settings.get("layer_bounds"))
    img.pixels.foreach_set(np.ascontiguousarray(pixels[::-1]).ravel())
    img["bpsd_fill_key"] = key
    img.update()
    return img


def unit_blend_mode(item):
    if item.layer_type == 'ADJUSTMENT' and not is_live_adjustment(item) and not is_fill(item):
        return item.adj_vis_blend_mode
    if item.blend_mode == 'PASSTHROUGH':
        return 'NORMAL'
    return item.blend_mode


# ---------------------------------------------------------------------------
# Shared node groups
# ---------------------------------------------------------------------------

def _sock(sockets, identifier):
    for s in sockets:
        if s.identifier == identifier:
            return s
    raise KeyError(identifier)


class _Graph:
    """Expression builder for the shared groups.

    Every call adds one node and returns its output socket. Arguments are
    sockets (linked) or plain numbers (written into the input, broadcast to
    vectors). Nodes are laid out in columns by dependency depth.
    """

    def __init__(self, ng):
        self.nodes = ng.nodes
        self.links = ng.links
        self._depth = {}
        self._rows = {}

    def _wire(self, node, sockets, values):
        depth = 0
        for sock, val in zip(sockets, values):
            if val is None:
                continue
            if isinstance(val, bpy.types.NodeSocket):
                self.links.new(val, sock)
                depth = max(depth, self._depth.get(val.node.name, 0))
            elif sock.type in {'VECTOR', 'RGBA'}:
                n = len(sock.default_value)
                vals = tuple(val) if hasattr(val, '__len__') else (val,) * 3
                sock.default_value = (vals + (1.0,) * n)[:n]
            else:
                sock.default_value = val
        depth += 1
        self._depth[node.name] = depth
        row = self._rows.get(depth, 0)
        self._rows[depth] = row + 1
        node.location = (depth * 200, -row * 170)
        return depth

    @property
    def width(self):
        return (max(self._rows) + 1) * 200 if self._rows else 200

    def math(self, op, a, b=None, c=None, clamp=False):
        n = self.nodes.new('ShaderNodeMath')
        n.operation = op
        n.use_clamp = clamp
        self._wire(n, n.inputs, (a, b, c))
        return n.outputs[0]

    def vec(self, op, a, b=None, c=None, scale=None):
        n = self.nodes.new('ShaderNodeVectorMath')
        n.operation = op
        self._wire(n, n.inputs, (a, b, c, scale))
        return n.outputs['Value'] if op == 'DOT_PRODUCT' else n.outputs['Vector']

    def gamma(self, col, g):
        n = self.nodes.new('ShaderNodeGamma')
        self._wire(n, n.inputs, (col, g))
        return n.outputs[0]

    def mix(self, fac, a, b, data_type='RGBA', per_channel=False):
        n = self.nodes.new('ShaderNodeMix')
        n.data_type = data_type
        if per_channel:
            n.factor_mode = 'NON_UNIFORM'
        kind = {'RGBA': 'Color', 'VECTOR': 'Vector', 'FLOAT': 'Float'}[data_type]
        fac_id = 'Factor_Vector' if per_channel else 'Factor_Float'
        self._wire(n, [_sock(n.inputs, fac_id), _sock(n.inputs, 'A_' + kind), _sock(n.inputs, 'B_' + kind)], (fac, a, b))
        return _sock(n.outputs, 'Result_' + kind)

    def select(self, t, lo, hi):
        """Per channel: hi where t is 1, lo where it is 0."""
        return self.mix(t, lo, hi, 'VECTOR', per_channel=True)

    def step(self, x, edge):
        """Per channel 1 where x > edge, else 0. Only valid while x - edge is in (-1, 1]."""
        return self.vec('CEIL', self.vec('SUBTRACT', x, edge))

    def separate(self, col, mode='RGB'):
        n = self.nodes.new('ShaderNodeSeparateColor')
        n.mode = mode
        self._wire(n, n.inputs, (col,))
        return n.outputs[0], n.outputs[1], n.outputs[2]

    def combine(self, a, b, c, mode='RGB'):
        n = self.nodes.new('ShaderNodeCombineColor')
        n.mode = mode
        self._wire(n, n.inputs, (a, b, c))
        return n.outputs[0]

    def group(self, tree, **inputs):
        n = self.nodes.new('ShaderNodeGroup')
        n.node_tree = tree
        self._wire(n, [n.inputs[k] for k in inputs], list(inputs.values()))
        return n.outputs


def _sync_interface(ng, inputs, outputs):
    """Add missing sockets, never remove: links to existing ones must survive."""
    existing = {
        (item.name, item.in_out): item
        for item in ng.interface.items_tree
        if item.item_type == 'SOCKET'
    }
    for in_out, sockets in (('INPUT', inputs), ('OUTPUT', outputs)):
        for name, socket_type in sockets:
            item = existing.get((name, in_out))
            if item is None:
                ng.interface.new_socket(name=name, in_out=in_out, socket_type=socket_type)
            elif item.socket_type != socket_type:
                item.socket_type = socket_type


def _shared_group(name, inputs, outputs, body):
    ng = bpy.data.node_groups.get(name)
    if ng and ng.bl_idname == 'ShaderNodeTree' and ng.get("bpsd_version") == SHARED_GROUP_VERSION:
        return ng
    if ng is None or ng.bl_idname != 'ShaderNodeTree':
        ng = bpy.data.node_groups.new(name, 'ShaderNodeTree')

    ng.nodes.clear()
    _sync_interface(ng, inputs, outputs)

    g = _Graph(ng)
    gin = ng.nodes.new('NodeGroupInput')
    gin.location = (0, 0)
    results = body(g, *[gin.outputs[n] for n, _ in inputs])

    gout = ng.nodes.new('NodeGroupOutput')
    gout.location = (g.width, 0)
    for (out_name, _), sock in zip(outputs, results):
        ng.links.new(sock, gout.inputs[out_name])

    ng["bpsd_version"] = SHARED_GROUP_VERSION
    return ng


# --- colour space ----------------------------------------------------------

# The exact piecewise sRGB curves, as one expression each: the two pieces meet at the knee k (within 1e-5), so
#   f(c) = curve(max(c, k)) + slope * (min(c, k) - k)
# is the curve above k and the line below it, with no per-channel select. One node fewer per layer than step +
# select; every layer has an encode, and EEVEE's compile time grows with the node count (see GRAPH_VERSION).

def _encode_body(g, c):
    # scene linear -> sRGB
    k = 0.0031308
    hi = g.vec('MULTIPLY_ADD', g.gamma(g.vec('MAXIMUM', c, k), 1.0 / 2.4), 1.055, -0.055 - 12.92 * k)
    return (g.vec('MULTIPLY_ADD', g.vec('MINIMUM', c, k), 12.92, hi),)


def _decode_body(g, c):
    k = 0.04045
    hi = g.gamma(g.vec('MULTIPLY_ADD', g.vec('MAXIMUM', c, k), 1.0 / 1.055, 0.055 / 1.055), 2.4)
    return (g.vec('MULTIPLY_ADD', g.vec('MINIMUM', c, k), 1.0 / 12.92, g.vec('SUBTRACT', hi, k / 12.92)),)


def encode_group():
    return _shared_group(".BPSD sRGB Encode", [("Color", 'NodeSocketColor')],
                         [("Color", 'NodeSocketColor')], _encode_body)


def decode_group():
    return _shared_group(".BPSD sRGB Decode", [("Color", 'NodeSocketColor')],
                         [("Color", 'NodeSocketColor')], _decode_body)


# --- blend functions: A is the backdrop, B the layer ------------------------

def _clamp01(g, x):
    return g.vec('MINIMUM', g.vec('MAXIMUM', x, 0.0), 1.0)

def _burn(g, a, b):
    q = g.vec('DIVIDE', g.vec('SUBTRACT', 1.0, a), g.vec('MAXIMUM', b, EPS))
    return g.vec('MAXIMUM', g.vec('SUBTRACT', 1.0, q), 0.0)

def _dodge(g, a, b):
    return g.vec('MINIMUM', g.vec('DIVIDE', a, g.vec('MAXIMUM', g.vec('SUBTRACT', 1.0, b), EPS)), 1.0)

def _hard_light(g, a, b, cond):
    lo = g.vec('SCALE', g.vec('MULTIPLY', a, b), scale=2.0)
    inv = g.vec('MULTIPLY', g.vec('SUBTRACT', 1.0, a), g.vec('SUBTRACT', 1.0, b))
    hi = g.vec('MULTIPLY_ADD', inv, -2.0, 1.0)
    return g.select(g.step(cond, 0.5), lo, hi)

def _soft_light(g, a, b):
    s = g.vec('MULTIPLY_ADD', b, 2.0, -1.0)                          # 2b - 1
    lo = g.vec('MULTIPLY_ADD', s, g.vec('MULTIPLY', a, g.vec('SUBTRACT', 1.0, a)), a)
    poly = g.vec('MULTIPLY', g.vec('MULTIPLY_ADD', g.vec('MULTIPLY_ADD', a, 16.0, -12.0), a, 4.0), a)
    d = g.select(g.step(a, 0.25), poly, g.gamma(a, 0.5))
    hi = g.vec('MULTIPLY_ADD', s, g.vec('SUBTRACT', d, a), a)
    return g.select(g.step(b, 0.5), lo, hi)

def _lum(g, c):
    return g.vec('DOT_PRODUCT', c, (0.3, 0.59, 0.11))

def _min_max(g, c):
    r, gr, b = g.separate(c)
    return (g.math('MINIMUM', g.math('MINIMUM', r, gr), b),
            g.math('MAXIMUM', g.math('MAXIMUM', r, gr), b))

def _set_lum_body(g, c, lum):
    # ClipColor(C + (l - Lum(C))), as in the PDF / Photoshop non-separable modes.
    # Lum of the shifted colour is exactly l since the weights sum to 1.
    c = g.vec('ADD', c, g.math('SUBTRACT', lum, _lum(g, c)))
    n, x = _min_max(g, c)
    f_lo = g.math('DIVIDE', lum, g.math('MAXIMUM', g.math('SUBTRACT', lum, n), EPS))
    c_lo = g.vec('ADD', g.vec('SCALE', g.vec('SUBTRACT', c, lum), scale=f_lo), lum)
    c = g.mix(g.math('LESS_THAN', n, 0.0), c, c_lo, 'VECTOR')
    f_hi = g.math('DIVIDE', g.math('SUBTRACT', 1.0, lum), g.math('MAXIMUM', g.math('SUBTRACT', x, lum), EPS))
    c_hi = g.vec('ADD', g.vec('SCALE', g.vec('SUBTRACT', c, lum), scale=f_hi), lum)
    return (g.mix(g.math('GREATER_THAN', x, 1.0), c, c_hi, 'VECTOR'),)

def _set_lum(g, c, lum):
    tree = _shared_group(".BPSD Set Luminosity", [("Color", 'NodeSocketColor'), ("Luminosity", 'NodeSocketFloat')],
                         [("Color", 'NodeSocketColor')], _set_lum_body)
    return g.group(tree, Color=c, Luminosity=lum)[0]

def _set_sat(g, c, sat):
    n, x = _min_max(g, c)
    k = g.math('DIVIDE', sat, g.math('MAXIMUM', g.math('SUBTRACT', x, n), EPS))
    return g.vec('SCALE', g.vec('SUBTRACT', c, n), scale=k)

def _sat(g, c):
    n, x = _min_max(g, c)
    return g.math('SUBTRACT', x, n)

def _pick_by_lum(g, a, b, op):
    return g.mix(g.math(op, _lum(g, b), _lum(g, a)), a, b, 'RGBA')

# Photoshop's "special eight" modes don't fade an effect by its strength (shading or glow amount times opacity):
# they fade the effect's colour towards the mode's neutral colour (the one that changes nothing) and blend that at
# full strength. Plain layers fade normally. Hard Mix has no neutral colour and keeps the plain fade.
EFFECT_NEUTRAL = {'COLORBURN': 1.0, 'LINEARBURN': 1.0, 'COLORDODGE': 0.0, 'LINEARDODGE': 0.0, 'VIVIDLIGHT': 0.5,
                  'LINEARLIGHT': 0.5, 'DIFFERENCE': 0.0}

_BLEND_FUNCS = {
    'NORMAL':       lambda g, a, b: b,
    'DISSOLVE':     lambda g, a, b: b,        # random dither in Photoshop; this is its average
    'DARKEN':       lambda g, a, b: g.vec('MINIMUM', a, b),
    'MULTIPLY':     lambda g, a, b: g.vec('MULTIPLY', a, b),
    'COLORBURN':    _burn,
    'LINEARBURN':   lambda g, a, b: g.vec('MAXIMUM', g.vec('MULTIPLY_ADD', a, 1.0, g.vec('SUBTRACT', b, 1.0)), 0.0),
    'DARKERCOLOR':  lambda g, a, b: _pick_by_lum(g, a, b, 'LESS_THAN'),
    'LIGHTEN':      lambda g, a, b: g.vec('MAXIMUM', a, b),
    'SCREEN':       lambda g, a, b: g.vec('MULTIPLY_ADD', b, g.vec('SUBTRACT', 1.0, a), a),
    'COLORDODGE':   _dodge,
    'LINEARDODGE':  lambda g, a, b: g.vec('MINIMUM', g.vec('ADD', a, b), 1.0),
    'LIGHTERCOLOR': lambda g, a, b: _pick_by_lum(g, a, b, 'GREATER_THAN'),
    'OVERLAY':      lambda g, a, b: _hard_light(g, a, b, a),
    'SOFTLIGHT':    _soft_light,
    'HARDLIGHT':    lambda g, a, b: _hard_light(g, a, b, b),
    'VIVIDLIGHT':   lambda g, a, b: g.select(g.step(b, 0.5),
                                             _burn(g, a, g.vec('SCALE', b, scale=2.0)),
                                             _dodge(g, a, g.vec('MULTIPLY_ADD', b, 2.0, -1.0))),
    'LINEARLIGHT':  lambda g, a, b: _clamp01(g, g.vec('ADD', a, g.vec('MULTIPLY_ADD', b, 2.0, -1.0))),
    'PINLIGHT':     lambda g, a, b: g.select(g.step(b, 0.5),
                                             g.vec('MINIMUM', a, g.vec('SCALE', b, scale=2.0)),
                                             g.vec('MAXIMUM', a, g.vec('MULTIPLY_ADD', b, 2.0, -1.0))),
    # 1 where a + b reaches 1; the half-step margin absorbs float error on 8-bit sums
    'HARDMIX':      lambda g, a, b: g.vec('MINIMUM', g.step(g.vec('ADD', a, b), 1.0 - 0.5 / 255.0), 1.0),
    'DIFFERENCE':   lambda g, a, b: g.vec('ABSOLUTE', g.vec('SUBTRACT', a, b)),
    'EXCLUSION':    lambda g, a, b: g.vec('MULTIPLY_ADD', g.vec('MULTIPLY', a, b), -2.0, g.vec('ADD', a, b)),
    'SUBTRACT':     lambda g, a, b: g.vec('MAXIMUM', g.vec('SUBTRACT', a, b), 0.0),
    'DIVIDE':       lambda g, a, b: g.vec('MINIMUM', g.vec('DIVIDE', a, g.vec('MAXIMUM', b, EPS)), 1.0),
    'HUE':          lambda g, a, b: _set_lum(g, _set_sat(g, b, _sat(g, a)), _lum(g, a)),
    'SATURATION':   lambda g, a, b: _set_lum(g, _set_sat(g, a, _sat(g, b)), _lum(g, a)),
    'COLOR':        lambda g, a, b: _set_lum(g, b, _lum(g, a)),
    'LUMINOSITY':   lambda g, a, b: _set_lum(g, a, _lum(g, b)),
}


def blend_group(mode):
    """Shared group computing Photoshop's B(backdrop, layer) for one blend mode."""
    if mode not in _BLEND_FUNCS:
        mode = 'NORMAL'
    func = _BLEND_FUNCS[mode]
    return _shared_group(
        f".BPSD Blend {BLEND_LABELS[mode]}",
        [("Backdrop", 'NodeSocketColor'), ("Layer", 'NodeSocketColor')],
        [("Color", 'NodeSocketColor')],
        lambda g, a, b: (func(g, a, b),),
    )


# --- compositing operators ------------------------------------------------

def _composite_body(g, cb, ab, cs, a_s, blended):
    # Photoshop's general formula, straight colours:
    #   Cs' = (1 - ab) Cs + ab B(Cb, Cs)
    #   ao  = as + ab (1 - as)
    #   Co  = (as Cs' + (1 - as) ab Cb) / ao
    cs = g.mix(ab, cs, blended, 'RGBA')
    wb = g.math('MULTIPLY', ab, g.math('SUBTRACT', 1.0, a_s))
    ao = g.math('ADD', a_s, wb)
    num = g.vec('ADD', g.vec('SCALE', cs, scale=a_s), g.vec('SCALE', cb, scale=wb))
    return g.vec('SCALE', num, scale=g.math('DIVIDE', 1.0, ao)), ao


def _effect_neutral_body(g, cb, ab, cs, a_s, blended):
    # An effect in a special mode (EFFECT_NEUTRAL): blended = B(Cb, Cs faded towards the neutral colour by as),
    # applied at full strength over the backdrop; where there is no backdrop the effect's own colour, as coverage:
    #   ao = ab + as (1 - ab)
    #   Co = (ab B + as (1 - ab) Cs) / ao
    wl = g.math('MULTIPLY', a_s, g.math('SUBTRACT', 1.0, ab))
    ao = g.math('ADD', ab, wl)
    num = g.vec('ADD', g.vec('SCALE', blended, scale=ab), g.vec('SCALE', cs, scale=wl))
    return g.vec('SCALE', num, scale=g.math('DIVIDE', 1.0, g.math('MAXIMUM', ao, EPS))), ao


def effect_neutral_group():
    return _shared_group(
        ".BPSD Effect Composite",
        [("Backdrop", 'NodeSocketColor'), ("Backdrop Alpha", 'NodeSocketFloat'),
         ("Layer", 'NodeSocketColor'), ("Layer Alpha", 'NodeSocketFloat'),
         ("Blended", 'NodeSocketColor')],
        [("Color", 'NodeSocketColor'), ("Alpha", 'NodeSocketFloat')],
        _effect_neutral_body,
    )


def _composite_normal_body(g, cb, ab, cs, a_s):
    # Normal mode: B(Cb, Cs) = Cs, and the general formula comes down to Co = lerp(Cb, Cs, as / ao).
    # 5 nodes instead of 9 plus a blend group, for what most layers are.
    ao = g.math('ADD', a_s, g.math('MULTIPLY', ab, g.math('SUBTRACT', 1.0, a_s)))
    return g.mix(g.math('DIVIDE', a_s, ao), cb, cs, 'RGBA'), ao


def composite_normal_group():
    return _shared_group(
        ".BPSD Composite Normal",
        [("Backdrop", 'NodeSocketColor'), ("Backdrop Alpha", 'NodeSocketFloat'),
         ("Layer", 'NodeSocketColor'), ("Layer Alpha", 'NodeSocketFloat')],
        [("Color", 'NodeSocketColor'), ("Alpha", 'NodeSocketFloat')],
        _composite_normal_body,
    )


def composite_group():
    return _shared_group(
        ".BPSD Composite",
        [("Backdrop", 'NodeSocketColor'), ("Backdrop Alpha", 'NodeSocketFloat'),
         ("Layer", 'NodeSocketColor'), ("Layer Alpha", 'NodeSocketFloat'),
         ("Blended", 'NodeSocketColor')],
        [("Color", 'NodeSocketColor'), ("Alpha", 'NodeSocketFloat')],
        _composite_body,
    )


def _pass_through_body(g, cb, ab, cg, ag, t):
    # Fade the group's result against the backdrop it was composited onto,
    # in premultiplied space.
    wb = g.math('MULTIPLY', g.math('SUBTRACT', 1.0, t), ab)
    wg = g.math('MULTIPLY', t, ag)
    ao = g.math('ADD', wb, wg)
    num = g.vec('ADD', g.vec('SCALE', cb, scale=wb), g.vec('SCALE', cg, scale=wg))
    return g.vec('SCALE', num, scale=g.math('DIVIDE', 1.0, ao)), ao


def pass_through_group():
    return _shared_group(
        ".BPSD Pass Through",
        [("Backdrop", 'NodeSocketColor'), ("Backdrop Alpha", 'NodeSocketFloat'),
         ("Group", 'NodeSocketColor'), ("Group Alpha", 'NodeSocketFloat'),
         ("Factor", 'NodeSocketFloat')],
        [("Color", 'NodeSocketColor'), ("Alpha", 'NodeSocketFloat')],
        _pass_through_body,
    )


def _fx_window_body(g, uv, u0, v0, u1, v1):
    # 1 inside [u0, u1) x [v0, v1) of the repeating UV tile, else 0: keeps an effect part to its own rectangle
    # of a page it shares
    u, v, _ = g.separate(uv)
    u = g.math('FRACT', u)
    v = g.math('FRACT', v)
    inside_u = g.math('MULTIPLY', g.math('GREATER_THAN', u, u0), g.math('LESS_THAN', u, u1))
    inside_v = g.math('MULTIPLY', g.math('GREATER_THAN', v, v0), g.math('LESS_THAN', v, v1))
    return (g.math('MULTIPLY', inside_u, inside_v),)


def _unpremultiply_body(g, cb, ab, cg, ag, k):
    # The colour (and alpha) a group result composited over the backdrop would have if its coverage were k
    # times as much: backdrop + (group - backdrop) k, in premultiplied space. k = 1 / the group's merged alpha.
    pb = g.vec('SCALE', cb, scale=ab)
    pg = g.vec('SCALE', cg, scale=ag)
    ao = g.math('ADD', ab, g.math('MULTIPLY', g.math('SUBTRACT', ag, ab), k), clamp=True)
    num = g.vec('ADD', pb, g.vec('SCALE', g.vec('SUBTRACT', pg, pb), scale=k))
    return _clamp01(g, g.vec('SCALE', num, scale=g.math('DIVIDE', 1.0, g.math('MAXIMUM', ao, EPS)))), ao


def unpremultiply_group():
    return _shared_group(
        ".BPSD Unpremultiply",
        [("Backdrop", 'NodeSocketColor'), ("Backdrop Alpha", 'NodeSocketFloat'),
         ("Group", 'NodeSocketColor'), ("Group Alpha", 'NodeSocketFloat'),
         ("Factor", 'NodeSocketFloat')],
        [("Color", 'NodeSocketColor'), ("Alpha", 'NodeSocketFloat')],
        _unpremultiply_body,
    )


def fx_window_group():
    return _shared_group(
        ".BPSD FX Window",
        [("UV", 'NodeSocketVector'), ("Min U", 'NodeSocketFloat'), ("Min V", 'NodeSocketFloat'),
         ("Max U", 'NodeSocketFloat'), ("Max V", 'NodeSocketFloat')],
        [("Factor", 'NodeSocketFloat')],
        _fx_window_body,
    )


# --- Hue/Saturation adjustment ---------------------------------------------
#
# Fitted against Photoshop's own renders: the master sliders and Colorize land
# within 2/255 (4 for extreme combinations), hue ranges within 4/255 (6 with
# all six ranges edited). A range at Saturation +100 is further off in a
# sliver at its falloff edge. psd-tools' apply_huesaturation was the starting
# point; where Photoshop disagreed with it, Photoshop won:
#   - Saturation sliders scale HSL saturation by m(s) = 1/(1-s) above 0 and
#     1+s below. A range blends its factor in by how far the pixel's hue is
#     inside it, and the master and range factors multiply before the result
#     is clipped. Applying them one after another with a clip in between, as
#     psd-tools does, was up to 51/255 off (master +60 with Reds -40).
#   - Colorize maps its hue through a curve of Photoshop's own, so the fully
#     saturated colour for each hue degree is a table measured in Photoshop
#     (_COLORIZE_MID). Plain HSL hues were up to 10/255 off. Colorize at hue,
#     saturation and lightness 0 still greys the image out.
# Lightness moves toward white or black before anything else; range lightness
# pulls channels toward the pixel's brightest or darkest one.

# Middle channel of Photoshop's colorize colour at saturation 100, lightness 0,
# for each hue degree (8-bit, measured). The other two channels are 0 and 255.
_COLORIZE_MID = bytes.fromhex(
    "0000070e0e151c1c22282f2f353b3b41474c4c5258585d6368686e7373797e8484898e8e94999f9fa5aaaab0b6bbbbc1c7c7cdd3d3dae0e7e7edf4f4ff"
    "fff4f4ede7e7e0dad3d3cdc7c7c1bbb6b6b0aaaaa59f9999948e8e89847e7e7973736e6868635d5858524c4c47413b3b352f2f28221c1c150e0e0700"
    "0000070e0e151c2222282f2f353b4141474c4c5258585d6368686e7373797e8484898e8e94999f9fa5aaaab0b6bbbbc1c7c7cdd3dadae0e7e7edf4ff"
    "fff4edede7e0e0dad3cdcdc7c1c1bbb6b0b0aaa5a59f9994948e8989847e7979736e6e68635d5d5852524c4741413b35352f2828221c15150e0707"
    "000007070e15151c2228282f35353b4147474c5252585d6363686e6e73797e7e8489898e9494999fa5a5aab0b0b6bbc1c1c7cdcdd3dae0e0e7ededf4ff"
    "fffff4edede7e0dadad3cdcdc7c1bbbbb6b0b0aaa5a59f9994948e8989847e7979736e6e68635d5d5852524c4741413b35352f2822221c15150e07"
)


def colorize_color(hue):
    """Photoshop's fully saturated colorize colour (sRGB-encoded) for a hue in degrees."""
    h = int(round(hue)) % 360
    t = _COLORIZE_MID[h] / 255.0
    return ((1.0, t, 0.0), (t, 1.0, 0.0), (0.0, 1.0, t),
            (0.0, t, 1.0), (t, 0.0, 1.0), (1.0, 0.0, t))[h // 60]


def _sat_factor(g, s, floor):
    """m(s) for a slider at s in -1..1, capped at 1/floor so +100 stays finite.

    Master +100 saturates even near-greys fully (floor 1e-4); a range at +100
    rises gradually through its falloff instead, about like floor 0.02.
    """
    pos = g.math('DIVIDE', 1.0, g.math('MAXIMUM', g.math('SUBTRACT', 1.0, s), floor))
    neg = g.math('ADD', s, 1.0)
    return g.mix(g.math('GREATER_THAN', s, 0.0), neg, pos, 'FLOAT')


def _lightness(g, x, l, vector):
    """Photoshop's Lightness slider at l in -1..1: toward white above 0, black below."""
    up = g.math('MAXIMUM', l, 0.0)
    scale = g.math('ADD', g.math('SUBTRACT', 1.0, up), g.math('MINIMUM', l, 0.0))
    if vector:
        return g.vec('MULTIPLY_ADD', x, scale, up)
    return g.math('MULTIPLY_ADD', x, scale, up)


def _hue_saturation_body(g, c, hue, sat, light, r_hue, r_sat, r_light):
    # Snap to 8-bit levels, as Photoshop's backdrop is. A near-grey's hue
    # comes from differences of a level or two, and Saturation +100 blows the
    # texture's sub-level decode error up into visibly wrong hues (10/255).
    c = g.vec('SCALE', g.vec('FLOOR', g.vec('MULTIPLY_ADD', c, 255.0, 0.5)), scale=1.0 / 255.0)
    c = _lightness(g, c, g.math('DIVIDE', light, 100.0), True)

    rl = g.math('MINIMUM', g.math('MAXIMUM', r_light, -1.0), 1.0)
    up, down = g.math('MAXIMUM', rl, 0.0), g.math('MINIMUM', rl, 0.0)
    n, x = _min_max(g, c)
    # c + (max - c) up + (c - min) down
    offset = g.math('SUBTRACT', g.math('MULTIPLY', x, up), g.math('MULTIPLY', n, down))
    c = g.vec('MULTIPLY_ADD', c, g.math('ADD', g.math('SUBTRACT', 1.0, up), down), offset)

    h, s, l = g.separate(c, 'HSL')
    h = g.math('FRACT', g.math('ADD', h, g.math('DIVIDE', g.math('ADD', hue, r_hue), 360.0)))
    factor = g.math('MULTIPLY', _sat_factor(g, g.math('DIVIDE', sat, 100.0), 1e-4),
                    g.math('MAXIMUM', g.math('ADD', r_sat, 1.0), 0.0))
    s = g.math('MINIMUM', g.math('MULTIPLY', s, factor), 1.0)
    return (g.combine(h, s, l, 'HSL'),)


def hue_saturation_group():
    """Hue/Saturation in Photoshop's units (degrees, percent) plus the summed hue ranges."""
    return _shared_group(
        ".BPSD Hue/Saturation",
        [("Color", 'NodeSocketColor'), ("Hue", 'NodeSocketFloat'),
         ("Saturation", 'NodeSocketFloat'), ("Lightness", 'NodeSocketFloat'),
         ("Range Hue", 'NodeSocketFloat'), ("Range Saturation", 'NodeSocketFloat'),
         ("Range Lightness", 'NodeSocketFloat')],
        [("Color", 'NodeSocketColor')],
        _hue_saturation_body,
    )


def _posterize_body(g, c, levels):
    # Photoshop, measured exactly on 8-bit values: k = floor(x n / 256), out = floor(k 255 / (n - 1))
    n = g.math('MINIMUM', g.math('MAXIMUM', g.math('ROUND', levels), 2.0), 255.0)
    x = g.vec('FLOOR', g.vec('MULTIPLY_ADD', c, 255.0, 0.5))
    x = g.vec('MINIMUM', g.vec('MAXIMUM', x, 0.0), 255.0)
    k = g.vec('FLOOR', g.vec('SCALE', x, scale=g.math('DIVIDE', n, 256.0)))
    # The epsilon keeps exact multiples (k 255 / (n - 1) whole) from flooring a level low
    out = g.vec('FLOOR', g.vec('ADD', g.vec('SCALE', k, scale=g.math('DIVIDE', 255.0, g.math('SUBTRACT', n, 1.0))), 1e-3))
    return (g.vec('SCALE', out, scale=1.0 / 255.0),)


POSTERIZE_GROUP = ".BPSD Posterize"


def _black_and_white_body(g, c, reds, yellows, greens, cyans, blues, magentas):
    # Photoshop, measured: min + (mid - min) * the weight of the hue between the two largest channels (yellow, cyan
    # or magenta) + (max - mid) * the weight of the largest channel's hue. Ties change nothing (their span is 0).
    r, gr, b = g.separate(c)
    mx = g.math('MAXIMUM', g.math('MAXIMUM', r, gr), b)
    mn = g.math('MINIMUM', g.math('MINIMUM', r, gr), b)
    md = g.math('SUBTRACT', g.math('SUBTRACT', g.math('ADD', g.math('ADD', r, gr), b), mx), mn)
    r_max = g.math('MULTIPLY', g.math('GREATER_THAN', r, gr), g.math('GREATER_THAN', r, b))
    primary = g.mix(r_max, g.mix(g.math('GREATER_THAN', gr, b), blues, greens, 'FLOAT'), reds, 'FLOAT')
    r_min = g.math('MULTIPLY', g.math('LESS_THAN', r, gr), g.math('LESS_THAN', r, b))
    secondary = g.mix(r_min, g.mix(g.math('LESS_THAN', gr, b), yellows, magentas, 'FLOAT'), cyans, 'FLOAT')
    grey = g.math('ADD', g.math('ADD', mn, g.math('MULTIPLY', g.math('SUBTRACT', md, mn), secondary)),
                  g.math('MULTIPLY', g.math('SUBTRACT', mx, md), primary), clamp=True)
    return (g.combine(grey, grey, grey),)


BLACK_AND_WHITE_GROUP = ".BPSD Black & White"


def black_and_white_group():
    """Photoshop's Black & White grey (weights as fractions), on sRGB-encoded colour."""
    return _shared_group(
        BLACK_AND_WHITE_GROUP,
        [("Color", 'NodeSocketColor'), ("Reds", 'NodeSocketFloat'), ("Yellows", 'NodeSocketFloat'),
         ("Greens", 'NodeSocketFloat'), ("Cyans", 'NodeSocketFloat'), ("Blues", 'NodeSocketFloat'),
         ("Magentas", 'NodeSocketFloat')],
        [("Color", 'NodeSocketColor')],
        _black_and_white_body,
    )


def posterize_group():
    """Posterize with Photoshop's levels (2..255), on sRGB-encoded colour."""
    return _shared_group(
        POSTERIZE_GROUP,
        [("Color", 'NodeSocketColor'), ("Levels", 'NodeSocketFloat')],
        [("Color", 'NodeSocketColor')],
        _posterize_body,
    )


def _hue_range_body(g, pixel_hue, hue_in, sat_in, light_in, f0, r0, r1, f1, hue, sat, light):
    def turns(a, b):
        return g.math('FRACT', g.math('DIVIDE', g.math('SUBTRACT', a, b), 360.0))

    # Hue measured from the falloff start, so ranges that wrap past 0 work too.
    # Weight: rises over the left falloff, 1 across the range, falls to 0.
    # Photoshop's weights match the hue 0.3 degrees lower, on both edges.
    ch = g.math('FRACT', g.math('SUBTRACT', pixel_hue, g.math('DIVIDE', g.math('ADD', f0, 0.3), 360.0)))
    left, start, end = turns(r0, f0), turns(r1, f0), turns(f1, f0)
    rising = g.math('SUBTRACT', 1.0, g.math('DIVIDE', g.math('SUBTRACT', left, ch), g.math('MAXIMUM', left, EPS)))
    falling = g.math('SUBTRACT', 1.0, g.math('DIVIDE', g.math('SUBTRACT', ch, start),
                                             g.math('MAXIMUM', g.math('SUBTRACT', end, start), EPS)))
    w = g.math('MINIMUM', rising, falling, clamp=True)

    sat_term = g.math('SUBTRACT', _sat_factor(g, g.math('DIVIDE', sat, 100.0), 0.02), 1.0)
    return (g.math('MULTIPLY_ADD', w, hue, hue_in),
            g.math('MULTIPLY_ADD', w, sat_term, sat_in),
            g.math('MULTIPLY_ADD', w, g.math('DIVIDE', light, 100.0), light_in))


def hue_range_group():
    """Adds one hue range's weighted values to the running Range Hue/Saturation/Lightness."""
    return _shared_group(
        ".BPSD Hue Range",
        [("Pixel Hue", 'NodeSocketFloat'), ("Hue In", 'NodeSocketFloat'),
         ("Saturation In", 'NodeSocketFloat'), ("Lightness In", 'NodeSocketFloat'),
         ("Falloff Start", 'NodeSocketFloat'), ("Range Start", 'NodeSocketFloat'),
         ("Range End", 'NodeSocketFloat'), ("Falloff End", 'NodeSocketFloat'),
         ("Hue", 'NodeSocketFloat'), ("Saturation", 'NodeSocketFloat'), ("Lightness", 'NodeSocketFloat')],
        [("Hue", 'NodeSocketFloat'), ("Saturation", 'NodeSocketFloat'), ("Lightness", 'NodeSocketFloat')],
        _hue_range_body,
    )


def _colorize_body(g, c, hue_color, sat, light):
    # HSL with Photoshop's hue colour: L' + (P - 0.5) C
    n, x = _min_max(g, c)
    l = _lightness(g, g.math('MULTIPLY', g.math('ADD', n, x), 0.5), g.math('DIVIDE', light, 100.0), False)
    edge = g.math('SUBTRACT', 1.0, g.math('ABSOLUTE', g.math('MULTIPLY_ADD', l, 2.0, -1.0)))
    chroma = g.math('MULTIPLY', edge, g.math('DIVIDE', sat, 100.0))
    return (g.vec('MULTIPLY_ADD', hue_color, chroma, g.math('MULTIPLY_ADD', chroma, -0.5, l)),)


def colorize_group():
    """Hue/Saturation's Colorize. Hue Color comes from colorize_color()."""
    return _shared_group(
        ".BPSD Colorize",
        [("Color", 'NodeSocketColor'), ("Hue Color", 'NodeSocketColor'),
         ("Saturation", 'NodeSocketFloat'), ("Lightness", 'NodeSocketFloat')],
        [("Color", 'NodeSocketColor')],
        _colorize_body,
    )


# --- Curves and Gradient Map -------------------------------------------------
#
# Both are worked out here in Python and baked into one RGB Curves or Color
# Ramp node per layer. Checked against Photoshop's renders: curves within
# 1/255, gradient maps within 3/255 bar a level's slip right at a stop.

def _sorted_unique(points):
    xs, ys = [], []
    for x, y in sorted(points):
        if not xs or x > xs[-1]:
            xs.append(x)
            ys.append(y)
    return xs, ys


def ps_curve(points):
    """Photoshop's curve through (input, output) points in 0-255, as f on 0..1.

    A natural cubic spline (as in psd-tools), flat beyond the end points and
    clipped to 0..1. Fewer than two points leave values unchanged.
    """
    xs, ys = _sorted_unique((p[0] / 255.0, p[1] / 255.0) for p in points)
    n = len(xs)
    if n < 2:
        return lambda x: x
    h = [xs[i + 1] - xs[i] for i in range(n - 1)]
    c = [0.0] * n                              # second-derivative terms, 0 at both ends
    m = n - 2
    if m > 0:
        sub = [h[r] for r in range(m)]
        diag = [2 * (h[r] + h[r + 1]) for r in range(m)]
        sup = [h[r + 1] for r in range(m)]
        rhs = [3 * ((ys[r + 2] - ys[r + 1]) / h[r + 1] - (ys[r + 1] - ys[r]) / h[r]) for r in range(m)]
        for r in range(1, m):
            w = sub[r] / diag[r - 1]
            diag[r] -= w * sup[r - 1]
            rhs[r] -= w * rhs[r - 1]
        c[m] = rhs[m - 1] / diag[m - 1]
        for r in range(m - 2, -1, -1):
            c[r + 1] = (rhs[r] - sup[r] * c[r + 2]) / diag[r]
    b = [(ys[i + 1] - ys[i]) / h[i] - h[i] * (2 * c[i] + c[i + 1]) / 3 for i in range(n - 1)]
    d = [(c[i + 1] - c[i]) / (3 * h[i]) for i in range(n - 1)]

    def f(x):
        x = min(max(x, xs[0]), xs[-1])
        k = min(max(bisect.bisect_right(xs, x) - 1, 0), n - 2)
        t = x - xs[k]
        return min(max(ys[k] + b[k] * t + c[k] * t * t + d[k] * t * t * t, 0.0), 1.0)
    return f


def _fit_polyline(f, xs, budget, shown=lambda v: v):
    """[(x, f(x))] for a node that draws straight lines between its points.

    Starts from xs and keeps adding the probe point where the straight line is
    furthest off (compared through `shown`), so kinks - a curve clipping at
    1, a midpoint, a stop - get points and flat stretches don't.
    """
    pts = {x: f(x) for x in xs}

    def probe(a, b):
        """(error, x) of the worst probe between neighbours a and b."""
        best = (0.0, None)
        if b - a >= 1 / 512:
            for frac in (0.25, 0.5, 0.75):
                x = a + (b - a) * frac
                line = tuple(p + (q - p) * frac for p, q in zip(pts[a], pts[b]))
                err = max(abs(u - w) for u, w in zip(shown(f(x)), shown(line)))
                best = max(best, (err, x), key=lambda e: e[0])
        return best

    keys = sorted(pts)
    gaps = {(a, b): probe(a, b) for a, b in zip(keys, keys[1:])}
    while len(pts) < budget and gaps:
        (a, b), (err, x) = max(gaps.items(), key=lambda g: g[1][0])
        if err <= 0.25 / 255:
            break
        pts[x] = f(x)
        del gaps[(a, b)]
        gaps[(a, x)] = probe(a, x)
        gaps[(x, b)] = probe(x, b)
    return sorted(pts.items())


def curves_tables(settings, budget=64):
    """Per channel (R, G, B): [(x, y)] of that channel's curve followed by master.

    Photoshop applies the channel curves first; Blender's RGB Curves node runs
    its C curve first, so the two are composed here instead.
    """
    master = ps_curve(settings["master"])
    channels = settings["channels"] or [[]]
    if len(channels) < 3:                      # grayscale documents: one curve for all
        channels = [channels[0]] * 3
    tables = []
    for points in channels[:3]:
        f = ps_curve(points)
        xs = {0.0, 1.0} | {min(max(p[0] / 255.0, 0.0), 1.0) for p in points}
        tables.append([(x, v[0]) for x, v in _fit_polyline(lambda x: (master(f(x)),), xs, budget)])
    return tables


def ps_levels(record):
    """Photoshop's levels [input black, input white, output black, output white, gamma] (0-255) as f on 0..1.

    The midtones follow t ** (1 / gamma) of the input t (0..1 between the input points), except that Photoshop
    limits the slope at black for gammas above 1, as Adobe's DNG SDK does for its gamma curves: slope 2 ** gamma at
    0, joined by a cubic Hermite segment to the power curve at x1 = 2 s0 ** (1 / (e - 1)). Measured on 8-bit ramps
    against Photoshop 2023 for gammas 0.1 to 9.99, within 1/255 but for single steps of 2 or 3 at the steep start
    (Photoshop rounds the input mapping to 8 bits there).
    """
    lo, span, out0, out_span, e, x1, s0, s1 = levels_constants(record)
    y1 = x1 ** e

    def f(x):
        t = min(max((x - lo) / span, 0.0), 1.0)
        if t < x1:
            b, c = t / x1, (x1 - t) / x1
            v = s0 * x1 * b * c * c + (y1 * (2.0 - b + c) - s1 * x1 * c) * b * b
        else:
            v = t ** e
        return out0 + out_span * v
    return f


def levels_constants(record):
    """ps_levels' constants for a record: input black and span, output black and span, exponent, and the black
    segment's end x1 with its slopes at 0 and x1 (all 0 for gammas up to 1). The GPU compositor evaluates the same."""
    i0, i1, o0, o1, gamma = record
    e = 1.0 / max(gamma, 0.01)
    x1 = s0 = s1 = 0.0
    if gamma > 1.0:
        s0 = 2.0 ** gamma
        x1 = 2.0 * s0 ** (1.0 / (e - 1.0))
        s1 = e * x1 ** (e - 1.0)
    return i0 / 255.0, max(i1 - i0, 1) / 255.0, o0 / 255.0, (o1 - o0) / 255.0, e, x1, s0, s1


def levels_tables(settings, budget=64):
    """Per channel (R, G, B): [(x, y)] of that channel's levels followed by master, as curves_tables."""
    master = ps_levels(settings["master"])
    channels = settings["channels"] or [[0, 255, 0, 255, 1.0]]
    if len(channels) < 3:                      # grayscale documents: one record for all
        channels = [channels[0]] * 3
    tables = []
    for record in channels[:3]:
        f = ps_levels(record)
        xs = {0.0, 1.0, record[0] / 255.0, record[1] / 255.0}
        tables.append([(x, v[0]) for x, v in _fit_polyline(lambda x: (master(f(x)),), xs, budget)])
    return tables


def _curves_hold(node, tables):
    for curve, table in zip(node.mapping.curves[:3], tables):
        points = curve.points
        if len(points) != len(table):
            return False
        for p, (x, v) in zip(points, sorted(table)):
            if abs(p.location[0] - x) > 1e-6 or abs(p.location[1] - v) > 1e-6 or p.handle_type != 'VECTOR':
                return False
    return True


def fill_rgb_curves(node, tables):
    """Set an RGB Curves node's R, G and B curves to straight lines through the table points; C stays straight."""
    if _curves_hold(node, tables):
        return
    for curve, table in zip(node.mapping.curves[:3], tables):
        points = curve.points
        while len(points) > 2:
            points.remove(points[1])
        points[0].location = table[0]
        points[1].location = table[-1]
        for x, v in table[1:-1]:
            points.new(x, v)
        for p in points:
            p.handle_type = 'VECTOR'
    node.mapping.update()


def _srgb_decode(v):
    return v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4


def _srgb_encode(v):
    v = max(v, 0.0)
    return 12.92 * v if v <= 0.0031308 else 1.055 * v ** (1 / 2.4) - 0.055


def _mat(m, v):
    return tuple(sum(m[i][j] * v[j] for j in range(3)) for i in range(3))


_OKLAB_LMS = ((0.4122214708, 0.5363325363, 0.0514459929), (0.2119034982, 0.6806995451, 0.1073969566),
              (0.0883024619, 0.2817188376, 0.6299787005))
_OKLAB_LAB = ((0.2104542553, 0.7936177850, -0.0040720468), (1.9779984951, -2.4285922050, 0.4505937099),
              (0.0259040371, 0.7827717662, -0.8086757660))
_OKLAB_LMS_INV = ((4.0767416621, -3.3077115913, 0.2309699292), (-1.2684380046, 2.6097574011, -0.3413193965),
                  (-0.0041960863, -0.7034186147, 1.7076147010))
_OKLAB_LAB_INV = ((1.0, 0.3963377774, 0.2158037573), (1.0, -0.1055613458, -0.0638541728),
                  (1.0, -0.0894841775, -1.2914855480))


def _to_space(rgb, method):
    lin = tuple(_srgb_decode(v) for v in rgb)
    if method == 'linear':
        return lin
    if method == 'perceptual':
        return _mat(_OKLAB_LAB, tuple(math.copysign(abs(v) ** (1 / 3), v) for v in _mat(_OKLAB_LMS, lin)))
    return tuple(rgb)


def _from_space(v, method):
    """Back to linear RGB."""
    if method == 'linear':
        return v
    if method == 'perceptual':
        return _mat(_OKLAB_LMS_INV, tuple(x ** 3 for x in _mat(_OKLAB_LAB_INV, v)))
    return tuple(_srgb_decode(min(max(x, 0.0), 1.0)) for x in v)


def gradient_color(settings, t):
    """Linear RGB of a Photoshop gradient at t in 0..1, as its gradient map draws it.

    Measured in Photoshop: Classic blends sRGB values, Linear blends linear
    light and Perceptual blends in Oklab. Smoothness makes each channel a
    uniform Catmull-Rom spline through the stops (the tangent at a stop is
    smoothness * half the step across it plus (1 - smoothness) * the
    segment's own step), clamped to each segment's two stop values for
    Classic and Perceptual; Linear overshoots and is only clamped to 0..1
    once back in RGB (measured: within ~2 levels, clamping it 30 off). A stop's
    midpoint remaps the run into it piecewise linearly. Transparency is
    ignored, as Photoshop does for gradient maps.
    """
    method = settings["method"]
    if method == 'smooth':
        method = 'perceptual'      # Photoshop renders the descriptor's "smooth" as Perceptual
    elif method not in ('linear', 'perceptual'):
        method = 'classic'         # what Photoshop falls back to for a method it doesn't know
    # By location only: stops sharing one (a hard edge) keep their order, as in Photoshop
    stops = sorted(settings["stops"], key=lambda s: s[0])
    if settings["reversed"]:
        t = 1.0 - t
    vals = [_to_space(s[2:5], method) for s in stops]
    n = len(stops)
    if n == 1:
        return _from_space(vals[0], method)
    locs = [s[0] for s in stops]
    t = min(max(t, locs[0]), locs[-1])
    k = min(max(bisect.bisect_right(locs, t) - 1, 0), n - 2)
    span = locs[k + 1] - locs[k]
    u = (t - locs[k]) / span if span > 0 else 1.0
    mid = min(max(stops[k + 1][1], 1e-6), 1 - 1e-6)
    u = 0.5 * u / mid if u < mid else 0.5 + 0.5 * (u - mid) / (1 - mid)

    s = settings["smoothness"]
    u2, u3 = u * u, u * u * u
    out = []
    for ch in range(3):
        p = [v[ch] for v in vals]
        p0, p1 = p[k], p[k + 1]
        step = p1 - p0
        t0 = s * (p1 - p[max(k - 1, 0)]) / 2 + (1 - s) * step
        t1 = s * (p[min(k + 2, n - 1)] - p0) / 2 + (1 - s) * step
        v = (2 * u3 - 3 * u2 + 1) * p0 + (u3 - 2 * u2 + u) * t0 + (-2 * u3 + 3 * u2) * p1 + (u3 - u2) * t1
        out.append(v if method == 'linear' else min(max(v, min(p0, p1)), max(p0, p1)))
    return tuple(min(max(x, 0.0), 1.0) for x in _from_space(tuple(out), method))


def gradient_samples(settings, budget=32):
    """[(luminance, linear RGB)] for a Color Ramp (32 elements at most).

    Every stop gets an element, the rest go where the ramp's straight runs in
    linear RGB would be furthest off on screen.
    """
    flip = settings["reversed"]
    locs = {1.0 - s[0] if flip else s[0] for s in settings["stops"]} | {0.0, 1.0}
    if len(locs) > budget:
        locs = {i / (budget - 1) for i in range(budget)}
    return _fit_polyline(lambda x: gradient_color(settings, x), locs, budget,
                         shown=lambda c: tuple(_srgb_encode(v) for v in c))


def fill_gradient_ramp(ramp, settings):
    """Set a Color Ramp to a gradient map's colours (linear, so it displays right in the editor)."""
    samples = gradient_samples(settings)
    elements = ramp.elements
    if (ramp.color_mode == 'RGB' and ramp.interpolation == 'LINEAR' and len(elements) == len(samples)
            and all(abs(e.position - pos) <= 1e-6 and _same(e.color, (*rgb, 1.0))
                    for e, (pos, rgb) in zip(elements, samples))):
        return
    ramp.color_mode = 'RGB'
    ramp.interpolation = 'LINEAR'
    while len(ramp.elements) > 1:
        ramp.elements.remove(ramp.elements[-1])
    ramp.elements[0].position = samples[0][0]
    ramp.elements[0].color = (*samples[0][1], 1.0)
    for pos, rgb in samples[1:]:
        ramp.elements.new(pos).color = (*rgb, 1.0)


def update_gradient_map_preview(props, layer_id, settings):
    """Refill the preview's ramp for a gradient map layer in place, without rebuilding the tree.

    settings in psd_engine._gradient_map_settings' format. Returns whether the layer had a ramp.
    """
    if not settings or not settings.get("stops"):
        return False
    from . import gpu_comp
    if gpu_comp.preview_adjustment(props, layer_id, settings):
        return True
    ng = bpy.data.node_groups.get(ui_ops.get_psd_group_name(props.active_psd_path))
    if ng is None:
        return False
    found = False
    for node in ng.nodes:
        if node.type == 'VALTORGB' and node.get("bpsd_layer_id") == layer_id:
            fill_gradient_ramp(node.color_ramp, settings)
            found = True
    return found


def update_levels_preview(props, layer_id, settings):
    """Refill a levels layer's curves in the preview in place, without rebuilding the tree.
    Returns whether the layer had a levels node."""
    ng = bpy.data.node_groups.get(ui_ops.get_psd_group_name(props.active_psd_path))
    if ng is None or not settings:
        return False
    from . import gpu_comp
    if gpu_comp.preview_adjustment(props, layer_id, settings):
        return True
    found = False
    tables = None
    for node in ng.nodes:
        if node.type == 'CURVE_RGB' and node.get("bpsd_layer_id") == layer_id and node.get("bpsd_levels"):
            tables = tables or levels_tables(settings)
            fill_rgb_curves(node, tables)
            found = True
    return found


_rebuild_scenes = set()


def update_adjustment_preview(props, layer_id, settings):
    """Show new hue/saturation or curves settings: on the GPU right away; a node tree is rebuilt a moment later,
    as the nodes these take depend on their settings (one rebuild for a slider drag's steps). Returns whether the
    GPU shows them."""
    from . import gpu_comp
    if gpu_comp.preview_adjustment(props, layer_id, settings):
        return True
    scene_name = props.id_data.name
    if scene_name in _rebuild_scenes:
        return False
    _rebuild_scenes.add(scene_name)

    def run():
        _rebuild_scenes.discard(scene_name)
        scene = bpy.data.scenes.get(scene_name)
        if scene is None:
            return None
        ng = bpy.data.node_groups.get(ui_ops.get_psd_group_name(scene.bpsd_props.active_psd_path))
        if ng is not None:
            build_psd_tree(ng, scene.bpsd_props)
        return None
    bpy.app.timers.register(run, first_interval=0.1)
    return False


def update_posterize_preview(props, layer_id, levels):
    """Set a posterize layer's levels in the preview in place, without rebuilding the tree.
    Returns whether the layer had a posterize node."""
    from . import gpu_comp
    if gpu_comp.preview_adjustment(props, layer_id, {"levels": float(levels)}):
        return True
    ng = bpy.data.node_groups.get(ui_ops.get_psd_group_name(props.active_psd_path))
    if ng is None:
        return False
    found = False
    for node in ng.nodes:
        if (node.type == 'GROUP' and node.get("bpsd_layer_id") == layer_id and node.node_tree is not None
                and node.node_tree.name == POSTERIZE_GROUP):
            node.inputs["Levels"].default_value = float(levels)
            found = True
    return found


# ---------------------------------------------------------------------------
# PSD tree
# ---------------------------------------------------------------------------

def is_selected_mask(props, index):
    return props.active_is_mask and props.active_layer_index == index


def ensure_selected_mask_node(props, image):
    """Put the selected mask's texture in the PSD graph if it's missing (an untouched blank mask is left out,
    see _PSDBuilder.mask). Material-mode painting can only target images the graph uses. True if rebuilt."""
    ng = bpy.data.node_groups.get(ui_ops.get_psd_group_name(props.active_psd_path))
    if ng is None or not props.active_is_mask:
        return False
    if any(n.type == 'TEX_IMAGE' and n.image == image for n in ng.nodes):
        return False
    index = props.active_layer_index
    if not (0 <= index < len(props.layer_list)):
        return False
    item = props.layer_list[index]
    if not (item.has_mask and item.mask_enabled):
        return False
    build_psd_tree(ng, props)
    return True


def get_interpolation_mode(props):
    return 'Closest' if props.use_closest_interpolation else 'Linear'

def update_interpolation_callback(self, context):
    bpy.ops.bpsd.update_psd_nodes('EXEC_DEFAULT')


def _same(current, value):
    """Whether a property already holds value (floats to float32 precision, sequences item by item)."""
    if value is None or current is None:
        return value is None and current is None
    if isinstance(value, (bool, str)):
        return current == value
    if isinstance(value, (int, float)):
        try:
            return abs(float(current) - value) <= 1e-6 * max(1.0, abs(value))
        except (TypeError, ValueError):
            return False
    if isinstance(value, (tuple, list)):
        try:
            return len(current) == len(value) and all(_same(c, v) for c, v in zip(current, value))
        except TypeError:
            return False
    return current == value         # datablocks: the same one


def _set(owner, attr, value):
    """setattr, skipped when the value is already there: each write runs an update of the whole node tree."""
    try:
        if _same(getattr(owner, attr), value):
            return
    except Exception:
        pass
    setattr(owner, attr, value)


class _LinkPlan:
    """The links a build asks for; _PSDBuilder.finish makes the tree's match."""

    def __init__(self):
        self.pairs = []

    def new(self, from_socket, to_socket):
        self.pairs.append((from_socket, to_socket))


class _PSDBuilder:
    """Builds the layer stack into a node tree, taking back the previous build's nodes (see the top of the file).

    A layer result is a (color, alpha) pair of sockets with sRGB-encoded,
    straight colour; None stands for a fully transparent backdrop.
    """

    COLUMN = 220
    KEY = "bpsd_key"
    PLACE = "bpsd_place"
    CHAINS = "bpsd_chains"

    def __init__(self, tree, props):
        self.tree = tree
        self.nodes = tree.nodes
        self.links = _LinkPlan()
        self.props = props
        self.x = 0
        # Alpha of the last finished layer, see sequenced_uv()
        self.sequence = None
        self._sequenced = {}
        # fx_preview.prepare()'s Layout: where each layer's effect maps are
        self.fx = fx_preview.Layout()
        # The previous build's nodes by (type, key) and by (type, place key), in the order they were made; what
        # neither hands out goes in finish()
        self.pool, self.pool_place, self.taken = {}, {}, set()
        # key -> how many nodes this build made under it: the "#n" of the next
        self.counts = {}
        for node in tree.nodes:
            key = node.get(self.KEY)
            self.pool.setdefault((node.bl_idname, key) if key else None, []).append(node)
            place = node.get(self.PLACE)
            if place:
                self.pool_place.setdefault((node.bl_idname, place), []).append(node)
        # pointer -> (node, x, y): where each node goes, set at once in finish()
        self.place = {}
        # layer_list item pointer -> its place in the stack ("/2/0", "/2/0c1" for a layer clipped onto it) and
        # whether its nodes are taken back by place first (see the top of the file); set by stack()
        self.slots, self.by_place = {}, {}
        # image name -> (atlas image, tile number) for the images sampled from an atlas (see ATLAS_KEY)
        self.atlas = {}
        # The layer IDs in each group, bottom up, by group ({group: [[unit ID, clipped IDs...], ...]}): this
        # build's, and the previous build's from the tree
        self.chains = {}
        try:
            self.previous_chains = json.loads(tree.get(self.CHAINS, "{}"))
        except (TypeError, ValueError):
            self.previous_chains = {}

    def new(self, node_type, x, y, frame=None, item=None, label=None, tree=None, role=None):
        """A node at (x, y) in the editor: the previous build's node in this role, or a new one.

        role names a node that has no label; tree is a group node's node_tree. A layer's nodes are taken back by
        its ID or by its place in the stack (see the top of the file)."""
        layer_id = item.layer_id if item is not None and item.layer_id > 0 else 0
        pointer = item.as_pointer() if item is not None else None
        place = self.slots.get(pointer)
        what = f"|{role or label or ''}|{tree.name if tree is not None else ''}"
        key = self._counted(f"{layer_id}{what}")
        place_key = self._counted(f"{place}{what}") if place is not None else None
        tries = [(self.pool, key), (self.pool_place, place_key)]
        if place_key is not None and self.by_place.get(pointer):
            tries.reverse()
        node = None
        for pool, k in tries:
            candidates = pool.get((node_type, k)) if k is not None else None
            while candidates and node is None:
                found = candidates.pop(0)
                if found.as_pointer() not in self.taken:
                    node = found
            if node is not None:
                break
        if node is not None:
            self.taken.add(node.as_pointer())
            for name in list(node.keys()):
                del node[name]
        else:
            node = self.nodes.new(node_type)
            self.taken.add(node.as_pointer())
            if label:
                node.label = label
        if tree is not None:
            _set(node, "node_tree", tree)
        node[self.KEY] = key
        if place_key is not None:
            node[self.PLACE] = place_key
        if node.parent != frame:
            node.parent = frame
        if layer_id:
            node["bpsd_layer_id"] = layer_id
        self.place[node.as_pointer()] = (node, x, y)
        return node

    def _counted(self, key):
        n = self.counts.get(key, 0)
        self.counts[key] = n + 1
        return f"{key}#{n}"

    def finish(self):
        """Remove the nodes this build didn't take back, place every node and make the tree's links the planned ones."""
        nodes, links = self.nodes, self.tree.links
        left = {}
        for pool in (self.pool, self.pool_place):
            for candidates in pool.values():
                for node in candidates:
                    if node.as_pointer() not in self.taken:
                        left[node.as_pointer()] = node
        for node in left.values():
            nodes.remove(node)
        self.pool, self.pool_place = {}, {}
        self.tree[self.CHAINS] = json.dumps(self.chains)

        # One call for all positions: set one by one, each runs the tree update like any other value. Locations
        # are relative to the frame; frames have no parent.
        loc = np.empty(len(nodes) * 2, dtype=np.float32)
        nodes.foreach_get("location", loc)
        for i, node in enumerate(nodes):
            placed = self.place.get(node.as_pointer())
            if placed is None:
                continue
            x, y = placed[1], placed[2]
            parent = node.parent
            if parent is not None:
                p = self.place.get(parent.as_pointer())
                px, py = (p[1], p[2]) if p is not None else tuple(parent.location)
                x, y = x - px, y - py
            loc[2 * i], loc[2 * i + 1] = x, y
        nodes.foreach_set("location", loc)

        want = {}
        for a, b in self.links.pairs:
            want.setdefault((a.as_pointer(), b.as_pointer()), (a, b))
        for link in list(links):
            if want.pop((link.from_socket.as_pointer(), link.to_socket.as_pointer()), None) is None:
                links.remove(link)
        for a, b in want.values():
            links.new(a, b)

    def link(self, src, dst):
        if src is not None:
            self.links.new(src, dst)

    def math(self, op, a, b, y, frame, item, label=None):
        node = self.new('ShaderNodeMath', self.x, y, frame, item, label)
        _set(node, "operation", op)
        for sock, val in zip(node.inputs, (a, b)):
            if isinstance(val, bpy.types.NodeSocket):
                self.links.new(val, sock)
            else:
                _set(sock, "default_value", val)
        self.x += self.COLUMN
        return node.outputs[0]

    def group_node(self, tree, y, frame, item, label=None, **inputs):
        node = self.new('ShaderNodeGroup', self.x, y, frame, item, label, tree=tree)
        _set(node, "width", 180)
        for name, val in inputs.items():
            if isinstance(val, bpy.types.NodeSocket):
                self.links.new(val, node.inputs[name])
            elif val is not None:
                _set(node.inputs[name], "default_value", val)
        self.x += self.COLUMN
        return node

    def frame(self, item, y):
        frame = self.new('NodeFrame', self.x, y, item=item, label=item.name)
        _set(frame, "use_custom_color", True)
        _set(frame, "color", (0.2, 0.3, 0.4) if item.layer_type != 'GROUP' else (0.4, 0.3, 0.2))
        return frame

    def sequenced_uv(self, uv, y, frame, item):
        """uv, made to depend on the layer composited before this one.

        Cycles before 5.1 compiles a shader in sweeps, emitting every node
        whose inputs are ready. Every layer's texture is ready at once, so all
        layers got sampled and part-encoded up front and their values held on
        the SVM stack together; past ~25 layers it overflowed and the whole
        material rendered black. Scaling the UV by max(alpha, 1), which is
        always 1, makes each layer wait for the one below it. Harmless in EEVEE.
        Built only where it's needed (SEQUENCE_GATES).
        """
        if not SEQUENCE_GATES or uv is None or self.sequence is None:
            return uv
        key = (uv.as_pointer(), self.sequence.as_pointer())
        if key not in self._sequenced:
            gate = self.math('MAXIMUM', self.sequence, 1.0, y - 450, frame, item, "Sequence")
            node = self.new('ShaderNodeVectorMath', self.x, y - 450, frame, item, "Sequence")
            _set(node, "operation", 'SCALE')
            self.links.new(uv, node.inputs[0])
            self.links.new(gate, node.inputs['Scale'])
            self._sequenced[key] = node.outputs['Vector']
        return self._sequenced[key]

    def texture(self, image, label, y, frame, item, uv, is_mask):
        uv = self.sequenced_uv(uv, y, frame, item)
        cold = self.atlas.get(image.name) if image is not None and uv else None
        if cold is not None:
            # Its tile in an atlas: the UV wrapped into 0-1 (as the image's own Repeat would), moved onto the tile
            wrap = self.new('ShaderNodeVectorMath', self.x - 340, y - 140, frame, item, role=f"{label} Wrap")
            _set(wrap, "operation", 'FRACTION')
            self.links.new(uv, wrap.inputs[0])
            shift = self.new('ShaderNodeVectorMath', self.x - 170, y - 140, frame, item, role=f"{label} Tile")
            _set(shift, "operation", 'ADD')
            self.links.new(wrap.outputs[0], shift.inputs[0])
            _set(shift.inputs[1], "default_value", atlas.offset(cold[1]))
            uv = shift.outputs[0]
        node = self.new('ShaderNodeTexImage', self.x, y, frame, item, label)
        _set(node, "image", cold[0] if cold is not None else image)
        _set(node, "interpolation", get_interpolation_mode(self.props))
        if uv:
            self.links.new(uv, node.inputs['Vector'])
        if image:
            ui_ops._set_colorspace(image, 'Non-Color' if is_mask else 'sRGB')
        # The layer image itself, held as a pointer: no node samples it, and an image without users isn't saved
        # with the .blend (reopened, the layer would have had nothing to load or paint on)
        if cold is not None:
            if node.get("bpsd_atlas_of") != image:
                node["bpsd_atlas_of"] = image
        elif "bpsd_atlas_of" in node:
            del node["bpsd_atlas_of"]
        return node

    def item_uv(self, item, y, frame, uv):
        if not item.uv_override:
            return uv
        node = self.new('ShaderNodeUVMap', self.x, y - 200, frame, item, f"UV: {item.uv_override}")
        _set(node, "uv_map", item.uv_override)
        return node.outputs['UV']

    def mask(self, index, item, y, frame, uv):
        if not item.has_mask or not item.mask_enabled:
            return None
        img = ui_ops.find_loaded_image(self.props.active_psd_path, index, True, item.layer_id)
        if not img:
            return None
        # An untouched mask is all white. Sampling it would only use up one of
        # EEVEE's few texture slots, and Photoshop gives every new adjustment
        # layer one. Unsaved paint on it still shows, and so does the selected
        # mask: a texture only becomes a paint slot while it's in the graph.
        if item.mask_blank and not img.is_dirty and not is_selected_mask(self.props, index):
            return None
        label = "Group Mask" if item.layer_type == 'GROUP' else "Layer Mask"
        return self.texture(img, label, y - 300, frame, item, uv, True).outputs['Color']

    def encode(self, color, y, frame, item):
        return self.group_node(encode_group(), y, frame, item, "sRGB Encode", Color=color).outputs['Color']

    def opacity(self, shape, y, frame, item, with_fill=True):
        """shape x opacity x visibility (x fill); the update operator rewrites input 1."""
        value = effective_opacity(item) * (fill_opacity(item) if with_fill else 1.0)
        out = self.math('MULTIPLY', shape if shape is not None else 1.0, value, y, frame, item, "* Opacity")
        out.node["bpsd_with_fill"] = with_fill
        return out

    def layer_pixels(self, index, item, y, frame, uv):
        """(color, alpha) of a non-group layer, colour sRGB-encoded."""
        img = ui_ops.find_loaded_image(self.props.active_psd_path, index, False, item.layer_id)
        if img:
            tex = self.texture(img, "Layer Color", y, frame, item, uv, False)
            self.x += self.COLUMN + 60
            return self.encode(tex.outputs['Color'], y, frame, item), tex.outputs['Alpha']

        fill = fill_settings(item)
        if fill is not None:
            if item.adjustment_type == 'solid_color':
                rgb = self.new('ShaderNodeRGB', self.x, y, frame, item, "Fill Color")
                _set(rgb.outputs[0], "default_value", (*[_srgb_decode(c) for c in fill.get("color", (0, 0, 0))], 1.0))
                self.x += self.COLUMN
                return self.encode(rgb.outputs[0], y, frame, item), 1.0
            tex = self.texture(fill_image(self.props, item, fill), "Gradient Fill", y, frame, item, uv, False)
            self.x += self.COLUMN + 60
            return self.encode(tex.outputs['Color'], y, frame, item), tex.outputs['Alpha']

        if item.layer_type == 'ADJUSTMENT':
            rgb = self.new('ShaderNodeRGB', self.x, y, frame, item, "Adj Color")
            _set(rgb.outputs[0], "default_value", (*item.adj_vis_color, 1.0))
            val = self.new('ShaderNodeValue', self.x, y - 200, frame, item, "Adj Alpha")
            _set(val.outputs[0], "default_value", item.adj_vis_alpha)
            self.x += self.COLUMN
            return self.encode(rgb.outputs[0], y, frame, item), val.outputs[0]

        # Unloaded or unreadable layer
        rgb = self.new('ShaderNodeRGB', self.x, y, frame, item, "Placeholder")
        _set(rgb.outputs[0], "default_value", (1.0, 1.0, 1.0, 1.0))
        val = self.new('ShaderNodeValue', self.x, y - 200, frame, item, role="Placeholder Alpha")
        _set(val.outputs[0], "default_value", 1.0)
        self.x += self.COLUMN
        return rgb.outputs[0], val.outputs[0]

    def adjustment(self, item, below, y, frame):
        """The colour an adjustment layer turns `below` into."""
        settings = adjustment_settings(item)
        if item.adjustment_type == 'curves':
            return self.curves(item, settings, below, y, frame)
        if item.adjustment_type == 'gradient_map':
            return self.gradient_map(item, settings, below, y, frame)
        if item.adjustment_type == 'posterize':
            return self.posterize(item, settings, below, y, frame)
        if item.adjustment_type == 'levels':
            return self.levels(item, settings, below, y, frame)
        if item.adjustment_type == 'invert':
            node = self.new('ShaderNodeInvert', self.x, y, frame, item, "Invert")
            self.links.new(below, node.inputs['Color'])
            self.x += self.COLUMN
            return node.outputs['Color']
        if item.adjustment_type == 'threshold':
            lum = self.new('ShaderNodeVectorMath', self.x, y, frame, item, "Luminance")
            _set(lum, "operation", 'DOT_PRODUCT')
            self.links.new(below, lum.inputs[0])
            _set(lum.inputs[1], "default_value", adjust_math.LUMA_PS)
            self.x += self.COLUMN
            # Photoshop: white where round(255 luminance) >= level
            return self.math('GREATER_THAN', lum.outputs['Value'], (int(settings.get("level", 128)) - 0.5) / 255.0,
                             y, frame, item, "Threshold")
        if item.adjustment_type == 'color_balance':
            return self.levels(item, adjust_math.color_balance_levels(settings), below, y, frame)
        if item.adjustment_type == 'brightness_contrast':
            return self.tone_curve(item, adjust_math.brightness_contrast_curve(settings), below, y, frame,
                                   "Brightness/Contrast")
        if item.adjustment_type == 'exposure':
            return self.tone_curve(item, adjust_math.exposure_curve(settings), below, y, frame, "Exposure")
        if item.adjustment_type == 'black_and_white':
            weights = [float(w) / 100.0 for w in settings.get("weights", adjust_math.DEFAULTS['black_and_white']["weights"])]
            node = self.group_node(black_and_white_group(), y, frame, item, "Black & White", Color=below,
                                   **dict(zip(("Reds", "Yellows", "Greens", "Cyans", "Blues", "Magentas"), weights)))
            if not settings.get("tint"):
                return node.outputs['Color']
            # The tint is Photoshop's Color blend of the tint colour onto the grey (measured)
            tinted = self.group_node(blend_group('COLOR'), y, frame, item, "Tint", Backdrop=node.outputs['Color'],
                                     Layer=(*settings.get("tint_color", (0.0, 0.0, 0.0)), 1.0))
            return tinted.outputs['Color']
        return self.hue_saturation(item, settings, below, y, frame)

    def tone_curve(self, item, f, below, y, frame, label):
        """One curve for all channels (f over 0..1, sRGB-encoded), as an RGB Curves node."""
        table = [(x, v[0]) for x, v in _fit_polyline(lambda x: (float(f(x)),), {0.0, 1.0}, 64)]
        if all(abs(v - x) < 1e-6 for x, v in table):
            return below
        node = self.new('ShaderNodeRGBCurve', self.x, y, frame, item, label)
        _set(node, "width", 240)
        fill_rgb_curves(node, [table] * 3)
        self.links.new(below, node.inputs['Color'])
        self.x += self.COLUMN + 60
        return node.outputs['Color']

    def levels(self, item, settings, below, y, frame):
        # Always a node, even when it changes nothing: edits refill it in place (update_levels_preview)
        node = self.new('ShaderNodeRGBCurve', self.x, y, frame, item, "Levels")
        _set(node, "width", 240)
        node["bpsd_levels"] = True
        fill_rgb_curves(node, levels_tables(settings))
        self.links.new(below, node.inputs['Color'])
        self.x += self.COLUMN + 60
        return node.outputs['Color']

    def posterize(self, item, settings, below, y, frame):
        # Always a node, even at 255 levels: the slider updates it in place (update_posterize_preview)
        node = self.group_node(posterize_group(), y, frame, item, "Posterize", Color=below,
                               Levels=float(settings.get("levels", 4)))
        return node.outputs['Color']

    def curves(self, item, settings, below, y, frame):
        tables = curves_tables(settings)
        if all(abs(v - x) < 1e-6 for table in tables for x, v in table):
            return below
        node = self.new('ShaderNodeRGBCurve', self.x, y, frame, item, "Curves")
        _set(node, "width", 240)
        fill_rgb_curves(node, tables)
        self.links.new(below, node.inputs['Color'])
        self.x += self.COLUMN + 60
        return node.outputs['Color']

    def gradient_map(self, item, settings, below, y, frame):
        # Photoshop looks up 0.3 R + 0.59 G + 0.11 B of the sRGB values
        lum = self.new('ShaderNodeVectorMath', self.x, y, frame, item, "Luminance")
        _set(lum, "operation", 'DOT_PRODUCT')
        self.links.new(below, lum.inputs[0])
        _set(lum.inputs[1], "default_value", (0.3, 0.59, 0.11))
        self.x += self.COLUMN

        # The ramp holds linear colours so it displays right in the editor
        node = self.new('ShaderNodeValToRGB', self.x, y, frame, item, "Gradient Map")
        _set(node, "width", 240)
        fill_gradient_ramp(node.color_ramp, settings)
        self.links.new(lum.outputs['Value'], node.inputs['Fac'])
        self.x += self.COLUMN + 60
        return self.encode(node.outputs['Color'], y, frame, item)

    def hue_saturation(self, item, settings, below, y, frame):
        if settings["colorize"]:
            h, s, l = settings["colorization"]
            node = self.group_node(colorize_group(), y, frame, item, "Colorize", Color=below,
                                   **{"Hue Color": (*colorize_color(h), 1.0)}, Saturation=s, Lightness=l)
            return node.outputs['Color']

        h, s, l = settings["master"]
        ranges = [r for r in settings["ranges"] if any(r[4:])]
        if not ranges and not (h or s or l):
            return below

        acc = (0.0, 0.0, 0.0)
        if ranges:
            sep = self.new('ShaderNodeSeparateColor', self.x, y - 200, frame, item, "Pixel Hue")
            _set(sep, "mode", 'HSL')
            self.links.new(below, sep.inputs[0])
            self.x += self.COLUMN
            for r in ranges:
                node = self.group_node(
                    hue_range_group(), y - 200, frame, item, "Hue Range",
                    **{"Pixel Hue": sep.outputs[0], "Hue In": acc[0], "Saturation In": acc[1], "Lightness In": acc[2],
                       "Falloff Start": r[0], "Range Start": r[1], "Range End": r[2], "Falloff End": r[3],
                       "Hue": r[4], "Saturation": r[5], "Lightness": r[6]})
                acc = (node.outputs['Hue'], node.outputs['Saturation'], node.outputs['Lightness'])

        node = self.group_node(hue_saturation_group(), y, frame, item, "Hue/Saturation", Color=below,
                               Hue=h, Saturation=s, Lightness=l,
                               **{"Range Hue": acc[0], "Range Saturation": acc[1], "Range Lightness": acc[2]})
        return node.outputs['Color']

    def content(self, index, item, y, frame, uv, below=None):
        """An item rendered on its own: (color, shape alpha), or None if empty.

        A Hue/Saturation layer has no pixels: its colour is `below` adjusted
        and its shape is just its mask (alpha None means fully covered).
        """
        uv = self.item_uv(item, y, frame, uv)
        mask = self.mask(index, item, y, frame, uv)

        if item.layer_type == 'GROUP':
            self.x += self.COLUMN
            result = self.stack(index, None, y, uv)
            if result is None:
                return None
            color, alpha = result
        elif is_live_adjustment(item):
            if below is None:
                return None
            color, alpha = self.adjustment(item, below, y, frame), None
        else:
            color, alpha = self.layer_pixels(index, item, y, frame, uv)

        if mask is not None:
            alpha = mask if alpha is None else self.math('MULTIPLY', alpha, mask, y, frame, item, "Alpha * Mask")
        return color, alpha

    def mix_color(self, fac, a, b, y, frame, item, label):
        mix = self.new('ShaderNodeMix', self.x, y, frame, item, label)
        _set(mix, "data_type", 'RGBA')
        self.link(fac, _sock(mix.inputs, 'Factor_Float'))
        self.link(a, _sock(mix.inputs, 'A_Color'))
        self.link(b, _sock(mix.inputs, 'B_Color'))
        self.x += self.COLUMN
        return _sock(mix.outputs, 'Result_Color')

    def stack(self, parent_index, backdrop, y, uv):
        """Composite a parent's children, bottom to top, onto backdrop."""
        units = []
        for index, item in reversed(get_immediate_children(self.props.layer_list, parent_index)):
            if item.is_clipping_mask and units:
                units[-1][2].append((index, item))
            else:
                units.append((index, item, []))

        # Places in the stack, bottom up, for new(): taken back by place first when this group holds the same
        # layers as at the last build
        owner = self.props.layer_list[parent_index] if parent_index >= 0 else None
        parent = self.slots.get(owner.as_pointer(), "") if owner is not None else ""
        chain = "root" if owner is None else (str(owner.layer_id) if owner.layer_id > 0 else "@" + parent)
        ids = [[item.layer_id] + [clip.layer_id for _, clip in clips] for _, item, clips in units]
        previous = self.previous_chains.get(chain)
        by_place = previous is not None and sorted(i for u in previous for i in u) == sorted(i for u in ids for i in u)
        self.chains[chain] = ids
        for position, (index, item, clips) in enumerate(units):
            slot = f"{parent}/{position}"
            self.slots[item.as_pointer()] = slot
            self.by_place[item.as_pointer()] = by_place
            for k, (_, clip) in enumerate(clips):
                self.slots[clip.as_pointer()] = f"{slot}c{k}"
                self.by_place[clip.as_pointer()] = by_place

        for index, item, clips in units:
            backdrop = self.unit(index, item, clips, backdrop, y, uv)
            if backdrop is not None:
                self.sequence = backdrop[1]
        return backdrop

    def unit(self, index, item, clips, backdrop, y, uv):
        """One layer (or group) plus the layers clipped onto it."""
        if is_drawn_empty(item):
            return backdrop
        adjusts = is_live_adjustment(item)
        if adjusts and backdrop is None:
            return None                    # nothing underneath to adjust

        frame = self.frame(item, y)
        isolated = is_isolated(item, bool(clips))
        frame["bpsd_isolated"] = isolated

        if not isolated:
            return self.pass_through(index, item, backdrop, y, frame, uv)

        result = self.content(index, item, y, frame, uv, backdrop[0] if adjusts else None)
        if result is None:
            return backdrop
        color, shape = result

        for clip_index, clip in clips:
            if is_drawn_empty(clip):
                continue
            c_frame = self.frame(clip, y + 400)
            c_frame["bpsd_isolated"] = True
            clip_result = self.content(clip_index, clip, y + 400, c_frame, uv, color)
            if clip_result is None:
                continue
            c_color, c_shape = clip_result
            c_fx = self.fx.assign.get(fx_preview.layer_key(clip))
            if c_fx:
                # Effects and all, over the base's colour as if opaque: the group keeps the base's coverage
                color = self.fx_unit(clip, c_fx, c_color, c_shape, (color, 1.0), y + 400, c_frame, uv)[0]
                continue
            k = self.opacity(c_shape, y + 400, c_frame, clip)
            blended = self.group_node(blend_group(unit_blend_mode(clip)), y + 400, c_frame, clip,
                                      "Blend", Backdrop=color, Layer=c_color)
            blended["bpsd_blend"] = True
            color = self.mix_color(k, color, blended.outputs['Color'], y + 400, c_frame, clip, "Clip")

        # An adjustment layer with effects is drawn like a layer whose pixels are the adjusted backdrop and whose
        # shape is its mask
        fx = self.fx.assign.get(fx_preview.layer_key(item))
        if fx:
            return self.fx_unit(item, fx, color, shape, backdrop, y, frame, uv)

        alpha = self.opacity(shape, y, frame, item)
        if backdrop is None:
            return color, alpha

        bg_color, bg_alpha = backdrop
        if not adjusts and unit_blend_mode(item) == 'NORMAL':
            return self.composite_normal(bg_color, bg_alpha, color, alpha, y, frame, item)
        blended = self.group_node(blend_group(unit_blend_mode(item)), y, frame, item,
                                  "Blend", Backdrop=bg_color, Layer=color)
        blended["bpsd_blend"] = True
        blended["bpsd_unit"] = not adjusts
        if adjusts:
            # Recolours what is there, never adds coverage
            return self.mix_color(alpha, bg_color, blended.outputs['Color'], y, frame, item, "Adjust"), bg_alpha
        comp = self.group_node(composite_group(), y, frame, item, "Composite",
                               Backdrop=bg_color, **{"Backdrop Alpha": bg_alpha},
                               Layer=color, **{"Layer Alpha": alpha},
                               Blended=blended.outputs['Color'])
        return comp.outputs['Color'], comp.outputs['Alpha']

    def composite_normal(self, bg_color, bg_alpha, color, alpha, y, frame, item, label="Composite", unit=True):
        """A Normal layer over the backdrop: no blend group. For a unit (the layer's own mode, not an effect
        part's) the update operator rebuilds when the mode changes: bpsd_normal here, bpsd_unit on the blend group
        of the other modes."""
        comp = self.group_node(composite_normal_group(), y, frame, item, label,
                               Backdrop=bg_color, **{"Backdrop Alpha": bg_alpha},
                               Layer=color, **{"Layer Alpha": alpha})
        if unit:
            comp["bpsd_normal"] = True
        return comp.outputs['Color'], comp.outputs['Alpha']

    def effect_layer(self, state, amount, part, y, frame, item):
        """Composite one effect part onto state (color, alpha): a layer of the part's colour, mode and opacity,
        with amount (a baked map) as coverage."""
        if part.get("opacity", 0.0) <= 0.0:
            return state
        color, alpha = state
        fx_color = (*part.get("color", (0.0, 0.0, 0.0)), 1.0)
        k = self.math('MULTIPLY', amount, part["opacity"], y, frame, item, "Effect Opacity")
        mode = part.get("mode", 'NORMAL')
        if mode == 'NORMAL':
            return self.composite_normal(color, alpha, fx_color, k, y, frame, item, "Effect", unit=False)
        if mode in EFFECT_NEUTRAL:
            # Photoshop's special modes: the colour fades towards the neutral one, then blends at full strength
            faded = self.new('ShaderNodeMix', self.x, y, frame, item, "Effect Neutral")
            _set(faded, "data_type", 'RGBA')
            self.link(k, _sock(faded.inputs, 'Factor_Float'))
            n = EFFECT_NEUTRAL[mode]
            _set(_sock(faded.inputs, 'A_Color'), "default_value", (n, n, n, 1.0))
            _set(_sock(faded.inputs, 'B_Color'), "default_value", fx_color)
            self.x += self.COLUMN
            blended = self.group_node(blend_group(mode), y, frame, item, "Effect Blend",
                                      Backdrop=color, Layer=_sock(faded.outputs, 'Result_Color'))
            comp = self.group_node(effect_neutral_group(), y, frame, item, "Effect",
                                   Backdrop=color, **{"Backdrop Alpha": alpha},
                                   Layer=fx_color, **{"Layer Alpha": k}, Blended=blended.outputs['Color'])
            return comp.outputs['Color'], comp.outputs['Alpha']
        blended = self.group_node(blend_group(mode), y, frame, item, "Effect Blend",
                                  Backdrop=color, Layer=fx_color)
        comp = self.group_node(composite_group(), y, frame, item, "Effect",
                               Backdrop=color, **{"Backdrop Alpha": alpha},
                               Layer=fx_color, **{"Layer Alpha": k}, Blended=blended.outputs['Color'])
        return comp.outputs['Color'], comp.outputs['Alpha']

    def effect_layers(self, state, amounts, effect, y, frame, item):
        """Composite the bevel's shadow then highlight onto state (color, alpha)."""
        for amount, part in zip(amounts, (effect["shadow"], effect["highlight"])):
            state = self.effect_layer(state, amount, part, y, frame, item)
        return state

    def fx_maps(self, item, fx, y, frame, uv):
        """{part: map sockets} for the parts in fx ({part: [image name, channels]}), windowed parts multiplied by
        their window. One texture per page."""
        uv = self.item_uv(item, y, frame, uv)
        key = fx_preview.layer_key(item)
        windows = self.fx.windows.get(key, {})
        channels, maps = {}, {}
        for part, (name, chans) in sorted(fx.items()):
            if name not in channels:
                tex = self.texture(bpy.data.images.get(name), "Effect Maps", y - 600, frame, item, uv, True)
                tex[fx_preview.NODE_TAG] = True
                self.x += self.COLUMN + 60
                sep = self.new('ShaderNodeSeparateColor', self.x, y - 600, frame, item, "Effect Maps")
                self.links.new(tex.outputs['Color'], sep.inputs[0])
                self.x += self.COLUMN
                channels[name] = dict(zip(fx_preview.CHANNELS, (*sep.outputs, tex.outputs['Alpha'])))
            socks = [channels[name][c] for c in chans]
            if part in windows:
                u0, v0, u1, v1 = windows[part]
                window = self.group_node(fx_window_group(), y - 800, frame, item, "Effect Window", UV=uv,
                                         **{"Min U": u0, "Min V": v0, "Max U": u1, "Max V": v1})
                window[fx_preview.WINDOW_TAG] = f"{key}:{part}"
                socks = [self.math('MULTIPLY', sock, window.outputs['Factor'], y - 800, frame, item, "Windowed")
                         for sock in socks]
            maps[part] = socks
        return maps

    def fx_unit(self, item, fx, color, shape, backdrop, y, frame, uv, children=None):
        """A layer with previewed effects: see the notes at the top of the file.

        children: (index, mask socket or None) of a Pass Through group, whose children are composited onto the
        backdrop in place of color; its shape is the "shape" part of the pages.
        """
        bg_color, bg_alpha = backdrop if backdrop is not None else (None, 0.0)
        maps = self.fx_maps(item, fx, y, frame, uv)
        if children is not None:
            shape = maps["shape"][0]
        # {kind: [(effect id, effect)]}, in descriptor order; drawn last to first, so the first ends up on top
        kinds = {}
        for fx_id, _, args in fx_preview.drawn_effects(self.props, item):
            kinds.setdefault(args[0].get("kind"), []).append((fx_id, args[0]))

        def layers(state, kind, part="", y=y):
            for fx_id, effect in reversed(kinds.get(kind, [])):
                matte = maps.get(fx_id + part)
                if matte is not None:
                    state = self.effect_layer(state, matte[0], effect, y, frame, item)
            return state

        # Under the layer, drop shadows then outer glows. Outside they all go over the backdrop; inside only the
        # drop shadows the layer doesn't knock out (it always knocks out glows).
        outside = layers((bg_color, bg_alpha), "drop_shadow", y=y - 300)
        under = (bg_color, bg_alpha)
        for fx_id, shadow in reversed(kinds.get("drop_shadow", [])):
            if fx_id in maps and not shadow.get("knocks_out", True):
                under = self.effect_layer(under, maps[fx_id][0], shadow, y, frame, item)
        outside = layers(outside, "outer_glow", y=y - 300)

        fill = self.new('ShaderNodeValue', self.x, y - 200, frame, item, "Fill")
        _set(fill.outputs[0], "default_value", fill_opacity(item))
        if children is not None:
            inside = self.pass_through_content(item, children, under, shape, fill.outputs[0], y, frame, uv)
        elif unit_blend_mode(item) == 'NORMAL':
            inside = self.composite_normal(under[0], under[1], color, fill.outputs[0], y, frame, item)
        else:
            blended = self.group_node(blend_group(unit_blend_mode(item)), y, frame, item,
                                      "Blend", Backdrop=under[0], Layer=color)
            blended["bpsd_blend"] = True
            blended["bpsd_unit"] = True
            comp = self.group_node(composite_group(), y, frame, item, "Composite",
                                   Backdrop=under[0], **{"Backdrop Alpha": under[1]},
                                   Layer=color, **{"Layer Alpha": fill.outputs[0]},
                                   Blended=blended.outputs['Color'])
            inside = (comp.outputs['Color'], comp.outputs['Alpha'])

        inside = layers(inside, "inner_glow")
        inside = layers(inside, "inner_shadow")
        # A stroke's parts: inside over the content, outside over the backdrop (each a share of what it may cover)
        inside = layers(inside, "stroke", ".in")
        outside = layers(outside, "stroke", ".out", y=y - 300)

        bevel = fx_preview.bevel_settings(self.props, item)
        if bevel is not None and "in" in maps:
            hi_in, lo_in = maps["in"]
            inside = self.effect_layers(inside, (lo_in, hi_in), bevel[0], y, frame, item)
        if bevel is not None and "out" in maps:
            hi_out, lo_out = maps["out"]
            outside = self.effect_layers(outside, (lo_out, hi_out), bevel[0], y - 300, frame, item)

        # Inside over the layer's coverage, outside over the rest
        mixed = self.group_node(pass_through_group(), y, frame, item, "Coverage",
                                Backdrop=outside[0], **{"Backdrop Alpha": outside[1]},
                                Group=inside[0], **{"Group Alpha": inside[1]},
                                Factor=shape if shape is not None else 1.0)
        fade = self.opacity(None, y, frame, item, with_fill=False)
        node = self.group_node(pass_through_group(), y, frame, item, "Layer Opacity",
                               Backdrop=bg_color, **{"Backdrop Alpha": bg_alpha},
                               Group=mixed.outputs['Color'], **{"Group Alpha": mixed.outputs['Alpha']}, Factor=fade)
        return node.outputs['Color'], node.outputs['Alpha']

    def pass_through_content(self, item, children, under, shape, fill, y, frame, uv):
        """A Pass Through group's content for its effects: its children composited onto under, divided back by
        their merged alpha (shape / mask) as if they were one layer of that colour, then faded by fill."""
        index, mask = children
        self.x += self.COLUMN
        result = self.stack(index, None if under[0] is None else under, y, uv)
        if result is None:
            result = under
        safe = self.math('MAXIMUM', shape, 1.0 / 1024, y - 200, frame, item, "Shape")
        k = self.math('DIVIDE', mask if mask is not None else 1.0, safe, y - 200, frame, item, "1 / Merged Alpha")
        u = self.group_node(unpremultiply_group(), y, frame, item, "Unpremultiply",
                            Backdrop=under[0], **{"Backdrop Alpha": under[1]},
                            Group=result[0], **{"Group Alpha": result[1]}, Factor=k)
        node = self.group_node(pass_through_group(), y, frame, item, "Fill Fade",
                               Backdrop=under[0], **{"Backdrop Alpha": under[1]},
                               Group=u.outputs['Color'], **{"Group Alpha": u.outputs['Alpha']}, Factor=fill)
        return node.outputs['Color'], node.outputs['Alpha']

    def pass_through(self, index, item, backdrop, y, frame, uv):
        uv = self.item_uv(item, y, frame, uv)
        mask = self.mask(index, item, y, frame, uv)
        fx = self.fx.assign.get(fx_preview.layer_key(item))
        if fx and "shape" in fx:
            return self.fx_unit(item, fx, None, None, backdrop, y, frame, uv, children=(index, mask))
        fade = self.opacity(mask, y, frame, item)

        self.x += self.COLUMN
        result = self.stack(index, backdrop, y, uv)
        if result is None or result is backdrop:
            return backdrop

        g_color, g_alpha = result
        if backdrop is None:
            return g_color, self.math('MULTIPLY', g_alpha, fade, y, frame, item, "* Group Fade")

        bg_color, bg_alpha = backdrop
        node = self.group_node(pass_through_group(), y, frame, item, "Pass Through",
                               Backdrop=bg_color, **{"Backdrop Alpha": bg_alpha},
                               Group=g_color, **{"Group Alpha": g_alpha}, Factor=fade)
        return node.outputs['Color'], node.outputs['Alpha']

    def decode(self, color, y):
        return self.group_node(decode_group(), y, None, None, "sRGB Decode", Color=color).outputs['Color']


GROUP_SOCKETS = (
    ("UV", 'INPUT', 'NodeSocketVector'),
    ("Out Color", 'OUTPUT', 'NodeSocketColor'),
    ("Out Alpha", 'OUTPUT', 'NodeSocketFloat'),
    ("Out Shader", 'OUTPUT', 'NodeSocketShader'),
)

def _ensure_interface(ng):
    """Add any missing group sockets, leaving existing ones (and their links) alone."""
    existing = {
        (item.name, item.in_out): item
        for item in ng.interface.items_tree
        if item.item_type == 'SOCKET'
    }

    for name, in_out, socket_type in GROUP_SOCKETS:
        item = existing.get((name, in_out))
        if item is None:
            ng.interface.new_socket(name=name, in_out=in_out, socket_type=socket_type)
        elif item.socket_type != socket_type:
            item.socket_type = socket_type


# --- texture slots -------------------------------------------------------------------------------------------------
# One material can sample only so many images: the GPU's per-shader limit (32 on most desktop GPUs under OpenGL) less
# the two EEVEE keeps for itself (measured in Material Preview, Blender 5.2, RX 9070 XT: 30 images draw, 31 are pink).
# Past it the whole material draws pink. Every loaded layer, mask and effects page is one; colour ramps and curves
# share one more.

# Tests set this to try the atlases where the GPU wouldn't need them, or without one
TEXTURE_LIMIT_OVERRIDE = None


def texture_limit():
    """Images one material can sample, or None when there is no GPU to ask (background mode)."""
    if TEXTURE_LIMIT_OVERRIDE is not None:
        return TEXTURE_LIMIT_OVERRIDE
    if bpy.app.background:
        return None
    try:
        import gpu
        return gpu.capabilities.max_textures_frag_get() - 2
    except Exception:
        return None


def _tree_textures(tree, images, seen):
    """Add the images tree samples (nested groups included) to images; True if it has colour ramps or curves."""
    if tree is None or tree.name in seen:
        return False
    seen.add(tree.name)
    band = False
    for node in tree.nodes:
        if node.type == 'TEX_IMAGE':
            if node.image is not None:
                images.add(node.image.name)
                if node.image.source == 'TILED':
                    images.add(node.image.name + "\0tile map")     # a tiled image is an array and its tile map
        elif node.type in {'VALTORGB', 'CURVE_RGB', 'CURVE_VEC', 'CURVE_FLOAT'}:
            band = True
        elif node.type == 'GROUP':
            band = _tree_textures(node.node_tree, images, seen) or band
    return band


def texture_use(ng, exclude=()):
    """Textures the fullest material drawing ng samples (ng alone if no material uses it). exclude: image names
    not to count."""
    trees = [m.node_tree for m in bpy.data.materials
             if m.node_tree and any(n.type == 'GROUP' and n.node_tree == ng for n in m.node_tree.nodes)] or [ng]
    worst = 0
    for tree in trees:
        images = set()
        band = _tree_textures(tree, images, set())
        images.difference_update(exclude)
        worst = max(worst, len(images) + int(band))
    return worst


def sync_psd_preview(ng, props, on):
    """The flattened PSD image is only sampled while the output shows it: it would hold a texture slot."""
    img = bpy.data.images.get(props.active_psd_image) if on and props.active_psd_image != 'NONE' else None
    for node in ng.nodes:
        if node.get("bpsd_psd_preview") and node.image != img:
            node.image = img


# --- atlases ---------------------------------------------------------------------------------------------------
# Past the texture limit, layers are sampled from UDIM atlases (see atlas.py) until the material fits: first the
# layers selected longest ago, never the selected layer or its mask (painting needs their own textures) or 16/32-bit
# ones. The plan - {image name: "color" or "mask"} - is kept on the node group; selecting a layer that's in it builds
# again without it. Each such layer samples its tile through two nodes (UV wrapped into 0-1, moved onto the tile).

ATLAS_KEY = "bpsd_atlas_plan"
# Layer images (atlas.ident) selected lately, the last most recent: the atlases take the others first
_recent = []


def note_recent(image):
    if image is None:
        return
    key = atlas.ident(image)
    if key in _recent:
        _recent.remove(key)
    _recent.append(key)
    del _recent[:-64]


def _plan_of(ng):
    try:
        plan = json.loads(ng.get(ATLAS_KEY, "{}"))
        return plan if isinstance(plan, dict) else {}
    except (TypeError, ValueError):
        return {}


def _hot_images(props):
    """The images the selection paints on, which must be textures of their own (temp channels never go into an
    atlas)."""
    index = props.active_layer_index
    if not (0 <= index < len(props.layer_list)):
        return []
    item = props.layer_list[index]
    found = []
    for is_mask in (False, True):
        img = ui_ops.find_loaded_image(props.active_psd_path, index, is_mask, item.layer_id)
        if img is not None:
            found.append(img)
    return found


def _hot_idents(props):
    return {atlas.ident(img) for img in _hot_images(props)}


def _atlas_cost(plan):
    return 2 * len(set(plan.values()))


def _replan(ng, props, plan, limit):
    """The plan that fits ng's material within limit, given it was built with plan."""
    if limit is None:
        return {}
    used = texture_use(ng)
    if used <= limit:
        # Everything fits as textures of its own again: no atlases
        if plan and used - _atlas_cost(plan) + len(plan) <= limit:
            return {}
        return plan
    hot = _hot_idents(props)
    candidates = {}
    for node in ng.nodes:
        img = node.image if node.type == 'TEX_IMAGE' else None
        if img is None or img.get("psd_path") != props.active_psd_path or not atlas.eligible(img):
            continue
        key = atlas.ident(img)
        if key not in hot and key not in plan:
            candidates[key] = img
    recency = {key: i for i, key in enumerate(_recent)}
    order = sorted(candidates.items(), key=lambda kv: (kv[1].is_dirty, recency.get(kv[0], -1)))
    new, kinds, over = dict(plan), set(plan.values()), used - limit
    start = over
    for key, img in order:
        if over <= 0:
            break
        kind = atlas.kind_of(img)
        new[key] = kind
        over -= 1
        if kind not in kinds:
            kinds.add(kind)
            over += 2
    return new if over < start else plan


def ensure_selection_direct(props):
    """Give the selected layer its own texture again if it's in an atlas: painting needs one. True if rebuilt."""
    hot = _hot_images(props)
    for img in hot:
        note_recent(img)
    ng = bpy.data.node_groups.get(ui_ops.get_psd_group_name(props.active_psd_path))
    if ng is None or not any(atlas.ident(img) in _plan_of(ng) for img in hot):
        return False
    build_psd_tree(ng, props)
    return True


def build_psd_tree(ng, props, layout=None):
    """(Re)generate the composite inside ng, in place (see the top of the file). Loads nothing; images must be in place.

    layout: fx_preview.prepare()'s result when the caller already has it; otherwise effects are baked here.
    Past the GPU's texture limit, builds again with layers in atlases (see ATLAS_KEY).
    """
    from . import gpu_comp
    if gpu_comp.active(props):
        # The stack is composited on the GPU into one image (gpu_comp), effects from the same baked pages; no
        # atlases
        if layout is None:
            layout = fx_preview.prepare(props)
        _build_psd_tree(ng, props, layout, {}, gpu_tree=True)
        gpu_comp.request(props)
        return
    if layout is None:
        layout = fx_preview.prepare(props)
    hot = _hot_idents(props)
    images = atlas.images_of(props.active_psd_path)
    plan = {key: kind for key, kind in _plan_of(ng).items() if key not in hot and key in images}
    _build_psd_tree(ng, props, layout, plan)
    new_plan = _replan(ng, props, plan, texture_limit())
    if new_plan != plan:
        _build_psd_tree(ng, props, layout, new_plan)


def _build_psd_tree(ng, props, layout, plan, gpu_tree=False):
    # Only the nodes: clearing the interface as well deletes the group's
    # sockets, and with them every link from the group node in the material
    # (Out Color -> Base Color etc.). Recreating same-named sockets does not
    # bring those links back.
    preview_on = 0.0
    for node in ng.nodes:
        if node.get("bpsd_output_toggle"):
            preview_on = node.inputs['Factor'].default_value
    if ng.get("bpsd_graph_version") != GRAPH_VERSION:
        ng.nodes.clear()            # another version's nodes: nothing to take back, and one call removes them all
    _ensure_interface(ng)

    ng["bpsd_structure_signature"] = props.structure_signature
    ng["bpsd_graph_version"] = GRAPH_VERSION
    ng["bpsd_gpu"] = gpu_tree
    if not gpu_tree and "bpsd_gpu_images" in ng:
        del ng["bpsd_gpu_images"]           # the GPU tree's image references (gpu_comp.keep_images)
    ng[fx_preview.ASSIGN_KEY] = layout.assign_json()

    b = _PSDBuilder(ng, props)
    b.atlas = atlas.ensure(props.active_psd_path, plan)
    ng[ATLAS_KEY] = json.dumps(plan)
    links = b.links
    input_node = b.new('NodeGroupInput', -700, 0, role="Group Input")

    b.fx = layout
    b.x = -400
    if gpu_tree:
        from . import gpu_comp
        result = gpu_comp.build_nodes(b, props, input_node.outputs['UV'])
        final_col, final_alp = result
    else:
        result = b.stack(-1, None, 0, input_node.outputs['UV'])

    if gpu_tree:
        pass
    elif result is None:
        rgb = b.new('ShaderNodeRGB', b.x, 0, role="Empty Color")
        _set(rgb.outputs[0], "default_value", (0.0, 0.0, 0.0, 1.0))
        val = b.new('ShaderNodeValue', b.x, -200, role="Empty Alpha")
        _set(val.outputs[0], "default_value", 0.0)
        b.x += b.COLUMN
        final_col, final_alp = rgb.outputs[0], val.outputs[0]
    else:
        final_col, final_alp = result
        final_col = b.decode(final_col, 0)
        # Cycles before 5.1 evaluates a Mix Shader's factor - the alpha here -
        # before its shaders, holding every layer's colour values until then;
        # on a big stack that overflowed the SVM stack. Tying the alpha to the
        # colour keeps evaluation one layer at a time. max(colour, 1) is 1.
        if SEQUENCE_GATES:
            gate = b.math('MAXIMUM', final_col, 1.0, -200, None, None, "Sequence")
            final_alp = b.math('MULTIPLY', final_alp, gate, -200, None, None, "Alpha")

    end_x = b.x

    output_node = b.new('NodeGroupOutput', end_x + 1000, 0, role="Group Output")

    psd_tex = None
    if props.active_psd_image != 'NONE':
        main_img = bpy.data.images.get(props.active_psd_image)
        if main_img:
            psd_tex = b.new('ShaderNodeTexImage', end_x - 100, 300, label="PSD Preview")
            _set(psd_tex, "image", main_img if preview_on > 0.5 else None)
            _set(psd_tex, "interpolation", get_interpolation_mode(props))
            psd_tex["bpsd_psd_preview"] = True

    output_mix = b.new('ShaderNodeMix', end_x + 150, 100, label="Output Toggle")
    _set(output_mix, "data_type", 'RGBA')
    _set(output_mix, "blend_type", 'MIX')
    output_mix["bpsd_output_toggle"] = True
    _set(_sock(output_mix.inputs, 'Factor_Float'), "default_value", preview_on)

    links.new(final_col, _sock(output_mix.inputs, 'A_Color'))
    if psd_tex:
        links.new(psd_tex.outputs['Color'], _sock(output_mix.inputs, 'B_Color'))
    else:
        _set(_sock(output_mix.inputs, 'B_Color'), "default_value", (0.5, 0.5, 0.5, 1.0))

    mix_result = _sock(output_mix.outputs, 'Result_Color')

    # Stencil view: while the stencil mask is what's being painted (paint_mask_ops), its unselected (black) parts
    # are tinted red over the result, like Photoshop's Quick Mask. The stencil is painted as a single image, so the
    # node only holds it (and a texture slot) while it is shown: paint_mask_ops.sync_nodes sets the image and the
    # view value below.
    from . import paint_mask_ops
    stencil_tex = b.new('ShaderNodeTexImage', end_x + 150, 450, label="Stencil")
    _set(stencil_tex, "interpolation", get_interpolation_mode(props))
    stencil_tex[paint_mask_ops.NODE_KEY] = True
    links.new(input_node.outputs['UV'], stencil_tex.inputs['Vector'])
    stencil_on = b.new('ShaderNodeValue', end_x + 150, 150, label="Stencil View")
    stencil_on[paint_mask_ops.VIEW_KEY] = True
    unselected = b.new('ShaderNodeMath', end_x + 400, 500, role="Stencil Unselected")
    _set(unselected, "operation", 'SUBTRACT')
    _set(unselected.inputs[0], "default_value", 1.0)
    links.new(stencil_tex.outputs['Color'], unselected.inputs[1])
    tint = b.new('ShaderNodeMath', end_x + 400, 350, role="Stencil On")
    _set(tint, "operation", 'MULTIPLY')
    links.new(unselected.outputs[0], tint.inputs[0])
    links.new(stencil_on.outputs[0], tint.inputs[1])
    half = b.new('ShaderNodeMath', end_x + 550, 350, role="Stencil Half")
    _set(half, "operation", 'MULTIPLY')
    links.new(tint.outputs[0], half.inputs[0])
    _set(half.inputs[1], "default_value", 0.5)
    stencil_mix = b.new('ShaderNodeMix', end_x + 700, 100, label="Stencil Tint")
    _set(stencil_mix, "data_type", 'RGBA')
    _set(stencil_mix, "blend_type", 'MIX')
    links.new(half.outputs[0], _sock(stencil_mix.inputs, 'Factor_Float'))
    links.new(mix_result, _sock(stencil_mix.inputs, 'A_Color'))
    _set(_sock(stencil_mix.inputs, 'B_Color'), "default_value", (1.0, 0.0, 0.0, 1.0))
    mix_result = _sock(stencil_mix.outputs, 'Result_Color')

    links.new(mix_result, output_node.inputs['Out Color'])
    links.new(final_alp, output_node.inputs['Out Alpha'])

    emission = b.new('ShaderNodeEmission', end_x, -350, label="Color Emission")
    links.new(mix_result, emission.inputs['Color'])

    # See OPAQUE_KEY
    opaque = result is not None and composite_opaque(props)
    ng[OPAQUE_KEY] = opaque
    if opaque:
        links.new(emission.outputs['Emission'], output_node.inputs['Out Shader'])
    else:
        transparent = b.new('ShaderNodeBsdfTransparent', end_x, -200, label="Transparent")
        mix_shader = b.new('ShaderNodeMixShader', end_x + 200, -250, label="Alpha Mix")
        links.new(final_alp, mix_shader.inputs['Fac'])
        links.new(transparent.outputs['BSDF'], mix_shader.inputs[1])
        links.new(emission.outputs['Emission'], mix_shader.inputs[2])
        links.new(mix_shader.outputs['Shader'], output_node.inputs['Out Shader'])

    b.finish()
    atlas.drop_unused(props.active_psd_path)
    fx_preview.drop_unused_pages(props, layout)
    paint_mask_ops.sync_nodes(props)
    try:
        ui_ops.keep_paint_target(bpy.context, props)
    except Exception as e:
        print(f"BPSD: Could not keep the paint target on the selected layer: {e}")


class BPSD_OT_create_psd_nodes(bpy.types.Operator):
    bl_idname = "bpsd.create_psd_nodes"
    bl_label = "Create PSD Node Network"
    bl_description = "Create or update the PSD node group and add it to the active material"
    bl_options = {'REGISTER', 'UNDO'}

    # Off for rebuilds Blender triggers itself (incoming syncs, UV overrides).
    # Those run with whatever object happens to be active, and wiring would
    # drop a PSD group, UV node and Material Output into that object's
    # material. Only the Make Nodes button should touch a material.
    wire_material: bpy.props.BoolProperty(default=True, options={'SKIP_SAVE', 'HIDDEN'}) # type: ignore
    # Only load layers with no image yet (after a layer stack edit: the loaded ones kept their pixels)
    only_missing: bpy.props.BoolProperty(default=False, options={'SKIP_SAVE', 'HIDDEN'}) # type: ignore

    def execute(self, context):
        props = context.scene.bpsd_props

        if not props.active_psd_path or len(props.layer_list) == 0:
            self.report({'ERROR'}, "No PSD loaded.")
            return {'CANCELLED'}

        bpy.ops.bpsd.load_all_layers('EXEC_DEFAULT', only_missing=self.only_missing)

        group_name = ui_ops.get_psd_group_name(props.active_psd_path)
        ng = bpy.data.node_groups.get(group_name)

        obj = context.active_object
        mat = obj.active_material if (obj and self.wire_material) else None

        if not ng:
            if not self.wire_material:
                # A rebuild Blender triggered itself; there is nothing to rebuild yet
                return {'CANCELLED'}
            ng = bpy.data.node_groups.new(name=group_name, type='ShaderNodeTree')

        build_psd_tree(ng, props)

        if mat is None:
            self.report({'INFO'}, "Updated the PSD node group (no active material to add it to)" if self.wire_material
                        else "Updated the PSD node group")
            return {'FINISHED'}

        if not mat.use_nodes:
            mat.use_nodes = True
        tree = mat.node_tree
        # Wiring the output only in a blank graph: in a graph of the user's own, a new Material Output or
        # relinked Surface breaks whatever they had built
        blank = is_blank_material_graph(tree, ng)

        root_node = next((n for n in tree.nodes if n.type == 'GROUP' and n.node_tree == ng), None)
        added = root_node is None
        if added:
            root_node = tree.nodes.new('ShaderNodeGroup')
            root_node.node_tree = ng
            root_node.location = _free_location(tree, root_node) if not blank else (0, 300)
            root_node.width = 200

        root_node.label = "PSD Output"
        for n in tree.nodes:
            n.select = False
        root_node.select = True
        tree.nodes.active = root_node

        # The group's textures read its UV input, which samples nothing when left unlinked. Our own UV node,
        # linked only to the group, touches nothing else.
        uv_socket = root_node.inputs.get('UV')
        if uv_socket is not None and not uv_socket.is_linked:
            uv_node = next((n for n in tree.nodes if n.type == 'UVMAP' and n.get("bpsd_uv_input")), None)
            if not uv_node:
                uv_node = tree.nodes.new('ShaderNodeUVMap')
                uv_node["bpsd_uv_input"] = True
                uv_node.location = (root_node.location.x - 300, root_node.location.y - 200)
            tree.links.new(uv_node.outputs['UV'], uv_socket)

        if blank:
            outputs = [n for n in tree.nodes if n.type == 'OUTPUT_MATERIAL']
            mat_output = next((n for n in outputs if n.is_active_output), outputs[0] if outputs else None)
            if mat_output is None:
                mat_output = tree.nodes.new('ShaderNodeOutputMaterial')
                mat_output["bpsd_managed"] = True
                mat_output.location = (root_node.location.x + 300, root_node.location.y - 100)
            tree.links.new(root_node.outputs['Out Shader'], mat_output.inputs['Surface'])
            self.report({'INFO'}, "Created/Updated PSD Node Network")
        elif added:
            self.report({'INFO'}, "Added the PSD Output node, not connected: the material already has other nodes")
        else:
            self.report({'INFO'}, "Updated the PSD node group")
        return {'FINISHED'}


def is_blank_material_graph(tree, ng):
    """Nothing in the material but Material Outputs and BPSD's own nodes (the PSD group, its UV node)."""
    for n in tree.nodes:
        if n.type == 'OUTPUT_MATERIAL':
            continue
        if n.type == 'GROUP' and n.node_tree == ng:
            continue
        if n.type == 'UVMAP' and n.get("bpsd_uv_input"):
            continue
        return False
    return True


def _free_location(tree, new_node):
    """Left of everything else in the graph, so a new node covers nothing."""
    others = [n for n in tree.nodes if n != new_node and n.parent is None]
    if not others:
        return (0, 300)
    left = min(n.location.x for n in others)
    top = max(n.location.y for n in others)
    return (left - 450, top)


def _debug_tree(context):
    obj = context.active_object
    if not obj or not obj.active_material or not obj.active_material.use_nodes:
        return None
    return obj.active_material.node_tree


class BPSD_OT_create_layer_node(bpy.types.Operator):
    bl_idname = "bpsd.create_layer_node"
    bl_label = "Add Layer Node"
    bl_description = "Add a node setup for this layer"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        props = context.scene.bpsd_props
        idx = props.active_layer_index
        if idx < 0: return {'CANCELLED'}
        item = props.layer_list[idx]

        tree = _debug_tree(context)
        if not tree: return {'CANCELLED'}
        if not ui_ops.find_loaded_image(props.active_psd_path, idx, False, item.layer_id):
            return {'CANCELLED'}

        b = _PSDBuilder(tree, props)
        frame = b.frame(item, 0)
        color, shape = b.content(idx, item, 0, frame, None)
        b.opacity(shape, 0, frame, item)
        b.decode(color, 0).node.parent = frame
        return {'FINISHED'}

class BPSD_OT_create_layer_frame(bpy.types.Operator):
    bl_idname = "bpsd.create_layer_frame"
    bl_label = "Create Layer Frame"
    bl_description = "Alias for create layer node"
    bl_options = {'REGISTER', 'UNDO'}
    layer_index: bpy.props.IntProperty(default=-1) # type: ignore

    def execute(self, context):
        return bpy.ops.bpsd.create_layer_node('EXEC_DEFAULT')

class BPSD_OT_create_group_nodes(bpy.types.Operator):
    bl_idname = "bpsd.create_group_nodes"
    bl_label = "Create Group Nodes (Debug)"
    bl_description = "Generate recursive nodes for the first found group"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        props = context.scene.bpsd_props
        group_idx = -1
        for i, item in enumerate(props.layer_list):
            if item.layer_type == 'GROUP':
                group_idx = i
                break
        if group_idx == -1: return {'CANCELLED'}

        tree = _debug_tree(context)
        if not tree: return {'CANCELLED'}

        b = _PSDBuilder(tree, props)
        result = b.stack(group_idx, None, 0, None)
        if result:
            b.decode(result[0], 0)
        return {'FINISHED'}


class BPSD_OT_update_psd_nodes(bpy.types.Operator):
    bl_idname = "bpsd.update_psd_nodes"
    bl_label = "Update Node Values"
    bl_description = "Update opacity, visibility and blend modes in the node group without rebuilding it"

    def execute(self, context):
        props = context.scene.bpsd_props

        group_name = ui_ops.get_psd_group_name(props.active_psd_path)
        ng = bpy.data.node_groups.get(group_name)
        if not ng:
            self.report({'ERROR'}, f"PSD Node Group '{group_name}' not found.")
            return {'CANCELLED'}

        stored_sig = ng.get("bpsd_structure_signature", "")
        if stored_sig != props.structure_signature:
            self.report({'WARNING'}, "Structure signature mismatch. Changes to hierarchy/masking require full regeneration.")

        index_of = {item.layer_id: i for i, item in enumerate(props.layer_list) if item.layer_id > 0}
        layer_map = {lid: props.layer_list[i] for lid, i in index_of.items()}

        # Trees from an older generator, or a group switched to or from Pass
        # Through in the sidebar, need new nodes rather than new values. The
        # images are already loaded, so rebuild in place.
        rebuild = ng.get("bpsd_graph_version") != GRAPH_VERSION
        # A change that lets the stack be see-through, or stops it, swaps Out Shader's nodes (see OPAQUE_KEY)
        rebuild = rebuild or bool(ng.get(OPAQUE_KEY, False)) != composite_opaque(props)
        # GPU compositing switched on or off, or the file came to need (or stopped needing) the node tree
        from . import gpu_comp
        rebuild = rebuild or gpu_comp.is_gpu_tree(ng) != gpu_comp.active(props)
        for node in ng.nodes:
            lid = node.get("bpsd_layer_id", 0)
            if not rebuild and node.type == 'FRAME' and "bpsd_isolated" in node and lid in layer_map:
                item = layer_map[lid]
                if item.layer_type == 'GROUP' and not item.is_clipping_mask:
                    expected = is_isolated(item, has_clipped_layers(props.layer_list, index_of[lid]))
                    rebuild = bool(node["bpsd_isolated"]) != expected

        if rebuild:
            build_psd_tree(ng, props)
            return {'FINISHED'}

        target_interp = get_interpolation_mode(props)

        for node in ng.nodes:
            if node.type == 'TEX_IMAGE' and node.interpolation != target_interp:
                node.interpolation = target_interp

            lid = node.get("bpsd_layer_id", 0)
            if lid <= 0 or lid not in layer_map:
                continue
            item = layer_map[lid]

            if node.type == 'TEX_IMAGE' and node.label == "Layer Color":
                if item.temp_channel_active:
                    target_image = bpy.data.images.get(f"Temp_LayerID_{item.layer_id}")
                else:
                    target_image = ui_ops.find_loaded_image(props.active_psd_path, -1, False, item.layer_id)

                if "bpsd_atlas_of" in node:
                    # Sampled from an atlas (see ATLAS_KEY): another image means another plan
                    if target_image and target_image != node["bpsd_atlas_of"]:
                        build_psd_tree(ng, props)
                        return {'FINISHED'}
                elif target_image and node.image != target_image:
                    node.image = target_image

            elif node.type == 'FRAME':
                if node.label != item.name:
                    node.label = item.name

            elif node.type == 'RGB' and node.label == "Adj Color":
                col = (*item.adj_vis_color, 1.0)
                if node.outputs[0].default_value[:] != col:
                    node.outputs[0].default_value = col

            elif node.type == 'VALUE' and node.label == "Adj Alpha":
                if node.outputs[0].default_value != item.adj_vis_alpha:
                    node.outputs[0].default_value = item.adj_vis_alpha

            elif node.type == 'MATH' and node.label == "* Opacity":
                eff_opacity = effective_opacity(item) * (fill_opacity(item) if node.get("bpsd_with_fill", True) else 1.0)
                if node.inputs[1].default_value != eff_opacity:
                    node.inputs[1].default_value = eff_opacity

            elif node.type == 'VALUE' and node.label == "Fill":
                if node.outputs[0].default_value != fill_opacity(item):
                    node.outputs[0].default_value = fill_opacity(item)

            elif node.type == 'GROUP' and node.get("bpsd_blend"):
                tree = blend_group(unit_blend_mode(item))
                if node.node_tree != tree:
                    if node.get("bpsd_unit") and unit_blend_mode(item) == 'NORMAL':
                        # Normal layers composite without a blend group (composite_normal)
                        build_psd_tree(ng, props)
                        return {'FINISHED'}
                    # The node's keys name its group (_PSDBuilder.new): renamed with it, the next build takes it back
                    for key in ("bpsd_key", "bpsd_place"):
                        if key in node and node.node_tree is not None:
                            node[key] = node[key].replace(f"|{node.node_tree.name}#", f"|{tree.name}#")
                    node.node_tree = tree

            elif node.type == 'GROUP' and node.get("bpsd_normal") and unit_blend_mode(item) != 'NORMAL':
                build_psd_tree(ng, props)
                return {'FINISHED'}

        if gpu_comp.is_gpu_tree(ng):
            # Opacity, visibility, blend modes, images, adjustments: all in the composite. Effects whose layer
            # changed are baked again first, as for the node tree (refresh_effects composites again after)
            gpu_comp.set_paint_target(props, ui_ops.paint_target_image(props))
            fx_preview.refresh_effects(props, ng)
            gpu_comp.request(props)
            return {'FINISHED'}
        fx_preview.refresh_effects(props, ng)
        if _plan_of(ng):
            # Layers reloaded from the PSD need their tiles written again
            atlas.refresh(props.active_psd_path)
        return {'FINISHED'}
