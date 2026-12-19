"""The adjustment and fill layers added in round 9 - Invert, Threshold, Brightness/Contrast, Exposure, Color Balance,
Black & White, Solid Color and Gradient Fill: their settings, what they compute (measured in Photoshop 2023) and
their tagged blocks. No bpy here: node_ops, gpu_comp and the tests use it alike.

Settings (an item's adjustment_data, JSON):
    invert                {}
    threshold             {"level": 1..255}
    brightness_contrast   {"brightness": -150..150, "contrast": -50..100, "legacy": bool, "mean": int, "lab": bool}
    exposure              {"exposure": -20..20, "offset": -0.5..0.5, "gamma": 0.01..9.99}
    color_balance         {"shadows": [r, g, b], "midtones": [...], "highlights": [...], "preserve_luminosity": bool}
                          each -100..100 (Cyan-Red, Magenta-Green, Yellow-Blue)
    black_and_white       {"weights": [reds, yellows, greens, cyans, blues, magentas] (-200..300 %), "tint": bool,
                          "tint_color": [r, g, b] 0..1 sRGB}
    solid_color           {"color": [r, g, b] 0..1 sRGB}
    gradient_fill         {"type": one of FILL_TYPES, "angle": degrees, "scale": %, "offset": [x %, y %],
                          "reversed": bool, "align": bool, "dithered": bool, "method": psd_engine.GRADIENT_METHODS,
                          "smoothness": 0..1, "stops": [[location, midpoint, r, g, b]] (as gradient maps),
                          "opacity_stops": [[location, midpoint, opacity]], "name": str}

What Photoshop computes, in sRGB-encoded 0..1 values per pixel:
    Invert       1 - c
    Threshold    white where round(255 (0.3 r + 0.59 g + 0.11 b)) >= level, else black
    Brightness/Contrast (modern)  one curve for all channels: brightness's then contrast's, both tabulated from
                 Photoshop (every 5 steps, every 8 levels: within 1 level). Not image dependent.
    Brightness/Contrast (legacy)  brightness adds b/255, contrast scales around 127.5 by 1/(1 - c/100) (c > 0)
                 or 1 + c/100; brightness first for c > 0, contrast first otherwise
    Exposure     in gamma 2.2: ((c^2.2 2^exposure + offset)^(1/gamma))^(1/2.2)
    Color Balance  a Levels record per channel (color_balance_levels): the shadows' negative side moves the black
                 point, the highlights' positive side the white point, and gamma = 2^((s + 2 m + h) / 200); with
                 Preserve Luminosity the shadows are shifted by their largest, the highlights by their smallest and
                 the midtones by their middle value, and only the midtones set the gamma
    Black & White  min + (mid - min) * weight of the secondary hue + (max - mid) * weight of the primary; the tint
                 is Photoshop's Color blend of the tint colour onto that grey
    Gradient Fill  see fill_t (geometry) and opacity_at (transparency)
"""
import base64
import math
import struct

import numpy as np

try:
    from . import descriptor as D
except ImportError:             # tests import it as a plain module
    import descriptor as D

FILL_KINDS = ('solid_color', 'gradient_fill')
NEW_ADJUSTMENTS = ('invert', 'threshold', 'brightness_contrast', 'exposure', 'color_balance', 'black_and_white')
# photoshopapi's adjustment_type -> the tagged block holding its settings
BLOCK_KEYS = {'invert': 'nvrt', 'threshold': 'thrs', 'brightness_contrast': 'brit', 'exposure': 'expA',
              'color_balance': 'blnc', 'black_and_white': 'blwh', 'solid_color': 'SoCo', 'gradient_fill': 'GdFl'}
FILL_TYPES = ('linear', 'radial', 'angle', 'reflected', 'diamond')
_TYPE_IDS = {'linear': 'Lnr ', 'radial': 'Rdl ', 'angle': 'Angl', 'reflected': 'Rflc', 'diamond': 'Dmnd'}
LUMA_PS = (0.3, 0.59, 0.11)

DEFAULTS = {
    'invert': {},
    'threshold': {"level": 128},
    'brightness_contrast': {"brightness": 0, "contrast": 0, "legacy": False, "mean": 127, "lab": False},
    'exposure': {"exposure": 0.0, "offset": 0.0, "gamma": 1.0},
    'color_balance': {"shadows": [0, 0, 0], "midtones": [0, 0, 0], "highlights": [0, 0, 0],
                      "preserve_luminosity": True},
    'black_and_white': {"weights": [40, 60, 40, 60, 20, 80], "tint": False,
                        "tint_color": [225 / 255, 211 / 255, 179 / 255]},
    'solid_color': {"color": [0.0, 0.0, 0.0]},
    'gradient_fill': {"type": 'linear', "angle": 90.0, "scale": 100.0, "offset": [0.0, 0.0], "reversed": False,
                      "align": True, "dithered": False, "method": 'perceptual', "smoothness": 1.0,
                      "stops": [[0.0, 0.5, 0.0, 0.0, 0.0], [1.0, 0.5, 1.0, 1.0, 1.0]],
                      "opacity_stops": [[0.0, 0.5, 1.0], [1.0, 0.5, 1.0]], "name": "Custom"},
}


