const EN_SKILL_COLLATOR = new Intl.Collator('en');

export function compareSkillSlugEn(a, b) {
  return EN_SKILL_COLLATOR.compare(a.skill_slug, b.skill_slug);
}

function appendNormalizedSkills(out, raw, deviceFields) {
  if (!Array.isArray(raw)) return;
  for (const item of raw) {
    if (!item || typeof item !== 'object') continue;
    const slug = String(item.skill_slug ?? '').trim();
    if (!slug) continue;
    const row = {
      skill_slug: slug,
      skill_md_relative: String(item.skill_md_relative ?? '').trim(),
      description: String(item.description ?? '').trim(),
    };
    if (item.skill_source && typeof item.skill_source === 'object') {
      row.skill_source = item.skill_source;
    }
    if (deviceFields) {
      row._device_name = deviceFields._device_name;
      row._device_id = deviceFields._device_id;
      row._online = deviceFields._online;
    }
    out.push(row);
  }
}

export function normalizeWorkspaceSkills(raw) {
  const out = [];
  appendNormalizedSkills(out, raw, null);
  out.sort(compareSkillSlugEn);
  return out;
}

export function buildInstalledSkillEntries(devices) {
  if (!Array.isArray(devices) || devices.length === 0) return [];
  const out = [];
  for (const d of devices) {
    const deviceFields = {
      _device_name: String(d.device_name || d.device_id || '').trim() || '设备',
      _device_id: String(d.device_id || '').trim(),
      _online: Boolean(d.online),
    };
    appendNormalizedSkills(out, d.workspace_skills, deviceFields);
  }
  out.sort(compareSkillSlugEn);
  return out;
}
