// interop/push_layers.jsx
//
// Pushes changed layers from Blender straight into the open Photoshop document,
// instead of Blender rewriting the whole PSD and Photoshop reloading it.
//
// Per layer: select it, Select All, Clear, then fill with a pattern defined
// from its rectangle of the atlas PNG Blender wrote. Filling an emptied layer
// with a pattern reproduces the pixels including alpha, and because the layer
// is never created or destroyed its id, name, blend mode, opacity, mask and
// effects all survive. Merging a pasted layer down would lose most of that.
//
// arguments[0] = job folder containing job.json and the atlas PNG(s)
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
var bpsdNotes = [];
var bpsdWasDirty = false;

// Reported back so Blender can show where a sync spends its time.
// ExtendScript is ES3: no Date.now().
function bpsdNow() { return new Date().getTime(); }
var bpsdStart = bpsdNow();
var bpsdTimings = { plan_ms: 0, apply_ms: 0, save_ms: 0, define_ms: 0, open_ms: 0, close_ms: 0 };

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
               ',"define_ms":' + bpsdTimings.define_ms +
               ',"open_ms":' + bpsdTimings.open_ms +
               ',"close_ms":' + bpsdTimings.close_ms +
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

    var notes = [];
    for (var n = 0; n < bpsdNotes.length; n++) {
        notes.push('"' + bpsdJsonEscape(bpsdNotes[n]) + '"');
    }
    parts.push('"notes":[' + notes.join(",") + ']');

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
 * Every pattern a job needs is defined up front, before any layer is touched.
 * Blender stacks a job's layer images into an atlas PNG: specs share its
 * `file` and each names its `rect` (no rect means the whole file). Photoshop
 * then opens and closes one document per atlas instead of one per layer -
 * that open/close/switch round trip was ~500ms of the ~1s each layer cost.
 *
 * Source documents are closed in a finally: Define Pattern throws on a fully
 * transparent selection ("the selected area is empty"), and a throw must not
 * leak a document. Blender sends fully transparent layers as `clear` instead.
 */
function bpsdSelectRect(rect) {
    var d = new ActionDescriptor();
    var r = new ActionReference();
    r.putProperty(cTID("Chnl"), cTID("fsel"));
    d.putReference(cTID("null"), r);
    var box = new ActionDescriptor();
    box.putUnitDouble(cTID("Top "), cTID("#Pxl"), rect.y);
    box.putUnitDouble(cTID("Left"), cTID("#Pxl"), rect.x);
    box.putUnitDouble(cTID("Btom"), cTID("#Pxl"), rect.y + rect.h);
    box.putUnitDouble(cTID("Rght"), cTID("#Pxl"), rect.x + rect.w);
    d.putObject(cTID("T   "), cTID("Rctn"), box);
    executeAction(cTID("setd"), d, DialogModes.NO);
}

function bpsdMakePattern(name) {
    var d = new ActionDescriptor();
    var r = new ActionReference();
    r.putClass(sid("pattern"));
    d.putReference(sid("null"), r);

    var r2 = new ActionReference();
    r2.putProperty(sid("selectionClass"), sid("selection"));
    r2.putEnumerated(sid("document"), sid("ordinal"), sid("targetEnum"));
    d.putReference(sid("using"), r2);
    d.putString(sid("name"), name);

    executeAction(sid("make"), d, DialogModes.NO);
}

