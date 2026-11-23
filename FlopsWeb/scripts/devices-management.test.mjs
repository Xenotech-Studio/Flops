import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';

const root = process.env.FLOPS_WEB_TEST_ROOT || fileURLToPath(new URL('../', import.meta.url));
const desktopRoot = path.resolve(root, '../FlopsDesktop');
const webRequire = createRequire(path.join(root, 'package.json'));
const desktopRequire = createRequire(path.join(desktopRoot, 'package.json'));

function loadDep(name) {
  try {
    return webRequire(name);
  } catch {
    return desktopRequire(name);
  }
}

const { JSDOM } = loadDep('jsdom');
const { build } = loadDep('esbuild');

const authStub = `const getAuthHeaders = () => ({ Authorization: 'Bearer fixture-token' }); export function useAuthContext() { return { getAuthHeaders }; }`;
const displayStub = `const displayVal = { timeZone: 'Asia/Shanghai' }; export function useDisplaySettings() { return displayVal; }`;

const bundle = (await build({
  stdin: {
    contents: `
      import React, { act } from 'react';
      import { createRoot } from 'react-dom/client';
      import { DevicesSettingsPanel } from './src/pages/Devices.jsx';
      window.IS_REACT_ACT_ENVIRONMENT = true;
      const root = createRoot(document.getElementById('root'));
      window.renderPanel = (props = {}) => act(() => {
        root.render(<DevicesSettingsPanel pollIntervalMs={0} {...props} />);
      });
      window.flush = act;
      window.unmount = () => act(() => root.unmount());
    `,
    resolveDir: root,
    loader: 'jsx',
  },
  bundle: true,
  write: false,
  format: 'iife',
  jsx: 'automatic',
  loader: { '.css': 'empty' },
  define: { 'process.env.NODE_ENV': '"test"' },
  plugins: [
    {
      name: 'stub-contexts',
      setup(b) {
        b.onResolve({ filter: /userSystem\/app\/index\.js$/ }, () => ({
          path: 'stub:auth',
          namespace: 'stub',
        }));
        b.onResolve({ filter: /DisplaySettingsContext\.jsx$/ }, () => ({
          path: 'stub:display',
          namespace: 'stub',
        }));
        b.onResolve({ filter: /^\.\.\/flops-chat-ui$/ }, () => ({
          path: path.join(root, 'src/flops-chat-ui/DeviceManagementView.jsx'),
        }));
        b.onLoad({ filter: /^stub:auth$/, namespace: 'stub' }, () => ({
          contents: authStub,
          loader: 'js',
        }));
        b.onLoad({ filter: /^stub:display$/, namespace: 'stub' }, () => ({
          contents: displayStub,
          loader: 'js',
        }));
      },
    },
  ],
})).outputFiles[0].text;

const tick = () => new Promise((r) => setTimeout(r, 0));

function makeInitialDevices() {
  return [
    {
      device_id: 'dev-own-1',
      device_name: 'Studio Mac',
      online: true,
      shared: false,
      core_version: '0.2.50',
      last_heartbeat_at: '2026-11-23T04:00:00Z',
      workspace_root: '/Users/alice/workspace',
      shared_with: [{ user_id: 'alice', granted_at: '2026-11-22T01:00:00Z' }],
      capabilities: ['executor.command.exec', 'executor.files.read'],
      workspace_skills: [
        { skill_slug: 'deploy-check', description: 'Check deployment', skill_md_relative: '.flops/skills/deploy-check/SKILL.md' },
      ],
    },
    {
      device_id: 'dev-own-off',
      device_name: 'Office PC',
      online: false,
      shared: false,
      core_version: '0.2.48',
      last_heartbeat_at: '2026-11-20T08:00:00Z',
      workspace_root: 'C:\\work',
      shared_with: [],
      capabilities: ['executor.command.exec'],
      workspace_skills: [],
    },
    {
      device_id: 'owner1:dev-shared-1',
      device_name: 'Lab GPU Server',
      online: true,
      shared: true,
      owner_user_id: 'owner1',
      key_custody_notice: '自定义托管提示：运行输出对 owner1 可见。',
      core_version: '0.2.50',
      last_heartbeat_at: '2026-11-23T04:05:00Z',
      workspace_root: '/srv/lab',
      capabilities: ['executor.command.exec'],
      workspace_skills: [],
    },
  ];
}

