import bisect
import json
import math
import bpy
from . import fx_preview, ui_ops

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

# Bump when the generated graph changes shape: trees built by an older version
# are rebuilt instead of patched by the update operator.
GRAPH_VERSION = 10

# Bump when a shared group's contents change; stale groups are rebuilt in place.
SHARED_GROUP_VERSION = 1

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
LIVE_ADJUSTMENTS = {'hue_saturation', 'curves', 'levels', 'gradient_map', 'posterize'}


def adjustment_settings(item):
    """Decoded settings of an adjustment layer the preview computes, else None."""
    if (item.layer_type != 'ADJUSTMENT' or item.adjustment_type not in LIVE_ADJUSTMENTS
            or not item.adjustment_data):
        return None
    try:
        return json.loads(item.adjustment_data)
    except ValueError:
        return None


def is_live_adjustment(item):
    return adjustment_settings(item) is not None


def unit_blend_mode(item):
    if item.layer_type == 'ADJUSTMENT' and not is_live_adjustment(item):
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

def _encode_body(g, c):
    # scene linear -> sRGB, the exact piecewise curve
    lo = g.vec('SCALE', c, scale=12.92)
    hi = g.vec('MULTIPLY_ADD', g.gamma(c, 1.0 / 2.4), 1.055, -0.055)
    return (g.select(g.step(c, 0.0031308), lo, hi),)


def _decode_body(g, c):
    lo = g.vec('SCALE', c, scale=1.0 / 12.92)
    hi = g.gamma(g.vec('MULTIPLY_ADD', c, 1.0 / 1.055, 0.055 / 1.055), 2.4)
    return (g.select(g.step(c, 0.04045), lo, hi),)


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
    i0, i1, o0, o1, gamma = record
    lo, span = i0 / 255.0, max(i1 - i0, 1) / 255.0
    out0, out_span = o0 / 255.0, (o1 - o0) / 255.0
    e = 1.0 / max(gamma, 0.01)
    x1 = y1 = s0 = s1 = 0.0
    if gamma > 1.0:
        s0 = 2.0 ** gamma
        x1 = 2.0 * s0 ** (1.0 / (e - 1.0))
        y1, s1 = x1 ** e, e * x1 ** (e - 1.0)

    def f(x):
        t = min(max((x - lo) / span, 0.0), 1.0)
        if t < x1:
            b, c = t / x1, (x1 - t) / x1
            v = s0 * x1 * b * c * c + (y1 * (2.0 - b + c) - s1 * x1 * c) * b * b
        else:
            v = t ** e
        return out0 + out_span * v
    return f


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


def fill_rgb_curves(node, tables):
    """Set an RGB Curves node's R, G and B curves to straight lines through the table points; C stays straight."""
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
    segment's own step), clamped to each segment's two stop values. A stop's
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
        out.append(min(max(v, min(p0, p1)), max(p0, p1)))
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
    ramp.color_mode = 'RGB'
    ramp.interpolation = 'LINEAR'
    samples = gradient_samples(settings)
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
    found = False
    tables = None
    for node in ng.nodes:
        if node.type == 'CURVE_RGB' and node.get("bpsd_layer_id") == layer_id and node.get("bpsd_levels"):
            tables = tables or levels_tables(settings)
            fill_rgb_curves(node, tables)
            found = True
    return found


def update_posterize_preview(props, layer_id, levels):
    """Set a posterize layer's levels in the preview in place, without rebuilding the tree.
    Returns whether the layer had a posterize node."""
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


