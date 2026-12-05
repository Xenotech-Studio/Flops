import test from 'node:test';
import assert from 'node:assert/strict';

import {
  DEFAULT_TTS_SPEAKER,
  TTS_SPEAKER_PREF_KEY,
  fetchTtsVoicesState,
  normalizeSelectedSpeaker,
  normalizeTtsVoicesState,
  saveTtsSpeakerPreference,
} from './ttsVoices.js';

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
