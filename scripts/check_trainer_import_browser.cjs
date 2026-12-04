/* Run against the disposable server only; PLAYWRIGHT_MODULE points to existing Playwright. */
const {chromium} = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const assert = require('node:assert/strict');

(async () => {
  const browser = await chromium.launch({headless: true, executablePath: process.env.MICE_BROWSER_EXECUTABLE});
  try {
    const page = await browser.newPage();
    const errors = [];
    page.on('pageerror', error => errors.push(String(error)));
    await page.goto('http://127.0.0.1:18095/login/');
    await page.locator('[name=username]').fill('import-browser');
    await page.locator('[name=password]').fill('isolated-import-password');
    await page.getByRole('button', {name: 'Войти', exact: true}).click();
    await page.waitForURL('**/overview/');
    await page.goto('http://127.0.0.1:18095/models/');
    await page.getByRole('link', {name: 'Импорт обученных моделей', exact: true}).click();
    await page.locator('[name=package]').setInputFiles(process.env.MICE_IMPORT_TEST_ZIP);
    if (process.env.MICE_IMPORT_EXPECT_BROKEN === '1') {
      // Reproduce the original inherited workspace attributes with the real response.
      await page.locator('#trainer-import form').evaluate(form => {
        form.removeAttribute('hx-select');
        form.removeAttribute('hx-swap');
      });
    }
    const responsePromise = page.waitForResponse(r => r.url().endsWith('/models/import/') && r.request().method() === 'POST');
    await page.getByRole('button', {name: 'Просмотреть пакет', exact: true}).click();
    const response = await responsePromise;
    assert.equal(response.status(), 200);
    if (process.env.MICE_IMPORT_EXPECT_BROKEN === '1') {
      await page.waitForTimeout(500);
      assert.equal(await page.locator('#trainer-import [name=trust]').count(), 0);
      console.log('REPRODUCED: HTTP 200, confirmation absent after inherited HTMX selection/swap');
      return;
    }
    await page.locator('#trainer-import [name=trust]').waitFor({state: 'visible'});
    assert.equal(await page.locator('#trainer-import').count(), 1);
    assert.equal(await page.locator('#trainer-import [type=file]').count(), 0);
    await page.locator('[name=trust]').check();
    const confirmPromise = page.waitForResponse(r => r.url().endsWith('/models/import/') && r.request().method() === 'POST');
    await page.getByRole('button', {name: 'Импортировать выбранные модели', exact: true}).click();
    const confirm = await confirmPromise;
    assert.equal(confirm.status(), 200);
    assert.ok(!confirm.request().postData().includes('filename='), 'confirmation reuploaded a file');
    await page.getByRole('status').filter({hasText: 'neural-очередь'}).waitFor();
    assert.deepEqual(errors, []);
    console.log('PASS browser: navigation, real ZIP upload, visible confirmation, no reupload, queued import, no JS errors');
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });