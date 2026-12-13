"""Blender side of the layer effects preview: bakes what node_ops composites live for Bevel & Emboss
(bevel_bake: shading maps) and Drop Shadow (shadow_bake: a matte).

A layer's effects come in parts, each one or two maps over a rectangle of the canvas:

    "in"         bevel highlight + shadow inside the layer's shape        2 channels
    "out"        the same outside it (Outer Bevel, Emboss, Pillow Emboss) 2 channels
    "shadow<i>"  the i-th drop shadow's matte                             1 channel

Parts live in canvas-sized, Non-Color, channel-packed "pages" ("BPSD Effects <psd> <n>"), RG or BA for a pair,
any one channel for a matte. EEVEE fails to compile a material that samples more textures than it has slots for
(snake2.psd, 3 bevels on 22 textures: 33/32), so parts share channels: any parts whose rectangles are apart (by
a pixel, for bilinear sampling) can. A part must then only be read inside its own rectangle. An "in" part is
read where the layer's coverage is above 0, which is inside it already; the others are multiplied by a window,
a test of the UV against the rectangle (node_ops). Window rectangles are values on nodes, so a part that grows
or shrinks in place doesn't rebuild the tree.

`prepare()` bakes what changed and packs everything into pages, rewriting only the pages whose contents changed.
A layer's cache keeps its last shape (8-bit), so a repaint re-bakes only around the pixels that changed
(fx_bake.update). The node tree stores the assignment (part -> page and channels) it was built with
(`bpsd_bevel_assign`); `refresh_effects()` re-runs prepare after a change and rebuilds the tree only when the
assignment moved.

Refreshes happen when the node tree is built or its values updated (which covers syncs and reloads), and from
`bevel_watcher`, a timer that follows paint strokes: see there. Pages go into the .blend when it is saved
(packing a page is a PNG encode, far too slow to do after every stroke).
"""

import json
import os
import time
import zlib

import bpy
import numpy as np
from bpy.app.handlers import persistent

from . import bevel_bake, layer_effects, shadow_bake, ui_ops

# The bevel_ names are kept: pages, trees and nodes in saved .blend files carry them
PAGE_TAG = "bpsd_bevel_page"
PAGE_SIG = "bpsd_bevel_sig"          # what the page's pixels hold now
PACKED_SIG = "bpsd_bevel_packed"     # what its packed copy in the .blend holds
NODE_TAG = "bpsd_bevel"              # on the page texture nodes
WINDOW_TAG = "bpsd_fx_window"        # on window nodes: "<layer key>:<part>"
ASSIGN_KEY = "bpsd_bevel_assign"
# Layer kinds whose pixels the effects are computed from. Groups would need their merged shape.
FX_LAYER_TYPES = {'LAYER', 'SMART'}
OUTSIDE_STYLES = {"outer_bevel", "emboss", "pillow_emboss"}
CHANNELS = "RGBA"
PAIRS = ("RG", "BA")


# --- which effects are drawn ---------------------------------------------------------

def _drawable(item):
    """The layer's effects if the preview can draw any of them: not on groups (they need the merged shape) or
    clipped layers (where Photoshop draws those was not measured), not when Photoshop hides them all."""
    if item.layer_type not in FX_LAYER_TYPES or item.is_clipping_mask:
        return None
    effects = item.get_effects()
    if not effects or not effects.get("visible", True):
        return None
    return effects


def bevel_settings(props, item):
    """(bevel, angle, altitude, scale) of the layer's first Bevel & Emboss the preview draws, else None."""
    effects = _drawable(item)
    for effect in (effects or {}).get("effects", []):
        if effect.get("kind") != "bevel_emboss" or effect.get("style") == "stroke_emboss":
            continue
        if effect.get("use_global_light", False):
            angle, altitude = props.global_light_angle, props.global_light_altitude
        else:
            angle, altitude = effect.get("angle", 120.0), effect.get("altitude", 30.0)
        return effect, float(angle), float(altitude), float(effects.get("scale", 1.0))
    return None


def shadow_settings(props, item):
    """[(drop shadow, angle, scale)] of the layer's drop shadows, in descriptor order (the first is drawn on
    top). Decoded by name even when the layer's effects were stored as raw descriptor values."""
    effects = _drawable(item)
    out = []
    for effect in (effects or {}).get("effects", []):
        if effect.get("kind") != "drop_shadow":
            continue
        effect = layer_effects.named(effect)
        angle = props.global_light_angle if effect.get("use_global_light", False) else effect.get("angle", 120.0)
        out.append((effect, float(angle), float(effects.get("scale", 1.0))))
    return out


