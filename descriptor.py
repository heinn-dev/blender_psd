"""Photoshop's action descriptors (version 16), as layer effects ('lfx2', 'lmfx'), fill layers ('GdFl', 'SoCo')
and some adjustment layers ('blwh', 'CgEd') store them: decode to Python values, change them, encode them back.

photoshopapi keeps these blocks as raw bytes (Layer.tagged_block / set_tagged_block, photoshopapi 0.9.9). decode()
and encode() round-trip a block byte for byte: every key remembers whether it was stored as a 4-character id or
as a string id, and values keep their exact type.

Values:
    Desc            'Objc' / 'GlbO': a descriptor - .name, .cls (an Id) and an ordered dict of items
    list            'VlLs'
    float           'doub'
    int             'long'
    bool            'bool'
    str             'TEXT'
    Unit            'UntF': a unit ('#Prc', '#Ang', '#Pxl', ...) and a float
    Enum            'enum': an enum type and a value, both Ids
    Big             'comp': a 64-bit integer
    Raw             anything else, kept as its bytes ('obj ', 'alis', 'tdta', 'type', 'GlbC', 'ObAr', 'Pth ',
                    'UnFl'): written back unchanged

An Id is a str that knows how it was stored (Id.char: a 4-character id rather than a string id). A plain str
used as a key or class is stored as a 4-character id when it has 4 characters, as a string id otherwise.
"""

import struct

DESCRIPTOR_VERSION = 16


class Id(str):
    """A class, key or enum id: char is True when stored as a 4-character id (length 0), False for a string id."""
    __slots__ = ("char",)

    def __new__(cls, value, char=None):
        self = super().__new__(cls, value)
        self.char = (len(value) == 4) if char is None else bool(char)
        return self


class Desc:
    __slots__ = ("name", "cls", "items")

    def __init__(self, cls, items=None, name="\0"):      # Photoshop names its objects "" (a lone terminator)
        self.cls = cls if isinstance(cls, Id) else Id(cls)
        self.name = name
        self.items = {}
        for key, value in (items or {}).items():
            self[key] = value

    def __getitem__(self, key):
        return self.items[key]

    def __setitem__(self, key, value):
        # A new key keeps the Id of an existing equal one (and with it how it was stored)
        for k in self.items:
            if k == key:
                self.items[k] = value
                return
        self.items[key if isinstance(key, Id) else Id(key)] = value

    def __delitem__(self, key):
        del self.items[key]

    def __contains__(self, key):
        return key in self.items

    def get(self, key, default=None):
        return self.items.get(key, default)

    def keys(self):
        return self.items.keys()

    def __eq__(self, other):
        return isinstance(other, Desc) and self.cls == other.cls and self.name == other.name and \
            list(self.items.items()) == list(other.items.items())

    def __repr__(self):
        return f"Desc({self.cls!r}, {self.items!r})"


class Unit:
    __slots__ = ("unit", "value")

    def __init__(self, unit, value):
        self.unit = unit
        self.value = float(value)

    def __eq__(self, other):
        return isinstance(other, Unit) and self.unit == other.unit and self.value == other.value

    def __repr__(self):
        return f"Unit({self.unit!r}, {self.value})"


class Enum:
    __slots__ = ("type", "value")

    def __init__(self, type_, value):
        self.type = type_ if isinstance(type_, Id) else Id(type_)
        self.value = value if isinstance(value, Id) else Id(value)

    def __eq__(self, other):
        return isinstance(other, Enum) and self.type == other.type and self.value == other.value

    def __repr__(self):
        return f"Enum({self.type!r}, {self.value!r})"


class Big(int):
    """'comp': a 64-bit integer."""


class Raw:
    __slots__ = ("ostype", "data")

    def __init__(self, ostype, data):
        self.ostype = ostype
        self.data = bytes(data)

    def __eq__(self, other):
        return isinstance(other, Raw) and self.ostype == other.ostype and self.data == other.data

    def __repr__(self):
        return f"Raw({self.ostype!r}, {len(self.data)} bytes)"


# --- reading --------------------------------------------------------------------------------------------------

