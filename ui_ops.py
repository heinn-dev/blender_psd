import sys
import bpy
import os
import re
import json
import numpy as np
import photoshopapi as psapi
from . import psd_engine
from . import adjust_math
from . import ps_bridge
from . import sync_prefs
import subprocess
import time

class BPSD_RuntimeState:
    _instance = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super(BPSD_RuntimeState, cls).__new__(cls)
            cls._instance.dirty_cache = {}
        return cls._instance

    def clear(self):
        self.dirty_cache.clear()

    def get_dirty(self, image_name):
        return self.dirty_cache.get(image_name, False)

    def set_dirty(self, image_name, is_dirty):
        self.dirty_cache[image_name] = is_dirty

runtime_state = BPSD_RuntimeState()

def init_dirty_cache():
    runtime_state.clear()

def image_dirty_watcher():
    context = bpy.context
    if not hasattr(context, "scene") or not context.scene:
        return 1

    props = context.scene.bpsd_props

    images_to_save = []
    for img in bpy.data.images:
        if not img.get("bpsd_managed"):
            continue

        # Latch dirty state to layer item
        if img.is_dirty:
             # Painted since it was loaded, so the digest no longer describes
             # it - even if the paint later lands in the .blend some other way.
             if SRC_DIGEST in img:
                 del img[SRC_DIGEST]

             l_id = img.get("psd_layer_id", 0)
             l_path = img.get("psd_layer_path")
             
             if l_id > 0:
                 for item in props.layer_list:
                     if item.layer_id == l_id:
                         item.is_bpsd_dirty = True
                         break
             elif l_path:
                 for item in props.layer_list:
                     if item.path == l_path:
                         item.is_bpsd_dirty = True
                         break

        current_dirty = img.is_dirty
        was_dirty = runtime_state.get_dirty(img.name)
        runtime_state.set_dirty(img.name, current_dirty)

        if was_dirty and not current_dirty and not img.get("bpsd_is_temp"):
            if sync_prefs.save_on_image_save():
                images_to_save.append(img.name)

    if images_to_save:
        def trigger_saves():
            for name in images_to_save:
                try:
                    bpy.ops.bpsd.save_layer('EXEC_DEFAULT', image_name=name)
                except Exception as e:
                    print(f"BPSD Auto-Save Error: {e}")
            return None
        bpy.app.timers.register(trigger_saves, first_interval=0.01)

    return 1

# Digest of the PSD data an image was last loaded from (psd_engine). Lets a
# reload skip layers Photoshop did not touch.
SRC_DIGEST = "bpsd_src_digest"

def _source_digest_for(img, item=None):
    """The digest a reload may skip on, or None to force a fresh read.

    Only an image holding no edits of its own may be skipped - otherwise
    "Reload from disk" would stop reverting unsaved paint.
    """
    if img.is_dirty or (item and item.is_bpsd_dirty):
        return None
    return img.get(SRC_DIGEST)

def _set_colorspace(img, name):
    # Assigning even the same value signals the image to drop its buffers.
    if img.colorspace_settings.name != name:
        img.colorspace_settings.name = name

def tag_image(image, psd_path, layer_path, layer_index, is_mask=False, layer_id=0):
    image["psd_path"] = psd_path
    image["psd_layer_path"] = layer_path
    image["psd_layer_index"] = layer_index
    image["psd_is_mask"] = is_mask
    image["psd_layer_id"] = layer_id
    image["bpsd_managed"] = True

def get_psd_group_name(psd_path):
    if not psd_path: return "BPSD_PSD_Output"
    name = os.path.basename(psd_path)
    return f"PSD: {name}"

def find_loaded_image(psd_path, layer_index, is_mask, layer_id=0):
    """The Blender image holding a layer (or its mask), or None.

    Matched by layer id. The list index is only a fallback for images that
    carry no id, never one tagged for a different layer: indices shift
    whenever layers are added or reordered, and the old fallback could hand
    back another layer's image - which then got its pixels overwritten and
    its tags rewritten. Files photoshopapi wrote and Photoshop never resaved
    have id 0 on every layer, so for those the index is all there is.
    """
    fallback = None

    for img in bpy.data.images:
        if img.get("bpsd_is_temp"): continue
        if img.get("psd_path") != psd_path: continue
        if img.get("psd_is_mask", False) != is_mask: continue

        img_id = img.get("psd_layer_id", 0)

        if layer_id > 0 and img_id == layer_id:
            return img

        if fallback is None and img_id == 0 and img.get("psd_layer_index") == layer_index:
            fallback = img

    return fallback

def _find_paint_slot(mat, image):
    for i, slot_image in enumerate(mat.texture_paint_images):
        if slot_image == image:
            return i
    return -1

def _set_material_paint_slot(context, obj, mat, image):
    """Make `image` the slot Material-mode texture paint draws on.

    Setting a node active from Python does not do this - only clicking it in the
    node editor does - so selecting a layer used to leave painting on whatever
    slot was active before.

    The slot list is a cache Blender renews only on a depsgraph update in
    Texture Paint mode: an image loaded a moment ago isn't in it yet, and one
    freed since (a deleted layer's) still is, and reading that crashed
    (deleting a layer in Object mode, 1 run in 9 of bg_ops). Outside that mode
    nothing renews it and nothing paints from it: on_mode_change sets the slot
    on entering the mode.
    """
    if obj is None or obj.mode != 'TEXTURE_PAINT':
        return
    context.view_layer.update()
    slot = _find_paint_slot(mat, image)
    if slot >= 0 and mat.paint_active_slot != slot:
        mat.paint_active_slot = slot

def paint_target_image(props):
    """The image painting should go to for the sidebar's selection: the stencil, a channel view, the layer or its
    mask. None if there is none."""
    index = props.active_layer_index
    image = None
    if props.stencil_is_target:
        from . import paint_mask_ops
        image = paint_mask_ops.stencil_image()
    elif 0 <= index < len(props.layer_list):
        item = props.layer_list[index]
        if item.temp_channel_active and not props.active_is_mask:
            image = bpy.data.images.get(f"Temp_LayerID_{item.layer_id}")
        if image is None:
            image = find_loaded_image(props.active_psd_path, index, props.active_is_mask, item.layer_id)
    return image


def keep_paint_target(context, props):
    """Point Material-mode painting back at the selected layer after the PSD node tree was rebuilt.

    A rebuild recreates every node, so the image node Blender was painting through is gone and painting falls
    back to the first slot (the bottom layer), while the sidebar still shows the selection. Making the selected
    layer's node the group's active node keeps it for the next slot refresh (entering paint mode); in paint mode
    the slot is set now.
    """
    image = paint_target_image(props)
    if image is None:
        return

    ng = bpy.data.node_groups.get(get_psd_group_name(props.active_psd_path))
    if ng is not None:
        node = next((n for n in ng.nodes if n.type == 'TEX_IMAGE' and n.image == image), None)
        if node is not None:
            ng.nodes.active = node

    ts = context.scene.tool_settings.image_paint if context.scene else None
    obj = getattr(context, "active_object", None)
    if ts is None or ts.mode != 'MATERIAL' or obj is None or obj.mode != 'TEXTURE_PAINT':
        return
    mat = obj.active_material
    if mat is None or not mat.use_nodes:
        return
    _set_material_paint_slot(context, obj, mat, image)


def tag_redraw_views(context):
    wm = context.window_manager
    if not wm:
        return
    for window in wm.windows:
        for area in window.screen.areas:
            if area.type in {'VIEW_3D', 'IMAGE_EDITOR'}:
                area.tag_redraw()

def paint_stroke_active():
    """True while the user is mid-stroke (or in any other modal paint op).

    Timers run between stroke steps, and the stroke holds on to the image
    buffer it is drawing into. Reloading, repacking, rescaling or removing that
    image underneath it is a classic way to crash Blender, so anything a timer
    would do to layer images waits until this is False.
    """
    wm = bpy.context.window_manager
    if not wm:
        return False
    for window in wm.windows:
        for op in getattr(window, "modal_operators", ()):
            if op.bl_idname.startswith("PAINT_OT_"):
                return True
    return False

# Half an 8-bit level: absorbs float rounding, still catches a 1-level edit.
# (Save's 0-1 -> 0-255 conversion round-trips every level exactly.)
_MATCH_TOLERANCE = 0.5 / 255.0

def pixels_match(img, pixels):
    """True if `img` already holds `pixels` and has no unsaved paint.

    A reload that would write identical pixels can skip the write - and with
    it commit_external_pixels, which clears the undo history. That is the
    common case right after a save, when Photoshop hands back what Blender
    just wrote. Costs one foreach_get and an in-place diff (no full-size
    temporaries beyond the read buffer).
    """
    if img.is_dirty or pixels is None:
        return False
    n = img.size[0] * img.size[1] * 4
    if n == 0 or len(pixels) != n:
        return False
    cur = np.empty(n, dtype=np.float32)
    img.pixels.foreach_get(cur)
    np.subtract(cur, pixels, out=cur)
    np.abs(cur, out=cur)
    return float(cur.max()) <= _MATCH_TOLERANCE

