import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawn } from 'node:child_process';
import { createHash } from 'node:crypto';
import { chromium, type Page } from '@playwright/test';
import { evidenceRedactor } from './redact.mjs';
import { loadConfig } from './environment.mjs';

function ffmpegPath(): string {
  if (process.env.UIA_PROOF_FFMPEG) return process.env.UIA_PROOF_FFMPEG;
  const executable = chromium.executablePath();
  const browserCache = path.dirname(path.dirname(executable.split(`${path.sep}chrome-`)[0]));
  const roots = [process.env.PLAYWRIGHT_BROWSERS_PATH, browserCache,
    process.platform === 'darwin' ? path.join(os.homedir(), 'Library/Caches/ms-playwright') :
      process.platform === 'win32' ? path.join(process.env.LOCALAPPDATA ?? '', 'ms-playwright') :
        path.join(process.env.XDG_CACHE_HOME ?? path.join(os.homedir(), '.cache'), 'ms-playwright')];
  const binary = process.platform === 'darwin' ? 'ffmpeg-mac' : process.platform === 'win32' ? 'ffmpeg-win64.exe' : 'ffmpeg-linux';
  for (const root of roots) {
    if (!root || !fs.existsSync(root)) continue;
    const versions = fs.readdirSync(root).filter(name => /^ffmpeg-\d+$/u.test(name)).sort().reverse();
    for (const version of versions) {
      const candidate = path.join(root, version, binary);
      if (fs.existsSync(candidate)) return candidate;
    }
  }
  throw new Error('UIA_PROOF_VIDEO_UNAVAILABLE: Playwright ffmpeg not found');
}

/** Capture only a specified editor region after authentication. Frames remain in memory. */
type Region = { boundingBox(): Promise<{ x: number; y: number; width: number; height: number } | null> };
type Checkpoint = (label: string) => Promise<void>;
type ProofAction = (checkpoint: Checkpoint) => Promise<void>;
type Frame = { image: Buffer; width: number; height: number; label?: string };
const fps = 6;
const noCheckpoint: Checkpoint = async () => {};

export async function captureProofVideo(page: Page, region: Region, action: ProofAction, destination: string) {
  const viewport = page.viewportSize();
  const crop = async () => {
    const box = await region.boundingBox();
    if (!box || !viewport) throw new Error('Recording region is unavailable');
    const x = Math.max(0, Math.floor(box.x));
    const y = Math.max(0, Math.floor(box.y));
    const width = Math.floor((Math.min(box.x + box.width, viewport.width) - x) / 2) * 2;
    const height = Math.floor((Math.min(box.y + box.height, viewport.height) - y) / 2) * 2;
    if (width < 20 || height < 20) throw new Error('Recording region is outside viewport');
    return { x, y, width, height };
  };
  const grab = async (label?: string): Promise<Frame> => {
    const clip = await crop();
    const image = await page.screenshot({
      clip, type: 'jpeg', quality: 80, scale: 'css', timeout: 1500,
      mask: page.frames().map(frame => frame.locator('input[type="password"], input[autocomplete="current-password"], input[autocomplete="username"]')),
      maskColor: '#222',
    });
    return { image, width: clip.width, height: clip.height, label };
  };
  const frames = [await grab('操作前')];
  let recording = true;
  let incomplete = false;
  let queue = Promise.resolve();
  const sample = (label?: string) => {
    queue = queue.then(async () => {
      if (!label && !recording) return;
      try {
        frames.push(await grab(label));
      } catch { incomplete = true; }
    });
    return queue;
  };
  let checkpointCount = 0;
  const checkpoint: Checkpoint = async label => {
    if (checkpointCount++ < 10) await sample(label.slice(0, 80) || '操作检查点');
    else incomplete = true;
  };
  const capture = async () => {
    for (let i = 0; recording && i < 180; i++) {
      await new Promise(resolve => setTimeout(resolve, 1000 / fps));
      await sample();
    }
    if (recording) incomplete = true;
  };
  const pending = capture();
  let failure: {error: unknown} | undefined;
  try { await action(checkpoint); } catch (error) { failure = {error}; }
  recording = false;
  await pending;
  await sample('操作结束');
  if (failure) throw failure.error;
  // The visible region may resize or move during an action. Keep the captured
  // pixels at their original size and use one canvas for the whole clip.
  const width = Math.max(...frames.map(frame => frame.width));
  const height = Math.max(...frames.map(frame => frame.height));
  const playback = frames.flatMap(frame => frame.label ? Array<Buffer>(fps * 2).fill(frame.image) : [frame.image]);
  fs.mkdirSync(path.dirname(destination), { recursive: true, mode: 0o700 });
  const child = spawn(ffmpegPath(), ['-hide_banner', '-loglevel', 'error', '-y', '-f', 'image2pipe', '-framerate', String(fps),
    '-vcodec', 'mjpeg', '-i', 'pipe:0', '-an', '-vf', `pad=${width}:${height}:0:0:color=0xf6f8fc`,
    '-c:v', 'libvpx-vp9', '-pix_fmt', 'yuv420p', destination], { stdio: ['pipe', 'ignore', 'pipe'] });
  let errors = '';
  child.stderr.on('data', data => { errors += String(data).slice(0, 2000); });
  const completed = new Promise<void>((resolve, reject) => {
    child.once('error', reject);
    child.once('close', code => code === 0 ? resolve() : reject(new Error(`UIA_PROOF_VIDEO_UNAVAILABLE: encoder failed ${code}: ${errors}`)));
  });
  child.stdin.on('error', () => {});
  try {
    for (const frame of playback) {
      if (!child.stdin.write(frame)) await Promise.race([completed, new Promise(resolve => child.stdin.once('drain', resolve))]);
    }
    child.stdin.end();
    await completed;
    fs.chmodSync(destination, 0o600);
  } catch (error) {
    child.stdin.destroy();
    child.kill();
    fs.rmSync(destination, { force: true });
    throw error;
  }
  return { duration_ms: Math.round(playback.length * 1000 / fps),
    incomplete, checkpoints: frames.filter(frame => frame.label) };
}

