import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { Response } from 'node-fetch';
import { writeVideoResult } from '../scripts/provider-video-result.mjs';

const mp4 = Buffer.concat([
  Buffer.from([0, 0, 0, 24]),
  Buffer.from('ftyp'),
  Buffer.from('isom'),
  Buffer.from([0, 0, 2, 0]),
  Buffer.from('isomiso2'),
]);

async function withDir(fn) {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'r2v-video-result-'));
  try { await fn(dir); } finally { await fs.rm(dir, { recursive: true, force: true }); }
}

test('saves SDK base64 discriminator data', async () => withDir(async (dir) => {
  const output = path.join(dir, 'clip.mp4');
  const bytes = Buffer.from(mp4).toString('base64');
  const size = await writeVideoResult({ type: 'base64', data: bytes }, output);
  assert.equal(size, mp4.length);
  assert.deepEqual(await fs.readFile(output), mp4);
}));

test('saves SDK binary discriminator data', async () => withDir(async (dir) => {
  const output = path.join(dir, 'clip.mp4');
  const size = await writeVideoResult({ type: 'binary', data: new Uint8Array(mp4) }, output);
  assert.equal(size, mp4.length);
  assert.deepEqual(await fs.readFile(output), mp4);
}));

test('streams an allowlisted HTTPS URL result', async () => withDir(async (dir) => {
  const output = path.join(dir, 'clip.mp4');
  let requestUrl;
  const fetchImpl = async (url, options) => {
    requestUrl = url.toString();
    assert.equal(options.redirect, 'error');
    return new Response(mp4, { headers: { 'content-length': String(mp4.length) } });
  };
  const size = await writeVideoResult(
    { type: 'url', url: 'https://download.example.test/result.mp4' },
    output,
    { fetchImpl, allowedHosts: ['download.example.test'] },
  );
  assert.equal(size, mp4.length);
  assert.equal(requestUrl, 'https://download.example.test/result.mp4');
  assert.deepEqual(await fs.readFile(output), mp4);
}));

test('rejects an untrusted or non-HTTPS result URL before fetching', async () => withDir(async (dir) => {
  let called = false;
  await assert.rejects(
    writeVideoResult(
      { type: 'url', url: 'http://127.0.0.1/private.mp4' },
      path.join(dir, 'clip.mp4'),
      { fetchImpl: async () => { called = true; }, allowedHosts: ['download.example.test'] },
    ),
    /allowlist/,
  );
  assert.equal(called, false);
}));

test('rejects an oversized streamed URL and removes partial output', async () => withDir(async (dir) => {
  const output = path.join(dir, 'clip.mp4');
  const large = Buffer.concat([mp4, Buffer.alloc(2048)]);
  await assert.rejects(
    writeVideoResult(
      { type: 'url', url: 'https://download.example.test/result.mp4' },
      output,
      {
        maxBytes: 1024,
        allowedHosts: ['download.example.test'],
        fetchImpl: async () => new Response(large),
      },
    ),
    /size limit/,
  );
  await assert.rejects(fs.stat(output), { code: 'ENOENT' });
}));

test('rejects malformed MP4 bytes', async () => withDir(async (dir) => {
  await assert.rejects(
    writeVideoResult(
      { type: 'binary', data: new Uint8Array(Buffer.from('not an mp4 file')) },
      path.join(dir, 'bad.mp4'),
    ),
    /MP4 ftyp signature/,
  );
}));
