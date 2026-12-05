/**
 * 火山引擎豆包朗读音色目录与账号级偏好（layout-preferences.tts_speaker）读写工具。
 *
 * 服务端 `GET /api/tts/voices` 返回当前部署的权威音色目录与生效音色；
 * 当旧版后端尚未提供该接口时，回退到本地内置官方豆包 1.0（volc.service_type.10029）目录
 * 与 `GET /api/user/layout-preferences`。
 */

export const TTS_SPEAKER_PREF_KEY = 'tts_speaker';
export const DEFAULT_TTS_SPEAKER = 'zh_female_wanwanxiaohe_moon_bigtts';
export const API_TTS_VOICES = '/api/tts/voices';
export const API_LAYOUT_PREFS = '/api/user/layout-preferences';

export const FALLBACK_TTS_VOICES = Object.freeze([
  {
    id: 'zh_female_wanwanxiaohe_moon_bigtts',
    name: '弯弯小何',
    gender: 'female',
    language: 'zh',
    style: '台湾腔 · 温柔自然',
    description: '自然亲切，带轻微台湾腔',
  },
  {
    id: 'zh_female_shuangkuaisisi_moon_bigtts',
    name: '爽快思思',
    gender: 'female',
    language: 'zh/en',
    style: '中英双语 · 爽朗自然',
    description: '明快干脆，适合日常问答与双语朗读',
  },
  {
    id: 'zh_female_cancan_mars_bigtts',
    name: '灿灿',
    gender: 'female',
    language: 'zh/en',
    style: '中英双语 · 清晰通用',
    description: '清晰平稳，适合长文本与信息播报',
  },
  {
    id: 'zh_female_tianmeixiaoyuan_moon_bigtts',
    name: '甜美小源',
    gender: 'female',
    language: 'zh',
    style: '清甜亲切',
    description: '语调柔和甜美，适合轻松对话',
  },
  {
    id: 'zh_female_linjianvhai_moon_bigtts',
    name: '邻家女孩',
    gender: 'female',
    language: 'zh',
    style: '温和随和',
    description: '亲和自然，接近日常交谈语气',
  },
  {
    id: 'zh_female_gaolengyujie_moon_bigtts',
    name: '高冷御姐',
    gender: 'female',
    language: 'zh',
    style: '沉稳干练',
    description: '声线克制清晰，偏成熟知性',
  },
  {
    id: 'zh_female_qingxinnvsheng_mars_bigtts',
    name: '清新女声',
    gender: 'female',
    language: 'zh',
    style: '轻快清新',
    description: '干净轻盈，语速听感利落',
  },
  {
    id: 'zh_male_wennuanahu_moon_bigtts',
    name: '温暖阿虎',
    gender: 'male',
    language: 'zh/en',
    style: '中英双语 · 温和沉稳',
    description: '厚实温和，适合长段讲解与陪伴朗读',
  },
  {
    id: 'zh_male_yangguangqingnian_moon_bigtts',
    name: '阳光青年',
    gender: 'male',
    language: 'zh',
    style: '明亮自然',
    description: '年轻有朝气，吐字清晰',
  },
  {
    id: 'zh_male_shaonianzixin_moon_bigtts',
    name: '少年梓辛',
    gender: 'male',
    language: 'zh',
    style: '清澈年轻',
    description: '轻快干净的少年声线',
  },
  {
    id: 'zh_male_aojiaobazong_moon_bigtts',
    name: '傲娇霸总',
    gender: 'male',
    language: 'zh',
    style: '低沉磁性',
    description: '低沉果断，语气带角色辨识度',
  },
  {
    id: 'zh_male_jingqiangkanye_moon_bigtts',
    name: '京腔侃爷',
    gender: 'male',
    language: 'zh',
    style: '北京腔 · 轻松健谈',
    description: '带京味儿口语感，闲聊更生动',
  },
]);

export function normalizeVoiceList(rawVoices, defaultSpeaker = DEFAULT_TTS_SPEAKER) {
  const list = Array.isArray(rawVoices) && rawVoices.length > 0 ? rawVoices : FALLBACK_TTS_VOICES;
  const seen = new Set();
  const out = [];
  for (const item of list) {
    if (!item || typeof item !== 'object') continue;
    const id = String(item.id || '').trim();
    if (!id || seen.has(id)) continue;
    seen.add(id);
    out.push({
      id,
      name: String(item.name || id),
      gender: item.gender === 'male' || item.gender === 'female' ? item.gender : 'other',
      language: String(item.language || 'zh'),
      style: String(item.style || ''),
      description: String(item.description || ''),
      isDefault: Boolean(item.is_default || id === defaultSpeaker),
    });
  }
  const cleanDefault = String(defaultSpeaker || '').trim();
  if (cleanDefault && !seen.has(cleanDefault)) {
    out.unshift({
      id: cleanDefault,
      name: cleanDefault,
      gender: 'other',
      language: 'zh',
      style: '',
      description: '',
      isDefault: true,
    });
  }
  return out;
}

export function normalizeSelectedSpeaker(raw, voices) {
  const candidate = typeof raw === 'string' ? raw.trim() : '';
  if (!candidate || candidate.toLowerCase() === 'default') return '';
  const valid = new Set((voices || []).map((v) => v.id));
  return valid.has(candidate) ? candidate : '';
}

export function normalizeTtsVoicesState(payload) {
  const data = payload && typeof payload === 'object' ? payload : {};
  const defaultSpeaker = String(data.default_speaker || DEFAULT_TTS_SPEAKER).trim() || DEFAULT_TTS_SPEAKER;
  const voices = normalizeVoiceList(data.voices, defaultSpeaker);
  const selectedSpeaker = normalizeSelectedSpeaker(data.selected_speaker, voices);
  const effectiveSpeaker = selectedSpeaker || defaultSpeaker;
  return {
    configured: typeof data.configured === 'boolean' ? data.configured : null,
    resourceId: String(data.resource_id || 'volc.service_type.10029'),
    defaultSpeaker,
    selectedSpeaker,
    effectiveSpeaker,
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
    /* 回退到 layout-preferences + 内置目录 */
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
    /* 保持默认 */
  }

  return normalizeTtsVoicesState({
    default_speaker: DEFAULT_TTS_SPEAKER,
    selected_speaker: selectedFromPrefs,
    voices: FALLBACK_TTS_VOICES,
  });
}

export async function saveTtsSpeakerPreference(speaker, { fetchImpl = fetch, headers = {} } = {}) {
  const value = typeof speaker === 'string' ? speaker.trim() : '';
  const res = await fetchImpl(API_LAYOUT_PREFS, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      ...headers,
    },
    body: JSON.stringify({ [TTS_SPEAKER_PREF_KEY]: value }),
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