def commit_external_pixels(context, images):
    """Pack images whose pixels were just rewritten from Python, and make that
    rewrite a hard floor for undo.

    Texture-paint undo stores each step as a full image snapshot in which
    tiles a stroke did not touch are shared with the previous step. Pixels
    written with foreach_set bypass that, so undoing the first stroke after a
    reload put back pre-reload tiles across the whole image - and undoing
    further restored the old layer outright.

    Inverting twice routes the new pixels through Blender's own image undo, so
    the latest image step holds them. Then the history before that point is
    trimmed: those steps describe pixels that no longer exist, and the reload
    is not meant to be undoable. Undo still works for anything done after.

    Call it after foreach_set and before (instead of) pack(): the inverts dirty
    the image, and packing here clears that so nothing reads as unsaved paint.
    """
    images = [img for img in images if img]
    if not images:
        return
    from . import gpu_comp
    gpu_comp.request_images(images)

    wm = bpy.context.window_manager
    window = context.window or (wm.windows[0] if wm and wm.windows else None)
    prefs = bpy.context.preferences
    undo_steps = prefs.edit.undo_steps

    # Background runs have no undo stack, and image.invert crashes without one.
    if window is not None and undo_steps > 0 and not bpy.app.background:
        try:
            for img in images:
                with bpy.context.temp_override(window=window, edit_image=img):
                    bpy.ops.image.invert(invert_r=True)
                    bpy.ops.image.invert(invert_r=True)

            was_dirty = prefs.is_dirty
            with bpy.context.temp_override(window=window):
                # The step limit is applied before a push and always keeps one
                # global step to restore from: push it, then trim back to it.
                bpy.ops.ed.undo_push(message="BPSD Reload")
                prefs.edit.undo_steps = 1
                try:
                    bpy.ops.ed.undo_push(message="BPSD Reload")
                finally:
                    prefs.edit.undo_steps = undo_steps
            if not was_dirty:
                try:
                    prefs.is_dirty = False
                except Exception:
                    pass
        except Exception as e:
            print(f"BPSD: could not reset undo history after reload: {e}")

    for img in images:
        try:
            img.pack()
        except Exception as e:
            print(f"BPSD: could not pack {img.name}: {e}")

def _set_image_keep_view(context, area, image):
    """Show `image` in `area` without jumping to that image's own pan/zoom.

    The Image Editor remembers a view per image, so clicking through layers
    hopped around. RNA exposes the zoom but not the pan offset, so the view is
    carried over as zoom + the image point under the editor's centre:
    view_all zeroes the offset, view_zoom_ratio sets the zoom without moving
    it, and view_pan shifts by the difference.
    """
    space = area.spaces.active
    old_image = space.image
    region = next((r for r in area.regions if r.type == 'WINDOW'), None)

    saved = None
    if old_image is not None and old_image != image and region is not None:
        zoom = space.zoom[0]
        # inf / 0 until the editor has drawn once: nothing to carry over.
        if 0.0 < zoom < 1e6:
            cx, cy = region.view2d.region_to_view(region.width / 2, region.height / 2)
            saved = (zoom, cx, cy)

    space.image = image

    if saved is None or image is None or image.size[0] == 0:
        return

    zoom, cx, cy = saved
    w, h = image.size
    try:
        with context.temp_override(area=area, region=region):
            bpy.ops.image.view_all()
            bpy.ops.image.view_zoom_ratio(ratio=zoom)
            bpy.ops.image.view_pan(offset=((cx - 0.5) * w, (cy - 0.5) * h))
    except Exception as e:
        print(f"BPSD: could not keep the image view: {e}")

def _set_canvas(context, ts, image):
    """ts.canvas = image, in Texture Paint mode; outside it the canvas is set on entering it (on_mode_change).

    Setting it makes Blender check the active mesh's material paint slots, which keep the images and nodes a
    rebuild or a deleted layer freed. Texture Paint mode renews them with the depsgraph; outside it nothing does,
    and Blender read freed memory and crashed (deleting the selected layer in Object mode)."""
    obj = getattr(context, "active_object", None)
    if obj is not None and obj.type == 'MESH' and obj.mode != 'TEXTURE_PAINT':
        return
    try:
        context.view_layer.update()
    except Exception as e:
        print(f"BPSD: could not update the view layer: {e}")
    ts.canvas = image


def on_mode_change(*args):
    """Point the canvas and the material's paint slot at the selected layer on entering Texture Paint mode (see
    _set_canvas and _set_material_paint_slot)."""
    try:
        context = bpy.context
        obj = getattr(context, "active_object", None)
        if obj is None or obj.mode != 'TEXTURE_PAINT' or context.scene is None:
            return
        image = paint_target_image(context.scene.bpsd_props)
        ts = context.scene.tool_settings.image_paint
        if image is not None and ts.canvas != image:
            _set_canvas(context, ts, image)
        mat = obj.active_material
        if image is not None and ts.mode == 'MATERIAL' and mat is not None and mat.use_nodes:
            _set_material_paint_slot(context, obj, mat, image)
    except Exception as e:
        print(f"BPSD: could not point the canvas at the selected layer: {e}")


_MODE_OWNER = object()


def subscribe_mode_change():
    """Watch for Texture Paint mode; again after loading a file, which drops subscriptions."""
    bpy.msgbus.clear_by_owner(_MODE_OWNER)
    bpy.msgbus.subscribe_rna(key=(bpy.types.Object, "mode"), owner=_MODE_OWNER, args=(), notify=on_mode_change,
                             options={'PERSISTENT'})


def unsubscribe_mode_change():
    bpy.msgbus.clear_by_owner(_MODE_OWNER)


def focus_image_editor(context, image):
    if context.scene is not None and image is not None:
        from . import gpu_comp
        gpu_comp.set_paint_target(context.scene.bpsd_props, image)
    if context.screen:
        for area in context.screen.areas:
            if area.type == 'IMAGE_EDITOR':
                _set_image_keep_view(context, area, image)
                break

    # Only layer images become the paint target. The flattened composite is
    # shown here too (highlight_psd), and it is also a paint slot via the PSD
    # Preview node - but auto_sync_check reverts any paint on it.
    if not image.get("bpsd_managed"):
        tag_redraw_views(context)
        return

    ts = bpy.context.tool_settings.image_paint

    # Set the canvas in Material mode too, so switching to Single Image mode
    # later already points at the layer the user picked.
    if ts.canvas != image:
        _set_canvas(context, ts, image)

    if ts.mode == "MATERIAL":
        obj = context.active_object
        if obj and obj.active_material and obj.active_material.use_nodes:
            mat = obj.active_material
            _set_material_paint_slot(context, obj, mat, image)
            nodes = mat.node_tree.nodes

            target_node = None
            target_tree = nodes

            for node in nodes:
                if node.type == 'TEX_IMAGE' and node.image == image:
                    target_node = node
                    break

            if not target_node:
                p_path = image.get("psd_path")
                if not p_path:
                     p_path = bpy.path.abspath(image.filepath)

                target_group_name = get_psd_group_name(p_path)
                ng = bpy.data.node_groups.get(target_group_name)
                if ng:
                    for node in ng.nodes:
                        if node.type == 'TEX_IMAGE' and node.image == image:
                            target_node = node
                            target_tree = ng.nodes
                            break

            if target_node:
                target_tree.active = target_node
                target_node.select = True

    tag_redraw_views(context)


def focus_paint_image(context, image):
    """Show image in the Image Editor and paint on it, for images that aren't layers (the stencil): in Material
    mode through its node in the PSD node group."""
    if context.screen:
        for area in context.screen.areas:
            if area.type == 'IMAGE_EDITOR':
                _set_image_keep_view(context, area, image)
                break
    ts = bpy.context.tool_settings.image_paint
    if ts.canvas != image:
        _set_canvas(context, ts, image)
    obj = context.active_object
    if ts.mode == "MATERIAL" and obj and obj.active_material and obj.active_material.use_nodes:
        props = context.scene.bpsd_props
        ng = bpy.data.node_groups.get(get_psd_group_name(props.active_psd_path))
        node = next((n for n in ng.nodes if n.type == 'TEX_IMAGE' and n.image == image), None) if ng else None
        if node is not None:
            ng.nodes.active = node
        _set_material_paint_slot(context, obj, obj.active_material, image)
    tag_redraw_views(context)


