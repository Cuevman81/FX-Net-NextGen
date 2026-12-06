from http.server import BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs
import urllib.request
import io
import json
import re
import zipfile
import xml.etree.ElementTree as ET
import traceback

# SPC Fire Weather Outlook is published as a "latest" KMZ per day. Days 1-2 are
# the full categorical product (Elevated/Critical/Extreme + dry thunderstorm);
# Days 3-8 are the extended outlook (Critical Risk only) under /exper/.
FIREWX_KMZ = {
    '1': 'https://www.spc.noaa.gov/products/fire_wx/day1firewx.kmz',
    '2': 'https://www.spc.noaa.gov/products/fire_wx/day2firewx.kmz',
    '3': 'https://www.spc.noaa.gov/products/exper/fire_wx/day3firewx.kmz',
    '4': 'https://www.spc.noaa.gov/products/exper/fire_wx/day4firewx.kmz',
    '5': 'https://www.spc.noaa.gov/products/exper/fire_wx/day5firewx.kmz',
    '6': 'https://www.spc.noaa.gov/products/exper/fire_wx/day6firewx.kmz',
    '7': 'https://www.spc.noaa.gov/products/exper/fire_wx/day7firewx.kmz',
    '8': 'https://www.spc.noaa.gov/products/exper/fire_wx/day8firewx.kmz',
}

# The KMZ placemarks carry no inline style, so colors are assigned by name.
# Fill/stroke values sampled from SPC's own day1otlk_fire.png overlay:
#   Elevated  fill #FFBF80 / line #E08000
#   Critical  fill #FF8080 / line #FF0000
#   Extreme   fill #FF80FF / line #D000D0   (a.k.a. "Extremely Critical")
# Dry-thunderstorm areas are a separate overlay SPC draws as hatched outlines
# (no fill): Isolated = brown, Scattered = red. We mark them kind='dryt' so the
# frontend renders them as dashed boundaries over the categorical fills.
# Order matters: more specific names are matched first.
FIREWX_CATS = [
    ('scattered dry', {'label': 'Sct Dry Tstm', 'fill': None,      'stroke': '#FF0000', 'kind': 'dryt', 'rank': 5}),
    ('isolated dry',  {'label': 'Iso Dry Tstm', 'fill': None,      'stroke': '#8B4726', 'kind': 'dryt', 'rank': 4}),
    ('extreme',       {'label': 'Extreme',      'fill': '#FF80FF', 'stroke': '#D000D0', 'kind': 'cat',  'rank': 3}),
    ('critical',      {'label': 'Critical',     'fill': '#FF8080', 'stroke': '#FF0000', 'kind': 'cat',  'rank': 2}),
    ('elevated',      {'label': 'Elevated',     'fill': '#FFBF80', 'stroke': '#E08000', 'kind': 'cat',  'rank': 1}),
]


def _local(tag):
    return tag.split('}')[-1]


def _classify(name):
    n = (name or '').lower()
    for needle, meta in FIREWX_CATS:
        if needle in n:
            return meta
    return None


def _valid_from_kmlname(kml_name):
    # Days 1-2: "260626_1700_day1firewx.kml" (YYMMDD_HHMM UTC).
    m = re.search(r'(\d{6})_(\d{4})', kml_name or '')
    if m:
        d, t = m.group(1), m.group(2)
        return f'20{d[0:2]}-{d[2:4]}-{d[4:6]}T{t[0:2]}:{t[2:4]}:00Z'
    # Days 3-8: "260625_day3firewx.kml" (date only).
    m = re.search(r'(\d{6})', kml_name or '')
    if m:
        d = m.group(1)
        return f'20{d[0:2]}-{d[2:4]}-{d[4:6]}T00:00:00Z'
    return None


