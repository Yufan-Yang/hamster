const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const source=fs.readFileSync('static/private_assets.js','utf8');
async function main(){
 const calls=[],revoked=[],pending=[];
 const U=URL;U.createObjectURL=()=>`blob:qa-${calls.length}`;U.revokeObjectURL=url=>revoked.push(url);
 const c={storageOwner:'user:qa',privateViewEpoch:1,privacyToken:'qa-token',state:{privacy:{revealed:true}},watching:null,
  navigator:{mediaSession:{metadata:null}},location:{origin:'https://example.test'},window:{addEventListener(){}},
  document:{body:{nodeType:1,matches:()=>false,querySelectorAll:()=>[]},},MutationObserver:class{observe(){}},URL:U,Blob,Map,Set,AbortController,setTimeout,clearTimeout,encodeURIComponent,
  esc:String,fetch:(path,options)=>{calls.push({path,options});return new Promise(resolve=>pending.push(()=>resolve(new Response(new Blob(['jpeg'],{type:'image/jpeg'}),{headers:{'content-type':'image/jpeg'}}))));}};
 vm.createContext(c);vm.runInContext(source,c);const run=code=>vm.runInContext(code,c);
 assert.equal(run('privateAssetPath("https://elsewhere.test/thumb/1")'),null);
 assert.equal(run('privateAssetPath("/api/private")'),null);
 assert.equal(run('privateAssetPath("/thumb/1")'),'/thumb/1');
 const first=run('privateAssetURL("/thumb/1")');assert.equal(first,run('privateAssetURL("/thumb/1")'));
 const requests=[first];for(let i=2;i<=8;i++)requests.push(run(`privateAssetURL('/thumb/${i}')`));
 assert.equal(calls.length,4);assert.equal(run('privateAssetState.active'),4);
 for(const call of calls){assert.equal(call.options.cache,'no-store');assert.equal(call.options.headers['X-Privacy-Token'],'qa-token');assert.ok(!call.path.includes('qa-token'));}
 run('resetPrivateAssets();privacyToken=null;state.privacy.revealed=false');
 for(const finish of pending)finish();await Promise.all(requests);await new Promise(resolve=>setTimeout(resolve,10));
 assert.equal(run('privateAssetState.entries.size'),0);assert.equal(run('privateAssetState.bytes'),0);assert.equal(run('privateAssetState.active'),0);
 assert.deepEqual(await Promise.all(requests),Array(8).fill(null));assert.equal(calls.length,4,'reset must not start queued requests');
 c.privacyToken='new-token';c.state.privacy.revealed=true;
 const next=run('privateAssetURL("/thumb/9")');pending.at(-1)();assert.match(await next,/^blob:/);
 assert.equal(run('privateAssetState.entries.size'),1);run('resetPrivateAssets()');assert.equal(revoked.length,1);
 console.log('PASS origin/path restrictions, deduplication, four-request cap, no-store headers, queued reset, late-response discard and blob revocation');
}
main().catch(error=>{console.error(error);process.exitCode=1;});