def sync_switched(context, props):
    """The sidebar's Sync switch was flipped. Coming back on, Photoshop gets the saves it missed; changes made on
    disk meanwhile are picked up by auto_sync_check as usual (it compares the file's mtime)."""
    if not props.sync_enabled or not props.active_psd_path or not os.path.exists(props.active_psd_path):
        return
    if props.ps_stale and sync_prefs.sync_to_ps(props) and not is_photoshop_file_unsaved(props.active_psd_path):
        run_photoshop_refresh(props.active_psd_path)
        props.ps_stale = False


def run_photoshop_refresh(target_psd_path):
    current_dir = os.path.join(os.path.dirname(__file__), "interop")

    if sys.platform == 'win32':
        runner = os.path.join(current_dir, "silent_runner.vbs")
        jsx_script = os.path.join(current_dir, "refresh.jsx")

        if os.path.exists(runner):
            # Pass both the script path and the target path as arguments
            subprocess.Popen(["wscript", runner, jsx_script, target_psd_path])

    elif sys.platform == 'darwin':
        jsx_script = os.path.join(current_dir, "refresh.jsx")

        # Pass target path as an argument array in ExtendScript
        cmd = f'tell application id "com.adobe.Photoshop" to do javascript file "{jsx_script}" with arguments {{"{target_psd_path}"}}'
        subprocess.Popen(["osascript", "-e", cmd])

    else:
        print("Linux is not supported for Photoshop interop.")

def open_in_photoshop(target_psd_path):
    """Ask an already-running Photoshop to open the synced PSD.

    Fire-and-forget: opening a large document blocks the COM call for as long as
    Photoshop takes to read it, and waiting on that would freeze Blender.

    Photoshop is never launched if it is closed - GetObject in the script makes
    it a no-op. Note this goes through the COM DOM rather than a JSX file, so it
    neither trips Photoshop's script warning nor steals focus from Blender.
    """
    current_dir = os.path.join(os.path.dirname(__file__), "interop")

    if sys.platform == 'win32':
        runner = os.path.join(current_dir, "open_document.vbs")
        if os.path.exists(runner):
            subprocess.Popen(["wscript", runner, target_psd_path])
            return True

    elif sys.platform == 'darwin':
        cmd = (f'tell application id "com.adobe.Photoshop" to '
               f'open POSIX file "{target_psd_path}"')
        subprocess.Popen(["osascript", "-e", cmd])
        return True

    return False


# A status probe is a COM / AppleScript round trip into Photoshop: ~100ms when
# Photoshop is idle, but it waits for as long as Photoshop is busy - saving,
# showing a modal dialog, running our own JSX.
PROBE_TIMEOUT = 10.0

def _status_probe_args(target_psd_path, trigger_alert=False):
    """Command line for interop/check_status, or None where there is none."""
    current_dir = os.path.join(os.path.dirname(__file__), "interop")

    if sys.platform == 'win32':
        script = os.path.join(current_dir, "check_status.vbs")
        args = ["cscript", "//Nologo", script, target_psd_path]
    elif sys.platform == 'darwin':
        script = os.path.join(current_dir, "check_status.scpt")
        args = ["osascript", script, target_psd_path]
    else:
        return None

    if not os.path.exists(script):
        return None
    if trigger_alert:
        args.append("TRUE")
    return args

def _parse_status(output):
    # check_status.vbs prints TRUE/FALSE, the AppleScript true/false.
    return "true" in (output or "").lower()

def is_photoshop_file_unsaved(target_psd_path, trigger_alert=False):
    """Blocking probe, for user-initiated saves. The periodic check uses
    StatusProbe instead, so Blender's UI never waits on Photoshop."""
    args = _status_probe_args(target_psd_path, trigger_alert)
    if args is None:
        return None

    try:
        return _parse_status(subprocess.check_output(args, encoding='utf-8', timeout=PROBE_TIMEOUT))
    except Exception:
        return False


PROBE_PENDING = object()

class StatusProbe:
    """One check_status run in the background, polled from a timer."""

    def __init__(self, target_psd_path):
        self.path = target_psd_path
        self.started = time.monotonic()
        self.proc = None

        args = _status_probe_args(target_psd_path)
        if args:
            try:
                self.proc = subprocess.Popen(args, stdout=subprocess.PIPE,
                                             stderr=subprocess.DEVNULL, encoding='utf-8')
            except OSError as e:
                print(f"BPSD: could not start status probe: {e}")

    def poll(self):
        """PROBE_PENDING while running; then True / False, or None if unknown."""
        if self.proc is None:
            return None

        if self.proc.poll() is None:
            if time.monotonic() - self.started < PROBE_TIMEOUT:
                return PROBE_PENDING
            self.cancel()
            return None

        out, _ = self.proc.communicate()
        if self.proc.returncode != 0:
            return None
        return _parse_status(out)

    def cancel(self):
        if self.proc and self.proc.poll() is None:
            self.proc.kill()
            self.proc.communicate()

def launch_status_alert(target_psd_path):
    """Show the unsaved-changes conflict alert in Photoshop without waiting.

    The alert is modal, so check_status does not return until someone clicks
    OK in Photoshop - the old blocking call froze Blender that whole time.
    Returns the process, so the caller can tell when it has been dismissed.
    """
    args = _status_probe_args(target_psd_path, trigger_alert=True)
    if not args:
        return None
    try:
        return subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as e:
        print(f"BPSD: could not show conflict alert: {e}")
        return None


class BPSD_OT_select_layer(bpy.types.Operator):
    bl_idname = "bpsd.select_layer"
    bl_label = "Select Layer"
    bl_description = "Select the layer and show it in the Image Editor"
    bl_options = {'INTERNAL'}

    index: bpy.props.IntProperty() # type: ignore
    path: bpy.props.StringProperty() # type: ignore
    is_mask : bpy.props.BoolProperty() # type: ignore
    layer_id: bpy.props.IntProperty(default=0) # type: ignore

    def execute(self, context):
        props = context.scene.bpsd_props
        from . import paint_mask_ops
        paint_mask_ops.leave_target(context)

        props.active_layer_index = self.index
        props.active_layer_path = self.path
        props.active_is_mask = self.is_mask

        # A layer sampled from an atlas (past the GPU's texture limit) gets its own texture back to be painted
        from . import node_ops
        try:
            node_ops.ensure_selection_direct(props)
        except Exception as e:
            print(f"BPSD: Could not take the layer out of the atlas: {e}")

        item = props.layer_list[self.index] if self.index < len(props.layer_list) else None
        if item and item.layer_type == 'SMART' and not self.is_mask:
            self.report({'WARNING'}, "Smart Object layers cannot be saved back to the PSD")
        elif item and item.layer_type in psd_engine.STORED_PIXEL_TYPES and not self.is_mask:
            what = "Text" if item.layer_type == 'TEXT' else "Shape"
            if item.stored_pixels:
                self.report({'WARNING'}, f"{what} layers are read only: shown as Photoshop last drew them, "
                                         "edit them in Photoshop")
            else:
                self.report({'WARNING'}, f"This {what.lower()} layer has no pixels in the PSD: drawn transparent "
                                         "until Photoshop saves it")

        existing_img = None
        if item and getattr(item, "temp_channel_active", False) and not self.is_mask:
             existing_img = bpy.data.images.get(f"Temp_LayerID_{item.layer_id}")

        if not existing_img:
            existing_img = find_loaded_image(props.active_psd_path, self.index, self.is_mask, self.layer_id)

        if existing_img:
            focus_image_editor(context, existing_img)

        elif props.auto_load_on_select:
            # Skip auto-load for Groups/Adjustment layers unless it's a mask
            should_load = True
            if item and item.layer_type in {'GROUP', 'ADJUSTMENT'} and not self.is_mask:
                should_load = False
            
            if should_load:
                bpy.ops.bpsd.load_layer(
                    'EXEC_DEFAULT',
                    layer_path=self.path,
                    layer_id=self.layer_id
                )

        if self.is_mask:
            # A blank mask isn't in the graph, so it couldn't become the paint target
            mask_img = find_loaded_image(props.active_psd_path, self.index, True, self.layer_id)
            if mask_img:
                from . import node_ops
                if node_ops.ensure_selected_mask_node(props, mask_img):
                    focus_image_editor(context, mask_img)

        paint_mask_ops.update_brush_colors(context)
        from . import layer_ops
        layer_ops.sync_alpha_lock(context)
        return {'FINISHED'}