/** Keep candidate clips outside delivered reports until their contents are inspected. */
export async function recordProofVideo(page: Page, region: Region, assertion: string, action: ProofAction, clip = ''): Promise<void> {
  let started = false;
  let actionFailure: {error: unknown} | undefined;
  const execute = async (checkpoint: Checkpoint) => {
    started = true;
    try { await action(checkpoint); } catch (error) { actionFailure = {error}; }
  };
  const { UIA_RESULTS_DIR: results, UIA_BATCH_ID: batch, UIA_CASE_ID: caseId } = process.env;
  if (!results || !batch || !caseId || !/^[\w.-]+$/u.test(batch) || !/^[\w.-]+$/u.test(caseId) || !/^A[1-9]\d*$/u.test(assertion) || (clip && !/^[a-z0-9_]+$/u.test(clip))) {
    await execute(noCheckpoint);
    if (actionFailure) throw actionFailure.error;
    return;
  }
  const run = path.resolve(results, '../..');
  if (path.resolve(results) !== path.join(run, 'batches', batch)) {
    await execute(noCheckpoint);
    if (actionFailure) throw actionFailure.error;
    return;
  }
  const directory = path.join(run, 'proof-video-quarantine', batch);
  const stem = `${caseId}-${assertion}${clip ? '-' + clip : ''}`;
  const destination = path.join(directory, `${stem}.webm`);
  try {
    const capture = await captureProofVideo(page, region, execute, destination);
    const sha256 = createHash('sha256').update(fs.readFileSync(destination)).digest('hex');
    const clean = evidenceRedactor(loadConfig());
    const checkpoints = capture.checkpoints.map(({image, label}, i) => {
      const filename = path.join(directory, `${stem}-frame-${i + 1}.jpg`);
      fs.writeFileSync(filename, image, {mode: 0o600});
      return { label: clean(label).slice(0, 80), file: path.relative(run, filename).split(path.sep).join('/'),
        sha256: createHash('sha256').update(image).digest('hex') };
    });
    fs.writeFileSync(path.join(directory, `${stem}.json`), JSON.stringify({ batch_id: batch, case_id: caseId,
      assertion_id: assertion, clip_id: clip, sha256, file: path.relative(run, destination).split(path.sep).join('/'),
      duration_ms: capture.duration_ms, incomplete: capture.incomplete, checkpoints }, null, 2), { mode: 0o600 });
  } catch (error) {
    if (!started) await execute(noCheckpoint);
    try {
      fs.mkdirSync(directory, { recursive: true, mode: 0o700 });
      const clean = evidenceRedactor(loadConfig());
      fs.writeFileSync(path.join(directory, `${stem}.error.json`), JSON.stringify({batch_id: batch,
        case_id: caseId, assertion_id: assertion, clip_id: clip, error: clean(String(error)).slice(0, 500)}), {mode: 0o600});
    } catch { /* Recording diagnostics do not change the test result. */ }
  }
  if (actionFailure) throw actionFailure.error;
}