function setup(t, initialDevices = makeInitialDevices()) {
  const dom = new JSDOM('<div id="root"></div>', {
    url: 'https://fixture.invalid/settings/devices',
    pretendToBeVisual: true,
    runScripts: 'outside-only',
  });
  const w = dom.window;
  w.MessageChannel = class {
    constructor() {
      this.port1 = { onmessage: null };
      this.port2 = { postMessage: () => queueMicrotask(() => this.port1.onmessage?.()) };
    }
  };

  let devices = structuredClone(initialDevices);
  const calls = [];

  w.fetch = async (url, init = {}) => {
    const method = (init.method || 'GET').toUpperCase();
    const body = init.body ? JSON.parse(init.body) : undefined;
    calls.push({ method, url, body, headers: init.headers });

    if (method === 'GET' && url === '/api/local_executor/devices') {
      return { ok: true, status: 200, json: async () => ({ devices: structuredClone(devices) }) };
    }

    const renameMatch = url.match(/^\/api\/local_executor\/devices\/([^/]+)$/);
    if (method === 'PATCH' && renameMatch) {
      const did = decodeURIComponent(renameMatch[1]);
      const target = devices.find((d) => d.device_id === did);
      if (!target) return { ok: false, status: 404, json: async () => ({ detail: 'device not found' }) };
      if (!target.online) return { ok: false, status: 409, json: async () => ({ detail: 'device offline; cannot rename' }) };
      target.device_name = body.device_name;
      return { ok: true, status: 200, json: async () => ({ ok: true, device_id: did, device_name: target.device_name }) };
    }

    const grantMatch = url.match(/^\/api\/local_executor\/devices\/([^/]+)\/shares$/);
    if (method === 'POST' && grantMatch) {
      const did = decodeURIComponent(grantMatch[1]);
      const target = devices.find((d) => d.device_id === did);
      if (!target) return { ok: false, status: 404, json: async () => ({ detail: 'device not found' }) };
      if (target.shared) return { ok: false, status: 403, json: async () => ({ detail: 'shared devices cannot be re-shared' }) };
      if (body.user_id === 'ghost') {
        return { ok: false, status: 404, json: async () => ({ detail: 'user not found' }) };
      }
      const rec = { user_id: body.user_id, granted_at: '2026-11-23T05:00:00Z' };
      if (!target.shared_with.some((g) => g.user_id === rec.user_id)) {
        target.shared_with.push(rec);
      }
      return { ok: true, status: 200, json: async () => ({ ok: true, device_id: did, grantee: rec }) };
    }

    const revokeMatch = url.match(/^\/api\/local_executor\/devices\/([^/]+)\/shares\/(.+)$/);
    if (method === 'DELETE' && revokeMatch) {
      const did = decodeURIComponent(revokeMatch[1]);
      const uid = decodeURIComponent(revokeMatch[2]);
      const target = devices.find((d) => d.device_id === did);
      if (!target) return { ok: false, status: 404, json: async () => ({ detail: 'device not found' }) };
      target.shared_with = target.shared_with.filter((g) => g.user_id !== uid);
      return { ok: true, status: 200, json: async () => ({ ok: true, device_id: did, revoked: true }) };
    }

    return { ok: false, status: 404, json: async () => ({ detail: `Unhandled ${method} ${url}` }) };
  };

  w.eval(bundle);
  t.after(async () => {
    await w.unmount();
    w.close();
  });

  const setInput = async (el, value) => {
    await w.flush(async () => {
      Object.getOwnPropertyDescriptor(w.HTMLInputElement.prototype, 'value').set.call(el, value);
      el.dispatchEvent(new w.Event('input', { bubbles: true }));
      el.dispatchEvent(new w.Event('change', { bubbles: true }));
      await tick();
    });
  };

  const findCard = (name) =>
    [...w.document.querySelectorAll('.device-card')].find((el) => el.textContent.includes(name));

  return {
    w,
    calls,
    setDevices(next) {
      devices = structuredClone(next);
    },
    getDevices() {
      return devices;
    },
    async mount() {
      await w.renderPanel();
      await w.flush(tick);
    },
    findCard,
    setInput,
    dialog: () => w.document.querySelector('[role="dialog"]'),
    backdrop: () => w.document.querySelector('.device-share-modal-backdrop'),
  };
}

