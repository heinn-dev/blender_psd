"""Bezier gradient curves in Oklch, and fitting them to Photoshop gradient map stops.

No bpy in here, so it can be tested outside Blender.

Each dimension (L, C, h) is its own curve: keys along 0..1 (the first at 0, the last at 1) with a cubic bezier
between neighbouring keys. Every key holds two values, the end of the segment on its left and the start of the one
on its right: equal unless the key is split, which makes a hard edge. Each segment has its own two handles, so a
point's handles on either side are independent.

State is plain JSON-able data:

    {
      "version": 2,
      "dims": {
        "L": {"keys": [0.0, 0.4, 1.0],
              "values": [[left, right], ...one per key],
              "split":  [False, ...one per key],
              "handles": [[out_dx, out_dy, in_dx, in_dy], ...one per segment]},
        "C": {...}, "h": {...}
      }
    }

Handles are relative: out_* belongs to the segment's start point, in_* to its end point. dx is a fraction of the
segment's width (0..1, measured inwards from the point), dy an offset in the dimension's units. Moving a key
therefore scales its neighbouring handles along with the segment. h is in degrees and isn't wrapped, so a curve can
run through red (350 -> 370) or circle the wheel more than once.
"""

import copy
import math

import numpy as np

DIMENSIONS = ("L", "C", "h")
# What the editor shows; values outside are allowed for h (it wraps) and clamped for L and C
VIEW_RANGES = {"L": (0.0, 1.0), "C": (0.0, 0.37), "h": (-180.0, 540.0)}
MIN_KEY_GAP = 1.0 / 512
# Photoshop keeps at most 100 colour stops (psd_engine.MAX_GRADIENT_STOPS)
MAX_STOPS = 100
STATE_VERSION = 2


# ---------------------------------------------------------------------------------------------- colour

_LMS = np.array([[0.4122214708, 0.5363325363, 0.0514459929],
                 [0.2119034982, 0.6806995451, 0.1073969566],
                 [0.0883024619, 0.2817188376, 0.6299787005]])
_LAB = np.array([[0.2104542553, 0.7936177850, -0.0040720468],
                 [1.9779984951, -2.4285922050, 0.4505937099],
                 [0.0259040371, 0.7827717662, -0.8086757660]])
_LMS_INV = np.array([[4.0767416621, -3.3077115913, 0.2309699292],
                     [-1.2684380046, 2.6097574011, -0.3413193965],
                     [-0.0041960863, -0.7034186147, 1.7076147010]])
_LAB_INV = np.array([[1.0, 0.3963377774, 0.2158037573],
                     [1.0, -0.1055613458, -0.0638541728],
                     [1.0, -0.0894841775, -1.2914855480]])


def srgb_decode(v):
    v = np.asarray(v, dtype=np.float64)
    return np.where(v <= 0.04045, v / 12.92, ((np.maximum(v, 0.04045) + 0.055) / 1.055) ** 2.4)


def srgb_encode(v):
    v = np.maximum(np.asarray(v, dtype=np.float64), 0.0)
    return np.where(v <= 0.0031308, 12.92 * v, 1.055 * np.maximum(v, 0.0031308) ** (1 / 2.4) - 0.055)


def linear_to_oklab(rgb):
    lms = np.asarray(rgb, dtype=np.float64) @ _LMS.T
    return np.cbrt(lms) @ _LAB.T


def oklab_to_linear(lab):
    return (np.asarray(lab, dtype=np.float64) @ _LAB_INV.T) ** 3 @ _LMS_INV.T


def oklch_to_oklab(lch):
    lch = np.asarray(lch, dtype=np.float64)
    h = np.radians(lch[..., 2])
    return np.stack([lch[..., 0], lch[..., 1] * np.cos(h), lch[..., 1] * np.sin(h)], axis=-1)


def oklab_to_oklch(lab):
    lab = np.asarray(lab, dtype=np.float64)
    c = np.hypot(lab[..., 1], lab[..., 2])
    h = np.degrees(np.arctan2(lab[..., 2], lab[..., 1])) % 360.0
    return np.stack([lab[..., 0], c, h], axis=-1)


def _in_gamut(linear, eps=1e-6):
    return np.all((linear >= -eps) & (linear <= 1 + eps), axis=-1)


