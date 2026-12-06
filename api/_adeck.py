from http.server import BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs
import urllib.request
import datetime
import gzip
import io
import json
import re
import zipfile
import traceback

# NHC ATCF "a-deck" model guidance proxy. ftp.nhc.noaa.gov sends no CORS
# headers, so the browser can't fetch these directly. Two modes:
#   ?list=1      -> JSON list of active systems (current-year a-decks with a
#                   recent Last-Modified in the aid_public Apache index)
#   ?id=al912026 -> the storm's a-deck trimmed and slimmed to the latest 6
#                   forecast cycles (full-season decks exceed 1 MB; see
#                   fetch_adeck for how 6 cycles still costs less than the
#                   3 unslimmed ones did)

AID_PUBLIC = 'https://ftp.nhc.noaa.gov/atcf/aid_public/'
ACTIVE_WINDOW_HOURS = 96


def _fetch(url, timeout=20):
    req = urllib.request.Request(url, headers={'User-Agent': 'FXNet-VercelProxy/1.0'})
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return response.read()


def list_storms():
    """Parse the aid_public index for current-year al/ep/cp decks with a
    recent modification time — i.e. systems models are actively tracking."""
    html = _fetch(AID_PUBLIC).decode('utf-8', errors='replace')
    year = datetime.datetime.utcnow().year
    cutoff = datetime.datetime.utcnow() - datetime.timedelta(hours=ACTIVE_WINDOW_HOURS)
    storms = []
    # Index rows look like: <a href="aal912026.dat.gz">…</a>   2026-07-18 18:53   10K
    for m in re.finditer(
            r'href="a((al|ep|cp)(\d{2})(\d{4}))\.dat\.gz"[^>]*>[^<]*</a>\s*(\d{4}-\d{2}-\d{2} \d{2}:\d{2})',
            html):
        sid, basin, num, yr, mtime = m.group(1), m.group(2), m.group(3), m.group(4), m.group(5)
        # Early January still has last season's late storms (and a December
        # system can run into the new year), so accept both years.
        if int(yr) not in (year, year - 1):
            continue
        try:
            mod = datetime.datetime.strptime(mtime.strip(), '%Y-%m-%d %H:%M')
        except ValueError:
            continue
        if mod < cutoff:
            continue
        storms.append({
            'id': sid,
            'basin': basin.upper(),
            'num': int(num),
            'invest': int(num) >= 90,
            'modified': mod.strftime('%Y-%m-%dT%H:%MZ')
        })
    storms.sort(key=lambda s: (s['basin'], s['num']))
    # Best-track position for every system — used to associate Hurricane Hunter
    # recon flights with the storm they're flying, and for the graduated-invest
    # check below. b-decks are small plain-text files.
    for s in storms:
        pos = _latest_pos(s['id'])
        s['lat'] = pos[0] if pos else None
        s['lon'] = pos[1] if pos else None
    _mark_graduated(storms)
    return storms


def _latest_pos(sid):
    """(lat, lon) of a storm's newest best-track fix, or None."""
    try:
        txt = _fetch(f'https://ftp.nhc.noaa.gov/atcf/btk/b{sid}.dat', timeout=10).decode('utf-8', errors='replace')
        for ln in reversed(txt.splitlines()):
            p = ln.split(',')
            if len(p) > 7 and p[4].strip() == 'BEST':
                la, lo = p[6].strip(), p[7].strip()
                lat = int(la[:-1]) / 10 * (-1 if la.endswith('S') else 1)
                lon = int(lo[:-1]) / 10 * (-1 if lo.endswith('W') else 1)
                return (lat, lon)
    except Exception:
        return None
    return None


def _mark_graduated(storms):
    """Flag an invest as graduated when a numbered storm in the same basin sits
    on top of it (invest AL91 upgraded to TD AL02 → both files linger). Uses the
    lat/lon already resolved for each system in list_storms()."""
    for basin in {s['basin'] for s in storms}:
        grp = [s for s in storms if s['basin'] == basin]
        invests = [s for s in grp if s['invest']]
        numbered = [s for s in grp if not s['invest']]
        if not invests or not numbered:
            continue
        for inv in invests:
            if inv.get('lat') is None:
                continue
            for n in numbered:
                if n.get('lat') is not None and abs(n['lat'] - inv['lat']) < 0.6 and abs(n['lon'] - inv['lon']) < 0.6:
                    inv['graduated_to'] = n['id']
                    break


def fetch_btk(sid):
    """Return the b-deck (best track) text — the storm's analyzed life history,
    updated with every advisory. Small file, not gzipped."""
    if not re.fullmatch(r'(al|ep|cp)\d{6}', sid):
        raise ValueError('bad storm id')
    return _fetch(f'https://ftp.nhc.noaa.gov/atcf/btk/b{sid}.dat').decode('utf-8', errors='replace')


