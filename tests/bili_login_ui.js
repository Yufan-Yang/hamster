// node tests/bili_login_ui.js — only simulated requests, files and timers.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const html = fs.readFileSync(path.join(__dirname, '..', 'index.html'), 'utf8');
function slice(start, end) {
  const a = html.indexOf(start), b = html.indexOf(end, a);
  assert(a >= 0 && b > a, start);
  return html.slice(a, b);
}
const script = slice('function revealLayer(', 'function toast(')
  + slice('let biliLoginTimer', '/* ---------- 随记:')
  + slice("document.addEventListener('keydown', e => {\n  const modal = visibleModals()", '/* ---------- privacy mode');
const flush = () => new Promise(resolve => setImmediate(resolve));
const qr = login => ({login, qr: 'data:image/png;base64,' + login});

function setup() {
  const calls = [], timers = new Map(), inputs = [], classes = new Set();
  const sheet = {id:'biliLoginSheet', hidden:true,
    classList:{add:c=>classes.add(c), remove:c=>classes.delete(c), contains:c=>classes.has(c)}};
  const body = {innerHTML:'', replaceChildren() {this.innerHTML='';}};
  const nodes = {'#biliLoginSheet':sheet, '#biliLoginBody':body, '#subs':{dataset:{html:'cached'}}, '#biliLoginState':{}};
  let onkey, refreshed = 0, serial = 0;
  const c = vm.createContext({
    storageOwner:'user:test', AbortController, motionPreference:{matches:false}, esc:String,
    $:id=>nodes[id], refresh(){refreshed++;}, toast(){},
    visibleModals:()=>sheet.hidden ? [] : [sheet],
    document:{
      addEventListener(type, fn){assert.equal(type,'keydown');onkey=fn;},
      createElement(){const el={files:[{}],click(){}}; inputs.push(el);return el;}
    },
    FormData:class {append(){}},
    setTimeout(fn, delay){timers.set(++serial,{fn,delay});return serial;},
    clearTimeout(id){timers.delete(id);},
    // Let aborted requests still resolve to cover late replies from an old session.
    fetch:(url, {signal})=>new Promise((resolve,reject)=>calls.push({
      url,signal,reject,respond:data=>resolve({ok:true,json:async()=>data})
    }))
  });
  vm.runInContext(script,c);
  function tick(delay) {
    assert.equal(timers.size,1);
    const [id,timer] = timers.entries().next().value;
    timers.delete(id);assert.equal(timer.delay,delay);timer.fn();
  }
  async function open(login) {
    const started = c.openBiliLogin();
    calls.at(-1).respond(qr(login));
    await started;
    assert.equal(calls.at(-1).url,'/api/bilibili/login/qr/'+login);
    return calls.at(-1);
  }
  return {c,sheet,body,inputs,calls,timers,tick,open,refreshes:()=>refreshed,
    escape:()=>onkey({key:'Escape',preventDefault(){},stopImmediatePropagation(){}})};
}

(async()=>{
  {
    const h = setup();
    const started = h.c.openBiliLogin();
    h.escape();
    assert(h.calls[0].signal.aborted);
    h.calls[0].respond(qr('late'));
    await started;
    assert.equal(h.body.innerHTML,'');
    assert(h.sheet.hidden);assert.equal(h.calls.length,1);
  }
  {
    const h = setup();
    const old = await h.open('old');
    let finish;
    h.sheet.getAnimations = () => [{transitionProperty:'opacity',finished:new Promise(resolve=>{finish=resolve;})}];
    h.c.closeBiliLogin();
    assert(old.signal.aborted);
    assert.equal(h.body.innerHTML,'');
    const current = await h.open('current');
    old.respond({status:'done'});finish();await flush();
    assert(!h.sheet.hidden);assert.match(h.body.innerHTML,/base64,current/);
    assert.equal(h.refreshes(),0);assert.equal(h.timers.size,0);
    current.respond({status:'scanned'});await flush();
    assert.equal(h.timers.size,1);
    h.escape();
    assert.equal(h.timers.size,0);
  }
  {
    const h = setup();
    (await h.open('test')).respond({status:'waiting'});await flush();
    h.tick(2000);
    h.calls.at(-1).respond({status:'done'});await flush();
    assert.equal(h.refreshes(),1);assert.doesNotMatch(h.body.innerHTML,/<img/);
    h.tick(1200);assert(h.sheet.hidden);
    (await h.open('expired')).respond({status:'expired'});await flush();
    assert.match(h.body.innerHTML,/失效/);assert.doesNotMatch(h.body.innerHTML,/<img/);
    assert.equal(h.timers.size,0);
    const started = h.c.openBiliLogin();
    h.calls.at(-1).reject(Error('offline'));await started;
    assert.match(h.body.innerHTML,/重试/);assert.equal(h.timers.size,0);
  }
  {
    const h = setup();
    const old = await h.open('manual');
    h.c.chooseBiliCookies();
    assert(old.signal.aborted);assert.doesNotMatch(h.body.innerHTML,/<img/);
    old.respond({status:'scanned'});await flush();
    assert.equal(h.timers.size,0);
    const upload = h.inputs[0].onchange(), pending = h.calls.at(-1);
    assert.equal(pending.url,'/api/bilibili/cookies');
    h.c.closeBiliLogin();assert(pending.signal.aborted);
    pending.respond({ok:true});await upload;
    assert.equal(h.refreshes(),0);assert(h.sheet.hidden);
  }
  console.log('PASS login cancellation, late replies, reopen, polling, expiry, offline and manual import');
})().catch(error=>{console.error(error);process.exitCode=1;});