def defaults(kind):
    import copy
    return copy.deepcopy(DEFAULTS[kind])


# --- Brightness / Contrast ------------------------------------------------------------------------------------------

# Photoshop's modern curves, one row per brightness -150..150 and contrast -50..100 in steps of 5, sampled at
# input levels 0, 8, ..., 248, 250, 252, 253, 254, 255 (r9/ps/bcsep.jsx): negative brightness rises steeply at the top
_BC_XS = np.array(list(range(0, 256, 8)) + [250, 252, 253, 254, 255], np.float64) / 255.0
_BC_BLOB = (
    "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"
    "//8ADx4tPEtaaXiHlaGtuMHK0dje4+js8PP19/n6/P39/v//////ABAfLz5OXW18i5qntL7I0dje5Ont8PP19/n6/Pz9/v7//////wAQIDBAUGBw"
    "gJCfrbnEzdbd4+js8PP19/n6+/z9/v7///////8AESEyQlNjdISVpLK+yNLa4Obr7/L19/j6+/z9/f7+////////ABEiM0RVZneImai2wszV3ePp"
    "7fHz9vj5+/z8/f7+/v///////wASIzVGWGp7jZ6tusbQ2eDm6+/y9ff5+vv8/f3+/v7///////8AEiQ2SVttf5Gisb7K09vi6O3w8/b4+fv8/P3+"
    "/v7/////////ABMlOEtecIOVprXCzdbe5eru8vT3+fr7/P39/v7+/////////wATJzpNYXSHmqu5xtDZ4efs8PP19/n6+/z9/f7+/v////////8A"
    "FCg8UGR4i56vvcnU3OPp7fH09vj6+/z9/f7+/v7/////////ABUpPlJnfJCis8HN1t7l6u/y9ff5+vv8/f3+/v7//////////wALFR8pMjtETFRb"
    "YmlvdXuAhYuQl52lrLS8xc7X4ev1+Pv8/v8ACxUfKDE6Q0tTWmFob3V6gIWLkZifpq21vcbP2OLr9vj7/P7/AAoUHicwOUJKUllgZ250eoCGjJKZ"
    "oKeutr7H0Nni7Pb5+/z+/wAKFB0mLzhASFBYX2ZtdHqAhoyTmqGosLjAyNHa4+z2+fv8/v8AChMcJS43P0dPV15lbHN6gIaNk5qiqbG5wcnS2+Tt"
    "9vn7/f7/AAkTHCUtNj5GTlZdZWxzeYCGjZSbo6qyusLK09zk7ff5+/3+/wAJEhskLDU9RU1VXGRrcnmAh46VnKSrs7vDy9Tc5e73+fz9/v8ACRIa"
    "IyszPERMU1tjanJ5gIeOlp2lrbS8xM3V3ebu9/n8/f7/AAkRGSIqMjpCSlJaYmlxeYCHj5aepq62vsbO1t7n7/f6/P3+/wAIERkhKTE5QUlRWWFp"
    "cXiAiI+Xn6evt7/Hz9ff5+/4+vz9/v8ACBAYICgwOEBIUFhgaHB4gIiQmKCosLjAyNDY4Ojw+Pr8/f7/AAgPFx8nLzc/R09XX2dveICIkZmhqbG5"
    "wcnR2eHp8fj6/P3+/wAHDxceJi42PkZOVl5nb3eAiZGaoqqyusLK0tri6fH5+vz9/v8ABw4WHSUtNDxETVVdZm53gImSmqOrs7zEzNPb4+ry+fv8"
    "/f7/AAcOFRwkKzM7Q0tUXGVud4CJkpukrLW9xc3V3OTr8vn7/P3+/wAHDRQbIyoyOkJKU1tkbXeAipOcpa22vsbO1t3k7PP5+/39/v8ABg0UGyIp"
    "MTlBSVJbZG12gIqTnaaut7/Hz9fe5ezz+vv9/f7/AAYMExohKDA4QEhRWmNsdoCKlJ2mr7jAyNDY3+bt9Pr7/f7+/wAGDBIZICcuNj5HUFlibHaA"
    "ipSep7C5wsrS2eDn7vT6+/3+/v8ABQsRGB8mLTU9Rk9YYWt2gIuVn6ixusPL09rh6O71+vz9/v7/AAULERceJSw0PEVOV2FrdYCLlaCps7vEzNTb"
    "4unv9fv8/f7+/wAFChAWHSMrMztETVZganWAi5agqrS9xc3V3OPq8Pb7/P3+/v8ABQoPFRsiKjE6QkxVX2p1gIyXoau1vsbP1t7k6/H2+/z9/v7/"
    "AAQJDhQaISgwOUFLVF9pdYCMl6Kstr/I0Nff5ezx9/v8/f7+/wAECQ4TGSAnLzdASVNeaXSAjJijrbfAydHZ4Obs8vf8/f7+//8ABAgNEhgfJi42"
    "P0hSXWh0gI2Yo664wcrS2uHn7fP4/P3+/v//AAMHDBEXHiUtNT5HUlxodICNmaSvucLL09vi6O7z+Pz9/v7//wADBwsRFh0kKzQ9RlFcZ3OAjZml"
    "sLrDzNXc4+nv9Pn8/f7+//8AAwYLEBUcIyozPEVQW2dzgI2aprG7xc7W3eTr8PX5/f3+/v//AAMGCg8UGiEpMTpET1pmc4COmqaxvMbP19/l7PH2"
    "+v39/v7//wACBQkOExkgKDA5Q05ZZnOAjpunsr3H0Njg5+3y9vr9/v7+//8="
)
_bc = np.frombuffer(base64.b64decode(_BC_BLOB), np.uint8).astype(np.float64) / 255.0
_B_ROWS = _bc[:61 * 37].reshape(61, 37)
_C_ROWS = _bc[61 * 37:].reshape(31, 37)


