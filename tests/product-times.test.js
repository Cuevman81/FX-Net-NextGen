// Product issuance labels and ArcGIS paging.
'use strict';
const { test } = require('node:test');
const assert = require('node:assert/strict');

const M = require('./_load').load(['productIssued', 'noteIssued', 'noteSpcIssued', 'issuedSuffix', 'issuedExpired']);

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