def drawn_effects(props, item):
    """[(effect id, bake module, bake args)] the preview draws for the layer: "bevel", "shadow0", ..."""
    out = []
    bevel = bevel_settings(props, item)
    if bevel is not None:
        out.append(("bevel", bevel_bake, bevel))
    for i, shadow in enumerate(shadow_settings(props, item)):
        out.append((f"shadow{i}", shadow_bake, shadow))
    return out


def drawn_effect_dicts(props, item):
    """The effect dicts (as get_effects lists them) that the preview draws, for the sidebar."""
    effects = _drawable(item)
    if effects is None:
        return []
    bevel = bevel_settings(props, item)
    return [e for e in effects.get("effects", [])
            if (bevel is not None and e == bevel[0]) or e.get("kind") == "drop_shadow"]


def has_effects(props, item):
    return bool(drawn_effects(props, item))


def layer_key(item):
    return str(item.layer_id) if item.layer_id > 0 else f"#{item.name}"


# --- baking ----------------------------------------------------------------------------

class _Fx:
    """One effect's bake: its maps within rect."""
    __slots__ = ("settings", "rect", "maps", "fitted")

    def __init__(self, settings, rect, maps, fitted):
        self.settings = settings
        self.rect = rect
        self.maps = maps
        # False after a live update, which only ever grows rect; the next settled refresh fits it again
        self.fitted = fitted


class _Layer:
    """A layer's baked effects and its shape as last read (8-bit, rows top to bottom)."""
    __slots__ = ("q", "digest", "canvas", "fx")

    def __init__(self, q, fx):
        self.q = q
        self.digest = f"{zlib.crc32(q):08x}"
        self.canvas = q.shape
        self.fx = fx        # {effect id: _Fx}


# (psd path, layer key) -> _Layer
_cache = {}

# Pixel buffers reused between the live updates of a stroke, by purpose (a 4k canvas is 256 MB of float32 per
# read, slow to allocate every tick). Dropped whenever no stroke is going on.
_buffers = {}


def _buffer(name, n):
    buf = _buffers.get(name)
    if buf is None or buf.size != n:
        buf = _buffers[name] = np.empty(n, np.float32)
    return buf


def _shape(props, index, item):
    """The layer's coverage, rows top to bottom (alpha x enabled mask), or None if its pixels aren't loaded.

    Safe mid-stroke: it only reads the image the stroke paints into.
    """
    img = ui_ops.find_loaded_image(props.active_psd_path, index, False, item.layer_id)
    if img is None or img.size[0] == 0:
        return None
    w, h = img.size
    px = _buffer("layer", w * h * 4)
    img.pixels.foreach_get(px)
    shape = np.array(px[3::4].reshape(h, w)[::-1], dtype=np.float32)
    if item.has_mask and item.mask_enabled:
        mask = ui_ops.find_loaded_image(props.active_psd_path, index, True, item.layer_id)
        if mask is not None and tuple(mask.size) == (w, h) and not (item.mask_blank and not mask.is_dirty):
            # Its own buffer: shape must not be a view of the one the mask is read into
            mpx = _buffer("mask", w * h * 4)
            mask.pixels.foreach_get(mpx)
            shape *= mpx[0::4].reshape(h, w)[::-1]
    return shape


def _quantize(shape):
    t = np.clip(shape, 0.0, 1.0)
    t *= 255.0
    t += 0.5
    return t.astype(np.uint8)


def _settings_digest(args):
    return f"{zlib.crc32(json.dumps(list(args), sort_keys=True).encode()):08x}"