def _row(rows, first, value):
    f = min(max((value - first) / 5.0, 0.0), rows.shape[0] - 1.0)
    i = min(int(f), rows.shape[0] - 2)
    return rows[i] * (1.0 - (f - i)) + rows[i + 1] * (f - i)


def brightness_contrast_curve(s):
    """f(x) for x in 0..1 (a float or an array), the same for every channel."""
    b = float(s.get("brightness", 0))
    c = float(s.get("contrast", 0))
    if s.get("legacy"):
        def bright(x):
            return np.clip(x + b / 255.0, 0.0, 1.0)

        slope = 1.0 / max(1.0 - c / 100.0, 1.0 / 255.0) if c > 0 else 1.0 + c / 100.0

        def contrast(x):
            return np.clip((x - 0.5) * slope + 0.5, 0.0, 1.0)

        if c > 0:
            return lambda x: contrast(bright(np.asarray(x, np.float64)))
        return lambda x: bright(contrast(np.asarray(x, np.float64)))
    rb = _row(_B_ROWS, -150, min(max(b, -150), 150))
    rc = _row(_C_ROWS, -50, min(max(c, -50), 100))
    return lambda x: np.interp(np.interp(np.asarray(x, np.float64), _BC_XS, rb), _BC_XS, rc)


# --- Exposure ---------------------------------------------------------------------------------------------------------

def exposure_curve(s):
    e, off = float(s.get("exposure", 0.0)), float(s.get("offset", 0.0))
    g = max(float(s.get("gamma", 1.0)), 0.01)
    k = 2.0 ** e

    def f(x):
        x = np.clip(np.asarray(x, np.float64), 0.0, 1.0)
        v = np.maximum(x ** 2.2 * k + off, 0.0) ** (1.0 / g)
        return np.clip(v, 0.0, 1.0) ** (1.0 / 2.2)
    return f


# --- Color Balance ------------------------------------------------------------------------------------------------

def color_balance_levels(s):
    """The Levels settings ({"master", "channels"}) a Color Balance amounts to, one record per channel."""
    sh = [int(v) for v in s.get("shadows", (0, 0, 0))]
    md = [float(v) for v in s.get("midtones", (0, 0, 0))]
    hi = [int(v) for v in s.get("highlights", (0, 0, 0))]
    preserve = bool(s.get("preserve_luminosity", True))
    if preserve:
        top = max(sh)
        sh = [v - top for v in sh]
        low = min(hi)
        hi = [v - low for v in hi]
        middle = (max(md) + min(md)) / 2.0
        md = [v - middle for v in md]
    records = []
    for ch in range(3):
        black = max(0, -sh[ch])
        white = 255 - max(0, hi[ch])
        if white - black < 2:
            white = black + 2
        total = 2.0 * md[ch] if preserve else sh[ch] + 2.0 * md[ch] + hi[ch]
        gamma = round(min(max(2.0 ** (total / 200.0), 0.1), 9.99), 2)
        records.append([black, white, 0, 255, gamma])
    return {"master": [0, 255, 0, 255, 1.0], "channels": records}


