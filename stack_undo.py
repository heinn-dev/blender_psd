"""Ctrl+Z for layer stack edits.

A stack edit (move, add, delete, group, mask, clipping, layer style switches) rewrites the PSD, which Blender's undo
knows nothing about. So each edit gets a revision number, kept in the scene (BPSD_SceneProperties.psd_revision),
where Blender's undo restores it with the layer list; and the file as it was at each revision is kept here. After an
undo or redo, sync() puts back the file that matches the scene's revision, refreshes Photoshop and reloads the panel.

Snapshots are hard links where the file system allows: the edits write a new file and swap it in
(psd_engine._write_psd), so the link keeps the old one at no cost. The rare in-place write first turns links to the
live file into copies (detach). A snapshot is taken right before each edit, so it holds pixel saves made since the
last one; the state an undo leaves is kept as well, for redo.

The file is never put back over changes made outside Blender: if it isn't the one Blender last wrote or read, or
Photoshop has unsaved changes to it, the undo only reloads the panel and says why. A reload that finds another layer
structure (Photoshop moved layers) ends the history for that file; one that finds the same structure (Photoshop
saving what Blender pushed to it) keeps it. A reload that finds other pixels trims Blender's undo history itself
(ui_ops.commit_external_pixels).

The reload after an undo runs from a timer: reading pixels can push an undo step, which an undo handler must not.
"""
import atexit
import os
import shutil
import tempfile
import time

import bpy

from . import psd_engine

MAX_SNAPSHOTS = 64
PREFIX = "bpsd_undo_"
STALE_AGE = 2 * 24 * 3600      # a folder left by a Blender that crashed

_dir = None
_snaps = {}         # (path key, revision) -> snapshot file
_order = []         # snapshot keys, oldest first
_file_rev = {}      # path key -> the revision the file on disk is
_known = {}         # path key -> (mtime_ns, size) of the file Blender last wrote or read
_parent = {}        # revision -> the revision its edit started from
_pixels = {}        # revision -> its edit changed pixels of loaded layers (masks)
_next = 1
_pending = []       # work for after the undo handler, see _later


def _key(path):
    return os.path.normcase(os.path.abspath(path))


def _stat(path):
    try:
        st = os.stat(path)
        return st.st_mtime_ns, st.st_size
    except OSError:
        return None


def _snapshot_dir():
    global _dir
    if _dir is None or not os.path.isdir(_dir):
        _dir = tempfile.mkdtemp(prefix=f"{PREFIX}{os.getpid()}_")
    return _dir


def _drop(snap_key):
    path = _snaps.pop(snap_key, None)
    if snap_key in _order:
        _order.remove(snap_key)
    if path:
        try:
            os.remove(path)
        except OSError:
            pass


def _take(path, rev):
    """Keep the file at path as revision rev's snapshot."""
    k = (_key(path), rev)
    _drop(k)
    root, ext = os.path.splitext(path)
    dst = os.path.join(_snapshot_dir(), f"{len(_order)}_{rev}_{abs(hash(k[0])) % 10**8}{ext}")
    if os.path.exists(dst):
        os.remove(dst)
    try:
        os.link(path, dst)
    except OSError:
        shutil.copyfile(path, dst)          # another drive, or a file system without links
    _snaps[k] = dst
    _order.append(k)
    while len(_order) > MAX_SNAPSHOTS:
        _drop(_order[0])


def detach(path):
    """path is about to be written in place: snapshots that are links to it become copies."""
    try:
        live = os.stat(path)
    except OSError:
        return
    if live.st_nlink <= 1:
        return
    for k, snap in list(_snaps.items()):
        try:
            if os.path.samefile(snap, path):
                tmp = snap + ".copy"
                shutil.copyfile(path, tmp)
                os.replace(tmp, snap)
        except OSError as e:
            print(f"BPSD: could not separate undo snapshot {snap}: {e}")
            _drop(k)


def written(path):
    """Blender wrote or read the file: this is the file it knows."""
    _known[_key(path)] = _stat(path)


def before_edit(path, rev):
    """Right before a stack edit of the file at revision rev."""
    k = _key(path)
    if k not in _file_rev:
        _file_rev[k] = rev
    try:
        _take(path, rev)
    except OSError as e:
        print(f"BPSD: no undo snapshot of {path}: {e}")


def after_edit(path, rev, pixels):
    """The edit from revision rev went through: returns the new revision for the scene."""
    global _next
    _next = max(_next, rev + 1)
    new = _next
    _next += 1
    _parent[new] = rev
    _pixels[new] = bool(pixels)
    k = _key(path)
    _file_rev[k] = new
    written(path)
    return new


def read(path, structure_changed):
    """connect_psd read the file. Not the one Blender last wrote: Photoshop (or anything else) wrote it."""
    k = _key(path)
    stat = _stat(path)
    if stat == _known.get(k):
        return
    if structure_changed and k in _file_rev:
        forget(path)
    _known[k] = stat


def forget(path):
    """No undoing the file's stack edits anymore."""
    k = _key(path)
    for sk in [sk for sk in _snaps if sk[0] == k]:
        _drop(sk)
    _file_rev.pop(k, None)


def no_edit(path, rev):
    """The edit changed nothing: the snapshot before it would only be a link to the live file."""
    _drop((_key(path), rev))


