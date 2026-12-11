import assert from 'node:assert/strict';
import { mkdirSync, readFileSync } from 'node:fs';
import http from 'node:http';
import https from 'node:https';
import { join } from 'node:path';
import test from 'node:test';
import vm from 'node:vm';

const webRoot = new URL('../', import.meta.url);
const html = readFileSync(new URL('public/_dev/browser-test/index.html', webRoot), 'utf8');
const script = html.match(/<script>([\s\S]*?)<\/script>/)[1];
const route = '/_dev/browser-test';
const targetRoute = `${route}/target.html`;
const targetHtml = readFileSync(new URL(`public${targetRoute}`, webRoot), 'utf8');
const navigationTargets = [
  ['same-tab-link', 'normal'],
  ['foreground-tab-link', 'foreground'],
  ['background-tab-link', 'background'],
];

// Minimal DOM and dialog stubs: no browser, permissions, network or real popup.
function fixture({ confirm = true, prompt = '测试文本', search = '', flops, clock = {} } = {}) {
  const nodes = new Map();
  const calls = [];
  const consoleCalls = [];
  const testConsole = Object.fromEntries(['log', 'warn', 'error'].map(level => [level, message => {
    consoleCalls.push([level, message]);
  }]));
  const document = {
    activeElement: null,
    getElementById: id => {
      assert.ok(nodes.has(id), `Missing HTML element: ${id}`);
      return nodes.get(id);
    },
    createElement: () => element(),
  };
  function element() {
    const handlers = new Map();
    return {
      textContent: '', value: '', checked: false, hidden: false, inert: false, children: [],
      addEventListener: (name, handler) => handlers.set(name, handler),
      fire(name, extra = {}) {
        const event = { target: this, defaultPrevented: false,
          preventDefault() { this.defaultPrevented = true; }, ...extra };
        event.handled = handlers.get(name)?.(event);
        return event;
      },
      focus() { document.activeElement = this; },
      prepend(child) { child.parent = this; this.children.unshift(child); },
      get lastElementChild() { return this.children.at(-1); },
      remove() { this.parent.children.splice(this.parent.children.indexOf(this), 1); },
      replaceChildren() { this.children = []; },
    };
  }
  for (const [tag, id] of html.matchAll(/<[^<>]+\bid="([^"]+)"[^<>]*>/g)) {
    assert.ok(!nodes.has(id), `Duplicate id: ${id}`);
    const node = element();
    node.value = tag.match(/\bvalue="([^"]*)"/)?.[1] ?? '';
    node.disabled = /\sdisabled(?:\s|>)/.test(tag);
    nodes.set(id, node);
  }
  const get = id => document.getElementById(id);
  get('html-modal').hidden = true;
  get('test-form').reset = () => {
    get('test-form').fire('reset');
    for (const id of ['text-input', 'textarea-input', 'select-input']) get(id).value = '';
    get('checkbox-input').checked = false;
  };
  // Simulate browser-restored form state; loading the page must reset it.
  get('text-input').value = '上次测试';
  get('checkbox-input').checked = true;
  const window = {
    alert: () => { calls.push('alert'); },
    confirm: () => { calls.push('confirm'); return confirm; },
    prompt: () => { calls.push('prompt'); return prompt; },
    flops,
    location: { search, href: 'https://fixture.invalid' + route, reload: () => calls.push('reload') },
  };
  vm.runInNewContext(script, { console: testConsole, document, window, URLSearchParams, URL, ...clock });
  return { get, calls, consoleCalls, document, click: id => get(id).fire('click') };
}

test('standalone Chinese HTML has no external dependencies or business entry points', () => {
  assert.match(html, /<html lang="zh-CN">/);
  assert.match(html, /隐藏路径不是鉴权机制/);
  assert.match(html, /name="robots" content="noindex, nofollow"/);
  assert.match(html, /connect-src 'self'; form-action 'none'/);
  assert.match(html, /id="html-modal"[^>]* hidden/);
  assert.match(html, /role="dialog" aria-modal="true"/);
  assert.match(html, /color-scheme:\s*light dark\s*;/);
  assert.match(html, /@media\s*\(prefers-color-scheme:\s*dark\)/);
  assert.doesNotMatch(html, /<(?:script|img|iframe)\b[^>]*\bsrc=|<link[^>]*stylesheet/i);
  assert.doesNotMatch(script, /\b(?:XMLHttpRequest|WebSocket|navigator|sessionStorage)\b|document\.cookie|innerHTML/);
  assert.deepEqual([...script.matchAll(/localStorage\.(\w+)/g)].map(match => match[1]).sort(), ['getItem', 'setItem']);
  assert.equal([...html.matchAll(/<script\b/g)].length, 1);
  for (const [tag, href] of html.matchAll(/<a\b[^>]*href="([^"]+)"/g)) {
    if (/\bid="wechat-link"/.test(tag)) { assert.equal(href, 'weixin://'); continue; }
    for (const base of [`${route}`, `${route}/`, `${route}/index.html`]) {
      const target = new URL(href, `https://fixture.invalid${base}`);
      assert.equal(target.origin, 'https://fixture.invalid');
      assert.ok([base, targetRoute].includes(target.pathname), href);
    }
  }
  assert.match(targetHtml, /<h1>跳转目标页<\/h1>/);
  assert.notEqual(targetHtml, html);
  for (const [id, visit] of navigationTargets) {
    const link = html.match(new RegExp(`<a id="${id}"[^>]*>`))?.[0];
    assert.ok(link?.includes(`href="${targetRoute}?visit=${visit}"`));
    if (visit === 'foreground') assert.match(link, /target="_blank" rel="noopener noreferrer"/);
    else assert.doesNotMatch(link, /target=/);
  }
  for (const file of ['src/App.jsx', 'public/sitemap.xml', 'public/llms.txt']) {
    assert.doesNotMatch(readFileSync(new URL(file, webRoot), 'utf8'), /_dev\/browser-test/);
  }
});

