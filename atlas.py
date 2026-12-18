"""Layers sampled from UDIM images, past the GPU's per-material texture limit (node_ops.texture_limit).

A material can sample only so many images (30 under OpenGL on most desktop GPUs); past that it draws pink. A tiled
(UDIM) image is one texture array however many tiles it holds - two samplers, the array and its tile map - so when a
stack needs more, node_ops samples the layers it can spare from two of them instead: an sRGB "atlas" for colour and
a Non-Color one for masks, a tile per layer, each layer's UV moved onto its tile. Which layers go there is
node_ops' plan (ATLAS_KEY on the PSD node group: {ident: kind}); this module keeps the atlases in step with it.
Plans and tiles go by ident() - layer id and kind - not image name: a stack edit renames images (their names carry
the layer's index), and by name every layer would have looked new, been built direct and been written again.

Tiles are files: Python can't write a tile's pixels (Image.pixels only reaches the first tile), but a tile reads its
file again when it's removed and added back. So each layer's tile is its packed PNG (or its pixels, encoded) written
to a cache folder, and a changed layer costs its file and one tile reload; the next draw sends the whole array to the
GPU again (~140 ms for 40 tiles at 2048 px). Tile 1001 is a 1 px placeholder, so the atlas exists whatever else it
holds; layers start at 1002. The files are rewritten whenever what's on disk isn't known to match (after loading a
.blend, an undo, a reload of the layer).
"""

import json
import os
import struct
import tempfile
import hashlib
import zlib

import bpy
import numpy as np

from . import ui_ops

TAG = "bpsd_atlas"              # on an atlas image: its kind
TILES = "bpsd_atlas_tiles"      # on an atlas image: {ident: tile number}
PSD = "bpsd_atlas_psd"          # on an atlas image: the PSD its layers are from
FIRST = 1001
KINDS = ("color", "mask")
COLORSPACE = {"color": "sRGB", "mask": "Non-Color"}

# tile file path -> the stamp of what was written there (see _stamp), this session
_on_disk = {}


def _folder(psd_path):
    key = hashlib.sha1(os.path.normcase(os.path.abspath(psd_path or "untitled")).encode()).hexdigest()[:12]
    return os.path.join(tempfile.gettempdir(), "bpsd_atlas", key)


def atlas_name(psd_path, kind):
    return f"BPSD Atlas {kind} {os.path.basename(psd_path or '')}"


def kind_of(img):
    return "mask" if img.get("psd_is_mask") else "color"


def eligible(img):
    """Whether a layer image can go into an atlas: 8 bits a channel (tiles are 8-bit PNGs)."""
    return (img is not None and img.get("bpsd_managed") and "psd_layer_id" in img and not img.get("bpsd_is_temp")
            and not img.is_float and img.size[0] > 0 and img.size[1] > 0)


def ident(img):
    """A layer image's key in plans and tile assignments: layer id and kind. Files photoshopapi wrote and Photoshop
    never resaved have id 0 on every layer: those go by name."""
    layer_id = img.get("psd_layer_id", 0)
    kind = kind_of(img)
    return f"{layer_id}/{kind}" if layer_id else f"{kind}:{img.name}"


def images_of(psd_path):
    """{ident: image} of psd_path's layer images that can go into an atlas."""
    found = {}
    for img in bpy.data.images:
        if img.get("psd_path") == psd_path and eligible(img):
            found.setdefault(ident(img), img)
    return found


def _stamp(img):
    """What img's pixels are, as far as can be told without reading them; None while it holds unsaved paint (its
    tile is written again every time)."""
    if img.is_dirty:
        return None
    packed = img.packed_file
    return (f"{ident(img)}|{img.get(ui_ops.SRC_DIGEST, '')}|"
            f"{packed.size if packed else 0}|{tuple(img.size)}")


def _png(rgba):
    """PNG bytes of an (H, W, 4) uint8 array, top row first."""
    h, w = rgba.shape[:2]
    raw = np.empty((h, w * 4 + 1), np.uint8)
    raw[:, 0] = 0
    raw[:, 1:] = rgba.reshape(h, w * 4)

    def chunk(tag, body):
        return struct.pack(">I", len(body)) + tag + body + struct.pack(">I", zlib.crc32(tag + body) & 0xffffffff)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw.tobytes(), 1)) + chunk(b"IEND", b""))


def _tile_bytes(img):
    """img as PNG file bytes: its packed PNG when that's what it holds, else its pixels encoded."""
    packed = img.packed_file
    if packed is not None and not img.is_dirty:
        data = packed.data
        if data[:8] == b"\x89PNG\r\n\x1a\n":
            return data
    w, h = img.size
    px = np.empty(w * h * 4, np.float32)
    img.pixels.foreach_get(px)
    rgba = (np.clip(px, 0.0, 1.0) * 255.0 + 0.5).astype(np.uint8).reshape(h, w, 4)
    return _png(rgba[::-1])


def _write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


def _tile_path(folder, kind, number):
    return os.path.join(folder, f"{kind}.{number}.png")


def _placeholder(folder, kind):
    path = _tile_path(folder, kind, FIRST)
    if not os.path.exists(path):
        _write(path, _png(np.zeros((1, 1, 4), np.uint8)))
    return path


