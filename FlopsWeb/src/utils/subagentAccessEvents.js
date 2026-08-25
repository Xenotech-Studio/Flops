/**
 * inbox SSE 里两条 subagent 编排事件的「转发信道」。
 *
 * 两条事件都由服务端广播到**用户级** inbox 流（见 server.py 的 _inbox_sse_broadcast_line），
 * 而 inbox 流在 ConversationList 里读；真正要干活的是 Chat（那边才有 K_user、transport.pub
 * 和当前对话的 K_conv）。两者之间本来没有数据通路，为一个纯事件转发去改 props 链不划算 ——
 * 沿用本仓已有的 window CustomEvent 做法（同 KCONV_CACHE_UPDATED_EVENT）。
 *
 * - conversation_access_request：档 B 授权解密桥。agent 想读一条它无权解的加密对话 D，
 *   服务端来问用户。Chat 弹授权卡，用户点允许后解 D 的 K_conv 包成 wire 上送。
 * - subagent_child_spawned：eager-mint 提示。服务端刚 spawn 一条加密子对话，客户端趁手里
 *   有父对话 K_conv，立刻把它 mint 成 direct（后台静默）。
 */

export const CONVERSATION_ACCESS_REQUEST_EVENT = 'flops-conversation-access-request';
export const SUBAGENT_CHILD_SPAWNED_EVENT = 'flops-subagent-child-spawned';
// list_conversations 触发的「批量标题解密授权」：agent 想看 N 个加密对话的标题以便定位，
// 服务端来问用户。Chat 弹批量授权卡，用户点允许后用 K_user 逐个解出标题打包上送。
export const CONVERSATION_TITLES_REQUEST_EVENT = 'flops-conversation-titles-request';
