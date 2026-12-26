// A missing precache resource rejects the entire service-worker installation.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const worker = fs.readFileSync('static/sw.js', 'utf8');
const shell = vm.runInNewContext(worker.match(/const SHELL = (\[.*?\]);/)[1]);
for (const path of shell) {
  assert(path === '/' || (path.startsWith('/static/') && fs.statSync('.' + path).isFile()), path);
}
const html = fs.readFileSync('index.html', 'utf8');
for (const match of html.matchAll(/<(?:script\b[^>]*\bsrc|link\b[^>]*\bhref)=["'](\/static\/[^"']+)/g)) {
  const path = match[1].split('?')[0];
  assert(shell.includes(path), 'Offline shell is missing ' + path);
}
assert.equal(new Set(shell).size, shell.length);
console.log(`PASS ${shell.length} offline shell resources exist and include page scripts/styles`);

// The fallback must never turn an authentication error or a private media request into a cached page.
(async () => {
  let value, cached, timeout;
  const listeners = {}, origin = 'https://localhost';
  const cacheName = JSON.parse(worker.match(/const CACHE = (".*?");/)[1]);
  const shellResponse = new Response('shell');
  const caches = {
    match: async (key, opts) => { assert.equal(opts.cacheName,cacheName); return cached; },
    open: async () => ({put: async () => {}}),
  };
  vm.runInNewContext(worker, {self:{addEventListener:(type,cb)=>listeners[type]=cb},location:{origin},
    URL,caches,fetch:()=>value,setTimeout:cb=>{timeout=cb;},clearTimeout(){}});
  function request(path,mode='navigate') {
    let result;
    listeners.fetch({request:{method:'GET',url:origin+path,mode}, respondWith:r=>{result=r;}, waitUntil(){}});
    return result;
  }
  cached=shellResponse;
  for(const path of ['/api/goals','/s/test','/play/1/0','/subs/1/0/0','/static/not-in-manifest']) {
    assert.equal(request(path),undefined);
  }
  for(const status of [401,403,404,502,503,504]) {
    value=Promise.resolve(new Response('',{status}));
    assert.equal((await request('/')).status, status<500 ? status : 200);
  }
  cached=null;
  assert.equal((await request('/')).status,504);
  cached=shellResponse;
  value=new Promise(()=>{});
  const stalled=request('/static/motion.css?v=1','cors');
  timeout();
  assert.equal(await stalled,shellResponse);
  console.log('PASS stalled shell, server errors, cache miss and protected paths');
})().catch(error=>{console.error(error);process.exitCode=1;});
