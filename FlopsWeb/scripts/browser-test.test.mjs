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
function fixture({ confirm = true, prompt = '测试文本', search = '' } = {}) {
  const nodes = new Map();
  const calls = [];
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
        handlers.get(name)?.(event);
        return event;
      },
      focus() { document.activeElement = this; },
      prepend(child) { child.parent = this; this.children.unshift(child); },
      get lastElementChild() { return this.children.at(-1); },
      remove() { this.parent.children.splice(this.parent.children.indexOf(this), 1); },
      replaceChildren() { this.children = []; },
    };
  }
  for (const [, id] of html.matchAll(/\bid="([^"]+)"/g)) {
    assert.ok(!nodes.has(id), `Duplicate id: ${id}`);
    nodes.set(id, element());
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
    location: { search, reload: () => calls.push('reload') },
  };
  vm.runInNewContext(script, { document, window, URLSearchParams });
  return { get, calls, document, click: id => get(id).fire('click') };
}

test('standalone Chinese HTML has no external dependencies or business entry points', () => {
  assert.match(html, /<html lang="zh-CN">/);
  assert.match(html, /隐藏路径不是鉴权机制/);
  assert.match(html, /name="robots" content="noindex, nofollow"/);
  assert.match(html, /connect-src 'none'; form-action 'none'/);
  assert.match(html, /id="html-modal"[^>]* hidden/);
  assert.match(html, /role="dialog" aria-modal="true"/);
  assert.match(html, /color-scheme:\s*light dark\s*;/);
  assert.match(html, /@media\s*\(prefers-color-scheme:\s*dark\)/);
  assert.doesNotMatch(html, /<(?:script|img|iframe)\b[^>]*\bsrc=|<link[^>]*stylesheet/i);
  assert.doesNotMatch(script, /\b(?:fetch|XMLHttpRequest|WebSocket|navigator|localStorage|sessionStorage)\b|document\.cookie|innerHTML/);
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
  assert.doesNotMatch(script, /window\.flops|setTimeout|setInterval|window\.open|location\.(?:href|assign|replace)/);
  const f = fixture();
  assert.deepEqual(f.calls, []);
  assert.equal(f.get('event-log').children.length, 0);
  assert.equal(f.click('wechat-link').defaultPrevented, false);
  assert.deepEqual(f.calls, [], 'No website JS confirm/alert/prompt replaces the browser confirmation');
  assert.match(f.get('wechat-result').textContent, /^已点击打开微信（weixin:\/\/）；仅记录请求，无法判断确认结果或微信是否实际打开。\n时间：/);
  assert.equal(f.get('event-log').children.length, 1);
  assert.match(f.get('event-log').children[0].textContent, /Z · 外部协议请求：已点击/);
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
    page.on('dialog', async dialog => { nativeDialogs.push(dialog.type()); await dialog.dismiss(); });
    page.on('pageerror', error => errors.push(error.message));
    const response = await page.goto(url);
    if (origin) { assert.equal(response.status(), 200); assert.equal(await response.text(), html); }
    assert.equal(await page.locator('#html-modal').isVisible(), false);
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
