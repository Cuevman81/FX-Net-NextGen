// The daily feed check (scripts/feed-check.mjs, scripts/feed-issue.mjs):
// its judgement, and that it still watches the addresses the app uses.
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const ROOT = path.join(__dirname, '..');
const APP = fs.readFileSync(path.join(ROOT, 'app.js'), 'utf8');
const check = import('../scripts/feed-check.mjs');
const issue = import('../scripts/feed-issue.mjs');
const O = 'https://app.example';

test('a redirect without a CORS header is a failure even when the target is open (IEM, Dec 2026)', async () => {
    const { corsProblem } = await check;
    const moved = { status: 301, allowOrigin: null, location: 'https://new.example/x' };
    const good = { status: 200, allowOrigin: '*' };
    assert.match(corsProblem([moved, good], O), /redirect to https:\/\/new\.example/);
    assert.equal(corsProblem([{ ...moved, allowOrigin: '*' }, good], O), null);
    assert.equal(corsProblem([{ status: 200, allowOrigin: O }], O), null);
    assert.match(corsProblem([{ status: 200, allowOrigin: 'https://other' }], O), /CORS origin https:\/\/other/);
});

test('an error inside HTTP 200 is a failure (AirNow, MODIS)', async () => {
    const { bodyError } = await check;
    assert.match(bodyError({ error: { code: 400, message: 'Invalid query' } }), /Invalid query/);
    assert.match(bodyError({ success: false, message: 'nope' }), /nope/);
    assert.equal(bodyError({ features: [] }), null);
});

test('frozen data is a failure although the source answers (SPC Day 4-8)', async () => {
    const { verdict, toMs } = await check;
    const now = Date.parse('2026-12-31T18:00Z');
    const v = verdict({ time: toMs('2026-12-02T09:53:00+00:00'), maxAgeH: 30 }, now);
    assert.equal(v.ok, false);
    assert.match(v.why, /29 days old/);
    assert.equal(verdict({ time: toMs('2026-12-31T09:59:00+00:00'), maxAgeH: 30 }, now).ok, true);
    assert.equal(verdict({ time: NaN, maxAgeH: 30 }, now).ok, false);
    assert.equal(verdict({ time: NaN, maxAgeH: null }, now).ok, true);
});

test('timestamps: zone-less is UTC, WMS default, coded bulletin across New Year, HMS day-of-year', async () => {
    const { toMs, wmsDefaultTime, codedValid, julianMs, lastSounding } = await check;
    assert.equal(toMs('2026-12-31 10:05:29'), Date.UTC(2026, 11, 31, 10, 5, 29));
    assert.equal(toMs('2026-12-31T12:00:00.000'), Date.UTC(2026, 11, 31, 12));
    assert.equal(wmsDefaultTime('<Dimension name="time" default="2026-12-31T17:39:08Z" units="ISO8601">'), Date.UTC(2026, 11, 31, 17, 39, 8));
    assert.equal(codedValid('VALID 123121Z', Date.parse('2027-01-01T00:40Z')), Date.UTC(2026, 11, 31, 21));
    assert.equal(codedValid('VALID 010100Z', Date.parse('2026-12-31T23:59Z')), Date.UTC(2027, 0, 1));
    assert.equal(julianMs('2026365 1300'), Date.UTC(2026, 11, 31, 13));
    assert.equal(lastSounding(Date.parse('2026-12-31T17:00Z')), '2026-12-31T12:00Z');
    assert.equal(lastSounding(Date.parse('2026-12-31T13:00Z')), '2026-12-31T00:00Z');
});

test('every feed points at an address the app really uses', async () => {
    const { FEEDS, SITE } = await check;
    assert.equal(new Set(FEEDS.map(f => f.name)).size, FEEDS.length, 'feed names must be unique');
    for (const f of FEEDS) assert.ok(APP.includes(f.source), `${f.name}: app.js no longer contains "${f.source}" - update scripts/feed-check.mjs`);
    assert.ok(SITE.startsWith('https://'));
});

test('every outside host the app fetches from is checked or listed here with a reason', async () => {
    const EXEMPT = {
        'www.weather.gov': 'link', 'water.noaa.gov': 'link', 'gml.noaa.gov': 'reference in a comment',
        'www.w3.org': 'XML namespace', 'github.com': 'link', 'demotiles.maplibre.org': 'rewritten to our own fonts',
        'weather.uwyo.edu': 'image link; its data is checked through /api/raob'
    };
    const src = fs.readFileSync(path.join(ROOT, 'scripts/feed-check.mjs'), 'utf8');
    const code = APP.split('\n').filter(l => !/^\s*\/\//.test(l)).join('\n');
    const hosts = new Set([...code.matchAll(/https:\/\/([a-z0-9-]+(?:\.[a-z0-9-]+)+)/g)].map(m => m[1]));
    const missing = [...hosts].filter(h => !EXEMPT[h] && !src.includes(h));
    assert.deepEqual(missing, []);
});

test('issue: opens, stays quiet while unchanged, comments on changes, closes', async () => {
    const { plan, TITLE } = await issue;
    const run = bad => ({ checkedAt: '2026-12-31T13:23:00.000Z', results: ['A', 'B', 'C'].map(n => bad.includes(n) ? { name: n, ok: false, why: 'HTTP 500 | <b>@x</b>' } : { name: n, ok: true }) });
    assert.equal(plan(run([]), null).do, 'nothing');
    const first = plan(run(['A']), null);
    assert.equal(first.do, 'open');
    assert.equal(first.title, TITLE);
    assert.ok(!/@x|<b>/.test(first.body), 'upstream text cannot mention people or inject markup');
    const open = { number: 1, body: first.body };
    assert.deepEqual([plan(run(['A']), open).do, plan(run(['A']), open).comment], ['update', null]);
    assert.equal(plan(run(['B']), open).comment, 'Newly broken: B.\nWorking again: A.');
    assert.equal(plan(run([]), open).do, 'close');
});
