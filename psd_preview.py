"""Blender's composite as the PSD's merged image, for programs that show the PSD without reading its layers
(merged_image writes it). Photoshop makes its own when it saves; this is for what Blender writes itself.

A save composites first and writes both at once (for_save). A layer stack edit keeps the file's old picture, so it
stays quick, and the new one follows from a timer once the edits pause (request) - only with syncing to Photoshop
off: the file would otherwise change again under the document Photoshop just reloaded.
16 and 32 bit files keep their old picture (the add-on doesn't read their layers).
"""
import os
import tempfile

import bpy
import numpy as np

from . import gpu_comp, merged_image, psd_engine, stack_undo, sync_prefs, ui_ops

DELAY = 0.8
_due = set()


def composite(props):
    """The PSD as Blender shows it (height x width x 4 float, straight sRGB, top row first), or None when it can't
    be drawn: no GPU, or a layer that can't be read."""
    if not props.active_psd_path or not props.layer_list or not gpu_comp.can_run():
        return None
    if any(item.layer_type == 'UNKNOWN' and item.is_visible for item in props.layer_list):
        return None
    before = set(bpy.data.images.keys())
    # Layers without an image draw white
    bpy.ops.bpsd.load_all_layers('EXEC_DEFAULT', only_missing=True)
    loaded = [img for img in bpy.data.images if img.name not in before and img.get("bpsd_managed")]
    try:
        pixels = gpu_comp.canvas_pixels(props)
    finally:
        for img in loaded:
            # Only loaded for this
            if img.users == 0:
                bpy.data.images.remove(img)
    if pixels is None:
        return None
    return pixels.reshape(int(props.psd_height), int(props.psd_width), 4)[::-1]


def thumbnail(pixels):
    small = merged_image.thumbnail_pixels(pixels)
    h, w = small.shape[:2]
    handle, path = tempfile.mkstemp(prefix="bpsd_thumb_", suffix=".jpg")
    os.close(handle)
    img = bpy.data.images.new(".BPSD Thumbnail", w, h)
    try:
        img.pixels.foreach_set(np.dstack([small, np.ones((h, w), np.float32)])[::-1].astype(np.float32).ravel())
        img.file_format = 'JPEG'
        img.save(filepath=path, quality=85)
        with open(path, "rb") as f:
            return merged_image.thumbnail_data(f.read(), w, h)
    finally:
        bpy.data.images.remove(img)
        os.remove(path)


def for_save(props, psd_path):
    """(pixels, thumbnail) for the save about to be written, or None: the file keeps its old picture."""
    if os.path.normcase(psd_path) != os.path.normcase(props.active_psd_path):
        return None
    try:
        if not merged_image.can_bake(psd_path):
            return None
        pixels = composite(props)
        if pixels is None:
            return None
        _due.discard(props.active_psd_path)
        return pixels, thumbnail(pixels)
    except Exception as e:
        print(f"BPSD: no new merged image for the PSD: {e}")
        return None


def update(props):
    """Write the composite into the PSD as it is on disk. True when it was."""
    path = props.active_psd_path
    if not path or not os.path.exists(path):
        return False
    picture = for_save(props, path)
    if picture is None:
        return False
    try:
        psd_engine.write_merged(path, *picture)
    except Exception as e:
        print(f"BPSD: could not write the PSD's merged image: {e}")
        return False
    props.last_known_mtime_str = str(os.path.getmtime(path))
    _reload_source(props)
    return True


def _reload_source(props):
    img = bpy.data.images.get(props.active_psd_image) if props.active_psd_image != 'NONE' else None
    if img is not None:
        img.reload()


def request(props):
    """The PSD's layers were rearranged: bring its merged image up to date soon."""
    if not props.active_psd_path or sync_prefs.sync_to_ps(props):
        return
    if bpy.app.background:
        update(props)               # no timers there
        return
    _due.add(props.active_psd_path)
    if bpy.app.timers.is_registered(_run):
        bpy.app.timers.unregister(_run)
    bpy.app.timers.register(_run, first_interval=DELAY)


def _run():
    if ui_ops.paint_stroke_active() or stack_undo.is_pending():
        return DELAY
    flush()
    return None


def flush():
    paths = set(_due)
    _due.clear()
    for scene in bpy.data.scenes:
        props = getattr(scene, "bpsd_props", None)
        if props is None or props.active_psd_path not in paths or sync_prefs.sync_to_ps(props):
            continue
        # Edits not in the file yet don't belong in its picture: saving them writes it
        if not ui_ops.has_unsaved_changes(props):
            update(props)


def reset():
    _due.clear()


def unregister():
    if bpy.app.timers.is_registered(_run):
        bpy.app.timers.unregister(_run)
    _due.clear()
