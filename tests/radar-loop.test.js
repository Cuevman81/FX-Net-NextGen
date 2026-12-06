// Radar loops are built from the scans the radar really took (NCEP's time list,
// SAILS rescans included), newest last, so a loop rebuilt for a new scan ends on
// it and reuses every older frame from the cache.
'use strict';
const { test } = require('node:test');
const assert = require('node:assert/strict');
const M = require('./_load').load(['pickScanFrames']);

const T = m => new Date(Date.UTC(2026, 11, 6, 13, 0) + m * 60000).toISOString().replace('.000Z', 'Z');
const now = Date.UTC(2026, 11, 6, 14, 0);
// Real cadence at KGWX on 2026-12-06: SAILS cuts about every 2.5 min.
const list = Array.from({ length: 30 }, (_, i) => T(i * 2.5)).reverse();

test('newest scan is always the last frame, oldest inside the window first', () => {
    const f = M.pickScanFrames(list, now, 30, 5, 30);
    assert.equal(f[f.length - 1], T(72.5));
    assert.ok(Date.parse(f[0]) >= now - 30 * 60000);
});

test('one frame per step slot, and SAILS scans count at a 2 min step', () => {
    const five = M.pickScanFrames(list, now, 60, 5, 30);
    const slots = five.map(t => Math.floor(Date.parse(t) / 300000));
    assert.equal(new Set(slots).size, five.length);
    five.slice(1).forEach((t, i) => assert.ok(Date.parse(t) - Date.parse(five[i]) >= 2 * 60000));
    const two = M.pickScanFrames(list, now, 30, 2, 30);
    assert.ok(two.length > five.filter(t => Date.parse(t) >= now - 30 * 60000).length);
});

test('a long loop widens the gap instead of exceeding the frame cap', () => {
    const f = M.pickScanFrames(list, now, 120, 1, 10);
    assert.ok(f.length <= 10 && f.length >= 6);
    assert.equal(f[f.length - 1], T(72.5));
});

test('a new scan adds one frame at the end and keeps the older ones', () => {
    const before = M.pickScanFrames(list, now, 30, 5, 30);
    const after = M.pickScanFrames([...list, T(75.5)], now + 3 * 60000, 30, 5, 30);
    assert.equal(after[after.length - 1], T(75.5));
    // Every older frame still inside the window is reused; only the end changes.
    const window = now + 3 * 60000 - 30 * 60000;
    before.slice(0, -1).filter(t => Date.parse(t) >= window).forEach(t => assert.ok(after.includes(t), t));
});

test('no list means no frames (the caller falls back to clock times)', () => {
    assert.deepEqual(M.pickScanFrames(null, now, 30, 5, 30), []);
    assert.deepEqual(M.pickScanFrames(['junk'], now, 30, 5, 30), []);
});
