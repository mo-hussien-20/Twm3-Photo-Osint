"""
Twm3 - Photo | engine
Reads and cleans metadata (EXIF, GPS, XMP, IPTC, PNG text, MP4/MOV atoms, PDF info).

Supported: JPEG, PNG, WebP, TIFF, GIF, BMP, HEIC/HEIF/AVIF, MP4/MOV/M4V, PDF.
Image/HEIC/MP4 cleaning edits the file structure directly, so pixels / video streams
are never re-encoded. Originals are never modified: cleaning always writes a new file.

Dependencies: Pillow (required), pypdf (only for PDF files).
"""
import hashlib
import io
import logging
import os
import re
import shutil
import struct
import zlib
from datetime import datetime, timedelta, timezone
from xml.etree import ElementTree as ET

from PIL import Image, ImageOps
from PIL.ExifTags import GPSTAGS, TAGS

# ---------------------------------------------------------------- constants
IMAGE_EXTS = {".jpg", ".jpeg", ".jpe", ".png", ".webp", ".tif", ".tiff", ".gif", ".bmp",
              ".heic", ".heif", ".hif", ".avif"}
VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".3gp"}
PDF_EXTS = {".pdf"}
SUPPORTED_EXTS = IMAGE_EXTS | VIDEO_EXTS | PDF_EXTS

CATS = ("gps", "device", "dates", "author", "extras")
CAT_LABELS = {
    "gps": "GPS location & place names",
    "device": "Camera / phone model, serial numbers, software",
    "dates": "Date & time taken",
    "author": "Author, owner & copyright",
    "extras": "Thumbnails, XMP/IPTC, comments, hidden data",
}

# flag key -> (label, risk level, category it belongs to)
FLAG_INFO = {
    "gps":       ("GPS location",                                    "high",   "gps"),
    "serial":    ("Device serial number",                            "high",   "device"),
    "device":    ("Camera / phone model & software",                 "medium", "device"),
    "author":    ("Author / owner / copyright",                      "medium", "author"),
    "thumbnail": ("Embedded thumbnail (may show the uncropped original)", "medium", "extras"),
    "trailer":   ("Extra data appended after the file (e.g. motion photo)", "medium", "extras"),
    "ai":        ("AI generation data (prompt / workflow)",          "medium", "extras"),
    "dates":     ("Date & time taken",                               "low",    "dates"),
    "extras":    ("XMP / IPTC / comments / text metadata",           "low",    "extras"),
    "c2pa":      ("Content Credentials (C2PA)",                      "low",    "extras"),
}

# EXIF tags by category (used for classification and for selective removal)
T_DEVICE = {0x010F, 0x0110, 0x0131, 0x013C, 0x927C, 0xA431, 0xA432, 0xA433, 0xA434, 0xA435, 0xC614, 0xC62F}
T_SERIAL = {0xA431, 0xA435, 0xC62F}
T_DATES = {0x0132, 0x9003, 0x9004, 0x9010, 0x9011, 0x9012, 0x9290, 0x9291, 0x9292}
T_AUTHOR = {0x013B, 0x8298, 0x010E, 0xA430, 0x9286, 0x9C9B, 0x9C9C, 0x9C9D, 0x9C9E, 0x9C9F}
T_EXTRAS = {0xA420, 0x02BC, 0x83BB, 0x8649}
T_CAPTURE = {0x829A, 0x829D, 0x8822, 0x8827, 0x9204, 0x9207, 0x9209, 0x920A, 0xA405, 0xA403, 0xA406,
             0xA402, 0x9208, 0x9203, 0x9201, 0x9202, 0xA404, 0x8830}
T_IMAGE = {0x0100, 0x0101, 0x0112, 0x011A, 0x011B, 0x0128, 0xA001, 0xA002, 0xA003, 0x0213, 0x9000,
           0x9101, 0xA000, 0xA301}
XP_TAGS = {0x9C9B, 0x9C9C, 0x9C9D, 0x9C9E, 0x9C9F}
EXIF_CAT_TAGS = {"device": T_DEVICE, "dates": T_DATES, "author": T_AUTHOR, "extras": T_EXTRAS}

ORIENT = {1: "Normal", 2: "Mirrored", 3: "Rotated 180°", 4: "Mirrored vertically",
          5: "Mirrored + rotated 90° CCW", 6: "Rotated 90° CW", 7: "Mirrored + rotated 90° CW",
          8: "Rotated 90° CCW"}

XMP_NS = {
    "http://purl.org/dc/elements/1.1/": "dc",
    "http://ns.adobe.com/xap/1.0/": "xmp",
    "http://ns.adobe.com/exif/1.0/": "exif",
    "http://ns.adobe.com/tiff/1.0/": "tiff",
    "http://ns.adobe.com/photoshop/1.0/": "photoshop",
    "http://ns.adobe.com/xap/1.0/mm/": "xmpMM",
    "http://ns.adobe.com/exif/1.0/aux/": "aux",
    "http://ns.adobe.com/xap/1.0/rights/": "xmpRights",
    "http://iptc.org/std/Iptc4xmpCore/1.0/xmlns/": "Iptc4xmpCore",
    "http://iptc.org/std/Iptc4xmpExt/2008-02-29/": "Iptc4xmpExt",
    "http://ns.adobe.com/camera-raw-settings/1.0/": "crs",
    "http://ns.google.com/photos/1.0/camera/": "GCamera",
    "http://www.w3.org/1999/02/22-rdf-syntax-ns#": "rdf",
    "http://ns.adobe.com/pdf/1.3/": "pdf",
    "http://ns.adobe.com/xap/1.0/sType/ResourceEvent#": "stEvt",
}

logging.getLogger("pypdf").setLevel(logging.CRITICAL)       # damaged PDFs would otherwise spam warnings

MAX_READ = 400 * 1024 * 1024      # refuse to load absurdly large image/PDF files into memory