def _new_atlas(psd_path, kind, folder):
    first = _placeholder(folder, kind)
    img = bpy.data.images.load(first, check_existing=False)
    img.name = atlas_name(psd_path, kind)
    img.source = 'TILED'
    img.filepath = os.path.join(folder, f"{kind}.<UDIM>.png")
    img[TAG] = kind
    img[PSD] = psd_path
    img[TILES] = "{}"
    return img


def _refresh_tile(atlas, number):
    """Make atlas read tile number's file (again)."""
    tile = next((t for t in atlas.tiles if t.number == number), None)
    if tile is not None:
        atlas.tiles.remove(tile)
    atlas.tiles.new(tile_number=number)


def _assignment(atlas):
    try:
        return {k: int(v) for k, v in json.loads(atlas.get(TILES, "{}")).items()}
    except (TypeError, ValueError):
        return {}


def _sync_tiles(atlas, assignment, folder, kind, images=None):
    """Write the tile files that don't hold what assignment says and make atlas's tiles match."""
    if images is None:
        images = images_of(atlas.get(PSD, ""))
    _placeholder(folder, kind)
    changed = set()
    for key, number in assignment.items():
        src = images.get(key)
        if src is None:
            continue
        path = _tile_path(folder, kind, number)
        stamp = _stamp(src)
        if stamp is None or _on_disk.get(path) != stamp or not os.path.exists(path):
            _write(path, _tile_bytes(src))
            _on_disk[path] = stamp
            changed.add(number)
    have = {t.number for t in atlas.tiles}
    want = set(assignment.values()) | {FIRST}
    for tile in [t for t in atlas.tiles if t.number not in want]:
        atlas.tiles.remove(tile)
    for number in sorted(want):
        if number not in have or number in changed:
            _refresh_tile(atlas, number)
    if changed:
        # A tile read again updates the GPU array's full-size level but not its mipmaps, which then showed the old
        # pixels where the surface is seen at a slant or at an edge: the array is sent whole again on the next draw
        atlas.gl_free()
    if atlas.colorspace_settings.name != COLORSPACE[kind]:
        atlas.colorspace_settings.name = COLORSPACE[kind]


def ensure(psd_path, plan):
    """Make the atlases hold plan's images ({ident: kind}); {image name: (atlas image, tile number)}.

    Images keep the tile they had. An atlas nothing goes into stays until nothing samples it (drop_unused)."""
    folder = _folder(psd_path)
    images = images_of(psd_path)
    result = {}
    for kind in KINDS:
        names = [n for n, k in plan.items() if k == kind and n in images]
        atlas = bpy.data.images.get(atlas_name(psd_path, kind))
        if atlas is not None and atlas.get(TAG) != kind:
            atlas = None
        if not names:
            continue
        if atlas is None:
            atlas = _new_atlas(psd_path, kind, folder)
        atlas[PSD] = psd_path
        old = _assignment(atlas)
        assignment = {n: old[n] for n in names if n in old}
        taken = set(assignment.values())
        number = FIRST + 1
        for name in names:
            if name in assignment:
                continue
            while number in taken:
                number += 1
            assignment[name] = number
            taken.add(number)
        sources = [images[n] for n in names]
        if sources and atlas.alpha_mode != sources[0].alpha_mode:
            atlas.alpha_mode = sources[0].alpha_mode
        _sync_tiles(atlas, assignment, folder, kind, images)
        atlas[TILES] = json.dumps(assignment)
        for key, number in assignment.items():
            result[images[key].name] = (atlas, number)
    return result


def drop_unused(psd_path):
    """Remove the PSD's atlases no node samples any more (they hold a copy of every layer in them)."""
    for kind in KINDS:
        atlas = bpy.data.images.get(atlas_name(psd_path, kind))
        if atlas is not None and atlas.get(TAG) == kind and atlas.users == 0:
            bpy.data.images.remove(atlas)


def refresh(psd_path):
    """Write again the tiles of layers whose pixels changed since (a reload from the PSD); cheap when none did."""
    folder = _folder(psd_path)
    images = None
    for kind in KINDS:
        atlas = bpy.data.images.get(atlas_name(psd_path, kind))
        if atlas is not None and atlas.get(TAG) == kind:
            if images is None:
                images = images_of(psd_path)
            _sync_tiles(atlas, _assignment(atlas), folder, kind, images)


def sync_all():
    """After loading a .blend or an undo: the tile files may hold another assignment, or be gone."""
    for atlas in list(bpy.data.images):
        kind = atlas.get(TAG)
        if kind not in KINDS:
            continue
        folder = os.path.dirname(bpy.path.abspath(atlas.filepath))
        try:
            _sync_tiles(atlas, _assignment(atlas), folder, kind)
        except Exception as e:
            print(f"BPSD: Could not restore the atlas '{atlas.name}': {e}")


def forget_disk():
    """What this session wrote may no longer be on disk (another .blend's atlases used the same folder)."""
    _on_disk.clear()


def offset(number):
    """The UV offset onto tile number."""
    k = number - FIRST
    return (float(k % 10), float(k // 10), 0.0)
