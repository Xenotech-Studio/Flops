"""
导航工具实现
"""
import json as _json
from conversation_system.store import patch_conversation_root_meta
from common.output_truncate import truncate_tool_output

# 需要从 server.py 导入 redis_client_user，这里先定义，实际使用时从外部传入
redis_client_user = None

def set_redis_client(client):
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
    from tools.registry import get_available_domains, get_tool_catalog_json

    domains = get_available_domains()
    catalog = get_tool_catalog_json(include_root=True, include_parameters=False)

    result = {
        "success": True,
        "packages": domains,
        "catalog": catalog,
        "message": f"当前有 {len(domains)} 个工具包可用（已包含完整目录结构 catalog）",
    }
    
    return truncate_tool_output(result)

async def open_tool_packages_handler(package_paths, user_id: str, conversation_id: str):
    """
    打开一个或多个工具包（累加，不关闭已有）。

    Args:
        package_paths: list[str] 工具包路径列表（例如 ['/tools/general', '/tools/planning']）
    """
    from tools.registry import TOOL_REGISTRY

    if isinstance(package_paths, str):
        package_paths = [package_paths]
    if not isinstance(package_paths, list) or not all(isinstance(p, str) for p in package_paths):
        return {"success": False, "error": "package_paths 必须是字符串列表"}

    normalized = []
    for raw in package_paths:
        p = (raw or "").strip()
        if not p:
            continue
        if p == "/tools":
            # /tools 是导航域，不作为可打开包
            continue
        if not p.startswith("/tools/"):
            return {"success": False, "error": f"无效的工具包路径: {p}（必须以 /tools/ 开头）"}
        if p not in TOOL_REGISTRY or not TOOL_REGISTRY.get(p):
            return {"success": False, "error": f"工具包不存在或为空: {p}"}
        normalized.append(p)

    if not normalized:
        return {"success": False, "error": "未提供可打开的有效工具包路径"}

    key = f"conversation:{user_id}:{conversation_id}"
    if not (redis_client_user and redis_client_user.exists(key)):
        return {"success": False, "error": "Conversation not found"}

    _raw = redis_client_user.get(key)
    conversation = _json.loads(_raw) if _raw else None
    if not isinstance(conversation, dict):
        return {"success": False, "error": "Conversation not found"}
    opened = conversation.get("opened_tool_packages") or []
    if not isinstance(opened, list):
        opened = []

    opened_set = {p.strip() for p in opened if isinstance(p, str) and p.strip()}
    # 精确添加请求的包，不级联子包：父包打开后子包只在「全部可用工具包」列表里露出简介，
    # 子包的工具须由 agent 显式 open 该子包路径后才可用（子包的系统提示也才随之注入）。
    for p in normalized:
        opened_set.add(p)

    opened_sorted = sorted(opened_set)
    patch_conversation_root_meta(redis_client_user, key, patch={"opened_tool_packages": opened_sorted})

    return truncate_tool_output(
        {
            "success": True,
            "opened_tool_packages": opened_sorted,
            "message": f"已打开 {len(normalized)} 个工具包（当前共打开 {len(opened_sorted)} 个）",
        }
    )


async def close_tool_packages_handler(package_paths, user_id: str, conversation_id: str):
    """
    关闭一个或多个工具包（从已打开集合移除）。

    Args:
        package_paths: list[str] 工具包路径列表
    """
    if isinstance(package_paths, str):
        package_paths = [package_paths]
    if not isinstance(package_paths, list) or not all(isinstance(p, str) for p in package_paths):
        return {"success": False, "error": "package_paths 必须是字符串列表"}

    normalized = []
    for raw in package_paths:
        p = (raw or "").strip()
        if not p:
            continue
        if p == "/tools":
            continue
        normalized.append(p)

    key = f"conversation:{user_id}:{conversation_id}"
    if not (redis_client_user and redis_client_user.exists(key)):
        return {"success": False, "error": "Conversation not found"}

    _raw = redis_client_user.get(key)
    conversation = _json.loads(_raw) if _raw else None
    if not isinstance(conversation, dict):
        return {"success": False, "error": "Conversation not found"}
    opened = conversation.get("opened_tool_packages") or []
    if not isinstance(opened, list):
        opened = []

    # 精确移除请求的包，不级联子包（子包由 agent 单独 open/close，互不牵连）。
    opened_set = {p for p in opened if isinstance(p, str) and p.strip()}
    for p in normalized:
        opened_set.discard(p)

    opened_sorted = sorted(opened_set)
    patch_conversation_root_meta(redis_client_user, key, patch={"opened_tool_packages": opened_sorted})

    return truncate_tool_output(
        {
            "success": True,
            "opened_tool_packages": opened_sorted,
            "message": f"已关闭 {len(normalized)} 个工具包（当前共打开 {len(opened_sorted)} 个）",
        }
    )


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
        registered = redis_client_user.smembers(devices_key) or set()
    except Exception:
        registered = set()

    def _norm(x):
        if x is None:
            return ""
        if isinstance(x, bytes):
            return x.decode("utf-8", errors="replace").strip()
        return str(x).strip()

    reg_ids = {_norm(x) for x in registered if _norm(x)}
    if reg_ids and ex_id not in reg_ids:
        return {
            "success": False,
            "error": f"执行端 {ex_id} 未在该用户下注册（或已失效）。请从运行时简报中的在线执行端列表选取 device_id。",
            "registered_device_ids_sample": sorted(reg_ids)[:20],
        }

    _raw = redis_client_user.get(key)
    conversation = _json.loads(_raw) if _raw else None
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
        "description": "向用户提一个或多个**带明确选项**的问题，让用户单选/多选做决定（前端会渲染成可点击的选项按钮）。当你确实需要用户在若干清楚的备选项里拍板、且自己不宜替他决定时使用（如方案 A/B/C、是否继续某破坏性操作的几种处理、在多个候选会话/文件里选一个）。**这是一个会阻塞、返回用户答案的普通工具**：调用后本轮会暂停等用户点选（不结束本轮），用户选完后其选择作为本工具的返回值 answers 回到你这里，你随即在**同一轮**据此继续——无需也不要新开轮次或重复提问。能合理自行假设推进的就别问；问就一次性把该问的都问清。属根级工具，无需先打开工具包。",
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
                                "description": "2~4 个备选项。",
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
