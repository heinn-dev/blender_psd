"""A PSD's merged image: the flattened picture at the end of the file, which is what other programs show, and its
thumbnail. photoshopapi writes the picture black, without transparency, and drops the thumbnail. This puts them into
a file it wrote: the ones of the file it replaces (carry) or a new composite (bake). numpy only, no bpy.

As Photoshop stores it: the colour matted against white (C * a + 1 - a), then, in a document with transparency, a
plain alpha channel. The layer count is negative then: that is what says the 4th channel is the transparency and not
a saved selection. Channels after those are saved selections and are kept from the old file.
"""
import os
import shutil
import struct
from concurrent.futures import ThreadPoolExecutor

import numpy as np

THUMBNAIL, VERSION_INFO = 1036, 1057
# Names, IDs and display settings of the saved selections
SELECTIONS = (1006, 1045, 1053, 1077)
RGB = 3
# Tagged blocks with an 8 byte length in a PSB
WIDE_BLOCKS = {b"LMsk", b"Lr16", b"Lr32", b"Layr", b"Mt16", b"Mt32", b"Mtrn", b"Alph", b"FMsk", b"lnk2", b"FEid",
               b"FXid", b"PxSD"}


def _text(s):
    return struct.pack(">I", len(s)) + s.encode("utf-16-be")


# Version info that says the merged image is a real one: version, that flag, writer, reader, file version
REAL = struct.pack(">IB", 1, 1) + _text("Blender PSD") + _text("Blender PSD") + struct.pack(">I", 1)


class _Layout:
    """Where a file's sections are."""

    def __init__(self, f):
        f.seek(0)
        head = f.read(26)
        sig, version, _, self.channels, self.height, self.width, self.depth, self.mode = \
            struct.unpack(">4sH6sHIIHH", head)
        if sig != b"8BPS" or version not in (1, 2):
            raise ValueError("not a PSD file")
        self.psb = version == 2
        size, fmt = (8, ">Q") if self.psb else (4, ">I")

        def number(n=4, code=">I"):
            return struct.unpack(code, f.read(n))[0]

        f.seek(number(), 1)                                     # colour mode data
        self.res_length_at = f.tell()
        length = number()
        self.res_start = f.tell()
        self.res_end = self.res_start + length
        f.seek(self.res_end)
        self.section_at = f.tell()
        length = number(size, fmt)
        self.layers_end = f.tell() + length                     # the merged image follows
        self.count_at = None
        # Photoshop's 16 and 32 bit files say it with an empty block instead of the negative count: (start, end)
        self.mark = None
        self.deep_at = None         # where the block with their layers starts
        self.empty_links = []       # empty smart object blocks photoshopapi adds: Photoshop doesn't open a PSB with them
        if length:
            info = number(size, fmt)
            if info:
                self.count_at = f.tell()
                f.seek(info, 1)
            self._read_blocks(f)
        self.count = 0
        if self.count_at is not None:
            f.seek(self.count_at)
            self.count = number(2, ">h")

    def _read_blocks(self, f):
        """The tagged blocks after the layers. In 16 and 32 bit files the layers are in one of them."""
        if f.tell() + 4 > self.layers_end:
            return
        f.seek(struct.unpack(">I", f.read(4))[0], 1)            # global layer mask info
        while f.tell() + 12 <= self.layers_end:
            start = f.tell()
            _, key = struct.unpack(">4s4s", f.read(8))
            if self.psb and key in (b"lnk2", b"lnkE") and f.read(8) == bytes(8):
                self.empty_links.append((start, f.tell()))
                continue
            f.seek(start + 8)
            wide = self.psb and key in WIDE_BLOCKS
            length = struct.unpack(">Q" if wide else ">I", f.read(8 if wide else 4))[0]
            if key in (b"Lr16", b"Lr32"):
                self.count_at = f.tell()
                self.deep_at = start
            f.seek((length + 3) & ~3, 1)
            if key in (b"Mt16", b"Mt32", b"Mtrn"):
                self.mark = (start, f.tell())

    @property
    def transparent(self):
        return self.count < 0 or self.mark is not None and self.channels > 3

    def same_canvas(self, other):
        return (self.width, self.height, self.depth, self.mode) == \
            (other.width, other.height, other.depth, other.mode)


