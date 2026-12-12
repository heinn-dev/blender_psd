"""Bezier gradient editor for gradient map layers, in a window of its own.

Blender has no editor type for add-ons, so the editor borrows a temporary window (the one Preferences opens in),
turns its area into an Info editor (no tools, nothing to type into) with its header hidden and draws over it.
A modal operator attached to that window handles the input, so the main window carries on as usual.

Each dimension (L, C, h) is a curve with its own keys (gradient_curves). The colour panel works on a position along
the gradient: editing a colour there adds keys only to the curves it changes.

The curves are kept in the .blend, per PSD file and layer ID, in scene.bpsd_props.gradient_curves. Every finished
edit is fitted to Photoshop stops and set on the layer item, so the next Save writes it like any other change.
Saving also puts the curve in the layer's own XMP metadata (layer_xmp), and connecting reads it back from there,
so the curve stays with the PSD: another .blend, or a duplicate of the layer made in Photoshop, picks it up.
"""

import json
import math
import os
import re
import time
import traceback

import bpy
import blf
import gpu
import numpy as np
from gpu_extras.batch import batch_for_shader

from . import gradient_curves as gc
from . import node_ops
from . import ps_bridge

CLIPBOARD_PREFIX = "BPSD_GRADIENT_CURVE:"
_DEBUG_LOG = os.environ.get("BPSD_GRADIENT_EDITOR_LOG", "")
HISTORY_LIMIT = 200
CURVE_SAMPLES = 2048           # samples of the curves the colour field is drawn from
PREVIEW_INTERVAL = 0.12         # seconds between node preview updates while dragging
DIMS = gc.DIMENSIONS
DIM_COLORS = {"L": (1.0, 1.0, 1.0), "C": (1.0, 0.78, 0.3), "h": (0.45, 0.8, 1.0)}
COL_SELECT = (1.0, 0.62, 0.15, 1.0)
COL_HANDLE = (0.95, 0.33, 0.33, 1.0)
COL_WARN = (0.55, 0.38, 0.12, 1.0)

HINTS = {
    "dim_L": "Lightness curve  (L)",
    "dim_C": "Chroma curve  (C)",
    "dim_h": "Hue curve  (H)",
    "copy": "Copy the gradient  (Ctrl+C)",
    "paste": "Paste a gradient  (Ctrl+V)",
    "smooth_key": "Smooth the selected key  (Shift: in every curve)",
    "smooth_all": "Smooth every key of this curve  (Shift: every curve)",
    "reset": "Start again from the layer's colors",
    "save": "Save to the PSD",
    "auto": "Auto-save after every edit (saves everything unsaved)",
    "split": "Hard edge: split this position in every curve",
    "delete": "Delete this key from the curve shown  (Del)",
    "color_copy": "Copy the color as hex",
    "color_paste": "Paste #rrggbb or oklch(L C h)",
    "use_layer": "Replace the curves with the layer's colors",
    "keep_curve": "Write the curves over the layer's gradient",
    "point": "Drag  |  Double-click: split / join  |  Right-click: delete",
    "handle": "Drag  |  Alt: without its partner",
    "key": "Drag to move  |  Right-click: delete",
    "keybar_add": "Click to add a key to this curve",
    "curve": "Wheel: zoom  |  Middle-drag: pan  |  Home: fit  |  Ctrl+Z: undo",
    "plane": "Lightness and chroma",
    "hue": "Hue",
    "swatch": "Pick the side of the hard edge to edit",
}


# ---------------------------------------------------------------------------------------------- storage

class BPSD_GradientCurve(bpy.types.PropertyGroup):
    psd_path: bpy.props.StringProperty() # type: ignore
    layer_id: bpy.props.IntProperty() # type: ignore
    data: bpy.props.StringProperty() # type: ignore      # gradient_curves state, JSON
    fitted: bpy.props.StringProperty() # type: ignore    # the stops last set on the layer from it, JSON


def _path_key(path):
    return os.path.normcase(os.path.normpath(bpy.path.abspath(path))) if path else ""


def find_record(props, psd_path, layer_id, create=False):
    key = _path_key(psd_path)
    for record in props.gradient_curves:
        if record.layer_id == layer_id and _path_key(record.psd_path) == key:
            return record
    if not create:
        return None
    record = props.gradient_curves.add()
    record.psd_path = psd_path
    record.layer_id = layer_id
    return record


def store_psd_curves(props, psd_path, tree):
    """Take the curves kept in the PSD's layer XMP (psd_engine.read_file's tree) as the stored ones.

    The PSD wins over the .blend: connecting also replaces the layers' gradients with the file's, so the curve
    has to match those. Layers without a curve in their XMP keep whatever the .blend has (curves made before
    the XMP was written). Layers without an ID can't be told apart across connects and are skipped.
    """
    count = 0
    stack = list(tree)
    while stack:
        node = stack.pop()
        stack.extend(node.get("children") or ())
        curve = node.get("gradient_curve")
        if not curve or node.get("layer_id", 0) <= 0:
            continue
        try:
            gc.validate(json.loads(curve["curve"]))
            json.loads(curve.get("fitted") or "[]")
        except (ValueError, KeyError, TypeError) as e:
            print(f"BPSD: Ignoring the gradient curve in the XMP of '{node.get('name')}': {e}")
            continue
        record = find_record(props, psd_path, node["layer_id"], create=True)
        if record.data != curve["curve"]:
            record.data = curve["curve"]
        if record.fitted != (curve.get("fitted") or ""):
            record.fitted = curve.get("fitted") or ""
        count += 1
    return count


def find_layer(props, psd_path, layer_id):
    if not props.active_psd_path or _path_key(props.active_psd_path) != _path_key(psd_path):
        return None
    for item in props.layer_list:
        if item.layer_id == layer_id:
            return item
    return None


def stops_match(a, b):
    """Whether two stop lists are the same gradient, allowing for Photoshop's rounding."""
    if not a or not b or len(a) != len(b):
        return False
    a, b = np.array(a, dtype=np.float64), np.array(b, dtype=np.float64)
    return np.abs(a[:, 0] - b[:, 0]).max() < 1e-3 and np.abs(a[:, 2:5] - b[:, 2:5]).max() < 1.5 / 255


def has_curve(props, item):
    record = find_record(props, props.active_psd_path, item.layer_id)
    return record is not None and bool(record.data)


# ---------------------------------------------------------------------------------------------- drawing

_shaders = {}


def _shader(name):
    shader = _shaders.get(name)
    if shader is None:
        shader = _shaders[name] = gpu.shader.from_builtin(name)
    return shader


def _rect_tris(x0, y0, x1, y1):
    return [(x0, y0), (x1, y0), (x1, y1), (x0, y0), (x1, y1), (x0, y1)]


def draw_tris(points, color):
    if not points:
        return
    shader = _shader('UNIFORM_COLOR')
    batch = batch_for_shader(shader, 'TRIS', {"pos": points})
    shader.bind()
    shader.uniform_float("color", color)
    batch.draw(shader)


def draw_rect(rect, color):
    draw_tris(_rect_tris(*rect), color)


def draw_lines(points, color, width=1.0, kind='LINE_STRIP'):
    if len(points) < 2:
        return
    shader = _shader('POLYLINE_UNIFORM_COLOR')
    viewport = gpu.state.viewport_get()
    batch = batch_for_shader(shader, kind, {"pos": points})
    shader.bind()
    shader.uniform_float("viewportSize", (viewport[2], viewport[3]))
    shader.uniform_float("lineWidth", width)
    shader.uniform_float("color", color)
    batch.draw(shader)


def draw_outline(rect, color, width=1.0):
    x0, y0, x1, y1 = rect
    draw_lines([(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)], color, width)


def _rounded_polygon(rect, radius, corners=(True, True, True, True), segments=8):
    """Outline of a rounded rectangle, counter-clockwise. corners: bottom-left, bottom-right, top-right, top-left."""
    x0, y0, x1, y1 = rect
    r = max(0.0, min(radius, (x1 - x0) / 2, (y1 - y0) / 2))
    centres = ((x0 + r, y0 + r, 180), (x1 - r, y0 + r, 270), (x1 - r, y1 - r, 0), (x0 + r, y1 - r, 90))
    sharp = ((x0, y0), (x1, y0), (x1, y1), (x0, y1))
    pts = []
    for (cx, cy, start), round_it, corner in zip(centres, corners, sharp):
        if not round_it or r <= 0:
            pts.append(corner)
            continue
        for k in range(segments + 1):
            a = math.radians(start + 90 * k / segments)
            pts.append((cx + r * math.cos(a), cy + r * math.sin(a)))
    return pts


def draw_polygon(pts, color, edge=None):
    """A convex polygon. Triangles alone leave stair-stepped edges, so the edge is drawn over them as a smoothed
    line (in the fill colour unless edge says otherwise), half a pixel wide on either side."""
    cx = sum(p[0] for p in pts) / len(pts)
    cy = sum(p[1] for p in pts) / len(pts)
    tris = []
    for a, b in zip(pts, pts[1:] + pts[:1]):
        tris += [(cx, cy), a, b]
    draw_tris(tris, color)
    draw_lines(pts + pts[:1], edge or color, 1.0)


def draw_rounded(rect, radius, color, corners=(True, True, True, True), edge=None):
    draw_polygon(_rounded_polygon(rect, radius, corners), color, edge)


def draw_disc(x, y, radius, color):
    n = max(12, min(32, int(radius * 4)))
    draw_polygon([(x + radius * math.cos(2 * math.pi * i / n), y + radius * math.sin(2 * math.pi * i / n)) for i in range(n)],
                 color)


def draw_diamond(x, y, radius, color):
    draw_polygon([(x - radius, y), (x, y - radius), (x + radius, y), (x, y + radius)], color)


def draw_dashed_h(x0, x1, y, color, dash, gap, width=1.0):
    """A horizontal dashed line."""
    pts = []
    x = x0
    while x < x1:
        pts += [(x, y), (min(x + dash, x1), y)]
        x += dash + gap
    draw_lines(pts, color, width, kind='LINES')


