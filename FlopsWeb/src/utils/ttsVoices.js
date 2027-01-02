/**
 * 朗读音色目录与账号级偏好（layout-preferences.tts_speaker）读写工具。
 *
 * 全端仅开放两个固定音色选项：
 * - 音色 A：`zh_female_cancan_uranus_bigtts`（知性灿灿 2.0，默认回退）
 * - 音色 B：`zh_male_m191_uranus_bigtts`（云舟 2.0）
 *
 * 空偏好与任意历史/未知音色一律确定回退至音色 A，保证界面展示与实际合成一致。
 */

export const TTS_SPEECH_RATE_PREF_KEY = 'tts_speech_rate';
export const TTS_SPEECH_RATE_MIN = -50;
export const TTS_SPEECH_RATE_MAX = 100;

export function isTtsSpeechRate(value) {
  return Number.isInteger(value) && value >= TTS_SPEECH_RATE_MIN && value <= TTS_SPEECH_RATE_MAX;
}

export const TTS_SPEAKER_PREF_KEY = 'tts_speaker';
export const VOICE_A_SPEAKER_ID = 'zh_female_cancan_uranus_bigtts';
export const VOICE_B_SPEAKER_ID = 'zh_male_m191_uranus_bigtts';
export const DEFAULT_TTS_SPEAKER = VOICE_A_SPEAKER_ID;
export const API_TTS_VOICES = '/api/tts/voices';
export const API_LAYOUT_PREFS = '/api/user/layout-preferences';

export const FALLBACK_TTS_VOICES = Object.freeze([
  {
    id: VOICE_A_SPEAKER_ID,
    name: '音色 A',
    gender: 'female',
    language: 'zh/en',
    style: '',
    description: '',
    isDefault: true,
  },
  {
    id: VOICE_B_SPEAKER_ID,
    name: '音色 B',
    gender: 'male',
    language: 'zh/en',
    style: '',
    description: '',
    isDefault: false,
  },
]);

const VALID_SPEAKER_IDS = new Set([VOICE_A_SPEAKER_ID, VOICE_B_SPEAKER_ID]);

export function normalizeVoiceList(rawVoices) {
  const byId = new Map();
  if (Array.isArray(rawVoices)) {
    for (const item of rawVoices) {
      if (!item || typeof item !== 'object') continue;
      const id = String(item.id || '').trim();
      if (VALID_SPEAKER_IDS.has(id) && !byId.has(id)) {
        byId.set(id, item);
      }
    }
  }
  return FALLBACK_TTS_VOICES.map((canonical) => {
    const serverItem = byId.get(canonical.id);
    return {
      ...canonical,
      name:
        serverItem && typeof serverItem.name === 'string' && serverItem.name.trim()
          ? serverItem.name.trim()
          : canonical.name,
      isDefault: canonical.id === DEFAULT_TTS_SPEAKER,
    };
  });
}

export function normalizeSelectedSpeaker(raw) {
  const candidate = typeof raw === 'string' ? raw.trim() : '';
  if (!candidate || candidate.toLowerCase() === 'default') return '';
  return VALID_SPEAKER_IDS.has(candidate) ? candidate : '';
}

export function normalizeTtsVoicesState(payload) {
  const data = payload && typeof payload === 'object' ? payload : {};
  const voices = normalizeVoiceList(data.voices);
  const defaultSpeaker = DEFAULT_TTS_SPEAKER;
  const selectedSpeaker = normalizeSelectedSpeaker(data.selected_speaker);
  const effectiveSpeaker = selectedSpeaker || defaultSpeaker;
  return {
    configured: typeof data.configured === 'boolean' ? data.configured : null,
    resourceId: String(data.resource_id || 'seed-tts-2.0'),
    defaultSpeaker,
    selectedSpeaker,
    effectiveSpeaker,
    speechRate: isTtsSpeechRate(data.effective_speech_rate) ? data.effective_speech_rate : null,
    voices,
  };
}

export function findVoiceById(voices, speakerId) {
  return (voices || []).find((v) => v.id === speakerId) || null;
}

export async function fetchTtsVoicesState({ fetchImpl = fetch, headers = {} } = {}) {
  try {
    const res = await fetchImpl(API_TTS_VOICES, { headers });
    if (res.ok) {
      const payload = await res.json();
      return normalizeTtsVoicesState(payload);
    }
  } catch {
    /* 回退到 layout-preferences + 固定 A/B 目录 */
  }

  let selectedFromPrefs = '';
  try {
    const prefRes = await fetchImpl(API_LAYOUT_PREFS, { headers });
    if (prefRes.ok) {
      const prefs = await prefRes.json();
      if (prefs && typeof prefs === 'object') {
        selectedFromPrefs = typeof prefs[TTS_SPEAKER_PREF_KEY] === 'string'
          ? prefs[TTS_SPEAKER_PREF_KEY]
          : '';
      }
    }
  } catch {
    /* 保持默认音色 A */
  }

  return normalizeTtsVoicesState({
    default_speaker: DEFAULT_TTS_SPEAKER,
    selected_speaker: selectedFromPrefs,
    voices: FALLBACK_TTS_VOICES,
  });
}

export async function saveTtsSpeakerPreference(speaker, { fetchImpl = fetch, headers = {} } = {}) {
  const value = normalizeSelectedSpeaker(speaker) || DEFAULT_TTS_SPEAKER;
  return saveTtsPreference(TTS_SPEAKER_PREF_KEY, value, { fetchImpl, headers });
}

export function saveTtsSpeechRatePreference(value, options) {
  if (!isTtsSpeechRate(value)) throw new RangeError('语速必须是 -50 到 100 的整数');
  return saveTtsPreference(TTS_SPEECH_RATE_PREF_KEY, value, options);
}

/**
 * 写入或清除（null）指定对话的朗读语速覆盖值（对话级覆盖全局默认，不触碰加密正文与消息历史）。
 */
export async function saveConversationTtsSpeechRate(
  conversationId,
  value,
  { fetchImpl = fetch, headers = {} } = {},
) {
  const cid = String(conversationId || '').trim();
  if (!cid) throw new Error('conversationId is required');
  if (value !== null && !isTtsSpeechRate(value)) {
    throw new RangeError('语速必须是 -50 到 100 的整数或 null');
  }
  const res = await fetchImpl(`/api/tts/conversations/${encodeURIComponent(cid)}/speech-rate`, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      ...headers,
    },
    body: JSON.stringify({ speech_rate: value }),
  });
  if (!res.ok) {
    let detail = `HTTP ${res.status}`;
    try {
      const body = await res.json();
      if (body?.detail) detail = String(body.detail);
    } catch {
      /* ignore */
    }
    throw new Error(detail);
  }
  return res.json();
}

async function saveTtsPreference(key, value, { fetchImpl = fetch, headers = {} } = {}) {
  const res = await fetchImpl(API_LAYOUT_PREFS, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      ...headers,
    },
    body: JSON.stringify({ [key]: value }),
  });
  if (!res.ok) {
    let detail = `HTTP ${res.status}`;
    try {
      const body = await res.json();
      if (body?.detail) detail = String(body.detail);
    } catch {
      /* ignore */
    }
    throw new Error(detail);
  }
  return value;
}
