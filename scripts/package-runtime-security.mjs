import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import fs from 'node:fs/promises';
import path from 'node:path';

const root = process.cwd();
const candidateRoot = path.resolve('tmp/railway-ci-audit-20261205/source');
const previous = JSON.parse(await fs.readFile('output/post-payment-monitoring-2026-11-09/deployment-packages.json', 'utf8'));
const lock = JSON.parse(await fs.readFile(path.join(candidateRoot, 'package-lock.json'), 'utf8'));
const candidate = JSON.parse(await fs.readFile(path.join(candidateRoot, 'package.json'), 'utf8'));
assert.equal(candidate.overrides.qs, '6.17.1');
for (const [name, version] of Object.entries({ 'body-parser': '1.20.9', qs: '6.17.1', 'fast-xml-parser': '5.12.1' })) {
  assert.equal(lock.packages[`node_modules/${name}`].version, version);
}
async function inventory(directory, prefix = '') {
  const result = {};
  for (const entry of await fs.readdir(path.join(directory, prefix), { withFileTypes: true })) {
    const file = prefix ? `${prefix}/${entry.name}` : entry.name;
    if (entry.isDirectory()) Object.assign(result, await inventory(directory, file));
    else {
      assert(entry.isFile(), `Unsupported release entry: ${file}`);
      assert(!/(^|\/)\.env(?:\.|$)|\.(?:pem|key|dump|log)$|(^|\/)node_modules\//.test(file), `Private/unexpected release file: ${file}`);
      result[file] = createHash('sha256').update(await fs.readFile(path.join(directory, file))).digest('hex');
    }
  }
  return result;
}
const packages = [];
for (const baseline of previous.packages) {
  const source = path.resolve(baseline.target);
  assert(source.startsWith(path.join(root, 'tmp') + path.sep));
  const before = await inventory(source);
  assert.deepEqual(before, baseline.allFileHashes, `Verified ${baseline.role} release has changed`);
  const target = path.resolve(`tmp/deploy-runtime-security-${baseline.role}-20261205`);
  assert(target.startsWith(path.join(root, 'tmp') + path.sep));
  await fs.mkdir(target);
  await fs.cp(source, target, { recursive: true });
  const manifest = JSON.parse(await fs.readFile(path.join(source, 'package.json'), 'utf8'));
  assert.deepEqual(manifest.dependencies, candidate.dependencies);
  assert.deepEqual(manifest.devDependencies, candidate.devDependencies);
  assert.equal(manifest.overrides.qs, '6.16.0');
  manifest.overrides.qs = candidate.overrides.qs;
  await fs.writeFile(path.join(target, 'package.json'), JSON.stringify(manifest, null, 2) + '\n');
  await fs.copyFile(path.join(candidateRoot, 'package-lock.json'), path.join(target, 'package-lock.json'));
  const after = await inventory(target);
  assert.deepEqual(Object.keys(after).sort(), Object.keys(before).sort());
  const changed = Object.keys(after).filter(file => after[file] !== before[file]).sort();
  assert.deepEqual(changed, ['package-lock.json', 'package.json']);
  packages.push({ role: baseline.role, service: baseline.service, baseline: source, target,
    changed, allFileHashes: after });
}
await fs.mkdir('output/runtime-security-2026-12-05', { recursive: true });
await fs.writeFile('output/runtime-security-2026-12-05/deployment-packages.json', JSON.stringify({ packages,
  migrationRequired: false, configurationChanges: false, customerDataIncluded: false }, null, 2));
console.log(JSON.stringify(packages.map(item => ({ role: item.role, files: Object.keys(item.allFileHashes).length,
  changed: item.changed, target: item.target }))));