# make it so reloading something other than a normal layer just changes properties or whatever
class BPSD_OT_load_layer(bpy.types.Operator):
    bl_idname = "bpsd.load_layer"
    bl_label = "Load Layer"
    bl_description = "Reload this layer from the PSD file"
    # Not undoable: see commit_external_pixels.
    bl_options = {'REGISTER'}

    layer_path: bpy.props.StringProperty() # type: ignore
    layer_id: bpy.props.IntProperty(default=0) # type: ignore

    def execute(self, context):
        props = context.scene.bpsd_props
        psd_path = props.active_psd_path
        is_mask = props.active_is_mask

        target_layer = self.layer_path if self.layer_path else props.active_layer_path

        if not psd_path or not target_layer:
            self.report({'ERROR'}, "No layer selected.")
            return {'CANCELLED'}

        pixels, w, h, digest = psd_engine.read_layer(psd_path, target_layer, props.psd_width, props.psd_height, fetch_mask=is_mask, layer_id=self.layer_id)

        if pixels is None:
            self.report({'ERROR'}, "Failed to read layer.")
            return {'CANCELLED'}

        layer_idx = props.active_layer_index
        img = find_loaded_image(psd_path, layer_idx, is_mask, self.layer_id)
        existed = img is not None

        if not img:
            psd_name = props.active_psd_path.replace("\\", "/")
            psd_name = psd_name.split("/")[-1]

            display_name = props.layer_list[layer_idx].name if layer_idx < len(props.layer_list) else target_layer
            layer_name = f"{psd_name}/{layer_idx:03d}_{display_name}"
            img_name = f"{layer_name}_MASK" if is_mask else layer_name

            img = bpy.data.images.new(img_name, width=w, height=h, alpha=True)
        else: img_name = target_layer

        same = existed and pixels_match(img, pixels)

        if img.size[0] != w or img.size[1] != h:
            img.scale(w, h)

        if len(pixels) > 0 and not same:
            img.pixels.foreach_set(pixels)

        tag_image(img, psd_path, target_layer, layer_idx, is_mask, self.layer_id)
        img[SRC_DIGEST] = digest
        if same:
            pass
        elif existed:
            commit_external_pixels(context, [img])
        else:
            img.pack()

        _set_colorspace(img, 'Non-Color' if is_mask else 'sRGB')

        focus_image_editor(context, img)
        self.report({'INFO'}, f"Loaded: {img_name}")
        return {'FINISHED'}


_ROUTINE_STATUS = re.compile(r"^(Syncing to Photoshop\.\.\.|Synced \d+ layer\(s\) to Photoshop in [\d.]+s\.|"
                             r"Saved to disk\.|Saved & Refreshed Photoshop\.)$")


def sync_status_is_notable(msg):
    """Whether a sync status is worth showing in the panel: not a plain success or progress message."""
    return bool(msg) and not _ROUTINE_STATUS.match(msg)


def _set_sync_status(scene, msg):
    try:
        scene.bpsd_props.ps_sync_status = msg
    except (AttributeError, ReferenceError):
        return

    # Usually set from the bridge's timer, and nothing else would redraw the
    # sidebar until the mouse passed over it.
    tag_redraw_views(bpy.context)

# Why the direct push gave way to the legacy rewrite, in words for the sidebar.
FALLBACK_REASONS = {
    "no_photoshop": "Photoshop isn't running",
    "not_open": "the PSD isn't open in Photoshop",
    "timeout": "Photoshop didn't respond in time",
    "jsx_failed": "Photoshop was busy",
    "ps_dirty": "Photoshop had unsaved changes",
    "bad_job": "the sync job couldn't be read",
    "error": "Photoshop reported an error",
    "stage_failed": "the sync job couldn't be written",
}


def finalize_save(scene, psd_path, image_names, prop_keys, reload_composite=False):
    """Post-save bookkeeping shared by the direct-push and legacy paths.

    Images are looked up by name rather than held as references, because the
    direct-push path finishes from a timer and the datablocks may have gone
    away in between.

    Stamping the mtime is what keeps auto_sync_check quiet: without it the
    save Photoshop just made looks like an incoming change and triggers a full
    connect_psd re-parse plus a reload of every loaded layer.

    reload_composite is set only on the push path. There Photoshop has already
    written a fresh flattened composite, and since we skip the re-parse nothing
    else would refresh Blender's preview of it. On the legacy path it is set when
    the save wrote Blender's own composite (psd_preview).
    """
    props = scene.bpsd_props

    if os.path.exists(psd_path):
        props.last_known_mtime_str = str(os.path.getmtime(psd_path))
        props.ps_disk_conflict = False

    if reload_composite and props.active_psd_image and props.active_psd_image != 'NONE':
        composite = bpy.data.images.get(props.active_psd_image)
        if composite:
            try:
                composite.reload()
            except Exception as e:
                print(f"BPSD: could not reload composite preview: {e}")

    saved_ids = set()
    saved_paths = set()
    for name in image_names:
        img = bpy.data.images.get(name)
        if not img:
            continue

        try:
            img.pack()
            runtime_state.set_dirty(img.name, False)
        except Exception as e:
            print(f"Error packing {name}: {e}")

        # The image now holds Blender's pixels, not the data the digest
        # describes. If Photoshop skipped the layer the PSD still matches the
        # old digest, and a reload would wrongly keep this copy.
        if SRC_DIGEST in img:
            del img[SRC_DIGEST]
        # And whether they're all opaque is to be found again (node_ops.image_opaque)
        if "bpsd_all_opaque" in img:
            del img["bpsd_all_opaque"]

        l_id = img.get("psd_layer_id", 0)
        if l_id > 0:
            saved_ids.add(l_id)
        else:
            saved_paths.add(img.get("psd_layer_path"))

    for item in props.layer_list:
        # Layers with no id (files photoshopapi wrote, never resaved by
        # Photoshop) are matched by path - otherwise their unsaved flag never
        # cleared, and auto-sync would treat them as conflicting forever.
        if (item.layer_id > 0 and item.layer_id in saved_ids) or \
                (item.layer_id == 0 and item.path in saved_paths):
            item.is_property_dirty = False
            item.is_bpsd_dirty = False
            item.is_adjustment_dirty = False
            item.is_visibility_dirty = False
            item.is_lock_dirty = False
            item.psd_is_visible = item.is_visible
            item.effect_edits = ""
        elif (item.layer_id, item.path) in prop_keys:
            item.is_property_dirty = False
            item.is_adjustment_dirty = False
            item.is_visibility_dirty = False
            item.is_lock_dirty = False
            item.psd_is_visible = item.is_visible
            item.effect_edits = ""