# ---------------------------------------------------------------- small helpers
def human_size(n):
    n = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{int(n)} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def sha256_of(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def sniff(path):
    """Detects the real file type from its first bytes (not from the extension)."""
    try:
        with open(path, "rb") as f:
            head = f.read(32)
    except OSError:
        return None
    if head.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head[:4] in (b"II*\x00", b"MM\x00*"):
        return "tiff"
    if head[:3] == b"GIF":
        return "gif"
    if head[:2] == b"BM":
        return "bmp"
    if head[:5] == b"%PDF-":
        return "pdf"
    if head[4:8] == b"ftyp":
        if head[8:12] in (b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"mif1", b"msf1",
                          b"avif", b"avis", b"heif"):
            return "heic"
        return "mp4"
    return None


def collect_files(paths, recursive=True):
    """Expands files/folders into a sorted list of supported files."""
    found, seen = [], set()

    def add(p):
        ap = os.path.abspath(p)
        if ap not in seen and os.path.splitext(ap)[1].lower() in SUPPORTED_EXTS:
            seen.add(ap)
            found.append(ap)

    for p in paths:
        if os.path.isdir(p):
            if recursive:
                for root, _dirs, files in os.walk(p):
                    for name in sorted(files):
                        add(os.path.join(root, name))
            else:
                for name in sorted(os.listdir(p)):
                    fp = os.path.join(p, name)
                    if os.path.isfile(fp):
                        add(fp)
        elif os.path.isfile(p):
            add(p)
    return found


def maps_urls(lat, lon):
    return {"google": f"https://www.google.com/maps?q={lat:.6f},{lon:.6f}",
            "osm": f"https://www.openstreetmap.org/?mlat={lat:.6f}&mlon={lon:.6f}#map=16/{lat:.6f}/{lon:.6f}"}


# ---------------------------------------------------------------- result container
def _new_result(path):
    return {"path": path, "name": os.path.basename(path), "kind": None, "format": None, "size": 0,
            "modified": "", "sha256": "", "error": None, "sections": [], "flags": {}, "gps": None,
            "summary": {}, "orientation": 1}


def _add(res, title, items):
    items = [(k, v) for k, v in items if v not in (None, "")]
    if not items:
        return
    for sec in res["sections"]:
        if sec["title"] == title:
            sec["items"].extend(items)
            return
    res["sections"].append({"title": title, "items": items})


def _flag(res, key, detail=""):
    if key not in res["flags"]:
        res["flags"][key] = detail


# ---------------------------------------------------------------- value formatting
def _decode_user_comment(v):
    prefix, body = v[:8], v[8:]
    if prefix.startswith(b"UNICODE"):
        return body.decode("utf-16-be" if body[:2] != b"\xff\xfe" else "utf-16", "ignore").strip("\x00 ")
    return body.decode("utf-8", "ignore").strip("\x00 ")


def _fmt(tag, v):
    try:
        if isinstance(v, bytes):
            if tag in XP_TAGS:
                return v.decode("utf-16-le", "ignore").rstrip("\x00")
            if tag == 0x9286:
                return _decode_user_comment(v)
            if tag in (0x9000, 0xA000):
                return v.decode("ascii", "ignore")
            if tag == 0x927C:
                return f"<{len(v)} bytes of maker-specific data>"
            if len(v) <= 40 and all(32 <= c < 127 or c == 0 for c in v):
                return v.decode("ascii", "ignore").rstrip("\x00")
            return f"<{len(v)} bytes>"
        if isinstance(v, str):
            return v.replace("\x00", "").strip()
        if isinstance(v, (tuple, list)):
            parts = [_fmt(tag, x) for x in list(v)[:16]]
            return ", ".join(parts) + (" …" if len(v) > 16 else "")
        if tag == 0x0112 and isinstance(v, int):
            return ORIENT.get(v, str(v))
        if hasattr(v, "numerator") and hasattr(v, "denominator"):
            num, den = v.numerator, v.denominator
            if den == 0:
                return "undefined"
            if tag == 0x829A and num:
                return f"1/{round(den / num)}" if num / den < 1 else f"{num / den:g}"
            if den == 1:
                return str(num)
            return f"{num / den:.6g}"
        if isinstance(v, float):
            return f"{v:.6g}"
        return str(v)
    except Exception:
        return str(v)


def _tag_name(tag):
    return TAGS.get(tag) or f"Tag 0x{tag:04X}"


def _to_float(v):
    try:
        if hasattr(v, "numerator") and hasattr(v, "denominator"):
            return v.numerator / v.denominator if v.denominator else None
        return float(v)
    except Exception:
        return None


def _dms_to_deg(dms, ref):
    try:
        d, m, s = (_to_float(x) for x in dms)
        if None in (d, m, s):
            return None
        deg = d + m / 60.0 + s / 3600.0
        if isinstance(ref, bytes):
            ref = ref.decode("ascii", "ignore")
        return -deg if str(ref).strip().upper() in ("S", "W") else deg
    except Exception:
        return None


def _dms_text(deg, pos, neg):
    ref = pos if deg >= 0 else neg
    deg = abs(deg)
    d = int(deg)
    m = int((deg - d) * 60)
    s = (deg - d - m / 60) * 3600
    return f"{d}° {m}' {s:.2f}\" {ref}"


# ---------------------------------------------------------------- EXIF
def exif_from_bytes(tiff):
    """tiff: raw TIFF block (with or without a leading b'Exif\\0\\0')."""
    ex = Image.Exif()
    ex.load(tiff if tiff.startswith(b"Exif\x00\x00") else b"Exif\x00\x00" + tiff)
    return ex


def exif_thumbnail_len(tiff):
    """Size in bytes of the embedded EXIF thumbnail (IFD1), or 0."""
    try:
        if tiff.startswith(b"Exif\x00\x00"):
            tiff = tiff[6:]
        bo = "<" if tiff[:2] == b"II" else ">"
        ifd0 = struct.unpack(bo + "I", tiff[4:8])[0]
        n = struct.unpack(bo + "H", tiff[ifd0:ifd0 + 2])[0]
        nxt = struct.unpack(bo + "I", tiff[ifd0 + 2 + 12 * n: ifd0 + 6 + 12 * n])[0]
        if not nxt:
            return 0
        m = struct.unpack(bo + "H", tiff[nxt:nxt + 2])[0]
        off = ln = 0
        for i in range(min(m, 64)):
            e = tiff[nxt + 2 + 12 * i: nxt + 14 + 12 * i]
            tag, typ, _cnt = struct.unpack(bo + "HHI", e[:8])
            val = struct.unpack(bo + "I", e[8:12])[0] if typ == 4 else struct.unpack(bo + "H", e[8:10])[0]
            if tag == 0x0201:
                off = val
            elif tag == 0x0202:
                ln = val
        return ln if off and ln else 0
    except Exception:
        return 0


def ingest_exif(res, ex, tiff=None):
    """Adds the content of a Pillow Exif object to the scan result."""
    groups = {"Device & software": [], "Capture settings": [], "Dates": [], "Author & copyright": [],
              "Image": [], "Other EXIF": []}

    def place(tag, value):
        text = _fmt(tag, value)
        if text in ("", None):
            return
        name = _tag_name(tag)
        if tag in T_DEVICE:
            groups["Device & software"].append((name, text))
            _flag(res, "serial" if tag in T_SERIAL else "device", name)
            if tag in T_SERIAL:
                _flag(res, "device", name)
        elif tag in T_DATES:
            groups["Dates"].append((name, text))
            _flag(res, "dates", name)
        elif tag in T_AUTHOR:
            groups["Author & copyright"].append((name, text))
            _flag(res, "author", name)
        elif tag in T_CAPTURE:
            groups["Capture settings"].append((name, text))
        elif tag in T_IMAGE:
            groups["Image"].append((name, text))
        else:
            groups["Other EXIF"].append((name, text))

    skip = {0x8769, 0x8825, 0xA005}
    for tag, value in ex.items():
        if tag in skip:
            continue
        if tag == 0x0112 and isinstance(value, int):
            res["orientation"] = value
        place(tag, value)
    try:
        for tag, value in ex.get_ifd(0x8769).items():
            if tag in skip:
                continue
            place(tag, value)
    except Exception:
        pass
    for title, items in groups.items():
        _add(res, title, items)

    # GPS
    try:
        gps = dict(ex.get_ifd(0x8825))
    except Exception:
        gps = {}
    if gps:
        lat = _dms_to_deg(gps.get(2), gps.get(1)) if 2 in gps else None
        lon = _dms_to_deg(gps.get(4), gps.get(3)) if 4 in gps else None
        items = []
        if lat is not None and lon is not None and not (lat == 0 and lon == 0) \
                and -90 <= lat <= 90 and -180 <= lon <= 180:
            alt = _to_float(gps.get(6))
            if alt is not None and gps.get(5) in (1, b"\x01"):
                alt = -alt
            res["gps"] = {"lat": lat, "lon": lon, "alt": alt, "source": "EXIF", **maps_urls(lat, lon)}
            items += [("Latitude", f"{lat:.6f}  ({_dms_text(lat, 'N', 'S')})"),
                      ("Longitude", f"{lon:.6f}  ({_dms_text(lon, 'E', 'W')})")]
            if alt is not None:
                items.append(("Altitude", f"{alt:.1f} m"))
            _flag(res, "gps", f"{lat:.5f}, {lon:.5f}")
        for tag, value in gps.items():
            if tag in (1, 2, 3, 4, 5, 6):
                continue
            items.append((GPSTAGS.get(tag, f"GPS tag {tag}"), _fmt(tag, value)))
        _add(res, "GPS", items)

    if tiff is not None:
        tl = exif_thumbnail_len(tiff)
        if tl:
            _add(res, "Embedded thumbnail", [("Thumbnail", f"{human_size(tl)} JPEG inside the EXIF block")])
            _flag(res, "thumbnail", human_size(tl))


# ---------------------------------------------------------------- XMP
_XMP_GPS_KEYS = ("GPSLatitude", "GPSLongitude")


def parse_xmp(raw):
    """Returns [(key, value), ...] from an XMP packet. Never raises."""
    text = raw.decode("utf-8", "ignore")
    props = []
    m = re.search(r"<x:xmpmeta.*?</x:xmpmeta>", text, re.S)
    body = m.group(0) if m else text
    if "<!DOCTYPE" in body or "<!ENTITY" in body:
        body = ""                      # refuse entity tricks; fall back to the regex below
    try:
        if not body:
            raise ValueError("skip xml")
        root = ET.fromstring(body)

        def name_of(tag):
            if tag.startswith("{"):
                uri, local = tag[1:].split("}", 1)
                return f"{XMP_NS.get(uri, uri.rstrip('/#').rsplit('/', 1)[-1])}:{local}"
            return tag

        for desc in root.iter("{http://www.w3.org/1999/02/22-rdf-syntax-ns#}Description"):
            for k, v in desc.attrib.items():
                if k.startswith("{http://www.w3.org/2000/xmlns/}") or "rdf:about" in name_of(k):
                    continue
                props.append((name_of(k), v))
            for child in desc:
                vals = [(li.text or "").strip() for li in child.iter(
                    "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}li")]
                vals = [x for x in vals if x]
                if vals:
                    props.append((name_of(child.tag), ", ".join(vals)))
                elif (child.text or "").strip():
                    props.append((name_of(child.tag), child.text.strip()))
    except Exception:
        for k, v in re.findall(r'([A-Za-z0-9]+:[A-Za-z0-9]+)="([^"]*)"', text):
            props.append((k, v))
    out, seen = [], set()
    for k, v in props:
        if (k, v) in seen or not v:
            continue
        seen.add((k, v))
        out.append((k, v if len(v) <= 300 else v[:297] + "…"))
        if len(out) >= 150:
            break
    return out


def _xmp_cats(props):
    """Which categories does an XMP packet contain? Returns a set of category keys."""
    cats = set()
    for k, _v in props:
        kl = k.lower()
        local = kl.split(":", 1)[-1]
        if local.startswith("gps") or "location" in local or local in ("city", "country", "state"):
            cats.add("gps")
        elif local in ("make", "model", "creatortool", "serialnumber", "lens", "lensmodel", "lensinfo",
                       "cameraserialnumber", "internalserialnumber") or kl.startswith("aux:"):
            cats.add("device")
        elif local in ("createdate", "modifydate", "metadatadate", "datetimeoriginal", "datetimedigitized",
                       "datecreated", "datetime"):
            cats.add("dates")
        elif kl in ("dc:creator", "dc:rights", "xmprights:owner", "photoshop:credit", "photoshop:authorsposition",
                    "xmprights:usageterms") or local in ("artist", "copyright", "owner"):
            cats.add("author")
        elif kl.startswith(("xmpmm:", "stevt:", "crs:", "dc:title", "dc:description", "dc:subject")):
            cats.add("extras")
        else:
            cats.add("extras")
    return cats


def _parse_xmp_coord(text):
    """'30,2.6667N' or '30,2,40N' -> decimal degrees."""
    try:
        text = text.strip()
        ref = text[-1].upper() if text[-1].upper() in "NSEW" else ""
        parts = [float(x) for x in (text[:-1] if ref else text).split(",")]
        deg = parts[0] + (parts[1] / 60 if len(parts) > 1 else 0) + (parts[2] / 3600 if len(parts) > 2 else 0)
        return -deg if ref in ("S", "W") else deg
    except Exception:
        return None


def ingest_xmp(res, raw, label="XMP"):
    props = parse_xmp(raw)
    if not props:
        return props
    _add(res, label, props)
    _flag(res, "extras", "XMP")
    cats = _xmp_cats(props)
    if "author" in cats:
        _flag(res, "author", "XMP")
    if "device" in cats:
        _flag(res, "device", "XMP")
    if "dates" in cats:
        _flag(res, "dates", "XMP")
    d = dict(props)
    lat_t, lon_t = d.get("exif:GPSLatitude"), d.get("exif:GPSLongitude")
    if lat_t and lon_t:
        lat, lon = _parse_xmp_coord(lat_t), _parse_xmp_coord(lon_t)
        if lat is not None and lon is not None:
            if not res["gps"]:
                res["gps"] = {"lat": lat, "lon": lon, "alt": None, "source": "XMP", **maps_urls(lat, lon)}
            _flag(res, "gps", "XMP")
    elif any(k.split(":", 1)[-1].startswith("GPS") for k, _ in props):
        _flag(res, "gps", "XMP")
    for k, _v in props:
        if k.lower().startswith(("gcamera:", "container:")) and "motion" in k.lower():
            _flag(res, "trailer", "motion photo")
    return props


# ---------------------------------------------------------------- IPTC
IPTC_NAMES = {5: "Object name", 15: "Category", 25: "Keywords", 40: "Special instructions", 55: "Date created",
              60: "Time created", 80: "By-line (author)", 85: "By-line title", 90: "City", 92: "Sub-location",
              95: "Province / state", 101: "Country", 105: "Headline", 110: "Credit", 115: "Source",
              116: "Copyright notice", 120: "Caption", 122: "Writer / editor"}
IPTC_CAT = {80: "author", 85: "author", 110: "author", 116: "author", 122: "author", 90: "gps", 92: "gps",
            95: "gps", 101: "gps", 55: "dates", 60: "dates"}


def parse_iptc(payload):
    """payload: content of a JPEG APP13 'Photoshop 3.0' segment (after the identifier)."""
    out = []
    p, n = 0, len(payload)
    while p + 12 <= n and payload[p:p + 4] == b"8BIM":
        rid = struct.unpack(">H", payload[p + 4:p + 6])[0]
        nlen = payload[p + 6]
        q = p + 7 + nlen
        if (1 + nlen) % 2:
            q += 1
        size = struct.unpack(">I", payload[q:q + 4])[0]
        data = payload[q + 4:q + 4 + size]
        if rid == 0x0404:
            i = 0
            while i + 5 <= len(data) and data[i] == 0x1C:
                rec, ds = data[i + 1], data[i + 2]
                ln = struct.unpack(">H", data[i + 3:i + 5])[0]
                if ln & 0x8000:
                    break
                val = data[i + 5:i + 5 + ln]
                if rec == 2:
                    try:
                        txt = val.decode("utf-8")
                    except UnicodeDecodeError:
                        txt = val.decode("latin-1")
                    out.append((ds, txt.strip("\x00 ")))
                i += 5 + ln
        p = q + 4 + size + (size % 2)
    return out


def ingest_iptc(res, dsets):
    if not dsets:
        return
    _add(res, "IPTC", [(IPTC_NAMES.get(ds, f"IPTC {ds}"), v) for ds, v in dsets if v])
    _flag(res, "extras", "IPTC")
    cats = {IPTC_CAT.get(ds) for ds, _ in dsets} - {None}
    if "author" in cats:
        _flag(res, "author", "IPTC")
    if "gps" in cats:
        _flag(res, "gps", "IPTC place names")
    if "dates" in cats:
        _flag(res, "dates", "IPTC")


def _iptc_cats(dsets):
    cats = {IPTC_CAT.get(ds, "extras") for ds, _ in dsets}
    return cats or {"extras"}


# ---------------------------------------------------------------- JPEG
def jpeg_layout(data):
    """Returns (segments, sos_start, eoi_end). segments = [(marker, start, end)] before the first SOS."""
    if data[:2] != b"\xff\xd8":
        raise ValueError("not a JPEG file")
    segs, i, n = [], 2, len(data)
    while i < n - 3:
        if data[i] != 0xFF:
            raise ValueError("corrupt JPEG structure")
        while i < n - 1 and data[i + 1] == 0xFF:
            i += 1
        m = data[i + 1]
        if m == 0xDA:
            return segs, i, _jpeg_end(data, i)
        if m == 0xD9:
            return segs, i, i + 2
        if m == 0x01 or 0xD0 <= m <= 0xD8:
            i += 2
            continue
        ln = struct.unpack(">H", data[i + 2:i + 4])[0]
        if ln < 2 or i + 2 + ln > n:
            raise ValueError("corrupt JPEG segment")
        segs.append((m, i, i + 2 + ln))
        i += 2 + ln
    raise ValueError("JPEG has no image data")


def _jpeg_end(data, i):
    n = len(data)
    ln = struct.unpack(">H", data[i + 2:i + 4])[0]
    i += 2 + ln
    while True:
        j = data.find(b"\xff", i)
        if j < 0 or j + 1 >= n:
            return n
        m = data[j + 1]
        if m == 0x00 or 0xD0 <= m <= 0xD7:
            i = j + 2
        elif m == 0xFF:
            i = j + 1
        elif m == 0xD9:
            return j + 2
        elif m == 0x01 or m == 0xD8:
            i = j + 2
        else:
            ln = struct.unpack(">H", data[j + 2:j + 4])[0] if j + 4 <= n else 2
            i = j + 2 + ln


def _jpeg_classify(marker, payload):
    """Returns a short kind string for a JPEG header segment."""
    if marker == 0xE0:
        return "jfxx" if payload.startswith(b"JFXX\x00") else "jfif"
    if marker == 0xE1:
        if payload.startswith(b"Exif\x00\x00"):
            return "exif"
        if payload.startswith(b"http://ns.adobe.com/xap/1.0/\x00"):
            return "xmp"
        if payload.startswith(b"http://ns.adobe.com/xmp/extension/\x00"):
            return "xmp_ext"
        return "app1_other"
    if marker == 0xE2:
        if payload.startswith(b"ICC_PROFILE\x00"):
            return "icc"
        if payload.startswith(b"MPF\x00"):
            return "mpf"
        return "app2_other"
    if marker == 0xEB and payload[:2] == b"JP":
        return "jumbf"
    if marker == 0xED and payload.startswith(b"Photoshop 3.0\x00"):
        return "iptc"
    if marker == 0xEE and payload.startswith(b"Adobe"):
        return "adobe"
    if marker == 0xFE:
        return "comment"
    if 0xE0 <= marker <= 0xEF:
        return "app_other"
    return "struct"


def _read_jpeg(res, data):
    segs, sos, eoi_end = jpeg_layout(data)
    exif_tiff = xmp = None
    iptc = []
    structure = []
    for marker, s, e in segs:
        payload = data[s + 4:e]
        kind = _jpeg_classify(marker, payload)
        if kind == "exif" and exif_tiff is None:
            exif_tiff = payload[6:]
        elif kind == "xmp" and xmp is None:
            xmp = payload[29:]
        elif kind == "iptc":
            iptc += parse_iptc(payload[14:])
        elif kind == "comment":
            txt = payload.decode("utf-8", "ignore").strip("\x00 ")
            if txt:
                _add(res, "JPEG comment", [("Comment", txt[:500])])
                _flag(res, "extras", "comment")
        elif kind == "jfxx":
            _flag(res, "thumbnail", "JFXX")
        elif kind == "jumbf":
            _flag(res, "c2pa", "JUMBF")
        if kind != "struct":
            structure.append(f"APP{marker - 0xE0}  {kind}  ({human_size(e - s)})")
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF) and len(payload) >= 5:
            h, w = struct.unpack(">HH", payload[1:5])
            res["summary"]["width"], res["summary"]["height"] = w, h
            res["summary"]["progressive"] = marker in (0xC2, 0xC6, 0xCA, 0xCE)
    if exif_tiff:
        try:
            ingest_exif(res, exif_from_bytes(exif_tiff), exif_tiff)
        except Exception as e:
            _add(res, "EXIF", [("Could not parse EXIF", f"{type(e).__name__}: {e}")])
    if xmp:
        ingest_xmp(res, xmp)
    ingest_iptc(res, iptc)
    trailer = len(data) - eoi_end
    if trailer > 16:
        _add(res, "Extra data", [("Data after the JPEG image", f"{human_size(trailer)} appended after the end of the image")])
        _flag(res, "trailer", human_size(trailer))
    _add(res, "File structure", [("Segments", "\n".join(structure))] if structure else [])