def _baked(props, index, item, drawn, reread, live=False):
    """The layer's cache entry, baking what changed. With reread False an entry whose effects all have the same
    settings is trusted without reading the layer's pixels. live (mid-stroke) keeps bake rectangles from
    shrinking, so the layer keeps its place in the pages."""
    ck = (props.active_psd_path, layer_key(item))
    hit = _cache.get(ck)
    wanted = {fx_id: (module, args, _settings_digest(args)) for fx_id, module, args in drawn}
    same_settings = (hit is not None and set(hit.fx) == set(wanted)
                     and all(hit.fx[k].settings == wanted[k][2] for k in wanted))
    if same_settings and not reread:
        return hit
    if live and not reread:
        # Not baked yet, or its settings changed: a full bake can wait for the end of the stroke
        return None
    shape = _shape(props, index, item)
    if shape is None:
        return None
    q = _quantize(shape)
    same_canvas = hit is not None and hit.canvas == q.shape
    changed = (q != hit.q) if same_canvas else None
    any_changed = changed is not None and bool(changed.any())

    fx, done = {}, []
    t0 = time.perf_counter()
    for fx_id, (module, args, settings) in wanted.items():
        old = hit.fx.get(fx_id) if same_canvas else None
        if old is not None and old.settings == settings:
            if not any_changed:
                if live or old.fitted:
                    fx[fx_id] = old
                    continue
                rect, maps = module.fit(shape, *args, old.rect, old.maps)
            else:
                rect, maps = module.bake_update(shape, *args, old.rect, old.maps, changed, grow_only=live)
                done.append(fx_id)
        else:
            rect, maps = module.bake_crop(shape, *args)
            done.append(fx_id)
        fx[fx_id] = _Fx(settings, rect, maps, fitted=not live)
    if same_settings and not any_changed and all(fx[k] is hit.fx[k] for k in fx):
        return hit
    dt = time.perf_counter() - t0
    if done and (not live or dt > 0.05):
        how = f"Updated ({int(changed.sum())} px changed)" if any_changed else "Baked"
        print(f"BPSD: {how} the effects ({', '.join(done)}) of '{item.name}' in {dt:.3f}s")
    entry = _Layer(q, fx)
    _cache[ck] = entry
    return entry


def _collect(props, reread, live=False):
    """([(item, layer entry, drawn)], keys of the layers whose entry changed)."""
    entries, changed = [], set()
    for i, item in enumerate(props.layer_list):
        drawn = drawn_effects(props, item)
        if not drawn:
            continue
        key = layer_key(item)
        before = _cache.get((props.active_psd_path, key))
        baked = _baked(props, i, item, drawn, reread is None or i in reread, live)
        if baked is not before:
            changed.add(key)
        if baked is not None:
            entries.append((item, baked, drawn))
    return entries, changed


# --- pages -----------------------------------------------------------------------------

def _apart(a, b, gap=1):
    return a[1] + gap <= b[0] or b[1] + gap <= a[0] or a[3] + gap <= b[2] or b[3] + gap <= a[2]


def _place(pages, rect, width):
    """First (page, channels) whose channels can all take rect; adds a page when none can. width 1 or 2."""
    options = PAIRS if width == 2 else tuple(CHANNELS)
    for p, page in enumerate(pages):
        for chans in options:
            if all(_apart(rect, r) for c in chans for r in page[c]):
                for c in chans:
                    page[c].append(rect)
                return p, chans
    pages.append({c: [] for c in CHANNELS})
    for c in options[0]:
        pages[-1][c].append(rect)
    return len(pages) - 1, options[0]


def page_name(props, page):
    return f"BPSD Effects {os.path.basename(props.active_psd_path)} {page + 1}"


def _parts(drawn, entry):
    """[(part, maps, windowed)] of a layer's baked effects."""
    out = []
    for fx_id, _, args in drawn:
        b = entry.fx.get(fx_id)
        if b is None or b.rect is None:
            continue
        if fx_id == "bevel":
            out.append(("in", b.rect, b.maps[0:2], False))
            if args[0].get("style") in OUTSIDE_STYLES:
                out.append(("out", b.rect, b.maps[2:4], True))
        else:
            out.append((fx_id, b.rect, b.maps[0:1], True))
    return out


class Layout:
    """Where every part went.

    assign:   {layer key: {part: [page image, channels]}}, what the tree is built from
    windows:  {layer key: {part: [u0, v0, u1, v1]}}, the windowed parts' rectangles in UV
    contents: {page: [(channels, rect, maps, tag, canvas, layer key)]}
    """

    def __init__(self):
        self.assign, self.windows, self.contents = {}, {}, {}

    def assign_json(self):
        return json.dumps(self.assign, sort_keys=True)


