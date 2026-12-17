"""What the layer effect bakes (bevel_bake, shadow_bake) share: where an effect's maps can be non-zero, and
re-baking only around the pixels that changed. numpy only.

An effect resolves its settings into a params object with:

    empty       True when there is nothing to draw
    n_maps      how many float32 maps it bakes
    offset      (dy, dx): the maps are the effect computed in the shape's frame, then moved by this
    margin      how far past the shape (before the offset) a map can be non-zero
    reach       how far from p - offset a map pixel at p looks at the shape
    window(alpha, out, pad)
                the maps over out = (y0, y1, x0, x1), map coordinates, computed from alpha within pad of
                out - offset (zero beyond the canvas). Exact when pad >= reach, or when everything within pad of
                the window's edge is empty.

Rectangles are (y0, y1, x0, x1), rows top to bottom like the shape arrays.
"""

import numpy as np


def span(mask):
    """(first, last + 1) of the True entries of a 1D mask, or None."""
    idx = np.flatnonzero(mask)
    return (int(idx[0]), int(idx[-1]) + 1) if idx.size else None


def union(a, b):
    return min(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), max(a[3], b[3])


def clip_rect(r, shape):
    H, W = shape
    return max(r[0], 0), min(r[1], H), max(r[2], 0), min(r[3], W)


def moved(r, offset, grow=0):
    dy, dx = offset
    return r[0] - grow + dy, r[1] + grow + dy, r[2] - grow + dx, r[3] + grow + dx


def shape_rect(alpha, margin, offset=(0, 0)):
    """The shape's bounding box (alpha > 0) grown by margin, moved by offset and clipped to the canvas; None if
    the shape is empty or ends up off the canvas."""
    ys = span((alpha > 0).any(axis=1))
    if ys is None:
        return None
    xs = span((alpha[ys[0]:ys[1]] > 0).any(axis=0))
    r = clip_rect(moved((ys[0], ys[1], xs[0], xs[1]), offset, margin), alpha.shape)
    return r if r[0] < r[1] and r[2] < r[3] else None


def source_window(alpha, out, pad, offset=(0, 0)):
    """alpha over out - offset grown by pad, as float64, zero (transparent) beyond the canvas."""
    H, W = alpha.shape
    wy0, wy1, wx0, wx1 = moved(out, (-offset[0], -offset[1]), pad)
    a = np.zeros((wy1 - wy0, wx1 - wx0), np.float64)
    cy0, cy1, cx0, cx1 = max(wy0, 0), min(wy1, H), max(wx0, 0), min(wx1, W)
    if cy0 < cy1 and cx0 < cx1:
        a[cy0 - wy0:cy1 - wy0, cx0 - wx0:cx1 - wx0] = alpha[cy0:cy1, cx0:cx1]
    return a


def change_boxes(changed, reach, band=128):
    """Boxes (y0, y1, x0, x1) covering every True pixel of changed, few and tight enough to re-bake cheaply.

    Rows go in bands; in each band, changed columns closer than 2 reach join one box (their windows would
    overlap anyway). Boxes then merge while the merged window costs no more than the two apart.
    """
    H, W = changed.shape
    rows = changed.any(axis=1)
    boxes = []
    for b0 in range(0, H, band):
        b1 = min(b0 + band, H)
        if not rows[b0:b1].any():
            continue
        sub = changed[b0:b1]
        cols = np.flatnonzero(sub.any(axis=0))
        cuts = np.flatnonzero(np.diff(cols) > 2 * reach)
        for c0, c1 in zip(np.r_[cols[0], cols[cuts + 1]], np.r_[cols[cuts], cols[-1]] + 1):
            rr = span(sub[:, c0:c1].any(axis=1))
            boxes.append((b0 + rr[0], b0 + rr[1], int(c0), int(c1)))

    def cost(b):
        return (b[1] - b[0] + 4 * reach) * (b[3] - b[2] + 4 * reach)

    merged = True
    while merged and len(boxes) > 1:
        merged = False
        for i in range(len(boxes)):
            for j in range(i + 1, len(boxes)):
                u = union(boxes[i], boxes[j])
                if cost(u) <= cost(boxes[i]) + cost(boxes[j]):
                    boxes[i] = u
                    del boxes[j]
                    merged = True
                    break
            if merged:
                break
    return boxes


def _pad(P):
    """Padding for a window over the effect's whole rectangle. margin is enough: the shape is at least that far
    from the padded border, so the filters only see flat, empty field there; and reach always is. The smaller
    one (a glow whose contour lifts empty field has a margin of "everywhere")."""
    return min(max(P.margin, 0), max(P.reach, 0))


