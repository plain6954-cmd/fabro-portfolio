import { expect, test } from '@playwright/test';
import { login } from '../helpers/auth';
import { attachPageDiagnostics, expectNoDjangoError } from '../helpers/assertions';
import { routes } from '../helpers/testData';

test.beforeEach(async ({ page }) => {
  await login(page);
});

test('complaint toolbar uses accessible icon-only actions', async ({ page }) => {
  const diagnostics = attachPageDiagnostics(page);
  await page.goto(routes.complaints);

  const toolbar = page.locator('#app-content .header-actions');
  const addComplaint = toolbar.getByRole('link', { name: 'Add Complaint' });
  const exportCsv = toolbar.getByRole('link', { name: 'Export CSV' });
  await expect(addComplaint).toBeVisible();
  await expect(exportCsv).toBeVisible();
  await expect(addComplaint).toHaveClass(/icon-btn/);
  await expect(exportCsv).toHaveClass(/icon-btn/);
  await expect(addComplaint.locator('i.fa-plus')).toHaveCount(1);
  await expect(exportCsv.locator('i.fa-download')).toHaveCount(1);
  await expect(addComplaint).not.toContainText('Add Complaint');
  await expect(exportCsv).not.toContainText('Export CSV');
  await expectNoDjangoError(page);
  await diagnostics.assertClean();
});

test('header navigation, profile menu and responsive layouts load', async ({ page }) => {
  const diagnostics = attachPageDiagnostics(page);
  const navTargets = [
    [routes.dashboard, /System Dashboard/i],
    [routes.addComplaint, /Add New Complaint/i],
    [routes.complaints, /Complaint Management/i],
    [routes.vehicles, /Pattern Master/i],
    [routes.sku, /SKU Management/i],
    [routes.master, /Master Settings/i],
    [routes.profile, /Profile Settings/i]
  ] as const;

  for (const [route, heading] of navTargets) {
    await page.goto(route);
    await expect(page.getByRole('heading', { name: heading })).toBeVisible();
    await expectNoDjangoError(page);
  }

  await page.locator('.profile-trigger').hover();
  await expect(page.locator('.profile-dropdown-content').getByText('Profile', { exact: true })).toBeVisible();
  await expect(page.locator('.profile-dropdown-content').getByText('Notifications')).toBeVisible();
  await diagnostics.assertClean();
});

test('HTMX navigation preserves the shell, updates history and returns partial HTML', async ({ page }) => {
  const diagnostics = attachPageDiagnostics(page);
  await page.goto(routes.dashboard);
  const scriptSources = await page.locator('script').evaluateAll((scripts) =>
    scripts.map((script) => (script as HTMLScriptElement).src || '[inline]')
  );
  expect(scriptSources).toContainEqual(expect.stringContaining('/vendor/htmx/'));
  await diagnostics.assertClean();
  await expect.poll(() => page.evaluate(() => Boolean((window as typeof window & { htmx?: unknown }).htmx))).toBe(true);
  await expect(page.locator(`.nav-links a.nav-link[href="${routes.complaints}"]`)).toHaveAttribute('hx-get');
  await page.evaluate(() => {
    (window as typeof window & { __fabroNavbar?: Element }).__fabroNavbar =
      document.querySelector('.navbar') || undefined;
  });

  const partialResponsePromise = page.waitForResponse((response) =>
    response.url().endsWith(routes.complaints)
    && response.request().headers()['hx-request'] === 'true'
  );
  await page.locator(`.nav-links a.nav-link[href="${routes.complaints}"]`).click();
  const partialResponse = await partialResponsePromise;
  const partialHtml = await partialResponse.text();

  await expect(page).toHaveURL(routes.complaints);
  await expect(page.getByRole('heading', { name: /Complaint Management/i })).toBeVisible();
  expect(partialHtml).toContain('id="app-content"');
  expect(partialHtml).toContain('data-fabro-page-head');
  expect(partialHtml).not.toContain('class="navbar"');
  expect(partialHtml).not.toContain('<!DOCTYPE html>');
  expect(await page.evaluate(() =>
    (window as typeof window & { __fabroNavbar?: Element }).__fabroNavbar
      === document.querySelector('.navbar')
  )).toBe(true);
  expect(await page.locator('#app-content form[hx-get], #app-content form[hx-post]').count()).toBe(0);

  await page.locator(`.nav-links a.nav-link[href="${routes.vehicles}"]`).click();
  await expect(page).toHaveURL(routes.vehicles);
  await expect(page.getByRole('heading', { name: /Pattern Master/i })).toBeVisible();
  expect(await page.evaluate(() =>
    (window as typeof window & { __fabroNavbar?: Element }).__fabroNavbar
      === document.querySelector('.navbar')
  )).toBe(true);

  await page.goBack();
  await expect(page).toHaveURL(routes.complaints);
  await expect(page.getByRole('heading', { name: /Complaint Management/i })).toBeVisible();
  await page.goForward();
  await expect(page).toHaveURL(routes.vehicles);
  await expect(page.getByRole('heading', { name: /Pattern Master/i })).toBeVisible();

  await expect(page.locator('.nav-links a.nav-link[href="/chat/"]')).toHaveAttribute('hx-get');
  await diagnostics.assertClean();
});