def fetch_rip(sid):
    """Return the newest CIRA rapid-intensification / decapitation guidance
    (ripastbl) for one storm. Filenames are timestamped by synoptic cycle;
    directory listing is disabled, so probe recent 6-hourly cycles."""
    if not re.fullmatch(r'(al|ep|cp)\d{6}', sid):
        raise ValueError('bad storm id')
    stormdir = f'{sid[4:8]}{sid[:2]}{sid[2:4]}'   # al022026 -> 2026al02
    base = datetime.datetime.utcnow().replace(minute=0, second=0, microsecond=0)
    base -= datetime.timedelta(hours=base.hour % 6)
    for k in range(6):   # newest cycle first, ~30 h back
        stamp = (base - datetime.timedelta(hours=6 * k)).strftime('%Y%m%d%H%M')
        url = (f'https://rammb-data.cira.colostate.edu/tc_realtime/products/'
               f'storms/{stormdir}/ripastbl/{stormdir}_ripastbl_{stamp}.txt')
        try:
            return _fetch(url).decode('utf-8', errors='replace')
        except Exception:
            continue
    raise ValueError('no RI guidance for this system yet')


def fetch_ships(sid):
    """Return the newest SHIPS diagnostic text for one storm. NHC files are
    named {YYMMDDHH}{BASIN}{NN}{YY}_ships.txt (e.g. 26071912AL0226_ships.txt);
    list the dir and grab the most recent for this system."""
    if not re.fullmatch(r'(al|ep|cp)\d{6}', sid):
        raise ValueError('bad storm id')
    token = f'{sid[:2].upper()}{sid[2:4]}{sid[6:8]}'   # al022026 -> AL0226
    idx = _fetch('https://ftp.nhc.noaa.gov/atcf/stext/').decode('utf-8', errors='replace')
    files = re.findall(rf'(\d{{8}}{token}_ships\.txt)', idx)
    if not files:
        raise ValueError('no SHIPS diagnostics for this system yet')
    newest = sorted(set(files))[-1]
    return _fetch(f'https://ftp.nhc.noaa.gov/atcf/stext/{newest}').decode('utf-8', errors='replace')


def fetch_nhc():
    """Proxy NHC's CurrentStorms.json (no CORS) into a compact index of active
    systems that have live public products. Each storm carries its AWIPS bin
    (e.g. AT2) — the rotating 1-5 slot that maps to the product PILs
    (TCPAT2/TCDAT2/TCMAT2/PWSAT2) — plus per-product advisory number and issue
    time for freshness. The bin slot can't be derived from the annual storm
    number (it recycles across the season), so this index is authoritative."""
    raw = _fetch('https://www.nhc.noaa.gov/CurrentStorms.json').decode('utf-8', errors='replace')
    data = json.loads(raw)
    keys = {'tcp': 'publicAdvisory', 'tcd': 'forecastDiscussion',
            'tcm': 'forecastAdvisory', 'pws': 'windSpeedProbabilities'}
    out = []
    for s in data.get('activeStorms', []):
        bin_ = (s.get('binNumber') or '').strip().upper()
        if not re.fullmatch(r'(AT|EP|CP)\d', bin_):
            continue   # only basins with browser-fetchable AFOS PILs
        products = {}
        for short, key in keys.items():
            p = s.get(key) or {}
            if p.get('url'):
                products[short] = {'adv': p.get('advNum', ''), 'issued': p.get('issuance', '')}
        out.append({
            'id': (s.get('id') or '').lower(),
            'bin': bin_,
            'name': s.get('name', ''),
            'class': s.get('classification', ''),
            'lat': s.get('latitudeNumeric'),
            'lon': s.get('longitudeNumeric'),
            'products': products,
        })
    return {'storms': out}


def fetch_gis():
    """Fetch NHC's own advisory graphics (cone / forecast track / watches) for
    every active storm and hand back the raw KML.

    NOAA's tropical MapServer only re-serves these and its ingest can stall for
    a day at a time, so the app fails over to this. nhc.noaa.gov does send
    'Access-Control-Allow-Origin: *' here and the browser normally fetches the
    KMZs itself; this route is the backstop for when it can't. Unzipping is all
    that happens server-side — KML parsing stays in the client so there is only
    one copy of it."""
    index = _fetch('https://www.nhc.noaa.gov/gis/kml/nhc_active.kml').decode('utf-8', errors='replace')
    urls = [u for u in re.findall(r'<href>\s*([^<]+?)\s*</href>', index)
            if re.search(r'storm_graphics/api/[^/]+adv_(CONE|TRACK|WW)\.kmz$', u, re.I)]
    # Only NHC's own graphics, and fetched in parallel: up to 24 sequential
    # 20 s reads could run far past the function's time limit.
    urls = [u for u in urls if u.startswith('https://www.nhc.noaa.gov/')][:24]

    def one(url):
        kind = re.search(r'adv_(CONE|TRACK|WW)\.kmz$', url, re.I).group(1).upper()
        req = urllib.request.Request(url, headers={'User-Agent': 'FXNet-VercelProxy/1.0'})
        try:
            with urllib.request.urlopen(req, timeout=12) as response:
                blob = response.read()
                modified = response.headers.get('Last-Modified', '')
            with zipfile.ZipFile(io.BytesIO(blob)) as z:
                name = next((n for n in z.namelist() if n.lower().endswith('.kml')), None)
                if not name:
                    return None
                kml = z.read(name).decode('utf-8', errors='replace')
        except Exception:
            return None
        return {'kind': kind, 'url': url, 'modified': modified, 'kml': kml}

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(8) as ex:
        products = [p for p in ex.map(one, urls) if p]
    if not products:
        raise ValueError('no active storm graphics')
    return {'products': products}


