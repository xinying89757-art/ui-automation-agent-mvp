import assert from 'node:assert/strict';
import {spawnSync} from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import {fileURLToPath} from 'node:url';

const runner = fileURLToPath(new URL('../assets/playwright-runner/', import.meta.url));

test('captures the specified region after the action starts and encodes a video', () => {
  const directory = fs.mkdtempSync(path.join(os.tmpdir(), 'uia-proof-video-'));
  try {
    const video = path.join(directory, 'clip.webm');
    const config = path.join(directory, 'playwright.config.mjs');
    fs.writeFileSync(config, `export default {testDir: '.', workers: 1, timeout: 30000};`);
    fs.writeFileSync(path.join(directory, 'clip.spec.mjs'), `
      import {test} from ${JSON.stringify(path.join(runner, 'node_modules/@playwright/test/index.mjs'))};
      import {captureProofVideo, recordProofVideo} from ${JSON.stringify(path.join(runner, 'support/proof-video.ts'))};
      test('clip', async ({page}) => {
        await page.setContent('<div id="editor" style="width:320px;height:200px">Before</div>');
        await captureProofVideo(page, page.locator('#editor'), async () => {
          await page.waitForTimeout(500);
          await page.locator('#editor').fill('After');
          await page.locator('#editor').evaluate(el => { el.style.marginTop = '100px'; el.style.height = '160px'; });
          await page.waitForTimeout(750);
        }, ${JSON.stringify(video)});
      });
      test('video failure still performs the business action', async ({page}) => {
        process.env.UIA_RESULTS_DIR = ${JSON.stringify(path.join(directory, 'runs/R/batches/B'))};
        process.env.UIA_BATCH_ID = 'B'; process.env.UIA_CASE_ID = 'C';
        let actions = 0;
        await recordProofVideo(page, {boundingBox: async () => null}, 'A1', async () => { actions++; });
        if (actions !== 1) throw new Error('business action was not executed exactly once');
      });
    `.replace('<div id="editor"', '<div contenteditable="true" id="editor"'));
    const result = spawnSync(process.execPath, [path.join(runner, 'node_modules/@playwright/test/cli.js'),
      'test', '--config', config], {cwd: directory, encoding: 'utf8', timeout: 45000});
    assert.ifError(result.error);
    assert.equal(result.status, 0, result.stdout + result.stderr);
    assert.ok(fs.statSync(video).size > 100);
  } finally {
    fs.rmSync(directory, {recursive: true, force: true});
  }
});
