const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const html=fs.readFileSync(require('node:path').join(__dirname,'../index.html'),'utf8');
const source=html.slice(html.indexOf('let libraryMetadataFlight ='),html.indexOf('async function refresh(options'));
function fixture(){
  const calls=[],timers=new Map();let resolve, reject, renders=0;
  const c={Date,AbortController,storageOwner:'user:alice',privacyToken:null,state:{jobs:[{id:1}],privacy:{revealed:false}},
    setTimeout:fn=>{const id=timers.size+1;timers.set(id,fn);return id;},clearTimeout:id=>timers.delete(id),render:()=>renders++,
    fetch:(url,opts)=>{calls.push(url);return new Promise((yes,no)=>{resolve=yes;reject=no;opts.signal.addEventListener('abort',()=>no(new Error('abort')));});}};
  vm.createContext(c);vm.runInContext(source,c);
  return {c,calls,timers,rendered:()=>renders,reply(data={}){resolve({ok:true,json:async()=>({storage_owner:'user:alice',privacy:{revealed:false},cats:{Videos:2},jobs:[{id:999}],...data})});}};
}
(async()=>{
  let f=fixture(),first=f.c.loadLibraryMetadata(),second=f.c.loadLibraryMetadata();assert.equal(first,second);assert.equal(f.calls.length,1);f.reply();await first;
  assert.equal(f.c.state.jobs[0].id,1);assert.equal(f.c.state.cats.Videos,2);assert.equal(f.rendered(),1);assert.equal(f.timers.size,0);await f.c.loadLibraryMetadata();assert.equal(f.calls.length,1);
  f=fixture();first=f.c.loadLibraryMetadata();f.c.storageOwner='user:bob';f.reply();await first;assert.equal(f.rendered(),0);assert.equal(f.c.state.cats,undefined);
  f=fixture();first=f.c.loadLibraryMetadata();f.c.privacyToken='new-token';f.reply();await first;assert.equal(f.rendered(),0);
  f=fixture();first=f.c.loadLibraryMetadata();f.reply({privacy:{revealed:true}});await first;assert.equal(f.rendered(),0);
  f=fixture();first=f.c.loadLibraryMetadata();f.c.resetLibraryMetadata();await first;assert.equal(f.timers.size,0);assert.equal(f.rendered(),0);
  console.log('PASS deferred metadata coalescing, TTL, preserved cards, owner/token/mode isolation and abort cleanup');
})().catch(e=>{console.error(e);process.exitCode=1;});