test('WeChat is a bare standard link; clicks only log a request and preserve default navigation', () => {
  const links = [...html.matchAll(/<a\b[^>]*\bhref="weixin:\/\/"[^>]*>([^<]+)<\/a>/g)];
  assert.equal(links.length, 1);
  assert.match(links[0][0], /id="wechat-link"/);
  assert.equal(links[0][1], '打开微信');
  assert.doesNotMatch(links[0][0], /target=|onclick=|download=/);
  assert.match(html, /本机已安装微信并注册其协议/);
  assert.match(html, /确认框由浏览器显示/);
  assert.match(html, /判定 App 是否真实打开/);
  const f = fixture();
  assert.deepEqual(f.calls, []);
  assert.equal(f.get('event-log').children.length, 0);
  assert.equal(f.click('wechat-link').defaultPrevented, false);
  assert.deepEqual(f.calls, [], 'No website JS confirm/alert/prompt replaces the browser confirmation');
  assert.match(f.get('wechat-result').textContent, /^已点击打开微信（weixin:\/\/）；仅记录请求，无法判断确认结果或微信是否实际打开。\n时间：/);
  assert.equal(f.get('event-log').children.length, 1);
  assert.match(f.get('event-log').children[0].textContent, /Z · 外部协议请求：已点击/);
});

test('Console buttons emit only fixed prefixed levels and current ISO times', () => {
  const f = fixture();
  assert.deepEqual(f.consoleCalls, []);
  for (const level of ['log', 'warn', 'error']) {
    f.click(`console-${level}-button`);
    assert.equal(f.consoleCalls.at(-1)[0], level);
    assert.match(f.consoleCalls.at(-1)[1], new RegExp(`^\\[FLOPS_BROWSER_CONSOLE_TEST\\] ${level.toUpperCase()} \\d{4}-\\d{2}-\\d{2}T.*Z$`));
  }
  const beforeAll = f.consoleCalls.length;
  f.click('console-all-button');
  assert.deepEqual(f.consoleCalls.slice(beforeAll).map(([level]) => level), ['log', 'warn', 'error']);
  assert.match(f.get('console-result').textContent,
    /^已输出 log \/ warn \/ error\nlog: .*Z\nwarn: .*Z\nerror: .*Z\n时间：.*Z$/s);
  assert.match(html, /只输出固定测试文案和点击时的时间，不读取或收集输入、凭据、Cookie 等数据，也不执行用户脚本/);
});

test('load and reload are silent and restore a reusable initial state', () => {
  const f = fixture();
  assert.deepEqual(f.calls, []);
  assert.equal(f.get('html-modal').hidden, true);
  assert.equal(f.get('test-content').inert, false);
  assert.equal(f.get('text-input').value, '');
  assert.equal(f.get('checkbox-input').checked, false);
  assert.equal(f.get('event-log').children.length, 0);
  f.click('reload-button');
  assert.deepEqual(f.calls, ['reload']);
  assert.deepEqual(fixture().calls, []);
});

test('native dialog callbacks distinguish undefined, booleans, null, empty and literal strings', () => {
  const cases = [
    ['alert', {}, 'undefined（调用已返回，无取消返回值）'],
    ['confirm', { confirm: true }, 'true（确认）'],
    ['confirm', { confirm: false }, 'false（取消）'],
    ['prompt', { prompt: null }, 'null（取消）'],
    ['prompt', { prompt: '' }, '""（确认，空字符串）'],
    ['prompt', { prompt: 'null' }, '"null"（确认，字符串）'],
    ['prompt', { prompt: '<b>测试</b>\n第二行' }, '"<b>测试</b>\\n第二行"（确认，字符串）'],
  ];
  for (const [kind, options, expected] of cases) {
    const f = fixture(options);
    assert.deepEqual(f.calls, []);
    f.click(`${kind}-button`);
    assert.deepEqual(f.calls, [kind]);
    assert.ok(f.get(`${kind}-result`).textContent.startsWith(`${expected}\n时间：`));
    const entries = f.get('event-log').children;
    assert.equal(entries.length, 2);
    assert.match(entries[0].textContent, /^\d{4}-\d{2}-\d{2}T.*Z · /);
    assert.ok(entries[0].textContent.endsWith(expected));
    assert.ok(entries[1].textContent.endsWith(`调用 window.${kind}`));
  }
});

test('HTML modal uses DOM state and returns focus without a native dialog', () => {
  const f = fixture();
  for (const [id, label] of [['modal-cancel-button', '取消'], ['modal-confirm-button', '确认']]) {
    f.click('modal-button');
    assert.equal(f.get('html-modal').hidden, false);
    assert.equal(f.get('test-content').inert, true);
    assert.equal(f.document.activeElement, f.get('modal-cancel-button'));
    assert.equal(f.get('html-modal').fire('keydown', { key: 'Tab', shiftKey: true }).defaultPrevented, true);
    assert.equal(f.document.activeElement, f.get('modal-confirm-button'));
    f.get('html-modal').fire('keydown', { key: 'Tab' });
    assert.equal(f.document.activeElement, f.get('modal-cancel-button'));
    f.click(id);
    assert.ok(f.get('modal-result').textContent.startsWith(label));
    assert.equal(f.get('html-modal').hidden, true);
    assert.equal(f.get('test-content').inert, false);
    assert.equal(f.document.activeElement, f.get('modal-button'));
  }
  f.click('modal-button');
  f.get('html-modal').fire('keydown', { key: 'Escape' });
  assert.equal(f.get('html-modal').hidden, true);
  f.click('modal-button');
  f.click('html-modal');
  assert.equal(f.get('html-modal').hidden, true);
  assert.deepEqual(f.calls, []);
});

