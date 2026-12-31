// Daily feed check. Tests every upstream source the way a visitor's browser
// does, and checks how old the data is, because the failures that hurt this
// app all looked healthy from a server:
//   - IEM moved hosts: the redirect had no CORS header, so browsers dropped it
//     while curl and Python followed it.
//   - SPC moved the Day 4-8 files and left the old ones answering 200, frozen.
//   - AirNow and MODIS answered HTTP 200 with an {"error"} body.
//
//   node scripts/feed-check.mjs                 run, print a table, exit 0
//   node scripts/feed-check.mjs --json out.json also write the results
//   RETRY_WAITS=0 node scripts/feed-check.mjs   comma-separated seconds between
//                                               attempts (default 45,90)
// .github/workflows/feed-check.yml runs it and scripts/feed-issue.mjs turns the
// result into one GitHub issue. No dependencies; Node 22.
import { writeFileSync } from 'node:fs';
import { pathToFileURL } from 'node:url';

export const SITE = 'https://fx-net-next-gen.vercel.app';
const IEM = 'https://iem.weather.im';
const NOAA_MAPS = 'https://mapservices.weather.noaa.gov';
const OPENGEO = 'https://opengeo.ncep.noaa.gov/geoserver';
const NOWCOAST = 'https://nowcoast.noaa.gov/geoserver';
const FIRMS = 'https://services9.arcgis.com/RHVPKKiFTONKtxq3/arcgis/rest/services';
const AIRNOW = 'https://services.arcgis.com/cJ9YHowT8TU7DUyn/arcgis/rest/services';
const H = 3600e3;

// ── Pure helpers (unit-tested) ──────────────────────────────────────────────

// Why a browser would refuse this response, or null. `hops` is every response
// in the redirect chain: each one needs its own CORS header, not just the last.
export function corsProblem(hops, origin) {
    for (const h of hops) {
        const allow = h.allowOrigin;
        if (allow === '*' || allow === origin) continue;
        const what = h.status >= 300 && h.status < 400 ? `redirect to ${h.location || '?'}` : 'response';
        return `browser would block it: ${what} has ${allow ? `CORS origin ${allow}` : 'no CORS header'}`;
    }
    return null;
}

// ArcGIS and some gateways report failure inside an HTTP 200.
export function bodyError(j) {
    if (!j || typeof j !== 'object') return 'empty JSON body';
    if (j.error) return `HTTP 200 with an error body: ${String(j.error.message || j.error).slice(0, 120)}`;
    if (j.success === false) return `HTTP 200 with success:false: ${String(j.message || '').slice(0, 120)}`;
    return null;
}

// Newest of a list of ISO strings / epoch ms; NaN when none parse.
export function newest(times) {
    const ms = times.map(t => typeof t === 'number' ? t : toMs(t)).filter(Number.isFinite);
    return ms.length ? Math.max(...ms) : NaN;
}

// Every source here is UTC; a stamp without a zone must not be read as local.
export function toMs(s) {
    if (!s) return NaN;
    let t = String(s).trim().replace(' ', 'T');
    if (!/(Z|[+-]\d{2}:?\d{2})$/.test(t)) t += 'Z';
    return Date.parse(t);
}

export function wmsDefaultTime(xml) {
    const m = xml.match(/<Dimension[^>]*name="time"[^>]*default="([^"]+)"/);
    return m ? toMs(m[1]) : NaN;
}

// "VALID 123115Z" → ms. Tries this year and its neighbours and keeps the one
// nearest to now, so New Year needs no special case.
export function codedValid(text, now = Date.now()) {
    const m = text.match(/^\s*VALID\s+(\d{2})(\d{2})(\d{2})Z/m);
    if (!m) return NaN;
    const y = new Date(now).getUTCFullYear();
    return [y - 1, y, y + 1].map(yr => Date.UTC(yr, m[1] - 1, +m[2], +m[3]))
        .sort((a, b) => Math.abs(a - now) - Math.abs(b - now))[0];
}