def gamut_map(lch, iterations=18):
    """Bring Oklch colours into sRGB by lowering chroma, keeping lightness and hue.

    Returns (oklab of the mapped colours, mask of the colours that were in gamut already).
    """
    lch = np.array(lch, dtype=np.float64, copy=True)
    lch[..., 0] = np.clip(lch[..., 0], 0.0, 1.0)
    lch[..., 1] = np.maximum(lch[..., 1], 0.0)
    inside = _in_gamut(oklab_to_linear(oklch_to_oklab(lch)))
    if not inside.all():
        out = ~inside
        lo = np.zeros(out.sum())
        hi = lch[out, 1].copy()
        sub = lch[out].copy()
        for _ in range(iterations):
            mid = (lo + hi) / 2
            sub[:, 1] = mid
            ok = _in_gamut(oklab_to_linear(oklch_to_oklab(sub)))
            lo = np.where(ok, mid, lo)
            hi = np.where(ok, hi, mid)
        lch[out, 1] = lo
    return oklch_to_oklab(lch), inside


def oklab_to_srgb(lab):
    """sRGB 0..1 (gamma encoded), clipped."""
    return np.clip(srgb_encode(np.clip(oklab_to_linear(lab), 0.0, 1.0)), 0.0, 1.0)


def lch_to_srgb(lch):
    """(sRGB 0..1 after gamut mapping, in-gamut mask)."""
    lab, inside = gamut_map(lch)
    return oklab_to_srgb(lab), inside


def srgb_to_lch(rgb):
    return oklab_to_oklch(linear_to_oklab(srgb_decode(rgb)))


# ---------------------------------------------------------------------------------------------- state

# Control points of these dimensions are kept inside their range, so the bezier (inside the hull of its control
# points) never leaves it either. Hue has no range, it wraps.
VALUE_LIMITS = {"L": (0.0, 1.0), "C": (0.0, VIEW_RANGES["C"][1]), "h": None}


def _straight_handles(y0, y1):
    return [1 / 3, (y1 - y0) / 3, 1 / 3, (y0 - y1) / 3]


def _dim_from(keys, values):
    values = [[float(a), float(b)] for a, b in values]
    return {
        "keys": [float(k) for k in keys],
        "values": values,
        "split": [abs(a - b) > 1e-9 for a, b in values],
        "handles": [_straight_handles(values[i][1], values[i + 1][0]) for i in range(len(keys) - 1)],
    }


def from_colors(keys, lch_pairs):
    """A state with straight segments through the given keys, the same keys in every dimension.

    lch_pairs: per key, (left LCh, right LCh); a dimension whose two sides differ is split there.
    """
    return {"version": STATE_VERSION,
            "dims": {dim: _dim_from(keys, [(left[d], right[d]) for left, right in lch_pairs])
                     for d, dim in enumerate(DIMENSIONS)}}


def simplify_dim(state, dim, tolerance):
    """Drop inner keys of a straight-segment dimension that the line between their neighbours passes within
    tolerance of (checked against every original key). Rebuilds straight handles."""
    d = state["dims"][dim]
    original = [(x, v[0], v[1]) for x, v in zip(d["keys"], d["values"])]
    keys, values, split = list(d["keys"]), [list(v) for v in d["values"]], list(d["split"])
    i = 1
    while i < len(keys) - 1:
        if split[i]:
            i += 1
            continue
        x0, x1 = keys[i - 1], keys[i + 1]
        y0, y1 = values[i - 1][1], values[i + 1][0]
        line = lambda x: y0 + (y1 - y0) * (x - x0) / (x1 - x0)
        if all(abs(line(x) - a) <= tolerance and abs(line(x) - b) <= tolerance for x, a, b in original if x0 < x < x1):
            del keys[i], values[i], split[i]
        else:
            i += 1
    state["dims"][dim] = _dim_from(keys, values)


def _unwrap_hues(lch_list, chroma_floor=0.02):
    """Pick hue values so the curve takes the short way between stops; greys borrow a neighbour's hue."""
    hues = [c[2] if c[1] > chroma_floor else None for c in lch_list]
    known = [i for i, h in enumerate(hues) if h is not None]
    if not known:
        return [(c[0], c[1], 0.0) for c in lch_list]
    for i in range(len(hues)):
        if hues[i] is None:
            nearest = min(known, key=lambda k: abs(k - i))
            hues[i] = hues[nearest]
    out = [hues[0]]
    for h in hues[1:]:
        prev = out[-1]
        out.append(h + 360.0 * round((prev - h) / 360.0))
    return [(c[0], c[1], h) for c, h in zip(lch_list, out)]


