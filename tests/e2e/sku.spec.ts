import { expect, test } from '@playwright/test';
import { login } from '../helpers/auth';
import { attachPageDiagnostics, expectNoDjangoError } from '../helpers/assertions';
import { routes, sample } from '../helpers/testData';
import { runDjangoCode } from '../helpers/django';

test.beforeEach(async ({ page }) => {
  await login(page);
});

test('SKU page supports legacy import, search, edit and delete', async ({ page }) => {
  const diagnostics = attachPageDiagnostics(page);
  await page.goto(routes.sku);
  await page.locator('#btnToggleCsvUpload').click();
  await page.locator('[name=csv_file]').setInputFiles({
    name: 'legacy.csv', mimeType: 'text/csv',
    buffer: Buffer.from(`code,description,region\n${sample.skuCode},Playwright SKU description,E2E Region\n`),
  });
  await page.locator('button[name="upload_csv"]').click();
  await expect(page.locator(`#skuTableBody tr[id^="sku-row-"]`, { hasText: sample.skuCode })).toBeVisible();

  await page.getByRole('textbox', { name: 'Search SKUs' }).fill(sample.skuCode);
  await expect(page.locator('#sku-search-options')).toBeVisible();
  await expect(page.locator('#sku-search-options')).toContainText('All Fields');
  await expect(page.locator('#sku-search-options')).toContainText('SKU Code');
  await expect(page.locator('#sku-search-options')).toContainText('Description');
  await expect(page.locator('#sku-search-options')).toContainText('Region');
  await page.locator('#sku-search-options [data-search-by="code"]').click();
  await expect.poll(() => new URL(page.url()).searchParams.get('search_by')).toBe('code');
  await expect.poll(() => new URL(page.url()).searchParams.get('search')).toBe(sample.skuCode);
  await expect(page.locator('#skuTableBody')).toContainText(sample.skuCode);
  const skuRow = page.locator('#skuTableBody tr[id^="sku-row-"]', { hasText: sample.skuCode });
  await skuRow.press('Enter');
  await page.getByRole('link', { name: 'Edit SKU' }).click();
  await page.locator('#id_description').fill('Updated Playwright SKU');
  await page.locator('.form-container button[type=submit]').click();
  await expect(page).toHaveURL(/\/add-sku\/$/);

  const rows = page.locator('#skuTableBody tr');
  await expect(page.locator('#skuSort')).toHaveCount(0);
  await expect(page.locator('th[data-filter-col="1"]')).toHaveAttribute('aria-sort', 'ascending');
  const codes = await rows.locator('.sku-col-code').allTextContents();
  expect(codes).toEqual([...codes].sort());
  const eyes = rows.locator('.sku-eye');
  await eyes.nth(1).click();
  await eyes.first().click();
  await expect(page.locator('.sku-description:popover-open')).toHaveCount(1);
  await page.keyboard.press('Escape');
  await skuRow.press('Space');
  await page.locator('[data-filter-col="13"] .column-filter-trigger').click();
  await page.getByLabel('Updated', { exact: true }).check();
  await expect(page.locator('#skuSelectionActions')).toBeHidden();
  await expect(skuRow).toBeVisible();
  await expect(page.locator('#skuTableBody tr:visible')).toHaveCount(1);
  await page.keyboard.press('Escape');
  await page.locator('[data-filter-col="13"] .column-filter-clear').click();
  await skuRow.locator('.sku-col-code').click();
  page.once('dialog', dialog => dialog.dismiss());
  await page.locator('.sku-action-btn--delete').click();
  await expect(skuRow).toBeVisible();
  page.once('dialog', (dialog) => dialog.accept());
  await page.locator('.sku-action-btn--delete').click();
  await expect(page.getByText(sample.skuCode)).toHaveCount(0);
  await expectNoDjangoError(page);
  await diagnostics.assertClean();
});

