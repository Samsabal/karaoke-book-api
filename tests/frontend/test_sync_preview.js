// Read-only dashboard preview checks; run node tests/frontend/test_sync_preview.js.
const fs=require('fs'),path=require('path'),vm=require('vm'),assert=require('assert/strict');
const html=fs.readFileSync(path.resolve(__dirname,'../../app/static/index.html'),'utf8');
let script=html.match(/<script>([\s\S]*?)<\/script>/)[1];
script=script.slice(0,script.lastIndexOf('    loadDashboardStats();'));
function node(){return {hidden:true,disabled:false,children:[],handlers:{},
    set textContent(value){this.text=value;this.children=[];},get textContent(){return this.text;},
    appendChild(value){this.children.push(value);},addEventListener(key,handler){this.handlers[key]=handler;}};}
const nodes=new Map(),requests=[];
function get(id){if(!nodes.has(id))nodes.set(id,node());return nodes.get(id);}
const context=vm.createContext({document:{getElementById:get,createElement:node},URLSearchParams,
    console,fetch:(url,options)=>new Promise((resolve,reject)=>requests.push({url,options,resolve,reject}))});
vm.runInContext(script,context);
function data(empty=false){
    const summary={unchanged:2,increased:1,decreased:1,new_resolvable:3,unresolved:1,missing:3,
        ambiguous_paths:1,ambiguous_versions:2,ambiguous_xml_records:2,potential_moves:1,
        ambiguous_moves:1,total_play_increase:4,total_play_decrease:2};
    if(empty)for(const key of Object.keys(summary))summary[key]=0;
    return {preview_id:'abc123',source_snapshot:{path:'Y:\\<source>.xml',sha256:'source-hash',
        size_bytes:1234,modified_time_ns:1700000000000000000},summary,
        plan:{potential_moves:empty?[]:[{normalized_filepath:'move',old_filepath:'Y:\\old<unsafe>.mp3',
            new_filepath:'Y:\\new.mp3',evidence:['filename']}],
        ambiguous_moves:empty?[]:[{normalized_filepath:'ambmove',old_filepath:'Y:\\old.mp3',
            new_filepath:'Y:\\other.mp3',evidence:['filesize','duration']}],
        ambiguous:empty?[]:[{normalized_filepath:'ambpath',stored_versions:[{},{}],xml_records:[{},{}]}],
        newly_played:empty?[]:[{normalized_filepath:'new',resolvable:true,new_play_count:5},
            {normalized_filepath:'move',resolvable:true,new_play_count:20},
            {normalized_filepath:'ambmove',resolvable:true,new_play_count:30},
            {normalized_filepath:'unresolved',resolvable:false,new_play_count:7}],
        increased:empty?[]:[{filepath:'Y:\\up.mp3',old_play_count:1,new_play_count:5,difference:4}],
        decreased:empty?[]:[{filepath:'Y:\\down.mp3',old_play_count:4,new_play_count:2,difference:-2}]}};
}
function reply(i,value,ok=true){requests[i].resolve({ok,status:ok?200:500,json:async()=>value});}
(async()=>{
    assert.match(html,/<details[^>]*id="sync-preview-section">/);
    assert.equal(requests.length,0); // No request on initialization/opening, and no polling.
    const section=html.match(/<details[^>]*id="sync-preview-section">([^]*?)<details class="library dashboard-section" id="folder-exclusions-section">/)[1];
    assert.equal((section.match(/<button/g)||[]).length,1);
    assert.match(section,/Check for changes/);
    let loading=get('sync-preview-check').handlers.click();
    assert.equal(get('sync-preview-check').disabled,true);
    await context.loadSyncPreview();assert.equal(requests.length,1);
    assert.equal(requests[0].url,'/api/sync/preview');
    reply(0,data());await loading;
    assert.equal(get('sync-preview-result').hidden,false);
    assert.equal(get('sync-preview-summary').children.length,13);
    assert.match(get('sync-preview-applicable').textContent,/1 count updates \(\+4 plays\); 1 new imports \(\+5 plays\)/);
    assert.match(get('sync-preview-source').textContent,/<source>.*source-hash/);
    assert.match(get('sync-preview-time').textContent,/Last preview:/);
    assert.equal(get('sync-preview-id').textContent,'Preview ID: abc123');
    assert.match(get('sync-preview-moves').children[0].textContent,/<unsafe>.*Candidate only/);
    assert.equal(get('sync-preview-moves').children[0].children.length,0);
    assert.match(get('sync-preview-differences').children[0].textContent,/\+4 plays.*Applicable/);
    assert.match(get('sync-preview-differences').children[1].textContent,/-2 plays.*Skipped/);
    const lastSource=get('sync-preview-source').textContent;
    loading=context.loadSyncPreview();reply(1,{detail:'XML unavailable'},false);await loading;
    assert.match(get('sync-preview-status').textContent,/XML unavailable/);
    assert.equal(get('sync-preview-source').textContent,lastSource);
    assert.equal(get('sync-preview-check').disabled,false);
    loading=context.loadSyncPreview();requests[2].reject(Error('offline'));await loading;
    assert.match(get('sync-preview-status').textContent,/offline/);
    loading=context.loadSyncPreview();reply(3,data(true));await loading;
    assert.match(get('sync-preview-status').textContent,/No applicable changes/);
    assert.equal(get('sync-preview-moves').children[0].textContent,'None.');
    loading=context.loadSyncPreview();reply(4,{});await loading;
    assert.match(get('sync-preview-status').textContent,/Invalid preview response/);
    assert.equal(get('sync-preview-check').disabled,false);
    assert.ok(requests.every(request=>request.url==='/api/sync/preview'&&!request.options));
    console.log('PASS: collapsed read-only panel, manual GET only, loading/repeated requests, all counts/deltas, move import blocking display, snapshots/time, safe expandable candidates, empty/error/retry states.');
})().catch(error=>{console.error(error);process.exitCode=1;});
