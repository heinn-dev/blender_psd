"""Bake Photoshop's Bevel & Emboss into shading maps, numpy only (no bpy, no scipy).

`bake(alpha, bevel, angle, altitude)` returns four float32 maps the node preview composites live:

    hi_in, lo_in    highlight and shadow amounts of the part of the bevel inside the layer's shape
    hi_out, lo_out  the same for the part outside it (Outer Bevel, Emboss, Pillow Emboss)

The amounts are *not* multiplied by the shape's coverage: the preview composites the inside part over
backdrop + layer content and the outside part over the bare backdrop, then mixes the two by the layer's alpha
(see node_ops). That coverage split is what Photoshop does at anti-aliased edges, measured.

The model was fitted to Photoshop 2025 renders of an anti-aliased test shape (square, thin bar, triangle,
circle), 8-bit, highlight and shadow rendered separately. Typical error 1-2/255 (p99), worst at sharp corners:

* Distance: signed distance to the anti-aliased edge, min over edge pixels q of |p - q| + (alpha_q - 0.5).
* Smooth: the height is a box blur (width = size, fractional end weights) of the distance clamped at size / 2;
  its derivative is taken analytically (difference across the box, then the box the other way). Emboss and
  Pillow use a box-blurred height and a Prewitt gradient, which fitted those better.
* Chisel Hard: height k * distance clamped at size + 0.5 (outside: -(size + 1.5)), k = size / (2 (size + 1)),
  Prewitt gradient. Chisel Soft uses the same (its first edge pixel is steeper in Photoshop; not modelled).
* Depth scales the slope; Down negates it. Inner uses the inside field, Outer the outside one, Emboss both at
  half the size, Pillow both with the outside one inverted.
* Light L = (cos alt cos angle, -cos alt sin angle, sin alt), x right, y down. s = clamp(n . L), mapped by the
  gloss contour; highlight = (s - sin alt) / (1 - sin alt), shadow = (sin alt - s) / sin alt, both clamped.
* Soften: a box blur of the normals over the part's own side of the edge, width about 1.6 * soften - 2
  (fitted at 2 and 6 px, error 7/255 at 6).

Not modelled: the Contour and Texture sub-panels, Stroke Emboss (needs a stroke effect), anti-aliased gloss.

Repainting: `bake_update` re-bakes only around the pixels that changed (fx_bake.update). A map pixel depends on the shape within
`reach` of it (the distance search, then the gradient and soften filters), so a window that wide around the
change gives the same maps as a full bake (tested to float rounding).
"""

import math

import numpy as np

from . import fx_bake
from .fx_bake import span as _span

_BIG = 1e9


# --- distance ----------------------------------------------------------------

_STRIP_PIXELS = 1 << 16    # rows per strip of _one_sided: about this many pixels, so the loop stays in cache


