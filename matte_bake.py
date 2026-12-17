"""Bake Photoshop's Outer Glow, Inner Shadow, Inner Glow and Stroke into mattes, numpy only (no bpy, no scipy).
Drop Shadow is shadow_bake; these reuse its blur, dilation and spread rounding.

`bake_crop(alpha, effect, angle, scale)` and friends work like shadow_bake's (see fx_bake), with effect any of
layer_effects' outer_glow, inner_shadow, inner_glow or stroke dicts (its "kind" picks the bake). The maps are the
effect's coverage before its opacity; node_ops composites them.

Fitted to Photoshop 2023 renders (8-bit) of the drop shadow's anti-aliased test shapes:

* Outer Glow, Softer: the drop shadow's matte without its offset (spread, size), stretched by the Range,
  clamp(m / range), then the contour. Within 2/255; spread as the drop shadow's.
* Outer Glow, Precise: a linear falloff with the distance d from the shape, t = clamp((size + 1 - d) / (b + 1))
  (b the size the spread leaves), then clamp(t / (2 range)) and the contour. d is between pixel centres, a
  partly covered pixel counting as nearer by its coverage. Exact on pixel-aligned edges, within 5/255 on
  anti-aliased curves.
* Outer Glow, a contour that lifts empty field (Cone - Inverted): never past the glow's own extent. The result is
  min(contour, r / 0.12), r the coverage before the Range (the Softer blur, t / 2 for Precise), so it fades
  out over the glow's last few pixels. An Inner Glow's lifted contour does fill the whole inside.
* Inner Shadow: the drop shadow's matte of the inverted shape, moved the same way; Choke is the spread. Beyond
  the canvas counts as outside the shape. Within 1/255.
* Inner Glow: the outer glow of the inverted shape (Edge), or 1 minus that before the contour (Center).
  Within 2/255 (Precise 4).
* Stroke: dilation minus erosion of the shape, by its size outside, inside, or half each way (Center), the
  dilation anti-aliased like the drop shadow's spread. Photoshop's own is polygonal at wide strokes' corners (off
  by up to half a pixel there); elsewhere within 1/255.

Not modelled: Noise, Jitter, gradient glows and gradient or pattern strokes (drawn in their colour), the
anti-aliased contour option.

Compositing, measured in the same renders (node_ops): an outer glow lies under the layer above its drop shadows,
always knocked out by the layer; inner glows, inner shadows, then strokes go over the content inside the layer's
coverage, under the bevel. Several of one kind: the first in the descriptor on top. A stroke has two maps, each a
share of what it may cover: the outside part of the area the shape leaves uncovered, drawn over the backdrop like
a knocked-out shadow, and the inside part of the shape's coverage, drawn over the content. (A 50% opaque pixel
with an outside stroke is half content, half stroke, and no backdrop at all.)
"""

import math

import numpy as np

from . import bevel_bake, fx_bake, shadow_bake

KINDS = ("outer_glow", "inner_shadow", "inner_glow", "stroke")


def dilate(a, R):
    """a grown by R pixels (any R >= 0), anti-aliased: clamp(R + 0.5 - d), d the distance to the shape as
    shadow_bake.dilate has it, a pixel's own coverage included. Exact where a is known R + 1 pixels around."""
    if R <= 0:
        return a
    d = bevel_bake._one_sided(np.where(a > 0.0, 0.5 - a, np.inf), int(math.ceil(R)) + 1)
    return np.clip(R + 0.5 - d, 0.0, 1.0)


def distance(a, R):
    """Distance to the shape for Precise glows: 1 next to a fully covered pixel, between centres, a partly
    covered pixel nearer by its coverage; only exact up to R + 1."""
    return bevel_bake._one_sided(np.where(a > 0.0, 0.5 - a, np.inf), R + 1) + 0.5


def _contour(v, lut):
    if lut is None:
        return v
    return np.interp(v, np.linspace(0.0, 1.0, len(lut)), lut)


def _filters(size, spread, w_extra=1):
    """(R, b, how far the glow's filters reach)."""
    R, b = shadow_bake.spread_split(size, spread)
    w = max(b, 2) if b > 0 else 1
    return R, b, max(R + w + w_extra, size + 2)


class _Glow:
    """Outer and Inner Glow."""

    n_maps = 1
    offset = (0, 0)

    def __init__(self, glow, scale, inner):
        self.inner = inner
        self.size = max(int(round(float(glow.get("size", 5.0)) * scale)), 0)
        spread = min(max(float(glow.get("choke" if inner else "spread", 0.0)), 0.0), 1.0)
        self.R, self.b, reach = _filters(self.size, spread)
        self.range = min(max(float(glow.get("range", 0.5)), 0.01), 1.0)
        self.precise = glow.get("technique") == "precise"
        self.center = inner and glow.get("source") == "center"
        self.lut = bevel_bake.contour_lut(glow.get("contour"))
        self.empty = float(glow.get("opacity", 0.75)) <= 0.0
        self.reach = reach
        # An inner glow is only seen inside the shape; an outer one up to its filters' reach past it, even when
        # its contour lifts empty field (see window)
        self.margin = 0 if inner else reach

    def window(self, alpha, out, pad):
        y0, y1, x0, x1 = out
        pad = max(pad, self.reach)
        a = fx_bake.source_window(alpha, out, pad)
        if self.inner:
            a = 1.0 - a
        if self.precise:
            r = np.clip((self.size + 1 - distance(a, self.size + 1)) / (self.b + 1), 0.0, 1.0) * 0.5
        else:
            r = shadow_bake.blur(shadow_bake.dilate(a, self.R), self.b)
        v = np.clip(r / self.range, 0.0, 1.0)
        if self.center:
            v = 1.0 - v
        v = _contour(v, self.lut)
        if not self.inner and self.lut is not None:
            # An outer glow ends where its coverage r does, whatever the contour: at most r / 0.12 (a contour that
            # lifts empty field still fades out over the glow's last pixels). Measured with Cone - Inverted and a
            # half-lifted contour, Softer and Precise, ranges 50 and 100: exact to 1/255.
            v = np.minimum(v, r * (1.0 / 0.12))
        return [v[pad:pad + (y1 - y0), pad:pad + (x1 - x0)].astype(np.float32)]


