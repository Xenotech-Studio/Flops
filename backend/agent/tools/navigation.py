"""
导航工具实现
"""
import json as _json
from typing import TYPE_CHECKING, Any, Dict, Optional, Set

from agent.conversation_system.store import patch_conversation_root_meta
from agent.tools.output_truncate import truncate_tool_output

if TYPE_CHECKING:
    from infra.redis_types import SyncRedisLike

# 需要从 server.py 导入 redis_client_user，这里先定义，实际使用时从外部传入
redis_client_user: "Optional[SyncRedisLike]" = None

def set_redis_client(client: "Optional[SyncRedisLike]") -> None:
    """设置 Redis 客户端（从 server.py 传入）"""
    global redis_client_user
    redis_client_user = client

async def list_tool_packages_handler(user_id: str, conversation_id: str):
    """
    列出所有可用的工具包
    
    Returns:
        dict: 包含可用工具包列表
    """
    # 新系统：直接返回完整的「工具包目录结构」JSON
    # 旧系统：仅返回 packages 列表（路径 + name + description）
    from agent.tools.registry import get_available_domains, get_tool_catalog_json

    domains = get_available_domains()
    catalog = get_tool_catalog_json(include_root=True, include_parameters=False)

    result = {
        "success": True,
        "packages": domains,
        "catalog": catalog,
        "message": f"当前有 {len(domains)} 个工具包可用（已包含完整目录结构 catalog）",
    }
    
    return truncate_tool_output(result)

async def select_default_executor_for_current_session_handler(
    device_id: str,
    user_id: str,
    conversation_id: str,
):
    """
    将「当前对话的默认执行端」设为指定 device_id（须为该用户已注册的执行端）。
    之后在本对话中调用 local_* / install_skill_on_executor / invoke_skill_on_executor 时可省略 device_id（多机在线时仍建议显式传参）。
    """
    ex_id = str(device_id or "").strip()
    if not ex_id:
        return {"success": False, "error": "device_id 不能为空"}

    key = f"conversation:{user_id}:{conversation_id}"
    if not (redis_client_user and redis_client_user.exists(key)):
        return {"success": False, "error": "Conversation not found"}

    devices_key = f"local_executors:{user_id}"
    try:
        registered: Set[Any] = redis_client_user.smembers(devices_key) or set()
    except Exception:
        registered = set()

    def _norm(x: Any) -> str:
        if x is None:
            return ""
        if isinstance(x, bytes):
            return x.decode("utf-8", errors="replace").strip()
        return str(x).strip()

    reg_ids = {_norm(x) for x in registered if _norm(x)}
    # 别人共享给我的执行端以组合 id 出现（executor_sharing），同样可设为对话默认。
    from agent.tools.executor_sharing import compose_shared_id, list_shared_refs
    reg_ids |= {compose_shared_id(o, d) for o, d in list_shared_refs(redis_client_user, user_id)}
    if reg_ids and ex_id not in reg_ids:
        return {
            "success": False,
            "error": f"执行端 {ex_id} 未在该用户下注册（或已失效）。请从运行时简报中的在线执行端列表选取 device_id。",
            "registered_device_ids_sample": sorted(reg_ids)[:20],
        }

    _raw = redis_client_user.get(key)
    conversation: Optional[Dict[str, Any]] = _json.loads(_raw) if _raw else None
    if not isinstance(conversation, dict):
        return {"success": False, "error": "Conversation not found"}

    # 同时写新 key (session_default_device_id) 与两个旧 key 兼容旧读路径与历史数据：
    # _bound_executor_id_from_conversation / _session_default_device_id_for_prompt 都在 fallback list 里覆盖了三者。
    patch_conversation_root_meta(redis_client_user, key, patch={
        "session_default_device_id": ex_id,
        "session_default_executor_id": ex_id,
        "active_executor_id": ex_id,
    })

    return truncate_tool_output(
        {
            "success": True,
            "session_default_device_id": ex_id,
            "message": f"已设置当前对话的默认执行端为 {ex_id}",
        }
    )

# ── 工具 schema 常量（本模块 handler 的 function schema；从 tools/__init__.py 迁入）──
TOOL_OPEN_TOOL_PACKAGES = {
    "type": "function",
    "function": {
        "name": "open_tool_packages",
        "description": "打开一个或多个工具包（累加）。",
        "parameters": {
            "type": "object",
            "properties": {
                "package_paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "要打开的工具包路径列表，例如 ['/tools/general','/tools/planning']（Planning 工具包）",
                }
            },
            "required": ["package_paths"],
        },
    },
}

