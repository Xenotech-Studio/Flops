/**
 * 给会话列表 / 项目页 / 文件夹页等"列表展示对话"的组件用：把每条 encrypted
 * conv 的 title_ciphertext 用本机 K_user 派 K_conv 解出 plain title 写回 c.title。
 *
 * server 端列表接口（/api/conversations 及变体）会在每条 conv 上带：
 *   - encrypted: bool
 *   - title_ciphertext: base64 (空时 falsy)
 *   - k_conv_blob: base64
 * 三件套缺一就走"原 sentinel 显示"路径，不抛错。
 *
 * S9 加密子对话（subagent spawn 出来的那种）没有自己的 k_conv_blob —— K_conv 存在**父对话
 * meta 的加密字段**里，只有打开过父对话才会进 K_conv 缓存。这里解不开时不再静默留 sentinel，
 * 而是打上 `locked_reason: 'need_parent'`，让侧栏渲染成「锁着 + 说明要先打开父对话」，
 * 否则用户只看到一行 [encrypted title]，既不知道为什么、也不知道怎么办。
 *
 * 失败一律保持原 c.title（sentinel），不替换；K_user 缺时直接 noop 返原列表。
 * 复用 module-level K_conv cache，多次刷新不重派。
 */

// K_conv 派生 / cache / AES primitive 已搬到 chat-ui;userSystem 只剩 K_user 域。
import {
  deriveKConvFromBlob,
  getCachedKConv,
  setCachedKConv,
  isParentMetaChildConv,
  base64ToBytes,
  aesGcmDecrypt,
} from '../flops-chat-ui/crypto/index.js';

export function decryptConvListTitles(list) {
  if (!Array.isArray(list) || list.length === 0) return list;
  let kUserBytes = null;
  try {
    const kUserStr = window.localStorage?.getItem('flops_kUser');
    if (kUserStr) kUserBytes = base64ToBytes(kUserStr);
  } catch { /* noop */ }
  if (!kUserBytes) return list;
  return list.map((c) => {
    if (!c || !c.encrypted || !c.title_ciphertext) return c;
    let kConv = getCachedKConv(c.id);
    if (!kConv && c.k_conv_blob) {
      try {
        kConv = deriveKConvFromBlob(c.k_conv_blob, kUserBytes);
        setCachedKConv(c.id, kConv);
      } catch { return c; }
    }
    if (!kConv) {
      // S9 加密子对话：K_conv 在父对话 meta 里，父对话没打开过就没这把钥匙。
      // 标出来让 UI 说清楚「要先打开父对话」，别只丢个 [encrypted title] 给用户。
      return isParentMetaChildConv(c) ? { ...c, locked_reason: 'need_parent' } : c;
    }
    try {
      const pt = aesGcmDecrypt(base64ToBytes(c.title_ciphertext), kConv);
      // 解开了就把锁标清掉：父对话刚被打开、本轮重解走的就是这条
      return { ...c, title: JSON.parse(new TextDecoder().decode(pt)), locked_reason: null };
    } catch { return c; }
  });
}

/**
 * 「K_conv 缓存里多了新钥匙」的广播。
 *
 * S9 加密子对话的钥匙是打开父对话时顺带解出来的，而侧栏列表早就渲染好了 ——
 * 它手里那几条子会话仍是 locked_reason:'need_parent'。列表数据本身没变（服务端返回
 * 一个字节都没动），所以指纹比对不会触发重渲染，必须显式推一把。
 *
 * 用 window 事件而不是把状态提到公共父组件：ConversationList 和 Chat 之间本来没有
 * 这条数据通路，为一个纯缓存副作用去改 props 链不划算。
 */
export const KCONV_CACHE_UPDATED_EVENT = 'flops-kconv-cache-updated';

export function notifyKConvCacheUpdated(count) {
  try {
    window.dispatchEvent(
      new CustomEvent(KCONV_CACHE_UPDATED_EVENT, { detail: { count: Number(count) || 0 } }),
    );
  } catch { /* SSR / 无 window 环境静默 */ }
}
