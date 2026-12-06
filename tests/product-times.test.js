// Product issuance labels and ArcGIS paging.
'use strict';
const { test } = require('node:test');
const assert = require('node:assert/strict');

const M = require('./_load').load(['healthTrackers', 'productIssued', 'noteIssued', 'issueHealthId', 'noteSpcIssued', 'issuedSuffix', 'issuedExpired',
    'newestTime', 'initHealthTracker', 'updateHealth', 'noteHealthValid', 'healthClock', 'healthTimeSuffix', 'probSevereValidMs']);

test('SPC outlook label uses the newest ISSUE_ISO and flags an expired product', () => {
    M.noteSpcIssued('spcD1', { features: [
        { properties: { ISSUE_ISO: '2026-12-06T06:00:00+00:00', EXPIRE_ISO: '2099-01-01T12:00:00+00:00' } },
        { properties: { ISSUE_ISO: '2026-12-06T12:58:00+00:00', EXPIRE_ISO: '2099-01-01T12:00:00+00:00' } }] });
    assert.equal(M.issuedSuffix('spcD1'), ' · ISSUED 1258Z 12/06');
    assert.equal(M.issuedExpired('spcD1'), false);
    // Day 4-8 issued Dec 2 and expired: the case found on 2026-12-06.
    M.noteSpcIssued('spcD48', { features: [{ properties: { ISSUE_ISO: '2026-12-02T09:53:00+00:00', EXPIRE_ISO: '2026-12-06T12:00:00+00:00' } }] });
    assert.equal(M.issuedSuffix('spcD48'), ' · ISSUED 0953Z 12/02 · EXPIRED');
    assert.equal(M.issuedExpired('spcD48'), true);
});

test('counts, date-only products, and missing times', () => {
    M.noteIssued('spcMd', Date.UTC(2026, 11, 6, 13, 38), null, '2 ACTIVE · NEWEST');
    assert.equal(M.issuedSuffix('spcMd'), ' · 2 ACTIVE · NEWEST 1338Z 12/06');
    M.noteIssued('drought', '2026-12-01T12:00:00Z', null, 'VALID');
    assert.equal(M.issuedSuffix('drought'), ' · VALID 12/01');
    M.noteIssued('spcMd', null);                     // no MDs: back to the fetch time
    assert.equal(M.issuedSuffix('spcMd'), null);
    M.noteSpcIssued('spcD2', { features: [{ properties: {} }] });
    assert.equal(M.issuedSuffix('spcD2'), null);
});

test('ArcGIS paging follows exceededTransferLimit and surfaces query errors', async () => {
    const calls = [];
    const pages = [
        { features: [1, 2], exceededTransferLimit: true },
        { features: [3, 4], properties: { exceededTransferLimit: true } },   // GeoJSON puts it here
        { features: [5] }
    ];
    const fetch = async url => {
        calls.push(url);
        const off = Number(/resultOffset=(\d+)/.exec(url)[1]);
        return { ok: true, json: async () => pages[off / 2] };
    };
    const { arcgisGeoJsonAll, arcgisSqlTime } = require('./_load').load(['arcgisSqlTime', 'arcgisGeoJsonAll'], { fetch });
    const r = await arcgisGeoJsonAll('https://x/query?where=1%3D1&orderByFields=id', 2, 10);
    assert.deepEqual(r.features, [1, 2, 3, 4, 5]);
    assert.equal(r.pages, 3);
    assert.equal(r.truncated, false);
    assert.match(calls[1], /resultOffset=2&resultRecordCount=2/);
    assert.equal(arcgisSqlTime(Date.UTC(2026, 11, 6, 12, 30, 5)), "TIMESTAMP '2026-12-06 12:30:05'");

    const bad = require('./_load').load(['arcgisGeoJsonAll'], {
        fetch: async () => ({ ok: true, json: async () => ({ error: { code: 400, message: '', details: ['Unable to perform query.'] } }) })
    });
    await assert.rejects(bad.arcgisGeoJsonAll('https://x/query?f=geojson'), /Unable to perform query/);
});

