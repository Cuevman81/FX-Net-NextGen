// Model Comparison run labels, and the IEM address every feed shares.
'use strict';
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

test('a late run is told apart from frozen metadata', () => {
    const { _modelRunState } = require('./_load').load(['_modelRunUsable', '_modelRunState']);
    const at = h => ({ last_run_initialisation_time: Date.now() / 1000 - h * 3600, update_interval_seconds: 21600 });
    assert.equal(_modelRunState(at(11)), 'ok');
    assert.equal(_modelRunState(at(54)), 'late');         // AIGEFS, 2026-12-31
    assert.equal(_modelRunState(at(5273)), 'unknown');    // CMC GEM, frozen since May
    assert.equal(_modelRunState(null), 'unknown');
});

test('nothing requests the retired IEM address, whose redirect browsers block', () => {
    const root = path.join(__dirname, '..');
    const files = ['app.js', 'server.py', 'vercel.json', 'index.html',
        ...fs.readdirSync(path.join(root, 'api')).filter(f => f.endsWith('.py')).map(f => `api/${f}`)];
    files.forEach(f => assert.ok(!fs.readFileSync(path.join(root, f), 'utf8').includes('://mesonet.agron.iastate.edu'), f));
});

test('Day 4-8 reads the outlook folder, not the frozen /exper/day4-8/ copies', () => {
    const src = fs.readFileSync(path.join(__dirname, '..', 'app.js'), 'utf8');
    assert.ok(src.includes('/products/outlook/day${d}otlk_prob.nolyr.geojson'));
    assert.ok(!src.includes('/products/exper/day4-8/'));
});
