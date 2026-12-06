import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

import {
  DEFAULT_TTS_SPEAKER,
  FALLBACK_TTS_VOICES,
  TTS_SPEAKER_PREF_KEY,
  VOICE_A_SPEAKER_ID,
  VOICE_B_SPEAKER_ID,
  fetchTtsVoicesState,
  normalizeTtsVoicesState,
  saveTtsSpeakerPreference,
  saveTtsSpeechRatePreference,
} from './ttsVoices.js';

const __dirname = path.dirname(fileURLToPath(import.meta.url));

test('only exposes Voice A and Voice B and falls back empty/legacy speakers to Voice A', () => {
  assert.equal(VOICE_A_SPEAKER_ID, 'zh_female_cancan_uranus_bigtts');
  assert.equal(VOICE_B_SPEAKER_ID, 'zh_male_m191_uranus_bigtts');
  assert.equal(DEFAULT_TTS_SPEAKER, VOICE_A_SPEAKER_ID);
  assert.deepEqual(
    FALLBACK_TTS_VOICES.map((v) => [v.id, v.name]),
    [
      [VOICE_A_SPEAKER_ID, '音色 A'],
      [VOICE_B_SPEAKER_ID, '音色 B'],
    ],
  );

  // Empty preference -> Voice A
  const emptyPref = normalizeTtsVoicesState({
    default_speaker: VOICE_A_SPEAKER_ID,
    selected_speaker: '',
    voices: FALLBACK_TTS_VOICES,
  });
  assert.equal(emptyPref.selectedSpeaker, '');
  assert.equal(emptyPref.effectiveSpeaker, VOICE_A_SPEAKER_ID);
  assert.equal(emptyPref.voices.length, 2);

  // Valid Voice B preference -> Voice B
  const voiceB = normalizeTtsVoicesState({
    default_speaker: VOICE_A_SPEAKER_ID,
    selected_speaker: VOICE_B_SPEAKER_ID,
    voices: [
      { id: VOICE_A_SPEAKER_ID, name: '音色 A' },
      { id: VOICE_B_SPEAKER_ID, name: '音色 B' },
      { id: 'zh_female_vv_uranus_bigtts', name: 'Vivi 2.0' }, // hidden voice stripped
    ],
  });
  assert.equal(voiceB.selectedSpeaker, VOICE_B_SPEAKER_ID);
  assert.equal(voiceB.effectiveSpeaker, VOICE_B_SPEAKER_ID);
  assert.deepEqual(
    voiceB.voices.map((v) => [v.id, v.name]),
    [
      [VOICE_A_SPEAKER_ID, '音色 A'],
      [VOICE_B_SPEAKER_ID, '音色 B'],
    ],
  );

  // Retired/hidden speakers deterministically fall back to Voice A
  for (const legacy of [
    'zh_female_vv_uranus_bigtts',
    'zh_female_wanwanxiaohe_moon_bigtts',
    'zh_female_cancan_mars_bigtts',
    'unknown_speaker',
  ]) {
    const state = normalizeTtsVoicesState({
      default_speaker: 'zh_female_vv_uranus_bigtts',
      selected_speaker: legacy,
      voices: [{ id: legacy, name: '旧音色' }],
    });
    assert.equal(state.defaultSpeaker, VOICE_A_SPEAKER_ID);
    assert.equal(state.selectedSpeaker, '');
    assert.equal(state.effectiveSpeaker, VOICE_A_SPEAKER_ID);
    assert.equal(state.voices.length, 2);
  }
});

