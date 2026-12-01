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
export async function captureProofVideo(page: Page, region: Region, action: () => Promise<void>, destination: string): Promise<void> {
  const box = await region.boundingBox();
  const viewport = page.viewportSize();
  if (!box || !viewport) throw new Error('UIA_PROOF_VIDEO_UNAVAILABLE: recording region is not visible');
  const x = Math.max(0, Math.floor(box.x));
  const y = Math.max(0, Math.floor(box.y));
  const width = Math.floor((Math.min(box.x + box.width, viewport.width) - x) / 2) * 2;
  const height = Math.floor((Math.min(box.y + box.height, viewport.height) - y) / 2) * 2;
  if (width < 20 || height < 20) throw new Error('UIA_PROOF_VIDEO_UNAVAILABLE: recording region is outside viewport');
  const frames: Buffer[] = [];
  let recording = true;
  let captureError: unknown;
  const grab = async () => {
    const current = await region.boundingBox();
    if (!current) throw new Error('UIA_PROOF_VIDEO_UNAVAILABLE: recording region disappeared');
    const currentX = Math.max(0, Math.floor(current.x));
    const currentY = Math.max(0, Math.floor(current.y));
    const currentWidth = Math.floor((Math.min(current.x + current.width, viewport.width) - currentX) / 2) * 2;
    const currentHeight = Math.floor((Math.min(current.y + current.height, viewport.height) - currentY) / 2) * 2;
    if (currentWidth < 20 || currentHeight < 20) throw new Error('UIA_PROOF_VIDEO_UNAVAILABLE: recording region left viewport');
    const clip = { x: currentX, y: currentY, width: currentWidth, height: currentHeight };
    return page.screenshot({ clip, type: 'jpeg', quality: 70, animations: 'disabled',
      mask: page.frames().map(frame => frame.locator('input[type="password"], input[autocomplete="current-password"], input[autocomplete="username"]')),
      maskColor: '#222' });
  };
  frames.push(await grab());
  const capture = async () => {
    while (recording && frames.length < 120) {
      await new Promise(resolve => setTimeout(resolve, 250));
      if (!recording) break;
      try {
        frames.push(await grab());
      } catch (error) { captureError = error; break; }
    }
  };
  const pending = capture();
  let actionError: unknown;
  try { await action(); } catch (error) { actionError = error; }
  if (!actionError) await new Promise(resolve => setTimeout(resolve, 750));
  recording = false;
  await pending;
  if (actionError) throw actionError;
  if (frames.length >= 120) throw new Error('UIA_PROOF_VIDEO_UNAVAILABLE: recording limit reached');
  if (captureError) throw new Error(`UIA_PROOF_VIDEO_UNAVAILABLE: frame capture failed: ${String(captureError)}`);
  if (frames.length < 2) throw new Error('UIA_PROOF_VIDEO_UNAVAILABLE: insufficient captured frames');
  fs.mkdirSync(path.dirname(destination), { recursive: true, mode: 0o700 });
  const child = spawn(ffmpegPath(), ['-hide_banner', '-loglevel', 'error', '-y', '-f', 'image2pipe', '-framerate', '4',
    '-vcodec', 'mjpeg', '-i', 'pipe:0', '-an', '-vf', `scale=${width}:${height}`,
    '-c:v', 'libvpx-vp9', '-pix_fmt', 'yuv420p', destination], { stdio: ['pipe', 'ignore', 'pipe'] });
  let errors = '';
  child.stderr.on('data', data => { errors += String(data).slice(0, 2000); });
  const completed = new Promise<void>((resolve, reject) => {
    child.once('error', reject);
    child.once('close', code => code === 0 ? resolve() : reject(new Error(`UIA_PROOF_VIDEO_UNAVAILABLE: encoder failed ${code}: ${errors}`)));
  });
  child.stdin.on('error', () => {});
  try {
    for (const frame of frames) {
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
}

/** Keep candidate clips outside delivered reports until their contents are inspected. */
export async function recordProofVideo(page: Page, region: Region, assertion: string, action: () => Promise<void>, clip = ''): Promise<void> {
  let started = false;
  let actionFailure: unknown;
  const execute = async () => {
    started = true;
    try { await action(); } catch (error) { actionFailure = error; throw error; }
  };
  const { UIA_RESULTS_DIR: results, UIA_BATCH_ID: batch, UIA_CASE_ID: caseId } = process.env;
  if (!results || !batch || !caseId || !/^[\w.-]+$/u.test(batch) || !/^[\w.-]+$/u.test(caseId) || !/^A[1-9]\d*$/u.test(assertion) || (clip && !/^[a-z0-9_]+$/u.test(clip))) {
    await execute();
    return;
  }
  const run = path.resolve(results, '../..');
  if (path.resolve(results) !== path.join(run, 'batches', batch)) { await execute(); return; }
  const directory = path.join(run, 'proof-video-quarantine', batch);
  const stem = `${caseId}-${assertion}${clip ? '-' + clip : ''}`;
  const destination = path.join(directory, `${stem}.webm`);
  try { await captureProofVideo(page, region, execute, destination); }
  catch (error) {
    if (actionFailure) throw actionFailure;
    if (!started) await execute();
    try {
      fs.mkdirSync(directory, { recursive: true, mode: 0o700 });
      const clean = evidenceRedactor(loadConfig());
      fs.writeFileSync(path.join(directory, `${stem}.error.json`), JSON.stringify({batch_id: batch,
        case_id: caseId, assertion_id: assertion, clip_id: clip, error: clean(String(error)).slice(0, 500)}), {mode: 0o600});
    } catch { /* Recording diagnostics do not change the test result. */ }
    return;
  }
  try {
    const sha256 = createHash('sha256').update(fs.readFileSync(destination)).digest('hex');
    fs.writeFileSync(path.join(directory, `${stem}.json`), JSON.stringify({ batch_id: batch, case_id: caseId,
      assertion_id: assertion, clip_id: clip, sha256, file: path.relative(run, destination).split(path.sep).join('/') }, null, 2), { mode: 0o600 });
  } catch {
    try { fs.rmSync(destination, { force: true }); } catch { /* Candidate stays outside delivered reports. */ }
  }
}
