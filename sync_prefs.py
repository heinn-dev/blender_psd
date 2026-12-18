"""What syncing with Photoshop does: the add-on preferences hold the settings, each scene's Sync switch
(BPSD_SceneProperties.sync_enabled) pauses all of it at once. With sync paused the PSD stays editable from
Blender: saving still writes the file, Photoshop just isn't told and changes on disk aren't read.
"""
import bpy

# Used when the preferences aren't there (the package isn't registered as an add-on, e.g. in tests)
DEFAULTS = {
    "sync_from_ps": True,
    "sync_to_ps": True,
    "push_directly": True,
    "open_in_ps_on_connect": True,
    "save_on_image_save": True,
    "save_on_blend_save": True,
    "gpu_composite": True,
}


def prefs():
    addon = bpy.context.preferences.addons.get(__package__)
    return addon.preferences if addon is not None else None


def _pref(name):
    p = prefs()
    return bool(getattr(p, name)) if p is not None and hasattr(p, name) else DEFAULTS[name]


def sync_from_ps(props):
    """Reload layers when the PSD changes on disk."""
    return props.sync_enabled and _pref("sync_from_ps")


def sync_to_ps(props):
    """Update the document in Photoshop after writing the PSD."""
    return props.sync_enabled and _pref("sync_to_ps")


def push_directly(props):
    """Push saves into the document open in Photoshop rather than rewriting the file."""
    return sync_to_ps(props) and _pref("push_directly")


def open_on_connect(props):
    """Open the PSD in a running Photoshop when connecting."""
    return props.sync_enabled and _pref("open_in_ps_on_connect")


def save_on_image_save():
    return _pref("save_on_image_save")


def save_on_blend_save():
    return _pref("save_on_blend_save")


def gpu_composite():
    """Composite the layer stack on the GPU instead of in a shader node tree (gpu_comp)."""
    return _pref("gpu_composite")


def gpu_composite_changed(self, context):
    """Rebuild the connected PSD's node group for the new setting."""
    try:
        props = context.scene.bpsd_props if context.scene else None
        if props is not None and props.active_psd_path:
            bpy.ops.bpsd.update_psd_nodes('EXEC_DEFAULT')
    except Exception as e:
        print(f"BPSD: could not rebuild the PSD node group: {e}")


def draw_preferences(layout, p):
    box = layout.box()
    box.label(text="Photoshop Sync", icon='UV_SYNC_SELECT')
    col = box.column(align=True)
    col.prop(p, "sync_from_ps")
    col.prop(p, "sync_to_ps")
    sub = col.column(align=True)
    sub.active = p.sync_to_ps
    sub.prop(p, "push_directly")
    col.prop(p, "open_in_ps_on_connect")
    col = box.column(align=True)
    col.label(text="Save to the PSD:")
    col.prop(p, "save_on_image_save")
    col.prop(p, "save_on_blend_save")

    box = layout.box()
    box.label(text="Preview", icon='SHADING_RENDERED')
    box.prop(p, "gpu_composite")
