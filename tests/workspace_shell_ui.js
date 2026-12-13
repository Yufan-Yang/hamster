const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const values=new Map(),c={Map,URL,URLSearchParams,AbortController,storageOwner:'user:alice',query:'',chip:'all',location:{search:''},history:{state:null},document:{getElementById:()=>null},privateKey:key=>key+':'+c.storageOwner,lsGet:(key,fallback)=>values.get(key)??fallback,lsSet:(key,value)=>values.set(key,value)};
c.state={features:{workspace_shell:true}};vm.createContext(c);vm.runInContext(fs.readFileSync(require('node:path').join(__dirname,'../static/workspace_shell.js'),'utf8'),c);
values.set('workspaceShell:user:alice',JSON.stringify({enabled:true,order:['updates','updates','bad','recent'],hidden:['collections','invalid'],pins:['notes','unknown','notes']}));
let prefs=c.shellPreferences();assert.deepEqual(Array.from(prefs.order),['updates','recent','continue','collections']);assert.deepEqual(Array.from(prefs.pins),['notes']);assert.deepEqual(Array.from(prefs.hidden),['collections']);
c.shellRestoreNavigation();assert.equal(vm.runInContext('workspaceShell.enabled',c),true);
let url=new URL('http://localhost/?tab=books');c.shellNavigation(url);assert.equal(url.searchParams.get('ui'),'next');assert.equal(url.searchParams.get('space'),'home');
c.query='query';url=new URL('http://localhost/');c.shellNavigation(url);assert.equal(url.searchParams.get('space'),'library');
c.query='';c.location.search='?ui=classic';c.shellRestoreNavigation();assert.equal(vm.runInContext('workspaceShell.enabled',c),false);
c.storageOwner='user:bob';c.location.search='';c.resetWorkspaceShell();prefs=c.shellPreferences();assert.equal(prefs.enabled,false);assert.deepEqual(Array.from(prefs.pins),['notes','books']);
for(const bad of ('null','false','[]','invalid')){values.set('workspaceShell:user:bob',bad);assert.doesNotThrow(()=>c.shellPreferences());}
vm.runInContext('workspaceShell.collections=[{name:"Alice private title"}];workspaceShell.collectionLoaded=true',c);c.resetWorkspaceShell();assert.equal(vm.runInContext('workspaceShell.collections.length',c),0);
console.log('PASS per-account preferences, enum validation, classic opt-out, search routing, malformed storage and private cache clearing');

c.location.search='?ui=next';
for(const features of [{},{workspace_shell:false},{workspace_shell:'true'}]){
  c.state={features};c.shellRestoreNavigation();c.enableWorkspaceShell(true);
  assert.equal(vm.runInContext('workspaceShell.enabled',c),false);
}
c.state={features:{workspace_shell:true}};c.shellRestoreNavigation();
assert.equal(vm.runInContext('workspaceShell.enabled',c),true);
