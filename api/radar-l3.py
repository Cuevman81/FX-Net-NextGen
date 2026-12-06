"""
NEXRAD Level III radar from NOAA Open Data Dissemination (NODD), decoded and
rendered to a transparent, georeferenced PNG for overlay on the MapLibre map.

Dependency-free decode (stdlib only) — MetPy's full stack (scipy/pandas/xarray/
matplotlib, ~300 MB) does not fit Vercel's serverless limit. The decoder here is
validated byte-for-byte against MetPy. Render uses numpy + Pillow only.

GET /api/radar-l3?station=KDGX&product=N0B
  -> { success, image: "data:image/png;base64,...",
       coordinates: [[lon,lat] x4 tl,tr,br,bl], meta: {...} }
"""
from http.server import BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs
from datetime import datetime, timezone, timedelta
import urllib.request
import xml.etree.ElementTree as ET
import re
import struct
import bz2
import io
import json
import base64
import math

import numpy as np
from PIL import Image
import traceback
import functools
import threading
import time

# One clock for a whole request. Vercel stops this function at maxDuration
# (30 s), but each urlopen timeout only bounds a single call, and one request
# can chain several (Level II: two listings, then up to four range reads). So
# every call draws on a shared network budget and gives up cleanly, with a
# readable message, before the platform kills it and the browser gets
# Vercel's own error page. 24 s leaves room to regrid and encode the PNG.
_NET_BUDGET_S = 24
_budget = threading.local()


class SourceTooSlow(ValueError):
    """The network budget ran out. A ValueError, so the handler returns the
    message as a clean 400 instead of a generic 502."""


def _budgeted(fn):
    """Start the budget at a public entry point. Nested entry points
    (build_radar -> build_l2) share the outer budget instead of resetting it."""
    @functools.wraps(fn)
    def wrapper(*a, **k):
        outer = getattr(_budget, 'deadline', None) is None
        if outer:
            _budget.deadline = time.monotonic() + _NET_BUDGET_S
        try:
            return fn(*a, **k)
        finally:
            if outer:
                _budget.deadline = None
    return wrapper


def _urlopen(req, cap):
    """urlopen whose timeout never runs past the request's remaining budget."""
    deadline = getattr(_budget, 'deadline', None)
    timeout = cap
    if deadline is not None:
        left = deadline - time.monotonic()
        if left <= 1:
            raise SourceTooSlow('radar source is responding slowly - try again shortly')
        timeout = min(cap, left)
    return urllib.request.urlopen(req, timeout=timeout)

L3_BUCKET = 'https://unidata-nexrad-level3.s3.amazonaws.com'
_STATION_RE = re.compile(r'^[A-Z0-9]{3,4}$')   # guard against URL injection
_PRODUCT_RE = re.compile(r'^[A-Z0-9]{3,10}$')  # N0B/NST… plus the STORMTRACK/VAD/MESO aliases

# Per-product calibration. value = scale*code + offset for code>=2 (codes 0,1 are
# below-threshold / range-folded -> transparent). gate_km = range-bin spacing.
# Derived from and validated against MetPy (max abs diff <= 1e-4).
CAL = {
    'N0B': dict(scale=0.5,      offset=-33.0,   gate_km=0.25, name='Base Reflectivity',           units='dBZ'),
    'N0G': dict(scale=0.5,      offset=-64.5,   gate_km=0.25, name='Base Velocity',               units='kt'),
    'N0C': dict(scale=0.003333, offset=0.20167, gate_km=0.25, name='Correlation Coefficient',     units=''),
    'N0X': dict(scale=0.0625,   offset=-8.0,    gate_km=0.25, name='Differential Reflectivity',   units='dB'),
    'N0K': dict(scale=0.05,     offset=-2.15,   gate_km=0.25, name='Specific Differential Phase', units='deg/km'),
}

# ── Color tables: list of (value_threshold, (r,g,b)). Bucketed (NWS-style). ──
REF_STOPS = [(5,(4,233,231)),(10,(1,159,244)),(15,(3,0,244)),(20,(2,253,2)),
             (25,(1,197,1)),(30,(0,142,0)),(35,(253,248,2)),(40,(229,188,0)),
             (45,(253,149,0)),(50,(253,0,0)),(55,(212,0,0)),(60,(188,0,0)),
             (65,(248,0,253)),(70,(152,84,198)),(75,(255,255,255))]
VEL_STOPS = [(-64,(0,224,224)),(-50,(0,160,140)),(-36,(0,200,0)),(-26,(0,255,0)),
             (-16,(0,128,0)),(-6,(0,72,0)),(-1,(40,40,40)),(1,(60,30,30)),
             (6,(72,0,0)),(16,(128,0,0)),(26,(255,0,0)),(36,(255,128,0)),
             (50,(255,200,0)),(64,(255,255,0))]
CC_STOPS  = [(0.20,(50,50,90)),(0.60,(70,70,160)),(0.80,(0,150,180)),(0.90,(0,200,0)),
             (0.93,(180,200,0)),(0.95,(230,200,0)),(0.97,(230,130,0)),
             (0.99,(220,40,0)),(1.02,(220,0,160)),(1.05,(255,0,255))]
ZDR_STOPS = [(-8,(60,60,120)),(-2,(40,90,200)),(-0.5,(120,180,230)),(0.5,(220,220,220)),
             (1.5,(255,220,90)),(3,(255,150,0)),(5,(230,30,30)),(8,(255,0,255))]
KDP_STOPS = [(-2,(60,60,120)),(-0.5,(120,160,220)),(0.25,(220,220,220)),(1,(120,220,120)),
             (2,(255,230,80)),(4,(255,140,0)),(7,(220,0,0))]
STOPS = {'N0B':REF_STOPS,'N0G':VEL_STOPS,'N0C':CC_STOPS,'N0X':ZDR_STOPS,'N0K':KDP_STOPS}

# ── 16-level (legacy graphic) products: code-indexed, NOT linearly calibrated ──
# Storm Relative Mean Radial Velocity (NEXRAD product 56, N0S) ships as a 16-data-
# level run-length packet (0xAF1F), not the 256-level digital radial array the
# products above use. Each bin carries a data code 0-15 that indexes a FIXED
# velocity ladder defined in the product's own threshold table (verified against a
# live N0S file): code 0 = ND, 1-7 = outbound +64..+1 kt, 8 = 0, 9-14 = inbound
# -10..-64 kt, 15 = RF (range folded). AWIPS uses the base-velocity color indices
# for SRM, so this palette mirrors VEL_STOPS: green inbound, gray near zero,
# red/yellow outbound, magenta for range-folded. Index 0 renders transparent.
V16 = {
    'N0S': dict(name='Storm Rel Velocity', units='kt'),
}
SRM_PALETTE = [
    (0, 0, 0),      # 0  ND            (transparent)
    (255, 255, 0),  # 1  +64 kt outbound (strongest)
    (255, 200, 0),  # 2  +50
    (255, 128, 0),  # 3  +36
    (255, 0, 0),    # 4  +26
    (208, 0, 0),    # 5  +20
    (160, 0, 0),    # 6  +10
    (96, 16, 16),   # 7  +1            (weak outbound)
    (80, 80, 80),   # 8  0             (zero)
    (0, 72, 0),     # 9  -10           (weak inbound)
    (0, 120, 0),    # 10 -20
    (0, 180, 0),    # 11 -26
    (0, 230, 0),    # 12 -36
    (0, 200, 160),  # 13 -50
    (0, 224, 224),  # 14 -64 kt inbound (strongest)
    (170, 90, 210), # 15 RF            (range folded)
]

# ── All-tilts: elevation variants share their base moment's calibration/palette ──
# L3 mnemonics are [N][tilt][moment]. For the super-res digital moments the tilt
# characters run 0→A→1→B (≈0.5/0.9/1.3/1.8°, per the live NODD bucket); the
# legacy digit-only names continue upward (N2C=2.4°, N3C=3.4°). Velocity's
# higher cuts arrive as the conventional 256-level product 99 (N2U/N3U) — same
# 0.5 kt / −64.5 encoding as N0G. Availability depends on the active VCP.
for _base, _variants in {'N0B': ('NAB', 'N1B', 'NBB', 'N2B', 'N3B'),
                         'N0G': ('NAG', 'N1G', 'NBG', 'N2G', 'N3G', 'N1U', 'N2U', 'N3U'),
                         'N0C': ('NAC', 'N1C', 'NBC', 'N2C', 'N3C'),
                         'N0X': ('NAX', 'N1X', 'NBX', 'N2X', 'N3X'),
                         'N0K': ('NAK', 'N1K', 'NBK', 'N2K', 'N3K')}.items():
    for _v in _variants:
        CAL[_v] = CAL[_base]
        STOPS[_v] = STOPS[_base]
for _v in ('NAS', 'N1S', 'NBS', 'N2S', 'N3S'):
    V16[_v] = V16['N0S']