class _InnerShadow:
    """The map is the effect in the shape's own frame (only seen inside it), so offset stays (0, 0) for fx_bake
    and the shift is part of the reach."""

    n_maps = 1
    offset = (0, 0)

    def __init__(self, shadow, angle, scale):
        size = max(int(round(float(shadow.get("size", 5.0)) * scale)), 0)
        choke = min(max(float(shadow.get("choke", 0.0)), 0.0), 1.0)
        self.R, self.b, filters = _filters(size, choke)
        self.shift = shadow_bake.offset(float(shadow.get("distance", 0.0)) * scale, angle)
        self.lut = bevel_bake.contour_lut(shadow.get("contour"))
        self.empty = float(shadow.get("opacity", 0.75)) <= 0.0
        self.margin = 0
        self.filters = filters
        self.reach = filters + max(abs(self.shift[0]), abs(self.shift[1]))

    def window(self, alpha, out, pad):
        y0, y1, x0, x1 = out
        pad = max(pad, self.filters)
        # The inverted shape at p - shift; beyond the canvas everything is outside the shape
        inv = 1.0 - fx_bake.source_window(alpha, out, pad, self.shift)
        m = _contour(shadow_bake.blur(shadow_bake.dilate(inv, self.R), self.b), self.lut)
        return [m[pad:pad + (y1 - y0), pad:pad + (x1 - x0)].astype(np.float32)]


class _Stroke:
    """Two maps: the outside part as a share of 1 - alpha, the inside part as a share of alpha."""

    n_maps = 2
    offset = (0, 0)
    POSITIONS = {"outside": (1.0, 0.0), "inside": (0.0, 1.0), "center": (0.5, 0.5)}

    def __init__(self, stroke, scale):
        size = max(float(stroke.get("size", 3.0)) * scale, 0.0)
        out_share, in_share = self.POSITIONS.get(stroke.get("position"), (1.0, 0.0))
        self.so, self.si = size * out_share, size * in_share
        self.empty = float(stroke.get("opacity", 1.0)) <= 0.0 or size <= 0.0
        self.margin = int(math.ceil(self.so)) + 2
        self.reach = int(math.ceil(max(self.so, self.si))) + 2

    def window(self, alpha, out, pad):
        y0, y1, x0, x1 = out
        pad = max(pad, self.reach)
        a = fx_bake.source_window(alpha, out, pad)
        crop = (slice(pad, pad + (y1 - y0)), slice(pad, pad + (x1 - x0)))
        maps = []
        if self.so > 0:
            grown = dilate(a, self.so)[crop]
            ac = a[crop]
            maps.append(np.where(ac < 1.0, np.clip((grown - ac) / np.maximum(1.0 - ac, 1e-6), 0.0, 1.0), 0.0))
        else:
            maps.append(np.zeros((y1 - y0, x1 - x0)))
        if self.si > 0:
            # 1 - eroded = the inverted shape grown
            grown = dilate(1.0 - a, self.si)[crop]
            ac = a[crop]
            maps.append(np.where(ac > 0.0, np.clip((grown + ac - 1.0) / np.maximum(ac, 1e-6), 0.0, 1.0), 0.0))
        else:
            maps.append(np.zeros((y1 - y0, x1 - x0)))
        return [m.astype(np.float32) for m in maps]


def _params(effect, angle, scale):
    kind = effect.get("kind")
    if kind == "inner_shadow":
        return _InnerShadow(effect, angle, scale)
    if kind == "stroke":
        return _Stroke(effect, scale)
    return _Glow(effect, scale, inner=(kind == "inner_glow"))


def bake(alpha, effect, angle=0.0, scale=1.0):
    """The maps over the whole canvas: [matte], or [outside part, inside part] for a stroke. angle is the light
    angle an inner shadow uses (global or its own), scale Layer Style > Scale Effects."""
    return fx_bake.full(alpha, _params(effect, angle, scale))


def bake_crop(alpha, effect, angle=0.0, scale=1.0):
    """(rect, maps) over the only region where the maps are seen; (None, None) if there is none."""
    return fx_bake.crop(alpha, _params(effect, angle, scale))


def bake_update(alpha, effect, angle, scale, rect, maps, changed, grow_only=False):
    """bake_crop's result for alpha from an earlier one and where the shape changed since (fx_bake.update)."""
    return fx_bake.update(alpha, _params(effect, angle, scale), rect, maps, changed, grow_only)


def fit(alpha, effect, angle, scale, rect, maps):
    """(rect, maps) after grow_only updates, cropped to the rectangle bake_crop would use for alpha."""
    return fx_bake.fit(alpha, _params(effect, angle, scale), rect, maps)
