/** 管理员用户 ID 列表，与后端 config.py 的 ADMIN_USER_IDS 保持一致 */
export const ADMIN_USER_IDS = ['steven', 'hyf'];

/** 设置页修改模型 allowlist 后广播，聊天页据此重新拉取 `/api/models/config` */
export const FLOPS_MODELS_CONFIG_REFRESH_EVENT = 'flops-models-config-refresh';