test('Web Settings and AccountMenu rename entry to 设备管理', () => {
  const settingsSrc = fs.readFileSync(path.join(root, 'src/pages/Settings.jsx'), 'utf8');
  const menuSrc = fs.readFileSync(path.join(root, 'src/components/AccountMenu.jsx'), 'utf8');
  assert.match(settingsSrc, /id:\s*'devices',\s*label:\s*'设备管理'/);
  assert.doesNotMatch(settingsSrc, /label:\s*'可用设备'|label:\s*'执行端管理'/);
  assert.match(menuSrc, /设备管理/);
  assert.doesNotMatch(menuSrc, />可用设备</);
});

test('Web device card preserves original layout, inline rename & details; ONLY clicking share row opens share modal', async (t) => {
  const x = setup(t);
  let outerSettingsClosed = 0;
  const outerEscListener = (e) => {
    if (e.key === 'Escape') outerSettingsClosed += 1;
  };
  x.w.document.addEventListener('keydown', outerEscListener);
  t.after(() => x.w.document?.removeEventListener('keydown', outerEscListener));

  await x.mount();

  const cards = x.w.document.querySelectorAll('.device-card');
  assert.equal(cards.length, 3);

  const macCard = x.findCard('Studio Mac');
  assert.equal(macCard.tagName, 'DIV');
  assert.equal(macCard.querySelectorAll('details.device-fold').length, 2);

  // Clicking card body or metadata does NOT open any modal
  await x.w.flush(async () => {
    macCard.click();
    macCard.querySelector('.device-card-meta-grid').click();
    await tick();
  });
  assert.equal(x.dialog(), null);

  // Inline rename on card: empty rejected, valid rename PATCHes and updates card without modal
  const editBtn = macCard.querySelector('.device-card-name-edit-btn');
  assert.ok(editBtn);
  await x.w.flush(async () => {
    editBtn.click();
    await tick();
  });
  const inlineInput = macCard.querySelector('input.device-card-name-input');
  assert.ok(inlineInput);
  await x.setInput(inlineInput, '   ');
  await x.w.flush(async () => {
    inlineInput.dispatchEvent(new x.w.KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }));
    await tick();
  });
  assert.match(macCard.querySelector('[role="alert"]').textContent, /设备名不能为空/);
  assert.equal(x.calls.filter((c) => c.method === 'PATCH').length, 0);

  await x.setInput(inlineInput, 'Studio Mac Pro');
  await x.w.flush(async () => {
    inlineInput.dispatchEvent(new x.w.KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }));
    await tick();
  });
  assert.equal(x.calls.filter((c) => c.method === 'PATCH').length, 1);
  assert.equal(x.calls.find((c) => c.method === 'PATCH').body.device_name, 'Studio Mac Pro');
  assert.equal(macCard.querySelector('.device-card-name').textContent, 'Studio Mac Pro');
  assert.equal(x.dialog(), null);

  // Clicking the 「共享给其他账号」 row opens dedicated share modal
  const shareTrigger = macCard.querySelector('button.device-fold-trigger');
  assert.ok(shareTrigger);
  assert.equal(shareTrigger.getAttribute('aria-haspopup'), 'dialog');
  assert.equal(shareTrigger.querySelector('.device-fold-summary-count').textContent, '1');

  await x.w.flush(async () => {
    shareTrigger.click();
    await tick();
  });
  const dlg = x.dialog();
  assert.ok(dlg);
  assert.equal(dlg.getAttribute('aria-modal'), 'true');
  assert.equal(x.w.document.activeElement, dlg);
  // Dedicated to sharing only: title "<name>’s Sharing", no yellow notice block, non-clickable circle-i tooltip
  assert.equal(dlg.querySelector('.device-share-modal-title').textContent, 'Studio Mac Pro’s Sharing');
  assert.equal(dlg.querySelector('.device-share-notice'), null);
  assert.equal(dlg.querySelector('input[aria-label="设备名"]'), null);
  assert.ok(dlg.querySelector('input[aria-label="被授权账号 ID"]'));

  const infoTrigger = dlg.querySelector('.device-share-info-trigger');
  assert.ok(infoTrigger);
  assert.equal(infoTrigger.tagName, 'SPAN');
  assert.equal(infoTrigger.getAttribute('role'), null);
  assert.equal(infoTrigger.tabIndex, 0);

  // Hover opens tooltip with exact full explanation; clicking info icon does nothing
  await x.w.flush(async () => {
    infoTrigger.dispatchEvent(new x.w.MouseEvent('mouseover', { bubbles: true }));
    infoTrigger.dispatchEvent(new x.w.MouseEvent('mouseenter', { bubbles: false }));
    infoTrigger.click();
    await tick();
  });
  const hoverTooltip = x.w.document.querySelector('[role="tooltip"].device-share-info-tooltip-panel');
  assert.ok(hoverTooltip);
  assert.equal(
    hoverTooltip.textContent,
    '被授权的账号可以像操作自己的设备一样操作这台机器（浏览器能力暂不共享），不能再转授；你可以随时撤回。 共享执行端上运行的命令、文件和输出对机器主人可见；加密对话在这台机器上跑后台任务时，该对话的解密密钥会临时保存在这台机器上（仅该对话，不含账号主密钥），机器主人有能力获取它，也能修改自己设备上已派发任务的输出和完成状态。',
  );
  assert.ok(x.dialog(), 'clicking non-button info icon must not close modal');

  // Keyboard focus opens tooltip via aria-describedby; first Escape closes tooltip without closing modal or outer Settings
  await x.w.flush(async () => {
    infoTrigger.dispatchEvent(new x.w.MouseEvent('mouseout', { bubbles: true }));
    infoTrigger.dispatchEvent(new x.w.MouseEvent('mouseleave', { bubbles: false }));
    infoTrigger.focus();
    await tick();
  });
  const tipId = infoTrigger.getAttribute('aria-describedby');
  assert.ok(tipId);
  assert.ok(x.w.document.getElementById(tipId));
  await x.w.flush(async () => {
    x.w.document.dispatchEvent(new x.w.KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }));
    await tick();
  });
  assert.ok(x.dialog(), 'first Escape on focused info icon dismisses tooltip, keeping modal open');
  assert.equal(x.w.document.querySelector('[role="tooltip"].device-share-info-tooltip-panel'), null);
  assert.equal(outerSettingsClosed, 0);

  // Tab focus trap wraps inside modal (including tabIndex=0 info trigger)
  const focusables = [...dlg.querySelectorAll('button:not(:disabled), input:not(:disabled), [tabindex]:not([tabindex="-1"])')];
  assert.ok(focusables.length >= 4);
  focusables.at(-1).focus();
  await x.w.flush(async () => {
    x.w.document.dispatchEvent(new x.w.KeyboardEvent('keydown', { key: 'Tab', bubbles: true, cancelable: true }));
    await tick();
  });
  assert.equal(x.w.document.activeElement, focusables[0]);

  await x.w.flush(async () => {
    x.w.document.dispatchEvent(
      new x.w.KeyboardEvent('keydown', { key: 'Tab', shiftKey: true, bubbles: true, cancelable: true }),
    );
    await tick();
  });
  assert.equal(x.w.document.activeElement, focusables.at(-1));

  // Escape closes ONLY share modal without closing outer SettingsModalOverlay, and restores focus to trigger
  await x.w.flush(async () => {
    x.w.document.dispatchEvent(new x.w.KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }));
    await tick();
  });
  assert.equal(x.dialog(), null);
  assert.equal(outerSettingsClosed, 0);
  assert.equal(x.w.document.activeElement, shareTrigger);

  // Drag-safe backdrop dismiss + × button + 关闭 button
  await x.w.flush(async () => {
    shareTrigger.click();
    await tick();
  });
  await x.w.flush(async () => {
    x.dialog().dispatchEvent(new x.w.MouseEvent('mousedown', { bubbles: true }));
    x.backdrop().dispatchEvent(new x.w.MouseEvent('click', { bubbles: true }));
    await tick();
  });
  assert.ok(x.dialog(), 'drag from inside modal onto backdrop must not dismiss');

  await x.w.flush(async () => {
    x.backdrop().dispatchEvent(new x.w.MouseEvent('mousedown', { bubbles: true }));
    x.backdrop().dispatchEvent(new x.w.MouseEvent('click', { bubbles: true }));
    await tick();
  });
  assert.equal(x.dialog(), null);

  await x.w.flush(async () => {
    shareTrigger.click();
    await tick();
  });
  await x.w.flush(async () => {
    x.dialog().querySelector('button[aria-label="关闭弹窗"]').click();
    await tick();
  });
  assert.equal(x.dialog(), null);

  await x.w.flush(async () => {
    shareTrigger.click();
    await tick();
  });
  const closeFooterBtn = [...x.dialog().querySelectorAll('button')].find((b) => b.textContent.trim() === '关闭');
  await x.w.flush(async () => {
    closeFooterBtn.click();
    await tick();
  });
  assert.equal(x.dialog(), null);
});