# ── Derived Level III products whose data levels are NOT scale*code+offset ──
# Encodings read from each product's own threshold halfwords (31-46) and checked
# on live KGWX files 2026-12-06:
#  - Hydrometeor class (165 N0H / 177 HHC): categorical codes in steps of 10.
#  - Digital VIL (134 DVL): linear below a log-start code, then exponential;
#    scales are NEXRAD 16-bit floats. The two segments meet at the log-start
#    code (0.198 vs 0.193 kg/m2) and code 254 is ~80 kg/m2, which confirms it.
#  - Enhanced echo tops (135 EET): (code & mask - offset) / scale in kft; the
#    high bit flags a top limited by the highest elevation scanned.
#  - 1-h / storm-total precip (170 DAA / 172 DTA): (code - offset) / scale in
#    0.01 in, scale and offset as IEEE float32 halfword pairs.
# gate_km: DVL and EET use 1 km bins, the others 0.25 km (bins x gate = 230-460 km).
SPECIAL = {
    'N0H': dict(kind='cat', gate_km=0.25, name='Hydrometeor Classification', units=''),
    'HHC': dict(kind='cat', gate_km=0.25, name='Hybrid Hydrometeor Classification', units=''),
    'DVL': dict(kind='dvl', gate_km=1.0,  name='Digital VIL',               units='kg/m2'),
    'EET': dict(kind='eet', gate_km=1.0,  name='Enhanced Echo Tops',        units='kft'),
    'DAA': dict(kind='acc', gate_km=0.25, name='One-Hour Precipitation',    units='in'),
    'DTA': dict(kind='acc', gate_km=0.25, name='Storm Total Precipitation', units='in'),
}
for _v in ('NAH', 'N1H', 'NBH', 'N2H', 'N3H'):
    SPECIAL[_v] = SPECIAL['N0H']
# Hydrometeor classes. Thresholds are the codes themselves, so a class gets its
# own color; the labels go to the legend.
HC_CLASSES = [(10, 'Biological', (155, 155, 155)), (20, 'Ground clutter', (95, 95, 95)),
              (30, 'Ice crystals', (230, 170, 255)), (40, 'Dry snow', (120, 170, 255)),
              (50, 'Wet snow', (40, 90, 230)), (60, 'Light-mod rain', (110, 230, 110)),
              (70, 'Heavy rain', (0, 150, 0)), (80, 'Big drops', (255, 235, 0)),
              (90, 'Graupel', (240, 170, 90)), (100, 'Hail + rain', (255, 40, 40)),
              (110, 'Large hail', (180, 0, 0)), (120, 'Giant hail', (255, 0, 255)),
              (140, 'Unknown', (60, 30, 90)), (150, 'Range folded', (120, 0, 150))]
STOPS['HC'] = [(c, rgb) for c, _, rgb in HC_CLASSES]
STOPS['DVL'] = [(1, (100, 100, 100)), (5, (60, 130, 220)), (10, (0, 200, 220)), (15, (0, 200, 0)),
                (20, (0, 140, 0)), (25, (255, 235, 0)), (30, (240, 170, 0)), (40, (255, 90, 0)),
                (50, (220, 0, 0)), (60, (160, 0, 0)), (70, (255, 0, 255)), (80, (255, 255, 255))]
STOPS['EET'] = [(5, (100, 100, 100)), (10, (60, 130, 220)), (15, (0, 200, 220)), (20, (0, 200, 0)),
                (25, (0, 140, 0)), (30, (255, 235, 0)), (35, (240, 170, 0)), (40, (255, 90, 0)),
                (45, (220, 0, 0)), (50, (160, 0, 0)), (55, (255, 0, 255)), (60, (180, 120, 255)),
                (65, (255, 255, 255))]
STOPS['ACC'] = [(0.01, (180, 230, 255)), (0.1, (100, 190, 255)), (0.25, (30, 120, 255)),
                (0.5, (0, 200, 0)), (0.75, (0, 140, 0)), (1.0, (255, 235, 0)), (1.5, (240, 170, 0)),
                (2.0, (255, 90, 0)), (2.5, (220, 0, 0)), (3.0, (160, 0, 0)), (4.0, (255, 0, 255)),
                (6.0, (255, 255, 255))]


def nexrad_f16(v):
    """NEXRAD 16-bit float (sign, 5-bit exponent, 10-bit fraction)."""
    s, e, f = (v >> 15) & 1, (v >> 10) & 0x1F, v & 0x3FF
    x = 2.0 ** (e - 16) * (1 + f / 1024.0) if e else 2.0 ** -15 * (f / 1024.0)
    return -x if s else x


def special_values(kind, codes, th):
    """Physical values for a SPECIAL product from its codes and thresholds."""
    c = codes.astype(np.float32)
    if kind == 'cat':
        return np.where(codes > 0, c, np.nan)
    if kind == 'dvl':
        lin_s, lin_o, log_start = nexrad_f16(th[0]), nexrad_f16(th[1]), th[2]
        log_s, log_o = nexrad_f16(th[3]), nexrad_f16(th[4])
        v = np.where(c < log_start, (c - lin_o) / lin_s, np.exp((c - log_o) / log_s))
        return np.where(codes >= 2, v, np.nan)
    if kind == 'eet':
        mask, scale, off = th[0] or 0x7F, th[1] or 1, th[2]
        v = ((codes & mask).astype(np.float32) - off) / scale
        return np.where((codes & mask) >= 2, v, np.nan)
    if kind == 'acc':
        f32 = lambda a, b: struct.unpack('>f', struct.pack('>HH', a, b))[0]
        scale, off = f32(th[0], th[1]), f32(th[2], th[3])
        if not scale:
            raise ValueError('precipitation scale missing')
        return np.where(codes > 0, (c - off) / scale * 0.01, np.nan)
    raise ValueError(f'unknown kind {kind}')


def product_stops(product):
    sp = SPECIAL.get(product)
    if sp:
        return STOPS['HC'] if sp['kind'] == 'cat' else STOPS['DVL'] if sp['kind'] == 'dvl' else STOPS['EET'] if sp['kind'] == 'eet' else STOPS['ACC']
    return STOPS[product]


def legend_for(product):
    """[[label, '#rrggbb'], ...] for the client's color key."""
    hexc = lambda rgb: '#%02x%02x%02x' % rgb
    if product in V16:
        ladder = ['+64', '+50', '+36', '+26', '+20', '+10', '+1', '0', '-10', '-20', '-26', '-36', '-50', '-64', 'RF']
        return [[lab, hexc(rgb)] for lab, rgb in zip(ladder, SRM_PALETTE[1:])]
    sp = SPECIAL.get(product)
    if sp and sp['kind'] == 'cat':
        return [[name, hexc(rgb)] for _, name, rgb in HC_CLASSES]
    stops = product_stops(product) if (sp or product in STOPS) else None
    if stops is None:
        return []
    return [[('%g' % v), hexc(rgb)] for v, rgb in stops]


def _s3_keys(bucket, prefix, start_after=None, pages=4):
    """Keys under `prefix` (ListObjectsV2), following continuation tokens. A
    plain v1 listing stops at 1000 keys, which a SAILS-heavy day can pass for
    one product, and would then keep serving an afternoon scan until 00Z."""
    from urllib.parse import quote
    keys, token = [], None
    for _ in range(pages):
        url = f"{bucket}/?list-type=2&prefix={quote(prefix)}"
        if token:
            url += f"&continuation-token={quote(token)}"
        elif start_after:
            url += f"&start-after={quote(start_after)}"
        req = urllib.request.Request(url, headers={'User-Agent': 'FXNet-Proxy/1.0'})
        xml = _urlopen(req, 15).read()
        root = ET.fromstring(xml)
        ns = {'s3': 'http://s3.amazonaws.com/doc/2006-03-01/'}
        keys += [c.find('s3:Key', ns).text for c in root.findall('s3:Contents', ns)]
        t = root.find('s3:NextContinuationToken', ns)
        if t is None or not t.text:
            break
        token = t.text
    return keys


def fetch_latest_key(station, product, offset=0):
    """Newest key for a station/product, or the offset-th scan back (0 = latest).
    Lists only the last 3 hours when that is the same UTC day (a few KB instead
    of a whole day), then the whole day, then yesterday."""
    st3 = station[1:].upper() if (len(station) == 4 and station[0].upper() == 'K') else station.upper()
    now = datetime.now(timezone.utc)
    early = now - timedelta(hours=3)
    today = f"{st3}_{product}_{now:%Y_%m_%d}_"
    all_keys = []
    try:
        if early.date() == now.date():
            all_keys = sorted(_s3_keys(L3_BUCKET, today, f"{st3}_{product}_{early:%Y_%m_%d_%H_%M_%S}"))
        if len(all_keys) <= offset:
            all_keys = sorted(_s3_keys(L3_BUCKET, today))
    except SourceTooSlow:
        raise
    # today's listing failing is reported, not quietly replaced by yesterday's scan
    if len(all_keys) <= offset:
        try:
            y = now - timedelta(days=1)
            all_keys = sorted(_s3_keys(L3_BUCKET, f"{st3}_{product}_{y:%Y_%m_%d}_")) + all_keys
        except SourceTooSlow:
            raise
        except Exception:
            pass
    if len(all_keys) > offset:
        return all_keys[-1 - offset]
    return None