def _jpeg_has_orientation(tiff):
    try:
        return exif_from_bytes(tiff).get(0x0112, 1)
    except Exception:
        return 1


def orientation_exif(orientation):
    ex = Image.Exif()
    ex[0x0112] = orientation
    return ex.tobytes()                          # starts with b"Exif\0\0"


def rewrite_exif(tiff, cats):
    """Removes the selected categories from an EXIF block.
    Returns the new block (with b'Exif\\0\\0' prefix), or None if nothing is left."""
    ex = exif_from_bytes(tiff)
    exif_ifd = ex.get_ifd(0x8769)
    if "gps" in cats and 0x8825 in ex:
        del ex[0x8825]
    for cat in cats:
        for tag in EXIF_CAT_TAGS.get(cat, ()):
            ex.pop(tag, None)
            exif_ifd.pop(tag, None)
    if not exif_ifd:
        ex.pop(0x8769, None)
    remaining = [t for t in ex.keys() if t not in (0x8769, 0x8825)]
    if not remaining and 0x8769 not in ex and 0x8825 not in ex:
        return None
    return ex.tobytes()



def _thumb_note(tiff, removed):
    """Rewriting an EXIF block always drops its embedded thumbnail - say so."""
    if exif_thumbnail_len(tiff):
        removed.append("EXIF thumbnail (dropped when EXIF is rewritten)")