test('fetchTtsVoicesState reads /api/tts/voices and falls back to layout-preferences on 404', async () => {
  const calls = [];
  const state = await fetchTtsVoicesState({
    headers: { Authorization: 'Bearer tok-1' },
    fetchImpl: async (url, init) => {
      calls.push({ url, auth: init?.headers?.Authorization });
      return {
        ok: true,
        json: async () => ({
          configured: true,
          resource_id: 'seed-tts-2.0',
          default_speaker: VOICE_A_SPEAKER_ID,
          selected_speaker: VOICE_B_SPEAKER_ID,
          voices: [
            { id: VOICE_A_SPEAKER_ID, name: '音色 A', is_default: true },
            { id: VOICE_B_SPEAKER_ID, name: '音色 B', is_default: false },
          ],
        }),
      };
    },
  });
  assert.equal(calls.length, 1);
  assert.equal(calls[0].url, '/api/tts/voices');
  assert.equal(calls[0].auth, 'Bearer tok-1');
  assert.equal(state.configured, true);
  assert.equal(state.effectiveSpeaker, VOICE_B_SPEAKER_ID);

  // Fallback on 404: valid Voice B preserved, legacy speaker falls back to Voice A
  const fallbackB = await fetchTtsVoicesState({
    fetchImpl: async (url) => {
      if (url === '/api/tts/voices') return { ok: false, status: 404 };
      return {
        ok: true,
        json: async () => ({ [TTS_SPEAKER_PREF_KEY]: VOICE_B_SPEAKER_ID }),
      };
    },
  });
  assert.equal(fallbackB.selectedSpeaker, VOICE_B_SPEAKER_ID);
  assert.equal(fallbackB.effectiveSpeaker, VOICE_B_SPEAKER_ID);

  const fallbackLegacy = await fetchTtsVoicesState({
    fetchImpl: async (url) => {
      if (url === '/api/tts/voices') return { ok: false, status: 404 };
      return {
        ok: true,
        json: async () => ({ [TTS_SPEAKER_PREF_KEY]: 'zh_female_vv_uranus_bigtts' }),
      };
    },
  });
  assert.equal(fallbackLegacy.selectedSpeaker, '');
  assert.equal(fallbackLegacy.effectiveSpeaker, VOICE_A_SPEAKER_ID);
});

test('saveTtsSpeakerPreference persists A/B to /api/user/layout-preferences', async () => {
  const sent = [];
  const saved = await saveTtsSpeakerPreference(VOICE_B_SPEAKER_ID, {
    headers: { Authorization: 'Bearer tok-2' },
    fetchImpl: async (url, init) => {
      sent.push({ url, method: init.method, body: JSON.parse(init.body) });
      return { ok: true, json: async () => ({ message: 'ok' }) };
    },
  });
  assert.equal(saved, VOICE_B_SPEAKER_ID);
  assert.deepEqual(sent, [
    {
      url: '/api/user/layout-preferences',
      method: 'POST',
      body: { tts_speaker: VOICE_B_SPEAKER_ID },
    },
  ]);
});

test('new servers expose the rate and saving sends only the rate field', async () => {
  assert.equal(normalizeTtsVoicesState({}).speechRate, null);
  assert.equal(normalizeTtsVoicesState({ effective_speech_rate: 0 }).speechRate, 0);
  assert.equal(normalizeTtsVoicesState({ effective_speech_rate: -50 }).speechRate, -50);
  assert.throws(() => saveTtsSpeechRatePreference(100.5), RangeError);
  assert.equal(await saveTtsSpeechRatePreference(100, {
    fetchImpl: async (url, init) => {
      assert.equal(url, '/api/user/layout-preferences');
      assert.deepEqual(JSON.parse(init.body), { tts_speech_rate: 100 });
      return { ok: true };
    },
  }), 100);
});

test('Web Settings UI shows Voice A / B with direct preview and Admin TTS audition UI is removed', () => {
  const settingsSrc = fs.readFileSync(path.join(__dirname, '../components/TtsVoiceSettings.jsx'), 'utf8');
  assert.doesNotMatch(settingsSrc, /跟随服务端默认/);
  assert.doesNotMatch(settingsSrc, /服务端默认/);
  assert.doesNotMatch(settingsSrc, /<optgroup/);
  assert.match(settingsSrc, /TtsVoicePreviewPlayer/);
  assert.match(settingsSrc, /试听/);

  const adminSrc = fs.readFileSync(path.join(__dirname, '../pages/Admin.jsx'), 'utf8');
  assert.doesNotMatch(adminSrc, /AdminTtsVoiceTest/);
  assert.doesNotMatch(adminSrc, /ttsTest/);
  assert.equal(fs.existsSync(path.join(__dirname, '../components/AdminTtsVoiceTest.jsx')), false);
  assert.equal(fs.existsSync(path.join(__dirname, '../utils/adminTtsStreamPlayer.js')), false);
});