def decode_l3(raw, product):
    cal = CAL.get(product) or SPECIAL[product]
    pdb, lat, lon, sym = _pdb_and_buf(raw)
    el = struct.unpack_from('>h', raw, pdb + 40)[0] / 10.0
    prod_time = _read_prod_time(raw, pdb)

    off = 2 + 2 + 4 + 2  # symbology block header
    off += 2 + 4         # layer header
    pcode = struct.unpack_from('>H', sym, off)[0]
    off += 2
    if pcode != 16:
        raise ValueError(f'unsupported packet code {pcode}')
    first_bin, num_bins, ic, jc, rscale, num_rad = struct.unpack_from('>HHhhHH', sym, off)
    off += 12
    az = np.empty(num_rad, np.float32)
    codes = np.zeros((num_rad, num_bins), np.uint8)
    for r in range(num_rad):
        nbytes, sa, da = struct.unpack_from('>HHH', sym, off)
        off += 6
        az[r] = sa / 10.0
        row = np.frombuffer(sym, np.uint8, nbytes, off)
        off += nbytes
        codes[r, :min(nbytes, num_bins)] = row[:num_bins]
    if product in SPECIAL:
        th = [struct.unpack_from('>H', raw, pdb + (n - 10) * 2)[0] for n in range(31, 47)]
        vals = special_values(SPECIAL[product]['kind'], codes, th)
    else:
        vals = np.where(codes >= 2, cal['scale'] * codes.astype(np.float32) + cal['offset'], np.nan)
    return dict(lat=lat, lon=lon, el=el, num_bins=num_bins, num_rad=num_rad, first_bin=max(0, first_bin),
                gate_km=cal['gate_km'], max_range=num_bins * cal['gate_km'],
                az=az, data=vals, name=cal['name'], units=cal['units'], time=prod_time)


def _read_prod_time(raw, pdb):
    try:
        gen_date = struct.unpack_from('>H', raw, pdb + 28)[0]  # days since 1970-01-01 (day 1 = epoch)
        gen_time = struct.unpack_from('>i', raw, pdb + 30)[0]  # seconds since midnight UTC
        return (datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(days=gen_date - 1, seconds=gen_time)).strftime('%Y-%m-%d %H:%M:%SZ')
    except Exception:
        return ''


# Render near the radar's native gate resolution so it stays crisp when zoomed,
# capped so render time / payload stay reasonable. Output is a palette-mode PNG
# (index 0 = transparent) — exact discrete colors at ~half the size of RGBA.
RENDER_CAP = 3400


def _resample_polar(dec):
    """Map each output pixel of a north-up square around the radar to its
    (radial, gate) index. Shared by the 256-level and 16-level renderers.
    Returns (size, ri, gi, inside, coords).

    MapLibre stretches an image source between its corners linearly in Web
    Mercator, so rows are spaced evenly in Mercator y, not in latitude. Rows
    linear in latitude drew the radar's own position 4.5 km north at 300 km
    range and 10.5 km at 460 km (measured 2026-12-06), which put CC debris
    signatures north of the velocity couplet under them. East-west distance
    uses each row's own latitude."""
    rlat, rlon, maxr = dec['lat'], dec['lon'], dec['max_range']
    coslat = math.cos(math.radians(rlat))
    size = int(min(round(2 * maxr / dec['gate_km']), RENDER_CAP))
    dlat = maxr / 111.32
    dlon = maxr / (111.32 * coslat)
    lat_n, lat_s = rlat + dlat, rlat - dlat
    my = lambda la: math.log(math.tan(math.pi / 4 + math.radians(la) / 2))
    rows = np.degrees(2 * np.arctan(np.exp(np.linspace(my(lat_n), my(lat_s), size))) - math.pi / 2)
    ykm = ((rows - rlat) * 111.32).astype(np.float32).reshape(size, 1)
    kmx = (111.32 * np.cos(np.radians(rows))).astype(np.float32).reshape(size, 1)
    xdeg = (np.linspace(rlon - dlon, rlon + dlon, size, dtype=np.float32) - rlon).reshape(1, size)
    xkm = xdeg * kmx                                            # (size,size)
    rng = np.sqrt(xkm * xkm + ykm * ykm)
    azp = np.degrees(np.arctan2(xkm, np.broadcast_to(ykm, rng.shape))) % 360.0
    del xkm
    # Each radial covers [its start angle, the next one's): look the pixel's
    # azimuth up among the start angles, so uneven or missing radials do not
    # shift the rest of the sweep.
    starts = np.asarray(dec['az'], np.float64) % 360.0
    order = np.argsort(starts)
    s_sorted = starts[order]
    nrad = len(starts)
    k = (np.searchsorted(s_sorted, azp, side='right') - 1) % nrad
    ri = order[k].astype(np.int32)
    del azp, k
    gi = (rng / dec['gate_km']).astype(np.int32) - int(dec.get('first_bin', 0))
    inside = (gi >= 0) & (gi < dec['num_bins']) & (rng <= maxr)
    gi = np.clip(gi, 0, dec['num_bins'] - 1)
    del rng
    coords = [[rlon - dlon, lat_n], [rlon + dlon, lat_n],
              [rlon + dlon, lat_s], [rlon - dlon, lat_s]]
    return size, ri, gi, inside, coords


def _palette_png(idx, colors):
    """Encode a uint8 index grid as a palette PNG with index 0 transparent."""
    palette = []
    for (r, g, b) in colors:
        palette += [r, g, b]
    img = Image.fromarray(idx, 'P')
    img.putpalette(palette)
    buf = io.BytesIO()
    img.save(buf, format='PNG', compress_level=6, transparency=0)   # optimize=True: 10x slower for 7% smaller
    return buf.getvalue()


def render(dec, product):
    size, ri, gi, inside, coords = _resample_polar(dec)
    grid = np.full((size, size), np.nan, np.float32)
    grid[inside] = dec['data'][ri[inside], gi[inside]]
    del ri, gi, inside

    # palette indices: 0 = transparent, 1..N = color buckets
    stops = product_stops(product)
    thr = np.array([s[0] for s in stops], dtype=np.float32)
    bucket = np.clip(np.digitize(grid, thr), 0, len(stops))   # 0 below first threshold
    valid = ~np.isnan(grid) & (grid >= thr[0])
    idx = np.where(valid, bucket, 0).astype(np.uint8)
    del grid, bucket, valid

    return _palette_png(idx, [(0, 0, 0)] + [c for _, c in stops]), coords


def decode_l3_v16(raw, product):
    """Decode a 16-data-level radial product (packet 0xAF1F), e.g. N0S (SRM).

    Unlike decode_l3, the bins hold 4-bit data CODES (0-15) — not values — so we
    carry the code grid through to render and color it via SRM_PALETTE directly.
    """
    meta = V16[product]
    pdb, lat, lon, sym = _pdb_and_buf(raw)
    el = struct.unpack_from('>h', raw, pdb + 40)[0] / 10.0
    # Product-56 dependent halfwords: storm-motion vector subtracted to form SRM.
    storm_spd = struct.unpack_from('>h', raw, pdb + 82)[0] / 10.0   # kt
    storm_dir = struct.unpack_from('>h', raw, pdb + 84)[0] / 10.0   # deg
    prod_time = _read_prod_time(raw, pdb)

    off = 2 + 2 + 4 + 2  # symbology block header
    off += 2 + 4         # layer header
    pcode = struct.unpack_from('>H', sym, off)[0]
    off += 2
    if pcode != 0xAF1F:
        raise ValueError(f'unsupported packet code {pcode:#x}')
    first_bin, num_bins, ic, jc, rscale, num_rad = struct.unpack_from('>hHhhHH', sym, off)
    off += 12
    gate_km = (rscale or 1000) / 1000.0
    az = np.empty(num_rad, np.float32)
    codes = np.zeros((num_rad, num_bins), np.uint8)
    for r in range(num_rad):
        rle_half, sa, da = struct.unpack_from('>HHH', sym, off)
        off += 6
        az[r] = sa / 10.0
        nbytes = rle_half * 2  # run-length bytes: high nibble = run, low nibble = code
        row = np.frombuffer(sym, np.uint8, nbytes, off)
        off += nbytes
        bins = np.repeat(row & 0x0F, row >> 4)[:num_bins]
        codes[r, :bins.size] = bins
    return dict(lat=lat, lon=lon, el=el, num_bins=num_bins, num_rad=num_rad, first_bin=max(0, first_bin),
                gate_km=gate_km, max_range=num_bins * gate_km, az=az, codes=codes,
                name=meta['name'], units=meta['units'], time=prod_time,
                storm_dir=storm_dir, storm_spd=storm_spd)


def render_v16(dec):
    """Resample the polar CODE grid to a palette PNG (index 0 = transparent)."""
    size, ri, gi, inside, coords = _resample_polar(dec)
    idx = np.zeros((size, size), np.uint8)
    idx[inside] = dec['codes'][ri[inside], gi[inside]]
    del ri, gi, inside
    return _palette_png(idx, SRM_PALETTE), coords


# ─────────────────────────────────────────────────────────────────────────────
# Graphic-alphanumeric products: storm tracks (NST) and VAD wind profile (NVW).
# These carry vector/tabular data, not a raster, so they return JSON/GeoJSON.
# ─────────────────────────────────────────────────────────────────────────────

def _pdb_and_buf(raw):
    """Locate the Product Description Block, return radar lat/lon + decompressed body."""
    pdb = None
    for o in range(0, 300):
        if raw[o:o + 2] == b'\xff\xff':
            lat = struct.unpack_from('>i', raw, o + 2)[0] / 1000.0
            lon = struct.unpack_from('>i', raw, o + 6)[0] / 1000.0
            if -90 < lat < 90 and -180 <= lon <= 180 and (lat or lon):   # Guam is 13N 145E
                pdb = o
                break
    if pdb is None:
        raise ValueError('PDB not found')
    rlat = struct.unpack_from('>i', raw, pdb + 2)[0] / 1000.0
    rlon = struct.unpack_from('>i', raw, pdb + 6)[0] / 1000.0
    bzpos = raw.find(b'BZh', pdb)
    buf = bz2.BZ2Decompressor().decompress(raw[bzpos:]) if 0 < bzpos else raw[pdb + 102:]
    return pdb, rlat, rlon, buf


