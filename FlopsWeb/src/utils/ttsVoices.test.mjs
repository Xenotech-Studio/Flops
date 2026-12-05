import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

import {
  DEFAULT_TTS_SPEAKER,
  TTS_SPEAKER_PREF_KEY,
  fetchTtsVoicesState,
  normalizeSelectedSpeaker,
  normalizeTtsVoicesState,
  saveTtsSpeakerPreference,
} from './ttsVoices.js';

const __dirname = path.dirname(fileURLToPath(import.meta.url));

test('normalizeTtsVoicesState resolves default, selected, and invalid speaker safely', () => {
  const state = normalizeTtsVoicesState({
    configured: false,
    default_speaker: DEFAULT_TTS_SPEAKER,
    selected_speaker: 'zh_male_wennuanahu_moon_bigtts',
    voices: [
      { id: DEFAULT_TTS_SPEAKER, name: '弯弯小何', gender: 'female', is_default: true },
      { id: 'zh_male_wennuanahu_moon_bigtts', name: '温暖阿虎', gender: 'male' },
    ],
  });
  assert.equal(state.configured, false);
  assert.equal(state.selectedSpeaker, 'zh_male_wennuanahu_moon_bigtts');
  assert.equal(state.effectiveSpeaker, 'zh_male_wennuanahu_moon_bigtts');
  assert.equal(normalizeSelectedSpeaker('unknown_id', state.voices), '');
  assert.equal(normalizeSelectedSpeaker('default', state.voices), '');

  // Empty preference displays the effective default voice directly as an ordinary option
  const emptyPref = normalizeTtsVoicesState({
    configured: true,
    default_speaker: 'zh_female_vv_uranus_bigtts',
    selected_speaker: null,
    voices: [
      { id: 'zh_female_vv_uranus_bigtts', name: 'Vivi 2.0', gender: 'female', is_default: true },
      { id: 'zh_male_m191_uranus_bigtts', name: '云舟 2.0', gender: 'male' },
    ],
  });
  assert.equal(emptyPref.selectedSpeaker, '');
  assert.equal(emptyPref.effectiveSpeaker, 'zh_female_vv_uranus_bigtts');
});

test('Web TtsVoiceSettings renders voices as plain options without server-default option or suffix', () => {
  const src = fs.readFileSync(path.join(__dirname, '../components/TtsVoiceSettings.jsx'), 'utf8');
  assert.match(src, /value=\{voiceState\.effectiveSpeaker\}/);
  assert.doesNotMatch(src, /跟随服务端默认|服务端默认/);
  const utilSrc = fs.readFileSync(path.join(__dirname, './ttsVoices.js'), 'utf8');
  assert.doesNotMatch(utilSrc, /默认音色/);
});

test('fetchTtsVoicesState prefers /api/tts/voices and falls back to layout-preferences', async () => {
  const calls = [];
  const state = await fetchTtsVoicesState({
    headers: { Authorization: 'Bearer tok' },
    fetchImpl: async (url, opts) => {
      calls.push({ url, opts });
      return {
        ok: true,
        json: async () => ({
          configured: true,
          default_speaker: DEFAULT_TTS_SPEAKER,
          selected_speaker: 'zh_female_cancan_mars_bigtts',
          voices: [
            { id: DEFAULT_TTS_SPEAKER, name: '弯弯小何', gender: 'female' },
            { id: 'zh_female_cancan_mars_bigtts', name: '灿灿', gender: 'female' },
          ],
        }),
      };
    },
  });
  assert.equal(calls.length, 1);
  assert.equal(calls[0].url, '/api/tts/voices');
  assert.equal(state.effectiveSpeaker, 'zh_female_cancan_mars_bigtts');

  const fallback = await fetchTtsVoicesState({
    fetchImpl: async (url) => {
      if (url === '/api/tts/voices') return { ok: false, status: 404 };
      return {
        ok: true,
        json: async () => ({ [TTS_SPEAKER_PREF_KEY]: 'zh_male_yangguangqingnian_moon_bigtts' }),
      };
    },
  });
  assert.equal(fallback.selectedSpeaker, 'zh_male_yangguangqingnian_moon_bigtts');
  assert.equal(fallback.effectiveSpeaker, 'zh_male_yangguangqingnian_moon_bigtts');
});

test('saveTtsSpeakerPreference posts tts_speaker to /api/user/layout-preferences', async () => {
  const sent = [];
  const saved = await saveTtsSpeakerPreference('zh_female_shuangkuaisisi_moon_bigtts', {
    headers: { Authorization: 'Bearer tok' },
    fetchImpl: async (url, init) => {
      sent.push({ url, method: init.method, body: JSON.parse(init.body) });
      return { ok: true, json: async () => ({ message: 'ok' }) };
    },
  });
  assert.equal(saved, 'zh_female_shuangkuaisisi_moon_bigtts');
  assert.deepEqual(sent, [
    {
      url: '/api/user/layout-preferences',
      method: 'POST',
      body: { tts_speaker: 'zh_female_shuangkuaisisi_moon_bigtts' },
    },
  ]);
});

test('Admin wires ttsTest tab to AdminTtsVoiceTest and preview never touches layout-preferences', () => {
  const adminSrc = fs.readFileSync(path.join(__dirname, '../pages/Admin.jsx'), 'utf8');
  assert.match(adminSrc, /import AdminTtsVoiceTest from '\.\.\/components\/AdminTtsVoiceTest\.jsx';/);
  assert.match(adminSrc, /ttsTest:\s*'音色试听'/);
  assert.match(adminSrc, /activeTab === 'ttsTest'/);

  const previewSrc = fs.readFileSync(path.join(__dirname, '../components/AdminTtsVoiceTest.jsx'), 'utf8');
  assert.match(previewSrc, /\/api\/admin\/tts\/voices/);
  assert.match(previewSrc, /\/api\/admin\/tts\/preview/);
  assert.doesNotMatch(previewSrc, /layout-preferences/);
});
