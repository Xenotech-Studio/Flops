// 诊断 blob 统一编码：flops-diag:v1:<base64(json)>。对话级 / 工具调用级共用同一格式，
// 解码后是一个 JSON，配合 scripts/dev_decrypt_diag.py 使用。
import { bytesToBase64 } from '../flops-chat-ui';

export const DIAG_BLOB_PREFIX = 'flops-diag:v1:';

/** 把 payload 对象编码成诊断 blob 字符串。 */
export function encodeDiagBlob(payload) {
  const jsonBytes = new TextEncoder().encode(JSON.stringify(payload));
  return DIAG_BLOB_PREFIX + bytesToBase64(jsonBytes);
}
