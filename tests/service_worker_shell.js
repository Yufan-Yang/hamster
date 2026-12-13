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
