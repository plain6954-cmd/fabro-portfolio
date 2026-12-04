import { expect, type Page, type Request } from '@playwright/test';

const ignoredConsolePatterns = [
  /favicon/i,
  /fontawesome/i,
  /Failed to load resource/i
];

const ignoredRequestPatterns = [
  /favicon/i,
  /fontawesome/i,
  /flagcdn\.com/i,
  /s3\.ap-south-2\.amazonaws\.com/i
];

export function attachPageDiagnostics(page: Page) {
  const consoleErrors: string[] = [];
  const failedRequests: string[] = [];
  const pageErrors: string[] = [];
  // A document replacement cancels outstanding fetches. Track actual document
  // responses and commits, not URL changes from HTMX or a timing grace period.
  type DocumentState = { replacing: boolean; response?: string; replaced: boolean };
  let documentState: DocumentState = { replacing: false, replaced: false };
  const checks = new WeakMap<Request, DocumentState>();
  const cancelled: { owner: DocumentState; failure: string }[] = [];
  const navigation = (r: Request) => r.isNavigationRequest() && r.frame() === page.mainFrame();
  page.on('request', r => {
    const url = new URL(r.url());
    if (navigation(r)) {
      documentState.replacing = url.origin === new URL(page.url()).origin;
      documentState.response = undefined;
    }
    if (r.method() === 'GET' && r.resourceType() === 'fetch' &&
        url.pathname === '/notifications/push/status/' &&
        url.origin === new URL(page.url()).origin && r.frame() === page.mainFrame()) {
      checks.set(r, documentState);
    }
  });
  page.on('response', response => {
    const r = response.request();
    if (navigation(r) && response.ok()) documentState.response = r.url();
    if (checks.has(r) && !response.ok()) failedRequests.push(`Push status HTTP ${response.status()}`);
  });
  page.on('framenavigated', frame => {
    if (frame !== page.mainFrame() || frame.url().split('#')[0] !== documentState.response) return;
    documentState.replaced = documentState.replacing;
    documentState = { replacing: false, replaced: false };
  });

  page.on('console', (message) => {
    if (message.type() !== 'error') return;
    const text = message.text();
    if (!ignoredConsolePatterns.some((pattern) => pattern.test(text))) {
      consoleErrors.push(text);
    }
  });

  page.on('pageerror', (error) => {
    pageErrors.push(error.stack || error.message);
  });

  page.on('requestfailed', (request: Request) => {
    const url = request.url();
    if (navigation(request)) documentState.replacing = false;
    const owner = checks.get(request);
    if (owner?.replacing && request.failure()?.errorText === 'net::ERR_ABORTED') {
      cancelled.push({ owner, failure: 'Push status aborted without document replacement' });
      return;
    }
    if ((url.includes('/api/filtered-skus/')
      || url.includes('/api/available-years/')
      || url.includes('/api/chat/messages/')
      || url.includes('/api/chat/users/')
      || url.includes('/account/activity-access/'))
      && /ERR_ABORTED|NS_BINDING_ABORTED/.test(request.failure()?.errorText || '')) {
      return;
    }
    if (!ignoredRequestPatterns.some((pattern) => pattern.test(url))) {
      failedRequests.push(`${request.method()} ${url} ${request.failure()?.errorText || ''}`.trim());
    }
  });

  return {
    async assertClean() {
      for (const {owner, failure} of cancelled) {
        expect(owner.replaced, failure).toBe(true);
      }
      expect(pageErrors, 'uncaught page errors').toEqual([]);
      expect(consoleErrors, 'browser console errors').toEqual([]);
      expect(failedRequests, 'failed network requests').toEqual([]);
      await expect(page.locator('body')).not.toBeEmpty();
    }
  };
}

export async function expectNoDjangoError(page: Page) {
  await expect(page.locator('body')).not.toContainText(/Traceback|Exception Type|ValueError|ClientError|NameError/i);
}

export async function expectTheme(page: Page, mode: 'dark' | 'light') {
  const body = page.locator('body');
  if (mode === 'light') {
    await expect(body).toHaveClass(/light-mode/);
  } else {
    await expect(body).not.toHaveClass(/light-mode/);
  }
}