# --- Black & White --------------------------------------------------------------------------------------------------

def black_and_white(rgb, s):
    """Grey (or tinted) of an (..., 3) array of sRGB values."""
    rgb = np.asarray(rgb, np.float64)
    wr, wy, wg, wc, wb, wm = [float(v) / 100.0 for v in s.get("weights", DEFAULTS['black_and_white']["weights"])]
    r, g, b = rgb[..., 0], rgb[..., 1], rgb[..., 2]
    mx = np.maximum(np.maximum(r, g), b)
    mn = np.minimum(np.minimum(r, g), b)
    md = r + g + b - mx - mn
    primary = np.where((r >= g) & (r >= b), wr, np.where(g >= b, wg, wb))
    r_min = (r <= g) & (r <= b)
    g_min = ~r_min & (g <= b)
    secondary = np.where(r_min, wc, np.where(g_min, wm, wy))
    grey = np.clip(mn + (md - mn) * secondary + (mx - md) * primary, 0.0, 1.0)
    if not s.get("tint"):
        return np.repeat(grey[..., None], 3, axis=-1)
    tint = np.broadcast_to(np.asarray(s.get("tint_color", (0, 0, 0)), np.float64), rgb.shape)
    return set_lum(tint, grey)


def _lum(c):
    return c[..., 0] * LUMA_PS[0] + c[..., 1] * LUMA_PS[1] + c[..., 2] * LUMA_PS[2]


def set_lum(c, lum):
    """Photoshop's SetLum (the Color blend mode), clipped into gamut."""
    c = np.asarray(c, np.float64) + (lum - _lum(c))[..., None]
    l = _lum(c)[..., None]
    n = c.min(axis=-1, keepdims=True)
    x = c.max(axis=-1, keepdims=True)
    with np.errstate(divide='ignore', invalid='ignore'):
        c = np.where(n < 0.0, l + (c - l) * l / np.maximum(l - n, 1e-9), c)
        c = np.where(x > 1.0, l + (c - l) * (1.0 - l) / np.maximum(x - l, 1e-9), c)
    return np.clip(c, 0.0, 1.0)


# --- Threshold, Invert -----------------------------------------------------------------------------------------------

def threshold(rgb, s):
    lum = np.floor(_lum(np.asarray(rgb, np.float64)) * 255.0 + 0.5)
    out = (lum >= int(s.get("level", 128))).astype(np.float64)
    return np.repeat(out[..., None], 3, axis=-1)


# --- Gradient Fill ---------------------------------------------------------------------------------------------------

def fill_box(s, width, height, layer_bounds=None):
    """(x0, y0, x1, y1) the gradient is laid out in: the layer's bounds (its mask's) when aligned with the layer,
    else the canvas. Pixel coordinates, top left origin."""
    if s.get("align", True) and layer_bounds is not None:
        x0, y0, x1, y1 = layer_bounds
        if x1 > x0 and y1 > y0:
            return float(x0), float(y0), float(x1), float(y1)
    return 0.0, 0.0, float(width), float(height)


def fill_geometry(s, box):
    """(centre x, centre y, cos, sin, length) of a gradient fill in pixels (top left origin, y down), for sampling at
    pixel centres. The length is the scale times the box's chord through its centre at the gradient's angle. Photoshop
    rounds the centre down to a whole pixel and samples pixel corners: the centre here is that pixel's centre
    (measured: renders within 1-3 levels instead of 3-12, and the Angle type's seam pixels on the right side)."""
    x0, y0, x1, y1 = box
    bw, bh = x1 - x0, y1 - y0
    ox, oy = s.get("offset", (0.0, 0.0))
    cx = math.floor((x0 + x1) / 2.0 + float(ox) / 100.0 * bw + 1e-6) + 0.5
    cy = math.floor((y0 + y1) / 2.0 + float(oy) / 100.0 * bh + 1e-6) + 0.5
    th = math.radians(float(s.get("angle", 90.0)))
    c, si = math.cos(th), math.sin(th)
    chord = min(bw / abs(c) if abs(c) > 1e-9 else 1e18, bh / abs(si) if abs(si) > 1e-9 else 1e18)
    length = max(float(s.get("scale", 100.0)) / 100.0 * chord, 1e-6)
    return cx, cy, c, si, length


# Photoshop's Gradient Fill dialog takes scales from 10 to 150 %, but keeps and draws any other set by a script (300 %
# and 1000 % measured); this range only keeps a drag sensible
FILL_SCALE_RANGE = (1.0, 1000.0)


