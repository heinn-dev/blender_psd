"""The bezier curve behind a gradient map, kept in the layer's own XMP metadata.

Photoshop keeps the packet with the layer (File Info for the layer, or a script's layer.xmpMetadata), so the curve
travels with the layer when it is duplicated or copied to another document. Two simple properties in the
BlenderPSD namespace:

    bpsd:gradientCurve   the gradient_curves state, JSON
    bpsd:gradientFitted  the colour stops that state was last written to the layer as, JSON; when the layer's
                         stops no longer match (the gradient was edited in Photoshop), the curve is out of date

Anything else in the packet is kept. Photoshop's XMP library may write the properties as elements or, in compact
form, as attributes of rdf:Description; both are read. No bpy here.
"""

import re
import xml.etree.ElementTree as ET

NS = "http://ns.blenderpsd.org/1.0/"
PREFIX = "bpsd"
CURVE = "gradientCurve"
FITTED = "gradientFitted"

_X = "adobe:ns:meta/"
_RDF = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
_KNOWN = {"x": _X, "rdf": _RDF, PREFIX: NS}
_AUTO_PREFIX = re.compile(r"ns\d+$")


def _q(ns, name):
    return f"{{{ns}}}{name}"


def _parse(xmp):
    """(root element, {prefix: uri} as declared in the packet). Raises ValueError when it isn't XML."""
    namespaces = {}
    try:
        for prefix, uri in re.findall(r'xmlns:([A-Za-z_][\w.-]*)\s*=\s*["\']([^"\']*)["\']', xmp):
            namespaces.setdefault(prefix, uri)
        root = ET.fromstring(xmp)
    except ET.ParseError as e:
        raise ValueError(f"The layer's XMP metadata isn't valid XML: {e}") from e
    return root, namespaces


def _descriptions(root):
    return list(root.iter(_q(_RDF, "Description")))


def _get(description, name):
    value = description.get(_q(NS, name))
    if value is not None:
        return value
    element = description.find(_q(NS, name))
    if element is not None:
        return element.text or ""
    return None


def read_gradient_curve(xmp):
    """{"curve": json, "fitted": json} from a layer's XMP packet, None when it holds no curve or isn't XML."""
    if not xmp or NS not in xmp:
        return None
    try:
        root, _ = _parse(xmp)
    except ValueError:
        return None
    for description in _descriptions(root):
        curve = _get(description, CURVE)
        if curve:
            return {"curve": curve, "fitted": _get(description, FITTED) or ""}
    return None


def write_gradient_curve(xmp, curve, fitted):
    """The layer's XMP packet with the curve set (curve empty or None: removed), keeping everything else.

    Raises ValueError when the existing packet isn't XML, rather than replacing what's in it.
    """
    if xmp and xmp.strip():
        root, namespaces = _parse(xmp)
    else:
        if not curve:
            return xmp or ""
        root, namespaces = ET.Element(_q(_X, "xmpmeta")), {}

    rdf = root if root.tag == _q(_RDF, "RDF") else root.find(_q(_RDF, "RDF"))
    if rdf is None:
        rdf = ET.SubElement(root, _q(_RDF, "RDF"))

    # Drop every copy of ours, then put it on the description that had it (or the first one)
    target = None
    for description in _descriptions(rdf):
        for name in (CURVE, FITTED):
            if description.get(_q(NS, name)) is not None:
                del description.attrib[_q(NS, name)]
                target = target if target is not None else description
            for element in description.findall(_q(NS, name)):
                description.remove(element)
                target = target if target is not None else description

    if curve:
        if target is None:
            existing = _descriptions(rdf)
            target = existing[0] if existing else ET.SubElement(rdf, _q(_RDF, "Description"), {_q(_RDF, "about"): ""})
        ET.SubElement(target, _q(NS, CURVE)).text = curve
        ET.SubElement(target, _q(NS, FITTED)).text = fitted or ""

    # Keep the packet's own prefixes rather than ElementTree's ns0, ns1, ...
    for prefix, uri in {**namespaces, **_KNOWN}.items():
        if not _AUTO_PREFIX.match(prefix):
            try:
                ET.register_namespace(prefix, uri)
            except ValueError:
                pass
    return ET.tostring(root, encoding="unicode")
