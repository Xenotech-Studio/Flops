import test from 'node:test';
import assert from 'node:assert/strict';

import {
  TTS_DEVICE_ENABLED_KEY,
  readLocalTtsEnabled,
  writeLocalTtsEnabled,
  subscribeLocalTtsEnabled,
} from './ttsDevicePreference.js';
import {
  VoiceAudioSubscriber,
  acquireVoiceMicGuard,
  releaseVoiceMicGuard,
  isVoiceMicActive,
} from './voiceSynthesis.js';

function createMemoryStorage(initial = {}) {
  const map = new Map(Object.entries(initial));
  return {
    getItem(k) { return map.has(k) ? map.get(k) : null; },
    setItem(k, v) { map.set(k, String(v)); },
    removeItem(k) { map.delete(k); },
  };
}

function installFakeAudioEnv() {
  const createdSockets = [];
  const createdSources = [];
  const listeners = new Map();

  class FakeWebSocket {
    static CONNECTING = 0;
    static OPEN = 1;
    static CLOSED = 3;
    constructor(url) {
      this.url = url;
      this.readyState = FakeWebSocket.OPEN;
      this.sent = [];
      this.binaryType = '';
      createdSockets.push(this);
    }
    send(data) { this.sent.push(data); }
    close() { this.readyState = FakeWebSocket.CLOSED; }
    emitJson(obj) { this.onmessage?.({ data: JSON.stringify(obj) }); }
    emitPcm(samples = 8) {
      const buf = new Int16Array(samples).fill(1000).buffer;
      this.onmessage?.({ data: buf });
    }
    emitClose(code = 1006) {
      this.readyState = FakeWebSocket.CLOSED;
      this.onclose?.({ code });
    }
  }

  class FakeAudioContext {
    constructor() {
      this.state = 'running';
      this.currentTime = 0;
    }
    resume() {}
    close() { this.state = 'closed'; return Promise.resolve(); }
    createBuffer(_ch, len, sr) {
      return {
        duration: len / sr,
        getChannelData: () => new Float32Array(len),
      };
    }
    createBufferSource() {
      const src = {
        buffer: null,
        started: false,
        stopped: false,
        onended: null,
        connect() {},
        start() { this.started = true; },
        stop() { this.stopped = true; },
      };
      createdSources.push(src);
      return src;
    }
  }

  const fakeWindow = {
    location: { protocol: 'https:', host: 'flops.test' },
    AudioContext: FakeAudioContext,
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, new Set());
      listeners.get(type).add(fn);
    },
    removeEventListener(type, fn) {
      listeners.get(type)?.delete(fn);
    },
    dispatch(type, ev = {}) {
      for (const fn of listeners.get(type) || []) fn(ev);
    },
  };

  const prevWindow = globalThis.window;
  const prevWS = globalThis.WebSocket;
  globalThis.window = fakeWindow;
  globalThis.WebSocket = FakeWebSocket;

  return {
    createdSockets,
    createdSources,
    fakeWindow,
    restore() {
      globalThis.window = prevWindow;
      globalThis.WebSocket = prevWS;
    },
  };
}

test('ttsDevicePreference defaults off, ignores legacy account cache key, and syncs storage events', () => {
  const storage = createMemoryStorage({ flops_tts_autoplay: 'on' });
  assert.equal(readLocalTtsEnabled(storage), false);

  assert.equal(writeLocalTtsEnabled(true, storage), true);
  assert.equal(storage.getItem(TTS_DEVICE_ENABLED_KEY), 'on');
  assert.equal(readLocalTtsEnabled(storage), true);

  const events = [];
  const winListeners = new Map();
  const fakeWin = {
    localStorage: storage,
    addEventListener: (k, fn) => winListeners.set(k, fn),
    removeEventListener: (k) => winListeners.delete(k),
  };
  const unsub = subscribeLocalTtsEnabled((v) => events.push(v), fakeWin);
  storage.setItem(TTS_DEVICE_ENABLED_KEY, 'off');
  winListeners.get('storage')?.({ key: TTS_DEVICE_ENABLED_KEY });
  assert.deepEqual(events, [false]);
  unsub();
});