def perform_save_images(context, psd_path, images, property_items=None, force=False, allow_push=True):
    props = context.scene.bpsd_props

    updates = []
    valid_images = []

    def pending_gradient(item):
        # Only gradients edited in Blender are rewritten, others keep Photoshop's data
        if item is None or not item.is_adjustment_dirty or item.adjustment_type != 'gradient_map':
            return None
        return item.get_gradient()

    def pending_posterize(item):
        if item is None or not item.is_adjustment_dirty or item.adjustment_type != 'posterize' \
                or not item.adjustment_data:
            return None
        return {'levels': item.posterize_levels}

    def pending_levels(item):
        if item is None or not item.is_adjustment_dirty or item.adjustment_type != 'levels' \
                or not item.adjustment_data:
            return None
        try:
            return json.loads(item.adjustment_data)
        except ValueError:
            return None

    def pending_settings(item, kind):
        """The settings of a hue/saturation or curves layer edited in Blender."""
        if item is None or not item.is_adjustment_dirty or item.adjustment_type != kind or not item.adjustment_data:
            return None
        try:
            return json.loads(item.adjustment_data)
        except ValueError:
            return None

    def pending_effects(item):
        return item.get_effect_edits() if item is not None else None

    def pending_block(item):
        """(kind, settings) of an Invert ... Gradient Fill layer edited in Blender (adjust_math's format)."""
        if item is None or not item.is_adjustment_dirty or item.adjustment_type not in adjust_math.BLOCK_KEYS \
                or not item.adjustment_data:
            return None
        try:
            settings = json.loads(item.adjustment_data)
        except ValueError:
            return None
        settings.pop("layer_bounds", None)          # read from the file, not a setting
        return (item.adjustment_type, settings)

    def pending_lock(item):
        return item.lock_transparency if item is not None and item.is_lock_dirty else None

    def pending_curve(item):
        # The editor's curve goes into the layer's XMP along with the gradient it was fitted to
        if item is None or not item.is_adjustment_dirty or item.adjustment_type != 'gradient_map' \
                or item.layer_id <= 0:
            return None
        from . import gradient_editor
        record = gradient_editor.find_record(props, psd_path, item.layer_id)
        if record is None or not record.data:
            return None
        return {'curve': record.data, 'fitted': record.fitted}

    # Process Dirty Images
    for img in images:
        # A channel-edit scratch image holds a channel preview, not the layer.
        if img.get("bpsd_is_temp"):
            continue

        layer_path = img.get("psd_layer_path")
        is_mask = img.get("psd_is_mask", False)
        layer_id = img.get("psd_layer_id", 0)

        if not layer_path:
            continue

        item = None
        if layer_id > 0:
            for it in props.layer_list:
                if it.layer_id == layer_id:
                    item = it
                    break

        if item and item.layer_type in ('SMART', *psd_engine.STORED_PIXEL_TYPES) and not is_mask:
            print(f"Skipping save for read-only content: {item.name}")
            continue
        
        # Only send blend mode / opacity when Blender actually changed them.
        # Echoing back unchanged values would overwrite edits made in Photoshop
        # since the last sync - which matters now that a save no longer requires
        # Photoshop to have a clean document.
        b_mode = None
        opac = None
        if item and (item.is_property_dirty or force):
            b_mode = item.blend_mode
            opac = item.opacity

        width, height = img.size[0], img.size[1]
        pixel_buf = np.empty(width * height * 4, dtype=np.float32)
        img.pixels.foreach_get(pixel_buf)

        updates.append({
            'layer_path': layer_path,
            'pixels': pixel_buf,
            'width': width,
            'height': height,
            'is_mask': is_mask,
            'layer_id': layer_id,
            'blend_mode': b_mode,
            'opacity': opac,
            'visible': item.is_visible if item and (item.is_visibility_dirty or force) else None,
            'name': item.name if item else layer_path,
            'gradient': pending_gradient(item),
            'gradient_curve': pending_curve(item),
            'posterize': pending_posterize(item),
            'levels': pending_levels(item),
            'hue_saturation': pending_settings(item, 'hue_saturation'),
            'curves': pending_settings(item, 'curves'),
            'effects': pending_effects(item),
            'adjustment': pending_block(item),
            'lock_transparency': pending_lock(item),
        })
        valid_images.append(img)
    
    # Process Property-Only Updates (for items not in the images list)
    # property_items is a list of BPSD_LayerItem
    valid_prop_items = []
    if property_items:
        processed_layer_ids = {u['layer_id'] for u in updates}
        
        for item in property_items:
            if item.layer_id in processed_layer_ids:
                continue # Already handled via image save
            
            updates.append({
                'layer_path': item.path,
                'pixels': None, # Property only
                'width': props.psd_width,
                'height': props.psd_height,
                'is_mask': False,
                'layer_id': item.layer_id,
                # Only what Blender changed, so Photoshop's own edits since the last sync stay
                'blend_mode': item.blend_mode if (item.is_property_dirty or force) else None,
                'opacity': item.opacity if (item.is_property_dirty or force) else None,
                'visible': item.is_visible if (item.is_visibility_dirty or force) else None,
                'gradient': pending_gradient(item),
                'gradient_curve': pending_curve(item),
                'posterize': pending_posterize(item),
                'levels': pending_levels(item),
                'hue_saturation': pending_settings(item, 'hue_saturation'),
                'curves': pending_settings(item, 'curves'),
                'effects': pending_effects(item),
                'adjustment': pending_block(item),
                'lock_transparency': pending_lock(item),
            })
            valid_prop_items.append(item)

    if not updates:
        return {'CANCELLED'}, "No changes to save."

    # Use first available width/height if generic
    canvas_w = updates[0]['width']
    canvas_h = updates[0]['height']

    scene = context.scene
    image_names = [img.name for img in valid_images]
    prop_keys = {(it.layer_id, it.path) for it in valid_prop_items}

    def run_legacy(skip_refresh=False):
        """Rebuild the whole PSD with photoshopapi, then poke Photoshop."""
        from . import psd_preview
        picture = psd_preview.for_save(scene.bpsd_props, psd_path)
        if not psd_engine.write_all_layers(psd_path, updates, canvas_w, canvas_h, picture):
            return {'CANCELLED'}, "Write failed."

        finalize_save(scene, psd_path, image_names, prop_keys, reload_composite=picture is not None)

        if skip_refresh:
            return {'WARNING'}, "Saved to disk, but Photoshop refresh skipped (Unsaved changes in PS)."

        # Re-read from the scene: on the fallback path this runs from a timer,
        # long after the operator's context went away.
        if sync_prefs.sync_to_ps(scene.bpsd_props):
            if is_photoshop_file_unsaved(psd_path):
                return {'WARNING'}, "Saved to disk, but Photoshop refresh skipped (Unsaved changes in PS)."
            run_photoshop_refresh(psd_path)
            return {'FINISHED'}, "Saved & Refreshed Photoshop."

        scene.bpsd_props.ps_stale = True
        return {'FINISHED'}, "Saved to disk."

    # Fast path: push only the changed layers into the open document and let
    # Photoshop save. Pixels, masks, blend mode and opacity all go this way;
    # property-only updates ride along as specs with no image.
    can_push = (
        allow_push
        and sync_prefs.push_directly(props)
        and ps_bridge.is_available()
    )

    if can_push:
        t_start = time.monotonic()
        job_dir = ps_bridge.push_updates(psd_path, updates, canvas_w, canvas_h)
        stage_s = time.monotonic() - t_start

        if job_dir:
            def on_done(result, reason):
                if reason is None:
                    finalize_save(scene, psd_path, image_names, prop_keys,
                                  reload_composite=True)

                    total_s = stage_s + result.get('seen_after_s', 0.0)
                    _log_sync_timings(result, stage_s, total_s)

                    count = len(result.get('layers', []))
                    msg = f"Synced {count} layer(s) to Photoshop in {total_s:.1f}s."

                    # Photoshop had unsaved work and we saved it along with our
                    # own changes. Harmless for layers Blender owns, but the
                    # user should know their document was written.
                    if result.get('ps_was_dirty'):
                        msg += " (PS had unsaved changes; document saved)"

                    # Text and smart-object layers are deliberately left alone;
                    # say so, or they look like they saved when they did not.
                    # Things Photoshop did differently from what was asked, e.g. a gradient
                    # method this version doesn't have
                    notes = result.get('notes', [])
                    if notes:
                        msg += " " + "; ".join(notes) + "."
                        print(f"BPSD: Photoshop notes: {notes}")

                    skipped = result.get('skipped', [])
                    if skipped:
                        msg += f" Skipped {len(skipped)}: {', '.join(skipped)}"
                        print(f"BPSD: skipped non-pixel layers: {skipped}")

                    _set_sync_status(scene, msg)
                    return

                # Anything Photoshop could not do - not running, document not
                # open, unsaved changes in PS - still has to reach disk, so fall
                # back to writing the PSD from Blender.
                errors = result.get('errors') if result else None
                print(f"BPSD Bridge: falling back ({reason}){f' {errors}' if errors else ''}")
                _, msg = run_legacy(skip_refresh=(reason == "ps_dirty"))
                _set_sync_status(scene, _fallback_status(reason, msg))

            ps_bridge.start_poll(job_dir, on_done,
                                 can_finish=lambda: not paint_stroke_active())
            _set_sync_status(scene, "Syncing to Photoshop...")
            return {'FINISHED'}, "Syncing to Photoshop..."

    status, msg = run_legacy()
    # The user turned direct sync off, or it cannot run on this platform -
    # nothing to explain. A failure to stage the job is worth a mention.
    _set_sync_status(scene, _fallback_status("stage_failed", msg) if can_push else msg)
    return status, msg


def _log_sync_timings(result, stage_s, total_s):
    """Console breakdown of where a direct sync spent its time.

    Blender's side is staging (reading pixels, writing PNGs); push_layers.jsx
    reports Photoshop's. Whatever is left is wscript start-up, COM and polling.
    """
    t = result.get('timings') or {}
    ps_total = t.get('total_ms', 0) / 1000
    parts = [f"total {total_s:.2f}s",
             f"blender staging {stage_s:.2f}s",
             f"photoshop {ps_total:.2f}s (plan {t.get('plan_ms', 0)}ms, "
             f"apply {t.get('apply_ms', 0)}ms incl. atlas open {t.get('open_ms', 0)}ms "
             f"+ close {t.get('close_ms', 0)}ms, save {t.get('save_ms', 0)}ms)",
             f"launch+poll overhead {max(0.0, total_s - stage_s - ps_total):.2f}s"]
    print("BPSD sync timings: " + ", ".join(parts))

    for l in result.get('layers', []):
        if 'ms' not in l:
            continue
        label = f"{l.get('name')}{' [mask]' if l.get('is_mask') else ''}"
        steps = l.get('steps') or {}
        # Slowest first; "other" is what no step accounted for (DOM reads etc.).
        parts = [f"{k} {v}" for k, v in sorted(steps.items(), key=lambda kv: -kv[1])]
        other = l['ms'] - sum(steps.values())
        if steps and other > 0:
            parts.append(f"other {other}")
        print(f"BPSD sync layer {label}: {l['ms']}ms" + (f" ({', '.join(parts)})" if parts else ""))


def _fallback_status(reason, msg):
    """The slow path works silently otherwise, which hides that the fast one
    is not engaging - and why."""
    return f"Slow save: {FALLBACK_REASONS.get(reason, reason)}. {msg}"