SIMPLIFY_TOLERANCE = {"L": 0.003, "C": 0.003, "h": 1.5}


def from_stops(stops):
    """A state from Photoshop stops ([location, midpoint, r, g, b], sRGB 0..1), straight between them.

    Photoshop's own interpolation between the stops isn't reproduced, this is a starting point to edit from.
    Stops sharing a location become one split key. Each dimension then drops the keys it doesn't need.
    """
    stops = sorted(stops, key=lambda s: s[0]) or [[0, 0.5, 0, 0, 0], [1, 0.5, 1, 1, 1]]
    lch = [tuple(srgb_to_lch(np.array(s[2:5], dtype=np.float64))) for s in stops]
    lch = _unwrap_hues(lch)
    groups = []                       # [location, first colour, last colour]
    for s, c in zip(stops, lch):
        loc = min(max(float(s[0]), 0.0), 1.0)
        if groups and abs(groups[-1][0] - loc) < 1e-6:
            groups[-1][2] = c
        else:
            groups.append([loc, c, c])
    if groups[0][0] > 0:
        groups.insert(0, [0.0, groups[0][1], groups[0][1]])
    if groups[-1][0] < 1:
        groups.append([1.0, groups[-1][2], groups[-1][2]])
    if len(groups) == 1:
        groups.append([1.0, groups[0][2], groups[0][2]])
    groups[0][0], groups[-1][0] = 0.0, 1.0
    state = from_colors([g[0] for g in groups], [(g[1], g[2]) for g in groups])
    for dim in DIMENSIONS:
        simplify_dim(state, dim, SIMPLIFY_TOLERANCE[dim])
    return state


def default_state():
    return from_colors([0.0, 1.0], [((0.0, 0.0, 0.0),) * 2, ((1.0, 0.0, 0.0),) * 2])


def migrate(state):
    """Version 1 kept one set of keys for all dimensions."""
    if isinstance(state, dict) and state.get("version") == 1:
        keys = state["keys"]
        return {"version": STATE_VERSION,
                "dims": {dim: {"keys": list(keys), **{k: state["dims"][dim][k] for k in ("values", "split", "handles")}}
                         for dim in DIMENSIONS}}
    return state


def validate(state):
    """The state, upgraded if it's an older version. Raises ValueError unless it's well formed."""
    state = migrate(state)
    if not isinstance(state, dict) or state.get("version") != STATE_VERSION:
        raise ValueError("Unknown gradient curve data")
    for dim in DIMENSIONS:
        d = state["dims"][dim]
        keys = d["keys"]
        n = len(keys)
        if n < 2 or keys[0] != 0.0 or keys[-1] != 1.0 or any(b <= a for a, b in zip(keys, keys[1:])):
            raise ValueError(f"Gradient curve {dim}: keys must run from 0 to 1 in increasing order")
        if len(d["values"]) != n or len(d["split"]) != n or len(d["handles"]) != n - 1:
            raise ValueError(f"Gradient curve {dim} doesn't match its keys")
    return state


def keys_of(state, dim):
    return state["dims"][dim]["keys"]


# ---------------------------------------------------------------------------------------------- bezier

def segment_points(state, dim, i):
    """The 4 control points (x, y) of segment i of a dimension, in absolute units."""
    d = state["dims"][dim]
    keys = d["keys"]
    x0, x1 = keys[i], keys[i + 1]
    w = x1 - x0
    y0, y1 = d["values"][i][1], d["values"][i + 1][0]
    odx, ody, idx, idy = d["handles"][i]
    odx = min(max(odx, 0.0), 1.0)
    idx = min(max(idx, 0.0), 1.0)
    return np.array([[x0, y0], [x0 + odx * w, y0 + ody], [x1 - idx * w, y1 + idy], [x1, y1]], dtype=np.float64)


def _bezier(p, u):
    u = np.asarray(u, dtype=np.float64)[..., None]
    a = 1 - u
    return a ** 3 * p[0] + 3 * a * a * u * p[1] + 3 * a * u * u * p[2] + u ** 3 * p[3]


_U = np.linspace(0.0, 1.0, 257)


