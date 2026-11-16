import assert from 'node:assert/strict';
import test from 'node:test';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';
const root = process.env.FLOPS_WEB_TEST_ROOT || fileURLToPath(new URL('../', import.meta.url));
const dependencies = process.env.FLOPS_WEB_DEPS_ROOT || root;
const require = createRequire(`${dependencies}/package.json`);
const { JSDOM } = require('jsdom');
const { buildSync } = require('esbuild');
const bundle = buildSync({ stdin: { contents: `
import React,{act,StrictMode} from 'react';import {createRoot} from 'react-dom/client';
import Codex from '${root}/src/components/CodexConnection.jsx';
import Dialog from '${root}/src/components/OAuthConnectionDialog.jsx';
import Actions from '${root}/src/components/OAuthProviderActions.jsx';
window.IS_REACT_ACT_ENVIRONMENT=true;const root=createRoot(document.getElementById('root'));
const props={returnFocusRef:{current:document.getElementById('fallback')},getAuthHeaders:()=>({'X-Flops-Device-Id':'fixture-device'}),onChanged:()=>{window.changed++},onClose:()=>root.render(null)};
window.render=(provider,strict=false,extra={})=>act(()=>{const ui=provider==='codex'?<Codex open {...props} {...extra}/>:<Dialog provider={provider} {...props} {...extra}/>;root.render(strict?<StrictMode>{ui}</StrictMode>:ui)});
window.actions=provider=>act(()=>root.render(<Actions provider={provider} {...props}/>));
window.flush=act;window.unmount=()=>act(()=>root.unmount());`, resolveDir: dependencies, loader: 'jsx' },
  bundle: true, write: false, jsx: 'automatic', format: 'iife', loader: { '.css': 'empty' },
  nodePaths: [`${dependencies}/node_modules`], define: { 'process.env.NODE_ENV': '"test"' } });