test('Chat stays in the shell and keeps messaging usable after repeated navigation', async ({ page, context }) => {
  const diagnostics = attachPageDiagnostics(page);
  await page.goto(routes.dashboard);
  await page.evaluate(() => {
    (window as typeof window & { __initialDocument?: Document }).__initialDocument = document;
  });
  let openedTabs = 0;
  context.on('page', () => { openedTabs += 1; });

  const chatLink = page.locator('.nav-links a.nav-link[href="/chat/"]');
  const partialResponse = page.waitForResponse((response) =>
    new URL(response.url()).pathname === '/chat/' && response.request().headers()['hx-request'] === 'true'
  );
  await chatLink.click();
  expect((await (await partialResponse).text())).toContain('data-fabro-page-head');
  await expect(page).toHaveURL('/chat/');
  await expect(page.locator('#user-search')).toBeVisible();
  expect(openedTabs).toBe(0);
  expect(await page.evaluate(() =>
    (window as typeof window & { __initialDocument?: Document }).__initialDocument === document
  )).toBe(true);

  await page.locator('#filter-unread-btn').click();
  await expect(page.locator('#filter-unread-btn')).toHaveClass(/active/);
  await page.locator('#filter-all-btn').click();
  const factoryUser = page.locator('.chat-user-item[data-username="fabro_e2e_factory"]');
  const factoryId = await factoryUser.getAttribute('data-user-id');
  await factoryUser.click();
  await expect(page.locator('#message-input')).toBeVisible();
  const message = `HTMX chat smoke ${Date.now()}`;
  await page.locator('#message-input').fill(message);
  await page.locator('#send-btn').click();
  await expect(page.locator('.msg-bubble', { hasText: message })).toHaveCount(1);

  const cadUser = page.locator('.chat-user-item[data-username="fabro_e2e_cad"]');
  const cadId = await cadUser.getAttribute('data-user-id');
  await cadUser.click();
  await expect(page.locator('#header-username')).toHaveText('fabro_e2e_cad');
  await page.goBack();
  await expect(page).toHaveURL(`/chat/?user=${factoryId}`);
  await expect(page.locator('#header-username')).toHaveText('fabro_e2e_factory');
  await page.goForward();
  await expect(page).toHaveURL(`/chat/?user=${cadId}`);
  await expect(page.locator('#header-username')).toHaveText('fabro_e2e_cad');

  for (let cycle = 0; cycle < 3; cycle += 1) {
    await page.locator(`.nav-links a.nav-link[href="${routes.vehicles}"]`).click();
    await expect(page).toHaveURL(routes.vehicles);
    await chatLink.click();
    await expect(page).toHaveURL('/chat/');
    await expect(page.locator('#user-search')).toBeVisible();
  }
  await page.goBack();
  await expect(page).toHaveURL(routes.vehicles);
  await page.goForward();
  await expect(page).toHaveURL('/chat/');
  expect(openedTabs).toBe(0);

  await page.setViewportSize({ width: 390, height: 844 });
  await page.locator('.chat-user-item').first().click();
  await expect(page.locator('.chat-container')).toHaveClass(/mobile-chat-open/);
  await page.locator('#chat-back-btn').click();
  await expect(page.locator('.chat-container')).not.toHaveClass(/mobile-chat-open/);
  await diagnostics.assertClean();
});