def segment_polyline(state, dim, i, u=_U):
    return _bezier(segment_points(state, dim, i), u)


def _solve_u(p, x):
    """u at which the segment's x reaches x (x(u) is monotonic since the handles stay inside the segment)."""
    pts = _bezier(p, _U)
    return float(np.interp(x, pts[:, 0], _U))


def segment_at(state, dim, x):
    keys = state["dims"][dim]["keys"]
    return int(min(max(np.searchsorted(keys, x, side="right") - 1, 0), len(keys) - 2))


def evaluate_segment(state, dim, i, xs):
    """Values of segment i of a dimension at the given positions (inside the segment)."""
    pts = segment_polyline(state, dim, i)
    return np.interp(np.asarray(xs, dtype=np.float64), pts[:, 0], pts[:, 1])


def evaluate_dim(state, dim, xs):
    """Values of a dimension at positions 0..1. At a split key the right side wins (the left at 1.0)."""
    xs = np.clip(np.asarray(xs, dtype=np.float64), 0.0, 1.0)
    keys = np.array(state["dims"][dim]["keys"])
    seg = np.clip(np.searchsorted(keys, xs, side="right") - 1, 0, len(keys) - 2)
    out = np.empty(len(xs))
    for i in np.unique(seg):
        mask = seg == i
        out[mask] = evaluate_segment(state, dim, int(i), xs[mask])
    return out


def evaluate(state, xs):
    """(len(xs), 3) LCh at positions 0..1."""
    return np.stack([evaluate_dim(state, dim, xs) for dim in DIMENSIONS], axis=-1)


def key_index(state, dim, x, tolerance=1e-6):
    """Index of the dimension's key at x, or None."""
    keys = state["dims"][dim]["keys"]
    i = int(np.argmin(np.abs(np.array(keys) - x)))
    return i if abs(keys[i] - x) <= tolerance else None


def value_at(state, dim, x, side):
    """A dimension's value at x; on a key, its left (side 0) or right (side 1) value."""
    i = key_index(state, dim, x)
    if i is None:
        return float(evaluate_dim(state, dim, [x])[0])
    n = len(state["dims"][dim]["keys"])
    side = 1 if i == 0 else (0 if i == n - 1 else side)
    return state["dims"][dim]["values"][i][side]


def color_at(state, x, side):
    """LCh at x; where a dimension has a key, its left (side 0) or right (side 1) value."""
    return tuple(value_at(state, dim, x, side) for dim in DIMENSIONS)


def split_at(state, x):
    """Whether any dimension has a split key at x."""
    for dim in DIMENSIONS:
        i = key_index(state, dim, x)
        if i is not None and state["dims"][dim]["split"][i]:
            return True
    return False


# ---------------------------------------------------------------------------------------------- edits

def insert_key(state, dim, x):
    """Add a key at x to a dimension without changing its shape (de Casteljau).

    Returns the new key's index, or None if x is too close to an existing key.
    """
    d = state["dims"][dim]
    keys = d["keys"]
    if any(abs(k - x) < MIN_KEY_GAP for k in keys):
        return None
    i = segment_at(state, dim, x)
    x0, x1 = keys[i], keys[i + 1]
    p = segment_points(state, dim, i)
    u = _solve_u(p, x)
    a, b, c = p[0] + (p[1] - p[0]) * u, p[1] + (p[2] - p[1]) * u, p[2] + (p[3] - p[2]) * u
    dd, e = a + (b - a) * u, b + (c - b) * u
    f = dd + (e - dd) * u
    wl, wr = x - x0, x1 - x
    left = [(a[0] - x0) / wl, a[1] - p[0][1], (x - dd[0]) / wl, dd[1] - f[1]]
    right = [(e[0] - x) / wr, e[1] - f[1], (x1 - c[0]) / wr, c[1] - p[3][1]]
    d["handles"][i:i + 1] = [[float(v) for v in left], [float(v) for v in right]]
    d["values"].insert(i + 1, [float(f[1]), float(f[1])])
    d["split"].insert(i + 1, False)
    keys.insert(i + 1, float(x))
    return i + 1


def ensure_key(state, dim, x):
    """Index of the dimension's key at x, adding one if there's none (or the key that's in the way)."""
    i = key_index(state, dim, x)
    if i is not None:
        return i
    i = insert_key(state, dim, x)
    if i is None:
        keys = state["dims"][dim]["keys"]
        i = int(np.argmin(np.abs(np.array(keys) - x)))
    return i