// HMS smoke stamps are year + day-of-year + time: "2026365 1300".
export function julianMs(s) {
    const m = String(s || '').match(/^(\d{4})(\d{3})\s+(\d{2})(\d{2})$/);
    return m ? Date.UTC(+m[1], 0, +m[2], +m[3], +m[4]) : NaN;
}

// maxAgeH null = no age test (event-driven products: old can be correct).
export function verdict({ time, maxAgeH }, now = Date.now()) {
    if (maxAgeH == null) return { ok: true };
    if (!Number.isFinite(time)) return { ok: false, why: 'no readable data time' };
    const ageH = (now - time) / H;
    if (ageH > maxAgeH) return { ok: false, ageH, why: `data is ${fmtAge(ageH)} old (limit ${fmtAge(maxAgeH)})` };
    return { ok: true, ageH };
}

export function fmtAge(h) {
    if (h < 0) return 'valid ahead';
    if (h < 2) return `${Math.round(h * 60)} min`;
    return h < 72 ? `${Math.round(h)} h` : `${Math.round(h / 24)} days`;
}

// Most recent 00Z/12Z balloon launch that has had time to arrive.
export function lastSounding(now = Date.now()) {
    const t = now - 4 * H;
    return new Date(t - (t % (12 * H))).toISOString().slice(0, 16) + 'Z';
}

// ── Fetching like a browser ─────────────────────────────────────────────────

async function get(url, { cors = true, timeout = 30000 } = {}) {
    const signal = AbortSignal.timeout(timeout);
    const headers = { Origin: SITE, 'User-Agent': 'Mozilla/5.0 (compatible; feed-check/1.0)' };
    const hops = [];
    let res, at = url;
    for (let i = 0; i < 6; i++) {
        // No cache option: it would add "Cache-Control: no-cache", which the app
        // mostly does not send and which makes nhc.noaa.gov omit its CORS header.
        res = await fetch(at, { headers, redirect: 'manual', signal });
        const location = res.headers.get('location');
        hops.push({ status: res.status, allowOrigin: res.headers.get('access-control-allow-origin'), location });
        if (res.status < 300 || res.status >= 400 || !location) break;
        at = new URL(location, at).href;
    }
    if (cors) { const p = corsProblem(hops, SITE); if (p && res.status < 400) throw new Error(p); }
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    return res;
}
const text = async (u, o) => (await get(u, o)).text();
const json = async (u, o) => {
    const t = await text(u, o);
    let j; try { j = JSON.parse(t); } catch { throw new Error(`not JSON: ${t.slice(0, 60).replace(/\s+/g, ' ')}`); }
    const e = bodyError(j);
    if (e) throw new Error(e);
    return j;
};
// WMS servers answer errors as 200 + XML, so the type matters, not the status.
const image = async (u, o) => {
    const r = await get(u, o);
    const type = r.headers.get('content-type') || '';
    const bytes = (await r.arrayBuffer()).byteLength;
    if (!type.startsWith('image/') || !bytes) throw new Error(`expected an image, got ${type || 'no type'} (${bytes} bytes)`);
    return toHttpMs(r.headers.get('last-modified'));
};
const toHttpMs = s => s ? Date.parse(s) : NaN;
// One radar or airport being down is not a broken feed: take the freshest.
const anyOf = async jobs => {
    const r = await Promise.allSettled(jobs);
    const ok = r.filter(x => x.status === 'fulfilled').map(x => x.value).filter(Number.isFinite);
    if (ok.length) return Math.max(...ok);
    const bad = r.find(x => x.status === 'rejected');
    if (bad) throw bad.reason;
    return NaN;
};
const need = (list, what) => { if (!Array.isArray(list) || !list.length) throw new Error(`no ${what} returned`); return list; };
const api = (p, o) => json(`${SITE}/api/${p}`, { cors: false, ...o });
const newestRow = async (service, field) => {
    const j = await json(`${service}/query?where=1%3D1&outFields=${field}&orderByFields=${field}+DESC&resultRecordCount=1&returnGeometry=false&f=json`);
    return newest(need(j.features, 'records').map(f => f.attributes[field]));
};
const reachable = service => json(`${service}?f=json`).then(() => NaN);
const caps = async u => wmsDefaultTime(await text(u));
const BOX = '-10200000,3500000,-9700000,4000000';
const wms = (base, layer, v = '1.1.1') => image(`${base}?service=WMS&version=${v}&request=GetMap&layers=${layer}&format=image/png&transparent=true&styles=&${v === '1.3.0' ? 'crs' : 'srs'}=EPSG:3857&width=256&height=256&bbox=${BOX}`);
const spc = f => json(`https://www.spc.noaa.gov/products/outlook/${f}.nolyr.geojson`)
    .then(j => newest(need(j.features, 'features').map(x => x.properties.ISSUE_ISO)));