def _resources(f, layout):
    """[(id, the whole block's bytes)]"""
    f.seek(layout.res_start)
    data = f.read(layout.res_end - layout.res_start)
    out, pos = [], 0
    while pos + 12 <= len(data):
        start = pos
        rid = struct.unpack(">H", data[pos + 4:pos + 6])[0]
        name = data[pos + 6]
        pos += 6 + (1 + name + 1 & ~1)
        size = struct.unpack(">I", data[pos:pos + 4])[0]
        pos += 4 + (size + 1 & ~1)
        out.append((rid, data[start:pos]))
    return out


def _resource(rid, data):
    return b"8BIM" + struct.pack(">HxxI", rid, len(data)) + data + b"\0" * (len(data) & 1)


def _loose_blocks(f, layout):
    """[(where, bytes)] to patch in the layer records. photoshopapi pads a tagged block of odd size but leaves the
    padding out of its length, which Photoshop counts: Blender's image loader then loses its place and refuses the
    file. Only the length changes, not where anything is."""
    if layout.count_at is None:
        return []
    out = []
    pos = layout.count_at + 2
    for _ in range(abs(layout.count)):
        f.seek(pos + 16)
        channels = struct.unpack(">H", f.read(2))[0]
        f.seek(channels * (10 if layout.psb else 6) + 12, 1)
        size = struct.unpack(">I", f.read(4))[0]
        start = f.tell()
        data = f.read(size)
        pos = start + size
        at = 4 + struct.unpack(">I", data[:4])[0]               # mask
        at += 4 + struct.unpack(">I", data[at:at + 4])[0]       # blending ranges
        at += data[at] + 4 & ~3                                 # name
        while at + 12 <= size and data[at:at + 4] in (b"8BIM", b"8B64"):
            wide = layout.psb and data[at + 4:at + 8] in WIDE_BLOCKS
            head, code = (16, ">Q") if wide else (12, ">I")
            length = struct.unpack(code, data[at + 8:at + head])[0]
            end = at + head + length
            pad = 0
            while end + pad < size and pad < 4 and data[end + pad:end + pad + 4] not in (b"8BIM", b"8B64"):
                pad += 1
            if pad == 4 or any(data[end:end + pad]):
                break                                           # not padding: leave the record alone
            if pad:
                out.append((start + at + 8, struct.pack(code, length + pad)))
            at = end + pad
    return out