def _iter_blocks(buf):
    """Yield (block_id, start, length) for each contiguous top-level block."""
    pos, n = 0, 0
    while pos + 8 <= len(buf) and n < 6:
        if buf[pos:pos + 2] != b'\xff\xff':
            break
        bid = struct.unpack_from('>H', buf, pos + 2)[0]
        blen = struct.unpack_from('>I', buf, pos + 4)[0]
        if blen <= 0 or pos + blen > len(buf):
            break
        yield bid, pos, blen
        pos += blen
        n += 1


def _ij_to_lonlat(i, j, rlat, rlon):
    # Special-symbol coordinates are in 1/4 km east (I) / north (J) of the radar.
    lat = rlat + (j / 4.0) / 111.32
    lon = rlon + (i / 4.0) / (111.32 * math.cos(math.radians(rlat)))
    return lon, lat


def _parse_nst_table(text):
    """Parse the STI attribute table (movement, max dBZ, top) keyed by cell ID."""
    # Tabular-block lines are length-prefixed (not newline-separated); the count's
    # high byte is non-printable, so each printable run is one table line.
    cells, ids = {}, []
    for ln in re.findall(r'[ -~]{10,}', text):
        if 'STORM ID' in ln:
            ids = ln.split('STORM ID', 1)[1].split()
            for c in ids:
                cells.setdefault(c, {})
        elif 'AZ/RAN' in ln and ids:
            for c, (az, ran) in zip(ids, re.findall(r'(\d+)/\s*(\d+)', ln)):
                cells[c]['az'], cells[c]['ran'] = int(az), int(ran)
        elif 'FCST MVT' in ln and ids:
            for c, tok in zip(ids, re.findall(r'(\d+/\s*\d+|NEW)', ln)):
                m = re.match(r'(\d+)/\s*(\d+)', tok)
                if m:
                    cells[c]['dir'], cells[c]['spd'] = int(m.group(1)), int(m.group(2))
        elif 'DBZM' in ln and ids:
            for c, (dz, tp) in zip(ids, re.findall(r'(\d+)\s+(\d+\.\d+)', ln)):
                cells[c]['dbzm'], cells[c]['top'] = int(dz), float(tp)
    return cells


@_budgeted
def build_storm_attr(station):
    if not _STATION_RE.match(station):
        raise ValueError('invalid station')
    key = fetch_latest_key(station, 'NST')
    if not key:
        raise ValueError(f'no recent storm-track (NST) data for {station}')
    raw = _urlopen(
        urllib.request.Request(f"{L3_BUCKET}/{key}", headers={'User-Agent': 'FXNet-Proxy/1.0'}), 25).read()
    pdb, rlat, rlon, buf = _pdb_and_buf(raw)
    prod_time = _read_prod_time(raw, pdb)

    # Symbology block (id 1): packet 15 carries each cell's ID + current centroid.
    ids = {}
    for bid, start, blen in _iter_blocks(buf):
        if bid != 1:
            continue
        layer_len = struct.unpack_from('>I', buf, start + 12)[0]
        off, end = start + 16, start + 16 + layer_len
        while off + 4 <= end and off + 4 <= len(buf):
            code = struct.unpack_from('>H', buf, off)[0]
            plen = struct.unpack_from('>H', buf, off + 2)[0]
            d = off + 4
            if code == 15 and plen >= 6:
                i, j = struct.unpack_from('>hh', buf, d)
                sid = buf[d + 4:d + 6].decode('ascii', 'replace').strip()
                if sid:
                    ids[sid] = (i, j)
            off = d + plen
        break

    # Graphic-alphanumeric block (id 2): the storm attribute table.
    attrs = {}
    for bid, start, blen in _iter_blocks(buf):
        if bid == 2:
            attrs = _parse_nst_table(buf[start:start + blen].decode('latin-1', 'replace'))
            break

    features = []
    for sid, (i, j) in ids.items():
        lon, lat = _ij_to_lonlat(i, j, rlat, rlon)
        a = attrs.get(sid, {})
        features.append({'type': 'Feature',
                         'properties': {'id': sid, 'kind': 'cell', 'dbzm': a.get('dbzm'),
                                        'top_kft': a.get('top'), 'mvt_dir': a.get('dir'),
                                        'mvt_spd': a.get('spd')},
                         'geometry': {'type': 'Point', 'coordinates': [lon, lat]}})
        # Forecast track: FCST MVT reports the direction the storm comes FROM, so it
        # moves toward dir+180 (validated against the product's own forecast points).
        if a.get('dir') is not None and a.get('spd'):
            toward = math.radians((a['dir'] + 180) % 360)
            track = [[lon, lat]]
            plat, plon = lat, lon
            for mins in (15, 30, 45, 60):
                km = a['spd'] * (mins / 60.0) * 1.852     # kt*hr -> nm -> km
                de, dn = km * math.sin(toward), km * math.cos(toward)
                track.append([lon + de / (111.32 * math.cos(math.radians(lat))), lat + dn / 111.32])
            features.append({'type': 'Feature', 'properties': {'id': sid, 'kind': 'forecast'},
                             'geometry': {'type': 'LineString', 'coordinates': track}})

    return {'success': True, 'type': 'geojson',
            'geojson': {'type': 'FeatureCollection', 'features': features},
            'meta': {'station': station, 'product': 'NST', 'name': 'Storm Tracks (STI)',
                     'time': prod_time, 'count': len(ids), 'key': key}}


def _parse_vad_table(text):
    """Parse the VAD Algorithm Output table -> [{alt_ft, dir, spd, rms}] (lowest-RMS per alt)."""
    out = {}
    for ln in re.findall(r'[ -~]{10,}', text):
        toks = ln.split()
        # Data row: ALT U V W DIR SPD RMS DIV SRNG ELEV (W/DIV may be 'NA'); a leading
        # page marker token may precede ALT, so anchor on the first 2-3 digit token.
        ai = next((k for k, t in enumerate(toks) if re.fullmatch(r'\d{2,3}', t)), None)
        if ai is None or ai + 6 >= len(toks):
            continue
        if not (re.fullmatch(r'\d{1,3}', toks[ai + 4]) and re.fullmatch(r'\d{1,3}', toks[ai + 5])):
            continue
        alt = int(toks[ai]) * 100
        direction, spd = int(toks[ai + 4]), int(toks[ai + 5])
        if not (0 <= direction <= 360 and 0 <= spd <= 300 and 500 <= alt <= 80000):
            continue
        try:
            rms = float(toks[ai + 6])
        except ValueError:
            rms = 99.0
        if alt not in out or rms < out[alt]['rms']:
            out[alt] = {'alt_ft': alt, 'dir': direction, 'spd': spd, 'rms': round(rms, 1)}
    return [out[a] for a in sorted(out)]


@_budgeted
def build_vad(station):
    if not _STATION_RE.match(station):
        raise ValueError('invalid station')
    key = fetch_latest_key(station, 'NVW')
    if not key:
        raise ValueError(f'no recent VAD wind profile (NVW) for {station}')
    raw = _urlopen(
        urllib.request.Request(f"{L3_BUCKET}/{key}", headers={'User-Agent': 'FXNet-Proxy/1.0'}), 25).read()
    pdb, rlat, rlon, buf = _pdb_and_buf(raw)
    prod_time = _read_prod_time(raw, pdb)
    text = ''
    for bid, start, blen in _iter_blocks(buf):
        if bid == 3:
            text = buf[start:start + blen].decode('latin-1', 'replace')
            break
    profile = _parse_vad_table(text)
    return {'success': True, 'type': 'vad', 'profile': profile,
            'meta': {'station': station, 'product': 'NVW', 'name': 'VAD Wind Profile',
                     'time': prod_time, 'lat': rlat, 'lon': rlon, 'count': len(profile), 'key': key}}


def _azran_to_lonlat(az, ran_nm, rlat, rlon):
    """Project an azimuth (deg true) / range (nm) from the radar to lon/lat."""
    d_km = ran_nm * 1.852
    brg = math.radians(az)
    dn, de = d_km * math.cos(brg), d_km * math.sin(brg)
    return rlon + de / (111.32 * math.cos(math.radians(rlat))), rlat + dn / 111.32


# MDA table row, e.g. " 807  207/105  7  P7  34   54  <13   >20   70   13  34  N  312/ 28  2950"
# columns: CIRC-ID AZ/RAN SR STMID [LL-RV LL-DV BASE DEPTH STMREL% MAXRV-kft MAXRV-kts] TVS MOTION MSI
_MD_ROW = re.compile(
    r'\b(\d{1,4})\s+(\d{1,3})/\s*(\d{1,3})\s+(\d{1,2}[A-Z]?)\s+(\S{1,3})\s+(.*?)\s([YN])\s+(\d{1,3})/\s*(\d{1,3})\s+(\d+)\s*$')


def _parse_md_table(text):
    """Parse the Mesocyclone Detection Algorithm table -> list of circulation dicts."""
    out = []
    for ln in re.findall(r'[ -~]{20,}', text):
        m = _MD_ROW.search(ln)
        if not m:
            continue
        circ = {'id': m.group(1), 'az': int(m.group(2)), 'ran': int(m.group(3)),
                'sr': m.group(4), 'stmid': m.group(5), 'tvs': m.group(7),
                'mdir': int(m.group(8)), 'mspd': int(m.group(9)), 'msi': int(m.group(10))}
        # Detail columns (best-effort — format is fixed but values can be <n/>n):
        toks = m.group(6).split()
        if len(toks) >= 7:
            circ.update(llrv=toks[0], lldv=toks[1], base=toks[2], depth=toks[3],
                        strel=toks[4], maxrv_kft=toks[5], maxrv=toks[6])
        out.append(circ)
    return out