class BPSD_OT_save_layer(bpy.types.Operator):
    bl_idname = "bpsd.save_layer"
    bl_label = "Save Layer"
    bl_description = "Save this layer to the PSD"
    bl_options = {'REGISTER'}

    layer_path: bpy.props.StringProperty() # type: ignore
    image_name: bpy.props.StringProperty() # type: ignore

    def execute(self, context):
        img = None
        if self.image_name:
            img = bpy.data.images.get(self.image_name)
        else:
            for area in context.screen.areas:
                if area.type == 'IMAGE_EDITOR':
                    img = area.spaces.active.image
                    break

        if not img:
            self.report({'ERROR'}, "No image found to save.")
            return {'CANCELLED'}

        psd_path = img.get("psd_path", context.scene.bpsd_props.active_psd_path)

        if not img.get("psd_layer_path") and self.layer_path:
            img["psd_layer_path"] = self.layer_path

        if not img.get("psd_layer_path"):
            self.report({'ERROR'}, "Image is not linked to a PSD layer.")
            return {'CANCELLED'}
            
        # Find corresponding item to force save its properties too
        target_item = None
        l_id = img.get("psd_layer_id", 0)
        l_path = img.get("psd_layer_path")
        
        props = context.scene.bpsd_props
        if l_id > 0:
            for item in props.layer_list:
                if item.layer_id == l_id:
                    target_item = item
                    break
        elif l_path:
             for item in props.layer_list:
                if item.path == l_path:
                    target_item = item
                    break

        prop_list = [target_item] if target_item else None

        status, msg = perform_save_images(context, psd_path, [img], property_items=prop_list)

        if 'CANCELLED' in status:
            self.report({'ERROR'}, msg)
            return {'CANCELLED'}
        elif 'WARNING' in status:
            self.report({'WARNING'}, msg)
            return {'FINISHED'}
        else:
            self.report({'INFO'}, msg)
            return {'FINISHED'}

class BPSD_OT_save_all_layers(bpy.types.Operator):
    bl_idname = "bpsd.save_all_layers"
    bl_label = "Save All Modified"
    bl_description = "Save all changed layers to the PSD. Shift-click: save every loaded layer"

    force: bpy.props.BoolProperty(default=False) # type: ignore
    # Off when the caller needs the PSD written before it continues: the direct push finishes later, from a timer
    direct_sync: bpy.props.BoolProperty(default=True, options={'HIDDEN', 'SKIP_SAVE'}) # type: ignore

    def invoke(self, context, event):
        self.force = event.shift
        return self.execute(context)

    def execute(self, context):
        props = context.scene.bpsd_props
        active_psd = props.active_psd_path

        images_to_save = []

        for img in bpy.data.images:
            if img.get("psd_path") != active_psd:
                continue

            if not img.get("bpsd_managed"):
                continue

            # Channel-edit scratch image: merged back by Save Channels instead.
            if img.get("bpsd_is_temp"):
                continue

            if not self.force and not img.is_dirty:
                # Check if the associated item is marked dirty (e.g. from channel edit or latched paint)
                l_id = img.get("psd_layer_id", 0)
                l_path = img.get("psd_layer_path")
                item_is_dirty = False
                
                if l_id > 0:
                     for item in props.layer_list:
                         if item.layer_id == l_id:
                             if item.is_property_dirty or item.is_bpsd_dirty: item_is_dirty = True
                             break
                elif l_path:
                     for item in props.layer_list:
                         if item.path == l_path:
                             if item.is_property_dirty or item.is_bpsd_dirty: item_is_dirty = True
                             break
                
                if not item_is_dirty:
                    continue

            if not img.get("psd_layer_path"):
                continue

            images_to_save.append(img)
            
        # Collect dirty properties
        dirty_props = []
        for item in props.layer_list:
            if self.force or item.is_property_dirty or item.is_visibility_dirty:
                dirty_props.append(item)

        if not images_to_save and not dirty_props:
            from . import merged_image, psd_preview
            if not sync_prefs.sync_to_ps(props) and merged_image.is_black(active_psd) and psd_preview.update(props):
                # An older version saved it with a black picture
                self.report({'INFO'}, "No unsaved changes. Updated the PSD's preview image.")
                return {'FINISHED'}
            msg = "No layers loaded." if self.force else "No unsaved changes found."
            self.report({'INFO'}, msg)
            return {'CANCELLED'}

        action = "Force saving" if self.force else "Batch saving"
        count_str = f"{len(images_to_save)} images, {len(dirty_props)} properties"
        self.report({'INFO'}, f"{action} {count_str}...")

        status, msg = perform_save_images(context, active_psd, images_to_save,
                                          property_items=dirty_props, force=self.force,
                                          allow_push=self.direct_sync)

        if 'CANCELLED' in status:
            self.report({'ERROR'}, msg)
            return {'CANCELLED'}
        elif 'WARNING' in status:
            self.report({'WARNING'}, msg)
            return {'FINISHED'}
        else:
            self.report({'INFO'}, msg)
            return {'FINISHED'}

def has_unsaved_changes(props):
    if any(item.is_property_dirty or item.is_bpsd_dirty or item.is_visibility_dirty for item in props.layer_list):
        return True
    return any(img.is_dirty for img in bpy.data.images
               if img.get("bpsd_managed") and not img.get("bpsd_is_temp")
               and img.get("psd_path") == props.active_psd_path)


class _AddAdjustmentLayer:
    """Shared body of the Add <adjustment> operators: create(psd_path, above_id, above_path) adds the layer
    to the file and returns its id."""
    bl_options = {'REGISTER'}

    @classmethod
    def poll(cls, context):
        props = context.scene.bpsd_props
        return bool(props.active_psd_path) and os.path.exists(props.active_psd_path)

    def add_layer(self, context, create):
        props = context.scene.bpsd_props
        psd_path = props.active_psd_path

        # A direct sync still running would have Photoshop save over the layer we add
        if ps_bridge.job_in_flight():
            self.report({'WARNING'}, "A sync to Photoshop is still running, try again in a moment.")
            return {'CANCELLED'}

        # Adding rewrites the PSD and the reconnect reloads layers from it, so pending edits are saved first,
        # without the direct push: that one finishes later, after our write
        if has_unsaved_changes(props):
            bpy.ops.bpsd.save_all_layers('EXEC_DEFAULT', direct_sync=False)
            if has_unsaved_changes(props):
                self.report({'ERROR'}, f"Could not save pending changes, '{self.layer_name}' not added.")
                return {'CANCELLED'}

        above_id, above_path = 0, ""
        if 0 <= props.active_layer_index < len(props.layer_list):
            active = props.layer_list[props.active_layer_index]
            above_id, above_path = active.layer_id, active.path

        try:
            new_id = create(psd_path, above_id, above_path)
        except Exception as e:
            self.report({'ERROR'}, f"Could not add '{self.layer_name}': {e}")
            return {'CANCELLED'}

        refreshed = False
        if sync_prefs.sync_to_ps(props) and not is_photoshop_file_unsaved(psd_path):
            run_photoshop_refresh(psd_path)
            refreshed = True
        elif not sync_prefs.sync_to_ps(props):
            props.ps_stale = True

        # Rebuild the layer list from the file and select the new layer
        bpy.ops.bpsd.connect_psd('EXEC_DEFAULT')
        for i, item in enumerate(props.layer_list):
            if item.layer_id == new_id:
                props.active_layer_index = i
                props.active_layer_path = item.path
                props.active_is_mask = False
                break

        from . import psd_preview
        psd_preview.request(props)
        if sync_prefs.sync_to_ps(props) and not refreshed:
            self.report({'WARNING'}, f"Added '{self.layer_name}', but Photoshop has unsaved changes and wasn't refreshed.")
        else:
            self.report({'INFO'}, f"Added '{self.layer_name}'.")
        return {'FINISHED'}


class BPSD_OT_add_gradient_map(_AddAdjustmentLayer, bpy.types.Operator):
    bl_idname = "bpsd.add_gradient_map"
    bl_label = "Add Gradient Map"
    bl_description = "Add a gradient map layer to the PSD above the active layer (at the top if none is active)"

    layer_name: bpy.props.StringProperty(name="Name", default="Gradient Map") # type: ignore
    # Optional settings in psd_engine._gradient_map_settings' format, black to white if empty
    gradient_json: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'}) # type: ignore

    def execute(self, context):
        try:
            settings = json.loads(self.gradient_json) if self.gradient_json else None
        except ValueError as e:
            self.report({'ERROR'}, f"Invalid gradient JSON: {e}")
            return {'CANCELLED'}
        return self.add_layer(context, lambda path, above_id, above_path: psd_engine.add_gradient_map(
            path, settings, self.layer_name, above_id, above_path))