def packbits(plane):
    """(encoded size of each row, all the encoded bytes) of a 2D uint8 array."""
    rows, width = plane.shape
    x = plane.ravel()
    n = x.size
    new = np.ones(n, bool)
    np.not_equal(x[1:], x[:-1], out=new[1:])
    new[::width] = True
    run_at = np.flatnonzero(new)
    long = np.diff(run_at, append=n) >= 3
    # Packets: a long run each, and what lies between them literally
    first = long.copy()
    first[1:] |= long[:-1]
    first |= run_at % width == 0
    index = np.flatnonzero(first)
    at, repeat = run_at[index], long[index]
    length = np.diff(at, append=n)
    # A packet holds at most 128 bytes
    pieces = (length + 127) // 128
    owner = np.repeat(np.arange(len(at)), pieces)
    skip = 128 * (np.arange(len(owner)) - np.repeat(np.cumsum(pieces) - pieces, pieces))
    start = at[owner] + skip
    length = np.minimum(length[owner] - skip, 128)
    repeat = repeat[owner]
    size = np.where(repeat, 2, 1 + length)
    pos = np.cumsum(size) - size
    out = np.empty(int(size.sum()), np.uint8)
    out[pos] = np.where(repeat, (257 - length) & 255, length - 1)
    out[pos[repeat] + 1] = x[start[repeat]]
    plain = ~repeat
    length = length[plain]
    step = np.arange(int(length.sum()))
    before = np.cumsum(length) - length
    out[np.repeat(pos[plain] + 1 - before, length) + step] = x[np.repeat(start[plain] - before, length) + step]
    counts = np.bincount(start // width, weights=size, minlength=rows).astype(np.int64)
    return counts, out.tobytes()


def _channels(f, layout, first=0):
    """The stored channels from first on, as packbits() gives them; None for a compression this doesn't read."""
    f.seek(layout.layers_end)
    compression = struct.unpack(">H", f.read(2))[0]
    rows, out = layout.height, []
    if compression == 1:
        code = ">u4" if layout.psb else ">u2"
        table = np.frombuffer(f.read(rows * layout.channels * int(code[-1])), code).astype(np.int64)
        table = table.reshape(layout.channels, rows)
        f.seek(int(table[:first].sum()), 1)
        for counts in table[first:]:
            out.append((counts, f.read(int(counts.sum()))))
        return out
    if compression == 0:
        width = layout.width * layout.depth // 8
        f.seek(first * rows * width, 1)
        for _ in range(first, layout.channels):
            out.append(packbits(np.frombuffer(f.read(rows * width), np.uint8).reshape(rows, width)))
        return out
    return None


def _assemble(path, layout, channels, transparent, section, resources):
    """Rewrite path's channel count, layer count sign, resources and merged image."""
    tmp = path + ".merged"
    # photoshopapi puts the transparency mark behind the layers, and Photoshop doesn't open that file. It goes back in
    # front of them; without an alpha channel to go with it (an older version's save) it goes.
    parts, moved, dropped = [(layout.res_end, layout.layers_end)], 0, 0
    if layout.mark is not None and layout.deep_at is not None:
        start, end = layout.mark
        if channels < 4:
            parts, dropped = [(layout.res_end, start), (end, layout.layers_end)], end - start
            moved = -dropped if start < layout.deep_at else 0
        elif start > layout.deep_at:
            parts = [(layout.res_end, layout.deep_at), (start, end), (layout.deep_at, start), (end, layout.layers_end)]
            moved = end - start
    for start, end in layout.empty_links:
        parts = [p for a, b in parts for p in (((a, start), (end, b)) if a <= start and end <= b else ((a, b),))]
        dropped += end - start
        if start < layout.count_at:
            moved -= end - start
    try:
        with open(path, "rb") as f, open(tmp, "wb") as out:
            head = bytearray(f.read(26))
            head[12:14] = struct.pack(">H", channels)
            out.write(head)
            out.write(f.read(layout.res_length_at - 26))
            blocks = b"".join(block for _, block in resources)
            out.write(struct.pack(">I", len(blocks)))
            out.write(blocks)
            shift = out.tell() - layout.res_end
            for start, end in parts:
                f.seek(start)
                left = end - start
                while left > 0:
                    part = f.read(min(left, 1 << 22))
                    if not part:
                        raise ValueError("the file ends early")
                    out.write(part)
                    left -= len(part)
            for part in section:
                out.write(part)
            if dropped:
                out.seek(layout.section_at + shift)
                size, code = (8, ">Q") if layout.psb else (4, ">I")
                out.write(struct.pack(code, layout.layers_end - layout.section_at - size - dropped))
            shift += moved
            for at, data in _loose_blocks(f, layout):
                out.seek(at + shift)
                out.write(data)
            if layout.count_at is not None:
                out.seek(layout.count_at + shift)
                negative = transparent and layout.mark is None
                out.write(struct.pack(">h", -abs(layout.count) if negative else abs(layout.count)))
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def _merge_resources(new, old, thumbnail):
    """new's resources, with old's thumbnail (None) or the given one, and what old says about its selections."""
    keep = [r for r in new if r[0] not in (THUMBNAIL, VERSION_INFO)]
    have = {r[0] for r in new}
    keep += [r for r in old if r[0] == VERSION_INFO or r[0] in SELECTIONS and r[0] not in have]
    if thumbnail is None:
        keep += [r for r in old if r[0] == THUMBNAIL][:1]
    else:
        keep.append((THUMBNAIL, _resource(THUMBNAIL, thumbnail)))
    return sorted(keep, key=lambda r: r[0])


def carry(path, old_path):
    """Give the file photoshopapi wrote at path the merged image and thumbnail of the file it is about to replace.
    False when the old one doesn't fit (another size or depth)."""
    with open(path, "rb") as f, open(old_path, "rb") as g:
        layout, old = _Layout(f), _Layout(g)
        if not layout.same_canvas(old) or layout.psb != old.psb:
            return False
        g.seek(old.layers_end)
        section = [g.read()]
        resources = _merge_resources(_resources(f, layout), _resources(g, old), None)
    _assemble(path, layout, old.channels, old.transparent, section, resources)
    return True


def can_bake(path):
    """8 or 16 bit RGB: what a composite can be written into."""
    with open(path, "rb") as f:
        layout = _Layout(f)
    return layout.mode == RGB and layout.depth in (8, 16)


def is_black(path):
    """Whether the merged image is the solid black that photoshopapi writes (it leaves out the version info)."""
    try:
        with open(path, "rb") as f:
            layout = _Layout(f)
            if any(rid == VERSION_INFO for rid, _ in _resources(f, layout)):
                return False
            f.seek(layout.layers_end)
            if struct.unpack(">H", f.read(2))[0] != 1:
                return False
            f.seek(layout.height * layout.channels * (4 if layout.psb else 2), 1)
            data = np.frombuffer(f.read(), np.uint8)
        return data.size > 0 and not data[1::2].any() and bool((data[0::2] >= 129).all() | (data[0::2] == 0).all())
    except (OSError, ValueError, struct.error):
        return False


def bake(path, pixels, thumbnail=None, old_path=None):
    """Write pixels (height x width x 4 float, straight sRGB, top row first) as path's merged image. thumbnail:
    the 1036 resource's data (see thumbnail_data). old_path: the file path will replace, for its saved selections."""
    old_path = old_path if old_path and os.path.exists(old_path) else path
    with open(path, "rb") as f:
        layout = _Layout(f)
        resources = _resources(f, layout)
    if layout.mode != RGB or layout.depth not in (8, 16) or pixels.shape != (layout.height, layout.width, 4):
        raise ValueError("the composite doesn't fit the file")
    with open(old_path, "rb") as g:
        old = _Layout(g)
        base = 4 if old.transparent else 3
        extra = _channels(g, old, base) if old.same_canvas(layout) and old.channels > base else []
        resources = _merge_resources(resources, _resources(g, old), thumbnail)
    resources = [r for r in resources if r[0] != VERSION_INFO] + [(VERSION_INFO, _resource(VERSION_INFO, REAL))]
    resources.sort(key=lambda r: r[0])
    top = 255 if layout.depth == 8 else 65535
    dtype = np.uint8 if layout.depth == 8 else np.dtype(">u2")

    def stored(values):
        plane = (np.clip(values, 0.0, 1.0) * top + 0.5).astype(dtype)
        return plane.view(np.uint8).reshape(layout.height, -1)

    alpha = np.clip(np.nan_to_num(pixels[..., 3]), 0.0, 1.0)
    transparent = layout.mark is not None or bool(alpha.min() < 1.0 - 0.5 / top)

    def encode(channel):
        if channel == 3:
            return packbits(stored(alpha))
        color = np.clip(np.nan_to_num(pixels[..., channel]), 0.0, 1.0)
        return packbits(stored(color * alpha + (1.0 - alpha) if transparent else color))

    with ThreadPoolExecutor(4) as pool:
        channels = list(pool.map(encode, range(4 if transparent else 3)))
    channels += extra or []
    code = ">u4" if layout.psb else ">u2"
    section = [struct.pack(">H", 1)] + [counts.astype(code).tobytes() for counts, _ in channels]
    section += [data for _, data in channels]
    _assemble(path, layout, len(channels), transparent, section, resources)


def thumbnail_pixels(pixels, size=160):
    """A small copy of the picture on white, height x width x 3 float, top row first."""
    h, w = pixels.shape[:2]
    scale = max(1.0, max(w, h) / size)
    tw, th = max(1, round(w / scale)), max(1, round(h / scale))
    alpha = np.clip(pixels[..., 3:], 0.0, 1.0)
    flat = np.clip(pixels[..., :3], 0.0, 1.0) * alpha + (1.0 - alpha)
    ys, xs = np.arange(th) * h // th, np.arange(tw) * w // tw
    total = np.add.reduceat(np.add.reduceat(flat, ys, axis=0, dtype=np.float64), xs, axis=1)
    area = np.diff(ys, append=h)[:, None] * np.diff(xs, append=w)[None, :]
    return (total / area[..., None]).astype(np.float32)


def thumbnail_data(jpeg, width, height):
    """The thumbnail resource's data for a JPEG file's bytes."""
    row = (width * 24 + 31) // 32 * 4
    return struct.pack(">IIIIIIHH", 1, width, height, row, row * height, len(jpeg), 24, 1) + jpeg