def place_fill(s, box, start, end):
    """The angle, scale and offset that lay a gradient fill out along a drag from start to end (pixels, top left
    origin, y down) in its box (fill_box): a Linear gradient runs from start to end, the other types are centred on
    start and reach end (Angle: its direction only). Returns {"angle", "scale", "offset"}, the scale clamped to
    FILL_SCALE_RANGE."""
    x0, y0, x1, y1 = box
    bw, bh = max(x1 - x0, 1e-6), max(y1 - y0, 1e-6)
    dx, dy = float(end[0]) - float(start[0]), float(end[1]) - float(start[1])
    dist = math.hypot(dx, dy)
    angle = math.degrees(math.atan2(-dy, dx)) if dist > 1e-6 else float(s.get("angle", 90.0))
    kind = s.get("type", "linear")
    if kind == "linear":
        cx, cy, length = (float(start[0]) + float(end[0])) / 2.0, (float(start[1]) + float(end[1])) / 2.0, dist
    else:
        cx, cy, length = float(start[0]), float(start[1]), 2.0 * dist
    scale = float(s.get("scale", 100.0))
    if kind != "angle" and dist > 1e-6:
        th = math.radians(angle)
        c, si = math.cos(th), math.sin(th)
        chord = min(bw / abs(c) if abs(c) > 1e-9 else 1e18, bh / abs(si) if abs(si) > 1e-9 else 1e18)
        scale = length / chord * 100.0
    scale = min(max(scale, FILL_SCALE_RANGE[0]), FILL_SCALE_RANGE[1])
    offset = [(cx - (x0 + x1) / 2.0) / bw * 100.0, (cy - (y0 + y1) / 2.0) / bh * 100.0]
    return {"angle": round(angle, 2), "scale": round(scale, 2), "offset": [round(offset[0], 2), round(offset[1], 2)]}


def fill_t(s, x, y, geometry):
    """The gradient's position (0..1) at pixel centres x, y (arrays)."""
    cx, cy, c, si, length = geometry
    dx, dy = x - cx, y - cy
    u = dx * c - dy * si
    kind = s.get("type", 'linear')
    if kind == 'radial':
        t = np.hypot(dx, dy) / (length / 2.0)
    elif kind == 'reflected':
        t = np.abs(u) / (length / 2.0)
    elif kind == 'diamond':
        v = dx * si + dy * c
        t = (np.abs(u) + np.abs(v)) / (length / 2.0)
    elif kind == 'angle':
        # Clockwise from the angle; the scale doesn't change it
        t = np.mod(float(s.get("angle", 90.0)) - np.degrees(np.arctan2(-dy, dx)), 360.0) / 360.0
    else:
        t = 0.5 + u / length
    t = np.clip(t, 0.0, 1.0)
    return 1.0 - t if s.get("reversed") else t


# Linear and Perceptual gradients treat opacity as a grey of this gamma (measured: Linear blends it in linear light,
# Perceptual as Oklab's lightness of it). Exact for 0 / 100 % stops, within ~17 levels for the ones between.
OPACITY_GAMMA = 1.75


def _spline(locs, mids, vals, t, smooth, clamp):
    n = len(locs)
    t = min(max(t, locs[0]), locs[-1])
    k = 0
    while k < n - 2 and locs[k + 1] <= t:
        k += 1
    span = locs[k + 1] - locs[k]
    u = (t - locs[k]) / span if span > 0 else 1.0
    mid = min(max(mids[k + 1], 1e-6), 1 - 1e-6)
    u = 0.5 * u / mid if u < mid else 0.5 + 0.5 * (u - mid) / (1 - mid)
    p0, p1 = vals[k], vals[k + 1]
    step = p1 - p0
    t0 = smooth * (p1 - vals[max(k - 1, 0)]) / 2 + (1 - smooth) * step
    t1 = smooth * (vals[min(k + 2, n - 1)] - p0) / 2 + (1 - smooth) * step
    u2, u3 = u * u, u * u * u
    v = (2 * u3 - 3 * u2 + 1) * p0 + (u3 - 2 * u2 + u) * t0 + (-2 * u3 + 3 * u2) * p1 + (u3 - u2) * t1
    return min(max(v, min(p0, p1)), max(p0, p1)) if clamp else v


