"""Bake Photoshop's Drop Shadow into a matte, numpy only (no bpy, no scipy).

`bake(alpha, shadow, angle)` returns one float32 map shaped like alpha: the shadow's coverage before its
opacity, knockout and the layer's coverage are applied (node_ops does those live).

Fitted to Photoshop 2023 renders of an anti-aliased test shape (square, thin bar, triangle, circle), 8-bit; all
within 1/255 except Spread at 75% and up (below):

* Size: two box blurs per axis, both max(size, 2) pixels wide, one rounding its half-width down and one up
  (a triangle filter, so it stays centred for even sizes). Size 1 blurs like size 2, size 0 not at all.
* Spread: the shape is first dilated by R = round(size * spread) pixels (halves up) and then blurred at width
  b = size - R (`spread_split`; an Inner Shadow's 20% choke of 6 px is 1 px of it, then 5 of blur). The
  dilation is Euclidean with an anti-aliased edge: clamp(R + 0.5 - distance to the edge).
  Photoshop's own dilation is a polygon close to that disc, so at 75%+ spread single edge pixels at corners are
  off by up to 0.4 (they are what the blur would soften).
* Distance: a whole-pixel offset, round(-distance cos angle) right and round(distance sin angle) down.
* Contour: the matte goes through the contour's curve (bevel_bake.contour_lut, linearly interpolated).
* Scale Effects multiplies size and distance.

Not modelled: Noise, the anti-aliased contour option.

Compositing, measured in the same renders (see node_ops): the shadow lies under the layer. Its coverage splits
the result like the bevel's: inside the shape, the layer content at fill over the backdrop, with the shadow under
it only when "Layer Knocks Out Drop Shadow" is off; outside, the shadow over the backdrop. Several drop shadows:
the first in the descriptor is drawn on top.
"""

import math

import numpy as np

from . import bevel_bake, fx_bake


def offset(distance, angle):
    """(dy, dx) the shadow is moved by: away from the light, rounded to whole pixels."""
    a = math.radians(angle)
    # Halves round up (5 px at 30 degrees moves 3 down); the epsilon keeps float noise from turning 2.5 into 2
    return (int(math.floor(distance * math.sin(a) + 0.5 + 1e-6)), int(math.floor(-distance * math.cos(a) + 0.5 + 1e-6)))


def spread_split(size, spread):
    """(R, b) for a whole-pixel size and a spread (or choke) of 0..1: pixels of dilation, then of blur."""
    # The epsilon keeps 10 * 25% at 3 when float noise makes it 2.4999...
    R = min(int(math.floor(size * spread + 0.5 + 1e-6)), size)
    return R, size - R


def _box(a, w, axis, right):
    """Box of w whole pixels along axis, zero beyond the array. For even w the extra pixel is on the right
    (right=True) or on the left."""
    if w <= 1:
        return a
    lo = (w - 1) // 2 + (0 if w % 2 or not right else 1)
    hi = w - 1 - lo
    n = a.shape[axis]
    widths = [(0, 0)] * a.ndim
    widths[axis] = (lo + 1, hi)
    c = np.cumsum(np.pad(a, widths), axis=axis, dtype=np.float64)
    take = [slice(None)] * a.ndim
    take[axis] = slice(w, w + n)
    hi_sum = c[tuple(take)]
    take[axis] = slice(0, n)
    out = hi_sum - c[tuple(take)]
    out /= w
    return out


def blur(a, size):
    """Photoshop's shadow blur of the given size (whole pixels)."""
    if size <= 0:
        return a
    w = max(int(size), 2)
    for axis in (0, 1):
        a = _box(_box(a, w, axis, False), w, axis, True)
    return a


def dilate(a, R):
    """a grown by R pixels, anti-aliased. Exact where a is known R + 1 pixels around."""
    if R <= 0:
        return a
    outside = a <= 0.0
    # Distance to the anti-aliased edge from outside: min over covered pixels q of |p - q| + 0.5 - alpha_q
    d = bevel_bake._one_sided(np.where(a > 0.0, 0.5 - a, np.inf), R + 1, outside)
    return np.where(outside, np.clip(R + 0.5 - d, 0.0, 1.0), 1.0)


class _Params:
    """A drop shadow's settings, resolved for baking (the params object fx_bake describes)."""

    n_maps = 1

    def __init__(self, shadow, angle, scale=1.0):
        size = max(int(round(float(shadow.get("size", 5.0)) * scale)), 0)
        spread = min(max(float(shadow.get("spread", 0.0)), 0.0), 1.0)
        self.R, self.b = spread_split(size, spread)
        self.offset = offset(float(shadow.get("distance", 0.0)) * scale, angle)
        self.lut = bevel_bake.contour_lut(shadow.get("contour"))
        self.empty = float(shadow.get("opacity", 1.0)) <= 0.0
        w = max(self.b, 2) if self.b > 0 else 1
        # How far past the shape the matte can be non-zero: the dilation's edge (R + 0.5), the blur (w - 1), slack
        self.margin = self.R + w + 1
        # A matte pixel sees the shape through the same filters
        self.reach = self.margin
        if self.lut is not None and self.lut[0] > 0.5 / 255.0:
            # The contour lifts empty field: the shadow covers the whole canvas
            self.margin = 1 << 20

    def window(self, alpha, out, pad):
        y0, y1, x0, x1 = out
        a = fx_bake.source_window(alpha, out, pad, self.offset)
        m = blur(dilate(a, self.R), self.b)
        if self.lut is not None:
            m = np.interp(m, np.linspace(0.0, 1.0, len(self.lut)), self.lut)
        return [m[pad:pad + (y1 - y0), pad:pad + (x1 - x0)].astype(np.float32)]


def bake(alpha, shadow, angle, scale=1.0):
    """The matte over the whole canvas, float32 shaped like alpha. shadow is layer_effects' drop_shadow dict,
    angle the light angle actually used (global or its own), scale Layer Style > Scale Effects."""
    return fx_bake.full(alpha, _Params(shadow, angle, scale))[0]


def bake_crop(alpha, shadow, angle, scale=1.0):
    """(rect, [matte]) over the only region where the matte can be non-zero; (None, None) if there is none."""
    return fx_bake.crop(alpha, _Params(shadow, angle, scale))


def bake_update(alpha, shadow, angle, scale, rect, maps, changed, grow_only=False):
    """bake_crop's result for alpha from an earlier one and where the shape changed since (fx_bake.update)."""
    return fx_bake.update(alpha, _Params(shadow, angle, scale), rect, maps, changed, grow_only)


def fit(alpha, shadow, angle, scale, rect, maps):
    """(rect, maps) after grow_only updates, cropped to the rectangle bake_crop would use for alpha."""
    return fx_bake.fit(alpha, _Params(shadow, angle, scale), rect, maps)