// An item whose pattern cannot be made is marked failed, and nothing of it is
// applied - not even its blend mode or opacity.
function bpsdDefineAll(planned) {
    var sources = [];
    var byFile = {};
    for (var i = 0; i < planned.length; i++) {
        var item = planned[i];
        if (!item.fill) continue;
        var file = item.spec.file;
        if (!byFile[file]) { byFile[file] = { file: file, items: [] }; sources.push(byFile[file]); }
        byFile[file].items.push(item);
    }

    for (var s = 0; s < sources.length; s++) {
        var src = null;
        var items = sources[s].items;
        try {
            var t = bpsdNow();
            src = app.open(new File(BPSD_JOB_DIR + "/" + sources[s].file));
            bpsdTimings.open_ms += bpsdNow() - t;

            for (var k = 0; k < items.length; k++) {
                var it = items[k];
                var t0 = bpsdNow();
                try {
                    if (it.spec.rect) bpsdSelectRect(it.spec.rect); else bpsdSetSelection(true);
                    bpsdMakePattern(it.pattern);
                    it.patternLive = true;
                    it.defineMs = bpsdNow() - t0;
                } catch (e) {
                    bpsdErrors.push(it.layer.name + ": " + e);
                    it.failed = true;
                }
            }
        } catch (e) {
            for (var m = 0; m < items.length; m++) {
                if (!items[m].patternLive) {
                    items[m].failed = true;
                    bpsdErrors.push(items[m].layer.name + ": " + e);
                }
            }
        } finally {
            if (src) {
                var tc = bpsdNow();
                try { src.close(SaveOptions.DONOTSAVECHANGES); } catch (e2) {}
                bpsdTimings.close_ms += bpsdNow() - tc;
            }
        }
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

function bpsdFillPattern(name) {
    var d = new ActionDescriptor();
    d.putEnumerated(sid("using"), sid("fillContents"), sid("pattern"));

    var p = new ActionDescriptor();
    p.putString(sid("name"), name);
    d.putObject(sid("pattern"), sid("pattern"), p);

    d.putUnitDouble(sid("opacity"), sid("percentUnit"), 100);
    d.putEnumerated(sid("mode"), sid("blendMode"), sid("normal"));

    executeAction(sid("fill"), d, DialogModes.NO);
}

function bpsdDeletePattern(item) {
    if (!item.patternLive) return;
    item.patternLive = false;
    try {
        var d = new ActionDescriptor();
        var r = new ActionReference();
        r.putName(sid("pattern"), item.pattern);
        d.putReference(sid("null"), r);
        executeAction(sid("delete"), d, DialogModes.NO);
    } catch (e) {}
}

function bpsdSelectLayer(layer) {
    var r = new ActionReference();
    r.putIdentifier(cTID("Lyr "), layer.id);
    var d = new ActionDescriptor();
    d.putReference(cTID("null"), r);
    d.putBoolean(cTID("MkVs"), false);
    executeAction(cTID("slct"), d, DialogModes.NO);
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

function cTID(s) { return charIDToTypeID(s); }

// Target the layer's pixels (the RGB composite), not its mask.
function bpsdSelectComposite() {
    var r = new ActionReference();
    r.putEnumerated(cTID("Chnl"), cTID("Chnl"), cTID("RGB "));
    var d = new ActionDescriptor();
    d.putReference(cTID("null"), r);
    executeAction(cTID("slct"), d, DialogModes.NO);
}

function bpsdSetSelection(toAll) {
    var d = new ActionDescriptor();
    var r = new ActionReference();
    r.putProperty(cTID("Chnl"), cTID("fsel"));
    d.putReference(cTID("null"), r);
    d.putEnumerated(cTID("T   "), cTID("Ordn"), cTID(toAll ? "Al  " : "None"));
    executeAction(cTID("setd"), d, DialogModes.NO);
}

function bpsdClearSelection() { executeAction(cTID("Dlt "), undefined, DialogModes.NO); }

/*
 * Photoshop refuses to Clear or Fill a hidden layer ("The command Delete is
 * not currently available"), and Blender may well paint one (hidden in the
 * PSD, shown by a Blender override). Show it for the edit, hide it again; it
 * all lands in the job's single history step.
 */
function bpsdEditPixels(layer, edit) {
    var hidden = false;
    try { hidden = !layer.visible; } catch (e) {}
    if (hidden) layer.visible = true;
    try {
        edit();
    } finally {
        // Never leave the document with everything selected, whatever threw
        try { bpsdSetSelection(false); } catch (e) {}
        if (hidden) {
            try { layer.visible = false; } catch (e) {}
        }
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
 * returning undefined, so the lookup has to be guarded. The DOM calls the
 * Color mode COLORBLEND; every other name matches photoshopapi's.
 */
function bpsdBlendMode(name) {
    try {
        var mode = BlendMode[name === "COLOR" ? "COLORBLEND" : name];
        return (mode === undefined) ? null : mode;
    } catch (e) {
        return null;
    }
}

// ---------------------------------------------------------------- gradient maps

/*
 * Method and gradient name of the selected gradient map layer. Photoshop 2023
 * only exposes the layer's raw 'grdm' block (legacyContentData): u16 version,
 * reversed, dithered, a 4-char method key in version 3 (Classic in version 1),
 * then the name as a u32 length and UTF-16 characters.
 */
function bpsdGradientMapInfo() {
    var r = new ActionReference();
    r.putEnumerated(cTID("Lyr "), cTID("Ordn"), cTID("Trgt"));
    var raw = executeActionGet(r).getList(sid("adjustment")).getObjectValue(0).getData(sid("legacyContentData"));
    var p = 0;
    function u8() { return raw.charCodeAt(p++) & 0xff; }
    function u16() { var hi = u8(); return (hi << 8) | u8(); }
    function u32() { var hi = u16(); return hi * 65536 + u16(); }

    var version = u16();
    p += 2;
    var method = "classic";
    if (version === 3) {
        method = typeIDToStringID(charIDToTypeID(raw.substr(p, 4)));
        p += 4;
    }
    var name = "";
    var len = u32();
    for (var i = 0; i < len; i++) {
        var ch = u16();
        if (ch) name += String.fromCharCode(ch);
    }
    return { method: method, name: name };
}

/*
 * Replace the selected gradient map's settings. g is psd_engine's format:
 * { method, reversed, dithered, smoothness, stops: [[location, midpoint, r, g, b]] }
 * with everything 0..1. Transparency is reset to fully opaque, which gradient
 * maps ignore anyway; the gradient keeps its name.
 */
function bpsdSetGradientMap(g, name) {
    function clamp01(v) { return Math.max(0, Math.min(1, Number(v))); }

    var colors = new ActionList();
    for (var i = 0; i < g.stops.length; i++) {
        var st = g.stops[i];
        var rgb = new ActionDescriptor();
        rgb.putDouble(sid("red"), clamp01(st[2]) * 255);
        rgb.putDouble(sid("grain"), clamp01(st[3]) * 255);
        rgb.putDouble(sid("blue"), clamp01(st[4]) * 255);
        var stop = new ActionDescriptor();
        stop.putObject(sid("color"), sid("RGBColor"), rgb);
        stop.putEnumerated(sid("type"), sid("colorStopType"), sid("userStop"));
        stop.putInteger(sid("location"), Math.round(clamp01(st[0]) * 4096));
        stop.putInteger(sid("midpoint"), Math.round(clamp01(st[1]) * 100));
        colors.putObject(sid("colorStop"), stop);
    }

    var transparency = new ActionList();
    var ends = [0, 4096];
    for (var t = 0; t < ends.length; t++) {
        var ts = new ActionDescriptor();
        ts.putUnitDouble(sid("opacity"), sid("percentUnit"), 100);
        ts.putInteger(sid("location"), ends[t]);
        ts.putInteger(sid("midpoint"), 50);
        transparency.putObject(sid("transferSpec"), ts);
    }

    var grad = new ActionDescriptor();
    grad.putString(sid("name"), name || "Custom");
    grad.putEnumerated(sid("gradientForm"), sid("gradientForm"), sid("customStops"));
    var smoothness = (g.smoothness === undefined || g.smoothness === null) ? 1 : g.smoothness;
    grad.putDouble(sid("interfaceIconFrameDimmed"), Math.round(clamp01(smoothness) * 4096));
    grad.putList(sid("colors"), colors);
    grad.putList(sid("transparency"), transparency);

    var gm = new ActionDescriptor();
    gm.putObject(sid("gradient"), sid("gradientClassEvent"), grad);
    gm.putBoolean(sid("reverse"), !!g.reversed);
    gm.putBoolean(sid("dither"), !!g.dithered);
    if (g.method) {
        gm.putEnumerated(sid("gradientsInterpolationMethod"), sid("gradientInterpolationMethodType"), sid(g.method));
    }

    var ref = new ActionReference();
    ref.putEnumerated(sid("contentLayer"), sid("ordinal"), sid("targetEnum"));
    var desc = new ActionDescriptor();
    desc.putReference(sid("null"), ref);
    desc.putObject(sid("to"), sid("gradientMapClass"), gm);
    executeAction(sid("set"), desc, DialogModes.NO);
}

/*
 * Set the posterize levels of a posterize layer. p is { levels: 2..255 }.
 */
function bpsdApplyPosterize(layer, p) {
    bpsdSelectLayer(layer);
    var ref = new ActionReference();
    ref.putEnumerated(sid("adjustmentLayer"), sid("ordinal"), sid("targetEnum"));
    var post = new ActionDescriptor();
    post.putInteger(sid("levels"), Math.max(2, Math.min(255, Math.round(Number(p.levels)))));
    var desc = new ActionDescriptor();
    desc.putReference(sid("null"), ref);
    desc.putObject(sid("to"), sid("posterize"), post);
    executeAction(sid("set"), desc, DialogModes.NO);
}

/*
 * Set the levels of a levels layer. lv is { master: record, channels: [record, ...] } with records
 * [input black, input white, output black, output white, gamma] (see psd_engine._levels_settings).
 * The composite and all three colour channels are always set, so none keeps an older value.
 */
function bpsdApplyLevels(layer, lv) {
    var DEFAULT = [0, 255, 0, 255, 1.0];
    function clampInt(v, lo, hi) { return Math.max(lo, Math.min(hi, Math.round(Number(v)))); }
    function adjustment(channel, r) {
        r = r || DEFAULT;
        var a = new ActionDescriptor();
        var cref = new ActionReference();
        cref.putEnumerated(sid("channel"), sid("channel"), sid(channel));
        a.putReference(sid("channel"), cref);
        var black = clampInt(r[0], 0, 253), white = clampInt(r[1], black + 2, 255);
        var input = new ActionList();
        input.putInteger(black);
        input.putInteger(white);
        a.putList(sid("input"), input);
        a.putDouble(sid("gamma"), Math.max(0.1, Math.min(9.99, Number(r[4]))));
        var output = new ActionList();
        output.putInteger(clampInt(r[2], 0, 255));
        output.putInteger(clampInt(r[3], 0, 255));
        a.putList(sid("output"), output);
        return a;
    }

    bpsdSelectLayer(layer);
    var channels = lv.channels || [];
    var list = new ActionList();
    list.putObject(sid("levelsAdjustment"), adjustment("composite", lv.master));
    var names = ["red", "green", "blue"];
    for (var i = 0; i < names.length; i++) {
        // Grayscale documents keep one record for all channels
        list.putObject(sid("levelsAdjustment"), adjustment(names[i], channels.length < 3 ? channels[0] : channels[i]));
    }
    var levels = new ActionDescriptor();
    levels.putEnumerated(sid("presetKind"), sid("presetKindType"), sid("presetKindCustom"));
    levels.putList(sid("adjustment"), list);

    var ref = new ActionReference();
    ref.putEnumerated(sid("adjustmentLayer"), sid("ordinal"), sid("targetEnum"));
    var desc = new ActionDescriptor();
    desc.putReference(sid("null"), ref);
    desc.putObject(sid("to"), sid("levels"), levels);
    executeAction(sid("set"), desc, DialogModes.NO);
}

/*
 * Set the hue/saturation of a hue/saturation layer. hs is psd_engine._hue_sat_settings' format: colorize,
 * colorization and master as [hue, saturation, lightness], six ranges as [falloff start, range start,
 * range end, falloff end, hue, saturation, lightness]. Photoshop's action carries either the adjustment or
 * the colorization, so a colorized layer is set twice: its adjustment first, then the colorization on top.
 */
function bpsdApplyHueSaturation(layer, hs) {
    function clampInt(v, lo, hi) { return Math.max(lo, Math.min(hi, Math.round(Number(v)))); }
    // Hues are -180..180 as the file stores them; Colorize's hue goes to Photoshop as 0..360 (it turns -90 into
    // 0, not 270), and the file then stores 270 as -90 again.
    function values(d, v, satMin, colorize) {
        var hue = clampInt(v[0], -180, 180);
        if (colorize && hue < 0) hue += 360;
        d.putInteger(sid("hue"), hue);
        d.putInteger(sid("saturation"), clampInt(v[1], satMin, 100));
        d.putInteger(sid("lightness"), clampInt(v[2], -100, 100));
        return d;
    }
    function set(colorize) {
        var list = new ActionList();
        if (colorize) {
            list.putObject(sid("hueSatAdjustmentV2"), values(new ActionDescriptor(), hs.colorization, 0, true));
        } else {
            list.putObject(sid("hueSatAdjustmentV2"), values(new ActionDescriptor(), hs.master, -100));
            for (var i = 0; i < hs.ranges.length; i++) {
                var r = hs.ranges[i];
                var d = new ActionDescriptor();
                d.putInteger(sid("localRange"), i + 1);
                d.putInteger(sid("beginRamp"), clampInt(r[0], 0, 359));
                d.putInteger(sid("beginSustain"), clampInt(r[1], 0, 359));
                d.putInteger(sid("endSustain"), clampInt(r[2], 0, 359));
                d.putInteger(sid("endRamp"), clampInt(r[3], 0, 359));
                list.putObject(sid("hueSatAdjustmentV2"), values(d, r.slice(4), -100));
            }
        }
        var adj = new ActionDescriptor();
        adj.putEnumerated(sid("presetKind"), sid("presetKindType"), sid("presetKindCustom"));
        adj.putBoolean(sid("colorize"), colorize);
        adj.putList(sid("adjustment"), list);
        var ref = new ActionReference();
        ref.putEnumerated(sid("adjustmentLayer"), sid("ordinal"), sid("targetEnum"));
        var desc = new ActionDescriptor();
        desc.putReference(sid("null"), ref);
        desc.putObject(sid("to"), sid("hueSaturation"), adj);
        executeAction(sid("set"), desc, DialogModes.NO);
    }

    bpsdSelectLayer(layer);
    set(false);
    if (hs.colorize) set(true);
}

/*
 * Set the curves of a curves layer. cv is psd_engine._curves_settings' format: master and channels as lists of
 * [input, output] points in 0..255. The composite and all three colour channels are always set, so none keeps
 * an older curve.
 */
function bpsdApplyCurves(layer, cv) {
    var STRAIGHT = [[0, 0], [255, 255]];
    function adjustment(channel, points) {
        points = points || STRAIGHT;
        var a = new ActionDescriptor();
        var cref = new ActionReference();
        cref.putEnumerated(sid("channel"), sid("channel"), sid(channel));
        a.putReference(sid("channel"), cref);
        var curve = new ActionList();
        for (var i = 0; i < points.length; i++) {
            var p = new ActionDescriptor();
            p.putDouble(sid("horizontal"), Math.max(0, Math.min(255, Math.round(Number(points[i][0])))));
            p.putDouble(sid("vertical"), Math.max(0, Math.min(255, Math.round(Number(points[i][1])))));
            curve.putObject(sid("paint"), p);
        }
        a.putList(sid("curve"), curve);
        return a;
    }

    bpsdSelectLayer(layer);
    var channels = cv.channels || [];
    var list = new ActionList();
    list.putObject(sid("curvesAdjustment"), adjustment("composite", cv.master));
    var names = ["red", "green", "blue"];
    for (var i = 0; i < names.length; i++) {
        list.putObject(sid("curvesAdjustment"), adjustment(names[i], channels[i]));
    }
    var curves = new ActionDescriptor();
    curves.putEnumerated(sid("presetKind"), sid("presetKindType"), sid("presetKindCustom"));
    curves.putList(sid("adjustment"), list);

    var ref = new ActionReference();
    ref.putEnumerated(sid("adjustmentLayer"), sid("ordinal"), sid("targetEnum"));
    var desc = new ActionDescriptor();
    desc.putReference(sid("null"), ref);
    desc.putObject(sid("to"), sid("curves"), curves);
    executeAction(sid("set"), desc, DialogModes.NO);
}

// ---------------------------------------------------------------- layer style

// Effects Photoshop may keep both as a plain key and as the first of a list
var BPSD_MULTI_EFFECTS = {
    dropShadowMulti: "DrSh", innerShadowMulti: "IrSh", solidFillMulti: "SoFi",
    gradientFillMulti: "GrFl", frameFXMulti: "FrFX"
};

/*
 * The type id of a descriptor key or enum value as photoshopapi's JSON names it: 4 characters (padding may be
 * left out) are a char id, longer ones a string id.
 */
function bpsdTypeID(s) {
    s = String(s);
    if (s.length > 4) return sid(s);
    while (s.length < 4) s += " ";
    return cTID(s);
}

/*
 * Set existing values of descriptor d from values ({key: value}, as layer_effects.edit makes them), keeping
 * each value's type, unit and enum type; objects patch a nested descriptor (a colour). Returns d.
 */
function bpsdPatchDescriptor(d, values) {
    for (var k in values) {
        if (!values.hasOwnProperty(k)) continue;
        var id = bpsdTypeID(k), v = values[k];
        if (!d.hasKey(id)) throw new Error("the effect has no value " + k);
        var t = d.getType(id);
        if (t === DescValueType.UNITDOUBLE) d.putUnitDouble(id, d.getUnitDoubleType(id), Number(v));
        else if (t === DescValueType.DOUBLETYPE) d.putDouble(id, Number(v));
        else if (t === DescValueType.INTEGERTYPE) d.putInteger(id, Math.round(Number(v)));
        else if (t === DescValueType.BOOLEANTYPE) d.putBoolean(id, !!v);
        else if (t === DescValueType.ENUMERATEDTYPE) d.putEnumerated(id, d.getEnumerationType(id), bpsdTypeID(v));
        else if (t === DescValueType.OBJECTTYPE) d.putObject(id, d.getObjectType(id), bpsdPatchDescriptor(d.getObjectValue(id), v));
        else throw new Error(k + " can't be set");
    }
    return d;
}

// Patch the effect at key and index of the layer effects descriptor fx; false if it has no such effect.
function bpsdPatchEffect(fx, key, index, values) {
    var id = bpsdTypeID(key);
    if (!fx.hasKey(id)) return false;
    var t = fx.getType(id);
    if (t === DescValueType.OBJECTTYPE) {
        if (index !== 0) return false;
        fx.putObject(id, fx.getObjectType(id), bpsdPatchDescriptor(fx.getObjectValue(id), values));
        return true;
    }
    if (t === DescValueType.LISTTYPE) {
        var list = fx.getList(id);
        if (index >= list.count) return false;
        var out = new ActionList();
        for (var i = 0; i < list.count; i++) {
            var o = list.getObjectValue(i);
            out.putObject(list.getObjectType(i), i === index ? bpsdPatchDescriptor(o, values) : o);
        }
        fx.putList(id, out);
        return true;
    }
    return false;
}

/*
 * Change settings of the layer's effects. edits is { "<key>|<index>": {descriptor key: value} } (see
 * psd_engine.write_effects): Photoshop's layer effects are read, patched and set back whole.
 */
function bpsdApplyEffects(layer, edits) {
    function effectsRef() {
        var r = new ActionReference();
        r.putProperty(sid("property"), sid("layerEffects"));
        r.putIdentifier(sid("layer"), layer.id);
        return r;
    }
    var fx = executeActionGet(effectsRef()).getObjectValue(sid("layerEffects"));
    for (var edit in edits) {
        if (!edits.hasOwnProperty(edit)) continue;
        var bar = edit.lastIndexOf("|");
        var key = edit.substring(0, bar), index = Number(edit.substring(bar + 1));
        var done = bpsdPatchEffect(fx, key, index, edits[edit]);
        if (index === 0) {
            var alias = BPSD_MULTI_EFFECTS[key];
            if (!alias) {
                for (var multi in BPSD_MULTI_EFFECTS) {
                    if (BPSD_MULTI_EFFECTS.hasOwnProperty(multi) && BPSD_MULTI_EFFECTS[multi] === key) alias = multi;
                }
            }
            if (alias && bpsdPatchEffect(fx, alias, 0, edits[edit])) done = true;
        }
        if (!done) throw new Error("no effect " + key + " #" + index);
    }
    var desc = new ActionDescriptor();
    desc.putReference(sid("null"), effectsRef());
    desc.putObject(sid("to"), sid("layerEffects"), fx);
    executeAction(sid("set"), desc, DialogModes.NO);
}

function bpsdApplyGradient(layer, g) {
    bpsdSelectLayer(layer);
    var before = bpsdGradientMapInfo();
    bpsdSetGradientMap(g, before.name);

    // Photoshop falls back to another method for one it doesn't have (2023 has no Smooth)
    if (g.method) {
        var after = bpsdGradientMapInfo();
        if (after.method !== g.method) {
            bpsdNotes.push(layer.name + ": Photoshop used " + after.method + " instead of " + g.method);
        }
    }
}

/*
 * Keep the bezier curve behind a gradient map in the layer's XMP metadata
 * (layer_xmp.py reads it back). c = { curve: json, fitted: json }. Merged
 * with Photoshop's XMP library so anything else in the packet stays.
 */
var BPSD_XMP_NS = "http://ns.blenderpsd.org/1.0/";

function bpsdSetGradientCurve(layer, c) {
    if (ExternalObject.AdobeXMPScript === undefined) {
        ExternalObject.AdobeXMPScript = new ExternalObject("lib:AdobeXMPScript");
    }
    XMPMeta.registerNamespace(BPSD_XMP_NS, "bpsd");
    var raw = "";
    try { raw = layer.xmpMetadata.rawData; } catch (e) {}   // throws when the layer has none
    var meta = raw ? new XMPMeta(raw) : new XMPMeta();
    meta.setProperty(BPSD_XMP_NS, "gradientCurve", c.curve);
    meta.setProperty(BPSD_XMP_NS, "gradientFitted", c.fitted || "");
    layer.xmpMetadata.rawData = meta.serialize(XMPConst.SERIALIZE_OMIT_PACKET_WRAPPER);
}

/*
 * Invert ... Gradient Fill settings (adjust_math's format: adj = { kind, s }) set through Photoshop's actions on the
 * selected layer. Invert has none.
 */
function bpsdRgbDesc(c) {
    function clamp01(v) { return Math.max(0, Math.min(1, Number(v))); }
    var d = new ActionDescriptor();
    d.putDouble(sid("red"), clamp01(c[0]) * 255);
    d.putDouble(sid("grain"), clamp01(c[1]) * 255);
    d.putDouble(sid("blue"), clamp01(c[2]) * 255);
    return d;
}

function bpsdSetLayerTo(target, cls, d) {
    var ref = new ActionReference();
    ref.putEnumerated(sid(target), sid("ordinal"), sid("targetEnum"));
    var desc = new ActionDescriptor();
    desc.putReference(sid("null"), ref);
    desc.putObject(sid("to"), sid(cls), d);
    executeAction(sid("set"), desc, DialogModes.NO);
}

var BPSD_ADJUSTMENT_KINDS = {
    invert: "INVERSION", threshold: "THRESHOLD", brightness_contrast: "BRIGHTNESSCONTRAST", exposure: "EXPOSURE",
    color_balance: "COLORBALANCE", black_and_white: "BLACKANDWHITE", solid_color: "SOLIDFILL",
    gradient_fill: "GRADIENTFILL"
};

function bpsdGradientDesc(g) {
    function clamp01(v) { return Math.max(0, Math.min(1, Number(v))); }
    var colors = new ActionList();
    for (var i = 0; i < g.stops.length; i++) {
        var st = g.stops[i], stop = new ActionDescriptor();
        stop.putObject(sid("color"), sid("RGBColor"), bpsdRgbDesc([st[2], st[3], st[4]]));
        stop.putEnumerated(sid("type"), sid("colorStopType"), sid("userStop"));
        stop.putInteger(sid("location"), Math.round(clamp01(st[0]) * 4096));
        stop.putInteger(sid("midpoint"), Math.round(Math.max(0.05, Math.min(0.95, Number(st[1]))) * 100));
        colors.putObject(sid("colorStop"), stop);
    }
    var ops = g.opacity_stops || [[0, 0.5, 1], [1, 0.5, 1]];
    var transparency = new ActionList();
    for (var t = 0; t < ops.length; t++) {
        var ts = new ActionDescriptor();
        ts.putUnitDouble(sid("opacity"), sid("percentUnit"), clamp01(ops[t][2]) * 100);
        ts.putInteger(sid("location"), Math.round(clamp01(ops[t][0]) * 4096));
        ts.putInteger(sid("midpoint"), Math.round(Math.max(0.05, Math.min(0.95, Number(ops[t][1]))) * 100));
        transparency.putObject(sid("transferSpec"), ts);
    }
    var grad = new ActionDescriptor();
    grad.putString(sid("name"), g.name || "Custom");
    grad.putEnumerated(sid("gradientForm"), sid("gradientForm"), sid("customStops"));
    var smoothness = (g.smoothness === undefined || g.smoothness === null) ? 1 : g.smoothness;
    grad.putDouble(sid("interfaceIconFrameDimmed"), Math.round(clamp01(smoothness) * 4096));
    grad.putList(sid("colors"), colors);
    grad.putList(sid("transparency"), transparency);
    return grad;
}

function bpsdApplyBlockAdjustment(layer, adj) {
    function clampInt(v, lo, hi) { return Math.max(lo, Math.min(hi, Math.round(Number(v)))); }
    function num(v, d) { return (v === undefined || v === null) ? d : Number(v); }
    var s = adj.s || {}, d = new ActionDescriptor();
    bpsdSelectLayer(layer);
    if (adj.kind === "invert") return;
    if (adj.kind === "threshold") {
        d.putInteger(sid("level"), clampInt(num(s.level, 128), 1, 255));
        bpsdSetLayerTo("adjustmentLayer", "thresholdClassEvent", d);
    } else if (adj.kind === "brightness_contrast") {
        var legacy = !!s.legacy;
        d.putInteger(sid("brightness"), clampInt(num(s.brightness, 0), legacy ? -100 : -150, legacy ? 100 : 150));
        d.putInteger(sid("center"), clampInt(num(s.contrast, 0), legacy ? -100 : -50, 100));
        d.putBoolean(sid("useLegacy"), legacy);
        bpsdSetLayerTo("adjustmentLayer", "brightnessEvent", d);
    } else if (adj.kind === "exposure") {
        d.putEnumerated(sid("presetKind"), sid("presetKindType"), sid("presetKindCustom"));
        d.putDouble(sid("exposure"), Math.max(-20, Math.min(20, num(s.exposure, 0))));
        d.putDouble(sid("offset"), Math.max(-0.5, Math.min(0.5, num(s.offset, 0))));
        d.putDouble(sid("gammaCorrection"), Math.max(0.01, Math.min(9.99, num(s.gamma, 1))));
        bpsdSetLayerTo("adjustmentLayer", "exposure", d);
    } else if (adj.kind === "color_balance") {
        var parts = [["shadowLevels", "shadows"], ["midtoneLevels", "midtones"], ["highlightLevels", "highlights"]];
        for (var i = 0; i < parts.length; i++) {
            var values = s[parts[i][1]] || [0, 0, 0], l = new ActionList();
            for (var c = 0; c < 3; c++) l.putInteger(clampInt(values[c], -100, 100));
            d.putList(sid(parts[i][0]), l);
        }
        d.putBoolean(sid("preserveLuminosity"), s.preserve_luminosity !== false);
        bpsdSetLayerTo("adjustmentLayer", "colorBalance", d);
    } else if (adj.kind === "black_and_white") {
        var w = s.weights || [40, 60, 40, 60, 20, 80];
        var keys = ["red", "yellow", "grain", "cyan", "blue", "magenta"];
        d.putEnumerated(sid("presetKind"), sid("presetKindType"), sid("presetKindCustom"));
        for (var k = 0; k < 6; k++) d.putInteger(sid(keys[k]), clampInt(w[k], -200, 300));
        d.putBoolean(sid("useTint"), !!s.tint);
        d.putObject(sid("tintColor"), sid("RGBColor"), bpsdRgbDesc(s.tint_color || [225 / 255, 211 / 255, 179 / 255]));
        bpsdSetLayerTo("adjustmentLayer", "blackAndWhite", d);
    } else if (adj.kind === "solid_color") {
        d.putObject(sid("color"), sid("RGBColor"), bpsdRgbDesc(s.color || [0, 0, 0]));
        bpsdSetLayerTo("contentLayer", "solidColorLayer", d);
    } else if (adj.kind === "gradient_fill") {
        d.putBoolean(sid("dither"), !!s.dithered);
        d.putEnumerated(sid("gradientsInterpolationMethod"), sid("gradientInterpolationMethodType"), sid(s.method || "perceptual"));
        d.putUnitDouble(sid("angle"), sid("angleUnit"), num(s.angle, 90));
        d.putEnumerated(sid("type"), sid("gradientType"), sid(s.type || "linear"));
        d.putBoolean(sid("reverse"), !!s.reversed);
        d.putBoolean(sid("align"), s.align !== false);
        d.putUnitDouble(sid("scale"), sid("percentUnit"), num(s.scale, 100));
        var off = s.offset || [0, 0], o = new ActionDescriptor();
        o.putUnitDouble(sid("horizontal"), sid("percentUnit"), Number(off[0]));
        o.putUnitDouble(sid("vertical"), sid("percentUnit"), Number(off[1]));
        d.putObject(sid("offset"), sid("paint"), o);
        d.putObject(sid("gradient"), sid("gradientClassEvent"), bpsdGradientDesc(s));
        bpsdSetLayerTo("contentLayer", "gradientLayer", d);
    } else {
        throw new Error("unknown adjustment " + adj.kind);
    }
}

/*
 * Photoshop's lock state of a layer, to put back after a pixel edit had to unlock it. null when it can't be read.
 */
function bpsdReadLocks(layer) {
    try {
        return { all: layer.allLocked, pixels: layer.pixelsLocked, transparency: layer.transparentPixelsLocked };
    } catch (e) {
        return null;
    }
}

/*
 * Put a layer's locks back (was: bpsdReadLocks' result, or null), with Lock Transparency as Blender set it when the
 * spec says.
 */
function bpsdRelock(layer, was, spec) {
    var transparency = (spec.lock_transparency !== undefined && spec.lock_transparency !== null)
        ? !!spec.lock_transparency : (was ? was.transparency : null);
    try {
        if (was && was.pixels) layer.pixelsLocked = true;
        if (transparency !== null && layer.transparentPixelsLocked !== transparency) {
            layer.transparentPixelsLocked = transparency;
        }
        if (was && was.all) layer.allLocked = true;
    } catch (e) {
        bpsdErrors.push(layer.name + " locks: " + e);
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
    var plan = { blend: null, opacity: null, visible: null };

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

    if (spec.visible !== undefined && spec.visible !== null) {
        try {
            if (layer.visible !== spec.visible) plan.visible = spec.visible;
        } catch (e) {
            bpsdErrors.push(layer.name + " visibility: " + e);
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
    var gradient = false;
    var posterize = false;
    var levels = false;
    var hueSat = false;
    var curves = false;
    var effects = false;
    var adjust = false;
    var lock = false;

    if (spec.adjustment) {
        var want = BPSD_ADJUSTMENT_KINDS[spec.adjustment.kind];
        if (!want || layer.kind !== LayerKind[want]) {
            bpsdErrors.push(layer.name + ": not a " + spec.adjustment.kind + " layer");
            return null;
        }
        adjust = spec.adjustment.kind !== "invert";
    }

    if (spec.lock_transparency !== undefined && spec.lock_transparency !== null) {
        // Groups and adjustment layers have no transparency of their own to lock
        if (layer.typename === "ArtLayer" && layer.kind === LayerKind.NORMAL) {
            try {
                lock = layer.transparentPixelsLocked !== !!spec.lock_transparency;
            } catch (e) {
                bpsdErrors.push(layer.name + " locks: " + e);
            }
        } else {
            bpsdSkipped.push(layer.name + " (no transparency to lock)");
        }
    }

    if (spec.levels) {
        if (layer.kind !== LayerKind.LEVELS) {
            bpsdErrors.push(layer.name + ": not a levels layer");
            return null;
        }
        if (bpsdDoc.mode !== DocumentMode.RGB) {
            // The colour channels have other names there; the legacy path writes any mode
            bpsdErrors.push(layer.name + ": levels are only pushed for RGB documents");
            return null;
        }
        levels = true;
    }

    if (spec.hue_saturation) {
        if (layer.kind !== LayerKind.HUESATURATION) {
            bpsdErrors.push(layer.name + ": not a hue/saturation layer");
            return null;
        }
        hueSat = true;
    }

    if (spec.curves) {
        if (layer.kind !== LayerKind.CURVES) {
            bpsdErrors.push(layer.name + ": not a curves layer");
            return null;
        }
        if (bpsdDoc.mode !== DocumentMode.RGB) {
            bpsdErrors.push(layer.name + ": curves are only pushed for RGB documents");
            return null;
        }
        curves = true;
    }

    if (spec.effects) effects = true;

    if (spec.posterize) {
        if (layer.kind !== LayerKind.POSTERIZE) {
            bpsdErrors.push(layer.name + ": not a posterize layer");
            return null;
        }
        posterize = true;
    }

    if (spec.gradient) {
        // An error, not a skip: the legacy path refuses the same layer, so the edit stays unsaved
        if (layer.kind !== LayerKind.GRADIENTMAP) {
            bpsdErrors.push(layer.name + ": not a gradient map layer");
            return null;
        }
        if (!spec.gradient.stops || spec.gradient.stops.length < 2) {
            bpsdErrors.push(layer.name + ": a gradient map needs at least 2 color stops");
            return null;
        }
        gradient = true;
    }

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

    if (!fill && !clear && !gradient && !posterize && !levels && !hueSat && !curves && !effects && !adjust && !lock
            && props.blend === null && props.opacity === null && props.visible === null) return null;

    return {
        spec: spec, layer: layer, how: resolved.how,
        props: props, fill: fill, clear: clear, gradient: gradient, posterize: posterize, levels: levels,
        hueSat: hueSat, curves: curves, effects: effects, adjust: adjust, lock: lock
    };
}

function bpsdApplyOne(item) {
    var layer = item.layer;
    var spec = item.spec;

    // Define the pattern before mutating anything: it is the step that can
    // fail, and doing it first keeps a failed layer entirely untouched rather
    // than leaving it with a new blend mode but its old pixels. Only opens a
    // document when there is something to define a pattern from.
    var t = bpsdNow();
    if (item.props.blend !== null) layer.blendMode = item.props.blend;
    if (item.props.opacity !== null) layer.opacity = item.props.opacity;
    // Before any pixel edit: bpsdEditPixels shows a hidden layer for the edit and hides it again after
    if (item.props.visible !== null) layer.visible = item.props.visible;
    t = bpsdMark("props", t);

    if (item.posterize) {
        bpsdApplyPosterize(layer, spec.posterize);
        t = bpsdMark("posterize", t);
    }

    if (item.levels) {
        bpsdApplyLevels(layer, spec.levels);
        t = bpsdMark("levels", t);
    }

    if (item.hueSat) {
        bpsdApplyHueSaturation(layer, spec.hue_saturation);
        t = bpsdMark("hue_saturation", t);
    }

    if (item.curves) {
        bpsdApplyCurves(layer, spec.curves);
        t = bpsdMark("curves", t);
    }

    if (item.effects) {
        bpsdApplyEffects(layer, spec.effects);
        t = bpsdMark("effects", t);
    }

    if (item.adjust) {
        bpsdApplyBlockAdjustment(layer, spec.adjustment);
        t = bpsdMark("adjustment", t);
    }

    if (item.lock && !item.fill && !item.clear) {
        // A pixel edit sets it after the edit (bpsdRelock)
        layer.transparentPixelsLocked = !!spec.lock_transparency;
        t = bpsdMark("lock", t);
    }

    if (item.gradient) {
        bpsdApplyGradient(layer, spec.gradient);
        t = bpsdMark("gradient", t);
        if (spec.gradient_curve) {
            // A note, not an error: the gradient is set, the curve stays in the .blend
            try {
                bpsdSetGradientCurve(layer, spec.gradient_curve);
            } catch (e) {
                bpsdNotes.push(layer.name + ": could not keep the gradient curve in the layer's XMP (" + e + ")");
            }
            t = bpsdMark("gradient_curve", t);
        }
    }

    if (!item.fill && !item.clear) {
        bpsdApplied.push({
            name: layer.name, id: layer.id, how: item.how,
            isMask: false, propsOnly: true
        });
        return;
    }

    bpsdSelectLayer(layer);
    t = bpsdMark("select_layer", t);

    // Unlocked for the edit and locked again after it, as Photoshop had it (or as Blender set Lock Transparency)
    var locks = null;
    if (!bpsdLayerIsUnlocked(layer)) {
        locks = bpsdReadLocks(layer);
        try {
            layer.allLocked = false;
            layer.pixelsLocked = false;
            layer.transparentPixelsLocked = false;
        } catch (e) {}
    }
    t = bpsdMark("unlock", t);

    if (item.clear) {
        bpsdEditPixels(layer, function () {
            bpsdSelectComposite();
            bpsdSetSelection(true);
            bpsdClearSelection();
        });
        bpsdMark("clear", t);
        if (locks || item.lock) bpsdRelock(layer, locks, spec);

        bpsdApplied.push({
            name: layer.name, id: layer.id, how: item.how,
            isMask: false, propsOnly: false
        });
        return;
    }

    if (spec.is_mask) {
        bpsdEditPixels(layer, function () {
            bpsdSelectMaskChannel();
            bpsdSetSelection(true);
            t = bpsdMark("select", t);
            // A mask has no alpha, so the opaque pattern overwrites it outright.
            bpsdFillPattern(item.pattern);
            t = bpsdMark("fill", t);
        });
        bpsdSelectComposite();
        t = bpsdMark("deselect", t);
    } else {
        bpsdEditPixels(layer, function () {
            // Target pixels, not the mask, or Clear would wipe the mask instead.
            bpsdSelectComposite();
            bpsdSetSelection(true);
            t = bpsdMark("select", t);
            bpsdClearSelection();
            t = bpsdMark("clear", t);
            bpsdFillPattern(item.pattern);
            t = bpsdMark("fill", t);
        });
        t = bpsdMark("deselect", t);
    }

    bpsdDeletePattern(item);
    bpsdMark("delete_pattern", t);
    if (locks || item.lock) bpsdRelock(layer, locks, spec);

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
    for (var p = 0; p < bpsdPlanned.length; p++) bpsdPlanned[p].pattern = BPSD_PATTERN + "_" + p;

    var td = bpsdNow();
    bpsdDefineAll(bpsdPlanned);
    app.activeDocument = bpsdDoc;
    bpsdTimings.define_ms = bpsdNow() - td;

    for (var i = 0; i < bpsdPlanned.length; i++) {
        var item = bpsdPlanned[i];
        if (item.failed) continue;
        try {
            var before = bpsdApplied.length;
            var t0 = bpsdNow();
            bpsdSteps = {};
            if (item.defineMs) bpsdSteps.define_pattern = item.defineMs;
            bpsdApplyOne(item);
            if (bpsdApplied.length > before) {
                bpsdApplied[bpsdApplied.length - 1].ms = bpsdNow() - t0 + (item.defineMs || 0);
                bpsdApplied[bpsdApplied.length - 1].steps = bpsdSteps;
            }
            bpsdSteps = null;
        } catch (e) {
            bpsdErrors.push((item.layer.name || "?") + ": " + e);
        }
        bpsdDeletePattern(item);
    }
}

/*
 * A failed job falls back to Blender writing the whole PSD, so what it did
 * apply must not stay behind as an unsaved edit: Photoshop would hold a
 * document that is neither the file nor what Blender writes, and the refresh
 * after the fallback is refused for unsaved documents. Photoshop keeps a
 * document dirty after stepping back in history, so a document that was clean
 * goes back to its file (Revert); one with the user's unsaved work only steps
 * back past the job's history state.
 */
function bpsdRollBack(startState) {
    try {
        app.activeDocument = bpsdDoc;
        if (!bpsdWasDirty) executeAction(cTID("Rvrt"), undefined, DialogModes.NO);
        else bpsdDoc.activeHistoryState = startState;
    } catch (e) {
        bpsdErrors.push("could not undo the partial sync: " + e);
    }
}

// Patterns must never outlive the job, whatever threw on the way.
function bpsdDeleteAllPatterns() {
    for (var i = 0; i < bpsdPlanned.length; i++) bpsdDeletePattern(bpsdPlanned[i]);
}

// ---------------------------------------------------------------- main

var bpsdPrevFront = null;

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
            // suspendHistory and most actions only work on the frontmost document; the user's own front
            // document comes back afterwards
            try {
                if (app.activeDocument !== bpsdDoc) {
                    bpsdPrevFront = app.activeDocument;
                    app.activeDocument = bpsdDoc;
                }
            } catch (e) {}
            var startState = bpsdDoc.activeHistoryState;
            try {
                bpsdDoc.suspendHistory("BlenderPSD Sync", "bpsdApplyAll()");
            } finally {
                bpsdDeleteAllPatterns();
                if (bpsdErrors.length > 0) bpsdRollBack(startState);
            }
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
    if (bpsdPrevFront) {
        try { app.activeDocument = bpsdPrevFront; } catch (e) {}
    }

    bpsdWriteResult(bpsdErrors.length === 0, bpsdErrors.length ? "error" : null);
}

bpsdMain();