class BPSD_OT_add_posterize(_AddAdjustmentLayer, bpy.types.Operator):
    bl_idname = "bpsd.add_posterize"
    bl_label = "Add Posterize"
    bl_description = "Add a posterize layer to the PSD above the active layer (at the top if none is active)"

    layer_name: bpy.props.StringProperty(name="Name", default="Posterize") # type: ignore
    levels: bpy.props.IntProperty(name="Levels", default=4, min=2, max=255) # type: ignore

    def execute(self, context):
        return self.add_layer(context, lambda path, above_id, above_path: psd_engine.add_posterize(
            path, self.levels, self.layer_name, above_id, above_path))


class BPSD_OT_add_levels(_AddAdjustmentLayer, bpy.types.Operator):
    bl_idname = "bpsd.add_levels"
    bl_label = "Add Levels"
    bl_description = "Add a levels layer to the PSD above the active layer (at the top if none is active)"

    layer_name: bpy.props.StringProperty(name="Name", default="Levels") # type: ignore

    def execute(self, context):
        return self.add_layer(context, lambda path, above_id, above_path: psd_engine.add_levels(
            path, None, self.layer_name, above_id, above_path))


class BPSD_OT_add_curves(_AddAdjustmentLayer, bpy.types.Operator):
    bl_idname = "bpsd.add_curves"
    bl_label = "Add Curves"
    bl_description = "Add a curves layer to the PSD above the active layer (at the top if none is active)"

    layer_name: bpy.props.StringProperty(name="Name", default="Curves") # type: ignore

    def execute(self, context):
        return self.add_layer(context, lambda path, above_id, above_path: psd_engine.add_curves(
            path, None, self.layer_name, above_id, above_path))


class BPSD_OT_add_hue_saturation(_AddAdjustmentLayer, bpy.types.Operator):
    bl_idname = "bpsd.add_hue_saturation"
    bl_label = "Add Hue/Saturation"
    bl_description = "Add a hue/saturation layer to the PSD above the active layer (at the top if none is active)"

    layer_name: bpy.props.StringProperty(name="Name", default="Hue/Saturation") # type: ignore

    def execute(self, context):
        return self.add_layer(context, lambda path, above_id, above_path: psd_engine.add_hue_saturation(
            path, None, self.layer_name, above_id, above_path))


_BLOCK_KINDS = ('invert', 'threshold', 'brightness_contrast', 'exposure', 'color_balance', 'black_and_white',
                'solid_color', 'gradient_fill')


def _brush_colors(context):
    """The foreground and background colours (sRGB) the brush paints colour layers with, as Photoshop's new fill
    layers take them: the ones from before a mask was painted, if one is."""
    props = context.scene.bpsd_props
    if props.saved_colors_valid:
        return list(props.saved_color), list(props.saved_secondary_color)
    try:
        from .paint_mask_ops import _color_owner
        owner = _color_owner(context)
        if owner is not None:
            return list(owner.color), list(owner.secondary_color)
    except Exception:
        pass
    return [0.0, 0.0, 0.0], [1.0, 1.0, 1.0]


class BPSD_OT_add_block_adjustment(_AddAdjustmentLayer, bpy.types.Operator):
    bl_idname = "bpsd.add_block_adjustment"
    bl_label = "Add Adjustment Layer"
    bl_description = "Add an adjustment or fill layer to the PSD above the active layer (at the top if none is active)"

    kind: bpy.props.EnumProperty(
        name="Kind", items=[(k, psd_engine.BLOCK_ADJUSTMENT_NAMES[k], "") for k in _BLOCK_KINDS]) # type: ignore
    layer_name: bpy.props.StringProperty(name="Name", default="", options={'SKIP_SAVE'}) # type: ignore
    # Optional settings in adjust_math's format, Photoshop's defaults if empty
    settings_json: bpy.props.StringProperty(options={'HIDDEN', 'SKIP_SAVE'}) # type: ignore

    @classmethod
    def description(cls, context, properties):
        name = psd_engine.BLOCK_ADJUSTMENT_NAMES.get(properties.kind, "adjustment")
        if properties.kind == 'solid_color':
            return "Add a layer filled with the brush color above the active layer"
        if properties.kind == 'gradient_fill':
            return "Add a gradient fill layer, from the brush color to its secondary color, above the active layer"
        return f"Add a {name} adjustment layer above the active layer"

    def execute(self, context):
        try:
            settings = json.loads(self.settings_json) if self.settings_json else None
        except ValueError as e:
            self.report({'ERROR'}, f"Invalid settings JSON: {e}")
            return {'CANCELLED'}
        if settings is None:
            settings = adjust_math.defaults(self.kind)
            fg, bg = _brush_colors(context)
            if self.kind == 'solid_color':
                settings["color"] = [round(float(c), 5) for c in fg[:3]]
            elif self.kind == 'gradient_fill':
                settings["stops"] = [[0.0, 0.5, *(round(float(c), 5) for c in fg[:3])],
                                     [1.0, 0.5, *(round(float(c), 5) for c in bg[:3])]]
        if not self.layer_name:
            from .layer_ops import _numbered_name
            self.layer_name = _numbered_name(context.scene.bpsd_props, psd_engine.BLOCK_ADJUSTMENT_NAMES[self.kind])
        return self.add_layer(context, lambda path, above_id, above_path: psd_engine.add_block_adjustment(
            path, self.kind, settings, self.layer_name, above_id, above_path))


class BPSD_OT_clean_orphans(bpy.types.Operator):
    bl_idname = "bpsd.clean_orphans"
    bl_label = "Clean Unused Layers"
    bl_description = "Delete the images of layers that are no longer in the PSD"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        props = context.scene.bpsd_props
        active_psd = props.active_psd_path

        valid_paths = set()
        valid_ids = set()

        for item in props.layer_list:
            valid_paths.add(item.path)
            if item.layer_id > 0:
                valid_ids.add(item.layer_id)

        images_to_remove = []

        for img in bpy.data.images:
            if not img.get("bpsd_managed"):
                continue

            img_psd = img.get("psd_path")
            img_layer = img.get("psd_layer_path")
            img_id = img.get("psd_layer_id", 0)

            if img_psd != active_psd:
                continue

            keep = False
            if img_id > 0:
                if img_id in valid_ids:
                    keep = True
            else:
                if img_layer in valid_paths:
                    keep = True

            if not keep:
                images_to_remove.append(img)

        count = len(images_to_remove)
        if count == 0:
            return {'CANCELLED'}

        for img in images_to_remove:
            bpy.data.images.remove(img)

        self.report({'INFO'}, f"Removed {count} orphaned images.")
        return {'FINISHED'}

class BPSD_OT_reload_all(bpy.types.Operator):
    bl_idname = "bpsd.reload_all"
    bl_label = "Reload Loaded Layers"
    bl_description = "Reload all loaded layers from the PSD file"

    # False: only re-tag the images with their layers' new places, after an edit that moved layers around
    read_pixels: bpy.props.BoolProperty(default=True, options={'SKIP_SAVE', 'HIDDEN'}) # type: ignore

    def execute(self, context):
        props = context.scene.bpsd_props
        active_psd = props.active_psd_path

        requests = []

        for img in bpy.data.images:
            if img.get("psd_path") != active_psd: continue
            if not img.get("bpsd_managed"): continue

            # Channel-edit scratch images carry their layer's id but are not a
            # copy of it: reloading would wipe the edit, and the remap below
            # would re-tag the scratch image as the layer's own image - after
            # which Save wrote the channel preview into the PSD.
            if img.get("bpsd_is_temp"): continue

            l_path = img.get("psd_layer_path")
            l_index = img.get("psd_layer_index")
            l_id = img.get("psd_layer_id", 0)
            is_mask = img.get("psd_is_mask", False)

            found_item = None
            if l_id > 0:
                for i, item in enumerate(props.layer_list):
                    if item.layer_id == l_id:
                        found_item = item
                        new_index = i
                        break

            if found_item:
                if found_item.path != l_path or new_index != l_index:
                    print(f"BPSD: Remapping layer {l_path} -> {found_item.path}")

                    img["psd_layer_path"] = found_item.path
                    img["psd_layer_index"] = new_index

                    l_path = found_item.path
                    l_index = new_index

                    psd_name = os.path.basename(active_psd)
                    new_name = f"{psd_name}/{l_index:03d}_{found_item.name}"
                    if is_mask: new_name += "_MASK"

                    if img.name != new_name:
                        try:
                            img.name = new_name
                        except:
                            pass

            requests.append({
                'layer_path': l_path,
                'layer_index': l_index,
                'width': img.size[0],
                'height': img.size[1],
                'is_mask': is_mask,
                'layer_id': l_id,
                'image_name': img.name,
                'known_digest': _source_digest_for(img, found_item),
            })

        if not requests:
            self.report({'INFO'}, "No layers to reload.")
            return {'CANCELLED'}
        if not self.read_pixels:
            if os.path.exists(props.active_psd_path):
                props.last_known_mtime_str = str(os.path.getmtime(props.active_psd_path))
            return {'FINISHED'}

        self.report({'INFO'}, f"Reloading {len(requests)} layers...")

        if os.path.exists(props.active_psd_path):
            props.last_known_mtime_str = str(os.path.getmtime(props.active_psd_path))

        success_count = 0
        unchanged_count = 0
        written = []
        for req, pixels, digest in psd_engine.read_all_layers(active_psd, requests):
            img = bpy.data.images.get(req['image_name'])
            if not img:
                continue

            if pixels is psd_engine.UNCHANGED:
                unchanged_count += 1
                continue

            if pixels_match(img, pixels):
                # Same pixels under a new digest (e.g. Photoshop resaving
                # what Blender just saved): leave the image and undo alone.
                img[SRC_DIGEST] = digest
                unchanged_count += 1
                continue

            try:
                # foreach_set, not `img.pixels = ...`: the slice assignment
                # goes through a Python sequence and is ~90x slower
                # (552ms vs 6ms for a 2048^2 layer).
                img.pixels.foreach_set(pixels)
                img.update()
                img[SRC_DIGEST] = digest
                written.append(img)
                success_count += 1
            except Exception as e:
                print(f"Failed to update image {img.name}: {e}")

        commit_external_pixels(context, written)

        if props.active_psd_image != 'NONE':
            main_img = bpy.data.images.get(props.active_psd_image)
            if main_img:
                main_img.reload()

        self.report({'INFO'}, f"Reloaded {success_count} layers ({unchanged_count} unchanged).")
        return {'FINISHED'}