const authorization = provider => `https://auth.openai.com/${provider === 'siwc' ? 'api/accounts/authorize' : 'oauth/authorize'}?state=fixture-state-00000000&code_challenge=fixture-challenge`;
const browserPending = { flow: 'browser', state: 'pending', session_id: 'fixture-session-id-0000000000000000', authorization_url: authorization('codex') };
const deferred = () => { let resolve; const promise = new Promise(r => { resolve = r; }); return { promise, resolve }; };
const response = (body, status = 200) => ({ ok: status >= 200 && status < 300, status, json: async () => body });
const tick = () => new Promise(r => setTimeout(r, 0));
function fixture(t, provider) {
  const dom = new JSDOM('<button id="opener">Open</button><button id="fallback">Provider entry</button><div id="root"></div>', { runScripts: 'outside-only', pretendToBeVisual: true, url: 'https://fixture.invalid' });
  const w = dom.window;
  w.MessageChannel = class { constructor() { this.port1 = { onmessage: null }; this.port2 = { postMessage: () => queueMicrotask(() => this.port1.onmessage?.()) }; } };
  w.changed = 0; w.opened = []; const calls = [], order = [];
  w.open = () => { order.push('open'); const tab = { opener: w, closed: false, location: { replace: url => { tab.url = url; } }, close: () => { tab.closed = true; } }; w.opened.push(tab); return tab; };
  w.confirm = () => true;
  const routes = new Map();
  const request = (path, opts) => {
    calls.push({ path, opts }); order.push(path);
    const handler = routes.get(path.split(`/user/${provider}/`)[1]);
    return Promise.resolve(typeof handler === 'function' ? handler(opts) : response(handler || { connected: false }));
  };
  w.fetch = request; w.eval(bundle.outputFiles[0].text);
  t.after(async () => { await w.unmount(); w.close(); });
  const x = { w, calls, order, routes, provider,
    startPath: provider === 'codex' ? 'browser/start' : 'authorize-url',
    completePath: provider === 'codex' ? 'browser/complete' : 'exchange',
    pending: provider === 'codex' ? { connected: false, pending: browserPending } : { url: authorization(provider), state: 'fixture-state-00000000', redirect_uri: 'http://127.0.0.1:1455/auth/callback' },
    callback: `http://${provider === 'codex' ? 'localhost' : '127.0.0.1'}:1455/auth/callback?code=fixture-private-code&state=fixture-state-00000000`,
    success: provider === 'codex' ? { connected: true, model_count: 2, pending: { ...browserPending, state: 'completed' } } : { connected: true, models: [{ slug: 'fixture-model' }] },
    body: () => w.document.body.textContent,
    button: label => [...w.document.querySelectorAll('button')].find(b => b.textContent === label || b.getAttribute('aria-label') === label),
    count: action => calls.filter(c => c.path.endsWith(`/${action}`)).length,
    click: async label => { await w.flush(async () => { const b = x.button(label); assert(b, `button ${label}`); b.click(); await tick(); }); },
    mount: async (data = { connected: false }, strict = false) => { routes.set('status', data); await w.render(provider, strict); await w.flush(tick); },
    start: async () => { routes.set(x.startPath, x.pending); await x.click(provider === 'codex' ? '前往 Codex 授权' : '前往 ChatGPT 授权'); },
    paste: async value => { await w.flush(() => { const input = w.document.querySelector('textarea'); Object.getOwnPropertyDescriptor(w.HTMLTextAreaElement.prototype, 'value').set.call(input, value); input.dispatchEvent(new w.Event('input', { bubbles: true })); }); },
  };
  return x;
}
for (const provider of ['siwc', 'codex']) {
  test(`${provider}: two steps, one primary, synchronous popup, single start and submit, successful close keeps account`, async t => {
    const x = fixture(t, provider); x.w.document.getElementById('opener').focus(); await x.mount();
    assert.equal(x.w.document.querySelectorAll('.oauth-dialog-primary').length, 1);
    assert.equal(x.w.document.querySelector('[role=dialog]').parentElement.parentElement, x.w.document.body);
    assert.equal(x.w.document.activeElement, x.w.document.querySelector('.oauth-dialog-primary'));
    assert(!x.w.document.querySelector('[role=tab]')); assert(!x.body().includes('设备码'));
    assert(!x.button('断开连接')); assert(!x.button('刷新模型列表')); assert(!x.button('取消'));
    assert.equal(x.body().includes('第三方接入'), provider === 'codex');
    const gate = deferred(); x.routes.set(x.startPath, () => gate.promise);
    await x.w.flush(() => { const b = x.w.document.querySelector('.oauth-dialog-primary'); b.click(); b.click(); });
    assert.equal(x.count(x.startPath), 1); assert.equal(x.w.opened.length, 1);
    assert(x.order.indexOf('open') < x.order.indexOf(`/api/user/${provider}/${x.startPath}`));
    await x.w.flush(async () => { gate.resolve(response(x.pending)); await tick(); });
    assert.equal(x.w.opened[0].opener, null); assert.equal(x.w.opened[0].url, authorization(provider));
    assert.equal(x.w.document.activeElement, x.w.document.querySelector('textarea'));
    assert.equal(x.w.document.querySelector('a').getAttribute('referrerpolicy'), 'no-referrer');
    await x.paste(x.callback); const completeGate = deferred(); x.routes.set(x.completePath, () => completeGate.promise);
    await x.w.flush(() => { x.button('确认连接').click(); x.w.document.querySelector('form').dispatchEvent(new x.w.Event('submit', { bubbles: true, cancelable: true })); });
    assert.equal(x.count(x.completePath), 1); assert.equal(x.w.document.querySelector('textarea').value, '');
    assert(x.w.document.querySelector('.oauth-dialog-primary').disabled);
    const call = x.calls.find(c => c.path.endsWith(`/${x.completePath}`));
    assert.equal(call.opts.headers['X-Flops-Device-Id'], 'fixture-device');
    assert.equal(call.opts.headers['X-Flops-Codex-Action'], provider === 'codex' ? '1' : undefined);
    assert.deepEqual(JSON.parse(call.opts.body), provider === 'codex' ? { session_id: browserPending.session_id, callback_url: x.callback } : { callback_url: x.callback });
    await x.w.flush(async () => { completeGate.resolve(response(x.success)); await tick(); });
    assert(x.body().includes('连接成功')); assert.equal(x.w.changed, 1);
    assert(!x.w.document.querySelector('textarea')); assert(!x.button('重新开始'));
    await x.click('完成并关闭'); assert(!x.w.document.querySelector('[role=dialog]'));
    assert.equal(x.count('disconnect'), 0); assert.equal(x.count('cancel'), 0);
    assert.equal(x.w.document.activeElement.id, 'opener');
    assert.equal(x.w.localStorage.length, 0); assert.equal(x.w.sessionStorage.length, 0);
  });
  test(`${provider}: close cancels only pending, never disconnects; keyboard/backdrop accessible`, async t => {
    const x = fixture(t, provider); await x.mount(); await x.start(); await x.paste(x.callback);
    const close = x.button('关闭授权窗口'); close.focus();
    await x.w.flush(() => close.dispatchEvent(new x.w.KeyboardEvent('keydown', { key: 'Tab', shiftKey: true, bubbles: true, cancelable: true })));
    assert.equal(x.w.document.activeElement, x.button('确认连接'));
    await x.w.flush(() => x.w.document.activeElement.dispatchEvent(new x.w.KeyboardEvent('keydown', { key: 'Tab', bubbles: true, cancelable: true })));
    assert.equal(x.w.document.activeElement, close);
    await x.w.flush(async () => { close.dispatchEvent(new x.w.KeyboardEvent('keydown', { key: 'Escape', bubbles: true })); await tick(); });
    assert.equal(x.count(provider === 'codex' ? 'browser/cancel' : 'cancel'), 1);
    assert.equal(x.count('disconnect'), 0); assert(!x.w.document.querySelector('textarea'));
    assert.deepEqual(JSON.parse(x.calls.at(-1).opts.body), provider === 'codex' ? { session_id: browserPending.session_id } : { state: 'fixture-state-00000000' });
    await x.mount(); await x.w.flush(() => x.w.document.querySelector('.oauth-dialog-backdrop').click());
    assert(!x.w.document.querySelector('[role=dialog]'));
  });
  test(`${provider}: callback host/path/state rejection stays local, HTTP error safe and fresh start required`, async t => {
    const x = fixture(t, provider); await x.mount(); await x.start();
    for (const url of ['https://evil.invalid/?code=secret&state=fixture-state-00000000', x.callback.replace('fixture-state', 'other-state'), x.callback.replace('/auth/callback', '/wrong')]) {
      await x.paste(url); await x.click('确认连接'); assert.equal(x.count(x.completePath), 0); assert(x.w.document.querySelector('[role=alert]'));
    }
    await x.paste(x.callback); x.routes.set(x.completePath, () => response({ detail: 'secret-token-upstream-echo' }, 401));
    await x.click('确认连接'); assert.equal(x.count(x.completePath), 1);
    assert(!x.body().includes('secret-token')); assert(!x.body().includes('fixture-private-code'));
    assert(x.body().includes('已失效')); assert(!x.w.document.querySelector('textarea'));
    await x.start(); assert.equal(x.count(x.completePath), 1); assert.equal(x.count(x.startPath), 2);
  });
  test(`${provider}: directory unavailable remains a successful connection; single secondary retry`, async t => {
    const x = fixture(t, provider); await x.mount(); await x.start(); await x.paste(x.callback);
    x.routes.set(x.completePath, { ...x.success, models: [], model_count: 0, warning: 'private-detail' });
    await x.click('确认连接'); assert(x.body().includes('无需重新登录')); assert(!x.body().includes('private-detail'));
    assert.equal(x.w.document.querySelectorAll('.oauth-dialog-primary').length, 1);
    const gate = deferred(); x.routes.set('refresh-models', () => gate.promise);
    await x.w.flush(() => { x.button('刷新模型列表').click(); x.button('刷新模型列表').click(); });
    assert.equal(x.count('refresh-models'), 1);
    await x.w.flush(async () => { gate.resolve(response(x.success)); await tick(); });
    assert(x.body().includes('可以回到模型列表')); assert.equal(x.w.changed, 2);
  });
  test(`${provider}: start failure closes blank popup and never renders upstream text`, async t => {
    const x = fixture(t, provider); await x.mount();
    x.routes.set(x.startPath, () => response({ detail: 'private-token-or-callback' }, 502));
    await x.click(provider === 'codex' ? '前往 Codex 授权' : '前往 ChatGPT 授权');
    assert(x.w.opened[0].closed); assert(x.body().includes('HTTP 502')); assert(!x.body().includes('private-token'));
  });
  test(`${provider}: popup blocked still has the one issued URL, no extra start`, async t => {
    const x = fixture(t, provider); await x.mount(); x.w.open = () => null; await x.start();
    assert(x.body().includes('浏览器未打开新页面')); assert.equal(x.w.document.querySelector('a').href, authorization(provider));
    assert.equal(x.count(x.startPath), 1);
  });
  test(`${provider}: closing during URL fetch closes popup, late pending is not displayed`, async t => {
    const x = fixture(t, provider); await x.mount(); const gate = deferred(); x.routes.set(x.startPath, () => gate.promise);
    await x.w.flush(() => x.w.document.querySelector('.oauth-dialog-primary').click());
    await x.click('关闭授权窗口'); assert(x.w.opened[0].closed);
    await x.w.flush(async () => { gate.resolve(response(x.pending)); await tick(); });
    assert(!x.w.document.querySelector('[role=dialog]')); assert.equal(x.count(provider === 'codex' ? 'browser/cancel' : 'cancel'), 1);
    assert.equal(x.count('disconnect'), 0);
  });
  test(`${provider}: connected-detail management preserves device headers and confirmation`, async t => {
    const x = fixture(t, provider); await x.w.actions(provider);
    assert(!x.w.document.querySelector('[role=dialog]')); x.w.confirm = () => { throw new Error('native confirm must not be called'); };
    await x.click('断开连接'); assert.equal(x.count('disconnect'), 0);
    assert(x.w.document.querySelector('[role=alertdialog]')); await x.click('取消');
    await x.click('刷新模型列表'); assert.equal(x.count('refresh-models'), 1);
    await x.click('断开连接'); await x.click('确认断开'); assert.equal(x.count('disconnect'), 1);
    assert(x.calls.every(c => c.path.startsWith(`/api/user/${provider}/`)));
    assert(x.calls.every(c => c.opts.headers['X-Flops-Device-Id'] === 'fixture-device')); assert.equal(x.w.changed, 2);
  });
}
test('Codex: old connected account plus denied new authorization cannot be mistaken for success', async t => {
  const x = fixture(t, 'codex'); const old = { connected: true, model_count: 2, pending: { ...browserPending, state: 'denied' } };
  await x.mount(old); await x.click('重新授权'); await x.start(); await x.paste(x.callback); x.routes.set(x.completePath, old);
  await x.click('确认连接'); assert(!x.body().includes('连接成功')); assert.equal(x.w.changed, 0);
});
test('Codex: lost completion response checks only matching completed session, never resends code', async t => {
  const x = fixture(t, 'codex'); await x.mount(); await x.start(); await x.paste(x.callback);
  x.routes.set(x.completePath, () => response({}, 502)); x.routes.set('status', x.success);
  await x.click('确认连接'); assert(x.body().includes('连接成功')); assert.equal(x.count(x.completePath), 1); assert.equal(x.w.changed, 1);
});
test('Codex: pending browser resumes; device pending is read-only until an explicit start', async t => {
  const x = fixture(t, 'codex'); await x.mount(x.pending);
  assert(x.w.document.querySelector('textarea')); assert.equal(x.count(x.startPath), 0);
  await x.click('关闭授权窗口'); assert.equal(x.count('browser/cancel'), 1);
  await x.mount({ pending: { ...browserPending, flow: 'device' } });
  assert.equal(x.count('device/cancel'), 0); assert.equal(x.count('device/poll'), 0); assert(!x.body().includes('设备码'));
});
test('Codex: unsafe returned URL is not opened and pending remains cancellable', async t => {
  const x = fixture(t, 'codex'); await x.mount(); x.routes.set(x.startPath, { pending: { ...browserPending, authorization_url: 'https://evil.invalid/' } });
  await x.click('前往 Codex 授权'); assert(x.w.opened[0].closed); assert(!x.w.document.querySelector('a'));
  await x.click('关闭授权窗口'); assert.equal(x.count('browser/cancel'), 1);
});
test('Codex: StrictMode status observation ignores stale mount; start remains once', async t => {
  const x = fixture(t, 'codex'); await x.mount({ connected: false }, true); await x.start();
  assert.equal(x.count(x.startPath), 1); assert.equal(x.count('browser/cancel'), 0); assert(x.w.document.querySelector('textarea'));
});