# ---------------------------------------------------------------------------------------------- colour field shader

def _glsl_mat3(m):
    """A numpy 3x3 as a GLSL mat3 (which is built from columns), so that M * v in GLSL is m @ v."""
    return "mat3(" + ", ".join(f"{v:.10f}" for v in np.asarray(m).T.ravel()) + ")"


_FIELD_FRAG = """
vec3 srgb_encode(vec3 c)
{
  vec3 lo = 12.92 * c;
  vec3 hi = 1.055 * pow(max(c, vec3(0.0031308)), vec3(1.0 / 2.4)) - 0.055;
  return mix(hi, lo, vec3(lessThanEqual(c, vec3(0.0031308))));
}

void main()
{
  vec3 lch;
  if (mode == 0) {
    /* The curves' colours along x (a row of samples), with the shown dimension swept along y */
    float x = clamp(uv.x, 0.0, 1.0) * float(samples - 1);
    int i = min(int(floor(x)), samples - 2);
    lch = mix(texelFetch(curve, ivec2(i, 0), 0).rgb, texelFetch(curve, ivec2(i + 1, 0), 0).rgb, x - float(i));
    float v = mix(view.x, view.y, uv.y);
    if (dim == 0) { lch.x = v; } else if (dim == 1) { lch.y = v; } else { lch.z = v; }
  }
  else {
    /* Lightness up, chroma across, at one hue */
    lch = vec3(uv.y, uv.x * view.y, view.x);
  }
  float h = radians(lch.z);
  vec3 lms = LAB_INV * vec3(lch.x, lch.y * cos(h), lch.y * sin(h));
  vec3 lin = LMS_INV * (lms * lms * lms);
  /* How far outside sRGB (or L 0..1), turned into pixel coverage so the gamut's edge is antialiased */
  vec3 over = max(lin - 1.0, -lin);
  float e = max(max(over.r, over.g), max(over.b, max(-lch.x, lch.x - 1.0)));
  float inside = clamp(0.5 - e / max(fwidth(e), 1e-6), 0.0, 1.0);
  vec3 rgb = clamp(srgb_encode(clamp(lin, 0.0, 1.0)), 0.0, 1.0);
  FragColor = vec4(mix(rgb * 0.3 + 0.1, rgb, inside), 1.0);
}
"""

_field_shader_state = {"shader": None, "failed": False}


def field_shader():
    """The shader drawing the colour field and the lightness / chroma square, or None if it can't be built."""
    state = _field_shader_state
    if state["shader"] is None and not state["failed"]:
        try:
            info = gpu.types.GPUShaderCreateInfo()
            info.push_constant('MAT4', "ModelViewProjectionMatrix")
            info.push_constant('INT', "mode")
            info.push_constant('INT', "dim")
            info.push_constant('INT', "samples")
            info.push_constant('VEC2', "view")
            info.sampler(0, 'FLOAT_2D', "curve")
            iface = gpu.types.GPUStageInterfaceInfo("bpsd_gradient_field_iface")
            iface.smooth('VEC2', "uv")
            info.vertex_in(0, 'VEC2', "pos")
            info.vertex_in(1, 'VEC2', "texCoord")
            info.vertex_out(iface)
            info.fragment_out(0, 'VEC4', "FragColor")
            info.vertex_source("void main() { uv = texCoord; gl_Position = ModelViewProjectionMatrix * vec4(pos, 0.0, 1.0); }")
            info.fragment_source(f"const mat3 LAB_INV = {_glsl_mat3(gc._LAB_INV)};\n"
                                 f"const mat3 LMS_INV = {_glsl_mat3(gc._LMS_INV)};\n" + _FIELD_FRAG)
            state["shader"] = gpu.shader.create_from_info(info)
        except Exception:
            traceback.print_exc()
            state["failed"] = True
    return state["shader"]


def draw_field(texture, samples, rect, mode, dim=0, view=(0.0, 1.0)):
    shader = field_shader()
    x0, y0, x1, y1 = rect
    batch = batch_for_shader(shader, 'TRI_FAN', {"pos": [(x0, y0), (x1, y0), (x1, y1), (x0, y1)],
                                                 "texCoord": [(0, 0), (1, 0), (1, 1), (0, 1)]})
    shader.bind()
    shader.uniform_float("ModelViewProjectionMatrix", gpu.matrix.get_projection_matrix() @ gpu.matrix.get_model_view_matrix())
    shader.uniform_int("mode", mode)
    shader.uniform_int("dim", dim)
    shader.uniform_int("samples", samples)
    shader.uniform_float("view", view)
    shader.uniform_sampler("curve", texture)
    batch.draw(shader)


def make_curve_texture(lch):
    """A row texture of (n, 3) Oklch samples for the field shader."""
    n = len(lch)
    rgba = np.ones((1, n, 4), dtype=np.float32)
    rgba[0, :, :3] = lch
    return gpu.types.GPUTexture((n, 1), format='RGBA32F', data=gpu.types.Buffer('FLOAT', n * 4, rgba.ravel().tolist()))


def make_texture(rgb):
    """A texture from an (h, w, 3) array of display colours, row 0 at the bottom."""
    h, w = rgb.shape[:2]
    rgba = np.ones((h, w, 4), dtype=np.float32)
    rgba[..., :3] = rgb
    buffer = gpu.types.Buffer('FLOAT', h * w * 4, rgba.ravel().tolist())
    return gpu.types.GPUTexture((w, h), format='RGBA16F', data=buffer)


def draw_texture(texture, rect):
    x0, y0, x1, y1 = rect
    shader = _shader('IMAGE')
    batch = batch_for_shader(shader, 'TRI_FAN', {"pos": [(x0, y0), (x1, y0), (x1, y1), (x0, y1)],
                                                 "texCoord": [(0, 0), (1, 0), (1, 1), (0, 1)]})
    shader.bind()
    shader.uniform_sampler("image", texture)
    batch.draw(shader)


def draw_text(x, y, text, size, color, align='LEFT', shadow=False):
    blf.size(0, size)
    if align != 'LEFT':
        w = blf.dimensions(0, text)[0]
        x -= w if align == 'RIGHT' else w / 2
    if shadow:
        blf.enable(0, blf.SHADOW)
        blf.shadow(0, 3, 0.0, 0.0, 0.0, 1.0)
        blf.shadow_offset(0, 1, -1)
    blf.position(0, x, y, 0)
    blf.color(0, *color)
    blf.draw(0, text)
    if shadow:
        blf.disable(0, blf.SHADOW)
    # blf leaves blending off, which would make everything drawn after it opaque and its smoothed lines jagged
    gpu.state.blend_set('ALPHA')


def text_width(text, size):
    blf.size(0, size)
    return blf.dimensions(0, text)[0]


def fit_text(text, size, width):
    """text, shortened with an ellipsis to fit width."""
    if text_width(text, size) <= width:
        return text
    while text and text_width(text + "...", size) > width:
        text = text[:-1]
    return text + "..." if text else ""


def _inside(rect, x, y):
    return rect is not None and rect[0] <= x <= rect[2] and rect[1] <= y <= rect[3]


class Scissor:
    """Clip drawing to a rectangle of the region."""

    def __init__(self, rect):
        self.rect = rect

    def __enter__(self):
        vx, vy, _, _ = gpu.state.viewport_get()
        x0, y0, x1, y1 = self.rect
        self.previous = gpu.state.scissor_get()
        gpu.state.scissor_test_set(True)
        gpu.state.scissor_set(int(vx + x0), int(vy + y0), max(int(x1 - x0), 0), max(int(y1 - y0), 0))

    def __exit__(self, *args):
        gpu.state.scissor_set(*self.previous)


# ---------------------------------------------------------------------------------------------- icons

def _arc(cx, cy, r, a0, a1, n=12):
    return [(cx + r * math.cos(math.radians(a0 + (a1 - a0) * k / n)),
             cy + r * math.sin(math.radians(a0 + (a1 - a0) * k / n))) for k in range(n + 1)]


def _polar(cx, cy, r, angle):
    return (cx + r * math.cos(math.radians(angle)), cy + r * math.sin(math.radians(angle)))


def _arrowhead(x, y, angle, size):
    a = math.radians(angle)
    return [(x + size * math.cos(a), y + size * math.sin(a)),
            (x + size * 0.8 * math.cos(a + 2.4), y + size * 0.8 * math.sin(a + 2.4)),
            (x + size * 0.8 * math.cos(a - 2.4), y + size * 0.8 * math.sin(a - 2.4))]