test('form stays local, logs are bounded and clearable, query markers are harmless', () => {
  const f = fixture();
  f.get('text-input').value = '<img src=x>';
  f.get('textarea-input').value = '一\n二';
  f.get('select-input').value = 'beta';
  f.get('checkbox-input').checked = true;
  assert.equal(f.get('test-form').fire('submit').defaultPrevented, true);
  assert.deepEqual(JSON.parse(f.get('form-result').textContent.split('\n时间：')[0]), {
    input: '<img src=x>', textarea: '一\n二', select: 'beta', checkbox: true,
  });
  for (let i = 0; i < 110; i++) f.get('test-form').fire('submit');
  assert.equal(f.get('event-log').children.length, 100);
  f.get('test-form').reset();
  assert.equal(f.get('checkbox-input').checked, false);
  f.click('clear-log-button');
  assert.equal(f.get('event-log').children.length, 0);
  assert.deepEqual(f.calls, []);
  assert.match(fixture({ search: '?visit=normal' }).get('visit-status').textContent, /普通跳转/);
  assert.match(fixture({ search: '?visit=tab' }).get('visit-status').textContent, /新标签链接/);
  assert.equal(fixture({ search: '?visit=<script>' }).get('visit-status').textContent, '');
});

test('wait test defaults to 100 seconds and reports unsupported CoBrowser', async () => {
  for (const flops of [undefined, { waitForTask: () => assert.fail('unsupported API called') }]) {
    const f = fixture({ flops });
    assert.equal(f.get('wait-duration').value, '100');
    assert.match(f.get('wait-result').textContent, /请在支持新版回执的 CoBrowser 中打开/);
    await f.click('wait-start').handled;
    assert.match(f.get('event-log').children[0].textContent, /Z · 等待任务测试：前端模式 · 请在支持新版回执的 CoBrowser 中打开/);
  }
});

function waitFixture(t) {
  t.mock.timers.enable({ apis: ['Date', 'setTimeout'], now: 0 });
  const calls = [];
  const lease = () => new Date(Date.now() + 60000).toISOString();
  const flops = {
    waitNotificationVersion: 1,
    async waitForTask(options) {
      calls.push(['register', options]);
      return { success: true, waitId: 'fixture', heartbeatIntervalMs: 1200, leaseExpiresAt: lease() };
    },
    async heartbeatTask(id) {
      calls.push(['heartbeat', id]);
      return { success: true, leaseExpiresAt: lease() };
    },
    async finishTask(id, options) {
      calls.push(['finish', id, options]);
      return { success: true };
    },
  };
  const f = fixture({ flops, clock: { Date, performance: { now: () => Date.now() }, setTimeout, clearTimeout } });
  return { ...f, calls, flops };
}

test('wait test follows the heartbeat interval before completing with distinct receipts', async t => {
  const f = waitFixture(t);
  f.get('wait-duration').value = '2';
  const run = f.click('wait-start').handled;
  await new Promise(setImmediate);
  assert.match(f.get('wait-result').textContent, /剩余 2 秒/);
  t.mock.timers.tick(1000);
  await new Promise(setImmediate);
  assert.deepEqual(f.calls.map(([name]) => name), ['register']);
  t.mock.timers.tick(200);
  await new Promise(setImmediate);
  assert.deepEqual(f.calls.map(([name]) => name), ['register', 'heartbeat']);
  t.mock.timers.tick(800);
  await run;
  assert.deepEqual(f.calls.map(([name]) => name), ['register', 'heartbeat', 'finish']);
  assert.equal(f.calls[2][1], 'fixture');
  const registered = f.calls[0][1].notification;
  const completed = f.calls[2][2].notification;
  for (const field of ['title', 'subtitle', 'agentText']) assert.notEqual(registered[field], completed[field]);
  assert.equal(completed.url, 'https://fixture.invalid' + targetRoute);
  assert.match(f.get('wait-result').textContent, /完成回执已送达服务端/);
});

test('early finish wakes the countdown and sends only one completion', async t => {
  const f = waitFixture(t);
  const run = f.click('wait-start').handled;
  await new Promise(setImmediate);
  f.click('wait-finish');
  f.click('wait-finish');
  await run;
  t.mock.timers.tick(100000);
  assert.deepEqual(f.calls.map(([name]) => name), ['register', 'finish']);
  assert.equal(f.get('wait-finish').disabled, true);
  assert.equal(f.get('wait-start').disabled, false);
});

test('wait test retries busy heartbeats and reports lease expiry', async t => {
  const f = waitFixture(t);
  f.get('wait-duration').value = '4';
  f.flops.waitForTask = async () => ({
    success: true, waitId: 'fixture', heartbeatIntervalMs: 1200, leaseExpiresAt: new Date(2400).toISOString(),
  });
  let heartbeatCount = 0;
  f.flops.heartbeatTask = async () => {
    heartbeatCount++;
    return { success: false, reason: 'busy', retryAfterMs: 2000 };
  };
  const run = f.click('wait-start').handled;
  await new Promise(setImmediate);
  t.mock.timers.tick(1000);
  await new Promise(setImmediate);
  t.mock.timers.tick(200);
  await new Promise(setImmediate);
  assert.equal(heartbeatCount, 1);
  assert.match(f.get('event-log').children[0].textContent, /续租重试中…（busy）/);
  t.mock.timers.tick(1000);
  await new Promise(setImmediate);
  t.mock.timers.tick(200);
  await run;
  assert.equal(heartbeatCount, 1);
  assert.deepEqual(f.calls, []);
  assert.match(f.get('wait-result').textContent, /租约已到期（lease_expired）/);
});