def opacity_at(s, t):
    """The fill's opacity (0..1) at gradient position t (after reversing)."""
    stops = sorted(s.get("opacity_stops") or [[0.0, 0.5, 1.0], [1.0, 0.5, 1.0]], key=lambda o: o[0])
    if len(stops) == 1:
        return float(stops[0][2])
    locs = [float(o[0]) for o in stops]
    mids = [float(o[1]) for o in stops]
    a = [min(max(float(o[2]), 0.0), 1.0) for o in stops]
    smooth = float(s.get("smoothness", 1.0))
    method = s.get("method", 'classic')
    if method == 'smooth':
        method = 'perceptual'
    if method == 'linear':
        v = _spline(locs, mids, [x ** OPACITY_GAMMA for x in a], t, smooth, False)
        return min(max(v, 0.0), 1.0) ** (1.0 / OPACITY_GAMMA)
    if method == 'perceptual':
        v = _spline(locs, mids, [x ** (OPACITY_GAMMA / 3.0) for x in a], t, smooth, True)
        return min(max(v, 0.0), 1.0) ** (3.0 / OPACITY_GAMMA)
    return min(max(_spline(locs, mids, a, t, smooth, True), 0.0), 1.0)


def fill_lut(s, color_at, size=1024):
    """(size, 4) float32 RGBA table over the gradient's position, colours sRGB encoded. color_at(settings, t):
    node_ops.gradient_color's sRGB-encoded colour (it reverses by itself; so does opacity_at here)."""
    lut = np.empty((size, 4), np.float32)
    cs = {"method": s.get("method", 'classic'), "reversed": False, "smoothness": float(s.get("smoothness", 1.0)),
          "stops": s.get("stops") or DEFAULTS['gradient_fill']["stops"]}
    for i in range(size):
        t = i / (size - 1)
        lut[i, :3] = color_at(cs, t)
        lut[i, 3] = opacity_at(s, t)
    return lut


def render_fill(s, width, height, color_at, layer_bounds=None, kind='gradient_fill'):
    """The fill as (height, width, 4) float32 straight RGBA, sRGB encoded, top row first."""
    if kind == 'solid_color':
        out = np.empty((height, width, 4), np.float32)
        out[..., :3] = s.get("color", (0.0, 0.0, 0.0))
        out[..., 3] = 1.0
        return out
    geometry = fill_geometry(s, fill_box(s, width, height, layer_bounds))
    lut = fill_lut(s, color_at)
    ys, xs = np.mgrid[0:height, 0:width].astype(np.float64) + 0.5
    t = fill_t(s, xs, ys, geometry)
    index = np.clip(np.rint(t * (len(lut) - 1)), 0, len(lut) - 1).astype(np.intp)
    return lut[index]


# --- blocks ---------------------------------------------------------------------------------------------------------

def _rgb_desc(color):
    return D.Desc("RGBC", {"Rd  ": float(color[0]) * 255.0, "Grn ": float(color[1]) * 255.0,
                           "Bl  ": float(color[2]) * 255.0})


def _desc_rgb(d):
    """sRGB 0..1 of an RGBC descriptor, None for other colour models."""
    if not isinstance(d, D.Desc) or d.cls != "RGBC":
        return None
    try:
        return [min(max(float(d["Rd  "]) / 255.0, 0.0), 1.0), min(max(float(d["Grn "]) / 255.0, 0.0), 1.0),
                min(max(float(d.get("Bl  ", d.get("Bl", 0.0))) / 255.0, 0.0), 1.0)]
    except KeyError:
        return None


def _unit(d, key, default):
    v = d.get(key)
    if isinstance(v, D.Unit):
        return v.value
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    return default


def decode(kind, blocks):
    """Settings of an adjustment or fill layer from its tagged blocks ({key: bytes}), None when they can't be
    decoded (other colour models, noise gradients, a block missing)."""
    try:
        if kind == 'invert':
            return {}
        if kind == 'threshold':
            data = blocks.get('thrs')
            return {"level": struct.unpack(">H", bytes(data[:2]))[0]} if data else None
        if kind == 'brightness_contrast':
            if blocks.get('CgEd'):
                d = D.read_fill_block(blocks['CgEd'])
                return {"brightness": int(d.get("Brgh", 0)), "contrast": int(d.get("Cntr", 0)),
                        "legacy": bool(d.get("useLegacy", False)), "mean": int(d.get("means", 127)),
                        "lab": bool(d.get("Lab ", False))}
            data = blocks.get('brit')
            if not data:
                return None
            b, c, mean = struct.unpack(">hhh", bytes(data[:6]))
            return {"brightness": b, "contrast": c, "legacy": True, "mean": mean, "lab": bool(data[6])}
        if kind == 'exposure':
            data = blocks.get('expA')
            if not data:
                return None
            _, e, off, g = struct.unpack(">Hfff", bytes(data[:14]))
            return {"exposure": round(e, 4), "offset": round(off, 4), "gamma": round(g, 4)}
        if kind == 'color_balance':
            data = blocks.get('blnc')
            if not data:
                return None
            v = struct.unpack(">9h", bytes(data[:18]))
            return {"shadows": list(v[0:3]), "midtones": list(v[3:6]), "highlights": list(v[6:9]),
                    "preserve_luminosity": bool(data[18])}
        if kind == 'black_and_white':
            d = D.read_fill_block(blocks['blwh'])
            tint = _desc_rgb(d.get("tintColor")) or DEFAULTS['black_and_white']["tint_color"]
            return {"weights": [int(d.get(k, w)) for k, w in zip(("Rd  ", "Yllw", "Grn ", "Cyn ", "Bl  ", "Mgnt"),
                                                                 DEFAULTS['black_and_white']["weights"])],
                    "tint": bool(d.get("useTint", False)), "tint_color": tint}
        if kind == 'solid_color':
            color = _desc_rgb(D.read_fill_block(blocks['SoCo']).get("Clr "))
            return {"color": color} if color is not None else None
        if kind == 'gradient_fill':
            return _decode_gradient_fill(D.read_fill_block(blocks['GdFl']))
    except Exception as e:
        print(f"BPSD: Could not decode the {kind} settings: {e}")
    return None