def _layout(props, entries):
    pages, L = [], Layout()
    for item, entry, drawn in entries:
        key = layer_key(item)
        H, W = entry.canvas
        for part, rect, maps, windowed in _parts(drawn, entry):
            p, chans = _place(pages, rect, len(maps))
            L.assign.setdefault(key, {})[part] = [page_name(props, p), chans]
            if windowed:
                y0, y1, x0, x1 = rect
                L.windows.setdefault(key, {})[part] = [x0 / W, 1.0 - y1 / H, x1 / W, 1.0 - y0 / H]
            settings = entry.fx["bevel" if part in ("in", "out") else part].settings
            L.contents.setdefault(p, []).append(
                (chans, rect, maps, f"{key}:{part}:{entry.digest}:{settings}", entry.canvas, key))
    return L


def prepare(props, reread=None):
    """Bake and pack every effect the preview draws; returns the Layout.

    reread: layer indices whose pixels to read again; None reads all, an empty set trusts the cache.
    """
    entries, _ = _collect(props, reread)
    L = _layout(props, entries)
    for p, members in L.contents.items():
        _write_page(props, p, members)
    return L


def _page_sig(members):
    return "|".join(sorted(f"{chans}:{rect}:{tag}" for chans, rect, _, tag, _, _ in members))


def _put(px, chans, rect, maps):
    """Write a part's maps into a page's pixels (h, w, 4), whose rows run bottom to top like Blender's."""
    h = px.shape[0]
    y0, y1, x0, x1 = rect
    for c, m in zip(chans, maps):
        px[h - y1:h - y0, x0:x1, CHANNELS.index(c)] = m[::-1]


def _write_page(props, p, members):
    name = page_name(props, p)
    sig = _page_sig(members)
    h, w = members[0][4]
    img = bpy.data.images.get(name)
    if img is not None and img.get(PAGE_SIG) == sig and tuple(img.size) == (w, h):
        return img
    px = np.zeros((h, w, 4), np.float32)
    for chans, rect, maps, _, _, _ in members:
        _put(px, chans, rect, maps)

    if img is None:
        img = bpy.data.images.new(name, width=w, height=h, alpha=True)
    elif tuple(img.size) != (w, h):
        img.scale(w, h)
    img.alpha_mode = 'CHANNEL_PACKED'
    ui_ops._set_colorspace(img, 'Non-Color')
    img.pixels.foreach_set(px.ravel())
    img[PAGE_SIG] = sig
    img[PAGE_TAG] = True
    img["psd_path"] = props.active_psd_path
    return img


def _patch_page(props, p, members, keys):
    """Rewrite only the parts of the given layers in a page that has the right layout already."""
    img = bpy.data.images.get(page_name(props, p))
    h, w = members[0][4]
    if img is None or tuple(img.size) != (w, h):
        return
    buf = _buffer("page", w * h * 4)
    img.pixels.foreach_get(buf)
    px = buf.reshape(h, w, 4)
    for chans, rect, maps, _, _, key in members:
        # Mid-stroke rectangles only grow, so this covers whatever the part held before
        if key in keys:
            _put(px, chans, rect, maps)
    img.pixels.foreach_set(buf)
    img[PAGE_SIG] = _page_sig(members)


def set_windows(ng, windows):
    """Write the windowed parts' rectangles into the tree's window nodes."""
    for node in ng.nodes:
        tag = node.get(WINDOW_TAG)
        if not tag:
            continue
        key, _, part = tag.rpartition(":")
        uv = windows.get(key, {}).get(part)
        if uv is None:
            continue
        for name, value in zip(("Min U", "Min V", "Max U", "Max V"), uv):
            sock = node.inputs.get(name)
            if sock is not None and sock.default_value != value:
                sock.default_value = value


def drop_unused_pages(props, L):
    """Remove the active PSD's pages that the layout no longer uses and nothing else does."""
    used = {page_name(props, p) for p in L.contents}
    for img in list(bpy.data.images):
        if (img.get(PAGE_TAG) and img.get("psd_path") == props.active_psd_path and img.name not in used
                and img.users == 0):
            bpy.data.images.remove(img)


def refresh_effects(props, ng, only=None):
    """Re-bake effects whose layer shape or settings changed; rebuild the tree if parts had to move.

    only: layer indices to re-read; None for all.
    """
    if ng is None or ASSIGN_KEY not in ng:
        return
    L = prepare(props, only)
    if L.assign_json() != ng[ASSIGN_KEY]:
        from . import node_ops
        node_ops.build_psd_tree(ng, props, layout=L)
    else:
        set_windows(ng, L.windows)


refresh_bevels = refresh_effects