test('Data Health keeps the data time apart from the fetch time', () => {
    M.initHealthTracker('lightning', 'NLDN Lightning', 30 * 60 * 1000, 40 * 60 * 1000);
    M.updateHealth('lightning');
    const t = M.healthTrackers.lightning;
    assert.equal(t.validAt, 0);                       // fetched, but no data time yet
    const v = Date.now() - 7 * 60 * 1000;
    M.noteHealthValid('lightning', new Date(v).toISOString());
    assert.equal(t.validAt, v);
    // The legend suffix prefers the data time over the fetch time.
    assert.equal(M.healthTimeSuffix('lightning'), ' · ' + new Date(v).toISOString().substring(11, 16) + 'Z');
    // Junk and far-future times are ignored, not stored.
    M.noteHealthValid('lightning', 'not a time');
    M.noteHealthValid('lightning', Date.now() + 3600e3);
    assert.equal(t.validAt, v);
    // updateHealth with a stamp (feeds aged by their own time) sets both.
    M.initHealthTracker('wpcFronts', 'WPC Fronts', 1, 0);
    M.updateHealth('wpcFronts', 1796500000000);
    assert.equal(M.healthTrackers.wpcFronts.validAt, 1796500000000);
});

test('issue times feed the tracker that covers them, newest wins, cleared when none', () => {
    M.initHealthTracker('spcOutlook', 'SPC Outlooks', 3600e3);
    M.initHealthTracker('spcMd', 'SPC MDs', 1800e3);
    M.noteIssued('spcD2', '2026-12-06T06:00:00Z');
    M.noteIssued('spcProb1-torn', '2026-12-06T13:00:00Z');
    assert.equal(M.healthTrackers.spcOutlook.validAt, Date.parse('2026-12-06T13:00:00Z'));
    assert.equal(M.issueHealthId('spcFire3'), 'spcFireWx');
    assert.equal(M.issueHealthId('wpcEro2'), 'wpcEro');
    assert.equal(M.issueHealthId('somethingElse'), null);
    M.noteIssued('spcMd', '2026-12-06T13:38:00Z', null, '1 ACTIVE · NEWEST');
    assert.equal(M.healthTrackers.spcMd.validAt, Date.parse('2026-12-06T13:38:00Z'));
    M.noteIssued('spcMd', null);                       // no active MDs
    assert.equal(M.healthTrackers.spcMd.validAt, 0);
});

test('time helpers', () => {
    assert.equal(M.newestTime(['2026-12-06T10:00:00Z', null, 'x', 1796554968000]), 1796554968000);
    assert.equal(M.newestTime([]), null);
    assert.match(M.healthClock(Date.now() - 5 * 60e3), /^\d{4}Z$/);
    assert.equal(M.healthClock(Date.UTC(2026, 11, 2, 9, 53)), '12/02 0953Z');
    assert.equal(M.probSevereValidMs('20261206_145239 UTC'), Date.UTC(2026, 11, 6, 14, 52, 39));
    assert.equal(M.probSevereValidMs(undefined), null);
});

test('label fonts: shipped ranges stay local, rare ranges fall back', () => {
    const G = require('./_load').load(['SELF_HOSTED_GLYPH_RANGES', 'glyphRequest']);
    assert.equal(G.glyphRequest('https://x.app/vendor/fonts/Noto%20Sans%20Regular/0-255.pbf', 'Glyphs').url,
        'https://x.app/vendor/fonts/Noto-Sans-Regular/0-255.pbf');
    assert.equal(G.glyphRequest('https://x.app/vendor/fonts/Noto%20Sans%20Bold/19968-20223.pbf', 'Glyphs').url,
        'https://demotiles.maplibre.org/font/Noto%20Sans%20Bold/19968-20223.pbf');
    assert.equal(G.glyphRequest('https://x.app/tile.png', 'Image').url, 'https://x.app/tile.png');
});