test('Codex: resumed exchange observes status only and completes matching session', async t => {
  const x = fixture(t, 'codex'), scheduled = [], original = x.w.setTimeout;
  x.w.setTimeout = (fn, delay) => { if (delay >= 1000) { scheduled.push(fn); return 123; } return original(fn, delay); };
  await x.mount({ pending: { ...browserPending, state: 'exchanging' } });
  assert.equal(scheduled.length, 1); assert(x.button('正在确认…').disabled);
  x.routes.set('status', x.success);
  await x.w.flush(async () => { await scheduled[0](); await tick(); });
  assert(x.body().includes('连接成功')); assert.equal(x.count(x.completePath), 0);
  assert(x.calls.filter(c => c.path.endsWith('/status')).every(c => c.opts.method === 'GET' && c.opts.body === undefined));
});
test('Codex: expiry produces a safe restart, and response for a different session cannot complete this dialog', async t => {
  const x = fixture(t, 'codex'); await x.mount(); await x.start(); await x.paste(x.callback);
  x.routes.set(x.completePath, () => response({ detail: 'expired_token' }, 410));
  x.routes.set('status', { ...x.success, pending: { ...x.success.pending, session_id: 'another-session' } });
  await x.click('确认连接'); assert(x.body().includes('本次授权已过期')); assert.equal(x.w.changed, 0); assert(!x.body().includes('连接成功'));
  await x.start(); assert.equal(x.count(x.completePath), 1); assert.equal(x.count(x.startPath), 2);
});
test('Codex: late successful exchange after close never reopens UI or disconnects account', async t => {
  const x = fixture(t, 'codex'); await x.mount(); await x.start(); await x.paste(x.callback);
  const gate = deferred(); x.routes.set(x.completePath, () => gate.promise);
  await x.w.flush(() => x.button('确认连接').click()); await x.click('关闭授权窗口');
  assert.equal(x.count('browser/cancel'), 1);
  await x.w.flush(async () => { gate.resolve(response(x.success)); await tick(); });
  assert(!x.w.document.querySelector('[role=dialog]')); assert.equal(x.count('disconnect'), 0); assert.equal(x.w.changed, 0);
});