test('two unavailable heartbeats back off, then a successful heartbeat resumes the countdown', async t => {
  const f = waitFixture(t);
  f.get('wait-duration').value = '3';
  const renew = f.flops.heartbeatTask;
  let attempts = 0;
  f.flops.heartbeatTask = async id => {
    if (++attempts <= 2) return { success: false, reason: 'unavailable' };
    return renew(id);
  };
  const advance = async ms => {
    t.mock.timers.tick(ms);
    await new Promise(setImmediate);
  };
  const run = f.click('wait-start').handled;
  await new Promise(setImmediate);
  await advance(1000);
  await advance(200);
  assert.equal(attempts, 1);
  assert.match(f.get('wait-result').textContent, /续租重试中…（unavailable）剩余 2 秒/);
  await advance(249);
  assert.equal(attempts, 1);
  await advance(1);
  assert.equal(attempts, 2);
  await advance(499);
  assert.equal(attempts, 2);
  await advance(1);
  assert.equal(attempts, 3);
  assert.match(f.get('wait-result').textContent, /已登记，剩余 2 秒/);
  assert.match(f.get('event-log').children[0].textContent, /续租成功/);
  await advance(1000);
  await advance(50);
  await run;
  assert.deepEqual(f.calls.map(([name]) => name), ['register', 'heartbeat', 'finish']);
});

test('unavailable heartbeats retry until the known lease expires', async t => {
  const f = waitFixture(t);
  f.flops.waitForTask = async () => ({
    success: true, waitId: 'fixture', heartbeatIntervalMs: 1200, leaseExpiresAt: new Date(1600).toISOString(),
  });
  let attempts = 0;
  f.flops.heartbeatTask = async () => {
    attempts++;
    throw new Error('fixture transport rejected');
  };
  const run = f.click('wait-start').handled;
  await new Promise(setImmediate);
  for (const ms of [1000, 200, 250, 149]) {
    t.mock.timers.tick(ms);
    await new Promise(setImmediate);
  }
  assert.equal(attempts, 2);
  assert.match(f.get('wait-result').textContent, /续租重试中…（unavailable）/);
  t.mock.timers.tick(1);
  await run;
  assert.match(f.get('wait-result').textContent, /租约已到期（lease_expired）/);
  assert.deepEqual(f.calls, []);
});

test('the countdown can complete during backoff while the lease is valid', async t => {
  const f = waitFixture(t);
  f.get('wait-duration').value = '2';
  let attempts = 0;
  f.flops.heartbeatTask = async () => {
    attempts++;
    return { success: false, reason: 'busy', retryAfterMs: 5000 };
  };
  const run = f.click('wait-start').handled;
  await new Promise(setImmediate);
  for (const ms of [1000, 200]) {
    t.mock.timers.tick(ms);
    await new Promise(setImmediate);
  }
  assert.match(f.get('wait-result').textContent, /续租重试中/);
  t.mock.timers.tick(800);
  await run;
  assert.equal(attempts, 1);
  assert.deepEqual(f.calls.map(([name]) => name), ['register', 'finish']);
});

for (const [reason, message] of [
  ['not_active', '服务端报告等待任务已不再活动'],
  ['not_found', '服务端找不到等待任务'],
  ['cancelled', '等待任务已取消'],
  ['already_terminal', '服务端报告等待任务已结束'],
]) {
  test(`heartbeat terminal reason ${reason} ends immediately`, async t => {
    const f = waitFixture(t);
    let attempts = 0;
    f.flops.heartbeatTask = async () => {
      attempts++;
      return { success: false, reason };
    };
    const run = f.click('wait-start').handled;
    await new Promise(setImmediate);
    t.mock.timers.tick(1000);
    await new Promise(setImmediate);
    t.mock.timers.tick(200);
    await run;
    assert.equal(attempts, 1);
    assert.ok(f.get('wait-result').textContent.includes(`${message}（${reason}）`));
    assert.deepEqual(f.calls.map(([name]) => name), ['register']);
    assert.equal(f.get('wait-start').disabled, false);
  });
}

// Opt-in GET checks use the existing deployment. They never start a server.
const origin = process.env.FLOPS_BROWSER_TEST_ORIGIN;
async function getPage(path) {
  const url = new URL(path, origin);
  const transport = url.protocol === 'https:' ? https : http;
  return new Promise((resolve, reject) => {
    const req = transport.get(url, { headers: { 'Accept-Encoding': 'identity' } }, res => {
      const parts = [];
      res.on('data', part => parts.push(part));
      res.on('error', reject);
      res.on('end', () => resolve({ status: res.statusCode, headers: res.headers, body: Buffer.concat(parts).toString('utf8') }));
    });
    req.setTimeout(10000, () => req.destroy(new Error(`GET timed out: ${url.pathname}`)));
    req.on('error', reject);
  });
}

test('deployed test and destination routes return their exact standalone HTML', { skip: !origin }, async () => {
  const paths = [route, `${route}/`, `${route}/index.html`, targetRoute,
    ...navigationTargets.map(([, visit]) => `${targetRoute}?visit=${visit}`)];
  for (const path of paths) {
    const response = await getPage(path);
    assert.equal(response.status, 200, path);
    assert.match(response.headers['content-type'], /^text\/html\b/);
    assert.equal(response.body, path.startsWith(targetRoute) ? targetHtml : html, path);
  }
});

test('retired standalone receipt route returns 404', { skip: !origin }, async () => {
  const response = await getPage(`${route}/wait-notification.html`);
  assert.equal(response.status, 404);
});

test('existing homepage, login and public API still serve their original content', { skip: !origin }, async () => {
  const appHtml = readFileSync(new URL('dist/index.html', webRoot), 'utf8');
  for (const path of ['/', '/login']) {
    const response = await getPage(path);
    assert.equal(response.status, 200, path);
    assert.equal(response.body, appHtml, path);
    assert.doesNotMatch(response.body, /CoBrowser 浏览器测试/);
  }
  const api = await getPage('/api/client/compatibility');
  assert.equal(api.status, 200);
  assert.match(api.headers['content-type'], /^application\/json\b/);
  assert.equal(typeof JSON.parse(api.body), 'object');
});

