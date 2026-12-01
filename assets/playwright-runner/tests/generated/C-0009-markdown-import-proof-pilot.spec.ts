import { test, expect, businessAssertion } from '../../support/fixtures.js';
import { openTarget, targetLocator } from '../../support/navigation.mjs';
import { loadConfig } from '../../support/environment.mjs';
import { fileURLToPath } from 'node:url';
import path from 'node:path';
import fs from 'node:fs';
import { waitForProductEditor } from '../markdown/editor-ready.js';
import { matchingImportNotice, watchImportNotices } from '../markdown/import-result.mjs';
import { recordProofVideo } from '../../support/proof-video.js';

test('[C-0009] 三种 Markdown 文件格式导入', async ({ page }) => {
  const {active, editor, editable} = await test.step('uia-preparation:product-editor', async () => {
    const active = await openTarget(page, '产品描述试点入口', {cfg: loadConfig()});
    return {active, ...await waitForProductEditor(active)};
  });
  let menuFrame;
  for (const frame of active.frames()) {
    if (frame !== editor && await frame.locator('.markdown-import-button').count()) {
      menuFrame = frame;
      break;
    }
  }
  if (!menuFrame) throw Error('UIA_LOCATOR_MISS: 未找到导入按钮');
  const importButton = menuFrame.locator('.markdown-import-button').first();
  const option = targetLocator(menuFrame, 'md.option');
  // @step S1
  await importButton.click();
  await businessAssertion('A1', async () => { await expect(option).toBeVisible(); });
  // @step S2
  const choose = async () => {
    const [chooser] = await Promise.all([active.waitForEvent('filechooser', {timeout:10000}), option.click()]);
    return chooser;
  };
  let chooser = await choose();
  await businessAssertion('A2', async () => { expect(chooser).toBeTruthy(); });

  // @step S3
  const snapshotRoot = process.env.UIA_BATCH_FILES_DIR && path.join(process.env.UIA_BATCH_FILES_DIR, 'tests/markdown/fixtures');
  const fileRoot = snapshotRoot && fs.existsSync(snapshotRoot)
    ? snapshotRoot : path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../markdown/fixtures');
  const extensions = ['md', 'markdown', 'txt'];
  const observations: {extension:string; heading:string; paragraph:boolean; list:string[]; table:boolean; toast:string}[] = [];
  const selected: string[] = [];
  for (const [index, extension] of extensions.entries()) {
    if (index) {
      await editable.click();
      await editable.press(process.platform === 'darwin' ? 'Meta+A' : 'Control+A');
      await editable.press('Backspace');
      await expect(editable.locator('h1, ul li, table')).toHaveCount(0);
      await importButton.click();
      await expect(option).toBeVisible();
      chooser = await choose();
    }
    const filename = `sample.${extension}`;
    const watches = await Promise.all(active.frames().map(watchImportNotices));
    try {
      const productRegion = await menuFrame.frameElement().catch(() => editor.frameElement());
      await recordProofVideo(active, productRegion, 'A4', async () => {
      await chooser.setFiles(path.join(fileRoot, filename));
      selected.push(extension);
      let sample = {heading: '', paragraph: false, list: [] as string[], table: false, toast: ''};
      await expect.poll(async () => {
        const content = await editable.evaluate((root: HTMLElement) => ({
          heading: root.querySelector('h1')?.textContent?.trim() ?? '',
          paragraph: [...root.querySelectorAll('p')].some(p => p.textContent?.trim() === '这是一段导入测试文字。'),
          list: [...root.querySelectorAll('ul li')].map(node => node.textContent?.trim() ?? ''),
          table: [...root.querySelectorAll<HTMLTableRowElement>('table tr')].some(row => row.cells[0]?.textContent?.trim() === '苹果' && row.cells[1]?.textContent?.trim() === '2'),
        }));
        const messages = (await Promise.all(watches.map(watch => watch.evaluate((state: any) => [...state.seen])))).flat();
        sample = {...content, toast: matchingImportNotice(messages, filename)};
        return sample.heading === '导入标题' && sample.paragraph && sample.list.join('|') === '第一项|第二项' && sample.table && Boolean(sample.toast);
      }, {timeout:10000}).toBe(true).catch(error => {
        if (!String(error).includes('Timeout')) throw error;
      });
      observations.push({extension, ...sample});
      }, extension);
    } finally {
      await Promise.all(watches.map(async watch => {
        await watch.evaluate((state: any) => state.observer.disconnect()).catch(() => {});
        await watch.dispose();
      }));
    }
  }
  await businessAssertion('A3', async observe => {
    observe(selected.join(', '));
    expect(selected).toEqual(extensions);
  });
  // @step S4
  await businessAssertion('A4', async observe => {
    observations.forEach((result, index) => {
      const {extension, toast, ...content} = result;
      observe(JSON.stringify(content), index * 2, {id:`content.${extension}`, source:`${extension} 文件本次导入后的编辑区`});
      observe(toast || '(未出现)', index * 2 + 1, {id:`toast.${extension}`, source:`${extension} 文件本次导入提示`});
    });
    expect(observations).toEqual(extensions.map(extension => ({
      extension, heading:'导入标题', paragraph:true, list:['第一项','第二项'], table:true,
      toast: `已导入 sample.${extension} 并转化为文档样式`,
    })));
  });
});