def _between(a, b):
    """The edits from revision a to b, or None if the history doesn't connect them."""
    def chain(r):
        out = [r]
        while r in _parent:
            r = _parent[r]
            out.append(r)
        return out
    ca, cb = chain(a), chain(b)
    common = next((r for r in ca if r in cb), None)
    if common is None:
        return None
    return ca[:ca.index(common)] + cb[:cb.index(common)]


def _restore(snap, path):
    root, ext = os.path.splitext(path)
    tmp = f"{root}.bpsd-tmp{ext}"
    shutil.copyfile(snap, tmp)
    try:
        os.replace(tmp, path)
    except OSError:
        detach(path)
        shutil.copyfile(tmp, path)
        os.remove(tmp)


def sync(scene):
    """After an undo or redo: make the PSD on disk the one for the scene's revision."""
    props = getattr(scene, "bpsd_props", None)
    if props is None or not props.active_psd_path:
        return
    path = props.active_psd_path
    k = _key(path)
    want = props.psd_revision
    have = _file_rev.get(k)
    if have is None or have == want or not os.path.exists(path):
        return

    from . import ui_ops, sync_prefs

    def keep_file(why):
        # The scene went back but the file can't: show what the file has, and say so
        forget(path)
        print(f"BPSD: {why}")
        _later(lambda: (_report(why), _reconnect(path, True)))

    snap = _snaps.get((k, want))
    if snap is None or not os.path.exists(snap):
        keep_file("The layer stack edit can't be undone in the PSD anymore (its snapshot is gone): reloaded the file.")
        return
    if _stat(path) != _known.get(k):
        keep_file("The PSD changed outside Blender since that edit: it was kept, and reloaded.")
        return
    to_ps = sync_prefs.sync_to_ps(props)
    if to_ps and ui_ops.is_photoshop_file_unsaved(path) is True:
        keep_file("Photoshop has unsaved changes to this PSD: the layer stack edit was not undone in the file.")
        return

    edits = _between(have, want)
    pixels = True if edits is None else any(_pixels.get(r, False) for r in edits)
    try:
        _take(path, have)                   # for redo
        _restore(snap, path)
    except OSError as e:
        keep_file(f"Could not put back the PSD from before the edit: {e}")
        return
    _file_rev[k] = want
    written(path)
    # So the disk watcher doesn't take the put-back file for Photoshop's
    props.last_known_mtime_str = str(os.path.getmtime(path))

    if to_ps:
        ui_ops.run_photoshop_refresh(path)
    else:
        props.ps_stale = True
    _later(lambda: _reconnect(path, pixels))


def _reconnect(path, pixels):
    props = bpy.context.scene.bpsd_props
    if props.active_psd_path and _key(props.active_psd_path) == _key(path):
        bpy.ops.bpsd.connect_psd('EXEC_DEFAULT', reload_pixels=pixels)
        from . import psd_preview
        psd_preview.request(props)


def is_pending():
    return bool(_pending)


def _later(fn):
    """Run fn from a timer, with a window, once the undo handler is done."""
    _pending.append(fn)
    if not bpy.app.timers.is_registered(flush):
        bpy.app.timers.register(flush, first_interval=0.0)


def flush():
    """Run what undo left for later (a stack edit calls it first, so it starts from the reloaded panel)."""
    work = _pending[:]
    _pending.clear()
    if not work:
        return None
    wm = bpy.context.window_manager
    window = bpy.context.window or (wm.windows[0] if wm and wm.windows else None)
    for fn in work:
        try:
            if window is not None and bpy.context.window is None:
                with bpy.context.temp_override(window=window, screen=window.screen):
                    fn()
            else:
                fn()
        except Exception as e:
            print(f"BPSD: after undo: {e}")
    return None


def _report(text):
    """Undo has no operator to report through: a popup says why the file didn't follow."""
    if bpy.app.background:
        return
    def draw(self, context):
        for line in (text[i:i + 70] for i in range(0, len(text), 70)):
            self.layout.label(text=line)
    try:
        bpy.context.window_manager.popup_menu(draw, title="Layer stack undo", icon='ERROR')
    except Exception as e:
        print(f"BPSD: {e}")


def reset():
    """A .blend was loaded: its undo history is new, so is this."""
    global _dir
    _pending.clear()
    for k in list(_snaps):
        _drop(k)
    _file_rev.clear()
    _known.clear()
    _parent.clear()
    _pixels.clear()
    if _dir and os.path.isdir(_dir):
        shutil.rmtree(_dir, ignore_errors=True)
    _dir = None


def _sweep():
    """Remove snapshot folders that Blenders which didn't quit normally left in the temp folder."""
    root = tempfile.gettempdir()
    try:
        names = os.listdir(root)
    except OSError:
        return
    now = time.time()
    for name in names:
        if name.startswith(PREFIX):
            folder = os.path.join(root, name)
            try:
                if now - os.path.getmtime(folder) > STALE_AGE:
                    shutil.rmtree(folder, ignore_errors=True)
            except OSError:
                pass


def register():
    _sweep()
    psd_engine.before_overwrite = detach
    psd_engine.after_write = written
    atexit.register(reset)


def unregister():
    psd_engine.before_overwrite = None
    psd_engine.after_write = None
    try:
        atexit.unregister(reset)
    except Exception:
        pass
    reset()