def _build_segment(marker, payload):
    return b"\xff" + bytes([marker]) + struct.pack(">H", len(payload) + 2) + payload


def clean_jpeg(data, cats, keep_orientation=True):
    """Returns (new_bytes, removed_list)."""
    cats = set(cats)
    full = cats >= set(CATS)
    segs, sos, eoi_end = jpeg_layout(data)
    out = [data[:2]]
    removed = []
    exif_done = False
    orientation = 1
    for marker, s, e in segs:
        payload = data[s + 4:e]
        kind = _jpeg_classify(marker, payload)
        keep = True
        if kind == "exif":
            tiff = payload[6:]
            orientation = _jpeg_has_orientation(tiff) if orientation == 1 else orientation
            if full:
                keep = False
                removed.append("EXIF")
            elif not exif_done:
                try:
                    new = rewrite_exif(tiff, cats)
                except Exception:
                    new = None
                    removed.append("EXIF (unreadable, removed)")
                if new is None:
                    keep = False
                    removed.append("EXIF")
                else:
                    out.append(_build_segment(0xE1, new))
                    removed.append("EXIF fields: " + ", ".join(sorted(cats)))
                    _thumb_note(tiff, removed)
                    keep = False                      # already written in rewritten form
                exif_done = True
            else:
                keep = False
        elif kind in ("xmp", "xmp_ext"):
            props = parse_xmp(payload[29:] if kind == "xmp" else b"")
            present = _xmp_cats(props) if kind == "xmp" else {"extras"}
            if full or "extras" in cats or (present & cats):
                keep = False
                removed.append("XMP")
        elif kind == "iptc":
            present = _iptc_cats(parse_iptc(payload[14:]))
            if full or "extras" in cats or (present & cats):
                keep = False
                removed.append("IPTC")
        elif kind in ("comment", "jfxx", "mpf", "app_other", "app1_other", "app2_other", "jumbf"):
            if full or "extras" in cats:
                keep = False
                removed.append({"comment": "JPEG comment", "jfxx": "JFXX thumbnail", "mpf": "MPF data",
                                "jumbf": "C2PA / JUMBF"}.get(kind, f"APP{marker - 0xE0} data"))
        if keep:
            out.append(data[s:e])
    if full and keep_orientation and orientation in (2, 3, 4, 5, 6, 7, 8):
        # keep the picture upright: write an EXIF block that contains ONLY the orientation
        out.insert(1, _build_segment(0xE1, orientation_exif(orientation)))
        removed.append("(kept orientation only)")
    out.append(data[sos:eoi_end])
    trailer = data[eoi_end:]
    if trailer and not ("extras" in cats):
        out.append(trailer)
    elif trailer:
        removed.append(f"appended data ({human_size(len(trailer))})")
    return b"".join(out), removed


# ---------------------------------------------------------------- PNG
PNG_SIG = b"\x89PNG\r\n\x1a\n"
AI_KEYS = {"parameters", "prompt", "workflow", "negative_prompt", "sd-metadata", "invokeai_metadata",
           "dream", "generation_data", "comfyui", "sd_metadata"}


def png_chunks(data):
    """Yields (type, start, end, payload_start, payload_end); stops after IEND."""
    p, n = 8, len(data)
    while p + 12 <= n:
        ln = struct.unpack(">I", data[p:p + 4])[0]
        typ = data[p + 4:p + 8]
        end = p + 12 + ln
        if end > n:
            break
        yield typ, p, end, p + 8, p + 8 + ln
        p = end
        if typ == b"IEND":
            break


def _png_text(typ, payload):
    """Returns (keyword, text) for tEXt / zTXt / iTXt chunks."""
    try:
        if typ == b"tEXt":
            k, _, t = payload.partition(b"\x00")
            return k.decode("latin-1"), t.decode("latin-1")
        if typ == b"zTXt":
            k, _, rest = payload.partition(b"\x00")
            return k.decode("latin-1"), zlib.decompress(rest[1:], 0, 20 << 20).decode("latin-1", "ignore")
        if typ == b"iTXt":
            k, _, rest = payload.partition(b"\x00")
            comp, rest = rest[0], rest[2:]
            _lang, _, rest = rest.partition(b"\x00")
            _tr, _, text = rest.partition(b"\x00")
            if comp:
                text = zlib.decompress(text, 0, 20 << 20)
            return k.decode("latin-1"), text.decode("utf-8", "ignore")
    except Exception:
        return None
    return None


def _text_cat(keyword):
    k = keyword.lower()
    if k in ("author", "artist", "creator", "copyright", "rights", "owner", "credit", "by-line"):
        return "author"
    if k in ("software", "source", "hardware", "device", "camera", "model", "make", "generator", "encoder", "tool"):
        return "device"
    if k in ("creation time", "date", "create date", "modify date", "time", "timestamp", "date:create", "date:modify"):
        return "dates"
    if any(s in k for s in ("gps", "latitude", "longitude", "location", "geo")):
        return "gps"
    return "extras"


def _read_png(res, data):
    texts, exif_tiff, xmp = [], None, None
    last_end = 8
    for typ, s, e, ps, pe in png_chunks(data):
        last_end = e
        payload = data[ps:pe]
        if typ == b"IHDR" and len(payload) >= 13:
            w, h, depth, ctype = struct.unpack(">IIBB", payload[:10])
            res["summary"].update(width=w, height=h)
            _add(res, "Image", [("Bit depth", str(depth)), ("Colour type", str(ctype))])
        elif typ in (b"tEXt", b"zTXt", b"iTXt"):
            kv = _png_text(typ, payload)
            if kv:
                k, v = kv
                if k == "XML:com.adobe.xmp":
                    xmp = v.encode("utf-8")
                else:
                    texts.append((k, v))
        elif typ == b"eXIf":
            exif_tiff = payload
        elif typ == b"tIME" and len(payload) == 7:
            y, mo, d, hh, mm, ss = struct.unpack(">HBBBBB", payload)
            _add(res, "Dates", [("Last modified (tIME)", f"{y:04d}-{mo:02d}-{d:02d} {hh:02d}:{mm:02d}:{ss:02d}")])
            _flag(res, "dates", "tIME")
        elif typ == b"pHYs" and len(payload) == 9:
            x, y, unit = struct.unpack(">IIB", payload)
            if unit == 1:
                _add(res, "Image", [("Resolution", f"{x * 0.0254:.0f} × {y * 0.0254:.0f} DPI")])
        elif typ == b"iCCP":
            _add(res, "Image", [("ICC profile", payload.split(b"\x00", 1)[0].decode("latin-1", "ignore"))])
        elif typ == b"caBX":
            _flag(res, "c2pa", "caBX")
    if texts:
        _add(res, "PNG text chunks", [(k, v if len(v) <= 600 else v[:597] + "…") for k, v in texts])
        for k, v in texts:
            cat = _text_cat(k)
            _flag(res, {"gps": "gps", "device": "device", "dates": "dates", "author": "author"}.get(cat, "extras"), k)
            if k.lower() in AI_KEYS:
                _flag(res, "ai", k)
    if exif_tiff:
        try:
            ingest_exif(res, exif_from_bytes(exif_tiff), exif_tiff)
        except Exception as e:
            _add(res, "EXIF", [("Could not parse EXIF", f"{type(e).__name__}: {e}")])
    if xmp:
        ingest_xmp(res, xmp)
    trailer = len(data) - last_end
    if trailer > 0:
        _add(res, "Extra data", [("Data after IEND", f"{human_size(trailer)} appended after the end of the image")])
        _flag(res, "trailer", human_size(trailer))


def _png_chunk(typ, payload):
    return struct.pack(">I", len(payload)) + typ + payload + struct.pack(">I", zlib.crc32(typ + payload) & 0xFFFFFFFF)