test('Web share modal grant/revoke updates modal list & card share count immediately and handles errors', async (t) => {
  const x = setup(t);
  await x.mount();

  const macCard = x.findCard('Studio Mac');
  const shareTrigger = macCard.querySelector('button.device-fold-trigger');
  assert.equal(shareTrigger.querySelector('.device-fold-summary-count').textContent, '1');

  await x.w.flush(async () => {
    shareTrigger.click();
    await tick();
  });

  // Grant share via Enter
  const shareInput = x.dialog().querySelector('input[aria-label="被授权账号 ID"]');
  await x.setInput(shareInput, 'bob');
  await x.w.flush(async () => {
    shareInput.dispatchEvent(new x.w.KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }));
    await tick();
  });
  assert.match(x.dialog().textContent, /已授权给 bob/);
  assert.match(x.dialog().querySelector('.device-share-list').textContent, /bob/);
  assert.equal(shareTrigger.querySelector('.device-fold-summary-count').textContent, '2');

  // Unknown account error
  await x.setInput(shareInput, 'ghost');
  const grantBtn = [...x.dialog().querySelectorAll('button')].find((b) => b.textContent.trim() === '授权');
  await x.w.flush(async () => {
    grantBtn.click();
    await tick();
  });
  assert.match(x.dialog().querySelector('[role="alert"]').textContent, /找不到该账号/);

  // Revoke alice -> updates modal list and card count back to 1
  const aliceRow = [...x.dialog().querySelectorAll('.device-share-row')].find((row) =>
    row.textContent.includes('alice'),
  );
  assert.ok(aliceRow);
  await x.w.flush(async () => {
    aliceRow.querySelector('button').click();
    await tick();
  });
  assert.match(x.dialog().textContent, /已撤回 alice 的授权/);
  assert.doesNotMatch(x.dialog().querySelector('.device-share-list').textContent, /alice/);
  assert.equal(shareTrigger.querySelector('.device-fold-summary-count').textContent, '1');
});

