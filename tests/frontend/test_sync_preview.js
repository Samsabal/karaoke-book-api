// Dashboard synchronization checks; all preview and execution requests are mocked.
const fs=require('fs'),path=require('path'),vm=require('vm'),assert=require('assert/strict');
const html=fs.readFileSync(path.resolve(__dirname,'../../app/static/index.html'),'utf8');
let script=html.match(/<script>([\s\S]*?)<\/script>/)[1];
script=script.slice(0,script.lastIndexOf('    loadDashboardStats();'));
function node(){return {hidden:true,disabled:false,children:[],handlers:{},
    set textContent(value){this.text=value;this.children=[];},get textContent(){return this.text;},
    appendChild(value){this.children.push(value);},addEventListener(key,handler){this.handlers[key]=handler;}};}
const nodes=new Map(),requests=[];
let approve=false;
const confirmations=[];
function get(id){if(!nodes.has(id))nodes.set(id,node());return nodes.get(id);}
const context=vm.createContext({document:{getElementById:get,createElement:node},URLSearchParams,
    console,window:{confirm:message=>{confirmations.push(message);return approve;}},
    fetch:(url,options)=>new Promise((resolve,reject)=>requests.push({url,options,resolve,reject}))});
vm.runInContext(script,context);
function data(empty=false){
    const summary={unchanged:2,increased:1,decreased:1,new_resolvable:3,unresolved:1,missing:3,
        ambiguous_paths:1,ambiguous_versions:2,ambiguous_xml_records:2,potential_moves:1,
        ambiguous_moves:1,total_play_increase:4,total_play_decrease:2};
    if(empty)for(const key of Object.keys(summary))summary[key]=0;
    return {preview_id:'a'.repeat(64),source_snapshot:{path:'Y:\\<source>.xml',sha256:'source-hash',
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
function reply(i,value,ok=true,status=500){requests[i].resolve({ok,status:ok?200:status,json:async()=>value});}
(async()=>{
    assert.match(html,/<details[^>]*id="sync-preview-section">/);
    assert.equal(requests.length,0); // No request on initialization/opening, and no polling.
    const section=html.match(/<details[^>]*id="sync-preview-section">([^]*?)<details class="library dashboard-section" id="folder-exclusions-section">/)[1];
    assert.equal((section.match(/<button/g)||[]).length,2);
    assert.match(section,/id="sync-apply" type="button" disabled/);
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
    assert.equal(get('sync-preview-id').textContent,'Preview ID: '+'a'.repeat(64));
    assert.equal(get('sync-apply').disabled,false);
    await context.applySynchronization(); // Cancellation must retain the usable preview.
    assert.equal(requests.length,1);
    assert.equal(get('sync-apply').disabled,false);
    assert.match(confirmations[0],/1 expected imports \(\+5 plays\).*Total expected increase: 9 plays/);
    assert.match(get('sync-preview-moves').children[0].textContent,/<unsafe>.*Candidate only/);
    assert.equal(get('sync-preview-moves').children[0].children.length,0);
    assert.match(get('sync-preview-differences').children[0].textContent,/\+4 plays.*Applicable/);
    assert.match(get('sync-preview-differences').children[1].textContent,/-2 plays.*Skipped/);
    const lastSource=get('sync-preview-source').textContent;
    loading=context.loadSyncPreview();reply(1,{detail:'XML unavailable'},false);await loading;
    assert.match(get('sync-preview-status').textContent,/XML unavailable/);
    assert.equal(get('sync-preview-source').textContent,lastSource);
    assert.equal(get('sync-preview-check').disabled,false);
    assert.equal(get('sync-apply').disabled,true);
    loading=context.loadSyncPreview();requests[2].reject(Error('offline'));await loading;
    assert.match(get('sync-preview-status').textContent,/offline/);
    loading=context.loadSyncPreview();reply(3,data(true));await loading;
    assert.match(get('sync-preview-status').textContent,/No applicable changes/);
    assert.equal(get('sync-apply').disabled,true);
    assert.equal(get('sync-preview-moves').children[0].textContent,'None.');
    loading=context.loadSyncPreview();reply(4,{});await loading;
    assert.match(get('sync-preview-status').textContent,/Invalid preview response/);
    assert.equal(get('sync-preview-check').disabled,false);
    assert.ok(requests.every(request=>request.url==='/api/sync/preview'&&!request.options));
    vm.runInContext("var refreshes=[];loadDashboardStats=async()=>refreshes.push('stats');loadLibrary=async search=>refreshes.push('library:'+search);loadValidationStats=async()=>refreshes.push('validation');loadUnresolvedSongs=async reset=>refreshes.push('unresolved:'+reset);loadPublicCatalog=async reset=>refreshes.push('public:'+reset);",context);
    get('song-search').value='current search';
    async function freshPreview(empty=false){
        const index=requests.length;
        const loading=context.loadSyncPreview();reply(index,data(empty));await loading;
    }
    await freshPreview();
    approve=true;
    let index=requests.length;
    loading=context.applySynchronization();
    assert.equal(requests[index].url,'/api/sync/execute');
    assert.equal(requests[index].options.method,'POST');
    assert.deepEqual(JSON.parse(requests[index].options.body),{preview_id:'a'.repeat(64)});
    assert.equal(get('sync-preview-check').disabled,true);
    assert.equal(get('sync-apply').disabled,true);
    await context.applySynchronization();await context.loadSyncPreview();
    assert.equal(requests.length,index+1);
    reply(index,{applied:{updated_versions:1,affected_songs:2,total_play_increase:4,
        created_songs:1,imported_versions:1,added_plays:5},
        skipped:{decreased:1,missing:3,potential_moves:1,unresolved:1},
        play_totals:{existing_version_increase:4,imported_plays:5,total_added_plays:9,decreased_plays_skipped:2}});
    await loading;
    assert.match(get('sync-execution-status').textContent,/completed/);
    assert.equal(get('sync-execution-results').children.length,3);
    assert.match(get('sync-execution-results').children[0].textContent,/imported versions: 1/);
    assert.match(get('sync-execution-results').children[1].textContent,/Skipped:.*missing: 3/);
    assert.equal(get('sync-apply').disabled,true);
    assert.equal(get('sync-preview-check').disabled,false);
    assert.deepEqual(Array.from(vm.runInContext('refreshes',context)),
        ['stats','library:current search','validation','unresolved:true','public:true']);
    const afterSuccess=requests.length;await context.applySynchronization();
    assert.equal(requests.length,afterSuccess);
    await freshPreview();index=requests.length;loading=context.applySynchronization();
    reply(index,{detail:'Stale preview; request a fresh preview'},false,409);await loading;
    assert.match(get('sync-preview-status').textContent,/stale.*Check for changes/);
    assert.match(get('sync-execution-status').textContent,/fresh preview/);
    assert.equal(get('sync-apply').disabled,true);
    assert.equal(get('sync-preview-check').disabled,false);
    await freshPreview();index=requests.length;loading=context.applySynchronization();
    reply(index,{detail:'Disk failure; changes rolled back'},false);await loading;
    assert.match(get('sync-execution-status').textContent,/Disk failure/);
    assert.equal(get('sync-apply').disabled,true);
    assert.equal(get('sync-preview-check').disabled,false);
    await freshPreview();index=requests.length;loading=context.applySynchronization();
    requests[index].reject(Error('offline'));await loading;
    assert.match(get('sync-execution-status').textContent,/offline/);
    assert.equal(get('sync-preview-check').disabled,false);
    assert.equal(get('sync-apply').disabled,true);
    await freshPreview(true);const beforeNoop=requests.length;
    await context.applySynchronization();assert.equal(requests.length,beforeNoop);
    assert.equal(get('sync-apply').disabled,true);
    assert.equal(vm.runInContext('refreshes.length',context),5); // Failures never refresh views.
    assert.ok(requests.every(request=>request.url==='/api/sync/preview'||request.url==='/api/sync/execute'));
    console.log('PASS: previews/counts/snapshots/candidates; gated Apply, explicit confirmation/cancellation, exact POST payload, success/skipped totals and refreshes, invalidation, 409/failure/network recovery and duplicate submission prevention.');
})().catch(error=>{console.error(error);process.exitCode=1;});