test('Pattern Master controls remain usable after repeated shell navigation', async ({ page }) => {
  const diagnostics = attachPageDiagnostics(page);
  await page.goto(routes.dashboard);
  await page.evaluate(() => {
    (window as typeof window & { __initialDocument?: Document }).__initialDocument = document;
  });
  let patternRequests = 0;
  page.on('request', (request) => {
    if (new URL(request.url()).pathname === routes.vehicles
        && request.headers()['hx-request'] === 'true') patternRequests += 1;
  });

  for (let cycle = 0; cycle < 5; cycle += 1) {
    await page.locator(`.nav-links a.nav-link[href="${routes.vehicles}"]`).click();
    await expect(page.getByRole('heading', { name: /Pattern Master/i })).toBeVisible();
    await expect(page.locator('body')).not.toHaveAttribute('aria-busy', 'true');
    expect(await page.evaluate(() =>
      (window as typeof window & { __initialDocument?: Document }).__initialDocument === document
    )).toBe(true);
    const firstRow = page.locator('tr[id^="row-view-"]').first();
    await firstRow.locator('.pattern-row-select').check();
    await page.locator('#patternActionsToggleBtn').click();
    await expect(page.locator('#patternActionsDrawer')).toHaveClass(/is-open/);
    await page.locator('#patternActionsToggleBtn').click();
    await page.locator(`.nav-links a.nav-link[href="${routes.dashboard}"]`).click();
    await expect(page.getByRole('heading', { name: /System Dashboard/i })).toBeVisible();
  }

  expect(patternRequests).toBe(5);
  await page.goto(routes.vehicles);
  await expect(page.getByRole('heading', { name: /Pattern Master/i })).toBeVisible();
  await diagnostics.assertClean();
});

test('every eligible navbar destination uses partial navigation', async ({ page }) => {
  const diagnostics = attachPageDiagnostics(page);
  await page.goto(routes.dashboard);
  await page.evaluate(() => {
    (window as typeof window & { __fabroNavbar?: Element }).__fabroNavbar =
      document.querySelector('.navbar') || undefined;
  });

  const destinations = [
    [routes.addComplaint, /Add New Complaint/i],
    [routes.complaints, /Complaint Management/i],
    [routes.vehicles, /Pattern Master/i],
    [routes.sku, /SKU Management/i],
    [routes.master, /Master Settings/i],
    ['/approvals/', /Approvals Workspace/i],
    [routes.profile, /Profile Settings/i]
  ] as const;

  for (const [route, heading] of destinations) {
    const partialResponse = page.waitForResponse((response) =>
      new URL(response.url()).pathname === route
      && response.request().headers()['hx-request'] === 'true'
    );
    if (route === routes.profile) {
      await page.locator('.profile-trigger').hover();
    }
    await page.locator(`a[href="${route}"]`).first().click();
    await partialResponse;
    await expect(page).toHaveURL(route);
    await expect(page.getByRole('heading', { name: heading })).toBeVisible();
    expect(await page.evaluate(() =>
      (window as typeof window & { __fabroNavbar?: Element }).__fabroNavbar
        === document.querySelector('.navbar')
    )).toBe(true);
  }

  await diagnostics.assertClean();
});

test('HTMX waits for destination CSS before revealing and initializing the page', async ({ page }) => {
  const diagnostics = attachPageDiagnostics(page);
  let releaseStylesheet!: () => void;
  let stylesheetRequested!: () => void;
  const stylesheetGate = new Promise<void>((resolve) => { releaseStylesheet = resolve; });
  const stylesheetRequest = new Promise<void>((resolve) => { stylesheetRequested = resolve; });

  await page.route(/\/static\/management\/css\/dashboard\.css(?:\?.*)?$/, async (route) => {
    stylesheetRequested();
    await stylesheetGate;
    await route.continue();
  });

  await page.goto(routes.addComplaint);
  await page.evaluate(() => {
    const state = window as typeof window & {
      __fabroCallbackAt?: number;
      __fabroReadyAt?: number;
      __fabroQueuePageLoad?: (callback: () => void) => void;
    };
    const originalQueue = state.__fabroQueuePageLoad;
    if (originalQueue) {
      state.__fabroQueuePageLoad = (callback) => originalQueue(() => {
        state.__fabroCallbackAt = performance.now();
        callback();
      });
    }
    document.addEventListener('fabro:page-ready', () => {
      state.__fabroReadyAt = performance.now();
    }, { once: true });
  });

  await page.locator(`.nav-links a.nav-link[href="${routes.dashboard}"]`).click();
  await stylesheetRequest;

  await expect(page.locator('body')).toHaveAttribute('aria-busy', 'true');
  await expect(page.locator('.fabro-page-transition-layer')).toHaveCSS('opacity', '1');
  expect(await page.locator('head style[data-fabro-page-asset]').count()).toBeGreaterThan(0);
  await expect(page.locator('head link[data-fabro-page-asset][href*="dashboard.css"]')).toHaveCount(1);
  expect(await page.evaluate(() =>
    (window as typeof window & { __fabroCallbackAt?: number }).__fabroCallbackAt
  )).toBeUndefined();

  releaseStylesheet();

  await expect(page.getByRole('heading', { name: /System Dashboard/i })).toBeVisible();
  await expect(page.locator('body')).not.toHaveAttribute('aria-busy', 'true');
  await expect(page.locator('.fabro-page-transition-layer')).toHaveCSS('opacity', '0');
  await expect(page.locator('head style[data-fabro-page-asset]')).toHaveCount(0);
  const lifecycleTiming = await page.evaluate(() => {
    const state = window as typeof window & { __fabroCallbackAt?: number; __fabroReadyAt?: number };
    return { callbackAt: state.__fabroCallbackAt, readyAt: state.__fabroReadyAt };
  });
  expect(lifecycleTiming.callbackAt).toBeDefined();
  expect(lifecycleTiming.readyAt).toBeDefined();
  expect(lifecycleTiming.callbackAt!).toBeLessThanOrEqual(lifecycleTiming.readyAt!);
  expect(await page.locator('.dashboard-container').evaluate((element) =>
    getComputedStyle(element).display
  )).toBe('flex');
  await diagnostics.assertClean();
});