TOOL_CLOSE_TOOL_PACKAGES = {
    "type": "function",
    "function": {
        "name": "close_tool_packages",
        "description": "关闭一个或多个工具包。",
        "parameters": {
            "type": "object",
            "properties": {
                "package_paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "要关闭的工具包路径列表",
                }
            },
            "required": ["package_paths"],
        },
    },
}

TOOL_SELECT_DEFAULT_EXECUTOR_FOR_CURRENT_SESSION = {
    "type": "function",
    "function": {
        "name": "select_default_executor_for_current_session",
        "description": "设置「当前对话的默认执行端」（device_id）。新对话初始未选择；执行 local_*、install_skill_on_executor、invoke_skill_on_executor、list_workspace_skills_on_executor 需要目标端时，多机在线且未传 device_id 前应先调用本工具或显式传 device_id。search_skills_on_registry / list_hot_skills_on_registry / get_skill_detail_from_registry 为纯服务端查 registry，不依赖执行端。参数须为运行时简报中在线执行端的 device_id。",
        "parameters": {
            "type": "object",
            "properties": {
                "device_id": {
                    "type": "string",
                    "description": "目标执行端 device_id（与简报中「在线执行端」列表一致）。",
                }
            },
            "required": ["device_id"],
        },
    },
}

TOOL_READ_IMAGE = {
    "type": "function",
    "function": {
        "name": "read_image",
        "description": "让我（通过一个具备视觉能力的模型）查看某张图片并回答你的提问。"
        "当前对话模型看不到图片本身——消息里的图片会显示为占位文案，其中带有该图的直链（url）。"
        "把那个 url 原样传进来，并用 question 说清你想了解什么（如「图里有什么？」「这张表格第三列的数据是什么？」）。"
        "本工具单轮调用即返回文字答案；一次只看一张图，多张图分多次调用。",
        "parameters": {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "要查看的图片直链，从消息中该图的占位文案里原样复制（形如 https://xxx.myqcloud.com/...）。",
                },
                "question": {
                    "type": "string",
                    "description": "针对这张图片的自然语言提问（想了解/提取的内容）。",
                },
            },
            "required": ["url", "question"],
        },
    },
}

TOOL_ASK_USER_QUESTION = {
    "type": "function",
    "function": {
        "name": "ask_user_question",
        "description": "向用户提一个或多个**带明确选项**的问题，让用户单选/多选或自定义填写做决定（Web / Desktop / Mobile 前端会渲染成可点击的选项按钮，并为每题**自动附带「其他（可自定义）」自由文本输入框**，无需额外占一个预设选项写「其他」）。当你确实需要用户在若干清楚的备选项里拍板、且自己不宜替他决定时使用（如方案 A/B/C、是否继续某破坏性操作的几种处理、在多个真实存在的候选目录/会话/文件里选一个）。**这是一个会阻塞、返回用户答案的普通工具**：调用后本轮会暂停等用户点选或提交自定义文本（不结束本轮），用户选完或输入提交后其结果作为本工具的返回值 `answers`（每项 `answer` 可能是某预设选项 `label`，也可能是用户在「其他」里输入的自由文本）回到你这里，你随即在**同一轮**据此继续——无需也不要新开轮次或重复提问。能合理自行假设推进的就别问（不要机械弹窗）；问就一次性把该问的都问清，预设选项须基于真实信息、禁止虚构。属根级工具，无需先打开工具包。",
        "parameters": {
            "type": "object",
            "properties": {
                "questions": {
                    "type": "array",
                    "description": "1~4 个问题。每个问题含 question(问题文本)、header(≤12 字短标签)、multiSelect(是否多选)、options(2~4 个备选，每个 {label, description})。",
                    "items": {
                        "type": "object",
                        "properties": {
                            "question": {"type": "string", "description": "问题文本。"},
                            "header": {"type": "string", "description": "很短的标签（≤12 字），如「部署方案」。"},
                            "multiSelect": {"type": "boolean", "description": "是否允许多选。默认单选。"},
                            "options": {
                                "type": "array",
                                "description": "2~4 个真实清晰的备选项（最多 6 个）；前端会自动提供「其他（可自定义）」自由输入框，无需用预设项占位「其他」。",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "label": {"type": "string", "description": "选项简短文字（用户会看到并点选）。"},
                                        "description": {"type": "string", "description": "该选项的简要说明/含义/取舍。"},
                                    },
                                    "required": ["label"],
                                },
                            },
                        },
                        "required": ["question", "options"],
                    },
                }
            },
            "required": ["questions"],
        },
    },
}


# ── 本包元数据（tools.packages 发现汇总注入 registry）──
PACKAGES = [
    {
        "path": "/tools",
        "name": "工具导航",
        "description": "工具包目录与包管理（打开/关闭工具包等）；以及按当前逻辑 agent 与对话从已存记忆中检索相关片段（简易关键词匹配，不需先打开子包）。",
    },
]