def delete_key(state, dim, i):
    """Remove an inner key of a dimension, joining its two segments with the outer handles kept the same length."""
    d = state["dims"][dim]
    keys = d["keys"]
    if i <= 0 or i >= len(keys) - 1:
        return False
    x0, xm, x1 = keys[i - 1], keys[i], keys[i + 1]
    w_new = x1 - x0
    left, right = d["handles"][i - 1], d["handles"][i]
    merged = [min(left[0] * (xm - x0) / w_new, 1.0), left[1], min(right[2] * (x1 - xm) / w_new, 1.0), right[3]]
    d["handles"][i - 1:i + 1] = [merged]
    del d["values"][i]
    del d["split"][i]
    del keys[i]
    return True


def move_key(state, dim, i, x):
    """Move an inner key of a dimension, kept between its neighbours. Returns where it ended up."""
    keys = state["dims"][dim]["keys"]
    if i <= 0 or i >= len(keys) - 1:
        return keys[i]
    keys[i] = float(min(max(x, keys[i - 1] + MIN_KEY_GAP), keys[i + 1] - MIN_KEY_GAP))
    return keys[i]


def clamp_value(dim, value):
    limits = VALUE_LIMITS[dim]
    return value if limits is None else min(max(value, limits[0]), limits[1])


def set_value(state, dim, i, side, value):
    """Set one side of a key; both sides unless the key is split. side: 0 left, 1 right."""
    d = state["dims"][dim]
    value = float(clamp_value(dim, value))
    if d["split"][i]:
        d["values"][i][side] = value
    else:
        d["values"][i] = [value, value]


def set_split(state, dim, i, split):
    """Split a key into two points, or join them (the right side takes the left side's value)."""
    d = state["dims"][dim]
    d["split"][i] = bool(split)
    if not split:
        v = d["values"][i][0] if i > 0 else d["values"][i][1]
        d["values"][i] = [v, v]


def clamp_handles(state, dims=DIMENSIONS):
    """Pull control points of range-limited dimensions back inside their range."""
    for dim in dims:
        limits = VALUE_LIMITS[dim]
        if limits is None:
            continue
        d = state["dims"][dim]
        lo, hi = limits
        for i, h in enumerate(d["handles"]):
            y0, y1 = d["values"][i][1], d["values"][i + 1][0]
            h[1] = min(max(y0 + h[1], lo), hi) - y0
            h[3] = min(max(y1 + h[3], lo), hi) - y1


def smooth_key(state, dim, i):
    """Point a key's handles along the line through its neighbours (Catmull-Rom).

    Split sides, and the end keys, aim straight at their neighbour instead.
    """
    d = state["dims"][dim]
    keys, values, handles = d["keys"], d["values"], d["handles"]
    n = len(keys)
    if 0 < i < n - 1 and not d["split"][i]:
        slope = (values[i + 1][0] - values[i - 1][1]) / (keys[i + 1] - keys[i - 1])
        wl, wr = keys[i] - keys[i - 1], keys[i + 1] - keys[i]
        handles[i - 1][2:4] = [1 / 3, -slope * wl / 3]
        handles[i][0:2] = [1 / 3, slope * wr / 3]
    else:
        if i > 0:
            handles[i - 1][2:4] = [1 / 3, (values[i - 1][1] - values[i][0]) / 3]
        if i < n - 1:
            handles[i][0:2] = [1 / 3, (values[i + 1][0] - values[i][1]) / 3]
    clamp_handles(state, (dim,))


# ---------------------------------------------------------------------------------------------- fitting

FIT_SAMPLES = 1024


def union_keys(state):
    """Every dimension's keys, merged."""
    out = []
    for x in sorted(k for dim in DIMENSIONS for k in state["dims"][dim]["keys"]):
        if not out or x - out[-1] > 1e-9:
            out.append(x)
    return out


def min_stop_count(state):
    """Stops the keys alone take: one per key position, two where any dimension is split."""
    keys = union_keys(state)
    return len(keys) + sum(1 for x in keys[1:-1] if split_at(state, x))