def draw_icon(name, cx, cy, k, color, s):
    """Small line icons; k is half the icon's width."""
    w = 1.2 * s
    if name == "copy":
        draw_outline((cx - k, cy - k, cx + k * 0.35, cy + k * 0.35), color, w)
        draw_lines([(cx - k * 0.35, cy + k * 0.35), (cx - k * 0.35, cy + k), (cx + k, cy + k), (cx + k, cy - k * 0.35),
                    (cx + k * 0.35, cy - k * 0.35)], color, w)
    elif name == "paste":
        draw_outline((cx - k * 0.8, cy - k, cx + k * 0.8, cy + k * 0.75), color, w)
        draw_rect((cx - k * 0.4, cy + k * 0.55, cx + k * 0.4, cy + k), color)
        draw_lines([(cx - k * 0.4, cy), (cx + k * 0.4, cy)], color, w)
        draw_lines([(cx - k * 0.4, cy - k * 0.45), (cx + k * 0.4, cy - k * 0.45)], color, w)
    elif name == "smooth_key":
        draw_lines([(cx - k + 2 * k * t, cy - k * 0.7 * math.cos(t * math.pi)) for t in np.linspace(0, 1, 16)], color, w)
        draw_lines([(cx - k * 0.55, cy - k * 0.6), (cx + k * 0.55, cy + k * 0.6)], color, 0.9 * s)
        draw_disc(cx, cy, 1.9 * s, color)
    elif name == "smooth_all":
        draw_lines([(cx - k + 2 * k * t, cy + k * 0.6 * math.sin(t * 2 * math.pi)) for t in np.linspace(0, 1, 20)], color, w)
        for t in (0.0, 0.5, 1.0):
            draw_disc(cx - k + 2 * k * t, cy, 1.6 * s, color)
    elif name == "reset":
        draw_lines(_arc(cx, cy, k * 0.8, 70, 340), color, w)
        end = _polar(cx, cy, k * 0.8, 70)
        draw_tris(_arrowhead(end[0], end[1], 160, k * 0.55), color)
    elif name == "save":
        draw_lines([(cx, cy + k), (cx, cy - k * 0.3)], color, w)
        draw_tris(_arrowhead(cx, cy - k * 0.5, -90, k * 0.55), color)
        draw_lines([(cx - k, cy - k * 0.2), (cx - k, cy - k), (cx + k, cy - k), (cx + k, cy - k * 0.2)], color, w)
    elif name == "auto":
        draw_lines(_arc(cx, cy, k * 0.8, 25, 160), color, w)
        draw_lines(_arc(cx, cy, k * 0.8, 205, 340), color, w)
        a = _polar(cx, cy, k * 0.8, 25)
        b = _polar(cx, cy, k * 0.8, 205)
        draw_tris(_arrowhead(a[0], a[1], -65, k * 0.5), color)
        draw_tris(_arrowhead(b[0], b[1], 115, k * 0.5), color)
    elif name == "split":
        draw_lines([(cx, cy - k), (cx, cy + k)], color, w)
        draw_tris([(cx - k * 0.25, cy + k * 0.5), (cx - k * 0.25, cy - k * 0.5), (cx - k, cy)], color)
        draw_tris([(cx + k * 0.25, cy + k * 0.5), (cx + k * 0.25, cy - k * 0.5), (cx + k, cy)], color)
    elif name == "delete":
        draw_lines([(cx - k * 0.75, cy - k * 0.75), (cx + k * 0.75, cy + k * 0.75)], color, w * 1.2)
        draw_lines([(cx - k * 0.75, cy + k * 0.75), (cx + k * 0.75, cy - k * 0.75)], color, w * 1.2)


# ---------------------------------------------------------------------------------------------- colour helpers

def to_hex(rgb):
    return "#" + "".join(f"{int(round(min(max(c, 0.0), 1.0) * 255)):02x}" for c in rgb)


def parse_color(text):
    """Oklch from "#rrggbb", "rrggbb" or "oklch(L C h)" (L as 0..1 or a percentage). None if it isn't one."""
    text = text.strip()
    m = re.fullmatch(r"#?([0-9a-fA-F]{6})", text)
    if m:
        rgb = np.array([int(m.group(1)[i:i + 2], 16) / 255 for i in (0, 2, 4)])
        return tuple(gc.srgb_to_lch(rgb))
    m = re.fullmatch(r"oklch\(\s*([\d.]+)(%?)[\s,]+([\d.]+)[\s,]+(-?[\d.]+)(?:deg)?\s*(?:/[^)]*)?\)", text, re.IGNORECASE)
    if m:
        lightness = float(m.group(1)) / (100 if m.group(2) else 1)
        return (lightness, float(m.group(3)), float(m.group(4)))
    return None


def nearest_hue(h, reference):
    """h moved by whole turns to be closest to reference (hue curves aren't wrapped)."""
    return h + 360.0 * round((reference - h) / 360.0)


def preview_srgb(lch):
    """Display sRGB of Oklch colours; outside sRGB (or outside L 0..1) clipped and darkened."""
    lch = np.asarray(lch, dtype=np.float64)
    linear = gc.oklab_to_linear(gc.oklch_to_oklab(lch))
    inside = np.all((linear >= -1e-6) & (linear <= 1 + 1e-6), axis=-1) & (lch[..., 0] >= 0) & (lch[..., 0] <= 1)
    rgb = np.clip(gc.srgb_encode(np.clip(linear, 0.0, 1.0)), 0.0, 1.0)
    rgb[~inside] = rgb[~inside] * 0.3 + 0.1
    return rgb


def _downsample(rgb, ss):
    if ss == 1:
        return rgb
    h, w = rgb.shape[0] // ss, rgb.shape[1] // ss
    return rgb[:h * ss, :w * ss].reshape(h, ss, w, ss, 3).mean(axis=(1, 3))


class Theme:
    """Colours and roundness from the user's Blender theme, so the buttons look like Blender's."""

    def __init__(self, context):
        theme = context.preferences.themes[0]
        ui = theme.user_interface

        def rgba(c):
            c = tuple(c)
            return c if len(c) == 4 else (*c, 1.0)

        tool, radio = ui.wcol_tool, ui.wcol_radio
        self.button = rgba(tool.inner)
        self.button_hover = tuple(min(v + 0.06, 1.0) for v in self.button[:3]) + (self.button[3],)
        self.button_on = rgba(radio.inner_sel)
        self.outline = rgba(tool.outline)
        self.text = rgba(tool.text)
        self.text_on = rgba(radio.text_sel)
        self.text_dim = (*self.text[:3], 0.5)
        self.roundness = tool.roundness
        try:
            self.back = rgba(theme.info.space.back)
        except AttributeError:
            self.back = (0.16, 0.16, 0.16, 1.0)
        self.panel = tuple(max(v - 0.03, 0.0) for v in self.back[:3]) + (1.0,)


# ---------------------------------------------------------------------------------------------- editor

_editors = {}           # area pointer -> Editor
_draw_handle = None
_pending_saves = set()


class Button:
    __slots__ = ("id", "rect", "icon", "label", "on", "enabled", "corners")

    def __init__(self, id, rect, icon=None, label=None, on=False, enabled=True, corners=(True, True, True, True)):
        self.id, self.rect, self.icon, self.label = id, rect, icon, label
        self.on, self.enabled, self.corners = on, enabled, corners