test('a failed destination stylesheet recovers with a full page load', async ({ page }) => {
  let stylesheetRequests = 0;
  let dashboardDocumentRequests = 0;

  page.on('request', (request) => {
    if (request.isNavigationRequest() && new URL(request.url()).pathname === routes.dashboard) {
      dashboardDocumentRequests += 1;
    }
  });
  await page.route(/\/static\/management\/css\/dashboard\.css(?:\?.*)?$/, async (route) => {
    stylesheetRequests += 1;
    if (stylesheetRequests === 1) {
      await route.abort('failed');
      return;
    }
    await route.continue();
  });

  await page.goto(routes.addComplaint);
  await page.locator(`.nav-links a.nav-link[href="${routes.dashboard}"]`).click();

  await expect(page).toHaveURL(routes.dashboard);
  await expect(page.getByRole('heading', { name: /System Dashboard/i })).toBeVisible();
  await expect(page.locator('body')).not.toHaveAttribute('aria-busy', 'true');
  expect(stylesheetRequests).toBeGreaterThanOrEqual(2);
  expect(dashboardDocumentRequests).toBeGreaterThanOrEqual(1);
});

test('a slower stale HTMX response cannot replace a newer navigation', async ({ page }) => {
  await page.goto(routes.dashboard);
  await page.route(`**${routes.vehicles}`, async (route) => {
    if (route.request().headers()['hx-request'] === 'true') {
      await new Promise((resolve) => setTimeout(resolve, 900));
    }
    await route.continue();
  });

  await page.evaluate(({ vehicles, complaints }) => {
    (document.querySelector(`.nav-links a[href="${vehicles}"]`) as HTMLAnchorElement).click();
    (document.querySelector(`.nav-links a[href="${complaints}"]`) as HTMLAnchorElement).click();
  }, { vehicles: routes.vehicles, complaints: routes.complaints });

  await expect(page).toHaveURL(routes.complaints);
  await expect(page.getByRole('heading', { name: /Complaint Management/i })).toBeVisible();
  await page.waitForTimeout(1100);
  await expect(page).toHaveURL(routes.complaints);
  await expect(page.getByRole('heading', { name: /Complaint Management/i })).toBeVisible();
  await expect(page.getByRole('heading', { name: /Pattern Master/i })).toHaveCount(0);
});

test('a failed navigation request keeps the current page usable', async ({ page }) => {
  await page.goto(routes.dashboard);
  await page.route(`**${routes.vehicles}`, async (route) => {
    if (route.request().headers()['hx-request'] === 'true') {
      await route.abort('internetdisconnected');
      return;
    }
    await route.continue();
  });

  await page.locator(`.nav-links a.nav-link[href="${routes.vehicles}"]`).click();
  await expect(page.getByRole('heading', { name: /System Dashboard/i })).toBeVisible();
  await expect(page.locator('body')).not.toHaveAttribute('aria-busy', 'true');
  await expect(page.locator('#global-toast-stack')).toContainText('Navigation failed');
  await expect(page).toHaveURL(routes.dashboard);
});