def live_refresh(props, ng, indices):
    """Mid-stroke update of the given layers' effects. Only rewrites their parts in the pages (and their
    windows); if a part had to move to another page or channel, nothing is written and the refresh at the end
    of the stroke moves it (rebuilding the tree, which must not happen mid-stroke). Returns True if a page
    changed."""
    if ng is None or ASSIGN_KEY not in ng:
        return False
    entries, changed = _collect(props, indices, live=True)
    if not changed:
        return False
    L = _layout(props, entries)
    if L.assign_json() != ng[ASSIGN_KEY]:
        return False
    wrote = False
    for p, members in L.contents.items():
        if any(key in changed for *_, key in members):
            _patch_page(props, p, members, changed)
            wrote = True
    set_windows(ng, L.windows)
    return wrote


# --- following paint strokes -------------------------------------------------------
#
# A paint stroke (PAINT_OT_image_paint) is not a registered operator: it never shows up in wm.operators, and the
# image stays dirty from the first stroke to the next save, so neither tells strokes apart. What does: the stroke
# is a modal operator for as long as the button is held. While anything is in paint mode the watcher polls for
# that every FAST seconds: mid-stroke it updates the painted layer's effects live (when props.bevel_live is on,
# throttled to a share of the time), and when the stroke ends it refreshes the painted layers. A probe re-reads
# the paint target now and then in case a stroke was too short to be seen.

FAST = 0.02          # poll interval while in paint mode
IDLE = 0.5
SCAN = 0.5           # dirty-state and operator check, as before strokes were followed
PROBE = 1.5          # re-read of a dirty paint target, for strokes shorter than FAST
LIVE_MIN = 0.1       # live updates at most this often...
LIVE_SHARE = 0.25    # ...and taking at most this share of the time


class _W:
    stroke = False
    targets = set()
    last_live = 0.0
    live_cost = 0.0
    last_scan = 0.0
    last_probe = 0.0
    last_op = 0


_dirty = {}
_check_all = [False]


def request_refresh():
    """Have the watcher re-check every layer with effects (after undo/redo, which changes pixels without an operator
    landing in the redo list)."""
    _check_all[0] = True


def _last_operator_pointer(wm):
    try:
        return wm.operators[-1].as_pointer() if len(wm.operators) else 0
    except (AttributeError, IndexError, ReferenceError):
        return 0


def _paint_images(context):
    """Names of the images a paint stroke could be drawing into, and whether anything is in a paint mode."""
    names, painting = set(), False
    ts = context.scene.tool_settings.image_paint
    for window in context.window_manager.windows:
        obj = window.view_layer.objects.active if window.view_layer else None
        if obj is not None and obj.mode == 'TEXTURE_PAINT':
            painting = True
            if ts.mode == 'IMAGE':
                if ts.canvas:
                    names.add(ts.canvas.name)
            else:
                mat = obj.active_material
                if mat is not None and 0 <= mat.paint_active_slot < len(mat.texture_paint_images):
                    names.add(mat.texture_paint_images[mat.paint_active_slot].name)
        screen = window.screen
        for area in (screen.areas if screen else ()):
            if area.type == 'IMAGE_EDITOR':
                space = area.spaces.active
                if space.mode == 'PAINT':
                    painting = True
                    if space.image:
                        names.add(space.image.name)
    return names, painting


def _paint_targets(props, names):
    """Indices of the layers with previewed effects whose image or mask is one of the named images."""
    out = set()
    for name in names:
        img = bpy.data.images.get(name)
        if img is None or img.get("psd_path") != props.active_psd_path or img.get("bpsd_is_temp"):
            continue
        layer_id = img.get("psd_layer_id", 0)
        index = None
        if layer_id > 0:
            index = next((i for i, item in enumerate(props.layer_list) if item.layer_id == layer_id), None)
        elif 0 <= img.get("psd_layer_index", -1) < len(props.layer_list):
            index = img["psd_layer_index"]
        if index is not None and has_effects(props, props.layer_list[index]):
            out.add(index)
    return out


def _layer_dirty(props, index):
    item = props.layer_list[index]
    return any(img is not None and img.is_dirty
               for img in (ui_ops.find_loaded_image(props.active_psd_path, index, m, item.layer_id)
                           for m in (False, True)))


def bevel_watcher():
    try:
        return _watch()
    except Exception as e:
        _W.stroke = False
        print(f"BPSD: Layer effects refresh failed: {e}")
        return IDLE