class Editor:
    def __init__(self, window, area, psd_path, layer_id):
        self.window_ptr = window.as_pointer()
        self.area_ptr = area.as_pointer()
        self.psd_path = psd_path
        self.layer_id = layer_id
        self.layer_name = f"Layer {layer_id}"
        self.state = gc.default_state()
        self.saved_json = None
        self.version = 0
        self.dim = "L"
        self.sel = None                 # (position, side: 0 left / 1 right)
        self.history, self.future = [], []
        self.drag = None
        self.hover = None
        self.hover_x = 0
        self._last_press = (0.0, 0, 0)
        self._double_time = 0.0
        self._preview_time = 0.0
        self.sync_until = 0.0
        self.auto_save = False
        self.stale = False
        self.reversed = False
        self.views = dict(gc.VIEW_RANGES)
        self.message, self.message_time = "", 0.0
        self.textures = {}
        self._fit = (None, 0.0, None)
        self._fit_version = -1
        self._fit_time = 0.0
        self.scale = 1.0
        self.shift = False

    # ------------------------------------------------------------------ state

    def snapshot(self):
        return json.dumps(self.state, separators=(",", ":"))

    def changed(self):
        gc.clamp_handles(self.state)
        self.version += 1

    def set_message(self, text):
        self.message, self.message_time = text, time.time()

    def sel_key(self, dim=None):
        """Index of the key at the selected position in a dimension (the one shown by default), or None."""
        if self.sel is None:
            return None
        return gc.key_index(self.state, dim or self.dim, self.sel[0])

    def load(self, context):
        props = context.scene.bpsd_props
        item = find_layer(props, self.psd_path, self.layer_id)
        record = find_record(props, self.psd_path, self.layer_id)
        gradient = item.get_gradient() if item else None
        if item:
            self.layer_name = item.name
        self.reversed = bool(gradient and gradient.get("reversed"))
        state = None
        if record and record.data:
            try:
                state = gc.validate(json.loads(record.data))
            except (ValueError, KeyError, TypeError):
                state = None
        if state is not None:
            self.state = state
            self.saved_json = record.data
            if gradient and record.fitted:
                try:
                    self.stale = not stops_match(json.loads(record.fitted), gradient.get("stops"))
                except ValueError:
                    self.stale = True
        elif gradient and gradient.get("stops"):
            self.state = gc.from_stops(gradient["stops"])
            self.set_message("Started from the layer's colors. The first edit rewrites them as Perceptual.")
        self.changed()
        self.reset_view()

    def check_external(self, context):
        """Pick up the stored curve when something else changed it (Blender's undo, another editor)."""
        record = find_record(context.scene.bpsd_props, self.psd_path, self.layer_id)
        if record and record.data and record.data != self.saved_json and self.drag is None:
            try:
                self.state = gc.validate(json.loads(record.data))
            except (ValueError, KeyError, TypeError):
                return
            self.saved_json = record.data
            self.changed()

    def commit(self, context, before):
        """Finish an edit: undo step, store the curve, set the fitted stops on the layer."""
        if before == self.snapshot():
            return
        self.history.append(before)
        del self.history[:-HISTORY_LIMIT]
        self.future.clear()
        self.store_and_apply(context)

    def store_and_apply(self, context):
        props = context.scene.bpsd_props
        record = find_record(props, self.psd_path, self.layer_id, create=True)
        record.data = self.saved_json = self.snapshot()
        item = find_layer(props, self.psd_path, self.layer_id)
        if item is None:
            self.set_message("The layer isn't in the connected PSD: the curve is kept but not applied")
            return
        try:
            settings, _ = gc.to_gradient_settings(self.state, base=item.get_gradient())
        except ValueError as e:
            self.set_message(str(e))
            return
        item.set_gradient(settings)         # also updates the node preview
        record.fitted = json.dumps(settings["stops"], separators=(",", ":"))
        self.stale = False
        _tag_main_redraw(context)
        if self.auto_save:
            schedule_save(self)

    def live_preview(self, context):
        """Show the curve in the node preview while dragging, a few times a second."""
        now = time.time()
        if now - self._preview_time < PREVIEW_INTERVAL:
            return
        self._preview_time = now
        props = context.scene.bpsd_props
        item = find_layer(props, self.psd_path, self.layer_id)
        stops = self.fit()[0]
        if item is None or stops is None:
            return
        base = item.get_gradient() or {}
        settings = {"method": "perceptual", "reversed": bool(base.get("reversed")),
                    "dithered": bool(base.get("dithered")), "smoothness": 0.0, "stops": stops}
        if node_ops.update_gradient_map_preview(props, self.layer_id, settings):
            _tag_main_redraw(context)

    def undo(self, context, redo=False):
        source, target = (self.future, self.history) if redo else (self.history, self.future)
        if not source:
            self.set_message("Nothing to redo" if redo else "Nothing to undo")
            return
        target.append(self.snapshot())
        self.state = json.loads(source.pop())
        self.changed()
        self.store_and_apply(context)

    # ------------------------------------------------------------------ fitting / view

    def fit(self):
        """(stops, error, problem) for the current curves; refitted at most every 50 ms while dragging."""
        if self._fit_version != self.version and (self.drag is None or time.time() - self._fit_time > 0.05):
            try:
                stops, error = gc.fit_stops(self.state)
                self._fit = (stops, error, None)
            except ValueError as e:
                self._fit = (None, 0.0, str(e))
            self._fit_version = self.version
            self._fit_time = time.time()
        return self._fit

    def reset_view(self, dims=DIMS):
        for d in dims:
            samples = gc.evaluate_dim(self.state, d, np.linspace(0.0, 1.0, 257))
            values = [v for pair in self.state["dims"][d]["values"] for v in pair]
            cmin, cmax = min(samples.min(), min(values)), max(samples.max(), max(values))
            lo, hi = gc.VIEW_RANGES[d]
            if d == "h":
                lo, hi = cmin - 30.0, cmax + 30.0
                if hi - lo < 360.0:
                    mid = (lo + hi) / 2
                    lo, hi = mid - 180.0, mid + 180.0
            margin = (hi - lo) * 0.04
            self.views[d] = (lo - margin, hi + margin)
        self.textures.pop("field", None)

    # ------------------------------------------------------------------ layout

    def layout(self, width, height):
        s = self.scale
        pad, bar_h, panel_w = round(6 * s), round(20 * s), round(160 * s)
        strip_h, keybar_h, status_h = round(26 * s), round(18 * s), round(16 * s)
        L = {"s": s, "font": round(10 * s), "inset": round(7 * s)}
        top = height - pad
        L["bar"] = (pad, top - bar_h, width - pad, top)
        left_x1 = max(pad + 100, width - pad - panel_w - pad)
        L["status"] = (pad, 0, width - pad, status_h)
        L["keybar"] = (pad, status_h, left_x1, status_h + keybar_h)
        L["strip"] = (pad, L["keybar"][3] + round(2 * s), left_x1, L["keybar"][3] + round(2 * s) + strip_h)
        L["curve"] = (pad, L["strip"][3] + pad, left_x1, top - bar_h - pad)
        L["panel"] = (left_x1 + pad, status_h, width - pad, top - bar_h - pad)

        buttons = []
        y0, y1 = L["bar"][1], L["bar"][3]
        size = y1 - y0
        gap = round(2 * s)
        group = round(8 * s)
        x = L["bar"][0]
        dim_w = size + round(2 * s)
        for i, d in enumerate(DIMS):
            corners = (i == 0, i == 2, i == 2, i == 0)
            buttons.append(Button("dim_" + d, (x, y0, x + dim_w, y1), label=d, on=self.dim == d, corners=corners))
            x += dim_w + 1
        x += group
        for id in ("copy", "paste"):
            buttons.append(Button(id, (x, y0, x + size, y1), icon=id))
            x += size + gap
        x += group
        buttons.append(Button("smooth_key", (x, y0, x + size, y1), icon="smooth_key", enabled=self.sel_key() is not None))
        x += size + gap
        buttons.append(Button("smooth_all", (x, y0, x + size, y1), icon="smooth_all"))
        x += size + gap + group
        buttons.append(Button("reset", (x, y0, x + size, y1), icon="reset"))
        x += size
        L["bar_end"] = x
        rx = L["bar"][2]
        buttons.append(Button("save", (rx - size, y0, rx, y1), icon="save"))
        rx -= size + gap
        buttons.append(Button("auto", (rx - size, y0, rx, y1), icon="auto", on=self.auto_save))
        rx -= size + group
        L["info_x"] = rx

        if self.stale:
            cx0, cy0, cx1, cy1 = L["curve"]
            h = round(22 * s)
            L["banner"] = (cx0, cy1 - h, cx1, cy1)
            rx = cx1 - round(4 * s)
            for id, label in (("keep_curve", "Keep Curves"), ("use_layer", "Use Layer's Colors")):
                w = round(text_width(label, L["font"]) + 12 * s)
                buttons.append(Button(id, (rx - w, cy1 - h + round(3 * s), rx, cy1 - round(3 * s)), label=label))
                rx -= w + round(4 * s)
            L["banner_text_w"] = rx - cx0 - round(8 * s)

        # Colour panel, top down
        px0, py0, px1, py1 = L["panel"]
        y = py1 - round(13 * s)
        L["title_y"] = y + round(2 * s)
        y -= round(22 * s)
        sel = self.sel is not None
        inner = sel and 0.0 < self.sel[0] < 1.0
        L["swatch"] = (px0, y, px1 - size - gap, y + size)
        buttons.append(Button("split", (px1 - size, y, px1, y + size), icon="split",
                              on=inner and gc.split_at(self.state, self.sel[0]), enabled=inner))
        room = y - py0 - round(80 * s)
        plane = max(round(50 * s), min(px1 - px0, room))
        y -= round(6 * s) + plane
        L["plane"] = (px0, y, px0 + plane, y + plane)
        y -= round(5 * s) + round(12 * s)
        L["hue"] = (px0, y, px0 + plane, y + round(12 * s))
        y -= round(14 * s)
        L["readout_y"] = y + round(3 * s)
        y -= round(13 * s)
        L["readout2_y"] = y + round(3 * s)
        y -= round(6 * s) + size
        key = self.sel_key()
        deletable = key is not None and 0 < key < len(gc.keys_of(self.state, self.dim)) - 1
        x = px0
        for id, icon, enabled in (("color_copy", "copy", sel), ("color_paste", "paste", sel), ("delete", "delete", deletable)):
            buttons.append(Button(id, (x, y, x + size, y + size), icon=icon, enabled=enabled))
            x += size + gap
        L["buttons"] = buttons
        return L

    def x_range(self, L):
        x0, _, x1, _ = L["curve"]
        return x0 + L["inset"], x1 - L["inset"]

    def x_to_px(self, L, x):
        a, b = self.x_range(L)
        return a + x * (b - a)

    def px_to_x(self, L, px):
        a, b = self.x_range(L)
        return min(max((px - a) / (b - a), 0.0), 1.0)

    def y_to_px(self, L, dim, value):
        _, y0, _, y1 = L["curve"]
        lo, hi = self.views[dim]
        return y0 + (value - lo) / (hi - lo) * (y1 - y0)

    def px_to_y(self, L, dim, py):
        _, y0, _, y1 = L["curve"]
        lo, hi = self.views[dim]
        return lo + (py - y0) / (y1 - y0) * (hi - lo)

    def points(self, dim):
        """Curve points of a dimension: (key, side, x, value)."""
        d = self.state["dims"][dim]
        keys = d["keys"]
        n = len(keys)
        out = []
        for i, x in enumerate(keys):
            if d["split"][i]:
                if i > 0:
                    out.append((i, 0, x, d["values"][i][0]))
                if i < n - 1:
                    out.append((i, 1, x, d["values"][i][1]))
            else:
                out.append((i, 1 if i < n - 1 else 0, x, d["values"][i][0 if i == n - 1 else 1]))
        return out

    def handles(self, dim):
        """Handles to show: (segment, 0 out / 1 in, anchor xy, handle xy). All of them unless there are many."""
        n = len(gc.keys_of(self.state, dim))
        show_all = n <= 16
        sel = self.sel_key(dim)
        out = []
        for i in range(n - 1):
            p = gc.segment_points(self.state, dim, i)
            if show_all or sel == i:
                out.append((i, 0, p[0], p[1]))
            if show_all or sel == i + 1:
                out.append((i, 1, p[3], p[2]))
        return out

    def selected_color(self):
        if self.sel is None:
            return None
        return gc.color_at(self.state, *self.sel)

    # ------------------------------------------------------------------ drawing

    def texture(self, name, key, build, make=None):
        cached = self.textures.get(name)
        if cached and cached[0] == key:
            return cached[1]
        texture = (make or make_texture)(build())
        self.textures[name] = (key, texture)
        return texture

    def build_field(self, nx=192, ny=96, ss=1):
        """The colours the shown curve's dimension would give at each height, the others as the curves have them.

        nx x ny texels, each the average of ss x ss samples so the edge of the sRGB gamut isn't stair-stepped.
        """
        dim_index = DIMS.index(self.dim)
        lo, hi = self.views[self.dim]
        w, h = nx * ss, ny * ss
        lch = gc.evaluate(self.state, (np.arange(w) + 0.5) / w)
        grid = np.repeat(lch[None, :, :], h, axis=0)
        grid[:, :, dim_index] = (lo + (np.arange(h) + 0.5) / h * (hi - lo))[:, None]
        return _downsample(preview_srgb(grid), ss)

    def build_plane(self, hue, n=96, ss=2):
        c_max = gc.VIEW_RANGES["C"][1]
        m = n * ss
        ls = (np.arange(m) + 0.5) / m
        cs = (np.arange(m) + 0.5) / m * c_max
        grid = np.stack(np.broadcast_arrays(ls[:, None], cs[None, :], np.full((m, m), hue)), axis=-1)
        return _downsample(preview_srgb(grid), ss)

    def build_hue(self, lightness, chroma, n=360):
        lch = np.stack([np.full(n, lightness), np.full(n, chroma), (np.arange(n) + 0.5) / n * 360], axis=-1)
        return gc.lch_to_srgb(lch)[0][None, :, :]

    def draw(self, context, region):
        self.scale = context.preferences.system.ui_scale or 1.0
        theme = Theme(context)
        L = self.layout(region.width, region.height)
        s, font = L["s"], L["font"]
        gpu.state.blend_set('ALPHA')
        draw_rect((0, 0, region.width, region.height), theme.back)

        stops, error, problem = self.fit()
        if problem:
            info, color = problem, COL_SELECT
        elif stops is not None:
            info, color = f"{len(stops)} stops", theme.text_dim
        else:
            info, color = "", theme.text_dim
        room = L["info_x"] - L["bar_end"] - 8 * s
        info = fit_text(info, font, room)
        text_y = L["bar"][1] + (L["bar"][3] - L["bar"][1]) / 2 - font * 0.35
        draw_text(L["info_x"], text_y, info, font, color, 'RIGHT')
        room -= text_width(info, font) + 12 * s
        draw_text(L["bar_end"] + 10 * s, text_y, fit_text(self.layer_name, font, room), font, theme.text)

        self.draw_curve(L, theme)
        self.draw_strip(L, stops)
        self.draw_keybar(L)
        self.draw_panel(L, theme)

        if self.stale:
            draw_rect(L["banner"], COL_WARN)
            text = fit_text("The layer's gradient changed since these curves were applied", font, L["banner_text_w"])
            draw_text(L["banner"][0] + 6 * s, L["banner"][1] + 7 * s, text, font, theme.text)
        for b in L["buttons"]:
            self.draw_button(b, theme, font, s)

        # Status line: messages, otherwise what the hovered thing does
        status = L["status"]
        y = status[1] + 4 * s
        width = status[2] - status[0]
        sync = context.scene.bpsd_props.ps_sync_status
        if time.time() < self.sync_until and sync:
            draw_text(status[0], y, fit_text(sync, font, width), font, COL_SELECT)
        elif self.message and time.time() - self.message_time < 6:
            draw_text(status[0], y, fit_text(self.message, font, width), font, COL_SELECT)
        else:
            hint = self.hint()
            if hint:
                draw_text(status[0], y, fit_text(hint, font, width), font, theme.text_dim)
        gpu.state.blend_set('NONE')

    def hint(self):
        hover = self.hover
        if hover is None:
            return "Reversed in Photoshop" if self.reversed else ""
        if hover[0] == "button":
            return HINTS.get(hover[1], "")
        return HINTS.get(hover[0], "")

    def draw_button(self, b, theme, font, s):
        hot = self.hover == ("button", b.id) and b.enabled
        color = theme.button_on if b.on else (theme.button_hover if hot else theme.button)
        draw_rounded(b.rect, theme.roundness * 20 * s, color, b.corners, edge=theme.outline)
        x0, y0, x1, y1 = b.rect
        fg = theme.text_on if b.on else theme.text
        if not b.enabled:
            fg = (*fg[:3], 0.3)
        if b.icon:
            draw_icon(b.icon, (x0 + x1) / 2, (y0 + y1) / 2, (y1 - y0) * 0.28, fg, s)
        elif b.label:
            draw_text((x0 + x1) / 2, (y0 + y1) / 2 - font * 0.35, b.label, font, fg, 'CENTER')

    def draw_curve(self, L, theme):
        s = L["s"]
        rect = L["curve"]
        draw_rect(rect, theme.panel)
        a, b = self.x_range(L)
        dim = self.dim
        with Scissor(rect):
            if field_shader() is not None:
                curve = self.texture("curve", self.version,
                                     lambda: gc.evaluate(self.state, np.linspace(0.0, 1.0, CURVE_SAMPLES)), make_curve_texture)
                draw_field(curve, CURVE_SAMPLES, (a, rect[1], b, rect[3]), 0, DIMS.index(dim), self.views[dim])
            else:
                # Without the shader: a texture, coarse while dragging so it keeps up
                gw, gh = max(int(b - a), 8), max(int(rect[3] - rect[1]), 8)
                step = 4 if self.drag is not None else 2
                nx, ny = max(gw // step, 8), max(gh // step, 8)
                field = self.texture("field", (self.version, dim, self.views[dim], nx, ny),
                                     lambda: self.build_field(nx, ny, 1 if self.drag is not None else 2))
                draw_texture(field, (a, rect[1], b, rect[3]))
            self.draw_range(L, rect, a, b)
            for x in gc.keys_of(self.state, dim):
                px = self.x_to_px(L, x)
                draw_lines([(px, rect[1]), (px, rect[3])], (0, 0, 0, 0.3), 1.0)

            # The other curves, faint, each in its own range
            for d in DIMS:
                if d == dim:
                    continue
                for i in range(len(gc.keys_of(self.state, d)) - 1):
                    pts = gc.segment_polyline(self.state, d, i, np.linspace(0, 1, 48))
                    draw_lines([(self.x_to_px(L, x), self.y_to_px(L, d, y)) for x, y in pts], (0.6, 0.6, 0.6, 0.12), 1.0 * s)

            handles = [(seg, which, (self.x_to_px(L, anchor[0]), self.y_to_px(L, dim, anchor[1])),
                        (self.x_to_px(L, handle[0]), self.y_to_px(L, dim, handle[1])))
                       for seg, which, anchor, handle in self.handles(dim)]
            for seg, which, (ax, ay), (hx, hy) in handles:
                draw_lines([(ax, ay), (hx, hy)], (*COL_HANDLE[:3], 0.75), 1.0 * s)
            for i in range(len(gc.keys_of(self.state, dim)) - 1):
                pts = [(self.x_to_px(L, x), self.y_to_px(L, dim, y))
                       for x, y in gc.segment_polyline(self.state, dim, i, np.linspace(0, 1, 96))]
                draw_lines(pts, (0, 0, 0, 0.5), 2.6 * s)
                draw_lines(pts, (*DIM_COLORS[dim], 1.0), 1.3 * s)

            for seg, which, _, (hx, hy) in handles:
                hot = self.hover == ("handle", seg, which) or (self.drag and self.drag.get("handle") == (seg, which))
                draw_diamond(hx, hy, 4.5 * s, (0, 0, 0, 0.8))
                draw_diamond(hx, hy, 3.3 * s, COL_SELECT if hot else COL_HANDLE)

            sel = self.sel_key(dim)
            split = self.state["dims"][dim]["split"]
            for key, side, x, value in self.points(dim):
                px, py = self.x_to_px(L, x), self.y_to_px(L, dim, value)
                selected = sel == key and (self.sel[1] == side or not split[key])
                hot = self.hover == ("point", key, side)
                draw_disc(px, py, 5.0 * s, (0, 0, 0, 0.85))
                draw_disc(px, py, 3.8 * s, COL_SELECT if selected else ((1, 1, 1, 1) if hot else (0.85, 0.85, 0.85, 1)))
                if split[key]:
                    draw_disc(px + (-2.2 if side == 0 else 2.2) * s, py, 1.3 * s, (0, 0, 0, 1))

        lo, hi = self.views[dim]
        fmt = (lambda v: f"{v:.0f}°") if dim == "h" else (lambda v: f"{v:.2f}")
        draw_text(rect[0] + 3 * s, rect[3] - 11 * s, fmt(hi), round(9 * s), theme.text, shadow=True)
        draw_text(rect[0] + 3 * s, rect[1] + 3 * s, fmt(lo), round(9 * s), theme.text, shadow=True)

    def draw_range(self, L, rect, a, b):
        """Darken what lies outside the shown dimension's range and mark its ends; for hue, mark every full turn."""
        s = L["s"]
        x0, y0, x1, y1 = rect
        dim = self.dim
        limits = gc.VALUE_LIMITS[dim]
        line = (1.0, 1.0, 1.0, 0.35)
        if limits is not None:
            lo, hi = self.y_to_px(L, dim, limits[0]), self.y_to_px(L, dim, limits[1])
            if lo > y0:
                draw_rect((x0, y0, x1, lo), (0, 0, 0, 0.5))
                draw_dashed_h(x0, x1, lo, line, 5 * s, 4 * s)
            if hi < y1:
                draw_rect((x0, hi, x1, y1), (0, 0, 0, 0.5))
                draw_dashed_h(x0, x1, hi, line, 5 * s, 4 * s)
        else:
            vlo, vhi = self.views[dim]
            for turn in range(math.ceil(vlo / 360.0), math.floor(vhi / 360.0) + 1):
                y = self.y_to_px(L, dim, turn * 360.0)
                draw_dashed_h(x0, x1, y, line, 5 * s, 4 * s)
                draw_text(x1 - 3 * s, y + 3 * s, f"{turn * 360:.0f}\u00b0", round(9 * s), (1, 1, 1, 0.6), 'RIGHT',
                          shadow=True)

    def draw_strip(self, L, stops):
        """The curves' colours on top, what Photoshop will draw from the fitted stops below."""
        s = L["s"]
        x0, y0, x1, y1 = L["strip"]
        a, b = self.x_range(L)
        mid = (y0 + y1) / 2
        xs = (np.arange(1024) + 0.5) / 1024
        target = self.texture("strip", self.version, lambda: gc.lch_to_srgb(gc.evaluate(self.state, xs))[0][None, :, :])
        draw_texture(target, (a, mid, b, y1))
        if stops is not None:
            result = self.texture("result", (self._fit_version, len(stops)), lambda: gc.render_stops(stops, xs)[None, :, :])
            draw_texture(result, (a, y0, b, mid))
            ticks = []
            for st in stops:
                px = self.x_to_px(L, st[0])
                ticks += [(px, y0), (px, y0 + 3 * s)]
            draw_lines(ticks, (1, 1, 1, 0.7), 1.0, kind='LINES')

    def draw_keybar(self, L):
        """The shown curve's keys, each with the colour on its two sides."""
        s = L["s"]
        _, y0, _, y1 = L["keybar"]
        r = 5.0 * s
        keys = gc.keys_of(self.state, self.dim)
        n = len(keys)
        sel = self.sel_key()
        for i, x in enumerate(keys):
            px = self.x_to_px(L, x)
            draw_rounded((px - r - 1.2 * s, y0 + 2 * s, px + r + 1.2 * s, y1 - 2 * s), 2 * s,
                         COL_SELECT if sel == i else (0, 0, 0, 1))
            left = gc.lch_to_srgb(np.array([gc.color_at(self.state, x, 0 if i > 0 else 1)]))[0][0]
            right = gc.lch_to_srgb(np.array([gc.color_at(self.state, x, 1 if i < n - 1 else 0)]))[0][0]
            draw_rect((px - r, y0 + 3.2 * s, px, y1 - 3.2 * s), (*left, 1))
            draw_rect((px, y0 + 3.2 * s, px + r, y1 - 3.2 * s), (*right, 1))
        if self.hover == ("keybar_add",):
            draw_text(self.hover_x, y0 + 4 * s, "+", round(12 * s), (0.4, 1.0, 0.4, 1), 'CENTER')

    def draw_panel(self, L, theme):
        s, font = L["s"], L["font"]
        px0, py0, px1, py1 = L["panel"]
        width = px1 - px0
        color = self.selected_color()
        if color is None:
            draw_text(px0, L["title_y"], fit_text("Select a key", font, width), font, theme.text_dim)
            return
        x, side = self.sel
        split = 0.0 < x < 1.0 and gc.split_at(self.state, x)
        title = f"At {x:.3f}" + ((" left" if side == 0 else " right") if split else "")
        draw_text(px0, L["title_y"], fit_text(title, font, width), font, theme.text)

        sx0, sy0, sx1, sy1 = L["swatch"]
        rgb, inside = gc.lch_to_srgb(np.array([color]))
        radius = theme.roundness * 20 * s
        if split:
            other = gc.lch_to_srgb(np.array([gc.color_at(self.state, x, 1 - side)]))[0][0]
            mid = (sx0 + sx1) / 2
            left_rect, right_rect = (sx0, sy0, mid - 1 * s, sy1), (mid + 1 * s, sy0, sx1, sy1)
            draw_rounded(left_rect, radius, (*(rgb[0] if side == 0 else other), 1), (True, False, False, True))
            draw_rounded(right_rect, radius, (*(rgb[0] if side == 1 else other), 1), (False, True, True, False))
            draw_outline(left_rect if side == 0 else right_rect, COL_SELECT, 1.5 * s)
        else:
            draw_rounded(L["swatch"], radius, (*rgb[0], 1))

        hue = color[2] % 360.0
        if field_shader() is not None:
            curve = self.texture("curve", self.version,
                                 lambda: gc.evaluate(self.state, np.linspace(0.0, 1.0, CURVE_SAMPLES)), make_curve_texture)
            draw_field(curve, CURVE_SAMPLES, L["plane"], 1, view=(hue, gc.VIEW_RANGES["C"][1]))
        else:
            n = max(int(L["plane"][2] - L["plane"][0]) // 2, 16)
            plane = self.texture("plane", (round(hue, 2), n), lambda: self.build_plane(hue, n))
            draw_texture(plane, L["plane"])
        x0, y0, x1, y1 = L["plane"]
        c_max = gc.VIEW_RANGES["C"][1]
        mx = x0 + min(max(color[1] / c_max, 0), 1) * (x1 - x0)
        my = y0 + min(max(color[0], 0), 1) * (y1 - y0)
        draw_disc(mx, my, 4.8 * s, (0, 0, 0, 1))
        draw_disc(mx, my, 3.6 * s, (1, 1, 1, 1))
        draw_disc(mx, my, 2.4 * s, (*rgb[0], 1))
        draw_text(x0 + 3 * s, y1 - 10 * s, "L", round(9 * s), theme.text, shadow=True)
        draw_text(x1 - 3 * s, y0 + 3 * s, "C", round(9 * s), theme.text, 'RIGHT', shadow=True)

        hue_tex = self.texture("hue", (round(color[0], 3), round(color[1], 4)), lambda: self.build_hue(color[0], color[1]))
        draw_texture(hue_tex, L["hue"])
        x0, y0, x1, y1 = L["hue"]
        hx = x0 + hue / 360.0 * (x1 - x0)
        draw_rect((hx - 1.5 * s, y0 - 1.5 * s, hx + 1.5 * s, y1 + 1.5 * s), (0, 0, 0, 1))
        draw_rect((hx - 0.7 * s, y0 - 0.7 * s, hx + 0.7 * s, y1 + 0.7 * s), (1, 1, 1, 1))

        draw_text(px0, L["readout_y"], fit_text(f"L {color[0]:.3f}  C {color[1]:.3f}  h {color[2] % 360:.0f}°", font, width),
                  font, theme.text)
        draw_text(px0, L["readout2_y"], fit_text(to_hex(rgb[0]) + ("" if inside[0] else "  out of sRGB"), font, width),
                  font, theme.text_dim if inside[0] else COL_SELECT)

    # ------------------------------------------------------------------ input

    def hit(self, L, mx, my):
        for b in L["buttons"]:
            if _inside(b.rect, mx, my):
                return ("button", b.id) if b.enabled else ("disabled",)
        if self.sel is not None:
            if _inside(L["plane"], mx, my):
                return ("plane",)
            if _inside(L["hue"], mx, my):
                return ("hue",)
            if _inside(L["swatch"], mx, my):
                return ("swatch",)
        s = L["s"]
        if _inside(L["curve"], mx, my):
            dim = self.dim
            best, best_d = None, 8.0 * s
            for seg, which, anchor, handle in self.handles(dim):
                d = math.hypot(self.x_to_px(L, handle[0]) - mx, self.y_to_px(L, dim, handle[1]) - my)
                if d < best_d:
                    best, best_d = ("handle", seg, which), d
            if best is None:
                for key, side, x, value in self.points(dim):
                    d = math.hypot(self.x_to_px(L, x) - mx, self.y_to_px(L, dim, value) - my)
                    if d < best_d:
                        best, best_d = ("point", key, side), d
            return best or ("curve",)
        if _inside(L["keybar"], mx, my) or _inside(L["strip"], mx, my):
            keys = gc.keys_of(self.state, self.dim)
            best, best_d = None, 7.0 * s
            for i, x in enumerate(keys):
                d = abs(self.x_to_px(L, x) - mx)
                if d < best_d:
                    best, best_d = i, d
            if best is not None:
                n = len(keys)
                if best == 0:
                    side = 1
                elif best == n - 1:
                    side = 0
                else:
                    side = 0 if (gc.split_at(self.state, keys[best]) and mx < self.x_to_px(L, keys[best])) else 1
                return ("key", best, side)
            if _inside(L["keybar"], mx, my):
                return ("keybar_add",)
        return None

    def handle(self, context, event):
        window = context.window
        area = next((a for a in window.screen.areas if a.as_pointer() == self.area_ptr), None) if window else None
        region = next((r for r in area.regions if r.type == 'WINDOW'), None) if area else None
        if region is None:
            return {'PASS_THROUGH'}
        if _DEBUG_LOG and event.type not in {'MOUSEMOVE', 'INBETWEEN_MOUSEMOVE', 'TIMER', 'TIMER_REPORT', 'NONE'}:
            with open(_DEBUG_LOG, "a", encoding="utf-8") as f:
                f.write(f"{time.time():.3f} {event.type} {event.value} ({event.mouse_x},{event.mouse_y}) "
                        f"drag={self.drag and self.drag['kind']}\n")
        self.scale = context.preferences.system.ui_scale or 1.0
        self.shift = event.shift
        mx, my = event.mouse_x - region.x, event.mouse_y - region.y
        inside = 0 <= mx < region.width and 0 <= my < region.height
        L = self.layout(region.width, region.height)
        t, v = event.type, event.value

        if self.drag is not None:
            if t == 'MOUSEMOVE':
                self.drag_to(L, mx, my, event)
                if self.drag["kind"] != "pan":
                    self.live_preview(context)
            elif (t == 'LEFTMOUSE' and v == 'RELEASE' and self.drag["kind"] != "pan") or \
                    (t == 'MIDDLEMOUSE' and v == 'RELEASE' and self.drag["kind"] == "pan"):
                drag, self.drag = self.drag, None
                if drag["kind"] != "pan":
                    self.commit(context, drag["before"])
                self.changed()
            elif t in {'ESC', 'RIGHTMOUSE'} and v == 'PRESS':
                drag, self.drag = self.drag, None
                if drag["kind"] == "pan":
                    self.views[self.dim] = drag["view"]
                else:
                    self.state = json.loads(drag["before"])
                    self.sel = drag.get("sel", self.sel)
                    self.store_preview(context)
                self.changed()
            area.tag_redraw()
            return {'RUNNING_MODAL'}

        self.check_external(context)
        if not inside:
            if self.hover is not None:
                self.hover = None
                area.tag_redraw()
            return {'PASS_THROUGH'}

        if t == 'MOUSEMOVE':
            hover = self.hit(L, mx, my)
            self.hover_x = mx
            if hover != self.hover or hover == ("keybar_add",):
                self.hover = hover
                area.tag_redraw()
            return {'RUNNING_MODAL'}

        if t == 'LEFTMOUSE' and v in {'PRESS', 'DOUBLE_CLICK'}:
            now = time.time()
            if v == 'DOUBLE_CLICK' and now - self._double_time < 0.1:
                return {'RUNNING_MODAL'}           # the same second click, already handled as a PRESS
            last_t, last_x, last_y = self._last_press
            double = v == 'DOUBLE_CLICK' or (now - last_t < 0.4 and abs(mx - last_x) < 6 and abs(my - last_y) < 6)
            if double:
                self._double_time, self._last_press = now, (0.0, 0, 0)
            else:
                self._last_press = (now, mx, my)
            self.press(context, L, mx, my, event, double=double)
        elif t == 'RIGHTMOUSE' and v == 'PRESS':
            target = self.hit(L, mx, my)
            if target and target[0] in {"key", "point"}:
                self.delete_key(context, target[1])
        elif t == 'MIDDLEMOUSE' and v == 'PRESS' and _inside(L["curve"], mx, my):
            self.drag = {"kind": "pan", "y": my, "view": self.views[self.dim]}
        elif t in {'WHEELUPMOUSE', 'WHEELDOWNMOUSE'} and _inside(L["curve"], mx, my):
            factor = 0.85 if t == 'WHEELUPMOUSE' else 1 / 0.85
            center = self.px_to_y(L, self.dim, my)
            lo, hi = self.views[self.dim]
            self.views[self.dim] = (center - (center - lo) * factor, center + (hi - center) * factor)
        elif v == 'PRESS':
            if not self.key_press(context, event):
                return {'PASS_THROUGH'}
        elif t not in {'LEFTMOUSE', 'RIGHTMOUSE', 'MIDDLEMOUSE'}:
            return {'PASS_THROUGH'}
        self.hover = self.hit(L, mx, my)
        area.tag_redraw()
        return {'RUNNING_MODAL'}

    def store_preview(self, context):
        """Put the node preview back to the layer's gradient (after a cancelled drag)."""
        props = context.scene.bpsd_props
        item = find_layer(props, self.psd_path, self.layer_id)
        if item is not None and node_ops.update_gradient_map_preview(props, self.layer_id, item.get_gradient()):
            _tag_main_redraw(context)

    def key_press(self, context, event):
        t, ctrl = event.type, event.ctrl or event.oskey
        if ctrl and t == 'Z':
            self.undo(context, redo=event.shift)
        elif ctrl and t == 'Y':
            self.undo(context, redo=True)
        elif ctrl and t == 'C':
            self.button(context, "copy")
        elif ctrl and t == 'V':
            self.button(context, "paste")
        elif t in {'DEL', 'X'} and self.sel_key() is not None:
            self.delete_key(context, self.sel_key())
        elif t == 'HOME':
            self.reset_view((self.dim,))
        elif t in {'L', 'C', 'H'} and not ctrl:
            self.dim = {"L": "L", "C": "C", "H": "h"}[t]
        elif t == 'ESC':
            self.sel = None
        else:
            return False
        return True

    def press(self, context, L, mx, my, event, double):
        target = self.hit(L, mx, my)
        if _DEBUG_LOG:
            with open(_DEBUG_LOG, "a", encoding="utf-8") as f:
                f.write(f"   press ({mx},{my}) double={double} target={target}\n")
        if target is None:
            return
        kind = target[0]
        dim = self.dim
        if kind == "button":
            self.button(context, target[1])
        elif kind in ("plane", "hue"):
            self.start_drag(kind)
            self.drag_to(L, mx, my, event)
        elif kind == "swatch":
            x = self.sel[0]
            if 0.0 < x < 1.0 and gc.split_at(self.state, x):
                x0, _, x1, _ = L["swatch"]
                self.sel = (x, 0 if mx < (x0 + x1) / 2 else 1)
        elif kind == "point":
            _, key, side = target
            self.sel = (gc.keys_of(self.state, dim)[key], side)
            if double:
                self.toggle_split(context, (dim,))
                return
            value = self.state["dims"][dim]["values"][key][side]
            self.start_drag("point", key=key, side=side, value=value, y=my)
        elif kind == "handle":
            _, seg, which = target
            self.start_handle_drag(L, seg, which, event)
        elif kind == "key":
            _, key, side = target
            keys = gc.keys_of(self.state, dim)
            self.sel = (keys[key], side)
            if 0 < key < len(keys) - 1:
                self.start_drag("key", key=key, offset=keys[key] - self.px_to_x(L, mx))
        elif kind == "keybar_add":
            before = self.snapshot()
            key = gc.insert_key(self.state, dim, self.px_to_x(L, mx))
            if key is None:
                return
            if gc.min_stop_count(self.state) > gc.MAX_STOPS:
                self.state = json.loads(before)
                self.set_message(f"Photoshop allows {gc.MAX_STOPS} stops, there's no room for another key")
                return
            self.changed()
            previous_sel = self.sel
            self.sel = (gc.keys_of(self.state, dim)[key], 1)
            self.start_drag("key", key=key, offset=0.0)
            self.drag["before"] = before
            self.drag["sel"] = previous_sel

    def start_drag(self, kind, **data):
        self.drag = {"kind": kind, "before": self.snapshot(), "sel": self.sel, **data}

    def start_handle_drag(self, L, seg, which, event):
        dim = self.dim
        n = len(gc.keys_of(self.state, dim))
        d = self.state["dims"][dim]
        # The handle on the other side of the same point, if the point isn't split
        partner = None
        if which == 0 and seg > 0 and not d["split"][seg]:
            partner = (seg - 1, 1)
        elif which == 1 and seg + 1 < n - 1 and not d["split"][seg + 1]:
            partner = (seg + 1, 0)
        aligned = False
        partner_len = 0.0
        if partner is not None and not event.alt:
            v1 = self.handle_vector(L, seg, which)
            v2 = self.handle_vector(L, *partner)
            l1, l2 = math.hypot(*v1), math.hypot(*v2)
            if l1 > 0.5 and l2 > 0.5:
                cross = (v1[0] * v2[1] - v1[1] * v2[0]) / (l1 * l2)
                dot = (v1[0] * v2[0] + v1[1] * v2[1]) / (l1 * l2)
                aligned = dot < 0 and abs(cross) < 0.06
            partner_len = l2
        self.start_drag("handle", handle=(seg, which), partner=partner if aligned else None, partner_len=partner_len)

    def handle_vector(self, L, seg, which):
        """Handle minus anchor, in pixels."""
        p = gc.segment_points(self.state, self.dim, seg)
        anchor, handle = (p[0], p[1]) if which == 0 else (p[3], p[2])
        return (self.x_to_px(L, handle[0]) - self.x_to_px(L, anchor[0]),
                self.y_to_px(L, self.dim, handle[1]) - self.y_to_px(L, self.dim, anchor[1]))

    def set_handle_px(self, L, seg, which, vx, vy):
        """Set a handle from its offset to its anchor in pixels, kept inside the graph (and its segment)."""
        dim = self.dim
        keys = gc.keys_of(self.state, dim)
        p = gc.segment_points(self.state, dim, seg)
        anchor = p[0] if which == 0 else p[3]
        _, y0, _, y1 = L["curve"]
        hy = min(max(self.y_to_px(L, dim, anchor[1]) + vy, y0), y1)
        dy = self.px_to_y(L, dim, hy) - anchor[1]
        w_px = self.x_to_px(L, keys[seg + 1]) - self.x_to_px(L, keys[seg])
        h = self.state["dims"][dim]["handles"][seg]
        if which == 0:
            h[0:2] = [min(max(vx / w_px, 0.0), 1.0), dy]
        else:
            h[2:4] = [min(max(-vx / w_px, 0.0), 1.0), dy]

    def drag_to(self, L, mx, my, event):
        drag = self.drag
        kind = drag["kind"]
        state = self.state
        dim = self.dim
        if kind == "point":
            _, y0, _, y1 = L["curve"]
            lo, hi = self.views[dim]
            value = drag["value"] + (my - drag["y"]) / (y1 - y0) * (hi - lo)
            gc.set_value(state, dim, drag["key"], drag["side"], min(max(value, lo), hi))
        elif kind == "handle":
            seg, which = drag["handle"]
            p = gc.segment_points(state, dim, seg)
            anchor = p[0] if which == 0 else p[3]
            vx, vy = mx - self.x_to_px(L, anchor[0]), my - self.y_to_px(L, dim, anchor[1])
            self.set_handle_px(L, seg, which, vx, vy)
            if drag["partner"] is not None and not event.alt:
                length = math.hypot(vx, vy)
                if length > 0.5:
                    k = drag["partner_len"] / length
                    self.set_handle_px(L, *drag["partner"], -vx * k, -vy * k)
        elif kind == "key":
            x = gc.move_key(state, dim, drag["key"], self.px_to_x(L, mx) + drag["offset"])
            self.sel = (x, self.sel[1] if self.sel else 1)
        elif kind == "plane" and self.sel is not None:
            x0, y0, x1, y1 = L["plane"]
            lightness = min(max((my - y0) / (y1 - y0), 0.0), 1.0)
            chroma = min(max((mx - x0) / (x1 - x0), 0.0), 1.0) * gc.VIEW_RANGES["C"][1]
            self.set_values({"L": lightness, "C": chroma})
        elif kind == "hue" and self.sel is not None:
            x0, _, x1, _ = L["hue"]
            hue = min(max((mx - x0) / (x1 - x0), 0.0), 1.0) * 360.0
            current = gc.value_at(state, "h", self.sel[0], self.sel[1])
            self.set_values({"h": nearest_hue(hue, current)})
        elif kind == "pan":
            _, y0, _, y1 = L["curve"]
            lo, hi = drag["view"]
            shift = (my - drag["y"]) / (y1 - y0) * (hi - lo)
            self.views[dim] = (lo - shift, hi - shift)
            return
        self.changed()

    def set_values(self, values):
        """Set dimensions at the selected position, adding a key to each one changed if it has none there."""
        x, side = self.sel
        for dim, value in values.items():
            if abs(gc.value_at(self.state, dim, x, side) - value) < 1e-9:
                continue
            i = gc.ensure_key(self.state, dim, x)
            gc.set_value(self.state, dim, i, side, value)

    # ------------------------------------------------------------------ actions

    def edit(self, context, fn):
        before = self.snapshot()
        result = fn()
        self.changed()
        self.commit(context, before)
        return result

    def delete_key(self, context, key):
        keys = gc.keys_of(self.state, self.dim)
        if not 0 < key < len(keys) - 1:
            self.set_message("The first and last keys can't be deleted")
            return
        self.edit(context, lambda: gc.delete_key(self.state, self.dim, key))
        self.sel = None

    def toggle_split(self, context, dims):
        """Split or join the selected position in the given dimensions (adding keys where needed)."""
        x = self.sel[0]
        if not 0.0 < x < 1.0:
            self.set_message("The ends can't be split")
            return
        present = [d for d in dims if gc.key_index(self.state, d, x) is not None]
        split = not any(self.state["dims"][d]["split"][gc.key_index(self.state, d, x)] for d in present)
        if split and not gc.split_at(self.state, x) and gc.min_stop_count(self.state) + 1 > gc.MAX_STOPS:
            self.set_message(f"Photoshop allows {gc.MAX_STOPS} stops, there's no room for another hard edge")
            return

        def apply():
            for d in dims:
                i = gc.ensure_key(self.state, d, x) if split else gc.key_index(self.state, d, x)
                if i is not None:
                    gc.set_split(self.state, d, i, split)
        self.edit(context, apply)

    def set_color(self, context, lch):
        x, side = self.sel
        current = gc.value_at(self.state, "h", x, side)
        hue = current if lch[1] < 1e-4 else nearest_hue(lch[2], current)
        self.edit(context, lambda: self.set_values({"L": lch[0], "C": lch[1], "h": hue}))

    def button(self, context, id):
        wm = context.window_manager
        if id.startswith("dim_"):
            self.dim = id[4:]
        elif id == "copy":
            wm.clipboard = CLIPBOARD_PREFIX + self.snapshot()
            self.set_message("Gradient copied")
        elif id == "paste":
            text = wm.clipboard or ""
            if not text.startswith(CLIPBOARD_PREFIX):
                self.set_message("The clipboard doesn't hold a gradient")
                return
            try:
                state = gc.validate(json.loads(text[len(CLIPBOARD_PREFIX):]))
            except (ValueError, KeyError, TypeError):
                self.set_message("The clipboard's gradient couldn't be read")
                return
            self.edit(context, lambda: self.state.update(state))
            self.sel = None
            self.reset_view()
        elif id == "smooth_key" and self.sel is not None:
            dims = DIMS if self.shift else (self.dim,)

            def apply():
                for d in dims:
                    i = gc.key_index(self.state, d, self.sel[0])
                    if i is not None:
                        gc.smooth_key(self.state, d, i)
            self.edit(context, apply)
        elif id == "smooth_all":
            dims = DIMS if self.shift else (self.dim,)
            self.edit(context, lambda: [gc.smooth_key(self.state, d, i) for d in dims
                                        for i in range(len(gc.keys_of(self.state, d)))])
        elif id in {"reset", "use_layer"}:
            item = find_layer(context.scene.bpsd_props, self.psd_path, self.layer_id)
            gradient = item.get_gradient() if item else None
            if not gradient or not gradient.get("stops"):
                self.set_message("The layer has no color stops to start from")
                return
            state = gc.from_stops(gradient["stops"])
            self.edit(context, lambda: self.state.update(state))
            self.sel = None
            self.stale = False
            self.reset_view()
        elif id == "keep_curve":
            self.stale = False
            self.store_and_apply(context)
        elif id == "split" and self.sel is not None:
            self.toggle_split(context, DIMS)
        elif id == "delete" and self.sel_key() is not None:
            self.delete_key(context, self.sel_key())
        elif id == "color_copy" and self.sel is not None:
            rgb = gc.lch_to_srgb(np.array([self.selected_color()]))[0][0]
            wm.clipboard = to_hex(rgb)
            self.set_message(f"Copied {to_hex(rgb)}")
        elif id == "color_paste" and self.sel is not None:
            lch = parse_color(wm.clipboard or "")
            if lch is None:
                self.set_message("Paste takes #rrggbb or oklch(L C h)")
                return
            self.set_color(context, lch)
        elif id == "auto":
            self.auto_save = not self.auto_save
            self.set_message("Auto-save on" if self.auto_save else "Auto-save off")
        elif id == "save":
            save_now(self, context)


def _tag_main_redraw(context):
    for window in context.window_manager.windows:
        for area in window.screen.areas:
            if area.type in {'VIEW_3D', 'NODE_EDITOR', 'IMAGE_EDITOR'}:
                area.tag_redraw()


def _find_window(editor):
    wm = bpy.context.window_manager
    for window in wm.windows:
        if window.as_pointer() == editor.window_ptr:
            for area in window.screen.areas:
                if area.as_pointer() == editor.area_ptr:
                    return window, area
    return None, None


def save_now(editor, context):
    if ps_bridge.job_in_flight():
        editor.set_message("Still syncing the last save, try again in a moment")
        return False
    props = context.scene.bpsd_props
    if not props.active_psd_path or _path_key(props.active_psd_path) != _path_key(editor.psd_path):
        editor.set_message("Connect this layer's PSD to save")
        return False
    try:
        bpy.ops.bpsd.save_all_layers()
    except RuntimeError as e:
        editor.set_message(f"Save failed: {e}")
        return False
    # The sync to Photoshop finishes later: show its status for a while, redrawing as it changes
    editor.set_message("Saved")
    editor.sync_until = time.time() + 10
    ptr = editor.area_ptr

    def redraw():
        ed = _editors.get(ptr)
        if ed is None or time.time() > ed.sync_until:
            return None
        _, area = _find_window(ed)
        if area:
            area.tag_redraw()
        return 0.25

    bpy.app.timers.register(redraw, first_interval=0.25)
    return True


def schedule_save(editor):
    ptr = editor.area_ptr
    if ptr in _pending_saves:
        return
    _pending_saves.add(ptr)

    def run():
        ed = _editors.get(ptr)
        if ed is None:
            _pending_saves.discard(ptr)
            return None
        if ps_bridge.job_in_flight() or ed.drag is not None:
            return 0.3
        _pending_saves.discard(ptr)
        window, area = _find_window(ed)
        if window is None:
            return None
        with bpy.context.temp_override(window=window, area=area, screen=window.screen):
            save_now(ed, bpy.context)
        area.tag_redraw()
        return None

    bpy.app.timers.register(run, first_interval=0.3)


def _draw_callback():
    context = bpy.context
    area = context.area
    if area is None:
        return
    editor = _editors.get(area.as_pointer())
    if editor is None:
        return
    try:
        editor.draw(context, context.region)
    except Exception:
        traceback.print_exc()


def _add_editor(editor):
    global _draw_handle
    _editors[editor.area_ptr] = editor
    if _draw_handle is None:
        _draw_handle = bpy.types.SpaceInfo.draw_handler_add(_draw_callback, (), 'WINDOW', 'POST_PIXEL')


def _remove_editor(editor):
    global _draw_handle
    if _editors.get(editor.area_ptr) is editor:
        del _editors[editor.area_ptr]
    if not _editors and _draw_handle is not None:
        bpy.types.SpaceInfo.draw_handler_remove(_draw_handle, 'WINDOW')
        _draw_handle = None


def shutdown():
    """Drop every editor and the draw handler (on unregister)."""
    for editor in list(_editors.values()):
        _remove_editor(editor)


# ---------------------------------------------------------------------------------------------- operators

class BPSD_OT_gradient_editor(bpy.types.Operator):
    """Runs the gradient editor in the window it was started in"""
    bl_idname = "bpsd.gradient_editor"
    bl_label = "Gradient Editor"
    bl_options = {'INTERNAL'}

    psd_path: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'}) # type: ignore
    layer_id: bpy.props.IntProperty(options={'HIDDEN', 'SKIP_SAVE'}) # type: ignore

    def invoke(self, context, event):
        if context.window is None or context.area is None:
            return {'CANCELLED'}
        self.editor = Editor(context.window, context.area, self.psd_path, self.layer_id)
        self.editor.load(context)
        _add_editor(self.editor)
        context.window_manager.modal_handler_add(self)
        context.area.tag_redraw()
        return {'RUNNING_MODAL'}

    def modal(self, context, event):
        editor = self.editor
        if _editors.get(editor.area_ptr) is not editor:
            return {'CANCELLED'}
        try:
            return editor.handle(context, event)
        except Exception:
            traceback.print_exc()
            editor.drag = None
            editor.set_message("Something went wrong, see the system console")
            return {'RUNNING_MODAL'}

    def cancel(self, context):
        _remove_editor(self.editor)


class BPSD_OT_open_gradient_editor(bpy.types.Operator):
    """Edit the gradient map as bezier curves in Oklch, in a separate window"""
    bl_idname = "bpsd.open_gradient_editor"
    bl_label = "Edit Gradient"

    layer_id: bpy.props.IntProperty(options={'HIDDEN', 'SKIP_SAVE'}) # type: ignore

    @classmethod
    def poll(cls, context):
        return bool(context.scene.bpsd_props.active_psd_path)

    def execute(self, context):
        props = context.scene.bpsd_props
        layer_id = self.layer_id
        if not layer_id and 0 <= props.active_layer_index < len(props.layer_list):
            layer_id = props.layer_list[props.active_layer_index].layer_id
        item = find_layer(props, props.active_psd_path, layer_id)
        if item is None or item.adjustment_type != 'gradient_map':
            self.report({'WARNING'}, "Select a gradient map layer")
            return {'CANCELLED'}
        if item.get_gradient() is None:
            self.report({'WARNING'}, "This gradient can only be edited in Photoshop")
            return {'CANCELLED'}
        for editor in _editors.values():
            if editor.layer_id == layer_id and _path_key(editor.psd_path) == _path_key(props.active_psd_path):
                self.report({'INFO'}, f"The gradient editor for '{item.name}' is already open")
                return {'CANCELLED'}

        wm = context.window_manager
        before = {w.as_pointer() for w in wm.windows}
        bpy.ops.screen.userpref_show('INVOKE_DEFAULT')
        new = [w for w in wm.windows if w.as_pointer() not in before]
        if not new:
            self.report({'WARNING'}, "Close Blender's Preferences window first: the gradient editor opens in its place")
            return {'CANCELLED'}
        window = new[0]
        area = max(window.screen.areas, key=lambda a: a.width * a.height)
        area.type = 'INFO'
        space = area.spaces.active
        for attr in ("show_region_header", "show_region_toolbar", "show_region_ui", "show_region_tool_header",
                     "show_region_hud"):
            if hasattr(space, attr):
                setattr(space, attr, False)
        region = next((r for r in area.regions if r.type == 'WINDOW'), None)
        with context.temp_override(window=window, screen=window.screen, area=area, region=region):
            bpy.ops.bpsd.gradient_editor('INVOKE_DEFAULT', psd_path=props.active_psd_path, layer_id=layer_id)
        return {'FINISHED'}