class BPSD_OT_load_all_layers(bpy.types.Operator):
    bl_idname = "bpsd.load_all_layers"
    bl_label = "Load All Layers"
    bl_description = "Load the images of all layers"
    bl_options = {'REGISTER'}

    # Only layers with no image yet: after a layer stack edit, which moved layers but changed no pixels
    only_missing: bpy.props.BoolProperty(default=False, options={'SKIP_SAVE', 'HIDDEN'}) # type: ignore

    def execute(self, context):
        props = context.scene.bpsd_props
        active_psd = props.active_psd_path

        requests = []

        def request(i, item, is_mask):
            # An image already loaded and unedited can be skipped if the PSD
            # still holds the same data - on a structure-change rebuild that is
            # most of them, and each one skipped saves an upload and a repack.
            img = find_loaded_image(active_psd, i, is_mask, item.layer_id)
            # This runs on Make Nodes and UV Override changes, not just syncs:
            # never replace unsaved paint, bakes or channel edits with the PSD.
            if img and (img.is_dirty or item.is_bpsd_dirty or self.only_missing):
                tag_image(img, active_psd, item.path, i, is_mask, item.layer_id)
                return
            requests.append({
                'layer_path': item.path,
                'layer_index': i,
                'width': props.psd_width,
                'height': props.psd_height,
                'is_mask': is_mask,
                'layer_id': item.layer_id,
                'image_name': img.name if img else None,
                'known_digest': _source_digest_for(img, item) if img else None,
                # A new image packs a PNG encoded on several threads instead of having Blender encode it
                'png': img is None,
            })

        for i, item in enumerate(props.layer_list):
            if item.layer_type == "UNKNOWN":
                continue

            if item.layer_type not in ["GROUP", "ADJUSTMENT"]:
                request(i, item, False)

            if item.has_mask:
                request(i, item, True)

        if not requests:
            self.report({'INFO'}, "No layers to load.")
            return {'CANCELLED'}

        self.report({'INFO'}, f"Loading {len(requests)} textures...")

        count = 0
        unchanged_count = 0
        rewritten = []
        psd_name = os.path.basename(active_psd)

        for req, pixels, digest in psd_engine.read_all_layers(active_psd, requests):
            idx = req['layer_index']
            is_mask = req['is_mask']
            if idx >= len(props.layer_list): continue
            item = props.layer_list[idx]

            img = bpy.data.images.get(req['image_name']) if req['image_name'] else None

            if pixels is psd_engine.UNCHANGED:
                # Pixels are current; just keep the tags in step with the list.
                if img:
                    tag_image(img, active_psd, item.path, idx, is_mask, item.layer_id)
                    unchanged_count += 1
                continue

            if isinstance(pixels, psd_engine.PNG):
                # A new image: the PNG is packed as it is, and Blender decodes it when it is first drawn. This is
                # what pack() leaves too: a file image with packed data and no path.
                display_name = item.name
                layer_name = f"{psd_name}/{idx:03d}_{display_name}"
                img_name = f"{layer_name}_MASK" if is_mask else layer_name
                img = bpy.data.images.new(img_name, width=props.psd_width, height=props.psd_height, alpha=True)
                img.pack(data=pixels.data, data_len=len(pixels.data))
                img.source = 'FILE'
                tag_image(img, active_psd, item.path, idx, is_mask, item.layer_id)
                img[SRC_DIGEST] = digest
                _set_colorspace(img, 'Non-Color' if is_mask else 'sRGB')
                count += 1
                continue

            existed = img is not None
            if existed and pixels_match(img, pixels):
                tag_image(img, active_psd, item.path, idx, is_mask, item.layer_id)
                img[SRC_DIGEST] = digest
                unchanged_count += 1
                continue

            if not img:
                display_name = item.name
                layer_name = f"{psd_name}/{idx:03d}_{display_name}"
                img_name = f"{layer_name}_MASK" if is_mask else layer_name

                img = bpy.data.images.new(img_name, width=props.psd_width, height=props.psd_height, alpha=True)

            if img.size[0] != props.psd_width or img.size[1] != props.psd_height:
                img.scale(props.psd_width, props.psd_height)

            if len(pixels) > 0:
                img.pixels.foreach_set(pixels)

            tag_image(img, active_psd, item.path, idx, is_mask, item.layer_id)
            img[SRC_DIGEST] = digest
            if existed:
                rewritten.append(img)
            else:
                img.pack()

            _set_colorspace(img, 'Non-Color' if is_mask else 'sRGB')

            count += 1

        commit_external_pixels(context, rewritten)

        self.report({'INFO'}, f"Loaded {count} images ({unchanged_count} unchanged).")
        return {'FINISHED'}


class BPSD_OT_debug_rw_test(bpy.types.Operator):
    bl_idname = "bpsd.debug_rw_test"
    bl_label = "Debug: Read/Write Test"
    bl_description = "Debug: Read active PSD and write back as file_1.psd (bypassing engine)"

    def execute(self, context):
        props = context.scene.bpsd_props
        active_psd = props.active_psd_path

        if not active_psd or not os.path.exists(active_psd):
            self.report({'ERROR'}, "No active PSD file found.")
            return {'CANCELLED'}

        try:
            self.report({'INFO'}, f"Reading {active_psd}...")
            layered_file = psapi.LayeredFile.read(active_psd)

            dir_name = os.path.dirname(active_psd)
            file_name = os.path.basename(active_psd)
            name, ext = os.path.splitext(file_name)
            output_path = os.path.join(dir_name, f"{name}_1{ext}")

            self.report({'INFO'}, f"Writing to {output_path}...")
            layered_file.write(output_path)

            self.report({'INFO'}, "Debug RW Test Complete.")
            return {'FINISHED'}

        except Exception as e:
            self.report({'ERROR'}, f"Debug RW Failed: {e}")
            import traceback
            traceback.print_exc()
            return {'CANCELLED'}

class BPSD_OT_set_clipping_mask(bpy.types.Operator):
    bl_idname = "bpsd.set_clipping_mask"
    bl_label = "Clipping Mask"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def description(cls, context, properties):
        props = context.scene.bpsd_props
        index = props.active_layer_index
        if 0 <= index < len(props.layer_list) and props.layer_list[index].is_clipping_mask:
            return "Release the clipping mask"
        return "Clip the layer to the layer below (Create Clipping Mask)"

    @classmethod
    def poll(cls, context):
        props = context.scene.bpsd_props
        return 0 <= props.active_layer_index < len(props.layer_list)

    def execute(self, context):
        from . import layer_ops
        props = context.scene.bpsd_props
        item = props.layer_list[props.active_layer_index]
        clip = not item.is_clipping_mask
        layer_id, path = item.layer_id, item.path

        def change(psd_path):
            def edit(layered_file):
                layer, _, _ = psd_engine._require(layered_file, layer_id, path)
                layer.clipping_mask = clip
                return True
            return psd_engine._edit(psd_path, edit)
        return layer_ops.structure_edit(self, context, "Clipping Mask", change)
