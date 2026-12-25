import fs from 'node:fs/promises';
import path from 'node:path';

const DEFAULT_MAX_BYTES = 2 * 1024 * 1024 * 1024;

function allowedHost(hostname, allowedHosts) {
  const host = hostname.toLowerCase();
  return allowedHosts.some((entry) => {
    const value = String(entry).trim().toLowerCase();
    if (!value) return false;
    return value.startsWith('.')
      ? host.endsWith(value) && host !== value.slice(1)
      : host === value;
  });
}

function assertSafeDownloadUrl(rawUrl, allowedHosts) {
  const url = new URL(rawUrl);
  if (
    url.protocol !== 'https:' ||
    url.username ||
    url.password ||
    (url.port && url.port !== '443') ||
    !allowedHost(url.hostname, allowedHosts)
  ) {
    throw new Error('Video result URL is not on the configured HTTPS download allowlist.');
  }
  return url;
}

function decodeInlineVideo(video, maxBytes) {
  const kind = String(video.type || '').toLowerCase();
  if (kind === 'base64') {
    const encoded = video.data ?? video.base64;
    if (typeof encoded !== 'string' || !encoded) {
      throw new Error('Base64 video result has no data.');
    }
    if (encoded.length > Math.ceil(maxBytes * 4 / 3) + 8) {
      throw new Error('Inline video result exceeds the configured size limit.');
    }
    const bytes = Buffer.from(encoded, 'base64');
    if (!bytes.length || bytes.length > maxBytes) {
      throw new Error('Inline video result is empty or exceeds the configured size limit.');
    }
    return bytes;
  }
  if (kind === 'binary') {
    const data = video.data ?? video.uint8Array;
    if (!(data instanceof Uint8Array) && !Buffer.isBuffer(data)) {
      throw new Error('Binary video result does not contain Uint8Array data.');
    }
    const bytes = Buffer.from(data.buffer, data.byteOffset, data.byteLength);
    if (!bytes.length || bytes.length > maxBytes) {
      throw new Error('Binary video result is empty or exceeds the configured size limit.');
    }
    return bytes;
  }
  throw new Error('Unsupported inline video result type: ' + (kind || 'missing'));
}

function assertMp4Header(header) {
  if (header.length < 12 || header.toString('ascii', 4, 8) !== 'ftyp') {
    throw new Error('Downloaded video does not have a valid MP4 ftyp signature.');
  }
}

async function writeInline(bytes, outputPath) {
  assertMp4Header(bytes.subarray(0, 16));
  await fs.mkdir(path.dirname(outputPath), { recursive: true });
  await fs.writeFile(outputPath, bytes, { flag: 'wx' });
  return bytes.length;
}

async function writeUrlResult(video, outputPath, {
  fetchImpl,
  maxBytes,
  allowedHosts,
}) {
  if (typeof video.url !== 'string' || !video.url) {
    throw new Error('URL video result has no URL.');
  }
  const url = assertSafeDownloadUrl(video.url, allowedHosts);
  const response = await fetchImpl(url, {
    method: 'GET',
    redirect: 'error',
    signal: AbortSignal.timeout(120000),
  });
  if (!response.ok) {
    throw new Error('Provider video download failed: HTTP ' + response.status);
  }
  const declared = Number(response.headers.get('content-length') || 0);
  if (declared > maxBytes) {
    throw new Error('Provider video result exceeds the configured size limit.');
  }
  if (!response.body) {
    throw new Error('Provider video download returned an empty response body.');
  }

  await fs.mkdir(path.dirname(outputPath), { recursive: true });
  const handle = await fs.open(outputPath, 'wx');
  const reader = response.body.getReader();
  let total = 0;
  let header = Buffer.alloc(0);
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      const chunk = Buffer.from(value);
      total += chunk.length;
      if (total > maxBytes) {
        throw new Error('Provider video result exceeded the configured size limit while streaming.');
      }
      if (header.length < 16) {
        header = Buffer.concat([header, chunk.subarray(0, 16 - header.length)]);
      }
      await handle.write(chunk);
    }
    assertMp4Header(header);
    if (total === 0) throw new Error('Provider video download returned an empty file.');
    return total;
  } catch (error) {
    await reader.cancel().catch(() => {});
    await handle.close();
    await fs.unlink(outputPath).catch(() => {});
    throw error;
  } finally {
    try { await handle.close(); } catch {}
  }
}

/**
 * Save one AI SDK getVideoStatus video result.
 * AI SDK 7 status results are discriminated as url, base64, or binary.
 * Provider URLs are treated as untrusted and must match an explicit HTTPS host allowlist.
 */
export async function writeVideoResult(video, outputPath, options = {}) {
  if (!video || typeof video !== 'object' || !outputPath) {
    throw new Error('A video result and output path are required.');
  }
  const maxBytes = Number(options.maxBytes || process.env.VIDEO_RESULT_MAX_BYTES || DEFAULT_MAX_BYTES);
  if (!Number.isSafeInteger(maxBytes) || maxBytes < 1024) {
    throw new Error('VIDEO_RESULT_MAX_BYTES must be an integer of at least 1024 bytes.');
  }
  const allowedHosts = options.allowedHosts || (
    process.env.VIDEO_RESULT_ALLOWED_HOSTS || 'ai-gateway.vercel.sh'
  ).split(',').map((value) => value.trim()).filter(Boolean);

  const type = String(video.type || '').toLowerCase();
  if (type === 'url') {
    return writeUrlResult(video, outputPath, {
      fetchImpl: options.fetchImpl || fetch,
      maxBytes,
      allowedHosts,
    });
  }
  const bytes = decodeInlineVideo(video, maxBytes);
  return writeInline(bytes, outputPath);
}
