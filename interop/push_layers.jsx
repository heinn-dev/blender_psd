// interop/push_layers.jsx
//
// Pushes changed layers from Blender straight into the open Photoshop document,
// instead of Blender rewriting the whole PSD and Photoshop reloading it.
//
// Per layer: select it, Select All, Clear, then fill with a pattern defined
// from the PNG Blender wrote. Compositing an opaque-free layer against a
// pattern reproduces the pixels including alpha, and because the layer is never
// created or destroyed its id, name, blend mode, opacity, mask and effects all
// survive. Merging a pasted layer down would lose most of that.
//
// arguments[0] = job folder containing job.json and the layer PNGs
//
// NOTE: `arguments` only exists at script scope, so read it before any function.

var BPSD_JOB_DIR = "";
if (typeof arguments !== 'undefined' && arguments.length > 0) {
    BPSD_JOB_DIR = String(arguments[0]).replace(/\\/g, "/").replace(/\/+$/, "");
}

var BPSD_PATTERN = "BPSD_TEMP_PATTERN";
var bpsdJob = null;
var bpsdDoc = null;
var bpsdApplied = [];
var bpsdSkipped = [];
var bpsdErrors = [];
var bpsdWasDirty = false;

// Reported back so Blender can show where a sync spends its time.
// ExtendScript is ES3: no Date.now().
function bpsdNow() { return new Date().getTime(); }
var bpsdStart = bpsdNow();
var bpsdTimings = { plan_ms: 0, apply_ms: 0, save_ms: 0 };

// Per-step breakdown for the layer being applied (open_png, fill, ...), so a
// slow layer shows which Photoshop operation is costing the time.
var bpsdSteps = null;
function bpsdMark(step, since) {
    var now = bpsdNow();
    if (bpsdSteps) bpsdSteps[step] = (bpsdSteps[step] || 0) + (now - since);
    return now;
}

function sid(s) { return stringIDToTypeID(s); }

function bpsdReadFile(path) {
    var f = new File(path);
    if (!f.exists) return null;
    f.encoding = "UTF-8";
    f.open("r");
    var text = f.read();
    f.close();
    return text;
}

function bpsdWriteFile(path, text) {
    try {
        var f = new File(path);
        f.encoding = "UTF-8";
        f.open("w");
        f.write(text);
        f.close();
        return true;
    } catch (e) {
        return false;
    }
}