@_budgeted
def build_meso(station):
    """Mesocyclone Detection (NMD, product 141): each detected circulation as a
    GeoJSON point with strength rank, TVS flag, rotational velocity and depth —
    the D2D meso/TVS marker overlay."""
    if not _STATION_RE.match(station):
        raise ValueError('invalid station')
    key = fetch_latest_key(station, 'NMD')
    if not key:
        raise ValueError(f'no recent mesocyclone (NMD) data for {station}')
    raw = _urlopen(
        urllib.request.Request(f"{L3_BUCKET}/{key}", headers={'User-Agent': 'FXNet-Proxy/1.0'}), 25).read()
    pdb, rlat, rlon, buf = _pdb_and_buf(raw)
    prod_time = _read_prod_time(raw, pdb)

    circs = []
    for bid, start, blen in _iter_blocks(buf):
        if bid == 3:
            circs = _parse_md_table(buf[start:start + blen].decode('latin-1', 'replace'))
            break

    features = []
    for c in circs:
        lon, lat = _azran_to_lonlat(c['az'], c['ran'], rlat, rlon)
        sr_n = int(re.sub(r'\D', '', c['sr']) or 0)
        features.append({'type': 'Feature',
                         'properties': {'id': c['id'], 'sr': c['sr'], 'sr_n': sr_n,
                                        'stmid': c['stmid'], 'tvs': c['tvs'],
                                        'llrv': c.get('llrv'), 'base': c.get('base'),
                                        'depth': c.get('depth'), 'maxrv': c.get('maxrv'),
                                        'mdir': c['mdir'], 'mspd': c['mspd'], 'msi': c['msi']},
                         'geometry': {'type': 'Point', 'coordinates': [lon, lat]}})

    return {'success': True, 'type': 'geojson',
            'geojson': {'type': 'FeatureCollection', 'features': features},
            'meta': {'station': station, 'product': 'NMD', 'name': 'Meso / TVS (MDA)',
                     'time': prod_time, 'count': len(features), 'key': key}}


# Storm-relative velocity is derived on the fly from the digital base velocity
# minus the mean storm-motion radial component read from the 0.5° product-56
# header (the only tilt product 56 is generated at — the motion vector itself is
# tilt-independent). SRM tilt pseudo-codes carry the same tilt character as the
# other digital products; each maps to the velocity products actually produced
# at that cut, best (super-res N?G) first. NBG (1.8° super-res) is rarely in
# the bucket, so tilt B falls to the conventional 2.4° cut (N2U). ~8x the data
# of the native 16-level SRM; sign match ~93% (validated against live MKX).
SRM_TILT_VEL = {
    '0': ('N0G',),
    'A': ('NAG',),
    '1': ('N1G', 'N1U'),
    'B': ('NBG', 'N2U'),
    '2': ('N2U', 'NBG'),   # legacy saved codes keep their real angle (2.4°)
    '3': ('N3U',),
}


def _is_srm(product):
    return len(product) == 3 and product[0] == 'N' and product[2] == 'S' and product[1] in SRM_TILT_VEL


def _fetch_key(station, product, offset=0):
    key = fetch_latest_key(station, product, offset)
    if not key:
        raise ValueError(f'no recent {product} data for {station}' + (f' (scan -{offset})' if offset else ''))
    req = urllib.request.Request(f"{L3_BUCKET}/{key}", headers={'User-Agent': 'FXNet-Proxy/1.0'})
    return _urlopen(req, 25).read(), key


def build_srm(station, product, offset=0):
    # Mean storm motion (tilt-independent) from the 0.5° product-56 header.
    # Always the latest — it barely drifts over a loop's worth of scans.
    sraw, _ = _fetch_key(station, 'N0S')
    sdec = decode_l3_v16(sraw, 'N0S')
    # Digital base velocity for the requested tilt — best available product.
    graw = gkey = velprod = None
    for cand in SRM_TILT_VEL.get(product[1], ('N0G',)):
        try:
            graw, gkey = _fetch_key(station, cand, offset)
            velprod = cand
            break
        except SourceTooSlow:
            raise
        except Exception:
            continue
    if graw is None:
        raise ValueError(f'SRM tilt {product[1]}: no velocity data in the current scan')
    gdec = decode_l3(graw, velprod)
    # SRM(az) = Vbase(az) - Vstorm·r̂(az) = Vbase - spd·cos(az - dir).
    off = sdec['storm_spd'] * np.cos(np.radians(gdec['az'] - sdec['storm_dir']))
    gdec['data'] = (gdec['data'] - off[:, None]).astype(np.float32)
    png, coords = render(gdec, velprod)
    meta = {
        'station': station, 'product': product, 'name': 'Storm Rel Velocity', 'units': 'kt',
        'elevation': gdec['el'], 'time': gdec['time'], 'max_range_km': gdec['max_range'],
        'storm_dir': sdec['storm_dir'], 'storm_spd': sdec['storm_spd'], 'key': gkey, 'hires': True,
    }
    return {
        'success': True,
        'image': 'data:image/png;base64,' + base64.b64encode(png).decode(),
        'coordinates': coords,
        'meta': meta,
    }


@_budgeted
def build_radar(station, product, offset=0):
    if not _STATION_RE.match(station):
        raise ValueError('invalid station')
    if _L2_RE.match(product):
        return build_l2(station, product, offset)   # callers that route here directly (server.py)
    if product not in CAL and product not in V16 and product not in SPECIAL:
        raise ValueError(f'unsupported product {product}')
    # High-res storm-relative velocity, derived from base velocity. The native
    # 16-level SRM exists only at 0.5° (N0S), so that's the only tilt with a
    # fallback; other tilts surface a clear "not in this scan" error instead.
    if _is_srm(product):
        try:
            return build_srm(station, product, offset)
        except SourceTooSlow:
            raise
        except Exception as e:
            if product != 'N0S' or offset:
                raise ValueError(f'SRM tilt unavailable: {e}')
    key = fetch_latest_key(station, product, offset)
    if not key and product == 'NBG':
        # 1.8 deg super-res velocity is not in every VCP; the next cut up is the
        # conventional product 99 (N2U, same encoding). Seen at KGWX in VCP 212.
        product = 'N2U'
        key = fetch_latest_key(station, product, offset)
    if not key:
        raise ValueError(f'no recent {product} data for {station}')
    req = urllib.request.Request(f"{L3_BUCKET}/{key}", headers={'User-Agent': 'FXNet-Proxy/1.0'})
    raw = _urlopen(req, 25).read()
    if product in V16:
        dec = decode_l3_v16(raw, product)
        png, coords = render_v16(dec)
        meta = {
            'station': station, 'product': product, 'name': dec['name'], 'units': dec['units'],
            'elevation': dec['el'], 'time': dec['time'], 'max_range_km': dec['max_range'],
            'storm_dir': dec['storm_dir'], 'storm_spd': dec['storm_spd'], 'key': key,
        }
    else:
        dec = decode_l3(raw, product)
        png, coords = render(dec, product)
        meta = {
            'station': station, 'product': product, 'name': dec['name'], 'units': dec['units'],
            'elevation': dec['el'], 'time': dec['time'], 'max_range_km': dec['max_range'],
            'key': key, 'legend': legend_for(product),
        }
    return {
        'success': True,
        'image': 'data:image/png;base64,' + base64.b64encode(png).decode(),
        'coordinates': coords,
        'meta': meta,
    }


# ═══════════════════════════════════════════════════════════════════════════════
# Level II super-resolution dual-pol — products L?C (CC from RHO) and L?X (ZDR)
# ═══════════════════════════════════════════════════════════════════════════════
# The Level III dual-pol products above are 0.25 km × 1.0°. The Level II volume
# the RPG built them from carries the same moments at 0.25 km × 0.5° in its
# surveillance cuts, and each cut is a contiguous run of bz2 LDM records near
# the front of the file: the 0.5° cut is the first ~1.4 MB of an ~9 MB volume.
# So: list the public archive bucket, Range-fetch only as far as the wanted cut,
# decode the Message 31 radials, bin them onto a regular 0.5° grid and hand the
# result to the same renderer the Level III products use. Tilt letters follow
# the Level III convention (0/A/1/B = 0.5/0.9/1.3/1.8°) so the client's tilt
# control works unchanged. Not offered from Level II: velocity (NCEP's sr_bvel
# is already super-res) and KDP (Level II holds raw differential phase; the
# RPG's filtered KDP in N0K is the better product).
L2_BUCKET = 'https://unidata-nexrad-level2.s3.amazonaws.com'
_L2_RE = re.compile(r'^L[0A1B][CX]$')
L2_TILT_DEG = {'0': 0.5, 'A': 0.9, '1': 1.3, 'B': 1.8}
L2_MOMENT = {'C': ('RHO', 'N0C', 'Correlation Coefficient'),
             'X': ('ZDR', 'N0X', 'Differential Reflectivity')}
_L2_P_SITES = {'abc', 'acg', 'aec', 'ahg', 'aih', 'akc', 'apd', 'gua', 'hki', 'hkm', 'hmo', 'hwa'}
_L2_STEPS = (2_500_000, 5_000_000, 9_000_000, 14_000_000)   # cumulative bytes fetched until the cut is complete
_S3NS = {'s3': 'http://s3.amazonaws.com/doc/2006-03-01/'}