test('inline SKU creation, manual description, cancel and in-place edit', async ({ page }, info) => {
  // Playwright global setup flushes migration data from its disposable database.
  runDjangoCode(`
from django.apps import apps
from django.conf import settings
from django.db import connection, transaction
from importlib import import_module
assert settings.E2E_TESTING and connection.vendor == "sqlite"
release = import_module("management.migrations.0063_sku_master_release")
with transaction.atomic():
    if not apps.get_model("management", "SKUVehicle").objects.exists():
        release.seed(apps, connection.schema_editor())
        import_module("management.migrations.0064_regional_sku_catalog").seed(apps, connection.schema_editor())
`);
  const diagnostics = attachPageDiagnostics(page);
  await page.goto(routes.sku);
  const start = page.getByRole('button', { name: 'Add SKU' });
  const save = page.getByRole('button', { name: 'Save SKU' });
  const cancel = page.locator('.sku-editor [data-cancel]');
  const preview = page.locator('#sku-preview');
  const desc = page.locator('#sku-draft-description');
  const choose = async (slot: string, search: string) => {
    await page.locator(`[data-slot="${slot}"]`).click();
    const input = page.locator('.sku-choices:popover-open input');
    await input.fill(search);
    await input.press('Enter');
    await expect(input).toHaveCount(0);
  };
  await start.click();
  await expect(preview).toHaveText('XX-XXX-XXXX-XXXXX');
  await expect(save).toBeDisabled();
  await expect(page.locator('#sku-draft td')).toHaveCount(14);
  await choose('measurement', '11');
  await expect(preview).toHaveText('XX-XXX-XXXX-XXXX11');
  await expect(desc).toHaveValue('N11');
  await choose('secondary_colour', '01');
  await choose('vehicle', 'TL');
  await desc.fill('Keep this description');
  await choose('model_start', '2000');
  await choose('seats', 'B');
  await choose('primary_colour', '29');
  await choose('seat_type', '0');
  await choose('series', 'X');
  await choose('embroidery', 'PLAIN');
  await choose('material', 'FABRIC');
  await expect(desc).toHaveValue('Keep this description');
  await expect(preview).toHaveText('TL-FP0-2901-00XB11');
  await expect(save).toBeDisabled();
  await choose('region', 'E2E Region');
  await expect(save).toBeEnabled();
  await page.locator('[data-slot=vehicle]').click();
  await page.screenshot({path: info.outputPath('inline-desktop.png')});
  await page.keyboard.press('Escape');
  await save.click();
  const row = page.locator('tr[data-revision]', {hasText: 'TL-FP0-2901-00XB11'});
  await expect(row).toBeVisible();
  const id = await row.getAttribute('id');
  const edit = async () => {
    await row.press('Enter');
    await page.getByRole('link', {name: 'Edit SKU'}).click();
  };
  await edit();
  await choose('measurement', '0');
  await expect(desc).toHaveValue('Keep this description');
  await cancel.click();
  await expect(row).toBeVisible();
  await edit();
  await page.setViewportSize({width: 390, height: 844});
  await choose('measurement', '0');
  await expect(save).toBeInViewport();
  await expect(preview).toHaveText('TL-FP0-2901-00XB0');
  await page.getByRole('button', {name: 'Use automatic description'}).click();
  await expect(desc).toHaveValue(/FABRIC.*NONE$/);
  await page.screenshot({path: info.outputPath('inline-mobile.png')});
  await save.click();
  await expect(page.locator('#' + id)).toContainText('TL-FP0-2901-00XB0');
  await expect(page.locator('#' + id + ' .sku-description')).toContainText('FABRIC');
  const saved = page.locator('#' + id);
  await saved.press('Enter');
  await page.getByRole('link', {name: 'Edit SKU'}).click();
  await page.locator('[data-slot=primary_colour]').click();
  await expect(page.getByRole('option', {name: /00.*None/})).toHaveCount(0);
  await page.keyboard.press('Escape');
  await choose('secondary_colour', 'None');
  await page.locator('[data-slot=model_start]').click();
  const yearQuery = page.locator('.sku-choices:popover-open input');
  await yearQuery.fill('00');
  await yearQuery.press('Enter');
  await expect(yearQuery).toBeVisible();
  await page.getByRole('option', {name: /00.*Universal/}).click();
  await choose('vehicle', 'UN');
  await expect(preview).toHaveText('UN-FP0-2900-00XB0');
  await save.click();
  await expect(saved.locator('td').nth(7)).toHaveText('None');
  await expect(saved.locator('td').nth(8)).toHaveText('Universal');
  await diagnostics.assertClean();
});