// Opt-in real rendering with an already installed Playwright module. This uses
// a fresh headless Chromium profile, never Electron or the user's browser.
const playwrightModule = process.env.FLOPS_BROWSER_TEST_PLAYWRIGHT;
test('browser themes update immediately with readable controls, logs and HTML modal', {
  skip: !playwrightModule, timeout: 60000,
}, async t => {
  const { chromium } = await import(playwrightModule);
  const browser = await chromium.launch({ headless: true,
    executablePath: process.env.FLOPS_BROWSER_TEST_CHROMIUM || chromium.executablePath() });
  t.after(() => browser.close());
  const screenshots = process.env.FLOPS_BROWSER_TEST_SCREENSHOTS;
  if (screenshots) mkdirSync(screenshots, { recursive: true });
  const nativeDialogs = [], errors = [];
  const url = origin ? new URL(route, origin).href : new URL('public/_dev/browser-test/index.html', webRoot).href;

  for (const initial of ['light', 'dark']) {
    const context = await browser.newContext({ colorScheme: initial, viewport: { width: 1100, height: 900 } });
    const page = await context.newPage();
    const consoleMessages = [];
    page.on('console', message => consoleMessages.push([message.type(), message.text()]));
    page.on('dialog', async dialog => { nativeDialogs.push(dialog.type()); await dialog.dismiss(); });
    page.on('pageerror', error => errors.push(error.message));
    const response = await page.goto(url);
    if (origin) { assert.equal(response.status(), 200); assert.equal(await response.text(), html); }
    assert.equal(await page.locator('#html-modal').isVisible(), false);
    await page.locator('#console-all-button').click();
    assert.deepEqual(consoleMessages.map(([level]) => level), ['log', 'warning', 'error']);
    assert.ok(consoleMessages.every(([, message]) => /^\[FLOPS_BROWSER_CONSOLE_TEST\] (?:LOG|WARN|ERROR) \d{4}-\d{2}-\d{2}T.*Z$/.test(message)));
    await page.evaluate(() => { window.themeProbeDocument = {}; });
    const marker = await page.evaluateHandle(() => window.themeProbeDocument);
    await page.locator('#text-input').fill('主题测试文本');
    await page.locator('#textarea-input').fill('第一行\n第二行');
    await page.locator('#select-input').selectOption('beta');
    await page.locator('#checkbox-input').check();
    await page.locator('button[type="submit"]').click();
    const result = await page.locator('#form-result').textContent();

    async function audit(scheme, modal = false) {
      const metrics = await page.evaluate(modal => {
        const rgb = value => value.match(/[\d.]+/g).map(Number);
        const blend = (front, back) => front.slice(0, 3).map((v, i) => v * (front[3] ?? 1) + back[i] * (1 - (front[3] ?? 1)));
        const luminance = color => color.slice(0, 3).map(v => v / 255)
          .map(v => v <= .04045 ? v / 12.92 : ((v + .055) / 1.055) ** 2.4)
          .reduce((sum, v, i) => sum + v * [.2126, .7152, .0722][i], 0);
        const contrast = (a, b) => (Math.max(luminance(a), luminance(b)) + .05) / (Math.min(luminance(a), luminance(b)) + .05);
        const background = element => {
          const ancestors = [];
          for (let e = element; e; e = e.parentElement) ancestors.unshift(e);
          return ancestors.reduce((bg, e) => blend(rgb(getComputedStyle(e).backgroundColor), bg), [255, 255, 255]);
        };
        const selectors = modal ? ['.modal', '.modal p', '.modal button'] :
          ['html', '.panel', '.case', '.muted', '.notice', 'a', 'output', '#event-log li', 'input[type="text"]', 'textarea', 'select', 'button'];
        const rows = selectors.flatMap(selector => [...document.querySelectorAll(selector)]
          .filter(e => e.getClientRects().length).map(e => {
            const style = getComputedStyle(e), bg = background(e);
            return { selector, ratio: contrast(rgb(style.color), bg) };
          }));
        const controls = [...document.querySelectorAll('input[type="text"], textarea, select')].map(e => ({
          selector: e.tagName, ratio: contrast(rgb(getComputedStyle(e).borderTopColor), background(e)),
          scheme: getComputedStyle(e).colorScheme,
        }));
        const placeholders = [...document.querySelectorAll('[placeholder]')].map(e => ({
          selector: e.tagName, ratio: contrast(rgb(getComputedStyle(e, '::placeholder').color), background(e)),
        }));
        const target = document.querySelector(modal ? '.modal' : 'html');
        return { rows, controls, placeholders, dark: matchMedia('(prefers-color-scheme: dark)').matches,
          scheme: getComputedStyle(document.documentElement).colorScheme, background: getComputedStyle(target).backgroundColor,
          darkSurface: luminance(background(target)) < .1, checkboxScheme: getComputedStyle(document.querySelector('#checkbox-input')).colorScheme };
      }, modal);
      assert.equal(metrics.dark, scheme === 'dark');
      assert.equal(metrics.darkSurface, scheme === 'dark');
      assert.equal(metrics.scheme, 'light dark');
      assert.equal(metrics.checkboxScheme, 'light dark');
      assert.ok(metrics.rows.length > 0);
      for (const row of [...metrics.rows, ...metrics.placeholders]) assert.ok(row.ratio >= 4.5, `${scheme} ${row.selector}: text contrast ${row.ratio}`);
      for (const row of metrics.controls) {
        assert.ok(row.ratio >= 3, `${scheme} ${row.selector}: border contrast ${row.ratio}`);
        assert.equal(row.scheme, 'light dark');
      }
      if (screenshots) await page.screenshot({ path: join(screenshots, `${scheme}-${modal ? 'modal' : 'page'}.png`), fullPage: !modal });
      return metrics.background;
    }

    const first = await audit(initial);
    for (const scheme of [initial === 'light' ? 'dark' : 'light', initial]) {
      await page.emulateMedia({ colorScheme: scheme });
      const current = await audit(scheme);
      if (scheme === initial) assert.equal(current, first); else assert.notEqual(current, first);
      for (const selector of ['#modal-button', '#alert-button']) {
        await page.locator(selector).hover(); // Never click a native dialog button.
        await audit(scheme);
      }
      await page.mouse.move(0, 0);
      await page.locator('#modal-button').click();
      assert.equal(await page.locator('#html-modal').isVisible(), true);
      const before = await audit(scheme, true);
      const changed = scheme === 'light' ? 'dark' : 'light';
      await page.emulateMedia({ colorScheme: changed });
      assert.notEqual(await audit(changed, true), before);
      await page.keyboard.press('Escape');
      assert.equal(await page.locator('#html-modal').isVisible(), false);
      assert.equal(await page.evaluate(saved => saved === window.themeProbeDocument, marker), true);
      assert.equal(await page.locator('#text-input').inputValue(), '主题测试文本');
      assert.equal(await page.locator('#textarea-input').inputValue(), '第一行\n第二行');
      assert.equal(await page.locator('#select-input').inputValue(), 'beta');
      assert.equal(await page.locator('#checkbox-input').isChecked(), true);
      assert.equal(await page.locator('#form-result').textContent(), result);
      for (const id of ['alert', 'confirm', 'prompt']) assert.equal(await page.locator(`#${id}-result`).textContent(), '尚未触发');
    }
    await context.close();
  }
  assert.deepEqual(nativeDialogs, [], 'Theme checks must never open native dialogs');
  assert.deepEqual(errors, []);
});