function bpsdJsonEscape(s) {
    return String(s).replace(/\\/g, "\\\\").replace(/"/g, '\\"')
                    .replace(/[\r\n]/g, " ");
}

function bpsdWriteResult(ok, reason) {
    var parts = [];
    parts.push('"ok":' + (ok ? "true" : "false"));
    parts.push('"ps_was_dirty":' + (bpsdWasDirty ? "true" : "false"));
    if (reason) parts.push('"reason":"' + bpsdJsonEscape(reason) + '"');

    var layers = [];
    for (var i = 0; i < bpsdApplied.length; i++) {
        var a = bpsdApplied[i];
        var steps = [];
        for (var s in a.steps) {
            if (a.steps.hasOwnProperty(s)) steps.push('"' + s + '":' + a.steps[s]);
        }
        layers.push('{"name":"' + bpsdJsonEscape(a.name) + '","layer_id":' + a.id +
                    ',"matched_by":"' + a.how + '","is_mask":' + (a.isMask ? "true" : "false") +
                    ',"props_only":' + (a.propsOnly ? "true" : "false") +
                    ',"ms":' + (a.ms || 0) + ',"steps":{' + steps.join(",") + '}}');
    }
    parts.push('"layers":[' + layers.join(",") + ']');

    parts.push('"timings":{"plan_ms":' + bpsdTimings.plan_ms +
               ',"apply_ms":' + bpsdTimings.apply_ms +
               ',"save_ms":' + bpsdTimings.save_ms +
               ',"total_ms":' + (bpsdNow() - bpsdStart) + '}');

    var skips = [];
    for (var k = 0; k < bpsdSkipped.length; k++) {
        skips.push('"' + bpsdJsonEscape(bpsdSkipped[k]) + '"');
    }
    parts.push('"skipped":[' + skips.join(",") + ']');

    var errs = [];
    for (var j = 0; j < bpsdErrors.length; j++) {
        errs.push('"' + bpsdJsonEscape(bpsdErrors[j]) + '"');
    }
    parts.push('"errors":[' + errs.join(",") + ']');

    bpsdWriteFile(BPSD_JOB_DIR + "/result.json", "{" + parts.join(",") + "}");
}

// ---------------------------------------------------------------- lookup

function bpsdFindDoc(psdPath) {
    var want = new File(psdPath);
    for (var i = 0; i < app.documents.length; i++) {
        try {
            if (app.documents[i].fullName.fsName === want.fsName) return app.documents[i];
        } catch (e) {}
    }
    return null;
}

/*
 * layer_id is photoshopapi's value read from the file, which matches
 * Photoshop's runtime id exactly. The index path and name are fallbacks for
 * when a layer has been recreated in Photoshop since Blender last synced.
 */
function bpsdResolveLayer(doc, spec) {
    var byId = null, byPath = null, byName = null;

    function walk(layers, prefix) {
        for (var i = 0; i < layers.length; i++) {
            var L = layers[i];
            var p = (prefix === "") ? String(i) : prefix + "/" + i;

            if (spec.layer_id && !byId) {
                try { if (L.id === spec.layer_id) byId = L; } catch (e) {}
            }
            if (spec.layer_path && !byPath && p === spec.layer_path) byPath = L;
            if (spec.name && !byName && L.name === spec.name) byName = L;

            if (L.typename === "LayerSet") walk(L.layers, p);
        }
    }
    walk(doc.layers, "");

    if (byId) return { layer: byId, how: "id" };
    if (byPath) return { layer: byPath, how: "path" };
    if (byName) return { layer: byName, how: "name" };
    return { layer: null, how: "none" };
}

// ---------------------------------------------------------------- pattern

/*
 * The source document is closed in a finally: Define Pattern throws on a fully
 * transparent selection ("the selected area is empty"), and without this the
 * temp document was left open in Photoshop whenever that happened.
 *
 * Blender flags fully transparent layers as `clear` so they never reach here,
 * but any other Define Pattern failure must not leak a document either.
 */
function bpsdDefinePattern(pngPath) {
    var src = null;
    var t = bpsdNow();
    try {
        src = app.open(new File(pngPath));
        app.activeDocument = src;
        t = bpsdMark("open_png", t);
        src.selection.selectAll();

        var d = new ActionDescriptor();
        var r = new ActionReference();
        r.putClass(sid("pattern"));
        d.putReference(sid("null"), r);

        var r2 = new ActionReference();
        r2.putProperty(sid("selectionClass"), sid("selection"));
        r2.putEnumerated(sid("document"), sid("ordinal"), sid("targetEnum"));
        d.putReference(sid("using"), r2);
        d.putString(sid("name"), BPSD_PATTERN);

        executeAction(sid("make"), d, DialogModes.NO);
        src.selection.deselect();
        t = bpsdMark("define_pattern", t);
    } finally {
        if (src) {
            try { src.close(SaveOptions.DONOTSAVECHANGES); } catch (e) {}
        }
        bpsdMark("close_png", t);
    }
}

// An art layer with no pixels at all reports zero-size bounds.
function bpsdLayerIsEmpty(layer) {
    try {
        var b = layer.bounds;
        return (b[0].value === b[2].value) || (b[1].value === b[3].value);
    } catch (e) {
        return false;
    }
}

function bpsdFillPattern() {
    var d = new ActionDescriptor();
    d.putEnumerated(sid("using"), sid("fillContents"), sid("pattern"));

    var p = new ActionDescriptor();
    p.putString(sid("name"), BPSD_PATTERN);
    d.putObject(sid("pattern"), sid("pattern"), p);

    d.putUnitDouble(sid("opacity"), sid("percentUnit"), 100);
    d.putEnumerated(sid("mode"), sid("blendMode"), sid("normal"));

    executeAction(sid("fill"), d, DialogModes.NO);
}

function bpsdDeletePattern() {
    try {
        var d = new ActionDescriptor();
        var r = new ActionReference();
        r.putName(sid("pattern"), BPSD_PATTERN);
        d.putReference(sid("null"), r);
        executeAction(sid("delete"), d, DialogModes.NO);
    } catch (e) {}
}

function bpsdSelectMaskChannel() {
    var r = new ActionReference();
    r.putEnumerated(charIDToTypeID("Chnl"), charIDToTypeID("Chnl"), charIDToTypeID("Msk "));
    var d = new ActionDescriptor();
    d.putReference(charIDToTypeID("null"), r);
    executeAction(charIDToTypeID("slct"), d, DialogModes.NO);
}

/*
 * True only when the lock state was read and nothing that blocks Clear/Fill is
 * set. One ActionManager get is cheap; the three DOM lock setters it lets us
 * skip cost ~110ms per layer even when they change nothing. Anything
 * unexpected returns false, which just means "unlock as before".
 */
function bpsdLayerIsUnlocked(layer) {
    try {
        var r = new ActionReference();
        r.putIdentifier(charIDToTypeID("Lyr "), layer.id);
        var desc = executeActionGet(r);
        if (!desc.hasKey(sid("layerLocking"))) return false;

        var lk = desc.getObjectValue(sid("layerLocking"));
        var keys = ["protectAll", "protectComposite", "protectTransparency"];
        for (var i = 0; i < keys.length; i++) {
            if (!lk.hasKey(sid(keys[i])) || lk.getBoolean(sid(keys[i]))) return false;
        }
        return true;
    } catch (e) {
        return false;
    }
}

function bpsdHasMask(layer) {
    try {
        var r = new ActionReference();
        r.putIdentifier(charIDToTypeID("Lyr "), layer.id);
        var desc = executeActionGet(r);
        return desc.hasKey(sid("userMaskEnabled"));
    } catch (e) {
        return false;
    }
}

// ---------------------------------------------------------------- apply

/*
 * Accessing an invalid name on an ExtendScript enumeration throws rather than
 * returning undefined, so the lookup has to be guarded.
 */
function bpsdBlendMode(name) {
    try {
        var mode = BlendMode[name];
        return (mode === undefined) ? null : mode;
    } catch (e) {
        return null;
    }
}

/*
 * Read-only: works out what a spec would change, without touching anything.
 *
 * This exists so suspendHistory is only entered when there is real work.
 * Entering it unconditionally adds a history state - and marks the document
 * dirty - even when the callback does nothing.
 *
 * Blend mode and opacity apply to every layer type: text, smart objects,
 * adjustment layers and groups included. Photoshop stores opacity as a byte
 * and Blender carries it as 0..1, so the value round-trips stably through *100.
 */
function bpsdPlanProps(layer, spec) {
    var plan = { blend: null, opacity: null };

    if (spec.blend_mode) {
        var mode = bpsdBlendMode(spec.blend_mode);

        if (mode === null) {
            bpsdSkipped.push(layer.name + " (unknown blend mode " + spec.blend_mode + ")");
        } else if (spec.blend_mode === "PASSTHROUGH" && layer.typename !== "LayerSet") {
            // Pass Through only exists on groups; setting it elsewhere throws.
            bpsdSkipped.push(layer.name + " (pass through is groups only)");
        } else {
            try {
                if (layer.blendMode !== mode) plan.blend = mode;
            } catch (e) {
                bpsdErrors.push(layer.name + " blend mode: " + e);
            }
        }
    }

    if (spec.opacity !== undefined && spec.opacity !== null) {
        try {
            var want = spec.opacity * 100;
            if (Math.abs(layer.opacity - want) > 0.2) plan.opacity = want;
        } catch (e) {
            bpsdErrors.push(layer.name + " opacity: " + e);
        }
    }

    return plan;
}

function bpsdPlanLayer(spec) {
    var resolved = bpsdResolveLayer(bpsdDoc, spec);
    var layer = resolved.layer;

    if (!layer) {
        bpsdErrors.push("layer not found: " + (spec.name || spec.layer_path));
        return null;
    }

    var props = bpsdPlanProps(layer, spec);
    var fill = false;
    var clear = false;

    if (spec.file || spec.clear) {
        // Clearing and filling a text or smart-object layer would rasterise it.
        // Those are exactly the layers this whole approach exists to protect,
        // so this is a skip rather than an error: failing the job would send the
        // save down the legacy path, where photoshopapi rewrites the file and
        // damages the very layer we just declined to touch. Blend mode and
        // opacity still apply to it.
        if (!spec.is_mask && layer.kind !== LayerKind.NORMAL) {
            bpsdSkipped.push(layer.name + " (" + layer.kind + ")");
        } else if (spec.is_mask && !bpsdHasMask(layer)) {
            bpsdSkipped.push(layer.name + " (no layer mask)");
        } else if (spec.clear) {
            // Blender's image is fully transparent, so there is nothing to
            // define a pattern from - just empty the layer. Already-empty
            // layers are left alone so the job stays a no-op.
            clear = !bpsdLayerIsEmpty(layer);
        } else {
            fill = true;
        }
    }

    if (!fill && !clear && props.blend === null && props.opacity === null) return null;

    return {
        spec: spec, layer: layer, how: resolved.how,
        props: props, fill: fill, clear: clear
    };
}

function bpsdApplyOne(item) {
    var layer = item.layer;
    var spec = item.spec;

    // Define the pattern before mutating anything: it is the step that can
    // fail, and doing it first keeps a failed layer entirely untouched rather
    // than leaving it with a new blend mode but its old pixels. Only opens a
    // document when there is something to define a pattern from.
    if (item.fill) bpsdDefinePattern(BPSD_JOB_DIR + "/" + spec.file);

    var t = bpsdNow();
    if (item.props.blend !== null) layer.blendMode = item.props.blend;
    if (item.props.opacity !== null) layer.opacity = item.props.opacity;
    t = bpsdMark("props", t);

    if (!item.fill && !item.clear) {
        bpsdApplied.push({
            name: layer.name, id: layer.id, how: item.how,
            isMask: false, propsOnly: true
        });
        return;
    }

    app.activeDocument = bpsdDoc;
    bpsdDoc.activeLayer = layer;
    t = bpsdMark("activate_doc", t);

    if (!bpsdLayerIsUnlocked(layer)) {
        try {
            layer.allLocked = false;
            layer.pixelsLocked = false;
            layer.transparentPixelsLocked = false;
        } catch (e) {}
    }
    t = bpsdMark("unlock", t);

    if (item.clear) {
        bpsdDoc.activeChannels = bpsdDoc.componentChannels;
        bpsdDoc.selection.selectAll();
        bpsdDoc.selection.clear();
        bpsdDoc.selection.deselect();
        bpsdMark("clear", t);

        bpsdApplied.push({
            name: layer.name, id: layer.id, how: item.how,
            isMask: false, propsOnly: false
        });
        return;
    }

    if (spec.is_mask) {
        bpsdSelectMaskChannel();
        bpsdDoc.selection.selectAll();
        t = bpsdMark("select", t);
        // A mask has no alpha, so the opaque pattern overwrites it outright.
        bpsdFillPattern();
        t = bpsdMark("fill", t);
        bpsdDoc.selection.deselect();
        bpsdDoc.activeChannels = bpsdDoc.componentChannels;
        t = bpsdMark("deselect", t);
    } else {
        // Target pixels, not the mask, or Clear would wipe the mask instead.
        bpsdDoc.activeChannels = bpsdDoc.componentChannels;
        bpsdDoc.selection.selectAll();
        t = bpsdMark("select", t);
        bpsdDoc.selection.clear();
        t = bpsdMark("clear", t);
        bpsdFillPattern();
        t = bpsdMark("fill", t);
        bpsdDoc.selection.deselect();
        t = bpsdMark("deselect", t);
    }

    bpsdDeletePattern();
    bpsdMark("delete_pattern", t);

    bpsdApplied.push({
        name: layer.name,
        id: layer.id,
        how: item.how,
        isMask: !!spec.is_mask
    });
}

// Called through suspendHistory so the whole sync collapses into one undo step.
var bpsdPlanned = [];

function bpsdApplyAll() {
    for (var i = 0; i < bpsdPlanned.length; i++) {
        try {
            var before = bpsdApplied.length;
            var t0 = bpsdNow();
            bpsdSteps = {};
            bpsdApplyOne(bpsdPlanned[i]);
            if (bpsdApplied.length > before) {
                bpsdApplied[bpsdApplied.length - 1].ms = bpsdNow() - t0;
                bpsdApplied[bpsdApplied.length - 1].steps = bpsdSteps;
            }
            bpsdSteps = null;
        } catch (e) {
            bpsdErrors.push((bpsdPlanned[i].layer.name || "?") + ": " + e);
            bpsdDeletePattern();
        }
    }
}

// ---------------------------------------------------------------- main

function bpsdMain() {
    if (!BPSD_JOB_DIR) return;

    var text = bpsdReadFile(BPSD_JOB_DIR + "/job.json");
    if (!text) {
        bpsdWriteResult(false, "bad_job");
        return;
    }

    // ExtendScript has no JSON parser, but JSON is valid JS and we wrote it.
    bpsdJob = eval("(" + text + ")");

    bpsdDoc = bpsdFindDoc(bpsdJob.psd_path);
    if (!bpsdDoc) {
        bpsdWriteResult(false, "not_open");
        return;
    }

    bpsdWasDirty = (bpsdDoc.saved === false);

    /*
     * Unsaved work in Photoshop used to abort the sync, because the old path
     * reloaded the whole document and would have thrown that work away. This
     * path only rewrites the specific layers Blender owns, so it is safe to
     * proceed - but the save below does commit the user's in-progress edits
     * too, so the fact is reported back and surfaced in Blender.
     */
    if (bpsdJob.require_clean && bpsdWasDirty) {
        bpsdWriteResult(false, "ps_dirty");
        return;
    }

    var prevDialogs = app.displayDialogs;
    var prevRuler = app.preferences.rulerUnits;
    app.displayDialogs = DialogModes.NO;
    app.preferences.rulerUnits = Units.PIXELS;

    try {
        // Plan first, without touching the document: entering suspendHistory
        // adds a history state and dirties the document even if nothing is
        // applied, so a job that turns out to be all skips must not enter it.
        var tPlan = bpsdNow();
        for (var i = 0; i < bpsdJob.layers.length; i++) {
            try {
                var item = bpsdPlanLayer(bpsdJob.layers[i]);
                if (item) bpsdPlanned.push(item);
            } catch (e) {
                bpsdErrors.push((bpsdJob.layers[i].name || "?") + ": " + e);
            }
        }
        bpsdTimings.plan_ms = bpsdNow() - tPlan;

        if (bpsdPlanned.length > 0) {
            var tApply = bpsdNow();
            bpsdDoc.suspendHistory("BlenderPSD Sync", "bpsdApplyAll()");
            bpsdTimings.apply_ms = bpsdNow() - tApply;
        }

        // Skips do not block the save, but if everything was skipped there is
        // nothing to write and a save would only cost a full re-encode.
        if (bpsdErrors.length === 0 && bpsdApplied.length > 0 && bpsdJob.save !== false) {
            // Photoshop's own save is also what regenerates the flattened
            // composite that Blender previews.
            var tSave = bpsdNow();
            bpsdDoc.save();
            bpsdTimings.save_ms = bpsdNow() - tSave;
        }
    } catch (e) {
        bpsdErrors.push("apply: " + e);
    }

    app.displayDialogs = prevDialogs;
    app.preferences.rulerUnits = prevRuler;

    bpsdWriteResult(bpsdErrors.length === 0, bpsdErrors.length ? "error" : null);
}

bpsdMain();