test('legacy table, selection and anchored descriptions', async ({ page }, info) => {
  await page.goto(routes.sku);
  const row = page.locator('#skuTableBody tr', { hasText: 'PW-SKU-SEED' });
  const eye = row.locator('.sku-eye');
  const panel = row.locator('.sku-description');
  const actions = page.locator('#skuSelectionActions');
  const headers = page.locator('.sku-table--compact th');
  await expect(headers).toHaveCount(14);
  expect((await headers.allInnerTexts()).map(v => v.trim().toLowerCase())).toEqual([
    '#', 'sku', 'vehicle', 'material', 'emb type', 'seat type', 'primary color', 'secondary color',
    'model start', 'series', 'seats', 'measure', 'region', '',
  ]);
  await expect(row.locator('td')).toHaveCount(14);
  await expect(row.locator('.sku-unavailable')).toHaveText(Array(10).fill('—'));
  await expect(row.locator('td').nth(12)).toHaveText('E2E Region');
  await expect(headers.first().locator('button')).toHaveCount(0);
  await expect(page.getByRole('button', { name: 'Import SKUs' })).toBeVisible();
  await expect(actions).toBeHidden();
  for (const [index, value] of [[1, 'PW-SKU-SEED'], [12, 'E2E Region']] as const) {
    const header = headers.nth(index);
    await header.locator('.column-filter-trigger').click();
    await header.getByLabel(value, { exact: true }).check();
    await expect(row).toBeVisible();
    await page.keyboard.press('Escape');
    await header.locator('.column-filter-clear').click();
  }
  await row.press('Space');
  await expect(actions).toBeVisible();
  await row.press('Enter');
  await expect(actions).toBeHidden();
  const height = (await row.boundingBox())!.height;
  await eye.press('Enter');
  await expect(panel).toBeVisible();
  await expect(panel).toHaveText('PLAYWRIGHT BRAND PLAYWRIGHT MODEL PLAYWRIGHT SUB 2024-2026 browser SKU');
  await expect(actions).toBeHidden();
  expect((await row.boundingBox())!.height).toBe(height);
  await expect.poll(async () => (await panel.boundingBox())!.y).toBeGreaterThan((await eye.boundingBox())!.y);
  const aligned = async () => {
    const code = (await row.locator('.sku-col-code').boundingBox())!;
    const dialog = (await panel.boundingBox())!;
    return Math.abs(dialog.x - code.x) < 2 && Math.abs(dialog.y - code.y - code.height - 8) < 2;
  };
  await expect.poll(aligned).toBeTruthy();
  await eye.click();
  await expect(panel).toBeHidden();
  await eye.click();
  await page.keyboard.press('Escape');
  await expect(panel).toBeHidden();
  await row.locator('.sku-col-code').click();
  await eye.click();
  await expect(row).toHaveAttribute('aria-selected', 'true');
  await page.screenshot({ path: info.outputPath('sku-desktop.png') });
  await page.locator('.sku-workspace h1').click();
  await expect(panel).toBeHidden();

  await page.setViewportSize({ width: 390, height: 844 });
  await page.locator('.table-container').evaluate(el => { el.scrollLeft = el.scrollWidth; });
  await eye.click();
  await expect(eye).toBeInViewport();
  await expect(row.locator('.sku-col-code')).toBeInViewport();
  await expect(panel).toBeVisible();
  await page.screenshot({ path: info.outputPath('sku-mobile.png') });
  await page.locator('.table-container').evaluate(el => { el.scrollLeft = 25; });
  await expect.poll(async () => {
    const box = (await panel.boundingBox())!;
    const anchor = (await row.locator('.sku-col-code').boundingBox())!;
    return Math.abs(box.x - Math.min(anchor.x, 390 - 8 - box.width)) < 2;
  }).toBeTruthy();
  await page.keyboard.press('Escape');
  // Stress the display using existing text only, without modifying stored data.
  const code = row.locator('.sku-col-code');
  await code.evaluate(el => el.textContent = el.textContent!.repeat(10));
  expect(await code.evaluate(el => el.scrollWidth <= el.clientWidth &&
    getComputedStyle(el).whiteSpace === 'pre' && getComputedStyle(el).textOverflow !== 'ellipsis')).toBe(true);
  await expect(actions).toBeHidden();
  await page.locator('.table-container').evaluate(el => {
    (el as HTMLElement).style.paddingTop = Math.max(0, el.clientHeight - 120) + 'px';
  });
  await panel.evaluate(el => el.textContent = el.textContent!.repeat(4));
  await eye.click();
  await expect.poll(async () => {
    const box = await panel.boundingBox();
    return box && box.x >= 0 && box.x + box.width <= 390 && box.y >= 0 &&
      box.y + box.height <= (await eye.boundingBox())!.y;
  }).toBe(true);
});

test('deletion fails closed when the recheck no longer offers a delete URL', async ({ page }) => {
  await page.goto(routes.sku);
  const row = page.locator('#skuTableBody tr', { hasText: 'PW-SKU-SEED' });
  await row.press('Enter');
  const dialogs: string[] = [];
  page.on('dialog', async dialog => {
    dialogs.push(dialog.type());
    await dialog.accept();
  });
  await page.route('**/add-sku/?search_by=code*', async route => {
    const response = await route.fetch();
    await route.fulfill({ response, body: (await response.text()).replace(/data-delete-url="[^"]+"/g, '') });
  });
  await page.locator('.sku-action-btn--delete').click();
  await expect.poll(() => dialogs).toEqual(['confirm', 'alert']);
  await page.reload();
  await expect(row).toBeVisible();
});