_METHOD_IDS = {'classic': 'Gcls', 'perceptual': 'Perc', 'linear': 'Lnr ', 'smooth': 'Smoo'}


def _decode_gradient_fill(d):
    grad = d.get("Grad")
    if not isinstance(grad, D.Desc) or grad.get("GrdF") is None or getattr(grad["GrdF"], "value", "") != "CstS":
        return None                     # noise gradients
    stops = []
    for c in grad.get("Clrs") or []:
        rgb = _desc_rgb(c.get("Clr "))
        if rgb is None:
            return None                 # foreground / background / other colour models
        stops.append([int(c.get("Lctn", 0)) / 4096.0, int(c.get("Mdpn", 50)) / 100.0, *rgb])
    opacity = [[int(o.get("Lctn", 0)) / 4096.0, int(o.get("Mdpn", 50)) / 100.0, _unit(o, "Opct", 100.0) / 100.0]
               for o in grad.get("Trns") or []]
    if len(stops) < 1:
        return None
    method = d.get("gradientsInterpolationMethod")
    method = {v.strip(): k for k, v in _METHOD_IDS.items()}.get(str(getattr(method, "value", "")).strip(),
                                                                 str(getattr(method, "value", "classic")))
    if method not in _METHOD_IDS:
        method = 'classic'
    kind = {v: k for k, v in _TYPE_IDS.items()}.get(str(getattr(d.get("Type"), "value", "Lnr ")), 'linear')
    offset = d.get("Ofst")
    ox = _unit(offset, "Hrzn", 0.0) if isinstance(offset, D.Desc) else 0.0
    oy = _unit(offset, "Vrtc", 0.0) if isinstance(offset, D.Desc) else 0.0
    # Photoshop leaves out the keys at their defaults: angle 0, scale 100, no offset, not reversed, aligned
    return {"type": kind, "angle": _unit(d, "Angl", 0.0), "scale": _unit(d, "Scl ", 100.0), "offset": [ox, oy],
            "reversed": bool(d.get("Rvrs", False)), "align": bool(d.get("Algn", True)),
            "dithered": bool(d.get("Dthr", False)), "method": method,
            "smoothness": float(grad.get("Intr", 4096.0)) / 4096.0, "stops": stops,
            "opacity_stops": opacity or [[0.0, 0.5, 1.0], [1.0, 0.5, 1.0]],
            "name": str(grad.get("Nm  ", "Custom")).rstrip("\0")}


