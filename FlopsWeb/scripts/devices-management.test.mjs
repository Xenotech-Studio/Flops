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
      setup(build) {
        build.onResolve({ filter: /userSystem\/app\/index\.js$/ }, () => ({
          path: 'stub:auth',
          namespace: 'stub',
        }));
        build.onResolve({ filter: /DisplaySettingsContext\.jsx$/ }, () => ({
          path: 'stub:display',
          namespace: 'stub',
        }));
        build.onLoad({ filter: /^stub:auth$/, namespace: 'stub' }, () => ({
          contents: authStub,
          loader: 'js',
        }));
        build.onLoad({ filter: /^stub:display$/, namespace: 'stub' }, () => ({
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
  const nextErrors = new Map();

  w.fetch = async (url, init = {}) => {
    const method = (init.method || 'GET').toUpperCase();
    const body = init.body ? JSON.parse(init.body) : undefined;
    calls.push({ method, url, body, headers: init.headers });

    const errKey = `${method} ${url}`;
    if (nextErrors.has(errKey)) {
      const e = nextErrors.get(errKey);
      nextErrors.delete(errKey);
      return {
        ok: false,
        status: e.status || 400,
        json: async () => ({ detail: e.detail }),
        text: async () => e.detail,
      };
    }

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
    [...w.document.querySelectorAll('button.device-card')].find((btn) => btn.textContent.includes(name));

  return {
    w,
    calls,
    nextErrors,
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
    backdrop: () => w.document.querySelector('.device-config-modal-backdrop'),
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

test('Web device cards have no inline controls; click opens modal; close via Esc/backdrop/buttons & keyboard trap', async (t) => {
  const x = setup(t);
  let outerSettingsClosed = 0;
  const outerEscListener = (e) => {
    if (e.key === 'Escape') outerSettingsClosed += 1;
  };
  x.w.document.addEventListener('keydown', outerEscListener);
  t.after(() => x.w.document?.removeEventListener('keydown', outerEscListener));

  await x.mount();

  const cards = x.w.document.querySelectorAll('button.device-card');
  assert.equal(cards.length, 3);
  assert.equal(x.w.document.querySelectorAll('.devices-list details, .devices-list input').length, 0);

  const macCard = x.findCard('Studio Mac');
  assert.ok(macCard);
  assert.equal(macCard.getAttribute('aria-haspopup'), 'dialog');

  // Open modal by clicking card
  await x.w.flush(async () => {
    macCard.click();
    await tick();
  });
  const dlg = x.dialog();
  assert.ok(dlg);
  assert.equal(dlg.getAttribute('aria-modal'), 'true');
  assert.equal(x.w.document.activeElement, dlg);

  // Tab focus trap wraps from last focusable -> first and Shift+Tab from first -> last
  const focusables = [...dlg.querySelectorAll('button:not(:disabled), input:not(:disabled)')];
  assert.ok(focusables.length >= 3);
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

  // Escape closes device modal WITHOUT closing outer SettingsModalOverlay, and restores focus to card
  await x.w.flush(async () => {
    x.w.document.dispatchEvent(new x.w.KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }));
    await tick();
  });
  assert.equal(x.dialog(), null);
  assert.equal(outerSettingsClosed, 0);
  assert.equal(x.w.document.activeElement, macCard);

  // Re-open and test drag-safe backdrop dismiss
  await x.w.flush(async () => {
    macCard.click();
    await tick();
  });
  const dlg2 = x.dialog();
  const backdrop = x.backdrop();
  assert.ok(dlg2 && backdrop);

  // Dragging from inside dialog to backdrop must NOT close modal
  await x.w.flush(async () => {
    dlg2.dispatchEvent(new x.w.MouseEvent('mousedown', { bubbles: true }));
    backdrop.dispatchEvent(new x.w.MouseEvent('click', { bubbles: true }));
    await tick();
  });
  assert.ok(x.dialog(), 'drag from inside modal onto backdrop must not dismiss');

  // Direct backdrop mousedown + click closes modal
  await x.w.flush(async () => {
    backdrop.dispatchEvent(new x.w.MouseEvent('mousedown', { bubbles: true }));
    backdrop.dispatchEvent(new x.w.MouseEvent('click', { bubbles: true }));
    await tick();
  });
  assert.equal(x.dialog(), null);

  // Close via header × button
  await x.w.flush(async () => {
    macCard.click();
    await tick();
  });
  const closeIconBtn = x.dialog().querySelector('button[aria-label="关闭弹窗"]');
  assert.ok(closeIconBtn);
  await x.w.flush(async () => {
    closeIconBtn.click();
    await tick();
  });
  assert.equal(x.dialog(), null);

  // Close via footer 关闭 button
  await x.w.flush(async () => {
    macCard.click();
    await tick();
  });
  const closeFooterBtn = [...x.dialog().querySelectorAll('button')].find((b) => b.textContent.trim() === '关闭');
  assert.ok(closeFooterBtn);
  await x.w.flush(async () => {
    closeFooterBtn.click();
    await tick();
  });
  assert.equal(x.dialog(), null);
});

test('Web modal supports rename, sharing grant/revoke updates card & modal immediately, and reports errors', async (t) => {
  const x = setup(t);
  await x.mount();

  const macCard = x.findCard('Studio Mac');
  assert.match(macCard.textContent, /已共享 1/);

  await x.w.flush(async () => {
    macCard.click();
    await tick();
  });

  // Rename validation: whitespace-only rejected locally
  const nameInput = x.dialog().querySelector('input[aria-label="设备名"]');
  assert.ok(nameInput);
  await x.setInput(nameInput, '   ');
  const renameForm = nameInput.closest('form');
  await x.w.flush(async () => {
    renameForm.dispatchEvent(new x.w.Event('submit', { bubbles: true, cancelable: true }));
    await tick();
  });
  assert.match(x.dialog().querySelector('[role="alert"]').textContent, /设备名不能为空/);
  assert.equal(x.calls.filter((c) => c.method === 'PATCH').length, 0);

  // Rename succeeds and updates both modal title and card name
  await x.setInput(nameInput, 'Studio Mac Pro');
  await x.w.flush(async () => {
    renameForm.dispatchEvent(new x.w.Event('submit', { bubbles: true, cancelable: true }));
    await tick();
  });
  assert.equal(x.calls.filter((c) => c.method === 'PATCH').length, 1);
  assert.equal(x.calls.find((c) => c.method === 'PATCH').body.device_name, 'Studio Mac Pro');
  assert.match(x.dialog().textContent, /设备名已更新/);
  assert.ok(x.findCard('Studio Mac Pro'));

  // Grant share via Enter key
  const shareInput = x.dialog().querySelector('input[aria-label="被授权账号 ID"]');
  assert.ok(shareInput);
  await x.setInput(shareInput, 'bob');
  await x.w.flush(async () => {
    shareInput.dispatchEvent(new x.w.KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }));
    await tick();
  });
  assert.match(x.dialog().textContent, /已授权给 bob/);
  assert.match(x.dialog().querySelector('.device-share-list').textContent, /bob/);
  assert.match(x.findCard('Studio Mac Pro').textContent, /已共享 2/);

  // Grant unknown user -> error alert
  await x.setInput(shareInput, 'ghost');
  const grantBtn = [...x.dialog().querySelectorAll('button')].find((b) => b.textContent.trim() === '授权');
  await x.w.flush(async () => {
    grantBtn.click();
    await tick();
  });
  assert.match(x.dialog().querySelector('[role="alert"]').textContent, /找不到该账号/);

  // Revoke alice -> removed from modal and card count drops to 1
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
  assert.match(x.findCard('Studio Mac Pro').textContent, /已共享 1/);
});

test('Web modal handles offline state, online-to-offline live transition, and shared non-resharable devices', async (t) => {
  const x = setup(t);
  await x.mount();

  // Offline owned device: cannot rename, can still manage shares
  const offlineCard = x.findCard('Office PC');
  assert.ok(offlineCard.classList.contains('is-offline'));
  await x.w.flush(async () => {
    offlineCard.click();
    await tick();
  });
  assert.equal(x.dialog().querySelector('input[aria-label="设备名"]'), null);
  assert.match(x.dialog().textContent, /设备当前离线，暂不支持改名/);
  assert.ok(x.dialog().querySelector('input[aria-label="被授权账号 ID"]'));
  await x.w.flush(async () => {
    x.dialog().querySelector('button[aria-label="关闭弹窗"]').click();
    await tick();
  });

  // Shared device: read-only rename, shows owner & key custody notice, NO re-share controls
  const sharedCard = x.findCard('Lab GPU Server');
  assert.match(sharedCard.textContent, /shared/);
  assert.match(sharedCard.textContent, /只读共享/);
  await x.w.flush(async () => {
    sharedCard.click();
    await tick();
  });
  assert.equal(x.dialog().querySelector('input[aria-label="设备名"]'), null);
  assert.equal(x.dialog().querySelector('input[aria-label="被授权账号 ID"]'), null);
  assert.equal(
    [...x.dialog().querySelectorAll('button')].some((b) => ['授权', '撤回', '保存'].includes(b.textContent.trim())),
    false,
  );
  assert.match(x.dialog().textContent, /不可再转授给其他账号/);
  assert.match(x.dialog().querySelector('[role="note"]').textContent, /自定义托管提示/);
  await x.w.flush(async () => {
    x.dialog().querySelector('button[aria-label="关闭弹窗"]').click();
    await tick();
  });

  // Online owned device transitions to offline on refresh while modal is open -> rename disabled cleanly
  await x.w.flush(async () => {
    x.findCard('Studio Mac').click();
    await tick();
  });
  assert.ok(x.dialog().querySelector('input[aria-label="设备名"]'));
  const updated = x.getDevices().map((d) => (d.device_id === 'dev-own-1' ? { ...d, online: false } : d));
  x.setDevices(updated);
  const refreshBtn = [...x.w.document.querySelectorAll('.devices-toolbar button')].find(
    (b) => b.textContent.trim() === '刷新',
  );
  await x.w.flush(async () => {
    refreshBtn.click();
    await tick();
  });
  assert.equal(x.dialog().querySelector('input[aria-label="设备名"]'), null);
  assert.match(x.dialog().textContent, /offline/);
});