def fetch_ofcl(sid):
    """Return every OFCL (NHC official forecast) row across ALL cycles in the
    a-deck — the run-to-run history of the forecast track. OFCL is ~10 rows per
    advisory, so the full-season set is still small."""
    if not re.fullmatch(r'(al|ep|cp)\d{6}', sid):
        raise ValueError('bad storm id')
    raw = gzip.decompress(_fetch(f'{AID_PUBLIC}a{sid}.dat.gz'))
    lines = raw.decode('utf-8', errors='replace').splitlines()
    out = [ln for ln in lines if len(ln.split(',')) > 4 and ln.split(',')[4].strip() == 'OFCL']
    return '\n'.join(out)


def fetch_adeck(sid):
    """Return the a-deck text for one storm, trimmed to the latest 6 cycles.

    Six rather than three so a model whose freshest run is a degenerate tau-0
    stub can still fall back to a cycle that holds a drawable track (GraphCast
    does this routinely once its tracker starts losing a weak system). Three
    slimming passes keep the payload SMALLER than the old 3-cycle one:

      * only the 34-kt wind-radii row per (tech, tau) survives - the 50/64-kt
        rows repeat the position and intensity the client actually reads, and
        it already discards them
      * only the first 10 comma fields, which is everything parseAdeckText
        looks at (dtg, tech, tau, lat, lon, vmax, mslp)
      * GEFS members (AP01-AP30 / AC00) only in the newest 3 cycles - EPS mode
        plots each member's latest run, and they are the bulk of a deck
    """
    if not re.fullmatch(r'(al|ep|cp)\d{6}', sid):
        raise ValueError('bad storm id')
    raw = gzip.decompress(_fetch(f'{AID_PUBLIC}a{sid}.dat.gz'))
    lines = raw.decode('utf-8', errors='replace').splitlines()
    dtgs = set()
    for ln in lines:
        parts = ln.split(',')
        if len(parts) > 2:
            dtg = parts[2].strip()
            if len(dtg) == 10 and dtg.isdigit():
                dtgs.add(dtg)
    ordered = sorted(dtgs)
    keep = set(ordered[-6:])
    members_from = ordered[-3:][0] if len(ordered) >= 3 else ''
    out = []
    for ln in lines:
        parts = ln.split(',')
        if len(parts) < 10:
            continue
        dtg = parts[2].strip()
        if dtg not in keep:
            continue
        tech = parts[4].strip()
        if dtg < members_from and (tech == 'AC00' or re.fullmatch(r'AP\d{2}', tech)):
            continue
        rad = parts[11].strip() if len(parts) > 11 else ''
        if rad not in ('', '0', '34'):
            continue
        out.append(','.join(p.strip() for p in parts[:10]))
    return '\n'.join(out)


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
            q = parse_qs(urlparse(self.path).query)
            if q.get('list', [''])[0]:
                body = json.dumps({'storms': list_storms()}).encode()
                ctype = 'application/json'
            elif q.get('nhc', [''])[0]:
                body = json.dumps(fetch_nhc()).encode()
                ctype = 'application/json'
            elif q.get('gis', [''])[0]:
                body = json.dumps(fetch_gis()).encode()
                ctype = 'application/json'
            elif q.get('btk', [''])[0]:
                body = fetch_btk(q.get('btk', [''])[0].lower()).encode()
                ctype = 'text/plain'
            elif q.get('ships', [''])[0]:
                body = fetch_ships(q.get('ships', [''])[0].lower()).encode()
                ctype = 'text/plain'
            elif q.get('rip', [''])[0]:
                body = fetch_rip(q.get('rip', [''])[0].lower()).encode()
                ctype = 'text/plain'
            elif q.get('fcst', [''])[0]:
                body = fetch_ofcl(q.get('fcst', [''])[0].lower()).encode()
                ctype = 'text/plain'
            else:
                sid = q.get('id', [''])[0].lower()
                body = fetch_adeck(sid).encode()
                ctype = 'text/plain'
            self.send_response(200)
            self.send_header('Content-Type', ctype)
            self.send_header('Access-Control-Allow-Origin', '*')
            self.send_header('Cache-Control', 'public, max-age=300')
            self.end_headers()
            self.wfile.write(body)
        except ValueError as e:
            # Deliberate validation / not-yet-published messages: safe to return.
            self.send_response(400)
            self.send_header('Content-Type', 'text/plain')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            self.wfile.write(str(e).encode())
        except Exception:
            # Upstream/network failures can carry internal URLs and paths —
            # log server-side, tell the client only that the fetch failed.
            traceback.print_exc()
            self.send_response(502)
            self.send_header('Content-Type', 'text/plain')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            self.wfile.write(b'upstream fetch failed')