const oldest = async jobs => Math.min(...await Promise.all(jobs));   // NaN wins, on purpose

// ── The feeds ───────────────────────────────────────────────────────────────
// source: text that must appear in the app's own code. tests/feed-check.test.js
// enforces it, so moving a source in app.js without updating this list fails CI
// rather than leaving the check watching an address nobody uses.
// maxAgeH: generous against each product's normal cadence, so one late cycle
// is not an alarm.
export const FEEDS = [
    // Radar, lightning, satellite
    { name: 'NEXRAD single-site radar', source: 'opengeo.ncep.noaa.gov/geoserver/${ws}/ows', maxAgeH: 1,
      run: () => anyOf(['kdgx', 'kfws', 'ktlx'].map(s => caps(`${OPENGEO}/${s}/ows?service=wms&version=1.3.0&request=GetCapabilities`))) },
    { name: 'MRMS national mosaic', source: 'geoserver/conus/conus_bref_qcd/ows', maxAgeH: 1,
      run: () => caps(`${OPENGEO}/conus/conus_bref_qcd/ows?service=wms&version=1.3.0&request=GetCapabilities`) },
    { name: 'MRMS echo tops', source: 'geoserver/conus/conus_neet_v18/ows', maxAgeH: 1,
      run: () => caps(`${OPENGEO}/conus/conus_neet_v18/ows?service=wms&version=1.3.0&request=GetCapabilities`) },
    { name: 'NLDN lightning density', source: 'lightning_detection/ldn_lightning_strike_density/ows', maxAgeH: 2,
      run: () => caps(`${NOWCOAST}/lightning_detection/ldn_lightning_strike_density/ows?SERVICE=WMS&VERSION=1.3.0&REQUEST=GetCapabilities`) },
    { name: 'nowCOAST satellite', source: 'nowcoast.noaa.gov/geoserver/satellite/wms', maxAgeH: 4,
      run: () => caps(`${NOWCOAST}/satellite/wms?SERVICE=WMS&VERSION=1.3.0&REQUEST=GetCapabilities`) },
    { name: 'GOES satellite times (IEM)', source: '/data/gis/images/GOES/', maxAgeH: 2,
      run: () => json(`${IEM}/data/gis/images/GOES/conus/channel13/GOES-19_C13.json`).then(j => toMs(j.meta.valid)) },
    { name: 'GOES satellite tiles (IEM)', source: '/cache/tile.py/1.0.0/goes_', maxAgeH: null,
      run: () => image(`${IEM}/cache/tile.py/1.0.0/goes_east_conus_ch13/5/8/13.png`) },
    { name: 'NASA GIBS satellite times', source: '/api/gibs-times', maxAgeH: 4,
      run: () => api('gibs-times?layer=GOES-East_ABI_GeoColor').then(j => newest(need(j.times, 'frame times'))) },
    { name: 'NASA GIBS satellite tiles', source: 'gibs.earthdata.nasa.gov/wmts/epsg3857/best', maxAgeH: null,
      run: () => image('https://gibs.earthdata.nasa.gov/wmts/epsg3857/best/GOES-East_ABI_GeoColor/default/default/GoogleMapsCompatible_Level7/4/6/4.png') },
    { name: 'Dual-pol and Level III radar', source: '/api/radar-l3', maxAgeH: 1,
      run: () => anyOf(['DGX', 'FWS', 'TLX'].map(s => api(`radar-l3?station=${s}&product=N0C`, { timeout: 45000 })
          .then(j => toMs((j.meta || j).time || (j.metadata || {}).time)))) },
    { name: 'MRMS rainfall totals', source: '/data/gis/images/4326/mrms/p', maxAgeH: 5,
      run: () => json(`${IEM}/data/gis/images/4326/mrms/p1h.json`).then(j => toMs(j.meta.end_valid)) },
    { name: 'MRMS rainfall images', source: '/cgi-bin/wms/us/mrms_nn.cgi', maxAgeH: null,
      run: () => wms(`${IEM}/cgi-bin/wms/us/mrms_nn.cgi`, 'mrms_p24h') },
    { name: 'ProbSevere', source: '/api/probsevere', maxAgeH: 2,
      run: () => api('probsevere').then(j => {
          const m = String(j.validTime).match(/^(\d{4})(\d\d)(\d\d)_(\d\d)(\d\d)/);
          return m ? Date.UTC(m[1], m[2] - 1, m[3], m[4], m[5]) : NaN;
      }) },

    // Warnings, observations, reports
    { name: 'NWS active alerts', source: 'api.weather.gov/alerts/active?status=actual', maxAgeH: 6,
      run: () => json('https://api.weather.gov/alerts/active?status=actual').then(j => newest(need(j.features, 'alerts').map(f => f.properties.sent))) },
    { name: 'Warning map images', source: '/eventdriven/services/WWA/watch_warn_adv/MapServer/WMSServer', maxAgeH: null,
      run: () => wms(`${NOAA_MAPS}/eventdriven/services/WWA/watch_warn_adv/MapServer/WMSServer`, '0') },
    { name: 'Watches', source: '/eventdriven/rest/services/WWA/watch_warn_adv/MapServer/1/query', maxAgeH: null,
      run: () => reachable(`${NOAA_MAPS}/eventdriven/rest/services/WWA/watch_warn_adv/MapServer/1`) },
    { name: 'NWS text products', source: 'api.weather.gov/products?type=', maxAgeH: 24,
      run: () => json('https://api.weather.gov/products?type=AFD&office=KJAN&limit=5').then(j => newest(need(j['@graph'], 'products').map(p => p.issuanceTime))) },
    { name: 'METAR observations', source: '/api/1/currents.geojson', maxAgeH: 3,
      run: () => json(`${IEM}/api/1/currents.geojson?network=MS_ASOS`).then(j => newest(need(j.features, 'stations').map(f => f.properties.utc_valid))) },
    { name: 'Local storm reports', source: '/geojson/lsr.geojson', maxAgeH: 24,
      run: () => { const f = ms => new Date(ms).toISOString().slice(0, 16).replace(/[-:T]/g, ''), n = Date.now();
          return json(`${IEM}/geojson/lsr.geojson?sts=${f(n - 24 * H)}&ets=${f(n)}&wfos=`).then(j => newest(need(j.features, 'reports').map(x => x.properties.valid))); } },
    { name: 'Storm attributes (SCIT)', source: '/geojson/nexrad_attr', maxAgeH: null,
      run: () => json(`${IEM}/geojson/nexrad_attr.py`).then(j => { if (!Array.isArray(j.features)) throw new Error('no feature list'); }) },
    { name: 'Buoys (NDBC)', source: '/api/ndbc', maxAgeH: 4,
      run: () => text(`${SITE}/api/ndbc`, { cors: false }).then(t => newest([...t.matchAll(/^\S+\s+-?[\d.]+\s+-?[\d.]+\s+(\d{4}) (\d\d) (\d\d) (\d\d) (\d\d)/gm)].map(m => Date.UTC(m[1], m[2] - 1, m[3], m[4], m[5])))) },
    { name: 'River gauges', source: '/eventdriven/rest/services/water/riv_gauges/MapServer/0/query', maxAgeH: 6,
      run: () => newestRow(`${NOAA_MAPS}/eventdriven/rest/services/water/riv_gauges/MapServer/0`, 'idp_filedate') },
    { name: 'River gauge details (NWPS)', source: 'api.water.noaa.gov/nwps/v1/gauges/', maxAgeH: 24,
      run: () => json('https://api.water.noaa.gov/nwps/v1/gauges/VCKM6').then(j => toMs(j.status.observed.validTime)) },
    { name: 'AFOS text (recon, bulletins)', source: '/cgi-bin/afos/retrieve.py', maxAgeH: null,
      run: () => text(`${IEM}/cgi-bin/afos/retrieve.py?pil=AFDJAN&fmt=text&limit=1`).then(t => { if (t.startsWith('ERROR') || t.length < 500) throw new Error('no bulletin text'); }) },
    { name: 'Station lookup', source: '/api/1/station/', maxAgeH: null,
      run: () => json(`${IEM}/api/1/station/GPT.json`).then(j => { need(j.data, 'station'); }) },

    // Outlooks and discussions
    { name: 'SPC Day 1 outlook', source: 'outlook/day${day}otlk_cat.nolyr.geojson', maxAgeH: 14, run: () => spc('day1otlk_cat') },
    { name: 'SPC Day 2-3 outlooks', source: 'outlook/day${day}otlk_cat.nolyr.geojson', maxAgeH: 30,
      run: () => oldest([spc('day2otlk_cat'), spc('day3otlk_cat')]) },
    { name: 'SPC Day 1 hazard probabilities', source: 'outlook/day${day}otlk_${hazard}.nolyr.geojson', maxAgeH: 14,
      run: () => oldest(['torn', 'wind', 'hail'].map(h => spc(`day1otlk_${h}`))) },
    { name: 'SPC Day 4-8 outlook', source: 'outlook/day${d}otlk_prob.nolyr.geojson', maxAgeH: 30,
      run: () => oldest([4, 5, 6, 7, 8].map(d => spc(`day${d}otlk_prob`))) },
    { name: 'SPC mesoscale discussions', source: 'outlooks/spc_mesoscale_discussion/MapServer/0', maxAgeH: null,
      run: () => reachable(`${NOAA_MAPS}/vector/rest/services/outlooks/spc_mesoscale_discussion/MapServer/0`) },
    { name: 'SPC mesoanalysis images', source: 'www.spc.noaa.gov/exper/mesoanalysis/', maxAgeH: 4,
      run: () => image('https://www.spc.noaa.gov/exper/mesoanalysis/s19/pmsl/pmsl.gif', { cors: false }) },
    { name: 'SPC fire weather Day 1', source: '/api/spc-fire-wx', maxAgeH: 24, run: () => api('spc-fire-wx?day=1').then(j => toMs(j.issued)) },
    { name: 'SPC fire weather Day 3-8', source: '/api/spc-fire-wx', maxAgeH: 40, run: () => api('spc-fire-wx?day=4').then(j => toMs(j.issued)) },
    { name: 'WPC excessive rainfall', source: '/api/wpc-ero', maxAgeH: 24, run: () => api('wpc-ero?day=1').then(j => toMs(j.issued)) },
    { name: 'WPC precipitation discussions', source: '/api/wpc-mpd', maxAgeH: null,
      run: () => api('wpc-mpd').then(j => { if (!Array.isArray(j.features)) throw new Error('no feature list'); }) },
    { name: 'WPC rainfall forecast (QPF)', source: 'precip/wpc_qpf/MapServer/', maxAgeH: 24,
      run: () => json(`${NOAA_MAPS}/vector/rest/services/precip/wpc_qpf/MapServer/1/query?where=1%3D1&outFields=issue_time&returnGeometry=false&resultRecordCount=1&f=json`)
          .then(j => toMs(need(j.features, 'forecast')[0].attributes.issue_time)) },
    { name: 'WPC fronts', source: '/api/wpc-coded-fronts', maxAgeH: 10, run: () => text(`${SITE}/api/wpc-coded-fronts`, { cors: false }).then(t => codedValid(t)) },
    { name: 'WPC isobars', source: '/api/wpc-isobars', maxAgeH: 10, run: () => get(`${SITE}/api/wpc-isobars`, { cors: false }).then(r => toHttpMs(r.headers.get('last-modified'))) },
    { name: 'CPC outlooks', source: 'outlooks/cpc_6_10_day_outlk/MapServer', maxAgeH: 96,
      run: () => newestRow(`${NOAA_MAPS}/vector/rest/services/outlooks/cpc_6_10_day_outlk/MapServer/0`, 'idp_filedate') },
    { name: 'NDFD forecast temperature', source: '/raster/services/NDFD/NDFD_temp/MapServer/WMSServer', maxAgeH: null,
      run: () => wms(`${NOAA_MAPS}/raster/services/NDFD/NDFD_temp/MapServer/WMSServer`, '1') },
    { name: 'Drought Monitor', source: '/api/drought-monitor', maxAgeH: 14 * 24, run: () => api('drought-monitor').then(j => toMs(`${j.valid}T00:00`)) },

    // Aviation
    { name: 'TAFs', source: '/api/taf', maxAgeH: 8, run: () => api('taf').then(j => newest(need(j.features, 'TAFs').map(f => f.properties.issueTime))) },
    { name: 'PIREPs', source: '/api/pirep', maxAgeH: 4, run: () => api('pirep').then(j => newest(need(j.features, 'reports').map(f => f.properties.receiptTime || f.properties.obsTime))) },
    { name: 'G-AIRMETs', source: '/api/gairmet', maxAgeH: 12, run: () => api('gairmet').then(j => newest(need(j.features, 'G-AIRMETs').map(f => f.properties.issueTime))) },
    { name: 'SIGMETs and center advisories', source: '/api/airsigmet', maxAgeH: null,
      run: () => Promise.all(['airsigmet', 'cwa'].map(p => api(p).then(j => { if (!Array.isArray(j.features)) throw new Error(`${p}: no feature list`); }))) },

    // Fire, smoke, air quality
    { name: 'VIIRS fire detections', source: 'Satellite_VIIRS_Thermal_Hotspots_and_Fire_Activity/FeatureServer/0', maxAgeH: 24,
      run: () => newestRow(`${FIRMS}/Satellite_VIIRS_Thermal_Hotspots_and_Fire_Activity/FeatureServer/0`, 'acq_time') },
    { name: 'MODIS fire detections', source: 'MODIS_Thermal_v1/FeatureServer/0', maxAgeH: 36,
      run: () => newestRow(`${FIRMS}/MODIS_Thermal_v1/FeatureServer/0`, 'ACQ_DATE') },
    { name: 'HMS smoke', source: 'NOAA_Satellite_Smoke_Detection_(v1)/FeatureServer/0', maxAgeH: 72,
      run: () => json('https://services2.arcgis.com/C8EMgrsFcRFL6LrL/arcgis/rest/services/NOAA_Satellite_Smoke_Detection_(v1)/FeatureServer/0/query?where=1%3D1&outFields=Start&returnGeometry=false&f=json')
          .then(j => newest(need(j.features, 'plumes').map(f => julianMs(f.attributes.Start)))) },
    { name: 'AirNow monitors', source: 'Air_Now_Monitor_Data_Public/FeatureServer/0', maxAgeH: 6,
      run: () => newestRow(`${AIRNOW}/Air_Now_Monitor_Data_Public/FeatureServer/0`, 'ValidTime') },
    { name: 'AirNow forecast', source: 'AirNow_National_Air_Quality_Index_(AQI)_Forecast/FeatureServer', maxAgeH: null,
      run: () => reachable(`${AIRNOW}/AirNow_National_Air_Quality_Index_(AQI)_Forecast/FeatureServer`) },

    // Tropical and coastal
    { name: 'NHC active storms', source: 'www.nhc.noaa.gov/gis/kml/nhc_active.kml', maxAgeH: 24,
      run: () => get('https://www.nhc.noaa.gov/gis/kml/nhc_active.kml').then(r => toHttpMs(r.headers.get('last-modified'))) },
    { name: 'NHC map service', source: 'tropical/NHC_tropical_weather_summary/MapServer', maxAgeH: null,
      run: () => reachable(`${NOAA_MAPS}/tropical/rest/services/tropical/NHC_tropical_weather_summary/MapServer`) },
    { name: 'NHC model guidance', source: '/api/adeck?list=1', maxAgeH: null,
      run: () => Promise.all(['list', 'nhc'].map(q => api(`adeck?${q}=1`).then(j => { if (!Array.isArray(j.storms)) throw new Error('no storm list'); }))) },
    { name: 'Tide gauge summary', source: '/api/tides-latest', maxAgeH: 6,
      run: () => get(`${SITE}/api/tides-latest`, { cors: false }).then(r => toHttpMs(r.headers.get('last-modified'))) },
    { name: 'Tide gauge readings (CO-OPS)', source: 'api.tidesandcurrents.noaa.gov', maxAgeH: 6,
      run: () => anyOf(['8747437', '8761724', '8735180'].map(s => json(`https://api.tidesandcurrents.noaa.gov/api/prod/datagetter?station=${s}&product=water_level&date=latest&datum=MLLW&units=english&time_zone=gmt&format=json`)
          .then(j => toMs(need(j.data, 'readings')[0].t)))) },

    // Models and soundings
    { name: 'GFS MOS', source: '/api/1/mos.json', maxAgeH: 24,
      run: () => json(`${IEM}/api/1/mos.json?station=KJAN&model=GFS`).then(j => newest(need(j.data, 'MOS rows').map(r => r.runtime_utc))) },
    { name: 'BUFKIT models (Winter)', source: '/api/1/nws/bufkit.json', maxAgeH: null,
      run: () => json(`${IEM}/api/1/nws/bufkit.json?lat=32.32&lon=-90.08&model=GFS`).then(j => { need(j.profiles, 'BUFKIT profiles'); }) },
    { name: 'Observed soundings', source: '/api/raob', maxAgeH: null,
      run: () => anyOf([['KJAN', '72235'], ['KOUN', '72357'], ['KFWD', '72249']].map(([s, w]) =>
          api(`raob?station=${s}&wmo=${w}&ts=${lastSounding()}`, { timeout: 45000 }).then(j => need(j.profile, 'levels').length))) },
    // Late AI runs are labelled in the app itself, so only the core cycles are
    // aged here; the next entry catches any model that stops returning data.
    { name: 'Model run times (GFS, HRRR, ECMWF)', source: 'api.open-meteo.com/data/${m.runDir}/static/meta.json', maxAgeH: 30,
      run: () => oldest(['ncep_gfs013', 'ncep_hrrr_conus', 'ecmwf_ifs025'].map(d => json(`https://api.open-meteo.com/data/${d}/static/meta.json`)
          .then(j => j.last_run_initialisation_time * 1000))) },
    { name: 'Model Comparison forecasts', source: 'api.open-meteo.com/v1/forecast', maxAgeH: null,
      run: () => {
          const models = ['gfs_global', 'gfs_hrrr', 'ncep_rrfs_conus', 'ecmwf_ifs025', 'gem_seamless', 'icon_seamless', 'ecmwf_aifs025_single', 'ncep_aigfs025', 'ncep_hgefs025_ensemble_mean'];
          return json(`https://api.open-meteo.com/v1/forecast?latitude=32.32&longitude=-90.08&hourly=temperature_2m&forecast_days=2&models=${models.join(',')}`).then(j => {
              const empty = models.filter(m => !(j.hourly[`temperature_2m_${m}`] || []).some(v => v != null));
              if (empty.length) throw new Error(`no data for ${empty.join(', ')}`);
          });
      } },
    { name: 'AI ensemble forecasts', source: 'ensemble-api.open-meteo.com/v1/ensemble', maxAgeH: null,
      run: () => json('https://ensemble-api.open-meteo.com/v1/ensemble?latitude=32.32&longitude=-90.08&hourly=temperature_2m&forecast_days=2&models=ecmwf_aifs025_ensemble,ncep_aigefs025').then(j => {
          const keys = Object.keys(j.hourly);
          for (const m of ['ecmwf_aifs025_ensemble', 'ncep_aigefs025'])
              if (!keys.some(k => k.includes(m) && j.hourly[k].some(v => v != null))) throw new Error(`no data for ${m}`);
      }) },

    // Map furniture and place search
    { name: 'County and state lines', source: 'nws_reference_maps/nws_reference_map/MapServer', maxAgeH: null,
      run: () => wms(`${NOAA_MAPS}/static/services/nws_reference_maps/nws_reference_map/MapServer/WMSServer`, '11') },
    { name: 'Basemap labels', source: 'services.arcgisonline.com/ArcGIS/rest/services/Reference/World_Boundaries_and_Places', maxAgeH: null,
      run: () => image('https://services.arcgisonline.com/ArcGIS/rest/services/Reference/World_Boundaries_and_Places/MapServer/tile/5/13/8') },
    { name: 'ZIP search', source: 'api.zippopotam.us/us/', maxAgeH: null,
      run: () => json('https://api.zippopotam.us/us/39201').then(j => { need(j.places, 'places'); }) },
    { name: 'City search', source: 'geocoding-api.open-meteo.com/v1/search', maxAgeH: null,
      run: () => json('https://geocoding-api.open-meteo.com/v1/search?name=Jackson&count=1').then(j => { need(j.results, 'results'); }) }
];