test('Web preserves offline sharing, online-to-offline inline rename cancel, and shared non-resharable card', async (t) => {
  const x = setup(t);
  await x.mount();

  // Offline owned device: no inline rename button, but clicking share row opens share modal
  const offlineCard = x.findCard('Office PC');
  assert.ok(offlineCard.classList.contains('is-offline'));
  assert.equal(offlineCard.querySelector('.device-card-name-edit-btn'), null);
  const offlineShareTrigger = offlineCard.querySelector('button.device-fold-trigger');
  assert.ok(offlineShareTrigger);
  await x.w.flush(async () => {
    offlineShareTrigger.click();
    await tick();
  });
  assert.ok(x.dialog());
  assert.match(x.dialog().textContent, /offline/);
  assert.ok(x.dialog().querySelector('input[aria-label="被授权账号 ID"]'));
  await x.w.flush(async () => {
    x.dialog().querySelector('button[aria-label="关闭弹窗"]').click();
    await tick();
  });

  // Shared device: notice & owner on card, NO rename button, NO share row (cannot re-share)
  const sharedCard = x.findCard('Lab GPU Server');
  assert.match(sharedCard.textContent, /shared/);
  assert.match(sharedCard.querySelector('[role="note"]').textContent, /自定义托管提示/);
  assert.equal(sharedCard.querySelector('.device-card-name-edit-btn'), null);
  assert.equal(sharedCard.querySelector('button.device-fold-trigger'), null);
  assert.equal(sharedCard.querySelectorAll('details.device-fold').length, 2);

  // Online owned device transitions to offline during inline rename -> cancels edit cleanly
  const macCard = x.findCard('Studio Mac');
  await x.w.flush(async () => {
    macCard.querySelector('.device-card-name-edit-btn').click();
    await tick();
  });
  assert.ok(macCard.querySelector('input.device-card-name-input'));
  x.setDevices(x.getDevices().map((d) => (d.device_id === 'dev-own-1' ? { ...d, online: false } : d)));
  const refreshBtn = [...x.w.document.querySelectorAll('.devices-toolbar button')].find(
    (b) => b.textContent.trim() === '刷新',
  );
  await x.w.flush(async () => {
    refreshBtn.click();
    await tick();
  });
  const refreshedMacCard = x.findCard('Studio Mac');
  assert.ok(refreshedMacCard);
  assert.equal(refreshedMacCard.querySelector('input.device-card-name-input'), null);
  assert.ok(refreshedMacCard.classList.contains('is-offline'));
});