test('navigation gives click feedback before a slow response arrives', async ({ page }) => {
  await page.goto(routes.dashboard);
  let releaseResponse!: () => void;
  const gate = new Promise<void>((resolve) => { releaseResponse = resolve; });
  await page.route(`**${routes.vehicles}`, async (route) => {
    if (route.request().headers()['hx-request'] === 'true') await gate;
    await route.continue();
  });

  await page.locator(`.nav-links a.nav-link[href="${routes.vehicles}"]`)
    .evaluate((link: HTMLAnchorElement) => link.click());
  await expect(page.locator('body')).toHaveClass(/fabro-navigation-pending/);
  await expect(page.locator('.fabro-navigation-progress')).toHaveCSS('opacity', '1');
  releaseResponse();
  await expect(page.getByRole('heading', { name: /Pattern Master/i })).toBeVisible();
  await expect(page.locator('body')).not.toHaveClass(/fabro-navigation-pending/);
});

test('navigation remains stable at desktop, tablet and mobile widths', async ({ page }) => {
  const viewports = [
    { width: 1366, height: 768 },
    { width: 900, height: 1100 },
    { width: 390, height: 844 },
  ];

  for (const viewport of viewports) {
    await page.setViewportSize(viewport);
    await page.goto(routes.addComplaint);
    await page.locator(`a[href="${routes.dashboard}"]`).first().click();
    await expect(page.getByRole('heading', { name: /System Dashboard/i })).toBeVisible();
    await expect(page.locator('body')).not.toHaveAttribute('aria-busy', 'true');
    await expect(page.locator('.fabro-page-transition-layer')).toHaveCSS('opacity', '0');
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  }
});

test('leaving chat cancels the pending message read', async ({page}) => {
  const errors: string[] = [];
  page.on('console', msg => {
    if (msg.type() === 'error' && msg.text().includes('Failed to load chat messages')) errors.push(msg.text());
  });
  await page.addInitScript(() => {
    const fetchPage = window.fetch;
    window.fetch = (url, init) => {
      if (String(url).startsWith('/api/chat/messages/')) {
        init?.signal?.addEventListener('abort', () => sessionStorage.setItem('chat-cancelled', 'yes'));
      }
      return fetchPage(url, init);
    };
  });
  let release!: () => void;
  const held = new Promise<void>(resolve => { release = resolve; });
  await page.route('**/api/chat/messages/**', async route => {
    await held;
    await route.continue();
  });
  const request = page.waitForRequest('**/api/chat/messages/**');
  await page.goto('/chat/');
  await request;
  try {
    await page.goto(routes.dashboard);
  } finally { release(); }
  expect(errors).toEqual([]);
  expect(await page.evaluate(() => sessionStorage.getItem('chat-cancelled'))).toBe('yes');
});

test('chat reports genuine message network failures', async ({ page }) => {
  await page.route('**/api/chat/messages/**', route => route.abort('failed'));
  const error = page.waitForEvent('console', msg =>
    msg.type() === 'error' && msg.text().includes('Failed to load chat messages'));
  await page.goto('/chat/');
  expect((await error).text()).toContain('Failed to fetch');
});

test('chat discards a late response after changing conversation', async ({ page }) => {
  await page.addInitScript(() => {
    const realFetch = window.fetch;
    let first = true;
    window.fetch = (url, init) => {
      if (!first || !String(url).startsWith('/api/chat/messages/')) return realFetch(url, init);
      first = false;
      // Simulate a response whose body completes despite cancellation.
      const response = new Response();
      response.json = () => new Promise(resolve => {
        (window as any).finishChat = () => {
          resolve({status: 'ok', messages: [{id: 987654321, message: 'stale'}]});
          return init?.signal?.aborted;
        };
      });
      return Promise.resolve(response);
    };
  });
  await page.goto('/chat/');
  await page.waitForFunction(() => !!(window as any).finishChat);
  const other = page.locator('.chat-user-item:not(.active)').first();
  const id = await other.getAttribute('data-user-id');
  const loaded = page.waitForResponse(r => r.url().includes('/api/chat/messages/' + id + '/'));
  await other.click();
  expect((await loaded).ok()).toBeTruthy();
  expect(await page.evaluate(() => (window as any).finishChat())).toBe(true);
  await expect(page.locator('[data-message-id="987654321"]')).toHaveCount(0);
  await expect(page).toHaveURL('/chat/?user=' + id);
});