class _Reader:
    def __init__(self, data, pos=0):
        self.data = data
        self.pos = pos

    def take(self, n):
        if n < 0 or self.pos + n > len(self.data):
            raise ValueError("descriptor runs past its block")
        out = self.data[self.pos:self.pos + n]
        self.pos += n
        return out

    def u32(self):
        return struct.unpack(">I", self.take(4))[0]

    def i32(self):
        return struct.unpack(">i", self.take(4))[0]

    def f64(self):
        return struct.unpack(">d", self.take(8))[0]

    def unicode(self):
        n = self.u32()
        return self.take(2 * n).decode("utf-16-be")

    def ident(self):
        n = self.u32()
        if n == 0:
            return Id(self.take(4).decode("latin-1"), True)
        return Id(self.take(n).decode("latin-1"), False)

    def desc(self):
        name = self.unicode()
        cls = self.ident()
        d = Desc(cls, name=name)
        for _ in range(self.u32()):
            key = self.ident()
            d.items[key] = self.value(self.take(4).decode("latin-1"))
        return d

    def value(self, ostype):
        start = self.pos
        if ostype in ("Objc", "GlbO"):
            d = self.desc()
            return d if ostype == "Objc" else Raw(ostype, self.data[start:self.pos])
        if ostype == "VlLs":
            return [self.value(self.take(4).decode("latin-1")) for _ in range(self.u32())]
        if ostype == "doub":
            return self.f64()
        if ostype == "UntF":
            unit = self.take(4).decode("latin-1")
            return Unit(unit, self.f64())
        if ostype == "TEXT":
            return self.unicode()
        if ostype == "enum":
            type_ = self.ident()
            return Enum(type_, self.ident())
        if ostype == "long":
            return self.i32()
        if ostype == "comp":
            return Big(struct.unpack(">q", self.take(8))[0])
        if ostype == "bool":
            return bool(self.take(1)[0])
        # Kept as bytes: skip over them
        if ostype in ("type", "GlbC"):
            self.unicode()
            self.ident()
        elif ostype in ("alis", "tdta", "Pth "):
            self.take(self.u32())
        elif ostype == "UnFl":
            self.take(4)
            self.take(8 * self.u32())
        elif ostype == "obj ":
            for _ in range(self.u32()):
                kind = self.take(4).decode("latin-1")
                if kind == "prop":
                    self.unicode(); self.ident(); self.ident()
                elif kind == "Clss":
                    self.unicode(); self.ident()
                elif kind == "Enmr":
                    self.unicode(); self.ident(); self.ident(); self.ident()
                elif kind == "rele":
                    self.unicode(); self.ident(); self.take(4)
                elif kind == "Idnt" or kind == "indx":
                    self.take(4)
                elif kind == "name":
                    self.unicode(); self.ident(); self.unicode()
                else:
                    raise ValueError(f"unknown reference form {kind!r}")
        elif ostype == "ObAr":
            self.u32()                       # version
            self.unicode()
            self.ident()
            for _ in range(self.u32()):
                self.ident()
                kind = self.take(4).decode("latin-1")
                if kind != "UnFl":
                    raise ValueError(f"unknown object array item {kind!r}")
                self.take(4)
                self.take(8 * self.u32())
        else:
            raise ValueError(f"unknown descriptor value type {ostype!r}")
        return Raw(ostype, self.data[start:self.pos])


def read(data, pos=0):
    """(descriptor, end) of a version 16 descriptor starting at pos (its version included)."""
    r = _Reader(bytes(data), pos)
    version = r.u32()
    if version != DESCRIPTOR_VERSION:
        raise ValueError(f"unknown descriptor version {version}")
    return r.desc(), r.pos


# --- writing --------------------------------------------------------------------------------------------------

def _ident(out, value):
    char = value.char if isinstance(value, Id) else len(value) == 4
    raw = value.encode("latin-1")
    if char:
        if len(raw) != 4:
            raise ValueError(f"{value!r} isn't a 4-character id")
        out += b"\0\0\0\0" + raw
    else:
        out += struct.pack(">I", len(raw)) + raw


def _unicode(out, text):
    raw = text.encode("utf-16-be")
    out += struct.pack(">I", len(raw) // 2) + raw


def _desc(out, d):
    _unicode(out, d.name)
    _ident(out, d.cls)
    out += struct.pack(">I", len(d.items))
    for key, value in d.items.items():
        _ident(out, key)
        _value(out, value)


def _value(out, v):
    if isinstance(v, Desc):
        out += b"Objc"
        _desc(out, v)
    elif isinstance(v, list):
        out += b"VlLs" + struct.pack(">I", len(v))
        for x in v:
            _value(out, x)
    elif isinstance(v, bool):
        out += b"bool" + (b"\1" if v else b"\0")
    elif isinstance(v, Big):
        out += b"comp" + struct.pack(">q", v)
    elif isinstance(v, int):
        out += b"long" + struct.pack(">i", v)
    elif isinstance(v, float):
        out += b"doub" + struct.pack(">d", v)
    elif isinstance(v, Unit):
        out += b"UntF" + v.unit.encode("latin-1") + struct.pack(">d", v.value)
    elif isinstance(v, str):
        out += b"TEXT"
        _unicode(out, v)
    elif isinstance(v, Enum):
        out += b"enum"
        _ident(out, v.type)
        _ident(out, v.value)
    elif isinstance(v, Raw):
        out += v.ostype.encode("latin-1") + v.data
    else:
        raise TypeError(f"can't store {type(v).__name__} in a descriptor")


def write(d):
    """A version 16 descriptor's bytes (its version included)."""
    out = bytearray(struct.pack(">I", DESCRIPTOR_VERSION))
    _desc(out, d)
    return bytes(out)


# --- blocks -------------------------------------------------------------------------------------------------------

def _pad4(data):
    return data + b"\0" * (-len(data) % 4)


def read_effects_block(data):
    """The descriptor of an object based effects block ('lfx2', 'lmfx'): a version (0) and a descriptor."""
    data = bytes(data)
    if struct.unpack(">I", data[:4])[0] != 0:
        raise ValueError("unknown layer effects version")
    return read(data, 4)[0]


def write_effects_block(d):
    return _pad4(struct.pack(">I", 0) + write(d))


def read_fill_block(data):
    """The descriptor of a fill layer's block ('GdFl', 'SoCo', 'PtFl'): just the descriptor."""
    return read(bytes(data), 0)[0]


def write_fill_block(d):
    return _pad4(write(d))


def read_versioned_block(data, version_size=2):
    """(version, descriptor, tail bytes) of an adjustment block that starts with a version before its descriptor
    ('blwh' and 'CgEd': a 2-byte... see the callers)."""
    data = bytes(data)
    head = data[:version_size]
    d, end = read(data, version_size)
    return head, d, data[end:]
