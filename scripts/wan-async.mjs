import fs from 'node:fs/promises';
import {
  experimental_startVideo as startVideo,
  experimental_getVideoStatus as getVideoStatus
} from 'ai';

const [action, inputPath, outputPath] = process.argv.slice(2);
if (!process.env.AI_GATEWAY_API_KEY) {
  throw new Error('AI_GATEWAY_API_KEY is not configured.');
}
if (!action || !inputPath) {
  throw new Error('Usage: wan-async.mjs start|status input.json [output.mp4]');
}

const input = JSON.parse(await fs.readFile(inputPath, 'utf8'));
const model = input.model || 'alibaba/wan-v3.0-video';

if (action === 'start') {
  const { operation } = await startVideo({
    model,
    prompt: input.prompt,
    duration: input.duration,
    aspectRatio: input.aspectRatio,
    resolution: input.resolution
  });
  if (!operation || typeof operation !== 'object') {
    throw new Error('AI Gateway did not return a serializable operation.');
  }
  process.stdout.write(JSON.stringify({ status: 'RUNNING', operation }));
} else if (action === 'status') {
  if (!input.operation || typeof input.operation !== 'object') {
    throw new Error('A persisted provider operation is required.');
  }
  const result = await getVideoStatus(model, { operation: input.operation });
  const status = String(result.status || 'unknown').toLowerCase();

  if (status === 'completed') {
    const video = result.videos?.[0] || result.video;
    if (!video) throw new Error('Provider reports completion without a video.');
    let bytes = video.uint8Array;
    if (!bytes && video.base64) bytes = Buffer.from(video.base64, 'base64');
    if (!bytes && video.url) {
      const response = await fetch(video.url);
      if (!response.ok) throw new Error('Provider video download failed: HTTP ' + response.status);
      bytes = new Uint8Array(await response.arrayBuffer());
    }
    if (!bytes || !outputPath) {
      throw new Error('Completed provider response has no downloadable video bytes.');
    }
    await fs.writeFile(outputPath, bytes);
    process.stdout.write(JSON.stringify({ status: 'COMPLETED', bytes: bytes.length }));
  } else if (status === 'failed' || status === 'error') {
    process.stdout.write(JSON.stringify({
      status: 'FAILED',
      error: String(result.error || result.message || 'Provider generation failed.')
    }));
  } else {
    process.stdout.write(JSON.stringify({ status: 'RUNNING' }));
  }
} else {
  throw new Error('Action must be start or status.');
}