def clean_png(data, cats, keep_orientation=True):
    cats = set(cats)
    full = cats >= set(CATS)
    out = [PNG_SIG]
    removed = []
    orientation = 1
    new_exif_chunk = None
    exif_seen = False
    for typ, s, e, ps, pe in png_chunks(data):
        payload = data[ps:pe]
        keep = True
        if typ in (b"tEXt", b"zTXt", b"iTXt"):
            kv = _png_text(typ, payload)
            k = kv[0] if kv else ""
            if k == "XML:com.adobe.xmp":
                present = _xmp_cats(parse_xmp(kv[1].encode("utf-8"))) if kv else {"extras"}
                if full or "extras" in cats or (present & cats):
                    keep = False
                    removed.append("XMP")
            elif full or _text_cat(k) in cats:
                keep = False
                removed.append(f"text: {k}")
        elif typ == b"tIME":
            if full or "dates" in cats:
                keep = False
                removed.append("tIME")
        elif typ == b"caBX":
            if full or "extras" in cats:
                keep = False
                removed.append("C2PA")
        elif typ == b"eXIf":
            exif_seen = True
            orientation = _jpeg_has_orientation(payload)
            if full:
                keep = False
                removed.append("EXIF")
            else:
                try:
                    new = rewrite_exif(payload, cats)
                except Exception:
                    new = None
                keep = False
                if new is not None:
                    out.append(_png_chunk(b"eXIf", new[6:]))
                    removed.append("EXIF fields: " + ", ".join(sorted(cats)))
                    _thumb_note(payload, removed)
                else:
                    removed.append("EXIF")
        if keep:
            out.append(data[s:e])
        if typ == b"IHDR":
            out.append(b"")                      # placeholder: orientation chunk goes here
            ihdr_index = len(out) - 1
    if full and keep_orientation and exif_seen and orientation in (2, 3, 4, 5, 6, 7, 8):
        out[ihdr_index] = _png_chunk(b"eXIf", orientation_exif(orientation)[6:])
        removed.append("(kept orientation only)")
    trailer_start = None
    last = 8
    for _t, _s, e, _ps, _pe in png_chunks(data):
        last = e
    if last < len(data):
        if "extras" in cats:
            removed.append(f"appended data ({human_size(len(data) - last)})")
        else:
            out.append(data[last:])
    return b"".join(out), removed


# ---------------------------------------------------------------- WebP
def webp_chunks(data):
    """Yields (fourcc, start, payload_start, payload_end, end_with_padding)."""
    p, n = 12, len(data)
    while p + 8 <= n:
        fourcc = data[p:p + 4]
        size = struct.unpack("<I", data[p + 4:p + 8])[0]
        pe = p + 8 + size
        end = pe + (size & 1)
        if pe > n:
            break
        yield fourcc, p, p + 8, pe, min(end, n)
        p = end


def _read_webp(res, data):
    for fourcc, s, ps, pe, _end in webp_chunks(data):
        payload = data[ps:pe]
        if fourcc == b"VP8X" and len(payload) >= 10:
            w = int.from_bytes(payload[4:7], "little") + 1
            h = int.from_bytes(payload[7:10], "little") + 1
            res["summary"].update(width=w, height=h)
            flags = payload[0]
            _add(res, "Image", [("Animated", "yes" if flags & 0x02 else "no"),
                                ("Alpha channel", "yes" if flags & 0x10 else "no")])
        elif fourcc == b"EXIF":
            try:
                ingest_exif(res, exif_from_bytes(payload), payload)
            except Exception as e:
                _add(res, "EXIF", [("Could not parse EXIF", f"{type(e).__name__}: {e}")])
        elif fourcc == b"XMP ":
            ingest_xmp(res, payload)


def clean_webp(data, cats, keep_orientation=True):
    cats = set(cats)
    full = cats >= set(CATS)
    removed = []
    chunks = []
    has_exif = has_xmp = False
    orientation = 1
    vp8x_index = None
    for fourcc, s, ps, pe, end in webp_chunks(data):
        payload = data[ps:pe]
        raw = data[s:end]
        if fourcc == b"VP8X":
            vp8x_index = len(chunks)
        if fourcc == b"EXIF":
            orientation = _jpeg_has_orientation(payload)
            if full:
                removed.append("EXIF")
                if keep_orientation and orientation in (2, 3, 4, 5, 6, 7, 8):
                    new = orientation_exif(orientation)[6:]
                    chunks.append(b"EXIF" + struct.pack("<I", len(new)) + new + (b"\x00" if len(new) & 1 else b""))
                    has_exif = True
                    removed.append("(kept orientation only)")
                continue
            try:
                new = rewrite_exif(payload, cats)
            except Exception:
                new = None
            if new is None:
                removed.append("EXIF")
                continue
            new = new[6:]
            chunks.append(b"EXIF" + struct.pack("<I", len(new)) + new + (b"\x00" if len(new) & 1 else b""))
            has_exif = True
            removed.append("EXIF fields: " + ", ".join(sorted(cats)))
            _thumb_note(payload, removed)
            continue
        if fourcc == b"XMP ":
            present = _xmp_cats(parse_xmp(payload))
            if full or "extras" in cats or (present & cats):
                removed.append("XMP")
                continue
            has_xmp = True
        chunks.append(raw)
    if vp8x_index is not None:
        hdr = bytearray(chunks[vp8x_index])
        flags = hdr[8]
        flags = (flags | 0x08) if has_exif else (flags & ~0x08)
        flags = (flags | 0x04) if has_xmp else (flags & ~0x04)
        hdr[8] = flags
        chunks[vp8x_index] = bytes(hdr)
    body = b"WEBP" + b"".join(chunks)
    return b"RIFF" + struct.pack("<I", len(body)) + body, removed


# ---------------------------------------------------------------- ISO BMFF (HEIC + MP4/MOV)
def iter_boxes(data, start, end):
    p = start
    while p + 8 <= end:
        size = struct.unpack(">I", data[p:p + 4])[0]
        typ = data[p + 4:p + 8]
        hl = 8
        if size == 1:
            if p + 16 > end:
                break
            size = struct.unpack(">Q", data[p + 8:p + 16])[0]
            hl = 16
        elif size == 0:
            size = end - p
        if size < hl or p + size > end:
            break
        yield typ, p, hl, p + size
        p += size


def _cstr(data, p, end):
    q = data.find(b"\x00", p, end)
    if q < 0:
        return data[p:end].decode("utf-8", "ignore"), end
    return data[p:q].decode("utf-8", "ignore"), q + 1


def _int(b):
    return int.from_bytes(b, "big") if b else 0


def parse_heic(data):
    """Returns dict: brand, size, rotation, exif (offset,length,tiff_start) | None,
    xmp [(offset,length)], mime_items."""
    info = {"brand": "", "w": 0, "h": 0, "rotation": 0, "exif": None, "xmp": []}
    for typ, p, hl, e in iter_boxes(data, 0, len(data)):
        if typ == b"ftyp":
            info["brand"] = data[p + hl:p + hl + 4].decode("ascii", "ignore")
        if typ != b"meta":
            continue
        base = p + hl + 4
        items, locs = {}, {}
        for t, bp, bhl, be in iter_boxes(data, base, e):
            if t == b"iinf":
                ver = data[bp + bhl]
                q = bp + bhl + 4
                q += 2 if ver == 0 else 4
                for it, ip, ihl, ie in iter_boxes(data, q, be):
                    if it != b"infe":
                        continue
                    r = ip + ihl
                    v = data[r]
                    r += 4
                    if v in (2, 3):
                        iid = _int(data[r:r + (2 if v == 2 else 4)])
                        r += 2 if v == 2 else 4
                        r += 2
                        itype = data[r:r + 4]
                        r += 4
                        _name, r = _cstr(data, r, ie)
                        ctype = None
                        if itype == b"mime":
                            ctype, r = _cstr(data, r, ie)
                        items[iid] = (itype, ctype)
            elif t == b"iloc":
                r = bp + bhl
                ver = data[r]
                r += 4
                b0, b1 = data[r], data[r + 1]
                r += 2
                osz, lsz, bsz, isz = b0 >> 4, b0 & 15, b1 >> 4, (b1 & 15) if ver in (1, 2) else 0
                count = _int(data[r:r + 2]) if ver < 2 else _int(data[r:r + 4])
                r += 2 if ver < 2 else 4
                for _ in range(count):
                    iid = _int(data[r:r + (2 if ver < 2 else 4)])
                    r += 2 if ver < 2 else 4
                    method = 0
                    if ver in (1, 2):
                        method = _int(data[r:r + 2]) & 0xF
                        r += 2
                    r += 2                                  # data_reference_index
                    base_off = _int(data[r:r + bsz])
                    r += bsz
                    ecount = _int(data[r:r + 2])
                    r += 2
                    extents = []
                    for _e in range(ecount):
                        r += isz
                        off = _int(data[r:r + osz])
                        r += osz
                        ln = _int(data[r:r + lsz])
                        r += lsz
                        extents.append((base_off + off, ln))
                    locs[iid] = (method, extents)
            elif t == b"iprp":
                for ct, cp, chl, ce in iter_boxes(data, bp + bhl, be):
                    if ct != b"ipco":
                        continue
                    for pt, pp, phl, pe2 in iter_boxes(data, cp + chl, ce):
                        if pt == b"ispe":
                            w, h = struct.unpack(">II", data[pp + phl + 4:pp + phl + 12])
                            if w * h > info["w"] * info["h"]:
                                info["w"], info["h"] = w, h
                        elif pt == b"irot":
                            info["rotation"] = (data[pp + phl] & 3) * 90
        for iid, (itype, ctype) in items.items():
            if iid not in locs or locs[iid][0] != 0 or not locs[iid][1]:
                continue
            ext = locs[iid][1]
            if itype == b"Exif" and info["exif"] is None:
                off, ln = ext[0]
                if ln >= 12 and off + ln <= len(data):
                    tstart = off + 4 + _int(data[off:off + 4])
                    if data[tstart:tstart + 4] not in (b"MM\x00*", b"II*\x00"):
                        m = re.search(rb"MM\x00\*|II\*\x00", data[off + 4:off + 80])
                        tstart = off + 4 + m.start() if m else None
                    if tstart is not None:
                        info["exif"] = (off, ln, tstart)
            elif itype == b"mime" and ctype and "xmp" in ctype.lower() or (itype == b"mime" and ctype == "application/rdf+xml"):
                info["xmp"].append(ext[0])
        break
    return info


