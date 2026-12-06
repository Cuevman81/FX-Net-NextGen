// idwGrid was rewritten for speed (flat bins, squared distances). This keeps
// the original, plainly written version as the reference and checks the fast
// one matches it, so the surface analysis did not change.
'use strict';
const { test } = require('node:test');
const assert = require('node:assert/strict');
const { idwGrid } = require('./_load').load(['idwGrid']);

function idwGridReference(pts, bounds, cols, rows, power = 1.5, searchRadius = 8, minNeighbours = 3, maxVoid = Infinity) {
    const grid = new Float64Array(rows * cols);
    const dLon = (bounds.east - bounds.west) / cols;
    const dLat = (bounds.north - bounds.south) / rows;

    // Build spatial bins for faster lookup (~2° bins)
    const binSize = 2.0;
    const bins = {};
    pts.forEach((p, i) => {
        const bx = Math.floor(p.lon / binSize);
        const by = Math.floor(p.lat / binSize);
        const key = `${bx},${by}`;
        if (!bins[key]) bins[key] = [];
        bins[key].push(i);
    });

    const searchBins = Math.ceil(searchRadius / binSize);

    for (let r = 0; r < rows; r++) {
        const lat = bounds.south + (r + 0.5) * dLat;
        for (let c = 0; c < cols; c++) {
            const lon = bounds.west + (c + 0.5) * dLon;
            const cosLat = Math.cos(lat * Math.PI / 180);
            let wSum = 0, vSum = 0, nCount = 0, nearest = Infinity;

            const cbx = Math.floor(lon / binSize);
            const cby = Math.floor(lat / binSize);

            for (let by = cby - searchBins; by <= cby + searchBins; by++) {
                for (let bx = cbx - searchBins; bx <= cbx + searchBins; bx++) {
                    const bin = bins[`${bx},${by}`];
                    if (!bin) continue;
                    for (let k = 0; k < bin.length; k++) {
                        const p = pts[bin[k]];
                        const dx = (p.lon - lon) * cosLat;
                        const dy = p.lat - lat;
                        const d = Math.sqrt(dx * dx + dy * dy);
                        if (d > searchRadius) continue;
                        if (d < nearest) nearest = d;
                        if (d < 0.01) { // Very close — near-exact match
                            wSum += 10000; vSum += 10000 * p.val; nCount++; continue;
                        }
                        const w = 1 / Math.pow(d, power);
                        wSum += w;
                        vSum += w * p.val;
                        nCount++;
                    }
                }
            }
            grid[r * cols + c] = (nCount >= minNeighbours && wSum > 0 && nearest <= maxVoid)
                ? vSum / wSum : NaN;
        }
    }
    return grid;
}

function rng(seed) { let s = seed >>> 0; return () => ((s = (s * 1664525 + 1013904223) >>> 0) / 2 ** 32); }
function stations(n, seed) {
    const r = rng(seed), pts = [];
    for (let i = 0; i < n; i++) pts.push({ lon: -128 + r() * 66, lat: 24 + r() * 25, val: -20 + r() * 120 });
    // A twin station almost on a grid point and a duplicate exercise the near-exact branch.
    pts.push({ lon: -100.125, lat: 36.125, val: 55 }, { lon: -100.125, lat: 36.125, val: 57 });
    return pts;
}
const B = { west: -130, east: -60, south: 23, north: 50 };
function same(a, b) {
    assert.equal(a.length, b.length);
    for (let i = 0; i < a.length; i++) {
        if (Number.isNaN(b[i])) { assert.ok(Number.isNaN(a[i]), `cell ${i}: expected NaN, got ${a[i]}`); continue; }
        assert.ok(Math.abs(a[i] - b[i]) <= 1e-9 * Math.max(1, Math.abs(b[i])), `cell ${i}: ${a[i]} vs ${b[i]}`);
    }
}

test('fast idwGrid matches the reference: the analysis settings', () => {
    const pts = stations(2500, 7);
    same(idwGrid(pts, B, 280, 108, 2, 6, 3, 2.0), idwGridReference(pts, B, 280, 108, 2, 6, 3, 2.0));
});
test('fast idwGrid matches the reference: defaults, sparse data, voids', () => {
    const pts = stations(150, 11);
    same(idwGrid(pts, B, 140, 54), idwGridReference(pts, B, 140, 54));
    same(idwGrid(pts, B, 140, 54, 1.5, 4, 5, 1.0), idwGridReference(pts, B, 140, 54, 1.5, 4, 5, 1.0));
});
test('no stations gives an all-NaN grid', () => {
    const g = idwGrid([], B, 10, 5);
    assert.equal(g.length, 50);
    assert.ok(Array.from(g).every(Number.isNaN));
});