def _watch():
    context = bpy.context
    scene = getattr(context, "scene", None)
    wm = context.window_manager
    if scene is None or wm is None:
        return IDLE
    props = scene.bpsd_props
    if not props.active_psd_path:
        return IDLE
    ng = bpy.data.node_groups.get(ui_ops.get_psd_group_name(props.active_psd_path))
    if ng is None or ng.get(ASSIGN_KEY, "{}") == "{}":
        _W.stroke = False
        return 1.0

    now = time.perf_counter()
    if ui_ops.paint_stroke_active():
        if not _W.stroke:
            _W.stroke = True
            _W.targets = _paint_targets(props, _paint_images(context)[0])
            _W.last_live = now
        if props.bevel_live and _W.targets and now - _W.last_live >= max(LIVE_MIN, _W.live_cost / LIVE_SHARE):
            live_refresh(props, ng, _W.targets)
            _W.last_live = time.perf_counter()
            _W.live_cost = _W.last_live - now
        return FAST

    candidates = set()
    if _W.stroke:
        # A stroke just ended: refresh what it painted, now rather than at the next scan
        _W.stroke = False
        candidates |= _W.targets
        if not _W.targets:
            # Painted something the watcher couldn't name: any layer with effects and unsaved paint
            candidates |= {i for i, item in enumerate(props.layer_list)
                           if item.layer_type in FX_LAYER_TYPES and item.effects and _layer_dirty(props, i)}
        _W.targets = set()
        _W.last_probe = now

    names, painting = _paint_images(context)
    if painting and now - _W.last_probe >= PROBE:
        _W.last_probe = now
        candidates |= {i for i in _paint_targets(props, names) if _layer_dirty(props, i)}

    if now - _W.last_scan >= SCAN:
        _W.last_scan = now
        # A new operator in the redo list (a fill, an image operator...) re-checks the layers with effects and
        # unsaved edits; a change of dirty state (saved, reloaded, first stroke) re-checks that layer.
        op = _last_operator_pointer(wm)
        op_changed = op != _W.last_op
        _W.last_op = op
        for i, item in enumerate(props.layer_list):
            if item.layer_type not in FX_LAYER_TYPES or not item.effects:
                continue
            for is_mask in (False, True):
                img = ui_ops.find_loaded_image(props.active_psd_path, i, is_mask, item.layer_id)
                if img is None:
                    continue
                if _dirty.get(img.name) != img.is_dirty or (op_changed and img.is_dirty):
                    candidates.add(i)
                _dirty[img.name] = img.is_dirty

    if _check_all[0]:
        _check_all[0] = False
        candidates = None
    if candidates is None or candidates:
        refresh_effects(props, ng, candidates)
    _buffers.clear()
    return FAST if painting else IDLE


# --- saving -------------------------------------------------------------------------

@persistent
def _pack_pages(*_args):
    """Before a save: pack the pages painted since they were last packed."""
    for img in bpy.data.images:
        if img.get(PAGE_TAG) and img.is_dirty:
            try:
                img.pack()
                img[PACKED_SIG] = img.get(PAGE_SIG, "")
            except Exception as e:
                print(f"BPSD: Could not pack {img.name}: {e}")


@persistent
def _sync_page_sigs(*_args):
    """After loading a .blend: a page holds what was packed, which an autosave may have caught out of date."""
    _W.stroke = False
    _W.targets = set()
    for img in bpy.data.images:
        if img.get(PAGE_TAG):
            if PACKED_SIG in img and img.packed_file is not None:
                img[PAGE_SIG] = img[PACKED_SIG]
            elif PAGE_SIG in img:
                del img[PAGE_SIG]


def register():
    if not bpy.app.timers.is_registered(bevel_watcher):
        bpy.app.timers.register(bevel_watcher, first_interval=1.0, persistent=True)
    if _pack_pages not in bpy.app.handlers.save_pre:
        bpy.app.handlers.save_pre.append(_pack_pages)
    if _sync_page_sigs not in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.append(_sync_page_sigs)


def unregister():
    if bpy.app.timers.is_registered(bevel_watcher):
        bpy.app.timers.unregister(bevel_watcher)
    if _pack_pages in bpy.app.handlers.save_pre:
        bpy.app.handlers.save_pre.remove(_pack_pages)
    if _sync_page_sigs in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(_sync_page_sigs)
