import assert from 'node:assert/strict';
import fs from 'node:fs';
import http from 'node:http';
import path from 'node:path';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';
import { gzipSync } from 'node:zlib';

const root = path.resolve(process.env.DEPENDENCY_TEST_ROOT || fileURLToPath(new URL('..', import.meta.url)));
const require = createRequire(path.join(root, 'package.json'));
const lock = JSON.parse(fs.readFileSync(path.join(root, 'package-lock.json'), 'utf8'));
const express = require('express');
const qs = require('qs');
const { XMLParser, XMLValidator } = require('fast-xml-parser');
const expected = { 'body-parser': '1.20.9', qs: '6.17.1', 'fast-xml-parser': '5.12.1' };
for (const [name, version] of Object.entries(expected)) {
  const installed = JSON.parse(fs.readFileSync(path.join(root, 'node_modules', name, 'package.json'), 'utf8'));
  assert.equal(installed.version, version, `${name}: reviewed patched version required`);
  assert.equal(lock.packages[`node_modules/${name}`].version, installed.version);
}

assert.equal(qs.stringify({ a: [{ toString: 'synthetic-non-callable' }] }, { arrayFormat: 'comma' }), 'a=%5Bobject%20Object%5D');
assert.deepEqual(qs.parse('plan=standard&__proto__[syntheticPollution]=x'), { plan: 'standard' });
assert.equal({}.syntheticPollution, undefined);
const xml = '<ns:xmlszamlavalasz xmlns:ns="urn:synthetic"><ns:sikeres>true</ns:sikeres><ns:szamlaszam>TEST-0001</ns:szamlaszam></ns:xmlszamlavalasz>';
assert.equal(XMLValidator.validate(xml), true);
const parser = new XMLParser({ removeNSPrefix: true, parseTagValue: false, processEntities: false });
assert.deepEqual(parser.parse(xml).xmlszamlavalasz, { sikeres: 'true', szamlaszam: 'TEST-0001' });
assert(XMLValidator.validate('<root a="' + 'x'.repeat(8192) + '></root>').err);

const app = express();
app.get('/health', (_req, res) => res.json({ ok: true }));
app.post('/json', express.json(), (req, res) => res.json(req.body));
app.post('/raw', express.raw({ type: 'application/json' }), (req, res) => res.json({ bytes: req.body.length }));
app.use((error, _req, res, _next) => res.status(error.status || 500).json({ rejected: true }));
const server = app.listen(0, '127.0.0.1');
await new Promise((resolve, reject) => { server.once('listening', resolve); server.once('error', reject); });
function request(route, chunks, compressed = false) {
  return new Promise((resolve, reject) => {
    const req = http.request({ hostname: '127.0.0.1', port: server.address().port, path: route,
      method: route === '/health' ? 'GET' : 'POST', headers: { 'Content-Type': 'application/json',
        ...(compressed ? { 'Content-Encoding': 'gzip' } : {}) } }, res => {
      let body = '';
      res.setEncoding('utf8'); res.on('data', chunk => { body += chunk; });
      res.on('end', () => resolve({ status: res.statusCode, body }));
    });
    req.on('error', reject);
    req.setTimeout(3000, () => req.destroy(new Error('Local dependency fixture timed out')));
    req.write(chunks[0]);
    setTimeout(() => { for (const chunk of chunks.slice(1)) req.write(chunk); req.end(); }, 20);
  });
}
const results = [];
try {
  const data = Buffer.from(JSON.stringify({ synthetic: true }));
  const compressed = gzipSync(data);
  for (const [name, route, chunks, encoded] of [
    ['JSON', '/json', [data], false], ['gzip JSON', '/json', [compressed], true],
    ['raw webhook', '/raw', [data], false], ['gzip raw webhook', '/raw', [compressed], true],
    ['gzip JSON trailing bytes', '/json', [compressed, Buffer.from('synthetic-trailer')], true],
    ['gzip raw trailing bytes', '/raw', [compressed, Buffer.from('synthetic-trailer')], true]
  ]) {
    const response = await request(route, chunks, encoded);
    if (chunks.length === 1) {
      assert.equal(response.status, 200);
      assert.deepEqual(JSON.parse(response.body), route === '/json' ? { synthetic: true } : { bytes: data.length });
    } else assert([200, 400, 422].includes(response.status));
    await new Promise(resolve => setTimeout(resolve, 30));
    assert.equal((await request('/health', [Buffer.alloc(0)])).status, 200, `${name}: server must stay alive`);
    results.push(name);
  }
  console.log(JSON.stringify({ passed: true, versions: expected, httpCases: results,
    qsRegression: true, invoiceXmlCompatibility: true, malformedXmlRejected: true,
    scope: 'Synthetic data, loopback HTTP only; no provider calls, database, payments or emails.' }));
} finally {
  await new Promise(resolve => server.close(resolve));
}
