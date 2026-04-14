/** 服务端 cowriter_layout（Redis meta + SSE）与前端 CoWriter 状态之间的映射 */

export function focusOptionsFromServerFocus(focus) {
  if (!focus || typeof focus !== "object") return null;
  const anchorText = typeof focus.anchor_text === "string" ? focus.anchor_text.trim() : "";
  const anchorOldString =
    typeof focus.anchor_old_string === "string" ? focus.anchor_old_string : "";
  const anchorNewString =
    typeof focus.anchor_new_string === "string" ? focus.anchor_new_string : "";
  const affectedBlockIds = Array.isArray(focus.affected_block_ids)
    ? focus.affected_block_ids.map((x) => String(x || "").trim()).filter(Boolean)
    : [];
  const affectedTopLevelIndices = Array.isArray(focus.affected_top_level_indices)
    ? [
        ...new Set(
          focus.affected_top_level_indices
            .map((x) => Math.floor(Number(x)))
            .filter((n) => Number.isFinite(n) && n >= 0),
        ),
      ].sort((a, b) => a - b)
    : [];
  const has =
    anchorText ||
    anchorOldString.trim() ||
    anchorNewString.trim() ||
    affectedBlockIds.length > 0 ||
    affectedTopLevelIndices.length > 0;
  if (!has) return null;
  return {
    ...(anchorText ? { anchorText } : {}),
    anchorOldString,
    anchorNewString,
    affectedBlockIds,
    affectedTopLevelIndices,
  };
}

/** 将 onActivateCowriterFromDoc 的 options 转为 POST body 的 focus（snake_case） */
export function serverFocusBodyFromOptions(options) {
  if (!options || typeof options !== "object") return null;
  const anchorText =
    typeof options.anchorText === "string" ? options.anchorText.trim() : "";
  const anchorOldString =
    typeof options.anchorOldString === "string" ? options.anchorOldString : "";
  const anchorNewString =
    typeof options.anchorNewString === "string" ? options.anchorNewString : "";
  const affectedBlockIds = Array.isArray(options.affectedBlockIds)
    ? options.affectedBlockIds.map((x) => String(x || "").trim()).filter(Boolean)
    : [];
  const affectedTopLevelIndices = Array.isArray(options.affectedTopLevelIndices)
    ? [
        ...new Set(
          options.affectedTopLevelIndices
            .map((x) => Math.floor(Number(x)))
            .filter((n) => Number.isFinite(n) && n >= 0),
        ),
      ].sort((a, b) => a - b)
    : [];
  const body = {};
  if (anchorText) body.anchor_text = anchorText;
  if (anchorOldString) body.anchor_old_string = anchorOldString;
  if (anchorNewString) body.anchor_new_string = anchorNewString;
  if (affectedBlockIds.length) body.affected_block_ids = affectedBlockIds;
  if (affectedTopLevelIndices.length) body.affected_top_level_indices = affectedTopLevelIndices;
  return Object.keys(body).length ? body : null;
}
