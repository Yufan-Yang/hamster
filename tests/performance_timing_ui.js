// Exercise the actual homepage timing helper without network or a browser dependency.
const assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm');
const html = fs.readFileSync(require('node:path').join(__dirname, '../index.html'), 'utf8');
const source = html.slice(html.indexOf('const libraryBootTimings ='), html.indexOf('async function refresh(options'));
function fixture({hidden=false, missingCrypto=false, suspended=false}={}) {
  const samples=[], frames=[], timers=new Map();let counter=0;
  const context={performance:{now:()=>100}, document:{hidden}, Blob:class {constructor(parts){this.text=parts.join('');}},
    navigator:{sendBeacon:(url,blob)=>samples.push(JSON.parse(blob.text))},
    crypto: missingCrypto ? undefined : {getRandomValues:array=>array.fill(3)}, Uint8Array,
    requestAnimationFrame:fn=>frames.push(fn),setTimeout:fn=>{timers.set(++counter,fn);return counter;},clearTimeout:id=>timers.delete(id)};
  vm.createContext(context);vm.runInContext(source,context);
  return {context,samples,run(code){return vm.runInContext(code,context);},paint(){while(frames.length)frames.shift()();},expire(){[...timers.values()].forEach(fn=>fn());}};
}
for(const outcome of ['ready','empty','error','cancelled','permission']) {
  const f=fixture();f.run(`var timing=libraryTiming(true);timing.mark('headers');timing.finish('${outcome}');timing.finish('error')`);f.paint();f.expire();
  assert.equal(f.samples.length,1);assert.equal(f.samples[0].outcome,outcome);assert.match(f.samples[0].id,/^[a-f0-9]{32}$/);
}
const fallback=fixture({missingCrypto:true});fallback.run("libraryTiming(true).finish('ready')");fallback.paint();assert.equal(fallback.samples.length,1);assert.match(fallback.samples[0].id,/^[a-f0-9]{32}$/);
const hidden=fixture({hidden:true});hidden.run("libraryTiming(true).finish('ready')");assert.equal(hidden.samples[0].outcome,'hidden');
const suspended=fixture();suspended.run("libraryTiming(true).finish('ready')");suspended.expire();suspended.paint();assert.equal(suspended.samples.length,1);assert.equal(suspended.samples[0].outcome,'paint_timeout');
for(const options of [{missingCrypto:true},{}]){const f=fixture(options);f.run('libraryTiming(false).finish("ready")');f.paint();assert.equal(f.samples.length,0);}
console.log('PASS timing success, empty, errors, cancellation, hidden frames, timeout and optional APIs');

{
  const f=fixture();
  f.run('libraryTiming(false).finish("empty"); const first=libraryTiming(true); libraryTiming(true).finish("error"); first.finish("ready")');
  f.paint();
  assert.deepEqual(f.samples.map(s=>s.initial),[0,1]);
  assert.ok(f.samples.every(s=>s.finished_ms>=s.started));
}