for (const provider of ['siwc', 'codex']) {
  test(`${provider}: accepts only its official authorization path`, async t => {
    const x = fixture(t, provider); await x.mount();
    const wrong = authorization(provider === 'siwc' ? 'codex' : 'siwc');
    x.routes.set(x.startPath, provider === 'siwc' ? { ...x.pending, url: wrong } : { ...x.pending, pending: { ...browserPending, authorization_url: wrong } });
    await x.click(provider === 'codex' ? '前往 Codex 授权' : '前往 ChatGPT 授权');
    assert(x.w.opened[0].closed); assert(!x.w.document.querySelector('a'));
    assert(x.body().includes('未获取到有效的授权地址'));
  });
  test(`${provider}: popup exception leaves a retryable UI without issuing a pending request`, async t => {
    const x = fixture(t, provider); await x.mount(); x.w.open = () => { throw new Error('blocked'); };
    await x.start(); assert.equal(x.count(x.startPath), 0);
    assert(!x.w.document.querySelector('.oauth-dialog-primary').disabled);
  });
  test(`${provider}: status failure retries observation without opening or duplicating authorization`, async t => {
    const x = fixture(t, provider); await x.mount(() => response({}, 503));
    assert(x.button('重试读取连接状态')); x.routes.set('status', { connected: false });
    await x.click('重试读取连接状态'); assert.equal(x.count(x.startPath), 0);
    assert.equal(x.w.opened.length, 0); assert(x.button(provider === 'codex' ? '前往 Codex 授权' : '前往 ChatGPT 授权'));
  });
  test(`${provider}: restart cancels the old pending before a single fresh start`, async t => {
    const x = fixture(t, provider); await x.mount(); await x.start();
    await x.click('重新开始'); const cancel = provider === 'codex' ? 'browser/cancel' : 'cancel';
    assert.equal(x.count(cancel), 1); assert.equal(x.count(x.startPath), 2);
    const paths=x.calls.map(c=>c.path); assert(paths.indexOf(`/api/user/${provider}/${cancel}`)<paths.lastIndexOf(`/api/user/${provider}/${x.startPath}`));
    assert.equal(x.count('disconnect'), 0);
  });
  test(`${provider}: verifying retains keyboard focus inside the dialog and escape remains available`, async t => {
    const x = fixture(t, provider); await x.mount(); await x.start(); await x.paste(x.callback);
    const gate = deferred(); x.routes.set(x.completePath, () => gate.promise);
    await x.w.flush(() => x.button('确认连接').click());
    const dialog = x.w.document.querySelector('[role=dialog]'); assert.equal(x.w.document.activeElement, dialog);
    await x.w.flush(() => dialog.dispatchEvent(new x.w.KeyboardEvent('keydown', { key:'Tab',bubbles:true,cancelable:true })));
    assert.equal(x.w.document.activeElement,x.button('关闭授权窗口'));
    await x.click('关闭授权窗口');
    await x.w.flush(async () => { gate.resolve(response(x.success)); await tick(); });
    assert.equal(x.count('disconnect'),0); assert(!x.w.document.querySelector('[role=dialog]'));
  });
}