test('TtsVoicePreviewPlayer unlocks AudioContext on click, plays first chunk before done, and stops on switch', async () => {
  const { TtsVoicePreviewPlayer, buildTtsPreviewWsUrl } = await import('./ttsPreviewPlayer.js');

  assert.equal(
    buildTtsPreviewWsUrl({
      speaker: VOICE_B_SPEAKER_ID,
      token: 'user-tok',
      locationObj: { protocol: 'https:', host: 'flops.xenotech.studio' },
    }),
    `wss://flops.xenotech.studio/api/ws/tts?preview=1&speaker=${VOICE_B_SPEAKER_ID}&access_token=user-tok`,
  );
  assert.throws(() => buildTtsPreviewWsUrl({ speaker: 'zh_female_vv_uranus_bigtts' }));

  const createdSockets = [];
  class FakeWS {
    constructor(url) {
      this.url = url;
      this.readyState = 1;
      this.sent = [];
      this.closed = false;
      createdSockets.push(this);
    }
    send(data) {
      this.sent.push(JSON.parse(data));
    }
    close() {
      this.closed = true;
      this.readyState = 3;
    }
  }

  let resumeCalls = 0;
  const startedSources = [];
  const stoppedSources = [];
  class FakeAudioContext {
    constructor() {
      this.state = 'suspended';
      this.currentTime = 1.0;
      this.destination = {};
    }
    resume() {
      resumeCalls += 1;
      this.state = 'running';
      return Promise.resolve();
    }
    createBuffer(_ch, len, sr) {
      return {
        length: len,
        sampleRate: sr,
        copyToChannel() {},
      };
    }
    createBufferSource() {
      const src = {
        buffer: null,
        onended: null,
        connect() {},
        disconnect() {},
        start(when) {
          startedSources.push({ when, len: this.buffer.length });
        },
        stop() {
          stoppedSources.push(src);
        },
      };
      return src;
    }
    close() {
      this.state = 'closed';
    }
  }

  const states = [];
  const errors = [];
  const player = new TtsVoicePreviewPlayer({
    getAuthHeaders: () => ({ Authorization: 'Bearer tok-preview' }),
    WebSocketImpl: FakeWS,
    AudioContextImpl: FakeAudioContext,
    locationObj: { protocol: 'https:', host: 'flops.xenotech.studio' },
    onStateChange: (s) => states.push(s),
    onError: (e) => errors.push(e),
  });

  // Start Voice A: AudioContext unlocked synchronously on click
  player.start({ speaker: VOICE_A_SPEAKER_ID, speechRate: 0 });
  assert.equal(resumeCalls, 1);
  assert.equal(createdSockets.length, 1);
  assert.match(createdSockets[0].url, new RegExp(`speaker=${VOICE_A_SPEAKER_ID}`));

  assert.equal(new URL(createdSockets[0].url).searchParams.get('speech_rate'), '0');

  // Ready triggers {"type":"preview"}
  createdSockets[0].onmessage({
    data: JSON.stringify({ type: 'ready', sample_rate: 24000, speaker: VOICE_A_SPEAKER_ID }),
  });
  assert.deepEqual(createdSockets[0].sent, [{ type: 'preview' }]);

  // Chunk #1 arrives BEFORE done -> AudioBufferSourceNode.start() fires immediately
  createdSockets[0].onmessage({ data: new Uint8Array(960).buffer });
  assert.equal(startedSources.length, 1);
  assert.equal(states[states.length - 1].state, 'playing');

  // Switch to Voice B mid-stream -> stops old source, sends cancel to old WS, opens new WS
  player.start({ speaker: VOICE_B_SPEAKER_ID });
  assert.equal(stoppedSources.length, 1);
  assert.deepEqual(createdSockets[0].sent[createdSockets[0].sent.length - 1], { type: 'cancel' });
  assert.equal(createdSockets[0].closed, true);
  assert.equal(createdSockets.length, 2);
  assert.match(createdSockets[1].url, new RegExp(`speaker=${VOICE_B_SPEAKER_ID}`));

  // Error frame surfaces clearly
  createdSockets[1].onmessage({
    data: JSON.stringify({ type: 'error', code: 'not_configured', message: '未配置凭据' }),
  });
  assert.deepEqual(errors, ['未配置凭据']);
  assert.equal(states[states.length - 1].state, 'idle');
  player.dispose();
});