class _PSDBuilder:
    """Builds the layer stack into a node tree.

    A layer result is a (color, alpha) pair of sockets with sRGB-encoded,
    straight colour; None stands for a fully transparent backdrop.
    """

    COLUMN = 220

    def __init__(self, tree, props):
        self.nodes = tree.nodes
        self.links = tree.links
        self.props = props
        self.x = 0
        # Alpha of the last finished layer, see sequenced_uv()
        self.sequence = None
        self._sequenced = {}
        # fx_preview.prepare()'s Layout: where each layer's effect maps are
        self.fx = fx_preview.Layout()

    def new(self, node_type, x, y, frame=None, item=None, label=None):
        node = self.nodes.new(node_type)
        node.location = (x, y)
        if label:
            node.label = label
        if frame:
            node.parent = frame
        if item is not None and item.layer_id > 0:
            node["bpsd_layer_id"] = item.layer_id
        return node

    def link(self, src, dst):
        if src is not None:
            self.links.new(src, dst)

    def math(self, op, a, b, y, frame, item, label=None):
        node = self.new('ShaderNodeMath', self.x, y, frame, item, label)
        node.operation = op
        for sock, val in zip(node.inputs, (a, b)):
            if isinstance(val, bpy.types.NodeSocket):
                self.links.new(val, sock)
            else:
                sock.default_value = val
        self.x += self.COLUMN
        return node.outputs[0]

    def group_node(self, tree, y, frame, item, label=None, **inputs):
        node = self.new('ShaderNodeGroup', self.x, y, frame, item, label)
        node.node_tree = tree
        node.width = 180
        for name, val in inputs.items():
            if isinstance(val, bpy.types.NodeSocket):
                self.links.new(val, node.inputs[name])
            elif val is not None:
                node.inputs[name].default_value = val
        self.x += self.COLUMN
        return node

    def frame(self, item, y):
        frame = self.new('NodeFrame', self.x, y, item=item, label=item.name)
        frame.use_custom_color = True
        frame.color = (0.2, 0.3, 0.4) if item.layer_type != 'GROUP' else (0.4, 0.3, 0.2)
        return frame

    def sequenced_uv(self, uv, y, frame, item):
        """uv, made to depend on the layer composited before this one.

        Cycles before 5.1 compiles a shader in sweeps, emitting every node
        whose inputs are ready. Every layer's texture is ready at once, so all
        layers got sampled and part-encoded up front and their values held on
        the SVM stack together; past ~25 layers it overflowed and the whole
        material rendered black. Scaling the UV by max(alpha, 1), which is
        always 1, makes each layer wait for the one below it. Harmless in EEVEE.
        """
        if uv is None or self.sequence is None:
            return uv
        key = (uv.as_pointer(), self.sequence.as_pointer())
        if key not in self._sequenced:
            gate = self.math('MAXIMUM', self.sequence, 1.0, y - 450, frame, item, "Sequence")
            node = self.new('ShaderNodeVectorMath', self.x, y - 450, frame, item, "Sequence")
            node.operation = 'SCALE'
            self.links.new(uv, node.inputs[0])
            self.links.new(gate, node.inputs['Scale'])
            self._sequenced[key] = node.outputs['Vector']
        return self._sequenced[key]

    def texture(self, image, label, y, frame, item, uv, is_mask):
        uv = self.sequenced_uv(uv, y, frame, item)
        node = self.new('ShaderNodeTexImage', self.x, y, frame, item, label)
        node.image = image
        node.interpolation = get_interpolation_mode(self.props)
        if uv:
            self.links.new(uv, node.inputs['Vector'])
        if image:
            ui_ops._set_colorspace(image, 'Non-Color' if is_mask else 'sRGB')
        return node

    def item_uv(self, item, y, frame, uv):
        if not item.uv_override:
            return uv
        node = self.new('ShaderNodeUVMap', self.x, y - 200, frame, item, f"UV: {item.uv_override}")
        node.uv_map = item.uv_override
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

        if item.layer_type == 'ADJUSTMENT':
            rgb = self.new('ShaderNodeRGB', self.x, y, frame, item, "Adj Color")
            rgb.outputs[0].default_value = (*item.adj_vis_color, 1.0)
            val = self.new('ShaderNodeValue', self.x, y - 200, frame, item, "Adj Alpha")
            val.outputs[0].default_value = item.adj_vis_alpha
            self.x += self.COLUMN
            return self.encode(rgb.outputs[0], y, frame, item), val.outputs[0]

        # Unloaded or unreadable layer
        rgb = self.new('ShaderNodeRGB', self.x, y, frame, item, "Placeholder")
        rgb.outputs[0].default_value = (1.0, 1.0, 1.0, 1.0)
        val = self.new('ShaderNodeValue', self.x, y - 200, frame, item)
        val.outputs[0].default_value = 1.0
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
        return self.hue_saturation(item, settings, below, y, frame)

    def levels(self, item, settings, below, y, frame):
        # Always a node, even when it changes nothing: edits refill it in place (update_levels_preview)
        node = self.new('ShaderNodeRGBCurve', self.x, y, frame, item, "Levels")
        node.width = 240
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
        node.width = 240
        fill_rgb_curves(node, tables)
        self.links.new(below, node.inputs['Color'])
        self.x += self.COLUMN + 60
        return node.outputs['Color']

    def gradient_map(self, item, settings, below, y, frame):
        # Photoshop looks up 0.3 R + 0.59 G + 0.11 B of the sRGB values
        lum = self.new('ShaderNodeVectorMath', self.x, y, frame, item, "Luminance")
        lum.operation = 'DOT_PRODUCT'
        self.links.new(below, lum.inputs[0])
        lum.inputs[1].default_value = (0.3, 0.59, 0.11)
        self.x += self.COLUMN

        # The ramp holds linear colours so it displays right in the editor
        node = self.new('ShaderNodeValToRGB', self.x, y, frame, item, "Gradient Map")
        node.width = 240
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
            sep.mode = 'HSL'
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
        mix.data_type = 'RGBA'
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

        for index, item, clips in units:
            backdrop = self.unit(index, item, clips, backdrop, y, uv)
            if backdrop is not None:
                self.sequence = backdrop[1]
        return backdrop

    def unit(self, index, item, clips, backdrop, y, uv):
        """One layer (or group) plus the layers clipped onto it."""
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
        blended = self.group_node(blend_group(unit_blend_mode(item)), y, frame, item,
                                  "Blend", Backdrop=bg_color, Layer=color)
        blended["bpsd_blend"] = True
        if adjusts:
            # Recolours what is there, never adds coverage
            return self.mix_color(alpha, bg_color, blended.outputs['Color'], y, frame, item, "Adjust"), bg_alpha
        comp = self.group_node(composite_group(), y, frame, item, "Composite",
                               Backdrop=bg_color, **{"Backdrop Alpha": bg_alpha},
                               Layer=color, **{"Layer Alpha": alpha},
                               Blended=blended.outputs['Color'])
        return comp.outputs['Color'], comp.outputs['Alpha']

    def effect_layer(self, state, amount, part, y, frame, item):
        """Composite one effect part onto state (color, alpha): a layer of the part's colour, mode and opacity,
        with amount (a baked map) as coverage."""
        if part.get("opacity", 0.0) <= 0.0:
            return state
        color, alpha = state
        fx_color = (*part.get("color", (0.0, 0.0, 0.0)), 1.0)
        k = self.math('MULTIPLY', amount, part["opacity"], y, frame, item, "Effect Opacity")
        blended = self.group_node(blend_group(part.get("mode", 'NORMAL')), y, frame, item, "Effect Blend",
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
        fill.outputs[0].default_value = fill_opacity(item)
        if children is not None:
            inside = self.pass_through_content(item, children, under, shape, fill.outputs[0], y, frame, uv)
        else:
            blended = self.group_node(blend_group(unit_blend_mode(item)), y, frame, item,
                                      "Blend", Backdrop=under[0], Layer=color)
            blended["bpsd_blend"] = True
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


def build_psd_tree(ng, props, layout=None):
    """(Re)generate the composite inside ng. Loads nothing; images must be in place.

    layout: fx_preview.prepare()'s result when the caller already has it; otherwise effects are baked here.
    """
    if layout is None:
        layout = fx_preview.prepare(props)
    # Only the nodes: clearing the interface as well deletes the group's
    # sockets, and with them every link from the group node in the material
    # (Out Color -> Base Color etc.). Recreating same-named sockets does not
    # bring those links back.
    preview_on = 0.0
    for node in ng.nodes:
        if node.get("bpsd_output_toggle"):
            preview_on = node.inputs['Factor'].default_value
    ng.nodes.clear()
    _ensure_interface(ng)

    ng["bpsd_structure_signature"] = props.structure_signature
    ng["bpsd_graph_version"] = GRAPH_VERSION
    ng[fx_preview.ASSIGN_KEY] = layout.assign_json()

    nodes = ng.nodes
    links = ng.links

    input_node = nodes.new('NodeGroupInput')
    input_node.location = (-700, 0)

    b = _PSDBuilder(ng, props)
    b.fx = layout
    b.x = -400
    result = b.stack(-1, None, 0, input_node.outputs['UV'])

    if result is None:
        rgb = b.new('ShaderNodeRGB', b.x, 0)
        rgb.outputs[0].default_value = (0.0, 0.0, 0.0, 1.0)
        val = b.new('ShaderNodeValue', b.x, -200)
        val.outputs[0].default_value = 0.0
        b.x += b.COLUMN
        final_col, final_alp = rgb.outputs[0], val.outputs[0]
    else:
        final_col, final_alp = result
        final_col = b.decode(final_col, 0)
        # Cycles before 5.1 evaluates a Mix Shader's factor - the alpha here -
        # before its shaders, holding every layer's colour values until then;
        # on a big stack that overflowed the SVM stack. Tying the alpha to the
        # colour keeps evaluation one layer at a time. max(colour, 1) is 1.
        gate = b.math('MAXIMUM', final_col, 1.0, -200, None, None, "Sequence")
        final_alp = b.math('MULTIPLY', final_alp, gate, -200, None, None, "Alpha")

    end_x = b.x

    output_node = nodes.new('NodeGroupOutput')
    output_node.location = (end_x + 400, 0)

    psd_tex = None
    if props.active_psd_image != 'NONE':
        main_img = bpy.data.images.get(props.active_psd_image)
        if main_img:
            psd_tex = nodes.new('ShaderNodeTexImage')
            psd_tex.image = main_img
            psd_tex.label = "PSD Preview"
            psd_tex.interpolation = get_interpolation_mode(props)
            psd_tex.location = (end_x - 100, 300)
            psd_tex["bpsd_psd_preview"] = True

    output_mix = nodes.new('ShaderNodeMix')
    output_mix.data_type = 'RGBA'
    output_mix.blend_type = 'MIX'
    output_mix.label = "Output Toggle"
    output_mix.location = (end_x + 150, 100)
    output_mix["bpsd_output_toggle"] = True
    _sock(output_mix.inputs, 'Factor_Float').default_value = preview_on

    links.new(final_col, _sock(output_mix.inputs, 'A_Color'))
    if psd_tex:
        links.new(psd_tex.outputs['Color'], _sock(output_mix.inputs, 'B_Color'))
    else:
        _sock(output_mix.inputs, 'B_Color').default_value = (0.5, 0.5, 0.5, 1.0)

    mix_result = _sock(output_mix.outputs, 'Result_Color')

    # Stencil view: while the stencil mask is what's being painted (paint_mask_ops), its unselected (black) parts
    # are tinted red over the result, like Photoshop's Quick Mask. The image node also makes the stencil a paint
    # slot of the material, so Material mode can paint it.
    from . import paint_mask_ops
    import_stencil = paint_mask_ops.stencil_image()
    stencil_tex = nodes.new('ShaderNodeTexImage')
    stencil_tex.image = import_stencil
    stencil_tex.label = "Stencil"
    stencil_tex.interpolation = get_interpolation_mode(props)
    stencil_tex.location = (end_x + 150, 450)
    stencil_tex[paint_mask_ops.NODE_KEY] = True
    links.new(input_node.outputs['UV'], stencil_tex.inputs['Vector'])
    stencil_on = nodes.new('ShaderNodeValue')
    stencil_on.label = "Stencil View"
    stencil_on.location = (end_x + 150, 150)
    stencil_on.outputs[0].default_value = 1.0 if (props.stencil_is_target and import_stencil is not None) else 0.0
    stencil_on[paint_mask_ops.VIEW_KEY] = True
    unselected = nodes.new('ShaderNodeMath')
    unselected.operation = 'SUBTRACT'
    unselected.location = (end_x + 400, 500)
    unselected.inputs[0].default_value = 1.0
    links.new(stencil_tex.outputs['Color'], unselected.inputs[1])
    tint = nodes.new('ShaderNodeMath')
    tint.operation = 'MULTIPLY'
    tint.location = (end_x + 400, 350)
    links.new(unselected.outputs[0], tint.inputs[0])
    links.new(stencil_on.outputs[0], tint.inputs[1])
    half = nodes.new('ShaderNodeMath')
    half.operation = 'MULTIPLY'
    half.location = (end_x + 550, 350)
    links.new(tint.outputs[0], half.inputs[0])
    half.inputs[1].default_value = 0.5
    stencil_mix = nodes.new('ShaderNodeMix')
    stencil_mix.data_type = 'RGBA'
    stencil_mix.blend_type = 'MIX'
    stencil_mix.label = "Stencil Tint"
    stencil_mix.location = (end_x + 700, 100)
    links.new(half.outputs[0], _sock(stencil_mix.inputs, 'Factor_Float'))
    links.new(mix_result, _sock(stencil_mix.inputs, 'A_Color'))
    _sock(stencil_mix.inputs, 'B_Color').default_value = (1.0, 0.0, 0.0, 1.0)
    mix_result = _sock(stencil_mix.outputs, 'Result_Color')
    output_node.location = (end_x + 1000, 0)

    links.new(mix_result, output_node.inputs['Out Color'])
    links.new(final_alp, output_node.inputs['Out Alpha'])

    transparent = nodes.new('ShaderNodeBsdfTransparent')
    transparent.location = (end_x, -200)
    transparent.label = "Transparent"

    emission = nodes.new('ShaderNodeEmission')
    emission.location = (end_x, -350)
    emission.label = "Color Emission"
    links.new(mix_result, emission.inputs['Color'])

    mix_shader = nodes.new('ShaderNodeMixShader')
    mix_shader.location = (end_x + 200, -250)
    mix_shader.label = "Alpha Mix"
    links.new(final_alp, mix_shader.inputs['Fac'])
    links.new(transparent.outputs['BSDF'], mix_shader.inputs[1])
    links.new(emission.outputs['Emission'], mix_shader.inputs[2])
    links.new(mix_shader.outputs['Shader'], output_node.inputs['Out Shader'])

    fx_preview.drop_unused_pages(props, layout)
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

    def execute(self, context):
        props = context.scene.bpsd_props

        if not props.active_psd_path or len(props.layer_list) == 0:
            self.report({'ERROR'}, "No PSD loaded.")
            return {'CANCELLED'}

        bpy.ops.bpsd.load_all_layers('EXEC_DEFAULT')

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

                if target_image and node.image != target_image:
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
                    node.node_tree = tree

        fx_preview.refresh_effects(props, ng)
        return {'FINISHED'}
