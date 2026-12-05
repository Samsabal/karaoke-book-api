// Run with node tests/frontend/test_duplicate_groups.js; no network or live data access.
const fs = require('fs');
const vm = require('vm');
const assert = require('assert/strict');
let script = fs.readFileSync(require('path').resolve(__dirname, '../../app/static/index.html'), 'utf8').match(/<script>([\s\S]*?)<\/script>/)[1];
script = script.slice(0, script.lastIndexOf('    loadDashboardStats();'));
function element() {
    return { value: '', hidden: true, children: [], handlers: {},
        set textContent(value) { this.text = value; this.children = []; },
        get textContent() { return this.text; },
        appendChild(child) { this.children.push(child); },
        addEventListener(event, handler) { this.handlers[event] = handler; },
        scrollIntoView() {} };
}
const nodes = new Map();
function get(id) {
    if (!nodes.has(id)) nodes.set(id, element());
    return nodes.get(id);
}
const requests = [];
const context = vm.createContext({ document: { getElementById: get, createElement: element },
    URLSearchParams, console, fetch: url => new Promise((resolve, reject) => requests.push({ url, resolve, reject })) });
vm.runInContext(script, context);
const group = { filename: '<img onerror=bad>.zip', version_count: 2, combined_plays: 45,
    song: { filepath: 'selected', filename: 'Artist - Title.zip', play_count: 40 } };
function reply(index, groups, total) {
    requests[index].resolve({ ok: true, json: async () => ({ groups, total }) });
}
(async () => {
    let loading = context.loadDuplicateGroups(true);
    assert.match(requests[0].url, /duplicate-groups\?limit=25&offset=0/);
    reply(0, [group], 2); await loading;
    const row = get('duplicate-groups-table').children[0];
    assert.equal(row.children[0].children[0].textContent, group.filename);
    assert.equal(row.children[1].textContent, '2');
    assert.equal(get('duplicate-groups-status').textContent, '1 of 2 duplicate groups');
    row.children[0].children[0].handlers.click();
    assert.equal(get('correction-panel').hidden, false);
    assert.match(requests[1].url, /unresolved\/duplicates\?filepath=selected/);
    requests[1].resolve({ok:true,json:async()=>({songs:[{filepath:'copy',filename:'copy.zip',play_count:5}],total_matching_plays:5})});
    for (let i=0;i<6;i++) await Promise.resolve();
    const checkbox = get('correction-duplicates').children[0].children[0].children[0];
    assert.equal(checkbox.checked, false);
    assert.equal(vm.runInContext('selectedDuplicateSongs.size', context), 0);
    loading = context.loadDuplicateGroups();
    assert.match(requests[2].url, /offset=1/);
    reply(2, [group], 2); await loading;
    assert.equal(get('duplicate-groups-more').disabled, true);
    const old = context.loadDuplicateGroups(true);
    loading = context.loadDuplicateGroups(true);
    reply(4, [], 0); await loading; reply(3, [group], 1); await old;
    assert.equal(get('duplicate-groups-table').children.length, 0);
    assert.match(get('duplicate-groups-status').textContent, /No unresolved duplicate/);
    loading = context.loadDuplicateGroups(true);
    requests[5].reject(Error('offline')); await loading;
    assert.match(get('duplicate-groups-status').textContent, /offline/);
    assert.equal(get('duplicate-groups-more').disabled, false);
    assert.equal(vm.runInContext('unresolvedOffset', context), 0);
    console.log('PASS: group rendering/pagination, safe filenames, existing correction preview, unchecked duplicates, empty/error states and stale responses; unresolved pagination preserved.');
})().catch(error => { console.error(error); process.exitCode = 1; });
