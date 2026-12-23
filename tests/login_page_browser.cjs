// The login page in a real browser, with stand-in answers for its requests.
const { chromium } = require('playwright');
const { readFileSync } = require('fs');
const path = require('path');
const assert = require('node:assert/strict');

const APP = 'http://app.test';
const html = readFileSync(path.join(__dirname, '../static/login.html'), 'utf8').replaceAll('{{CSP_NONCE}}', 'test');
const answer = (status, body) => ({ status, contentType: 'application/json', body: JSON.stringify(body) });

function login({ password, totp_code: code }) {
  if (password !== 'right-password') return answer(401, { detail: 'Invalid credentials' });
  if (!code) return answer(200, { ok: false, requires_totp: true });
  if (code !== '123456') return answer(401, { detail: 'Invalid 2FA code' });
  return answer(200, { ok: true });
}

(async () => {
  const browser = await chromium.launch({ headless: true });
  try {
    const page = await browser.newPage({ viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true });
    const asked = [];
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.route('**/*', route => {
      const request = route.request();
      const target = new URL(request.url()).pathname;
      asked.push(`${request.method()} ${target}`);
      if (target === '/login') return route.fulfill({ contentType: 'text/html', body: html });
      if (target === '/') return route.fulfill({ contentType: 'text/html', body: 'app' });
      if (target === '/api/auth/status') return route.fulfill(answer(200, { authenticated: false }));
      if (target === '/api/auth/login') return route.fulfill(login(request.postDataJSON()));
      return route.fulfill(answer(200, {}));
    });
    const button = page.locator('#submitBtn');
    const refused = async text => {
      await page.locator('#error').filter({ hasText: text }).waitFor({ timeout: 5000 });
      assert(await button.isEnabled(), `the button works again after: ${text}`);
    };

    await page.goto(APP + '/login');
    await page.fill('#username', 'owner');
    await page.fill('#password', 'wrong-password');
    await button.tap();
    await refused('Invalid credentials');

    await page.fill('#password', 'right-password');
    await button.tap();
    await page.locator('#totp-input').waitFor({ timeout: 5000 });
    assert.equal(await button.textContent(), 'Verify');

    await page.fill('#totp-input', '000000');
    await button.tap();
    await refused('Invalid 2FA code');
    assert.equal(await button.textContent(), 'Verify');
    assert.deepEqual([...new Set(asked)], ['GET /login', 'GET /api/auth/status', 'POST /api/auth/login']);

    await page.fill('#totp-input', '123456');
    await button.tap();
    await page.waitForURL(APP + '/', { timeout: 5000 });
    assert.deepEqual(errors, []);
  } finally {
    await browser.close();
  }
})().catch(error => {
  console.error(error);
  process.exit(1);
});