def _render_linear(lab_a, lab_b, t):
    """Photoshop Perceptual with smoothness 0 and centred midpoints: straight lines in Oklab, clipped to sRGB."""
    lab = lab_a[None, :] + (lab_b - lab_a)[None, :] * t[:, None]
    return linear_to_oklab(np.clip(oklab_to_linear(lab), 0.0, 1.0))


def fit_stops(state, tolerance=0.003, max_stops=MAX_STOPS):
    """Photoshop stops that reproduce the curves when the gradient map uses Perceptual with smoothness 0.

    Every key position gets a stop (two at a split key, at the same location: a hard edge). Between them, stops
    are added where Photoshop's result would be furthest from the curve (in Oklab) until it is within tolerance
    everywhere, or the budget runs out, in which case the tolerance is relaxed. Returns (stops, max error), stops
    as [location, 0.5, r, g, b] with sRGB 0..1.
    """
    if min_stop_count(state) > max_stops:
        raise ValueError(f"The gradient's keys need {min_stop_count(state)} stops, Photoshop allows {max_stops}")
    keys = union_keys(state)
    # A fine grid, plus the 256 inputs an 8-bit gradient map sees so those are checked exactly
    grid = np.union1d(np.linspace(0.0, 1.0, FIT_SAMPLES + 1), np.arange(256) / 255.0)
    segments = []
    for a, b in zip(keys, keys[1:]):
        inner = grid[(grid > a) & (grid < b)]
        xs = np.concatenate([[a], inner, [b]])
        mid = (a + b) / 2
        lch = np.stack([evaluate_segment(state, dim, segment_at(state, dim, mid), xs) for dim in DIMENSIONS], axis=-1)
        lab, _ = gamut_map(lch)
        segments.append((xs, lab))

    while True:
        stops = []          # (location, lab)
        worst = 0.0
        for xs, lab in segments:
            # The segment's start stop, unless the previous segment already ended with the same colour
            if not stops or abs(stops[-1][0] - xs[0]) > 1e-9 or np.abs(stops[-1][1] - lab[0]).max() > 1e-6:
                stops.append((xs[0], lab[0]))
            chosen = {0, len(xs) - 1}
            pending = [(0, len(xs) - 1)]
            while pending:
                a, b = pending.pop()
                if b - a < 2:
                    continue
                t = (xs[a + 1:b] - xs[a]) / (xs[b] - xs[a])
                err = np.linalg.norm(_render_linear(lab[a], lab[b], t) - lab[a + 1:b], axis=1)
                k = int(np.argmax(err))
                if err[k] > tolerance:
                    m = a + 1 + k
                    chosen.add(m)
                    pending += [(a, m), (m, b)]
                else:
                    worst = max(worst, float(err[k]))
            for m in sorted(chosen)[1:]:
                stops.append((xs[m], lab[m]))
        if len(stops) <= max_stops:
            break
        tolerance *= 1.5

    out = []
    for loc, lab in stops:
        r, g, b = oklab_to_srgb(lab)
        out.append([float(loc), 0.5, float(r), float(g), float(b)])
    return out, worst


def to_gradient_settings(state, base=None, tolerance=0.003, max_stops=MAX_STOPS):
    """Settings in psd_engine._gradient_map_settings' format for the curves, keeping reversed / dithered of base."""
    stops, error = fit_stops(state, tolerance, max_stops)
    base = base or {}
    return {
        "method": "perceptual",
        "reversed": bool(base.get("reversed", False)),
        "dithered": bool(base.get("dithered", False)),
        "smoothness": 0.0,
        "stops": stops,
    }, error


def render_stops(stops, xs):
    """sRGB 0..1 of Perceptual / smoothness 0 stops at positions xs, as Photoshop draws them."""
    xs = np.clip(np.asarray(xs, dtype=np.float64), 0.0, 1.0)
    locs = np.array([s[0] for s in stops])
    labs = linear_to_oklab(srgb_decode(np.array([s[2:5] for s in stops])))
    k = np.clip(np.searchsorted(locs, xs, side="right") - 1, 0, len(stops) - 2)
    span = locs[k + 1] - locs[k]
    t = np.where(span > 0, np.clip((xs - locs[k]) / np.where(span > 0, span, 1.0), 0.0, 1.0), 0.0)
    return oklab_to_srgb(labs[k] + (labs[k + 1] - labs[k]) * t[:, None])


def copy_state(state):
    return copy.deepcopy(state)