def _read_heic(res, data):
    info = parse_heic(data)
    if info["w"]:
        res["summary"].update(width=info["w"], height=info["h"])
    _add(res, "Image", [("Brand", info["brand"]), ("Rotation", f"{info['rotation']}°" if info["rotation"] else "")])
    if info["exif"]:
        off, ln, ts = info["exif"]
        tiff = data[ts:off + ln]
        try:
            ingest_exif(res, exif_from_bytes(tiff), tiff)
        except Exception as e:
            _add(res, "EXIF", [("Could not parse EXIF", f"{type(e).__name__}: {e}")])
    for off, ln in info["xmp"]:
        ingest_xmp(res, data[off:off + ln])


_MIN_TIFF = b"MM\x00*\x00\x00\x00\x08\x00\x00\x00\x00\x00\x00"       # empty big-endian TIFF (14 bytes)


def clean_heic(data, cats, keep_orientation=True):
    cats = set(cats)
    full = cats >= set(CATS)
    info = parse_heic(data)
    buf = bytearray(data)
    removed = []
    if info["exif"]:
        off, ln, ts = info["exif"]
        tiff = bytes(data[ts:off + ln])
        new_tiff = None
        if not full:
            try:
                new = rewrite_exif(tiff, cats)
                new_tiff = new[6:] if new else None
            except Exception:
                new_tiff = None
        if new_tiff is None or len(new_tiff) + 4 > ln:
            new_tiff = _MIN_TIFF
            removed.append("EXIF")
        else:
            removed.append("EXIF fields: " + ", ".join(sorted(cats)))
            _thumb_note(tiff, removed)
        block = struct.pack(">I", 0) + new_tiff
        buf[off:off + ln] = block + b"\x00" * (ln - len(block))
    for off, ln in info["xmp"]:
        present = _xmp_cats(parse_xmp(bytes(data[off:off + ln])))
        if full or "extras" in cats or (present & cats):
            buf[off:off + ln] = b" " * ln
            removed.append("XMP")
    return bytes(buf), removed


# ---------------------------------------------------------------- MP4 / MOV
_QT_NAMES = {b"xyz": "GPS location (©xyz)", b"mak": "Make", b"mod": "Model", b"swr": "Software", b"day": "Date",
             b"nam": "Title", b"cmt": "Comment", b"too": "Encoding tool", b"ART": "Artist", b"alb": "Album",
             b"gen": "Genre", b"wrt": "Writer", b"cpy": "Copyright", b"inf": "Information", b"req": "Requirements"}
_QT_KEY_CAT = {"com.apple.quicktime.make": "device", "com.apple.quicktime.model": "device",
               "com.apple.quicktime.software": "device", "com.apple.quicktime.creationdate": "dates",
               "com.apple.quicktime.location.iso6709": "gps", "com.apple.quicktime.location.name": "gps",
               "com.apple.quicktime.author": "author", "com.android.version": "device"}
_XMP_UUID = bytes.fromhex("be7acfcb97a942e89c71999491e3afac")
_EPOCH_1904 = datetime(1904, 1, 1, tzinfo=timezone.utc)


def _qt_time(secs):
    if not secs:
        return None
    try:
        return (_EPOCH_1904 + timedelta(seconds=secs)).strftime("%Y-%m-%d %H:%M:%S UTC")
    except (OverflowError, ValueError):
        return None


def _parse_iso6709(text):
    m = re.match(r"\s*([+-]\d+(?:\.\d+)?)([+-]\d+(?:\.\d+)?)([+-]\d+(?:\.\d+)?)?", text)
    if not m:
        return None
    try:
        lat, lon = float(m.group(1)), float(m.group(2))
        alt = float(m.group(3)) if m.group(3) else None
    except ValueError:
        return None
    if -90 <= lat <= 90 and -180 <= lon <= 180 and not (lat == 0 and lon == 0):
        return lat, lon, alt
    return None


def _walk_moov(buf):
    """Walks a moov box held in memory. Returns (info, blank_targets, time_fields)."""
    info = {"tracks": [], "entries": []}
    blanks, times = [], []

    def children(start, end):
        return iter_boxes(buf, start, end)

    def read_ilst(ilst_p, ilst_hl, ilst_e, keys=None):
        for it, ip, ihl, ie in children(ilst_p + ilst_hl, ilst_e):
            for dt, dp, dhl, de in children(ip + ihl, ie):
                if dt != b"data" or de - dp < dhl + 8:
                    continue
                val = buf[dp + dhl + 8:de]
                try:
                    text = val.decode("utf-8")
                except UnicodeDecodeError:
                    text = f"<{len(val)} bytes>"
                if keys is not None:
                    idx = struct.unpack(">I", it)[0]
                    key = keys.get(idx, f"key {idx}")
                else:
                    key = (_QT_NAMES.get(it[1:], it.decode("latin-1")) if it[:1] == b"\xa9" else it.decode("latin-1"))
                info["entries"].append((key, text))

    def read_meta(p, hl, e):
        keys = None
        r = p + hl + 4
        sub = list(children(r, e))
        for t, bp, bhl, be in sub:
            if t == b"keys":
                keys = {}
                cnt = struct.unpack(">I", buf[bp + bhl + 4:bp + bhl + 8])[0]
                q = bp + bhl + 8
                for i in range(1, cnt + 1):
                    sz = struct.unpack(">I", buf[q:q + 4])[0]
                    if sz < 8:
                        break
                    keys[i] = buf[q + 8:q + sz].decode("utf-8", "ignore")
                    q += sz
        for t, bp, bhl, be in sub:
            if t == b"ilst":
                read_ilst(bp, bhl, be, keys)

    def read_udta(p, hl, e):
        for t, bp, bhl, be in children(p + hl, e):
            if t[:1] == b"\xa9" and be - bp >= bhl + 4:
                text = buf[bp + bhl + 4:be].decode("utf-8", "ignore").strip("\x00 \x1c")
                if text:
                    info["entries"].append((_QT_NAMES.get(t[1:], t.decode("latin-1")), text))
            elif t == b"meta":
                read_meta(bp, bhl, be)

    def read_trak(p, hl, e):
        trk = {"w": 0, "h": 0, "handler": "", "codec": "", "fps": None, "lang": ""}
        timescale = 1
        for t, bp, bhl, be in children(p + hl, e):
            if t == b"tkhd":
                r = bp + bhl
                ver = buf[r]
                off = 4 + (16 if ver == 1 else 8)
                if ver == 1:
                    times.append((r + 4, 8)); times.append((r + 12, 8))
                else:
                    times.append((r + 4, 4)); times.append((r + 8, 4))
                tail = r + 4 + (8 + 8 + 4 + 4 + 8 if ver == 1 else 4 + 4 + 4 + 4 + 4) + 8 + 2 + 2 + 2 + 2 + 36
                w, h = struct.unpack(">II", buf[tail:tail + 8])
                trk["w"], trk["h"] = w / 65536, h / 65536
            elif t in (b"udta", b"meta"):
                blanks.append((bp, bhl, be))
                if t == b"udta":
                    read_udta(bp, bhl, be)
                else:
                    read_meta(bp, bhl, be)
            elif t == b"mdia":
                for mt, mp, mhl, me in children(bp + bhl, be):
                    if mt == b"mdhd":
                        r = mp + mhl
                        ver = buf[r]
                        if ver == 1:
                            times.append((r + 4, 8)); times.append((r + 12, 8))
                            timescale = struct.unpack(">I", buf[r + 20:r + 24])[0]
                        else:
                            times.append((r + 4, 4)); times.append((r + 8, 4))
                            timescale = struct.unpack(">I", buf[r + 12:r + 16])[0]
                    elif mt == b"hdlr":
                        trk["handler"] = buf[mp + mhl + 8:mp + mhl + 12].decode("latin-1", "ignore")
                    elif mt == b"minf":
                        for it, ip, ihl, ie in children(mp + mhl, me):
                            if it != b"stbl":
                                continue
                            for st, sp, shl, se in children(ip + ihl, ie):
                                if st == b"stsd":
                                    trk["codec"] = buf[sp + shl + 12:sp + shl + 16].decode("latin-1", "ignore")
                                elif st == b"stts":
                                    cnt = struct.unpack(">I", buf[sp + shl + 4:sp + shl + 8])[0]
                                    total_n = total_d = 0
                                    q = sp + shl + 8
                                    for _ in range(min(cnt, 5000)):
                                        c, d = struct.unpack(">II", buf[q:q + 8])
                                        total_n += c
                                        total_d += c * d
                                        q += 8
                                    if total_d and trk["handler"] == "vide":
                                        trk["fps"] = total_n * timescale / total_d
        info["tracks"].append(trk)

    for t, p, hl, e in children(0, len(buf)):
        if t != b"moov":
            continue
        for ct, cp, chl, ce in children(p + hl, e):
            if ct == b"mvhd":
                r = cp + chl
                ver = buf[r]
                if ver == 1:
                    times.append((r + 4, 8)); times.append((r + 12, 8))
                    created = struct.unpack(">Q", buf[r + 4:r + 12])[0]
                    ts, dur = struct.unpack(">IQ", buf[r + 20:r + 32])
                else:
                    times.append((r + 4, 4)); times.append((r + 8, 4))
                    created = struct.unpack(">I", buf[r + 4:r + 8])[0]
                    ts, dur = struct.unpack(">II", buf[r + 12:r + 20])
                info["created"] = _qt_time(created)
                info["duration"] = dur / ts if ts else None
            elif ct == b"trak":
                read_trak(cp, chl, ce)
            elif ct in (b"udta", b"meta"):
                blanks.append((cp, chl, ce))
                if ct == b"udta":
                    read_udta(cp, chl, ce)
                else:
                    read_meta(cp, chl, ce)
    return info, blanks, times


