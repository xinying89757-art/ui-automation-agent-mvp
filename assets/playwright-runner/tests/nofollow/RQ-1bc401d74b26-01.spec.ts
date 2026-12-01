import { test, expect, businessAssertion } from '../../support/fixtures.js';
import { waitForSavedLinkPanel } from '../../flows/link-panel-readiness.mjs';
import { recordProofVideo } from '../../support/proof-video.js';
import { openNewProduct, fillProductName, editorFrame, openPanel, selectLink, saveLinkPanel, enterDescription, saveProduct, reopenOwnedProduct } from './product-link-helpers.js';

test('[RQ-1bc401d74b26-01] 保存并重新打开产品链接', async ({ caseContext }) => {
  const name = caseContext.ownerMarker;
  // @step S1
  // @step S17
  const page = await openNewProduct(caseContext);
  // @step S2
  await fillProductName(page,name);
  // @step S3
  let editor = await editorFrame(page);
  const editable = editor.locator('[contenteditable="true"]');
  await enterDescription(editor, 'Default link');
  // @step S4
  await selectLink(page,editor,editable.locator('p').first());
  // @step S5
  let panel = await openPanel(editor);
  await panel.checkbox.waitFor({state:'attached'});
  // @step S6
  await businessAssertion('A1', async observe => {
    const checked = await panel.checkbox.isChecked();
    observe(checked, 0, {id:'initial_nofollow', source:'新建链接设置面板'});
    expect(checked).toBe(false);
  });
  // @step S7
  await panel.address.fill('https://example.com/');
  // @step S8
  await expect(panel.checkbox).not.toBeChecked();
  // @step S9
  await saveLinkPanel(editor);
  // @step S10
  let link = editor.locator('[contenteditable="true"] a').filter({hasText:'Default link'});
  await link.waitFor({state:'attached',timeout:10000});
  await businessAssertion('A2', async observe => {
    const rel = await link.getAttribute('rel');
    observe(rel ?? '(absent)', 0, {id:'before_save_rel', source:'保存产品前的链接元素'});
    expect((rel ?? '').split(/\s+/).includes('nofollow')).toBe(false);
  });
  // @step S11
  await saveProduct(page);
  // @step S12
  const reopened = await reopenOwnedProduct(caseContext,name);
  editor = reopened.editor;
  // @step S13
  link = editor.locator('[contenteditable="true"] a').filter({hasText:'Default link'});
  await link.waitFor({state:'attached',timeout:20000});
  await businessAssertion('A3', async observe => {
    const rel = await link.getAttribute('rel');
    observe(rel ?? '(absent)', 0, {id:'reopened_rel', source:'重新打开产品后的链接元素'});
    expect((rel ?? '').split(/\s+/).includes('nofollow')).toBe(false);
  });
  // @step S14
  const ancestors: any[] = [];
  for (let current=editor; current.parentFrame(); current=current.parentFrame()) ancestors.unshift(await current.frameElement());
  for (const element of ancestors) await element.evaluate((el: Element) => el.scrollIntoView({block:'center',inline:'nearest'}));
  await link.evaluate((el: Element) => el.scrollIntoView({block:'center',inline:'nearest'}));
  const frameElement = await editor.frameElement();
  await frameElement.scrollIntoViewIfNeeded();
  await recordProofVideo(reopened.page, frameElement, 'A4', async () => {
    await selectLink(reopened.page,editor,link);
    // @step S15
    panel = await openPanel(editor);
    const observedAddress = await test.step('uia-step:link.panel-data-ready', () => waitForSavedLinkPanel(panel.address));
    await panel.checkbox.waitFor({state:'attached'});
    // @step S16
    await businessAssertion('A4', async observe => {
      const checked = await panel.checkbox.isChecked();
      observe(observedAddress, 0, {id:'address', source:'重新打开产品后的链接面板'});
      observe(checked, 1, {id:'nofollow', source:'重新打开产品后的链接面板'});
      expect(observedAddress).toBe('https://example.com/');
      expect(checked).toBe(false);
    });
  });
});
