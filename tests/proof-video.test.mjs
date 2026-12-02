import assert from 'node:assert/strict';
import {spawnSync} from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import {fileURLToPath, pathToFileURL} from 'node:url';

const runner = fileURLToPath(new URL('../assets/playwright-runner/', import.meta.url));

test('preserves the proportions of a region that resizes and plays the resulting video', () => {
  const directory = fs.mkdtempSync(path.join(os.tmpdir(), 'uia-proof-video-'));
  try {
    const video = path.join(directory, 'clip.webm');
    const config = path.join(directory, 'playwright.config.mjs');
    const localReport = path.join(directory, 'report.html');
    fs.writeFileSync(localReport, '<video controls preload="metadata" src="clip.webm"></video>');
    fs.writeFileSync(config, `export default {testDir: '.', workers: 1, timeout: 30000};`);
    fs.writeFileSync(path.join(directory, 'clip.spec.mjs'), `
      import fs from 'node:fs';
      import assert from 'node:assert/strict';
      import {test, expect} from ${JSON.stringify(path.join(runner, 'node_modules/@playwright/test/index.mjs'))};
      import {captureProofVideo, recordProofVideo} from ${JSON.stringify(path.join(runner, 'support/proof-video.ts'))};
      test('clip', async ({page}) => {
        await page.setContent('<div id="region" style="position:relative;width:320px;height:200px">' +
          '<div contenteditable="true">Before</div>' +
          '<div style="position:absolute;top:20px;left:20px;width:40px;height:40px;background:#d010af"></div></div>');
        const region = page.locator('#region');
        const evidence = await captureProofVideo(page, region, async checkpoint => {
          await region.locator('[contenteditable]').fill('After');
          await region.evaluate(el => { el.style.height = '240px'; });
          await checkpoint('区域展开');
          await region.evaluate(el => { el.style.height = '100px'; });
          await checkpoint('区域收起');
        }, ${JSON.stringify(video)});
        assert.equal(evidence.checkpoints.length, 4);
        assert.ok(evidence.duration_ms >= 6000);
        await page.goto(${JSON.stringify(pathToFileURL(localReport).href)});
        const player = page.locator('video');
        await player.evaluate(video => video.play());
        await expect.poll(() => player.evaluate(video => video.currentTime)).toBeGreaterThan(0.2);
        assert.ok(await player.evaluate(video => Number.isFinite(video.duration) && video.duration >= 6));

        // Load both assets from the same test origin so decoded pixels can be inspected.
        await page.route('http://uia-proof.test/**', route => route.request().url().endsWith('.webm')
          ? route.fulfill({path: ${JSON.stringify(video)}, contentType: 'video/webm'})
          : route.fulfill({body: '<video preload="auto" src="clip.webm"></video>', contentType: 'text/html'}));
        await page.goto('http://uia-proof.test/report');
        const decoded = await page.locator('video').evaluate(async video => {
          if (video.readyState < 2) await new Promise(resolve => video.addEventListener('loadeddata', resolve, {once:true}));
          const seeked = new Promise(resolve => video.addEventListener('seeked', resolve, {once:true}));
          video.currentTime = video.duration - .2;
          await seeked;
          const canvas = document.createElement('canvas');
          canvas.width = video.videoWidth;
          canvas.height = video.videoHeight;
          const ctx = canvas.getContext('2d');
          ctx.drawImage(video, 0, 0);
          const bytes = ctx.getImageData(0, 0, canvas.width, canvas.height).data;
          let left = canvas.width, top = canvas.height, right = -1, bottom = -1;
          for (let y = 0; y < canvas.height; y++) for (let x = 0; x < canvas.width; x++) {
            const i = 4 * (y * canvas.width + x);
            if (bytes[i] > 165 && bytes[i+1] < 80 && bytes[i+2] > 110) {
              left = Math.min(left, x); top = Math.min(top, y);
              right = Math.max(right, x); bottom = Math.max(bottom, y);
            }
          }
          return { width: canvas.width, height: canvas.height, left, top,
            markerWidth: right - left + 1, markerHeight: bottom - top + 1 };
        });
        assert.equal(decoded.width, 320);
        assert.equal(decoded.height, 240);
        for (const [key, value] of Object.entries({left:20, top:20, markerWidth:40, markerHeight:40})) {
          assert.ok(Math.abs(decoded[key] - value) <= 2, JSON.stringify(decoded));
        }
      });
      test('business failure still saves media and rethrows the original error', async ({page}) => {
        process.env.UIA_RESULTS_DIR = ${JSON.stringify(path.join(directory, 'runs/R/batches/B'))};
        process.env.UIA_BATCH_ID = 'B'; process.env.UIA_CASE_ID = 'C';
        await page.setContent('<div id="editor" style="width:320px;height:200px">Before</div>');
        const failure = new Error('same business failure');
        await assert.rejects(recordProofVideo(page, page.locator('#editor'), 'A2', async checkpoint => {
          await page.locator('#editor').evaluate(el => { el.textContent = 'Observed mismatch'; });
          await checkpoint('实际值');
          throw failure;
        }), error => error === failure);
        const metadata = JSON.parse(fs.readFileSync(${JSON.stringify(path.join(directory, 'runs/R/proof-video-quarantine/B/C-A2.json'))}));
        assert.ok(metadata.duration_ms >= 6000);
        assert.ok(metadata.checkpoints.some(frame => frame.label === '实际值'));
      });
      test('video failure still performs the business action', async ({page}) => {
        process.env.UIA_RESULTS_DIR = ${JSON.stringify(path.join(directory, 'runs/R/batches/B'))};
        process.env.UIA_BATCH_ID = 'B'; process.env.UIA_CASE_ID = 'C';
        let actions = 0;
        await recordProofVideo(page, {boundingBox: async () => null}, 'A1', async () => { actions++; });
        if (actions !== 1) throw new Error('business action was not executed exactly once');
      });
    `);
    const result = spawnSync(process.execPath, [path.join(runner, 'node_modules/@playwright/test/cli.js'),
      'test', '--config', config], {cwd: directory, encoding: 'utf8', timeout: 45000});
    assert.ifError(result.error);
    assert.equal(result.status, 0, result.stdout + result.stderr);
    assert.ok(fs.statSync(video).size > 100);
  } finally {
    fs.rmSync(directory, {recursive: true, force: true});
  }
});
