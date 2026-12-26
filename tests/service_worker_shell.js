// A missing precache resource rejects the entire service-worker installation.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const worker = fs.readFileSync('static/sw.js', 'utf8');
const shell = JSON.parse(worker.match(/const SHELL = (\[.*?\]);/s)[1]);
for (const url of shell) {
  const path = url.split('?')[0];
  assert(url === '/' || (path.startsWith('/static/') && fs.statSync('.' + path).isFile() && url.includes('?v=')), url);
}
const html = fs.readFileSync('index.html', 'utf8');
const assets = [...html.matchAll(/["'](\/static\/[\w./-]+\.(?:m?js|css|png|woff2)(?:\?[^"']*)?)["']/g)].map(m=>m[1]);
assert.deepEqual(new Set(shell),new Set(['/',...assets]), 'Versioned shell URLs must equal the application assets');
assert.equal(new Set(shell).size, shell.length);
console.log(`PASS ${shell.length} offline shell resources exist and include page scripts/styles`);

// Exercise the actual error handler, including the insertion point and legacy URLs.
const fallback = html.match(/<link rel="stylesheet" href="\/static\/sections\.css\?[^"]+"\s+data-fallback="([^"]+)"\s+onerror="([^"]+)"/);
assert(fallback);
const inserted = [];
const link = {dataset:{fallback:fallback[1]},before:node=>inserted.push(node)};
const document = {createElement:tag=>{assert.equal(tag,'link');return {};}};
vm.runInNewContext('(function(){' + fallback[2] + '}).call(link)',{link,document});
const manifest = fs.readFileSync('static/sections.css','utf8');
const imports = [...manifest.matchAll(/@import "(\/static\/[\w-]+\.css)\?/g)].map(m=>m[1]);
assert.equal(imports.length,15);
assert.deepEqual(inserted.map(node=>node.href),imports);
assert(inserted.every(node=>node.rel==='stylesheet'));
assert.equal(link.onerror,null);
console.log('PASS failed style bundle falls back to the original unversioned sheets in order');

// The fallback must never turn an authentication error or a private media request into a cached page.
(async () => {
  let value, cached, timeout;
  const listeners = {}, origin = 'https://localhost', writes = [], pending = [];
  const cacheName = JSON.parse(worker.match(/const CACHE = (".*?");/)[1]);
  const shellResponse = new Response('shell');
  const caches = {
    match: async (key, opts) => { assert.equal(opts.cacheName,cacheName); return cached; },
    open: async () => ({put: async key => {writes.push(key);}}),
  };
  vm.runInNewContext(worker, {self:{addEventListener:(type,cb)=>listeners[type]=cb},location:{origin},
    URL,caches,fetch:()=>value,setTimeout:cb=>{timeout=cb;},clearTimeout(){}});
  function request(path,mode='navigate') {
    let result;
    listeners.fetch({request:{method:'GET',url:origin+path,mode}, respondWith:r=>{result=r;}, waitUntil:p=>pending.push(p)});
    return result;
  }
  cached=shellResponse;
  for (const url of ['/', '/static/motion.css?v=1']) {
    value=Promise.resolve(new Response('future'));
    assert.equal(await (await request(url)).text(),'future');
  }
  await Promise.all(pending);
  assert.deepEqual(writes,[], 'Successful requests must not partially upgrade an installed shell');
  console.log('PASS online responses do not overwrite the offline snapshot');
  for(const path of ['/api/goals','/s/test','/play/1/0','/subs/1/0/0','/static/not-in-manifest',
    '/static/motion.css','/static/motion.css?v=other']) {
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