def _l2_station4(station):
    s = station.lower()
    if len(s) == 4:
        return s.upper()
    if s in ('jua', 'sju'):
        return 'TJUA'
    return ('P' if s in _L2_P_SITES else 'K') + s.upper()


def _l2_keys(st4, offset):
    """Volume keys in chronological order: today's, plus yesterday's when the
    offset reaches past today's scans. Skips the MDM sidecar objects."""
    now = datetime.now(timezone.utc)
    keys = []
    for day_off in (0, 1):
        d = now - timedelta(days=day_off)
        url = f"{L2_BUCKET}/?prefix={d:%Y/%m/%d}/{st4}/&max-keys=1000"
        try:
            req = urllib.request.Request(url, headers={'User-Agent': 'FXNet-Proxy/1.0'})
            xml = _urlopen(req, 15).read()
            ks = [c.find('s3:Key', _S3NS).text for c in ET.fromstring(xml).findall('s3:Contents', _S3NS)]
            keys = sorted(k for k in ks if k.endswith('_V06')) + keys
        except SourceTooSlow:
            raise
        except Exception:
            if day_off == 0:
                raise   # today's listing failed: report it, don't quietly serve yesterday's scan
            continue
        if len(keys) > offset:
            break
    return keys


def _l2_fetch_more(url, data, upto):
    """Extend `data` with bytes [len(data), upto) of the object. Returns
    (data, total_size)."""
    if upto <= len(data):
        return data, None
    req = urllib.request.Request(url, headers={'User-Agent': 'FXNet-Proxy/1.0',
                                               'Range': f'bytes={len(data)}-{upto - 1}'})
    with _urlopen(req, 25) as r:
        chunk = r.read()
        total = r.headers.get('Content-Range', '').rpartition('/')[2]
    return data + chunk, (int(total) if total.isdigit() else None)


def _l2_parse(data, pos, moment):
    """Walk LDM records from byte `pos` (24 for a whole volume file, 0 for a
    real-time chunk after the first). Returns (radials, vol, ended): one tuple
    per Message 31 radial, (elnum, el, az, values or None, first_gate_m,
    gate_m, (jdate, ms)), with values only where the radial carries `moment`."""
    out, vol, ended = [], {}, False
    while pos + 4 <= len(data):
        size = struct.unpack_from('>i', data, pos)[0]
        pos += 4
        last = size < 0
        size = abs(size)
        if pos + size > len(data):
            break                              # record cut off by the Range cap
        try:
            raw = bz2.decompress(data[pos:pos + size])
        except Exception:
            break
        pos += size
        p = 0
        while p + 28 <= len(raw):
            msize = struct.unpack_from('>H', raw, p + 12)[0]
            mtype = raw[p + 15]
            if mtype != 31:
                p += 2432                      # every other message type is a fixed frame
                continue
            h = p + 28                         # Message 31 header
            ms, jdate = struct.unpack_from('>IH', raw, h + 4)
            az = struct.unpack_from('>f', raw, h + 12)[0]
            elnum = raw[h + 22]
            el = struct.unpack_from('>f', raw, h + 24)[0]
            nblocks = struct.unpack_from('>H', raw, h + 30)[0]
            blocks = {}
            for i in range(min(nblocks, 10)):
                off = struct.unpack_from('>I', raw, h + 32 + 4 * i)[0]
                if off:
                    blocks[raw[h + off + 1:h + off + 4].decode('ascii', 'replace')] = h + off
            if 'VOL' in blocks and not vol:
                b = blocks['VOL']
                vol = dict(lat=struct.unpack_from('>f', raw, b + 8)[0],
                           lon=struct.unpack_from('>f', raw, b + 12)[0],
                           vcp=struct.unpack_from('>H', raw, b + 40)[0])
            phys, r0, gw = None, 0, 0
            if moment in blocks:
                b = blocks[moment]
                ngates, r0, gw = struct.unpack_from('>HHH', raw, b + 8)
                wsize = raw[b + 19]
                scale, offset = struct.unpack_from('>ff', raw, b + 20)
                if wsize == 16:
                    codes = np.frombuffer(raw, '>u2', ngates, b + 28).astype(np.float32)
                else:
                    codes = np.frombuffer(raw, np.uint8, ngates, b + 28).astype(np.float32)
                phys = (codes - offset) / scale
                phys[codes < 2] = np.nan           # 0 = below threshold, 1 = range folded
            out.append((elnum, el, az, phys, r0, gw, (jdate, ms)))
            p += (msize * 2 + 12) if msize else 2432
        if last:
            ended = True
            break
    return out, vol, ended


def _l2_cut_from(rads, want_el, pick_last=False, need_start=False):
    """Group radials into cuts (runs of one elevation number) and pick the one
    nearest want_el (within 0.35°, by median angle: a cut's first radials are
    taken while the antenna settles) that carries the moment. Only cuts known
    to be whole qualify: a later cut has begun, and with need_start, an earlier
    one too (a real-time read can begin mid-cut). pick_last takes the newest
    such cut (a SAILS rescan) instead of the closest."""
    segs = []
    for r in rads:
        if segs and segs[-1][0] == r[0]:
            segs[-1][1].append(r)
        else:
            segs.append((r[0], [r]))
    best = None
    for i, (_eln, rr) in enumerate(segs):
        if i + 1 >= len(segs) or (need_start and i == 0):
            continue
        rr = [r for r in rr if r[3] is not None]
        if len(rr) < 100:
            continue
        med = float(np.median([r[1] for r in rr]))
        d = abs(med - want_el)
        if d > 0.35:
            continue
        if best is None or (pick_last or d < best[0]):
            best = (d, med, rr)
    if best is None:
        return None
    _d, med, rr = best
    return dict(el=round(med, 2), time=rr[0][6], radials=[(r[2], r[3], r[4], r[5], r[1]) for r in rr])


def _l2_scan(data, want_el, moment):
    """The cut nearest want_el carrying `moment` in a whole-volume byte prefix.
    Returns (cut, complete, vol, ended)."""
    rads, vol, ended = _l2_parse(data, 24, moment)
    cut = _l2_cut_from(rads, want_el)
    if cut is None and ended:
        # The last cut of a finished file has no successor but is whole.
        cut = _l2_cut_from(rads + [(-1, 0.0, 0.0, None, 0, 0, (0, 0))], want_el)
    return cut, cut is not None, vol, ended


# ── Real-time Level II: the chunks bucket ──
# The archive above posts a volume only after it ends (6-11 min behind).
# Unidata's chunks bucket posts each volume in ~200 KB pieces every few seconds
# as the radar scans: <ST4>/<volume 1-999>/<YYYYMMDD-HHMMSS>-<nnn>-<S|I|E>. The
# first piece starts with the 24-byte volume header; the rest are bare LDM
# records. Reading backward from the newest piece to the newest whole 0.5° cut
# (often a SAILS rescan mid-volume) gave cuts 0.6-1.2 min old at KDGX, KGWX
# and KHDC on 2026-12-06, newer than NCEP's site reflectivity at the time.
L2_CHUNKS = 'https://unidata-nexrad-level2-chunks.s3.amazonaws.com'


def _l2_run_ends(vols):
    """Volume folders count 1-999 and wrap. Each run of consecutive numbers ends
    at the newest volume of that run; a restarted RPG can leave several runs."""
    have = set(vols)
    return [v for v in vols if (v % 999) + 1 not in have]


def _l2_newest_volume(vols):
    """Longest-run end. Kept for the offline tests; the live path compares the
    run ends' timestamps instead (see _l2_pick_newest)."""
    ends = _l2_run_ends(vols)
    if not ends:
        return None
    have = set(vols)
    def run_len(e):
        n, k = e, 1
        while ((n - 2) % 999) + 1 in have and k < 999:
            n, k = ((n - 2) % 999) + 1, k + 1
        return k
    return max(ends, key=run_len)


def _in_budget(fn, deadline):
    """Run fn in a worker thread with the request's network deadline (the
    budget is thread-local, so pool workers would otherwise have none)."""
    def wrapped(*a):
        _budget.deadline = deadline
        try:
            return fn(*a)
        finally:
            _budget.deadline = None
    return wrapped