def _mp4_top(f, size):
    p = 0
    while p + 8 <= size:
        f.seek(p)
        hdr = f.read(16)
        if len(hdr) < 8:
            break
        sz = struct.unpack(">I", hdr[:4])[0]
        typ = hdr[4:8]
        hl = 8
        if sz == 1 and len(hdr) >= 16:
            sz = struct.unpack(">Q", hdr[8:16])[0]
            hl = 16
        elif sz == 0:
            sz = size - p
        if sz < hl or p + sz > size:
            break
        yield typ, p, hl, p + sz
        p += sz


def _read_mp4(res, path):
    size = os.path.getsize(path)
    moov_info = None
    with open(path, "rb") as f:
        for typ, p, hl, e in _mp4_top(f, size):
            if typ == b"ftyp":
                f.seek(p + hl)
                res["summary"]["brand"] = f.read(4).decode("latin-1", "ignore").strip()
            elif typ == b"moov" and e - p <= 128 << 20:
                f.seek(p)
                moov_info, _blanks, _times = _walk_moov(f.read(e - p))
            elif typ == b"uuid" and e - p < (8 << 20):
                f.seek(p + hl)
                body = f.read(e - p - hl)
                if body[:16] == _XMP_UUID:
                    ingest_xmp(res, body[16:])
    if not moov_info:
        _add(res, "Video", [("Info", "No 'moov' atom found (file may be damaged or not a video)")])
        return
    items = [("Container brand", res["summary"].get("brand", "")),
             ("Duration", f"{moov_info['duration']:.2f} s" if moov_info.get("duration") else ""),
             ("Created (container)", moov_info.get("created"))]
    _add(res, "Video", items)
    if moov_info.get("created"):
        _flag(res, "dates", "container creation time")
    for i, t in enumerate(moov_info["tracks"], 1):
        label = {"vide": "Video track", "soun": "Audio track"}.get(t["handler"], f"Track {i} ({t['handler']})")
        row = [("Codec", t["codec"])]
        if t["w"]:
            row.append(("Resolution", f"{int(t['w'])} × {int(t['h'])}"))
            res["summary"].update(width=int(t["w"]), height=int(t["h"]))
        if t["fps"]:
            row.append(("Frame rate", f"{t['fps']:.2f} fps"))
        _add(res, label, row)
    ents = moov_info["entries"]
    if ents:
        _add(res, "Embedded tags", [(k, v if len(v) <= 400 else v[:397] + "…") for k, v in ents])
        _flag(res, "extras", "container tags")
    for k, v in ents:
        kl = k.lower()
        cat = _QT_KEY_CAT.get(kl)
        if "gps location" in kl or "iso6709" in kl:
            loc = _parse_iso6709(v)
            if loc:
                lat, lon, alt = loc
                res["gps"] = {"lat": lat, "lon": lon, "alt": alt, "source": "video", **maps_urls(lat, lon)}
                _flag(res, "gps", f"{lat:.5f}, {lon:.5f}")
                _add(res, "GPS", [("Latitude", f"{lat:.6f}"), ("Longitude", f"{lon:.6f}")]
                     + ([("Altitude", f"{alt:.1f} m")] if alt is not None else []))
        elif cat == "device" or kl in ("make", "model", "software", "encoding tool"):
            _flag(res, "device", k)
        elif cat == "author" or kl in ("artist", "copyright", "writer"):
            _flag(res, "author", k)
        elif cat == "dates" or kl == "date":
            _flag(res, "dates", k)


def clean_mp4(src, dst):
    """Copies src to dst and blanks every metadata atom in place (no re-encoding)."""
    shutil.copyfile(src, dst)
    size = os.path.getsize(dst)
    removed = []
    with open(dst, "r+b") as f:
        for typ, p, hl, e in _mp4_top(f, size):
            if typ == b"moov" and e - p <= 128 << 20:
                f.seek(p)
                buf = f.read(e - p)
                _info, blanks, times = _walk_moov(buf)
                for off, width in times:
                    f.seek(p + off)
                    f.write(b"\x00" * width)
                for bp, bhl, be in blanks:
                    f.seek(p + bp + 4)
                    f.write(b"free")
                    f.seek(p + bp + bhl)
                    f.write(b"\x00" * (be - bp - bhl))
                    removed.append("udta/meta atom")
                if times:
                    removed.append("creation / modification times")
            elif typ == b"meta" or (typ == b"uuid" and e - p < (8 << 20)):
                is_xmp = False
                if typ == b"uuid":
                    f.seek(p + hl)
                    is_xmp = f.read(16) == _XMP_UUID
                if typ == b"meta" or is_xmp:
                    f.seek(p + 4)
                    f.write(b"free")
                    f.seek(p + hl)
                    f.write(b"\x00" * (e - p - hl))
                    removed.append("XMP" if is_xmp else "top-level meta atom")
    return removed


# ---------------------------------------------------------------- PDF
def _pdf_date(v):
    m = re.match(r"D:(\d{4})(\d{2})?(\d{2})?(\d{2})?(\d{2})?(\d{2})?", str(v))
    if not m:
        return str(v)
    parts = [x or ("01" if i in (1, 2) else "00") for i, x in enumerate(m.groups())]
    return f"{parts[0]}-{parts[1]}-{parts[2]} {parts[3]}:{parts[4]}:{parts[5]}"


def _read_pdf(res, path):
    from pypdf import PdfReader
    reader = PdfReader(path)
    if reader.is_encrypted:
        try:
            if not reader.decrypt(""):
                _add(res, "PDF", [("Encrypted", "password required - metadata not readable")])
                return
        except Exception:
            _add(res, "PDF", [("Encrypted", "could not be opened")])
            return
    _add(res, "PDF", [("Pages", str(len(reader.pages))), ("PDF version", str(getattr(reader, "pdf_header", "")))])
    res["summary"]["pages"] = len(reader.pages)
    md = reader.metadata
    if md:
        names = {"/Title": "Title", "/Author": "Author", "/Subject": "Subject", "/Keywords": "Keywords",
                 "/Creator": "Creator (software)", "/Producer": "Producer (software)",
                 "/CreationDate": "Created", "/ModDate": "Modified"}
        items = []
        for k, label in names.items():
            v = md.get(k)
            if v:
                items.append((label, _pdf_date(v) if "Date" in k else str(v)))
        for k, v in md.items():
            if k not in names and v:
                items.append((str(k).lstrip("/"), str(v)))
        _add(res, "Document info", items)
        if md.get("/Author"):
            _flag(res, "author", "Author")
        if md.get("/Creator") or md.get("/Producer"):
            _flag(res, "device", "Creator / Producer")
        if md.get("/CreationDate") or md.get("/ModDate"):
            _flag(res, "dates", "Created / Modified")
        if md.get("/Title") or md.get("/Subject") or md.get("/Keywords"):
            _flag(res, "extras", "Title / Subject / Keywords")
    root = reader.trailer["/Root"]
    meta_obj = root.get("/Metadata")
    if meta_obj is not None:
        try:
            ingest_xmp(res, meta_obj.get_object().get_data())
        except Exception:
            _flag(res, "extras", "XMP")
    if root.get("/PieceInfo") is not None:
        _add(res, "Hidden data", [("PieceInfo", "application-private data (e.g. Illustrator / Photoshop)")])
        _flag(res, "extras", "PieceInfo")


def _pdf_secret_values(reader):
    """Metadata strings we expect to disappear (used to verify the output file)."""
    vals = set()
    try:
        for _k, v in (reader.metadata or {}).items():
            v = str(v)
            if len(v) >= 4 and not v.startswith("D:"):
                vals.add(v)
    except Exception:
        pass
    try:
        meta = reader.trailer["/Root"].get("/Metadata")
        if meta is not None:
            for _k, v in parse_xmp(meta.get_object().get_data()):
                if len(v) >= 4:
                    vals.add(v)
    except Exception:
        pass
    return vals


def _pdf_leaks(path, values):
    with open(path, "rb") as f:
        raw = f.read()
    leaks = []
    for v in values:
        variants = {v.encode("utf-8", "ignore"), v.encode("latin-1", "ignore"), v.encode("utf-16-be", "ignore")}
        if any(x and x in raw for x in variants):
            leaks.append(v)
    return leaks