test('VoiceAudioSubscriber mic conflict: stops playing immediately, drops during mic, no backlog on close, resumes on next burst', () => {
  const env = installFakeAudioEnv();
  try {
    const states = [];
    const statuses = [];
    const sub = new VoiceAudioSubscriber({
      token: 'tok',
      conversationId: 'conv-1',
      deviceId: 'web_dev_1',
      onStateChange: (s) => states.push(s),
      onStatusChange: (s) => statuses.push(s),
    });
    sub.connect();
    assert.equal(env.createdSockets.length, 1);
    const ws = env.createdSockets[0];
    assert.match(ws.url, /device_id=web_dev_1/);

    ws.emitJson({ type: 'ready', sample_rate: 24000 });
    ws.emitJson({ type: 'channel_status', active: true });
    assert.equal(states.at(-1), 'open');

    // 1. TTS is already playing when mic opens -> immediate stop + server stop_playback (winner only).
    ws.emitJson({ type: 'speak_start', run_id: 'r1', sample_rate: 24000 });
    ws.emitPcm(16);
    assert.equal(env.createdSources.length, 1);
    assert.equal(env.createdSources[0].started, true);
    assert.equal(env.createdSources[0].stopped, false);

    acquireVoiceMicGuard('mic-1');
    assert.equal(isVoiceMicActive(), true);
    assert.equal(env.createdSources[0].stopped, true);
    assert.deepEqual(
      ws.sent.map((s) => JSON.parse(s)),
      [{ type: 'stop_playback', conversation_id: 'conv-1' }],
    );

    // Remaining PCM of r1 while mic open is dropped.
    ws.emitPcm(16);
    assert.equal(env.createdSources.length, 1);

    // 2. New TTS starts while mic is open -> completely suppressed, zero sources created.
    ws.emitJson({ type: 'speak_start', run_id: 'r2', sample_rate: 24000 });
    ws.emitPcm(16);
    assert.equal(env.createdSources.length, 1);

    // 3. Mic closes mid-burst (before r2 speak_end) -> remaining r2 PCM still dropped (no backlog/mid-sentence replay).
    releaseVoiceMicGuard('mic-1');
    assert.equal(isVoiceMicActive(), false);
    ws.emitPcm(16);
    assert.equal(env.createdSources.length, 1);
    ws.emitJson({ type: 'speak_end', run_id: 'r2' });

    // 4. New TTS after mic closes -> resumes cleanly!
    ws.emitJson({ type: 'speak_start', run_id: 'r3', sample_rate: 24000 });
    ws.emitPcm(16);
    assert.equal(env.createdSources.length, 2);
    assert.equal(env.createdSources[1].started, true);

    // 5. When suppressed by another device, opening mic MUST NOT send stop_playback (don't disrupt winner!).
    ws.sent.length = 0;
    ws.emitJson({ type: 'channel_status', active: false, suppressed_by: 'mobile_single' });
    assert.deepEqual(statuses.at(-1), { suppressed: true, suppressedBy: 'mobile_single' });
    acquireVoiceMicGuard('mic-2');
    assert.deepEqual(ws.sent, []);
    releaseVoiceMicGuard('mic-2');

    // 6. Online event triggers immediate reconnect after unexpected close.
    ws.emitClose(1006);
    assert.equal(states.at(-1), 'disconnected');
    env.fakeWindow.dispatch('online');
    assert.equal(env.createdSockets.length, 2);
    env.createdSockets[1].emitJson({ type: 'ready', sample_rate: 24000 });
    sub.notifyActive();
    assert.deepEqual(
      env.createdSockets[1].sent.map((s) => JSON.parse(s)),
      [{ type: 'activate' }],
    );

    sub.disconnect();
  } finally {
    releaseVoiceMicGuard('mic-1');
    releaseVoiceMicGuard('mic-2');
    env.restore();
  }
});