for (const provider of ['siwc', 'codex']) {
  test(`${provider}: removed provider picker restores focus to the persistent settings entry`, async t => {
    const x = fixture(t, provider); await x.mount();
    // Real Settings unmounts the provider picker before mounting this portal.
    await x.click('关闭授权窗口');
    assert.equal(x.w.document.activeElement.id,'fallback');
  });
}


for (const provider of ['siwc', 'codex']) {
  const account = provider === 'siwc' ? { email: 'fixture@example.invalid' } : { display_name: 'f***@example.invalid', plan: 'pro' };
  test(`${provider}: initial status loading never flashes a login wizard`, async t => {
    const x = fixture(t, provider), gate = deferred(); await x.mount(() => gate.promise);
    assert(x.body().includes('正在读取连接状态')); assert(!x.body().includes('前往授权'));
    assert.equal(x.w.document.querySelectorAll('.oauth-dialog-primary').length, 0);
    assert.equal(x.count(x.startPath), 0);
    await x.w.flush(async () => { gate.resolve(response({ ...x.success, ...account })); await tick(); });
    assert.equal(x.w.document.querySelector('h2').textContent, '已连接');
    assert.equal(x.w.document.activeElement,x.button('完成并关闭'));
    assert(!x.w.document.querySelector('.oauth-dialog-steps')); assert(x.body().includes('f***@example.invalid'));
    assert(!x.body().includes('fixture@example.invalid'));
  });
  test(`${provider}: authoritative connected opens/closes read-only even with a separate pending authorization`, async t => {
    const x = fixture(t, provider);
    await x.mount({ ...x.pending, ...x.success, ...account, expires_at: 1, pending: browserPending });
    assert.equal(x.w.document.querySelector('h2').textContent, '已连接');
    assert.equal(x.w.document.querySelectorAll('.oauth-dialog-primary').length,1);
    assert(!x.w.document.querySelector('textarea')); assert(!x.w.document.querySelector('a'));
    await x.click('完成并关闭');
    assert.deepEqual(x.calls.map(c=>c.opts.method), ['GET']);
    assert.equal(x.count(x.startPath),0); assert.equal(x.count('refresh'),0); assert.equal(x.count('refresh-models'),0);
    assert.equal(x.w.changed,0);
    await x.mount({ ...x.success, ...account }); await x.click('关闭授权窗口');
    assert(x.calls.every(c=>c.path.endsWith('/status')));
  });
  test(`${provider}: connected catalog failure stays connected and retry failure preserves it`, async t => {
    const x = fixture(t, provider); await x.mount({ ...x.success, ...account, models:[], model_count:0, catalog_error:'private-error', warning:'private-error' });
    assert.equal(x.w.document.querySelector('h2').textContent,'已连接'); assert(x.body().includes('无需重新登录'));
    assert(!x.body().includes('private-error')); assert.equal(x.count('refresh-models'),0);
    x.routes.set('refresh-models',()=>response({},503)); await x.click('刷新模型列表');
    assert.equal(x.w.document.querySelector('h2').textContent,'已连接'); assert(x.button('完成并关闭'));
    assert.equal(x.count(x.startPath),0);
  });
  test(`${provider}: only explicit reauthorization opens the wizard, leaving credentials intact`, async t => {
    const x = fixture(t, provider); await x.mount(x.success);
    await x.click('重新授权'); assert(x.w.document.querySelector('.oauth-dialog-steps'));
    assert.equal(x.count(x.startPath),0); assert.equal(x.w.opened.length,0);
    await x.start(); assert.equal(x.count(x.startPath),1);
    await x.click('关闭授权窗口');
    assert.equal(x.count(provider==='siwc'?'cancel':'browser/cancel'),1); assert.equal(x.count('disconnect'),0);
  });
  test(`${provider}: needs_reauth or connected false cannot be inferred from account or catalog`, async t => {
    const x = fixture(t, provider);
    for (const data of [{...x.success,needs_reauth:true},{...x.success,connected:false}]) {
      await x.mount({...data,...account}); assert(!x.button('完成并关闭')); assert(x.button(provider==='siwc'?'前往 ChatGPT 授权':'前往 Codex 授权'));
      await x.click('关闭授权窗口');
    }
    assert.equal(x.count(x.startPath),0);
  });
  test(`${provider}: successful authorization then reopen reads server connection instead of local completion`, async t => {
    const x = fixture(t, provider); await x.mount(); await x.start(); await x.paste(x.callback);
    x.routes.set(x.completePath,x.success); await x.click('确认连接'); await x.click('完成并关闭');
    await x.mount({...x.success,...account,pending:null}); assert.equal(x.w.document.querySelector('h2').textContent,'已连接');
    assert.equal(x.count(x.startPath),1); assert.equal(x.count(x.completePath),1); assert.equal(x.count('status'),2);
  });
  test(`${provider}: close/reopen ignores a late unconnected status`, async t => {
    const x = fixture(t, provider), gate=deferred(); await x.mount(()=>gate.promise); await x.click('关闭授权窗口');
    await x.mount(x.success);
    await x.w.flush(async()=>{gate.resolve(response({connected:false}));await tick();});
    assert.equal(x.w.document.querySelector('h2').textContent,'已连接'); assert.equal(x.count(x.startPath),0);
  });
  test(`${provider}: user and API-root switches discard stale status before it can identify the wrong account`, async t => {
    const x = fixture(t,provider), gate=deferred(); x.routes.set('status',()=>gate.promise);
    await x.w.render(provider,false,{userId:'user-a',apiRoot:'/api-a'});
    x.routes.set('status',{connected:false}); await x.w.render(provider,false,{userId:'user-b',apiRoot:'/api-b'}); await x.w.flush(tick);
    await x.w.flush(async()=>{gate.resolve(response({...x.success,...account}));await tick();});
    assert(!x.body().includes('example.invalid')); assert(!x.button('完成并关闭')); assert.equal(x.count(x.startPath),0);
    assert.deepEqual(x.calls.map(c=>c.path),[`/api-a/user/${provider}/status`,`/api-b/user/${provider}/status`]);
  });
  test(`${provider}: late exchange after identity change never notifies the next user's config`,async t=>{
    const x=fixture(t,provider); await x.mount(); await x.start(); await x.paste(x.callback);
    const gate=deferred(); x.routes.set(x.completePath,()=>gate.promise);
    await x.w.flush(()=>x.button('确认连接').click());
    await x.w.render(provider,false,{userId:'user-b'}); await x.w.flush(tick);
    await x.w.flush(async()=>{gate.resolve(response({...x.success,...account}));await tick();});
    assert.equal(x.w.changed,0); assert(!x.body().includes('example.invalid')); assert(!x.button('完成并关闭'));
  });
  test(`${provider}: status retry single-flight can recover a connected account`,async t=>{
    const x=fixture(t,provider);await x.mount(()=>response({},503));
    const gate=deferred();x.routes.set('status',()=>gate.promise);
    await x.w.flush(()=>{const b=x.button('重试读取连接状态');b.click();b.click();});
    assert.equal(x.count('status'),2);
    await x.w.flush(async()=>{gate.resolve(response(x.success));await tick();});
    assert.equal(x.w.document.querySelector('h2').textContent,'已连接');assert.equal(x.count(x.startPath),0);
  });
}

