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

test('Web Settings UI shows only Voice A / B and Admin TTS audition UI is completely removed', () => {
  const settingsSrc = fs.readFileSync(path.join(__dirname, '../components/TtsVoiceSettings.jsx'), 'utf8');
  assert.doesNotMatch(settingsSrc, /跟随服务端默认/);
  assert.doesNotMatch(settingsSrc, /服务端默认/);
  assert.doesNotMatch(settingsSrc, /<optgroup/);

  const adminSrc = fs.readFileSync(path.join(__dirname, '../pages/Admin.jsx'), 'utf8');
  assert.doesNotMatch(adminSrc, /AdminTtsVoiceTest/);
  assert.doesNotMatch(adminSrc, /ttsTest/);
  assert.equal(fs.existsSync(path.join(__dirname, '../components/AdminTtsVoiceTest.jsx')), false);
  assert.equal(fs.existsSync(path.join(__dirname, '../utils/adminTtsStreamPlayer.js')), false);
});