// ── Runner ──────────────────────────────────────────────────────────────────

async function checkOne(feed) {
    const t0 = Date.now();
    try {
        const time = await feed.run();
        return { name: feed.name, ms: Date.now() - t0, time: Number.isFinite(time) && feed.maxAgeH != null ? time : null, ...verdict({ time, maxAgeH: feed.maxAgeH }) };
    } catch (e) {
        const why = e.name === 'TimeoutError' ? 'no answer in time' : (e.cause && e.cause.code) || e.message;
        return { name: feed.name, ms: Date.now() - t0, time: null, ok: false, why: String(why).slice(0, 220) };
    }
}

async function pool(items, size, fn) {
    const out = new Array(items.length);
    let i = 0;
    await Promise.all(Array.from({ length: size }, async () => { while (i < items.length) { const k = i++; out[k] = await fn(items[k]); } }));
    return out;
}

export async function runAll(feeds = FEEDS, waits = [45, 90]) {
    let results = await pool(feeds, 8, checkOne);
    // A feed counts as broken only if it fails every attempt.
    for (const s of waits) {
        const retry = feeds.filter((f, i) => !results[i].ok);
        if (!retry.length) break;
        await new Promise(r => setTimeout(r, s * 1000));
        const again = await pool(retry, 4, checkOne);
        results = results.map(r => again.find(a => a.name === r.name) || r);
    }
    return results;
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
    const waits = (process.env.RETRY_WAITS ?? '45,90').split(',').map(Number).filter(n => n > 0);
    const results = await runAll(FEEDS, waits);
    for (const r of results) console.log(`${r.ok ? 'ok  ' : 'FAIL'} ${r.name.padEnd(38)} ${String(r.ms).padStart(6)} ms  ${r.ok ? (r.ageH != null ? fmtAge(r.ageH) : '') : r.why}`);
    const bad = results.filter(r => !r.ok);
    console.log(`\n${results.length - bad.length} of ${results.length} feeds healthy`);
    const at = process.argv.indexOf('--json');
    if (at > 0) writeFileSync(process.argv[at + 1], JSON.stringify({ checkedAt: new Date().toISOString(), results }, null, 1));
}