for (const provider of ['siwc','codex']) {
  test(`${provider}: connected title keeps check after text and management has one primary`,async t=>{
    const x=fixture(t,provider);await x.mount(x.success);
    const title=x.w.document.querySelector('h2.oauth-dialog-title');
    assert.equal(title.firstChild.textContent,'已连接');
    assert.equal(title.lastChild,title.querySelector('svg'));
    assert(!x.w.document.querySelector('.oauth-dialog-success svg'));
    for(const label of ['刷新模型列表','重新授权','断开连接'])assert(x.button(label));
    assert.equal(x.w.document.querySelectorAll('.oauth-dialog-primary').length,1);
    assert.equal(x.w.document.querySelector('.oauth-dialog-primary').textContent,'完成并关闭');
  });
  test(`${provider}: detail disconnect requires confirmation and returns to disconnected view`,async t=>{
    const x=fixture(t,provider);await x.mount(x.success);x.w.confirm=()=>{throw new Error('native confirm forbidden')};
    await x.click('断开连接');assert.equal(x.count('disconnect'),0);assert(x.button('完成并关闭'));await x.click('取消');
    x.routes.set('disconnect',{connected:false});await x.click('断开连接');await x.click('确认断开');
    assert.equal(x.count('disconnect'),1);assert(x.body().includes('连接已断开'));assert.equal(x.w.changed,1);
    assert(!x.button('刷新模型列表'));assert(!x.button('断开连接'));assert.equal(x.count(x.startPath),0);
    await x.click('关闭授权窗口');assert.equal(x.count('cancel'),0);assert.equal(x.count('browser/cancel'),0);
  });
  test(`${provider}: refreshing locks reauthorization and disconnect, closing does not notify a stale flow`,async t=>{
    const x=fixture(t,provider);await x.mount(x.success);const gate=deferred();x.routes.set('refresh-models',()=>gate.promise);
    await x.w.flush(()=>{x.button('刷新模型列表').click();x.button('刷新模型列表').click();});
    assert.equal(x.count('refresh-models'),1);assert(x.button('重新授权').disabled);assert(x.button('断开连接').disabled);
    await x.click('关闭授权窗口');await x.w.flush(async()=>{gate.resolve(response(x.success));await tick();});
    assert.equal(x.w.changed,0);assert.equal(x.count('disconnect'),0);
  });
  test(`${provider}: failed directory refresh preserves usable connection and does not notify replacement data`,async t=>{
    const x=fixture(t,provider);await x.mount(x.success);x.routes.set('refresh-models',()=>response({detail:'fixture-secret'},503));
    await x.click('刷新模型列表');assert(x.body().includes('可以回到模型列表'));assert(x.button('完成并关闭'));
    assert(x.body().includes('当前连接与列表已保留'));assert(!x.body().includes('fixture-secret'));assert.equal(x.w.changed,0);
  });
}