def crop(alpha, P):
    """(rect, maps): the effect's maps over the only region where they can be non-zero, (None, None) when there
    is nothing to draw. Outside rect every map is 0."""
    alpha = np.asarray(alpha)
    if P.empty:
        return None, None
    rect = shape_rect(alpha, P.margin, P.offset)
    if rect is None:
        return None, None
    return rect, P.window(alpha, rect, _pad(P))


def update(alpha, P, rect, maps, changed, grow_only=False):
    """crop()'s (rect, maps) for alpha, given those of an earlier shape and where it changed since.

    Only windows around the changed pixels are baked again; the rest is kept. changed: bool array shaped like
    alpha. grow_only keeps rect at least as large as before (so a layer keeps its place in the shared bake
    pages while it is painted); otherwise rect fits the new shape.
    """
    alpha = np.asarray(alpha)
    if P.empty:
        return None, None
    boxes = change_boxes(changed, P.reach)
    if not boxes:
        return rect, maps
    if grow_only:
        new_rect = rect
        for box in boxes:
            r = clip_rect(moved(box, P.offset, P.margin), alpha.shape)
            if r[0] < r[1] and r[2] < r[3]:
                new_rect = r if new_rect is None else union(new_rect, r)
    else:
        new_rect = shape_rect(alpha, P.margin, P.offset)
    if new_rect is None:
        return None, None

    # A window costs (box + 2 reach)^2; past about half a full bake, bake it all
    work = sum((y1 - y0 + 4 * P.reach) * (x1 - x0 + 4 * P.reach) for y0, y1, x0, x1 in boxes)
    full = (new_rect[1] - new_rect[0] + 2 * P.margin) * (new_rect[3] - new_rect[2] + 2 * P.margin)
    if rect is None or maps is None or work > 0.5 * full:
        return new_rect, P.window(alpha, new_rect, P.reach if grow_only else _pad(P))

    ny0, ny1, nx0, nx1 = new_rect
    out_maps = [np.zeros((ny1 - ny0, nx1 - nx0), np.float32) for _ in range(P.n_maps)]
    # Keep what is still in the rectangle
    oy0, oy1, ox0, ox1 = rect
    iy0, iy1, ix0, ix1 = max(oy0, ny0), min(oy1, ny1), max(ox0, nx0), min(ox1, nx1)
    if iy0 < iy1 and ix0 < ix1:
        for dst, src in zip(out_maps, maps):
            dst[iy0 - ny0:iy1 - ny0, ix0 - nx0:ix1 - nx0] = src[iy0 - oy0:iy1 - oy0, ix0 - ox0:ix1 - ox0]
    # Re-bake every pixel within reach of a change
    for box in boxes:
        y0, y1, x0, x1 = moved(box, P.offset, P.reach)
        out = (max(y0, ny0), min(y1, ny1), max(x0, nx0), min(x1, nx1))
        if out[0] >= out[1] or out[2] >= out[3]:
            continue
        for dst, src in zip(out_maps, P.window(alpha, out, P.reach)):
            dst[out[0] - ny0:out[1] - ny0, out[2] - nx0:out[3] - nx0] = src
    return new_rect, out_maps


def fit(alpha, P, rect, maps):
    """(rect, maps) after grow_only updates, cropped to the rectangle crop() would use for alpha."""
    alpha = np.asarray(alpha)
    if P.empty:
        return None, None
    new = shape_rect(alpha, P.margin, P.offset)
    if new is None or rect is None or maps is None:
        return new, (None if new is None else P.window(alpha, new, _pad(P)))
    if new == tuple(rect):
        return rect, maps
    oy0, oy1, ox0, ox1 = rect
    ny0, ny1, nx0, nx1 = new
    if ny0 < oy0 or ny1 > oy1 or nx0 < ox0 or nx1 > ox1:
        return new, P.window(alpha, new, _pad(P))
    return new, [m[ny0 - oy0:ny1 - oy0, nx0 - ox0:nx1 - ox0].copy() for m in maps]


def full(alpha, P):
    """The maps over the whole canvas (for tests and one-off use)."""
    H, W = np.shape(alpha)
    out = [np.zeros((H, W), np.float32) for _ in range(max(P.n_maps, 0))]
    rect, maps = crop(alpha, P)
    if rect is not None:
        y0, y1, x0, x1 = rect
        for m, c in zip(out, maps):
            m[y0:y1, x0:x1] = c
    return out