def kmz_to_geojson(day):
    url = FIREWX_KMZ.get(str(day))
    if not url:
        raise ValueError('invalid day (1-2 only)')
    req = urllib.request.Request(url, headers={'User-Agent': 'FXNet-Proxy/1.0'})
    with urllib.request.urlopen(req, timeout=20) as r:
        raw = r.read()

    zf = zipfile.ZipFile(io.BytesIO(raw))
    kml_name = next((n for n in zf.namelist() if n.lower().endswith('.kml')), 'doc.kml')
    kml_bytes = zf.read(kml_name)

    # Defense-in-depth against XXE / billion-laughs: SPC KML carries no DTD, so
    # reject any document that declares one rather than parsing it.
    head = kml_bytes[:4096].lower()
    if b'<!doctype' in head or b'<!entity' in head:
        raise ValueError('KML contains a DTD/entity declaration; refusing to parse')
    root = ET.fromstring(kml_bytes)

    valid = _valid_from_kmlname(kml_name)
    # The KML's ExtendedData carries the issue time (ISSUE_ISO) on each area.
    m = re.search(rb'<SimpleData name="ISSUE_ISO">([^<]+)</SimpleData>', kml_bytes)
    issued = m.group(1).decode().strip() if m else None
    features = []
    for pm in root.iter():
        if _local(pm.tag) != 'Placemark':
            continue
        name = None
        for ch in pm:
            if _local(ch.tag) == 'name':
                name = (ch.text or '').strip()
        meta = _classify(name)
        if not meta:
            continue

        # One Feature per <Polygon> (handles MultiGeometry); exterior ring first,
        # then any holes (KML lists outerBoundaryIs before innerBoundaryIs).
        for poly in pm.iter():
            if _local(poly.tag) != 'Polygon':
                continue
            rings = []
            for boundary in poly:
                if _local(boundary.tag) in ('outerBoundaryIs', 'innerBoundaryIs'):
                    for node in boundary.iter():
                        if _local(node.tag) == 'coordinates' and node.text:
                            coords = []
                            for tok in node.text.split():
                                parts = tok.split(',')
                                if len(parts) >= 2:
                                    coords.append([float(parts[0]), float(parts[1])])
                            if len(coords) >= 4:
                                rings.append(coords)
            if rings:
                features.append({
                    'type': 'Feature',
                    'properties': {
                        'category': name,
                        'label': meta['label'],
                        'fill': meta['fill'],
                        'stroke': meta['stroke'],
                        'kind': meta['kind'],
                        'rank': meta['rank'],
                    },
                    'geometry': {'type': 'Polygon', 'coordinates': rings},
                })

    return {'type': 'FeatureCollection', 'valid': valid, 'issued': issued, 'features': features}


class handler(BaseHTTPRequestHandler):
    def do_HEAD(self):
        # Uptime monitors probe with HEAD by default. Answer with headers only —
        # no upstream fetch — so a monitor sees 200 instead of the 501 that
        # BaseHTTPRequestHandler returns for an unimplemented method.
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()

    def do_GET(self):
        try:
            qs = parse_qs(urlparse(self.path).query)
            day = (qs.get('day', ['1'])[0])
            if day not in FIREWX_KMZ:
                day = '1'
            geojson = kmz_to_geojson(day)
            body = json.dumps(geojson).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Access-Control-Allow-Origin', '*')
            # Browser revalidates after 2 min; Vercel CDN shields SPC for 10 min.
            self.send_header('Cache-Control', 'public, max-age=120, s-maxage=600')
            self.end_headers()
            self.wfile.write(body)
        except ValueError as e:
            # Deliberate validation / not-yet-published messages: safe to return.
            self.send_response(400)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            self.wfile.write(json.dumps({'error': str(e)}).encode())
        except Exception:
            # Upstream/network failures can carry internal URLs and paths —
            # log server-side, tell the client only that the fetch failed.
            traceback.print_exc()
            self.send_response(502)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            self.wfile.write(json.dumps({'error': 'upstream fetch failed'}).encode())