def _one_sided(seed_w, R, need=None):
    """min over seeds q of |p - q| + w_q, capped at R + 1. seed_w is the seed weight, inf where not a seed.

    Separable and bounded: per column the nearest seed above and below (by 1D distance plus weight), then
    across columns up to R away. Exact for the Euclidean part; a seed further down the same column with a
    lower weight can be missed far from the edge, where the bevel no longer looks.

    need: where the result is used (others may be left at the cap). Rows run in strips, and a strip only works
    on the columns that are both needed and within R of a seed close enough to count.
    """
    H, W = seed_w.shape
    seed = np.isfinite(seed_w)
    rows = np.arange(H, dtype=np.int32)[:, None]
    cap = float(R + 1)

    above = np.maximum.accumulate(np.where(seed, rows, np.int32(-(1 << 30))), axis=0)
    below = np.minimum.accumulate(np.where(seed, rows, np.int32(1 << 30))[::-1], axis=0)[::-1]
    out = np.full((H, W), cap, np.float32)
    strip = max(4, _STRIP_PIXELS // max(W, 1))
    for r0 in range(0, H, strip):
        r1 = min(r0 + strip, H)
        need_cols = None
        if need is not None:
            need_cols = _span(need[r0:r1].any(axis=0))
            if need_cols is None:
                continue
        rr = rows[r0:r1]
        passes = []
        for seed_row, dy, found in ((above[r0:r1], rr - above[r0:r1], above[r0:r1] >= 0),
                                    (below[r0:r1], below[r0:r1] - rr, below[r0:r1] < H)):
            near = found & (dy <= R + 1)
            near_cols = _span(near.any(axis=0))
            if near_cols is not None:
                passes.append((seed_row, dy, near, near_cols))
        if not passes:
            continue
        # Output columns that can come out below the cap, then the source columns they can see
        lo = max(min(p[3][0] for p in passes) - R, 0)
        hi = min(max(p[3][1] for p in passes) + R, W)
        if need_cols is not None:
            lo, hi = max(lo, need_cols[0]), min(hi, need_cols[1])
        if lo >= hi:
            continue
        a0, a1 = max(lo - R, 0), min(hi + R, W)
        Wn = a1 - a0
        cols = np.arange(a0, a1)[None, :]
        o = out[r0:r1, a0:a1]
        g = np.empty((r1 - r0, Wn), np.float32)
        # float32 and in-place: this loop is most of the bake's time. g is a seed's distance plus weight dx
        # columns away; the seeds on the left and on the right read it shifted both ways.
        for seed_row, dy, near, _ in passes:
            near = near[:, a0:a1]
            dy = np.where(near, dy[:, a0:a1], _BIG).astype(np.float32)
            w = np.where(near, seed_w[np.clip(seed_row[:, a0:a1], 0, H - 1), cols], 0.0).astype(np.float32)
            dy2 = dy * dy
            np.minimum(o, dy + w, out=o)
            for dx in range(1, min(R, Wn - 1) + 1):
                np.add(dy2, dx * dx, out=g)
                np.sqrt(g, out=g)
                g += w
                np.minimum(o[:, dx:], g[:, :-dx], out=o[:, dx:])
                np.minimum(o[:, :-dx], g[:, dx:], out=o[:, :-dx])
    return np.minimum(out, cap).astype(np.float64)


def signed_distance(alpha, R):
    """Distance to the anti-aliased edge in pixels, positive inside, clamped to +-(R + 1)."""
    inside = alpha >= 0.5
    d_in = _one_sided(np.where(alpha < 1.0, alpha - 0.5, np.inf), R, inside)
    d_out = _one_sided(np.where(alpha > 0.0, 0.5 - alpha, np.inf), R, ~inside)
    return np.where(inside, d_in, -d_out)


# --- filters -----------------------------------------------------------------

def _pad(a, n, axis):
    """a with n edge copies added on both sides along axis (clamped edges, as in Photoshop's filters)."""
    widths = [(0, 0)] * a.ndim
    widths[axis] = (n, n)
    return np.pad(a, widths, mode="edge")


def _along(a, start, length, axis):
    idx = [slice(None)] * a.ndim
    idx[axis] = slice(start, start + length)
    return a[tuple(idx)]


def box_blur(a, w, axes=(0, 1)):
    """Box blur of width w (fractional: the end taps get partial weight), edges clamped.

    The full-weight taps are a difference of running sums, so the cost doesn't grow with the width.
    """
    r = w / 2.0
    n = int(math.ceil(r))
    k = np.arange(-n, n + 1)
    raw = np.clip(r + 0.5 - np.abs(k), 0.0, 1.0)
    total = raw.sum()
    full = k[raw >= 1.0]
    m = int(full.max()) if full.size else -1            # taps -m..m have weight 1
    partial = [(int(o), float(v)) for o, v in zip(k, raw) if 0.0 < v < 1.0]
    for axis in axes:
        N = a.shape[axis]
        p = _pad(a, n, axis)
        out = np.zeros(a.shape, np.float64)
        if m >= 0:
            c = np.cumsum(p, axis=axis, dtype=np.float64)
            hi = _along(c, n + m, N, axis)
            out += hi
            if n - m - 1 >= 0:
                out -= _along(c, n - m - 1, N, axis)
        for off, v in partial:
            out += v * _along(p, n + off, N, axis)
        out /= total
        a = out
    return a


def _shift(a, off, axis):
    """a sampled at x + off; half-integer offsets interpolate linearly."""
    lo = int(math.floor(off))
    f = off - lo
    n = abs(lo) + 1
    p = _pad(a, n, axis)
    N = a.shape[axis]
    s0 = _along(p, n + lo, N, axis)
    return s0 if f == 0 else (1 - f) * s0 + f * _along(p, n + lo + 1, N, axis)


def _prewitt(h):
    p = np.pad(h, 1, mode="edge")
    H, W = h.shape
    rows = p[2:, :] - p[:-2, :]            # (H, W + 2): next row - previous row
    cols = p[:, 2:] - p[:, :-2]            # (H + 2, W)
    gy = (rows[:, :-2] + rows[:, 1:-1] + rows[:, 2:]) / 6.0
    gx = (cols[:-2, :] + cols[1:-1, :] + cols[2:, :]) / 6.0
    return gy, gx


def _smooth_grad(c, s):
    """Gradient of box_blur(c, s), taken analytically: (d/dy, d/dx)."""
    gx = (_shift(c, s / 2.0, 1) - _shift(c, -s / 2.0, 1)) / s
    gy = (_shift(c, s / 2.0, 0) - _shift(c, -s / 2.0, 0)) / s
    return box_blur(gy, s, axes=(1,)), box_blur(gx, s, axes=(0,))


def _part_grad(sd, s, technique, outside, analytic):
    if technique == "smooth":
        c = np.maximum(sd, -s / 2.0) if outside else np.minimum(sd, s / 2.0)
        return _smooth_grad(c, s) if analytic else _prewitt(box_blur(c, s))
    k = 0.5 * s / (s + 1.0)
    h = np.maximum(sd, -(s + 1.5)) if outside else np.minimum(sd, s + 0.5)
    return _prewitt(k * h)


# --- contours ----------------------------------------------------------------

def _natural_spline(xs, ys, x):
    n = len(xs)
    if n == 2:
        return np.interp(x, xs, ys)
    h = np.diff(xs)
    A = np.zeros((n, n))
    r = np.zeros(n)
    A[0, 0] = A[-1, -1] = 1.0
    for i in range(1, n - 1):
        A[i, i - 1], A[i, i], A[i, i + 1] = h[i - 1], 2 * (h[i - 1] + h[i]), h[i]
        r[i] = 3 * ((ys[i + 1] - ys[i]) / h[i] - (ys[i] - ys[i - 1]) / h[i - 1])
    c = np.linalg.solve(A, r)
    b = (ys[1:] - ys[:-1]) / h - h * (2 * c[:-1] + c[1:]) / 3
    d = (c[1:] - c[:-1]) / (3 * h)
    i = np.clip(np.searchsorted(xs, x) - 1, 0, n - 2)
    t = x - xs[i]
    return ys[i] + b[i] * t + c[i] * t * t + d[i] * t ** 3


def contour_lut(curve, n=1024):
    """A contour (layer_effects.curve) as an n-entry lookup table on 0..1, None for the identity.

    Smooth points are joined by a natural cubic spline; corner points split it into separate splines.
    """
    if not curve or len(curve.get("points", ())) < 2:
        return None
    pts = sorted((float(x), float(y)) for x, y in curve["points"])
    xs = np.array([p[0] for p in pts])
    ys = np.array([p[1] for p in pts])
    if len(xs) == 2 and np.allclose(xs, (0, 1)) and np.allclose(ys, (0, 1)):
        return None
    grid = np.linspace(0.0, 1.0, n)
    out = np.interp(grid, xs, ys)            # beyond the end points: flat
    corners = sorted({0, len(xs) - 1, *[i for i in curve.get("corners", ()) if 0 < i < len(xs) - 1]})
    for a, b in zip(corners[:-1], corners[1:]):
        if b - a < 1 or xs[b] <= xs[a]:
            continue
        sel = (grid >= xs[a]) & (grid <= xs[b])
        out[sel] = _natural_spline(xs[a:b + 1], ys[a:b + 1], grid[sel])
    return np.clip(out, 0.0, 1.0)


# --- shading -----------------------------------------------------------------

def light_vector(angle, altitude):
    a, e = math.radians(angle), math.radians(altitude)
    return np.array([math.cos(e) * math.cos(a), -math.cos(e) * math.sin(a), math.sin(e)])


def _soften(nx, ny, nz, weight, width):
    if width <= 0.25:
        return nx, ny, nz
    norm = np.maximum(box_blur(weight, width), 1e-6)
    return tuple(box_blur(n * weight, width) / norm for n in (nx, ny, nz))


def _shade(gy, gx, depth, L, lut, soften_width, weight):
    nx, ny, nz = -gx * depth, -gy * depth, np.ones_like(gx)
    inv = 1.0 / np.sqrt(nx * nx + ny * ny + 1.0)
    nx, ny, nz = nx * inv, ny * inv, nz * inv
    nx, ny, nz = _soften(nx, ny, nz, weight, soften_width)
    s = np.clip(L[0] * nx + L[1] * ny + L[2] * nz, 0.0, 1.0)
    if lut is not None:
        s = lut[np.rint(s * (len(lut) - 1)).astype(np.int32)]
    flat = L[2]
    hi = np.clip((s - flat) / (1.0 - flat), 0.0, 1.0) if flat < 1 - 1e-6 else np.zeros_like(s)
    lo = np.clip((flat - s) / flat, 0.0, 1.0) if flat > 1e-6 else np.zeros_like(s)
    return hi, lo


def soften_width(soften):
    return max(0.0, 1.6 * soften - 2.0)


def bake(alpha, bevel, angle, altitude, scale=1.0):
    """(hi_in, lo_in, hi_out, lo_out), float32 maps shaped like alpha (rows top to bottom, 0..1 coverage).

    bevel is layer_effects' bevel_emboss dict; angle/altitude the light actually used (global or its own);
    scale is Layer Style > Scale Effects.
    """
    return fx_bake.full(alpha, _Params(bevel, angle, altitude, scale))


def bake_crop(alpha, bevel, angle, altitude, scale=1.0):
    """Like bake(), but only the region the bevel can reach: (rect, maps) with rect = (y0, y1, x0, x1) and maps
    the four maps cropped to it; (None, None) when there is nothing to draw. Outside rect every map is 0."""
    return fx_bake.crop(alpha, _Params(bevel, angle, altitude, scale))


def bake_update(alpha, bevel, angle, altitude, scale, rect, maps, changed, grow_only=False):
    """bake_crop's (rect, maps) for alpha, given those of an earlier shape and where it changed since
    (fx_bake.update). Maps the preview can show (inside maps where the shape has coverage, outside maps
    everywhere) come out as bake_crop's. Beyond its own edge an inner bevel's maps hold values no coverage ever
    shows; those may differ."""
    return fx_bake.update(alpha, _Params(bevel, angle, altitude, scale), rect, maps, changed, grow_only)


def fit(alpha, bevel, angle, altitude, scale, rect, maps):
    """(rect, maps) after grow_only updates, cropped to the rectangle bake_crop would use for alpha."""
    return fx_bake.fit(alpha, _Params(bevel, angle, altitude, scale), rect, maps)


class _Params:
    """A bevel's settings, resolved for baking (the params object fx_bake describes)."""

    n_maps = 4
    offset = (0, 0)

    def __init__(self, bevel, angle, altitude, scale):
        self.size = size = float(bevel.get("size", 0.0)) * scale
        style = bevel.get("style", "inner_bevel")
        self.parts = []
        self.margin = self.reach = 0
        if size < 0.5 or style == "stroke_emboss":
            return
        self.soft = soft = soften_width(float(bevel.get("soften", 0.0)) * scale)
        self.R = R = int(math.ceil(size)) + 3
        # How far past the shape the maps can be non-zero
        self.margin = R + int(math.ceil(soft)) + 3
        # How far a map pixel looks for the shape: the distance search (R + 1 per axis), then the gradient
        # (shift and box of half the size, Prewitt) and the soften box; with some slack
        self.reach = R + 1 + int(math.ceil(size / 2.0)) + 1 + int(math.ceil(soft / 2.0)) + 3

        sign = -1.0 if bevel.get("direction") == "down" else 1.0
        self.depth = float(bevel.get("depth", 1.0)) * sign
        self.L = light_vector(angle, altitude)
        self.lut = contour_lut(bevel.get("gloss_contour"))
        self.technique = "smooth" if bevel.get("technique", "smooth") == "smooth" else "chisel"
        half = size / 2.0
        # (map index pair, field size, outside field?, depth sign, gradient analytic?)
        self.parts = [p for p in {
            "inner_bevel":   [(0, size, False, 1.0, True)],
            "outer_bevel":   [(2, size, True, 1.0, True)],
            "emboss":        [(0, half, False, 1.0, False), (2, half, True, 1.0, False)],
            "pillow_emboss": [(0, half, False, 1.0, False), (2, half, True, -1.0, False)],
        }.get(style, []) if p[1] >= 0.5]

    @property
    def empty(self):
        return not self.parts

    def window(self, alpha, out, pad):
        return _bake_window(alpha, out, pad, self)


def _bake_window(alpha, out, pad, P):
    """The four maps over out = (y0, y1, x0, x1), baked from alpha within pad of it (zero beyond the canvas).

    Exact when pad >= P.reach, or when everything within pad of the window's edge is empty."""
    y0, y1, x0, x1 = out
    a = fx_bake.source_window(alpha, out, pad)
    sd = signed_distance(a, P.R)

    maps = [np.zeros((y1 - y0, x1 - x0), np.float32) for _ in range(4)]
    crop = (slice(pad, pad + (y1 - y0)), slice(pad, pad + (x1 - x0)))
    for index, s, outside, part_sign, analytic in P.parts:
        gy, gx = _part_grad(sd, s, P.technique, outside, analytic)
        weight = (1.0 - a) if outside else a
        hi, lo = _shade(gy, gx, P.depth * part_sign, P.L, P.lut, P.soft, weight)
        maps[index][:] = hi[crop]
        maps[index + 1][:] = lo[crop]
    return maps
