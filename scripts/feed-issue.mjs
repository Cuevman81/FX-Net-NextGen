// Turns a feed-check result into ONE GitHub issue: opened when a feed breaks,
// its list kept current, a comment only when the set of broken feeds changes,
// closed when everything is healthy again. Usage:
//   node scripts/feed-issue.mjs results.json [--dry-run]
// Needs GITHUB_REPOSITORY and GITHUB_TOKEN (the workflow supplies both).
import { readFileSync } from 'node:fs';
import { pathToFileURL } from 'node:url';

export const TITLE = 'Daily feed check: data sources need attention';
// Hidden in the issue body: identifies our issue and remembers what was broken.
const MARK = /<!-- feed-check:(\[.*?\]) -->/;
const cell = s => String(s ?? '').replace(/[|\r\n]+/g, ' ').replace(/[<>@`]/g, ' ').trim();

export function issueBody(run, runUrl) {
    const bad = run.results.filter(r => !r.ok);
    return [
        `${bad.length} of ${run.results.length} sources failed every attempt at ${run.checkedAt.slice(0, 16).replace('T', ' ')}Z.`,
        '', '| Source | What went wrong | Newest data |', '|---|---|---|',
        ...bad.map(r => `| ${cell(r.name)} | ${cell(r.why)} | ${r.time ? new Date(r.time).toISOString().slice(0, 16).replace('T', ' ') + 'Z' : ''} |`),
        '', 'If data is old but the source still answers, check whether it moved to a new address before assuming the agency stopped issuing it.',
        '', `${runUrl ? `[Full results](${runUrl}). ` : ''}This list updates daily, and the issue closes by itself once every source is healthy.`,
        '', `<!-- feed-check:${JSON.stringify(bad.map(r => cell(r.name)))} -->`
    ].join('\n');
}

// Decide what to do, without doing it. `open` is our open issue or null.
export function plan(run, open, runUrl) {
    const bad = run.results.filter(r => !r.ok).map(r => cell(r.name));
    if (!bad.length) return open ? { do: 'close', comment: `All ${run.results.length} sources are healthy again.` } : { do: 'nothing' };
    const body = issueBody(run, runUrl);
    if (!open) return { do: 'open', title: TITLE, body };
    let was = [];
    try { was = JSON.parse((String(open.body).match(MARK) || [])[1] || '[]'); } catch { /* edited by hand: treat all as new */ }
    const added = bad.filter(n => !was.includes(n)), fixed = was.filter(n => !bad.includes(n));
    const comment = [added.length && `Newly broken: ${added.join(', ')}.`, fixed.length && `Working again: ${fixed.join(', ')}.`].filter(Boolean).join('\n');
    return { do: 'update', body, comment: comment || null };
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
    const run = JSON.parse(readFileSync(process.argv[2], 'utf8'));
    const { GITHUB_REPOSITORY: repo, GITHUB_TOKEN: token, GITHUB_RUN_ID: id } = process.env;
    const runUrl = repo && id ? `https://github.com/${repo}/actions/runs/${id}` : '';
    if (process.argv.includes('--dry-run')) {
        console.log(JSON.stringify(plan(run, null, runUrl), null, 1));
    } else {
        const gh = async (method, path, data) => {
            const r = await fetch(`https://api.github.com/repos/${repo}${path}`, {
                method, body: data && JSON.stringify(data),
                headers: { Authorization: `Bearer ${token}`, Accept: 'application/vnd.github+json', 'User-Agent': 'feed-check' }
            });
            if (!r.ok) throw new Error(`GitHub ${method} ${path}: HTTP ${r.status} ${(await r.text()).slice(0, 200)}`);
            return r.json();
        };
        // Only issues the workflow itself opened: anyone can copy the title.
        const list = await gh('GET', '/issues?state=open&creator=github-actions%5Bbot%5D&per_page=100');
        const open = list.find(i => !i.pull_request && i.title === TITLE && MARK.test(i.body || '')) || null;
        const p = plan(run, open, runUrl);
        if (p.do === 'open') await gh('POST', '/issues', { title: p.title, body: p.body });
        if (p.do === 'update') await gh('PATCH', `/issues/${open.number}`, { body: p.body });
        if (p.comment) await gh('POST', `/issues/${open.number}/comments`, { body: p.comment });
        if (p.do === 'close') await gh('PATCH', `/issues/${open.number}`, { state: 'closed', state_reason: 'completed' });
        console.log(`issue: ${p.do}`);
    }
}