test('backend demo hands the one-time claim to the fixed same-origin path only after approval', async () => {
  const claimCode = 'fxc_' + 'A'.repeat(43);
  let approved = false;
  let endpoint = 'https://fixture.invalid/api/external-waits';
  const requests = [];
  let finishWindow;
  const f = fixture({
    flops: {
      waitNotificationVersion: 1,
      waitForTask: async options => {
        assert.equal(options.mode, 'backend');
        assert.equal(options.notification.title, '站点后台已接单');
        return approved ? { success: true, endpoint, claimCode } : { success: false };
      },
    },
    clock: {
      AbortSignal,
      setTimeout: (resolve, delay) => {
        assert.equal(delay, 100000);
        finishWindow = resolve;
      },
      fetch: async (path, options) => {
        requests.push({ path, options });
        return { status: 202 };
      },
    },
  });
  assert.equal(requests.length, 0);
  const backend = f.get('wait-backend');
  backend.checked = true;
  backend.fire('change');
  await f.click('wait-start').handled;
  assert.equal(requests.length, 0);

  approved = true;
  endpoint = 'https://other.invalid/api/external-waits';
  await f.click('wait-start').handled;
  assert.equal(requests.length, 0);

  endpoint = 'https://fixture.invalid/api/external-waits';
  const run = f.click('wait-start').handled;
  f.click('wait-start');
  await new Promise(setImmediate);
  assert.equal(f.get('wait-modes').disabled, true);
  assert.equal(f.get('wait-finish').disabled, true);
  assert.equal(requests.length, 1);
  assert.equal(requests[0].path, '/_dev/browser-test/backend-wait');
  assert.equal(requests[0].options.credentials, 'omit');
  assert.equal(requests[0].options.redirect, 'error');
  assert.deepEqual(JSON.parse(requests[0].options.body), { claimCode });
  assert.match(f.get('wait-result').textContent, /现在可以关闭网页/);
  assert.ok(!JSON.stringify(f.get('wait-result')).includes(claimCode));
  finishWindow();
  await run;
  assert.match(f.get('wait-result').textContent, /请在原对话查看实际结果/);
  assert.equal(f.get('wait-modes').disabled, false);
});

test('backend demo forwards optional notificationSealPubkey to backend-wait for end-to-end pinning', async () => {
  const claimCode = 'fxc_' + 's'.repeat(43);
  const sealPubkey = 'K'.repeat(43);
  const requests = [];
  let finishWindow;
  const f = fixture({
    flops: {
      waitNotificationVersion: 1,
      waitForTask: async () => ({
        success: true,
        endpoint: 'https://fixture.invalid/api/external-waits',
        claimCode,
        notificationSealPubkey: sealPubkey,
      }),
    },
    clock: {
      AbortSignal,
      setTimeout: resolve => { finishWindow = resolve; },
      fetch: async (path, options) => {
        requests.push({ path, options });
        return { status: 202 };
      },
    },
  });
  const backend = f.get('wait-backend');
  backend.checked = true;
  backend.fire('change');
  const run = f.click('wait-start').handled;
  await new Promise(setImmediate);
  assert.equal(requests.length, 1);
  assert.deepEqual(JSON.parse(requests[0].options.body), { claimCode, sealPubkey });
  finishWindow();
  await run;
});