for (const provider of ['siwc','codex']) {
  test(`${provider}: disconnect is in one action row, nested modal traps focus and Escape cancels only confirmation`,async t=>{
    const x=fixture(t,provider);await x.mount(x.success);
    const row=x.w.document.querySelector('.oauth-provider-secondary');
    for (const label of ['刷新模型列表','重新授权','断开连接']) assert.equal(x.button(label).parentElement,row);
    x.button('断开连接').focus();await x.click('断开连接');
    assert.equal(x.w.document.activeElement,x.button('取消'));
    assert.equal(x.w.document.querySelector('.oauth-dialog').getAttribute('aria-hidden'),'true');
    assert.equal(x.w.document.body.style.overflow,'hidden');
    await x.w.flush(()=>x.button('取消').dispatchEvent(new x.w.KeyboardEvent('keydown',{key:'Tab',shiftKey:true,bubbles:true,cancelable:true})));
    assert.equal(x.w.document.activeElement,x.button('确认断开'));
    await x.w.flush(()=>x.button('确认断开').dispatchEvent(new x.w.KeyboardEvent('keydown',{key:'Tab',bubbles:true,cancelable:true})));
    assert.equal(x.w.document.activeElement,x.button('取消'));
    await x.w.flush(()=>x.button('取消').dispatchEvent(new x.w.KeyboardEvent('keydown',{key:'Escape',bubbles:true,cancelable:true})));
    assert(!x.w.document.querySelector('[role=alertdialog]'));assert(x.w.document.querySelector('.oauth-dialog'));
    assert.equal(x.w.document.activeElement,x.button('断开连接'));
    assert.equal(x.w.document.querySelector('.oauth-dialog').getAttribute('aria-hidden'),null);
    assert.equal(x.w.document.body.style.overflow,'hidden');assert.equal(x.count('disconnect'),0);
    await x.click('断开连接');await x.w.flush(()=>x.w.document.querySelector('.confirm-dialog-overlay').click());
    assert(!x.w.document.querySelector('[role=alertdialog]'));assert(x.button('完成并关闭'));assert.equal(x.count('disconnect'),0);
    await x.click('完成并关闭');assert.equal(x.count('disconnect'),0);assert.equal(x.w.document.body.style.overflow,'');
  });
  test(`${provider}: confirming disconnect is single-flight and does not replay a failed request`,async t=>{
    const x=fixture(t,provider);await x.mount(x.success);const gate=deferred();x.routes.set('disconnect',()=>gate.promise);
    await x.click('断开连接');await x.w.flush(()=>{const b=x.button('确认断开');b.click();b.click()});
    assert.equal(x.count('disconnect'),1);assert(!x.w.document.querySelector('[role=alertdialog]'));
    await x.w.flush(async()=>{gate.resolve(response({detail:'fixture-secret'},503));await tick()});
    assert(x.button('完成并关闭'));assert(x.body().includes('未能确认断开'));assert(!x.body().includes('fixture-secret'));
    assert.equal(x.count('disconnect'),1);assert.equal(x.w.changed,0);
  });
}

for (const provider of ['siwc','codex']) {
  test(`${provider}: unmounting the parent while confirmation is open releases its scroll lock`,async t=>{
    const x=fixture(t,provider);await x.mount(x.success);await x.click('断开连接');
    assert(x.w.document.querySelector('[role=alertdialog]'));await x.w.flush(()=>x.w.unmount());
    assert.equal(x.w.document.body.style.overflow,'');assert.equal(x.count('disconnect'),0);
  });
}