def encode(kind, s, old=None):
    """{block key: bytes} holding settings s; old: the layer's current blocks ({key: bytes}), whose other values
    (descriptor keys this doesn't set) are kept."""
    old = old or {}
    if kind == 'invert':
        return {'nvrt': b""}
    if kind == 'threshold':
        return {'thrs': struct.pack(">HH", min(max(int(s.get("level", 128)), 1), 255), 0)}
    if kind == 'brightness_contrast':
        b = min(max(int(s.get("brightness", 0)), -150), 150)
        c = min(max(int(s.get("contrast", 0)), -50 if not s.get("legacy") else -100), 100)
        mean, lab = int(s.get("mean", 127)), bool(s.get("lab", False))
        if s.get("legacy"):
            # Photoshop writes legacy settings to 'brit' alone (r9/ps/out/bc_leg_*)
            return {'brit': struct.pack(">hhhBB", max(min(b, 100), -100), c, mean, int(lab), 0), 'CgEd': None}
        d = _old_desc(old.get('CgEd')) or D.Desc("null", {"Vrsn": 1})
        for key, value in (("Brgh", b), ("Cntr", c), ("means", mean), ("Lab ", lab), ("useLegacy", False),
                           ("Auto", bool(d.get("Auto", False)))):
            d[key] = value
        return {'brit': struct.pack(">hhhBB", 0, 0, 0, 0, 0), 'CgEd': D.write_fill_block(d)}
    if kind == 'exposure':
        return {'expA': struct.pack(">HfffH", 1, float(s.get("exposure", 0.0)), float(s.get("offset", 0.0)),
                                    max(float(s.get("gamma", 1.0)), 0.01), 0)}
    if kind == 'color_balance':
        values = [min(max(int(v), -100), 100) for part in ("shadows", "midtones", "highlights")
                  for v in s.get(part, (0, 0, 0))]
        return {'blnc': struct.pack(">9hBB", *values, int(bool(s.get("preserve_luminosity", True))), 0)}
    if kind == 'black_and_white':
        d = _old_desc(old.get('blwh')) or D.Desc("null")
        for key, w in zip(("Rd  ", "Yllw", "Grn ", "Cyn ", "Bl  ", "Mgnt"), s.get("weights")):
            d[key] = int(round(w))
        d["useTint"] = bool(s.get("tint", False))
        d["tintColor"] = _rgb_desc(s.get("tint_color", DEFAULTS['black_and_white']["tint_color"]))
        if "bwPresetKind" not in d:
            d["bwPresetKind"] = 1
            d["blackAndWhitePresetFileName"] = "\0"
        return {'blwh': D.write_fill_block(d)}
    if kind == 'solid_color':
        d = _old_desc(old.get('SoCo')) or D.Desc("null")
        d["Clr "] = _rgb_desc(s.get("color", (0, 0, 0)))
        return {'SoCo': D.write_fill_block(d)}
    if kind == 'gradient_fill':
        return {'GdFl': D.write_fill_block(_encode_gradient_fill(s, _old_desc(old.get('GdFl'))))}
    raise ValueError(f"Unknown adjustment kind {kind!r}")


def _old_desc(data):
    if not data:
        return None
    try:
        return D.read_fill_block(data)
    except Exception:
        return None


def _encode_gradient_fill(s, d=None):
    d = d or D.Desc("null")
    d["Dthr"] = bool(s.get("dithered", False))
    d[D.Id("gradientsInterpolationMethod", False)] = D.Enum(D.Id("gradientInterpolationMethodType", False),
                                                           _METHOD_IDS.get(s.get("method", 'classic'), 'Gcls'))
    d["Angl"] = D.Unit("#Ang", float(s.get("angle", 90.0)))
    d["Type"] = D.Enum("GrdT", _TYPE_IDS.get(s.get("type", 'linear'), 'Lnr '))
    d["Rvrs"] = bool(s.get("reversed", False))
    d["Algn"] = bool(s.get("align", True))
    d["Scl "] = D.Unit("#Prc", float(s.get("scale", 100.0)))
    ox, oy = s.get("offset", (0.0, 0.0))
    d["Ofst"] = D.Desc("Pnt ", {"Hrzn": D.Unit("#Prc", float(ox)), "Vrtc": D.Unit("#Prc", float(oy))})
    grad = d.get("Grad") if isinstance(d.get("Grad"), D.Desc) else D.Desc("Grdn")
    grad["Nm  "] = str(s.get("name") or "Custom").rstrip("\0") + "\0"
    grad["GrdF"] = D.Enum("GrdF", "CstS")
    grad["Intr"] = float(min(max(float(s.get("smoothness", 1.0)), 0.0), 1.0) * 4096.0)
    colors = []
    for stop in sorted(s.get("stops") or DEFAULTS['gradient_fill']["stops"], key=lambda x: x[0]):
        loc, mid, r, g, b = stop
        colors.append(D.Desc("Clrt", {"Clr ": _rgb_desc((r, g, b)), "Type": D.Enum("Clry", "UsrS"),
                                      "Lctn": int(round(min(max(loc, 0.0), 1.0) * 4096)),
                                      "Mdpn": int(round(min(max(mid, 0.05), 0.95) * 100))}))
    grad["Clrs"] = colors
    opacity = []
    for stop in sorted(s.get("opacity_stops") or DEFAULTS['gradient_fill']["opacity_stops"], key=lambda x: x[0]):
        loc, mid, a = stop
        opacity.append(D.Desc("TrnS", {"Opct": D.Unit("#Prc", min(max(float(a), 0.0), 1.0) * 100.0),
                                       "Lctn": int(round(min(max(loc, 0.0), 1.0) * 4096)),
                                       "Mdpn": int(round(min(max(mid, 0.05), 0.95) * 100))}))
    grad["Trns"] = opacity
    d["Grad"] = grad
    return d
