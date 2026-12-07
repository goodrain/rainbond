'use strict';
// Fixed verifier: reads data and invokes only the exact scanned SDK CLIs.
const fs = require('fs');
const path = require('path');
const crypto = require('crypto');
const child = require('child_process');
const [version, architecture, manager] = process.argv.slice(2);
function check(value, message) { if (!value) throw new Error(message); }
function shaFile(filename) {
  const fd = fs.openSync(filename, 'r');
  const hash = crypto.createHash('sha256');
  const buffer = Buffer.alloc(1024 * 1024);
  try { for (;;) { const count = fs.readSync(fd, buffer); if (!count) break; hash.update(buffer.subarray(0, count)); } }
  finally { fs.closeSync(fd); }
  return hash.digest('hex');
}
function inventory(root, rows) {
  const expected = Array.isArray(rows) ? Object.fromEntries(rows.map(row => [row.path, row])) : rows;
  const found = new Set();
  function walk(folder, prefix) {
    for (const entry of fs.readdirSync(folder, { withFileTypes: true })) {
      const relative = prefix ? prefix + '/' + entry.name : entry.name;
      const filename = path.join(folder, entry.name);
      if (entry.isDirectory()) {
        check(Object.keys(expected).some(name => name.startsWith(relative + '/')), 'unexpected empty runtime directory');
        walk(filename, relative); continue;
      }
      const row = expected[relative];
      check(row && !found.has(relative), 'unknown runtime inventory path'); found.add(relative);
      const info = fs.lstatSync(filename);
      if (row.type === 'symlink') check(info.isSymbolicLink() && fs.readlinkSync(filename) === (row.link || row.target), 'runtime symlink changed');
      else check(row.type === 'file' && info.isFile() && info.size === row.bytes && (info.mode & 0o777) === row.mode && shaFile(filename) === row.sha256, 'runtime file changed');
    }
  }
  walk(root, ''); check(found.size === Object.keys(expected).length, 'runtime files missing');
}
check(/^(?:22|24|26)\.\d+\.\d+$/.test(version), 'unsupported SDK version');
check(process.version === 'v' + version && process.arch === (architecture === 'amd64' ? 'x64' : 'arm64'), 'native Node differs');
const node = JSON.parse(fs.readFileSync('/tmp/runtime-node.json', 'utf8'));
const sdk = node.sdks[architecture + '/' + version];
check(sdk && fs.statSync(process.execPath).size === sdk.node_bytes && shaFile(process.execPath) === sdk.node_sha256, 'original Node executable identity changed');
inventory('/layers/paketo-buildpacks_node-engine/node/lib/node_modules/npm', node.files);
const npm = child.execFileSync('npm', ['--version'], { encoding: 'utf8' }).trim();
check(npm === node.npm_version, 'npm CLI version differs from sealed data');
let pnpm;
if (manager === 'pnpm') {
  const profile = JSON.parse(fs.readFileSync('/tmp/runtime-pnpm.json', 'utf8'));
  inventory('/layers/goodrain_pnpm-install/pnpm/package', profile.files);
  pnpm = child.execFileSync('pnpm', ['--version'], { encoding: 'utf8' }).trim();
  check(pnpm === profile.version, 'requested PNPM version was changed');
}
console.log(JSON.stringify({ node: version, npm, pnpm, inventory_verified: true }));
