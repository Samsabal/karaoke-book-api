// Run with node tests/frontend/test_admin_visibility.js. All API responses are mocked.
const fs=require('fs'),vm=require('vm'),assert=require('assert/strict');
const html=fs.readFileSync(require('path').resolve(__dirname,'../../app/static/index.html'),'utf8');
let script=html.match(/<script>([\s\S]*?)<\/script>/)[1];
script=script.slice(0,script.lastIndexOf('    loadDashboardStats();'));
function node(){return {value:'',checked:false,open:false,hidden:true,children:[],handlers:{},
    set textContent(v){this.text=v;this.children=[];this._html=String(v).replace(/</g,'&lt;');},
    get textContent(){return this.text;},set innerHTML(v){this._html=v;this.children=[];},
    get innerHTML(){return this._html;},appendChild(v){this.children.push(v);},
    addEventListener(k,f){this.handlers[k]=f;},setAttribute(){},scrollIntoView(){}};}
const nodes=new Map(),requests=[];
function get(id){if(!nodes.has(id))nodes.set(id,node());return nodes.get(id);}
const context=vm.createContext({document:{getElementById:get,createElement:node},URLSearchParams,
    console:{error(){}},clearTimeout(){},fetch:(url,options)=>new Promise((resolve,reject)=>requests.push({url,options,resolve,reject}))});
vm.runInContext(script,context);
function reply(i,data){requests[i].resolve({ok:true,json:async()=>data});}
const query=i=>new URL('http://local'+requests[i].url).searchParams;
const flush=async()=>{for(let i=0;i<12;i++)await Promise.resolve();};
(async()=>{
    assert.match(html,/<input type="checkbox" id="admin-hide-excluded">/);
    let loading=context.loadLibrary();
    assert.equal(query(0).get('hide_excluded'),'false');
    reply(0,{songs:[{id:1,artist:'All',title:'Song',play_count:100}],total:4});await loading;
    assert.match(get('library-result-count').textContent,/1 of 4/);
    get('song-search').value='Artist';get('unresolved-search').value='opaque';
    get('duplicate-groups-view').open=true;
    get('admin-hide-excluded').checked=true;
    get('admin-hide-excluded').handlers.change();
    assert.equal(requests.length,4);
    for(const i of [1,2,3])assert.equal(query(i).get('hide_excluded'),'true');
    assert.equal(query(1).get('search'),'Artist');
    assert.equal(query(2).get('offset'),'0');assert.equal(query(3).get('search'),'opaque');
    get('admin-hide-excluded').checked=false;get('admin-hide-excluded').handlers.change();
    for(const i of [4,5,6])assert.equal(query(i).get('hide_excluded'),'false');
    reply(4,{songs:[{id:1,artist:'Restored',title:'Song',play_count:100}],total:4});
    reply(5,{groups:[],total:0});reply(6,{songs:[],total:0});await flush();
    reply(1,{songs:[{id:2,artist:'STALE',title:'Song',play_count:50}],total:2});
    reply(2,{groups:[],total:0});reply(3,{songs:[],total:0});await flush();
    assert.equal(get('song-table').children[0].children[0].textContent,'Restored');
    assert.match(get('library-result-count').textContent,/1 of 4/);
    assert.ok(requests.every(r=>!r.options));
    assert.ok(requests.every(r=>!r.url.includes('/dashboard/')&&!r.url.includes('/validation/stats')));
    get('admin-hide-excluded').checked=true;
    loading=context.loadCorrectionDuplicates('Y:\\Shown\\a.zip');
    assert.equal(query(7).get('hide_excluded'),'true');reply(7,{songs:[],total_matching_plays:0});await loading;
    vm.runInContext("folderSettingsLoaded=true;excludedFolderPaths.add('Y:\\\\Hidden');",context);
    loading=context.saveFolderExclusions();
    reply(8,{excluded_folders:['Y:\\Hidden']});await loading;
    assert.ok(requests.slice(9).some(r=>r.url.startsWith('/api/library/songs?')));
    assert.ok(requests.slice(9).some(r=>r.url.startsWith('/api/validation/unresolved?')));
    assert.equal(JSON.parse(requests[8].options.body).excluded_folders[0],'Y:\\Hidden');
    const before=requests.length;
    vm.runInContext("versionVisibilityReady=true;versionVisibilityDrafts.set('y:\\\\a.mp3',{path:'Y:\\\\a.mp3',state:'exclude'});",context);
    loading=context.saveVersionVisibility();reply(before,{version_overrides:{'Y:\\a.mp3':'exclude'}});await loading;
    assert.ok(requests.slice(before+1).some(r=>r.url.startsWith('/api/library/songs?')));
    assert.ok(requests.slice(before+1).some(r=>r.url.startsWith('/api/validation/unresolved?')));
    console.log('PASS: default off, filtered requests/search/reset, restored off results, stale guards, duplicate preview, visibility-save refreshes, no toggle persistence or global stats requests.');
})().catch(error=>{console.error(error);process.exitCode=1;});