def _pdf_write(reader, dst, rebuild=False):
    from pypdf import PdfWriter
    removed = []
    if rebuild:
        writer = PdfWriter()
        for page in reader.pages:
            writer.add_page(page)
    else:
        try:
            writer = PdfWriter(clone_from=reader)
        except TypeError:
            writer = PdfWriter()
            for page in reader.pages:
                writer.add_page(page)
    root = writer._root_object
    for key in ("/Metadata", "/PieceInfo"):
        if key in root:
            del root[key]
            removed.append(key.lstrip("/"))
    for page in writer.pages:
        for key in ("/Metadata", "/PieceInfo", "/LastModified"):
            if key in page:
                del page[key]
    try:
        info = writer._info
        if info is not None:
            for k in list(info.keys()):
                del info[k]
            removed.append("Document info")
    except Exception:
        pass
    writer.add_metadata({})
    # pypdf writes every object it knows, even ones nothing points to any more -> drop the orphans
    for kwargs in ({"remove_duplicates": False, "remove_unreferenced": True},
                   {"remove_identicals": False, "remove_orphans": True}):
        try:
            writer.compress_identical_objects(**kwargs)
            break
        except (TypeError, AttributeError):
            continue
    with open(dst, "wb") as f:
        writer.write(f)
    return removed


def clean_pdf(src, dst):
    from pypdf import PdfReader
    reader = PdfReader(src)
    if reader.is_encrypted and not reader.decrypt(""):
        raise ValueError("PDF is password-protected")
    values = _pdf_secret_values(reader)
    removed = _pdf_write(reader, dst)
    leaks = _pdf_leaks(dst, values)
    if leaks:                                    # fall back to a clean rebuild from the pages only
        removed = _pdf_write(reader, dst, rebuild=True) + ["(rebuilt from pages: bookmarks / form data dropped)"]
        leaks = _pdf_leaks(dst, values)
    if leaks:
        raise ValueError("metadata text is still present in the file: " + ", ".join(sorted(leaks)[:3]))
    return removed


# ---------------------------------------------------------------- Pillow-based formats
def _read_pillow(res, path, kind):
    with Image.open(path) as im:
        w, h = im.width, im.height
        if kind == "tiff" and hasattr(im, "tag_v2"):          # Pillow swaps sizes for rotated TIFFs; show stored size
            w, h = im.tag_v2.get(256, w), im.tag_v2.get(257, h)
        res["summary"].update(width=w, height=h)
        items = [("Mode", im.mode)]
        dpi = im.info.get("dpi")
        if dpi:
            items.append(("Resolution", f"{float(dpi[0]):.0f} × {float(dpi[1]):.0f} DPI"))
        if kind == "gif":
            items += [("Frames", str(getattr(im, "n_frames", 1))), ("Loop", str(im.info.get("loop", "")))]
            c = im.info.get("comment")
            if c:
                txt = c.decode("utf-8", "ignore") if isinstance(c, bytes) else str(c)
                _add(res, "GIF comment", [("Comment", txt)])
                _flag(res, "extras", "comment")
        _add(res, "Image", items)
        if kind == "tiff":
            ex = im.getexif()
            if ex:
                ingest_exif(res, ex)
            for tag in (0x02BC, 0x83BB, 0x8649):
                if tag in ex:
                    _flag(res, "extras", _tag_name(tag))
            xmp = im.tag_v2.get(0x02BC) if hasattr(im, "tag_v2") else None
            if xmp:
                ingest_xmp(res, xmp if isinstance(xmp, bytes) else str(xmp).encode("utf-8"))


def clean_tiff(src, dst, keep_orientation=True):
    with Image.open(src) as im:
        if getattr(im, "n_frames", 1) > 1:
            raise ValueError("multi-page TIFF is not supported for cleaning")
        im.load()
        pic = ImageOps.exif_transpose(im) if keep_orientation else im.copy()
        kwargs = {}
        if im.info.get("icc_profile"):
            kwargs["icc_profile"] = im.info["icc_profile"]
        if im.info.get("dpi"):
            kwargs["dpi"] = im.info["dpi"]
        pic.save(dst, format="TIFF", compression="tiff_lzw", **kwargs)
    return ["all TIFF tags (re-saved losslessly)"]


# ---------------------------------------------------------------- public API
def scan_file(path, compute_hash=True):
    res = _new_result(path)
    try:
        st = os.stat(path)
        res["size"] = st.st_size
        res["modified"] = datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S")
    except OSError as e:
        res["error"] = str(e)
        return res
    kind = sniff(path)
    if not kind:
        res["error"] = "Unsupported or unrecognised file type"
        return res
    res["kind"] = kind
    res["format"] = {"jpeg": "JPEG", "png": "PNG", "webp": "WebP", "tiff": "TIFF", "gif": "GIF", "bmp": "BMP",
                     "heic": "HEIC / HEIF", "mp4": "MP4 / MOV", "pdf": "PDF"}[kind]
    try:
        if kind in ("jpeg", "png", "webp", "heic") and res["size"] > MAX_READ:
            raise ValueError("file is too large to analyse")
        if kind == "jpeg":
            with open(path, "rb") as f:
                _read_jpeg(res, f.read())
        elif kind == "png":
            with open(path, "rb") as f:
                _read_png(res, f.read())
        elif kind == "webp":
            with open(path, "rb") as f:
                _read_webp(res, f.read())
        elif kind == "heic":
            with open(path, "rb") as f:
                _read_heic(res, f.read())
        elif kind in ("tiff", "gif", "bmp"):
            _read_pillow(res, path, kind)
        elif kind == "mp4":
            _read_mp4(res, path)
        elif kind == "pdf":
            _read_pdf(res, path)
        if compute_hash:
            res["sha256"] = sha256_of(path)
    except Exception as e:
        res["error"] = f"{type(e).__name__}: {e}"

    # file section first
    file_items = [("Name", res["name"]), ("Folder", os.path.dirname(path)), ("Type", res["format"]),
                  ("Size", f"{human_size(res['size'])}  ({res['size']:,} bytes)"), ("Modified", res["modified"]),
                  ("SHA-256", res["sha256"])]
    res["sections"].insert(0, {"title": "File", "items": [(k, v) for k, v in file_items if v]})
    # summary
    s = res["summary"]
    flat = {k: v for sec in res["sections"] for k, v in sec["items"]}
    make, model = flat.get("Make", ""), flat.get("Model", "")
    s["camera"] = (model if model.startswith(make) else f"{make} {model}").strip()
    s["taken"] = flat.get("DateTimeOriginal") or flat.get("DateTime") or ""
    s["software"] = flat.get("Software") or ""
    s["author"] = flat.get("Artist") or flat.get("Author") or ""
    return res


def _unique_path(path):
    if not os.path.exists(path):
        return path
    base, ext = os.path.splitext(path)
    i = 2
    while os.path.exists(f"{base}-{i}{ext}"):
        i += 1
    return f"{base}-{i}{ext}"


def clean_file(src, out_dir=None, cats=CATS, keep_orientation=True, suffix="_clean"):
    """Writes a cleaned COPY of `src`. The original is never touched.
    Returns {"ok","src","dst","removed","message","leftover","before","after","mode"}."""
    cats = set(cats) & set(CATS)
    result = {"ok": False, "src": src, "dst": None, "removed": [], "message": "", "leftover": [],
              "before": os.path.getsize(src) if os.path.exists(src) else 0, "after": 0, "mode": ""}
    kind = sniff(src)
    if not kind:
        result["message"] = "Unsupported or unrecognised file type"
        return result
    if kind in ("gif", "bmp"):
        result["message"] = f"{kind.upper()} files hold no sensitive metadata that this tool can remove"
        return result
    if not cats:
        result["message"] = "No categories selected"
        return result
    folder = out_dir or os.path.dirname(src)
    os.makedirs(folder, exist_ok=True)
    base, ext = os.path.splitext(os.path.basename(src))
    dst = _unique_path(os.path.join(folder, f"{base}{suffix}{ext}"))
    try:
        if kind in ("jpeg", "png", "webp", "heic"):
            with open(src, "rb") as f:
                data = f.read()
            fn = {"jpeg": clean_jpeg, "png": clean_png, "webp": clean_webp, "heic": clean_heic}[kind]
            new, removed = fn(data, cats, keep_orientation)
            with open(dst, "wb") as f:
                f.write(new)
            result["mode"] = "lossless (file structure edited, pixels untouched)"
        elif kind == "mp4":
            removed = clean_mp4(src, dst)
            result["mode"] = "lossless (atoms blanked, video untouched); ALL metadata removed"
        elif kind == "pdf":
            removed = clean_pdf(src, dst)
            result["mode"] = "PDF re-written; ALL metadata removed"
        elif kind == "tiff":
            removed = clean_tiff(src, dst, keep_orientation)
            result["mode"] = "TIFF re-saved losslessly; ALL metadata removed"
        else:
            result["message"] = "Unsupported"
            return result
    except Exception as e:
        if os.path.exists(dst):
            try:
                os.remove(dst)
            except OSError:
                pass
        result["message"] = f"{type(e).__name__}: {e}"
        return result
    result["dst"] = dst
    result["removed"] = sorted(set(removed))
    result["after"] = os.path.getsize(dst)
    # verify by scanning the new file
    check = scan_file(dst, compute_hash=False)
    full_strip = kind in ("mp4", "pdf", "tiff")
    must = set(CATS) if full_strip else cats
    result["leftover"] = sorted(k for k in check["flags"] if FLAG_INFO[k][2] in must)
    result["ok"] = True
    result["message"] = "Cleaned" if not result["leftover"] else "Cleaned, but some data of the selected types remains"
    return result
