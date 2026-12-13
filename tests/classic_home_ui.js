const assert = require('node:assert/strict'), fs = require('node:fs');
const html = fs.readFileSync('index.html', 'utf8');
for (const retired of ['workspace_shell.js','workspace_shell.css','shellSwitch','enableWorkspaceShell','renderWorkspaceShell']) assert(!html.includes(retired), retired);
for (const path of ['static/workspace_shell.js','static/workspace_shell.css']) assert(!fs.existsSync(path));
for (const entry of ['openFiles()','openContentSearch()','openTransfers()','openPersonalCollections()']) assert(html.includes(entry), entry);
assert(!fs.readFileSync('static/library_views.js','utf8').includes('workspaceShell'));
assert(!fs.readFileSync('static/sw.js','utf8').includes('workspace_shell.'));
console.log('PASS single classic homepage, retired assets removed, file/search/transfer/collection entries retained');