test('Web guards IME composing Enter, keyCode 229, and post-compositionend timing on both share & rename inputs', async (t) => {
  const x = setup(t);
  await x.mount();

  const fireKey = async (el, opts = {}) => {
    await x.w.flush(async () => {
      const ev = new x.w.KeyboardEvent('keydown', {
        key: 'Enter',
        bubbles: true,
        cancelable: true,
        isComposing: Boolean(opts.isComposing),
      });
      if (opts.keyCode != null) {
        Object.defineProperty(ev, 'keyCode', { value: opts.keyCode });
      }
      el.dispatchEvent(ev);
      await tick();
    });
  };

  // 1) Inline rename input
  const macCard = x.findCard('Studio Mac');
  await x.w.flush(async () => {
    macCard.querySelector('.device-card-name-edit-btn').click();
    await tick();
  });
  const renameInput = macCard.querySelector('input.device-card-name-input');
  await x.setInput(renameInput, '中文主机名');

  await fireKey(renameInput, { isComposing: true });
  await fireKey(renameInput, { keyCode: 229 });
  await x.w.flush(async () => {
    renameInput.dispatchEvent(new x.w.CompositionEvent('compositionstart', { bubbles: true }));
    await tick();
  });
  await fireKey(renameInput, { isComposing: false });
  await x.w.flush(async () => {
    renameInput.dispatchEvent(new x.w.CompositionEvent('compositionend', { bubbles: true, data: '中文主机名' }));
    await tick();
  });
  // Immediate Enter after compositionend (Safari/WebKit timing) -> swallowed
  await fireKey(renameInput, { isComposing: false });
  assert.equal(x.calls.filter((c) => c.method === 'PATCH').length, 0);
  assert.ok(macCard.querySelector('input.device-card-name-input'));

  // Following normal Enter submits rename
  await fireKey(renameInput, { isComposing: false });
  assert.equal(x.calls.filter((c) => c.method === 'PATCH').length, 1);
  assert.equal(x.calls.find((c) => c.method === 'PATCH').body.device_name, '中文主机名');

  // 2) Share modal account ID input
  await x.w.flush(async () => {
    macCard.querySelector('button.device-fold-trigger').click();
    await tick();
  });
  const shareInput = x.dialog().querySelector('input[aria-label="被授权账号 ID"]');
  const postCalls = () => x.calls.filter((c) => c.method === 'POST');

  await x.setInput(shareInput, 'zhangsan');
  await fireKey(shareInput, { isComposing: true });
  await fireKey(shareInput, { keyCode: 229 });
  await x.w.flush(async () => {
    shareInput.dispatchEvent(new x.w.CompositionEvent('compositionstart', { bubbles: true }));
    await tick();
  });
  await fireKey(shareInput, { isComposing: false });
  await x.w.flush(async () => {
    shareInput.dispatchEvent(new x.w.CompositionEvent('compositionend', { bubbles: true, data: 'zhangsan' }));
    await tick();
  });
  await fireKey(shareInput, { isComposing: false });
  assert.equal(postCalls().length, 0);

  // Subsequent normal Enter submits grant
  await fireKey(shareInput, { isComposing: false });
  assert.equal(postCalls().length, 1);
  assert.equal(postCalls()[0].body.user_id, 'zhangsan');

  // Non-Enter composition end (>50ms elapsed) does NOT block subsequent Enter
  await x.setInput(shareInput, 'lisi');
  await x.w.flush(async () => {
    shareInput.dispatchEvent(new x.w.CompositionEvent('compositionstart', { bubbles: true }));
    shareInput.dispatchEvent(new x.w.CompositionEvent('compositionend', { bubbles: true, data: 'lisi' }));
    await new Promise((r) => setTimeout(r, 65));
  });
  await fireKey(shareInput, { isComposing: false });
  assert.equal(postCalls().length, 2);
  assert.equal(postCalls()[1].body.user_id, 'lisi');

  // Click button still grants normally
  await x.setInput(shareInput, 'wangwu');
  const grantBtn = [...x.dialog().querySelectorAll('button')].find((b) => b.textContent.trim() === '授权');
  await x.w.flush(async () => {
    grantBtn.click();
    await tick();
  });
  assert.equal(postCalls().length, 3);
  assert.equal(postCalls()[2].body.user_id, 'wangwu');
});