test('one wait UI switches modes and locks the browser controls during each run', {
  skip: !playwrightModule, timeout: 30000,
}, async t => {
  const handoffs = [];
  const server = http.createServer(async (req, res) => {
    if (req.method === 'POST' && req.url === route + '/backend-wait') {
      const chunks = [];
      for await (const chunk of req) chunks.push(chunk);
      handoffs.push({ body: JSON.parse(Buffer.concat(chunks)), headers: req.headers });
      res.writeHead(202).end();
      return;
    }
    res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' }).end(html);
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(() => server.close());
  const { chromium } = await import(playwrightModule);
  const browser = await chromium.launch({ headless: true,
    executablePath: process.env.FLOPS_BROWSER_TEST_CHROMIUM || chromium.executablePath() });
  t.after(() => browser.close());

  const page = await browser.newPage();
  await page.addInitScript(() => {
    const calls = window.demoCalls = [];
    const lease = () => new Date(Date.now() + 60000).toISOString();
    window.flops = {
      waitNotificationVersion: 1,
      waitForTask(options) {
        calls.push(options.mode);
        return new Promise(resolve => {
          window.answerDemo = approved => resolve(!approved ? { success: false, reason: 'declined' }
            : options.mode === 'frontend'
              ? { success: true, waitId: 'synthetic-front', heartbeatIntervalMs: 1000, leaseExpiresAt: lease() }
              : { success: true, endpoint: location.origin + '/api/external-waits', claimCode: 'synthetic-claim' });
        });
      },
      heartbeatTask() {
        calls.push('heartbeat');
        return { success: true, leaseExpiresAt: lease() };
      },
      finishTask() {
        calls.push('finish');
        return { success: true };
      },
    };
  });
  await page.clock.install();
  await page.goto('http://127.0.0.1:' + server.address().port + route);
  const start = page.getByRole('button', { name: '开始测试', exact: true });
  const finish = page.getByRole('button', { name: '提前结束', exact: true });
  const frontend = page.getByRole('radio', { name: '前端模式' });
  const backend = page.getByRole('radio', { name: '后端模式' });
  const duration = page.locator('#wait-duration');
  const status = page.locator('#wait-result');
  const calls = () => page.evaluate(() => window.demoCalls);

  assert.equal(await frontend.isChecked(), true);
  await duration.fill('25');
  // Bypass Playwright actionability so the second click really hits a disabled DOM button.
  await start.evaluate(button => { button.click(); button.click(); });
  assert.deepEqual(await calls(), ['frontend']);
  assert.equal(await backend.isDisabled(), true);
  await backend.evaluate(input => input.click());
  assert.equal(await frontend.isChecked(), true);
  await page.evaluate(() => window.answerDemo(false));
  await status.getByText(/前端模式.*declined/).waitFor();
  assert.equal(await backend.isEnabled(), true);

  await backend.check();
  assert.equal(await duration.inputValue(), '100');
  assert.equal(await duration.isDisabled(), true);
  assert.equal(await finish.isDisabled(), true);
  await start.click();
  await page.evaluate(() => window.answerDemo(false));
  await status.getByText(/后端模式.*declined/).waitFor();
  assert.equal(handoffs.length, 0);

  await frontend.check();
  assert.equal(await duration.inputValue(), '25');
  await start.click();
  await page.evaluate(() => window.answerDemo(true));
  await finish.waitFor();
  await page.clock.runFor(1200);
  assert.deepEqual((await calls()).slice(-2), ['frontend', 'heartbeat']);
  assert.equal(await backend.isDisabled(), true);
  await finish.click();
  await status.getByText(/前端模式.*完成回执已送达/).waitFor();
  assert.equal((await calls()).at(-1), 'finish');
  assert.equal(handoffs.length, 0);

  await backend.check();
  await start.evaluate(button => { button.click(); button.click(); });
  assert.equal(await frontend.isDisabled(), true);
  await page.evaluate(() => window.answerDemo(true));
  await status.getByText(/后端模式.*现在可以关闭网页/).waitFor();
  assert.equal(await start.isDisabled(), true);
  assert.equal(await finish.isDisabled(), true);
  assert.equal(handoffs.length, 1);
  assert.deepEqual(handoffs[0].body, { claimCode: 'synthetic-claim' });
  assert.equal(handoffs[0].headers.cookie, undefined);
  assert.equal(handoffs[0].headers['sec-fetch-site'], 'same-origin');
  assert.doesNotMatch(await page.locator('#wait-test, #event-log').allTextContents().then(parts => parts.join()), /synthetic-claim/);
  await page.clock.runFor(100001);
  await status.getByText(/后端模式.*请在原对话查看实际结果/).waitFor();
  assert.equal(await frontend.isEnabled(), true);
  assert.deepEqual(await calls(), ['frontend', 'backend', 'frontend', 'heartbeat', 'finish', 'backend']);
});

test('the recovery UI uses only the presenting bridge and keeps task IDs out of the DOM', {
  skip: !playwrightModule, timeout: 30000,
}, async t => {
  const { chromium } = await import(playwrightModule);
  const browser = await chromium.launch({ headless: true,
    executablePath: process.env.FLOPS_BROWSER_TEST_CHROMIUM || chromium.executablePath() });
  t.after(() => browser.close());
  const page = await browser.newPage();
  const address = 'http://127.0.0.1:41819';
  const methods = [];
  await page.route(address + '/**', async routeRequest => {
    methods.push(routeRequest.request().method());
    if (routeRequest.request().url().endsWith('/backend-wait-instance')) {
      return routeRequest.fulfill({ json: { startedAtMs: Date.now() - 60000 } });
    }
    return routeRequest.fulfill({ contentType: 'text/html', body: html });
  });
  await page.addInitScript(() => {
    const tasks = ['a', 'b'].map((suffix, index) => ({
      wait_id: 'xw_' + suffix.repeat(32), state: 'active',
      registered_at: new Date(Date.now() - 5000 - index * 5000).toISOString(), finish_requested: false,
    }));
    window.waitCommands = [];
    window.flops = {
      siteWaitControl: async id => {
        if (id) {
          window.waitCommands.push(id);
          tasks.find(task => task.wait_id === id).state = 'succeeded';
        }
        return { success: true, waits: tasks };
      },
      waitForTask: () => { throw new Error('Restoration never authorizes'); },
    };
  });
  await page.goto(address + route);
  const panel = page.locator('#wait-test');
  await panel.getByText('2 项任务进行中', { exact: false }).waitFor();
  const remaining = await page.locator('#wait-backend-tasks span').allTextContents();
  assert.equal(remaining.length, 2);
  const [firstSeconds, secondSeconds] = remaining.map(text => Number(text.match(/约剩 (\d+) 秒/)[1]));
  assert.ok(Math.abs(firstSeconds - secondSeconds - 5) <= 1);
  assert.equal(await page.locator('#wait-start').isDisabled(), true);
  assert.equal(await panel.locator('select').count(), 0);
  assert.doesNotMatch(await panel.textContent(), /xw_|会话ID|继续查找|刷新列表/);
  const first = page.locator('#wait-backend-tasks button').first();
  await first.evaluate(button => { button.click(); button.click(); });
  await panel.getByText('进行中 · 约剩', { exact: false }).waitFor();
  assert.deepEqual(await page.evaluate(() => window.waitCommands), ['xw_' + 'a'.repeat(32)]);
  const last = page.locator('#wait-finish');
  await last.click();
  await panel.getByText('已完成', { exact: false }).waitFor();
  assert.deepEqual(await page.evaluate(() => window.waitCommands), [
    'xw_' + 'a'.repeat(32), 'xw_' + 'b'.repeat(32),
  ]);
  assert.ok(methods.every(method => method === 'GET'));
});

test('backend countdown ticks between reads, resumes from registration and waits for a terminal receipt', {
  skip: !playwrightModule, timeout: 30000,
}, async t => {
  const { chromium } = await import(playwrightModule);
  const browser = await chromium.launch({ headless: true,
    executablePath: process.env.FLOPS_BROWSER_TEST_CHROMIUM || chromium.executablePath() });
  t.after(() => browser.close());
  const context = await browser.newContext();
  const address = 'http://127.0.0.1:41819';
  const start = Date.parse('2026-12-05T12:00:00Z');
  const task = { wait_id: 'xw_' + 'c'.repeat(32), state: 'active',
    registered_at: new Date(start).toISOString(), finish_requested: false };
  let state = 'active';
  let instanceAt = start - 1000;
  let reads = 0;
  await context.route(address + '/**', req => req.request().url().endsWith('/backend-wait-instance')
    ? req.fulfill({ json: { startedAtMs: instanceAt } })
    : req.fulfill({ contentType: 'text/html', body: html }));
  await context.exposeFunction('readTimerTask', () => {
    reads++;
    return { success: true, waits: [{ ...task, state }] };
  });
  await context.addInitScript(() => {
    window.flops = { siteWaitControl: () => window.readTimerTask() };
    localStorage.setItem('flops-browser-test-mode', 'backend');
  });
  const page = await context.newPage();
  await page.clock.install({ time: start - 1000 });
  await page.clock.pauseAt(start);
  await page.goto(address + route);
  const result = page.locator('#wait-result');
  await result.getByText(/约剩 100 秒/).waitFor();
  assert.equal(await page.locator('#wait-start').isDisabled(), true);
  const readsBeforeTick = reads;
  await page.clock.runFor(1000);
  await result.getByText(/约剩 99 秒/).waitFor();
  assert.equal(reads, readsBeforeTick, 'a display tick does not poll or renew');
  await page.reload();
  await result.getByText(/约剩 99 秒/).waitFor();

  await page.clock.setSystemTime(start + 98000);
  await page.clock.runFor(1000);
  await result.getByText(/约剩 1 秒/).waitFor();
  await page.clock.runFor(1000);
  await result.getByText(/等待完成回执/).waitFor();
  assert.doesNotMatch(await result.textContent(), /已完成/);
  state = 'succeeded';
  await page.clock.runFor(2000);
  await result.getByText(/已完成/).waitFor();
  assert.equal(await page.locator('#wait-finish').isDisabled(), true);
  assert.equal(await page.locator('#wait-start').isEnabled(), true);

  state = 'active';
  instanceAt = start + 1000;
  await page.reload();
  await result.getByText(/暂时无法确认任务是否仍在运行/).waitFor();
  assert.equal(await page.locator('#wait-finish').isDisabled(), true);
  assert.equal(await page.locator('#wait-start').isDisabled(), true);
  assert.doesNotMatch(await result.textContent(), /约剩|已完成/);
});

test('a legacy CoBrowser starts a visible countdown from the site receipt without exposing controls', {
  skip: !playwrightModule, timeout: 30000,
}, async t => {
  const { chromium } = await import(playwrightModule);
  const browser = await chromium.launch({ headless: true,
    executablePath: process.env.FLOPS_BROWSER_TEST_CHROMIUM || chromium.executablePath() });
  t.after(() => browser.close());
  const page = await browser.newPage();
  await page.clock.install();
  const address = 'http://127.0.0.1:41819';
  const now = Date.now();
  let instance = now - 1000;
  let failHandoff = true;
  let handoffs = 0;
  await page.route(address + '/**', req => {
    const path = new URL(req.request().url()).pathname;
    if (path.endsWith('/backend-wait-instance')) return req.fulfill({ json: { startedAtMs: instance } });
    if (path.endsWith('/backend-wait')) {
      handoffs++;
      if (failHandoff) return req.fulfill({ status: 429 });
      return req.fulfill({ status: 202, json: { startedAtMs: instance, serverNowMs: now, deadlineAtMs: now + 7000 } });
    }
    return req.fulfill({ contentType: 'text/html', body: html });
  });
  await page.addInitScript(() => {
    window.flops = { waitForTask: async () => ({
      success: true, waitId: 'xw_' + 'd'.repeat(32),
      endpoint: location.origin + '/api/external-waits', claimCode: 'synthetic-receipt',
    }) };
    localStorage.setItem('flops-browser-test-mode', 'backend');
  });
  await page.goto(address + route);
  const start = page.locator('#wait-start');
  const finish = page.locator('#wait-finish');
  const result = page.locator('#wait-result');
  assert.equal(await start.isEnabled(), true);
  assert.equal(await finish.isDisabled(), true);
  await start.click();
  await result.getByText(/演示服务繁忙/).waitFor();
  assert.equal(await start.isEnabled(), true);
  failHandoff = false;
  await start.evaluate(button => { button.click(); button.click(); });
  await result.getByText(/站点预计剩余 7 秒/).waitFor();
  assert.equal(handoffs, 2);
  assert.equal(await start.isDisabled(), true);
  assert.equal(await finish.isDisabled(), true);
  assert.equal(await start.evaluate(button => getComputedStyle(button).opacity), '0.55');
  await page.clock.runFor(1000);
  await result.getByText(/站点预计剩余 6 秒/).waitFor();
  instance = now + 1000;
  await page.clock.runFor(2000);
  await result.getByText(/暂时无法确认任务状态/).waitFor();
  assert.equal(await finish.isDisabled(), true);
  assert.doesNotMatch(await result.textContent(), /已完成|synthetic-receipt|xw_/);
});