def _l2_live_cut(st4, want_el, moment):
    import concurrent.futures as cf
    hdr = {'User-Agent': 'FXNet-Proxy/1.0'}
    deadline = getattr(_budget, 'deadline', None)
    lst = lambda q: _urlopen(urllib.request.Request(f'{L2_CHUNKS}/?list-type=2&{q}', headers=hdr), 10).read().decode()
    vols = [int(v) for v in re.findall(rf'<Prefix>{st4}/(\d+)/</Prefix>', lst(f'prefix={st4}/&delimiter=/&max-keys=1000'))]
    if not vols:
        return None, {}
    # The newest volume is the run end whose first piece is newest (piece names
    # start with the volume's YYYYMMDD-HHMMSS). If every folder exists there is
    # no run end, so sample the ring instead.
    ends = _l2_run_ends(vols) or sorted(vols)[::max(1, len(vols) // 24)]
    first_key = lambda v: (re.findall(r'<Key>([^<]+)</Key>', lst(f'prefix={st4}/{v}/&max-keys=1')) or [''])[0]
    with cf.ThreadPoolExecutor(8) as ex:
        stamps = dict(zip(ends, ex.map(_in_budget(first_key, deadline), ends)))
    newest = max(ends, key=lambda v: stamps[v].rsplit('/', 1)[-1][:15])
    have = set(vols)
    prev = ((newest - 2) % 999) + 1
    vol_keys = {}
    for v in (prev, newest):
        if v in have:
            vol_keys[v] = sorted(re.findall(r'<Key>([^<]+)</Key>', lst(f'prefix={st4}/{v}/')),
                                 key=lambda k: int(k.rsplit('-', 2)[1]))
    fetch = _in_budget(lambda k: _urlopen(urllib.request.Request(f'{L2_CHUNKS}/{k}', headers=hdr), 10).read(), deadline)
    parsed = {}                                # each piece is decompressed and parsed once

    def parse(keys):
        rads, vol = [], {}
        for k in keys:
            r, v = parsed[k]
            rads += r
            vol = vol or v
        return rads, vol

    def load(keys):
        need = [k for k in keys if k not in parsed]
        with cf.ThreadPoolExecutor(8) as ex:
            for k, b in zip(need, ex.map(fetch, need)):
                r, v, _e = _l2_parse(b, 24 if b[:4] == b'AR2V' else 0, moment)
                parsed[k] = (r, v)

    if want_el > 0.6:
        # 0.9 deg and up are scanned once, early in the volume (SAILS repeats
        # only the lowest cut), so read forward from the volume's first piece.
        for v in (newest, prev):
            keys = vol_keys.get(v, [])
            for end in range(8, len(keys) + 8, 8):
                load(keys[:end])
                cut = _l2_cut_from(parse(keys[:end])[0], want_el)
                if cut:
                    return cut, parse(keys[:end])[1]
                if end >= 48:
                    break
        return None, {}

    keys = vol_keys.get(prev, []) + vol_keys.get(newest, [])
    idx = len(keys)
    while idx > 0 and len(parsed) < 48:        # ~10 MB at most
        idx = max(0, idx - 8)
        load(keys[idx:])
        rads, vol = parse(keys[idx:])
        cut = _l2_cut_from(rads, want_el, pick_last=True, need_start=idx > 0)
        if cut:
            return cut, vol
    return None, {}


def _l2_render(station, product, cut, vol, base, name, key, bytes_read=None):
    rads = cut['radials']
    widths = [r[3] for r in rads]
    gw_m = max(set(widths), key=widths.count)      # gate spacing (m), 250 for these moments
    gate_km = gw_m / 1000.0
    pad = int(round(rads[0][2] / gw_m))            # gates between the radar and the first sample
    ngates = max(len(r[1]) for r in rads)
    nrad = 720
    grid = np.full((nrad, pad + ngates), np.nan, np.float32)
    for az, phys, _r0, _gw, _el in rads:
        slot = int(az * 2.0 + 0.5) % nrad          # nearest 0.5° slot
        grid[slot, pad:pad + len(phys)] = phys
    # A dropped radial would leave a wedge; borrow the neighbour instead.
    for s in np.flatnonzero(np.all(np.isnan(grid), axis=1)):
        grid[s] = grid[(s - 1) % nrad]
    num_bins = pad + ngates
    jdate, ms = cut['time']
    t = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(days=jdate - 1, milliseconds=int(ms))
    dec = dict(lat=vol['lat'], lon=vol['lon'], el=round(float(cut['el']), 2), num_bins=num_bins, num_rad=nrad,
               gate_km=gate_km, max_range=num_bins * gate_km, az=(np.arange(0, 360, 0.5, dtype=np.float32) - 0.25) % 360,
               data=grid, name=name, units=CAL[base]['units'], time=t.strftime('%Y-%m-%d %H:%M:%SZ'))
    png, coords = render(dec, base)
    meta = {
        'station': station, 'product': product, 'name': name + ' (super-res)', 'units': dec['units'],
        'elevation': dec['el'], 'time': dec['time'], 'max_range_km': round(dec['max_range'], 1), 'key': key,
        'hires': True, 'azimuth_deg': 0.5, 'gate_km': gate_km, 'source': 'Level II',
        'vcp': vol.get('vcp'), 'radials': len(rads), 'bytes_read': bytes_read,
        'live': key == 'live',
    }
    return {
        'success': True,
        'image': 'data:image/png;base64,' + base64.b64encode(png).decode(),
        'coordinates': coords,
        'meta': meta,
    }


@_budgeted
def build_l2(station, product, offset=0):
    if not _STATION_RE.match(station):
        raise ValueError('invalid station')
    tilt, mom = product[1], product[2]
    moment, base, name = L2_MOMENT[mom]
    want_el = L2_TILT_DEG[tilt]
    st4 = _l2_station4(station)
    if offset == 0:
        # Newest scan: read the real-time chunks, fall back to the archive.
        try:
            cut, vol = _l2_live_cut(st4, want_el, moment)
            if cut and vol:
                return _l2_render(station, product, cut, vol, base, name, 'live')
        except SourceTooSlow:
            raise
        except Exception:
            pass
    # offset 0 is the live cut, so one scan back is the newest archived volume.
    back = max(0, offset - 1)
    keys = _l2_keys(st4, back)
    if len(keys) <= back:
        raise ValueError(f'no recent Level II volume for {st4}' + (f' (scan -{offset})' if offset else ''))
    key = keys[-1 - back]
    url = f"{L2_BUCKET}/{key}"
    data, total, cut, complete, vol, ended = b'', None, None, False, {}, False
    for upto in _L2_STEPS:
        if total is not None and len(data) >= total:
            break
        data, t = _l2_fetch_more(url, data, upto if total is None else min(upto, total))
        total = t or total
        cut, complete, vol, ended = _l2_scan(data, want_el, moment)
        if cut and (complete or ended):
            break
        if ended:
            break
    if not cut or not vol:
        raise ValueError(f'{name} at {want_el}° is not in this volume (VCP {vol.get("vcp", "?")})')
    return _l2_render(station, product, cut, vol, base, name, key, len(data))


# ═══════════════════════════════════════════════════════════════════════════════
# MRMS severe products (rotation tracks, MESH) from the NODD bucket
# ═══════════════════════════════════════════════════════════════════════════════
# Gzipped GRIB2, a new file every 2 min, posted ~1.5 min after valid time
# (measured 2026-12-06). One message per file: grid template 3.0 (regular
# lat/lon, row 0 = north edge, west->east), data template 5.41 (PNG packing:
# value = (R + X * 2^E) / 10^D). Rotation tracks are 14000x7000 at 0.005 deg in
# units of 10^-3 s^-1; MESH is 7000x3500 at 0.01 deg in mm (-1/-3 = no data /
# outside coverage). The PNG decodes in ~0.1-0.4 s; only a region around the
# requested point is rendered, reprojected to Mercator rows so the swaths line
# up with the radar under them.
MRMS_BUCKET = 'https://noaa-mrms-pds.s3.amazonaws.com'
MRMS = {
    'MROT30':    ('RotationTrack30min_00.50',    'Rotation Track 0-2 km, 30 min',  '10^-3 s^-1', 'ROT'),
    'MROT60':    ('RotationTrack60min_00.50',    'Rotation Track 0-2 km, 60 min',  '10^-3 s^-1', 'ROT'),
    'MROT240':   ('RotationTrack240min_00.50',   'Rotation Track 0-2 km, 4 h',     '10^-3 s^-1', 'ROT'),
    'MROTML60':  ('RotationTrackML60min_00.50',  'Rotation Track 3-6 km, 60 min',  '10^-3 s^-1', 'ROT'),
    'MMESH60':   ('MESH_Max_60min_00.50',        'MESH (max hail size), 60 min',   'in', 'MESH'),
    'MMESH240':  ('MESH_Max_240min_00.50',       'MESH (max hail size), 4 h',      'in', 'MESH'),
    'MMESH1440': ('MESH_Max_1440min_00.50',      'MESH (max hail size), 24 h',     'in', 'MESH'),
}
# Rotation tracks draw over reflectivity, so their colors avoid its green-
# yellow-red ramp: blue to violet to magenta to white. Values under 6 are the
# noise floor that covers every rain area and are left transparent.
STOPS['ROT'] = [(6, (120, 175, 255)), (8, (60, 100, 255)), (10, (130, 50, 255)), (12, (200, 0, 255)),
                (15, (255, 0, 200)), (20, (255, 120, 230)), (25, (255, 255, 255)), (35, (0, 255, 255))]
# MESH also avoids the reflectivity ramp. Under 0.5 in is left off: it covers
# every thunderstorm and is well below severe size.
STOPS['MESH'] = [(0.5, (150, 235, 255)), (0.75, (80, 170, 255)), (1.0, (40, 90, 255)), (1.25, (120, 50, 255)),
                 (1.5, (180, 0, 255)), (1.75, (235, 0, 220)), (2.0, (255, 70, 170)), (2.5, (255, 170, 220)),
                 (3.0, (255, 255, 255)), (4.0, (0, 255, 255))]
MRMS_HALF_LON, MRMS_HALF_LAT = 8.0, 5.5


def _sign_mag16(b):
    """GRIB2 sign-and-magnitude 16-bit integer."""
    v = ((b[0] & 0x7F) << 8) | b[1]
    return -v if b[0] & 0x80 else v


def grib2_sections(b):
    """{section number: bytes} for a single-message GRIB2 edition 2 file."""
    if b[:4] != b'GRIB' or b[7] != 2:
        raise ValueError('not GRIB2')
    out, i = {}, 16
    while i < len(b) - 4 and b[i:i + 4] != b'7777':
        length, num = struct.unpack_from('>IB', b, i)
        if length < 5:
            raise ValueError('bad GRIB2 section')
        out[num] = b[i:i + length]
        i += length
    return out


def decode_mrms(b):
    """GRIB2 lat/lon grid with PNG packing -> (values float32 [rows, cols], grid, valid datetime)."""
    S = grib2_sections(b)
    s1, s3, s5, s7 = S[1], S[3], S[5], S[7]
    y, mo, d, h, mi, sec = struct.unpack_from('>HBBBBB', s1, 12)
    if struct.unpack_from('>H', s3, 12)[0] != 0:
        raise ValueError('unsupported MRMS grid template')
    ni, nj = struct.unpack_from('>II', s3, 30)
    la1, lo1 = struct.unpack_from('>ii', s3, 46)
    di, dj = struct.unpack_from('>II', s3, 63)
    if struct.unpack_from('>H', s5, 9)[0] != 41 or S.get(6, b'\0\0\0\0\0\xff')[5] != 255:
        raise ValueError('unsupported MRMS packing')
    R = struct.unpack_from('>f', s5, 11)[0]
    E, D = _sign_mag16(s5[15:17]), _sign_mag16(s5[17:19])
    if s5[19] == 0 or len(s7) <= 5:
        # A field that is one value everywhere (no rotation or hail anywhere)
        # is sent with 0 bits per value and no image: every point equals R.
        X = np.zeros((nj, ni), np.uint8)
    else:
        Image.MAX_IMAGE_PIXELS = None          # 98 M pixels is the real grid size
        X = np.asarray(Image.open(io.BytesIO(s7[5:])))
    if X.shape != (nj, ni):
        raise ValueError('MRMS grid size mismatch')
    lon1 = lo1 / 1e6 - 360.0 if lo1 / 1e6 > 180 else lo1 / 1e6
    grid = dict(lat1=la1 / 1e6, lon1=lon1, dlat=dj / 1e6, dlon=di / 1e6, ni=ni, nj=nj)
    return X, (R, E, D), grid, datetime(y, mo, d, h, mi, sec, tzinfo=timezone.utc)


def mrms_region(X, rED, grid, lat, lon):
    """Crop around (lat, lon), scale to physical values. Returns (vals, lat_n, lat_s, lon_w, lon_e)."""
    lat_n = min(grid['lat1'], lat + MRMS_HALF_LAT)
    lat_s = max(grid['lat1'] - (grid['nj'] - 1) * grid['dlat'], lat - MRMS_HALF_LAT)
    lon_w = max(grid['lon1'], lon - MRMS_HALF_LON)
    lon_e = min(grid['lon1'] + (grid['ni'] - 1) * grid['dlon'], lon + MRMS_HALF_LON)
    if lat_n <= lat_s or lon_e <= lon_w:
        raise ValueError('point is outside the MRMS CONUS grid')
    r0 = int(round((grid['lat1'] - lat_n) / grid['dlat']))
    r1 = int(round((grid['lat1'] - lat_s) / grid['dlat'])) + 1
    c0 = int(round((lon_w - grid['lon1']) / grid['dlon']))
    c1 = int(round((lon_e - grid['lon1']) / grid['dlon'])) + 1
    R, E, D = rED
    vals = (R + X[r0:r1, c0:c1].astype(np.float32) * (2.0 ** E)) / (10.0 ** D)
    lat_n = grid['lat1'] - r0 * grid['dlat']
    lat_s = grid['lat1'] - (r1 - 1) * grid['dlat']
    lon_w = grid['lon1'] + c0 * grid['dlon']
    lon_e = grid['lon1'] + (c1 - 1) * grid['dlon']
    return vals, lat_n, lat_s, lon_w, lon_e


def mercator_rows(lat_n, lat_s, nrows_src, nrows_out):
    """Source row for each output row so the image is linear in Web Mercator y."""
    my = lambda la: math.log(math.tan(math.pi / 4 + math.radians(la) / 2))
    ys = np.linspace(my(lat_n), my(lat_s), nrows_out)
    lats = np.degrees(2 * np.arctan(np.exp(ys)) - math.pi / 2)
    rows = np.round((lat_n - lats) / ((lat_n - lat_s) / (nrows_src - 1))).astype(np.int32)
    return np.clip(rows, 0, nrows_src - 1)


def mrms_key(folder, offset=0):
    """offset-th newest key (0 = latest). Tries a short listing of the last half
    hour first (a full day is ~400 keys), then all of today, then yesterday."""
    now = datetime.now(timezone.utc)
    hdr = {'User-Agent': 'FXNet-Proxy/1.0'}
    def listing(day, after=None):
        url = f'{MRMS_BUCKET}/?list-type=2&prefix=CONUS/{folder}/{day}/'
        if after:
            url += f'&start-after=CONUS/{folder}/{day}/MRMS_{folder}_{after}.grib2.gz'
        xml = _urlopen(urllib.request.Request(url, headers=hdr), 15).read().decode()
        return sorted(re.findall(r'<Key>([^<]+\.grib2\.gz)</Key>', xml))
    today = now.strftime('%Y%m%d')
    keys = listing(today, (now - timedelta(minutes=30 + 2 * offset)).strftime('%Y%m%d-%H%M%S'))
    if len(keys) <= offset:
        keys = listing(today)
    if len(keys) <= offset:
        keys = listing((now - timedelta(days=1)).strftime('%Y%m%d')) + keys
    if len(keys) <= offset:
        raise ValueError(f'no recent MRMS {folder}')
    return keys[-1 - offset]


@_budgeted
def build_mrms(product, lat, lon, offset=0):
    folder, name, units, scale = MRMS[product]
    key = mrms_key(folder, offset)
    raw = _urlopen(urllib.request.Request(f'{MRMS_BUCKET}/{key}', headers={'User-Agent': 'FXNet-Proxy/1.0'}), 20).read()
    import gzip
    X, rED, grid, valid = decode_mrms(gzip.decompress(raw))
    vals, lat_n, lat_s, lon_w, lon_e = mrms_region(X, rED, grid, lat, lon)
    del X
    if scale == 'MESH':
        vals = np.where(vals > 0, vals / 25.4, np.nan)      # mm -> in; -1/-3 are no data
    stops = STOPS[scale]
    thr = np.array([v for v, _ in stops], np.float32)
    out_h = int(round(vals.shape[0] * 1.12))               # Mercator stretches rows a little at these latitudes
    vals = vals[mercator_rows(lat_n, lat_s, vals.shape[0], out_h)]
    idx = np.where(np.nan_to_num(vals, nan=-1) >= thr[0], np.clip(np.digitize(vals, thr), 0, len(stops)), 0).astype(np.uint8)
    png = _palette_png(idx, [(0, 0, 0)] + [c for _, c in stops])
    peak = float(np.nanmax(vals)) if np.isfinite(vals).any() else 0.0
    return {
        'success': True,
        'image': 'data:image/png;base64,' + base64.b64encode(png).decode(),
        'coordinates': [[lon_w, lat_n], [lon_e, lat_n], [lon_e, lat_s], [lon_w, lat_s]],
        'meta': {'product': product, 'name': name, 'units': units, 'time': valid.strftime('%Y-%m-%d %H:%M:%SZ'),
                 'center': [round(lat, 2), round(lon, 2)], 'peak': round(peak, 2),
                 'legend': [[('%g' % v), '#%02x%02x%02x' % c] for v, c in stops], 'key': key},
    }


def route(qs):
    """Query dict -> result dict. Shared by the Vercel handler and server.py, so
    local and production dispatch the same way."""
    station = qs.get('station', ['KDGX'])[0].upper()
    product = qs.get('product', ['N0B'])[0].upper()
    # Both go straight into the S3 listing prefix; a bad value only
    # yields an empty listing, but reject it up front like raob.py does.
    if not _STATION_RE.match(station) or not _PRODUCT_RE.match(product):
        raise ValueError('bad station/product')
    try:
        offset = max(0, min(int(qs.get('offset', ['0'])[0]), 19))
    except ValueError:
        offset = 0
    if product in MRMS:
        try:
            lat = max(15.0, min(60.0, float(qs.get('lat', ['33'])[0])))
            lon = max(-135.0, min(-55.0, float(qs.get('lon', ['-90'])[0])))
        except ValueError:
            raise ValueError('bad lat/lon')
        result = build_mrms(product, lat, lon, offset)
    elif product in ('NST', 'STORMTRACK'):
        result = build_storm_attr(station)
    elif product in ('NVW', 'VAD'):
        result = build_vad(station)
    elif product in ('NMD', 'MESO'):
        result = build_meso(station)
    elif _L2_RE.match(product):
        result = build_l2(station, product, offset)
    else:
        result = build_radar(station, product, offset)
    meta = result.get('meta') if isinstance(result, dict) else None
    if meta is not None and 'legend' not in meta:
        meta['legend'] = legend_for(L2_MOMENT[product[2]][1] if _L2_RE.match(product) else product)
    return result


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
            result = route(parse_qs(urlparse(self.path).query))
            body = json.dumps(result).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.send_header('Cache-Control', 'public, max-age=30')
            self.end_headers()
            self.wfile.write(body)
        except ValueError as e:
            # Deliberate validation / not-yet-published messages: safe to return.
            self.send_response(400)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            self.wfile.write(json.dumps({'success': False, 'error': str(e)}).encode())
        except Exception:
            # Upstream/network failures can carry internal URLs and paths —
            # log server-side, tell the client only that the fetch failed.
            traceback.print_exc()
            self.send_response(502)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            self.wfile.write(json.dumps({'success': False, 'error': 'upstream fetch failed'}).encode())
