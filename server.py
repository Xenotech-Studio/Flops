from fastapi import FastAPI, HTTPException, UploadFile, File, Form, Path, Header, Depends
from fastapi.responses import PlainTextResponse, StreamingResponse
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from fastapi.middleware.cors import CORSMiddleware
from redis import Redis
import json
from datetime import datetime
import uuid
import time
import os
import asyncio
import logging
from utils.cos_upload import file_to_url
import litellm

# 导入工具系统
from tools.registry import register_tool, get_tools_for_domain, get_tool_handler, get_available_domains, TOOL_REGISTRY
from tools.navigation import set_redis_client, list_tool_packages_handler, enter_tool_package_handler, exit_tool_package_handler
from tools.general.tools import get_current_time_handler, get_moon_phase_handler
from tools.flowtask.tools import get_tasks_handler

# 配置日志
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S'
)
logger = logging.getLogger(__name__)

def get_time_offset(start_time):
    """获取相对于开始时间的偏移量（秒），格式化为字符串"""
    offset = time.time() - start_time
    return f"+{offset:.3f}s"

# -------------------- Tool System --------------------
# 最大执行步骤数
MAX_STEPS = 10

# 初始化工具注册表
def init_tool_registry():
    """初始化工具注册表，注册所有工具"""
    
    # 设置 Redis 客户端（用于导航工具）
    # 注意：这里先设置 None，在 redis_client_user 初始化后再设置
    # 实际设置在 redis_client_user 初始化后调用 set_redis_client(redis_client_user)
    
    # 注册导航工具（/tools 路径）
    register_tool(
        "/tools",
        "list_tool_packages",
        {
            "type": "function",
            "function": {
                "name": "list_tool_packages",
                "description": "列出所有可用的工具包。每个工具包包含一组相关的工具。执行此工具可以查看有哪些工具包可用。",
                "parameters": {
                    "type": "object",
                    "properties": {},
                    "required": []
                }
            }
        },
        list_tool_packages_handler
    )
    
    # 注册进入工具包工具（/tools 路径）
    register_tool(
        "/tools",
        "enter_tool_package",
        {
            "type": "function",
            "function": {
                "name": "enter_tool_package",
                "description": "进入某个工具包。执行此工具将使得下一次任务循环展开该工具包下的所有工具。需要先调用 list_tool_packages 查看可用工具包。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "package_path": {
                            "type": "string",
                            "description": "工具包路径，例如：'/tools/flowtask' 或 '/tools/general'。必须是 list_tool_packages 返回的路径之一。"
                        }
                    },
                    "required": ["package_path"]
                }
            }
        },
        enter_tool_package_handler
    )
    
    # 注册退出工具包工具（子路径，如 /tools/flowtask）
    # 这个工具会在所有子路径中注册
    exit_tool_def = {
        "type": "function",
        "function": {
            "name": "exit_tool_package",
            "description": "退出当前工具包，返回到工具导航界面。执行此工具将会使得下次任务循环退回到更general的索引性工具，以便你展开其他的工具包。",
            "parameters": {
                "type": "object",
                "properties": {},
                "required": []
            }
        }
    }
    
    # 注册通用工具（/tools/general 路径）
    register_tool(
        "/tools/general",
        "get_current_time",
        {
            "type": "function",
            "function": {
                "name": "get_current_time",
                "description": "获取当前时间，返回ISO格式的时间字符串（例如：2025-11-30T03:13:54.123456）。如果需要日期信息，可以从时间字符串中提取：年份是前4位数字（2025），月份是第6-7位数字（11），日期是第9-10位数字（30）。",
                "parameters": {
                    "type": "object",
                    "properties": {},
                    "required": []
                }
            }
        },
        get_current_time_handler
    )
    
    register_tool(
        "/tools/general",
        "get_moon_phase",
        {
            "type": "function",
            "function": {
                "name": "get_moon_phase",
                "description": "根据日期获取月相信息。需要提供年、月、日三个参数。如果需要获取今天的月相，应该先调用get_current_time工具获取当前时间，然后从时间字符串中提取年、月、日三个数字（例如：2025-11-30T03:17:25 中提取 year=2025, month=11, day=30）。返回月相名称（新月、上弦月、满月、下弦月等）和月相百分比（0-100，0表示新月，50表示满月）。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "year": {
                            "type": "integer",
                            "description": "年份，例如：2025"
                        },
                        "month": {
                            "type": "integer",
                            "description": "月份，范围1-12，例如：11"
                        },
                        "day": {
                            "type": "integer",
                            "description": "日期，范围1-31，例如：30"
                        }
                    },
                    "required": ["year", "month", "day"]
                }
            }
        },
        get_moon_phase_handler
    )
    
    # 在所有子路径注册退出工具
    # 注意：FlowTask 工具会在后续注册时添加退出工具
    # 这里先为 general 路径注册
    register_tool("/tools/general", "exit_tool_package", exit_tool_def, exit_tool_package_handler)
    
    # 注册 FlowTask 工具（/tools/flowtask 路径）
    register_tool(
        "/tools/flowtask",
        "get_tasks",
        {
            "type": "function",
            "function": {
                "name": "get_tasks",
                "description": "获取当前用户的任务列表。默认返回当前用户的所有任务（包括所有项目中的任务）。支持按日期和完成状态过滤。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "year": {
                            "type": "integer",
                            "description": "年份（可选），用于按日期过滤任务。如果指定了 year，可以进一步指定 month 和 day。"
                        },
                        "month": {
                            "type": "integer",
                            "description": "月份 1-12（可选），必须与 year 一起使用。如果指定了 month，可以进一步指定 day。"
                        },
                        "day": {
                            "type": "integer",
                            "description": "日期 1-31（可选），必须与 month 和 year 一起使用。"
                        },
                        "done": {
                            "type": "boolean",
                            "description": "完成状态（可选）。True 表示只返回已完成的任务，False 表示只返回未完成的任务，不指定则返回所有任务。"
                        },
                        "date_field": {
                            "type": "string",
                            "description": "用于过滤的日期字段（可选，默认 'createddatetime'）。重要提示：如果要查询任务的截止日期，应使用 'enddatetime'；如果要查询任务的创建时间，使用 'createddatetime'；如果要查询任务的开始时间，使用 'startdatetime'。可选值：'createddatetime'（创建时间）、'startdatetime'（开始时间）、'enddatetime'（截止时间/到期时间，常用于查询今天或未来的任务）、'lastediteddatetime'（最后编辑时间）。",
                            "enum": ["createddatetime", "startdatetime", "enddatetime", "lastediteddatetime"]
                        }
                    },
                    "required": []
                }
            }
        },
        get_tasks_handler
    )
    
    # 为 FlowTask 路径注册退出工具
    register_tool("/tools/flowtask", "exit_tool_package", exit_tool_def, exit_tool_package_handler)

# 初始化工具注册表
init_tool_registry()


async def execute_tool(tool_call, current_domain: str, user_id: str, conversation_id: str):
    """
    执行工具调用（异步版本，避免阻塞事件循环）
    
    Args:
        tool_call: litellm工具调用对象，包含name和arguments
        current_domain: 当前工具路径，如 "/tools" 或 "/tools/flowtask"
        user_id: 用户ID（用于导航工具）
        conversation_id: 对话ID（用于导航工具）
        
    Returns:
        dict: 工具执行结果
    """
    function_name = tool_call.function.name
    arguments = json.loads(tool_call.function.arguments) if isinstance(tool_call.function.arguments, str) else tool_call.function.arguments
    
    logger.info(f"执行工具: {function_name}, 参数: {arguments}, 当前路径: {current_domain}")
    
    # 从注册表获取工具处理函数
    handler = get_tool_handler(current_domain, function_name)
    
    if handler:
        # 调用工具处理函数
        try:
            # 根据工具类型传递参数
            if function_name in ["list_tool_packages"]:
                result = await handler(user_id, conversation_id)
            elif function_name == "enter_tool_package":
                package_path = arguments.get("package_path") if isinstance(arguments, dict) else arguments
                result = await handler(package_path, user_id, conversation_id)
            elif function_name == "exit_tool_package":
                result = await handler(user_id, conversation_id)
            elif function_name == "get_current_time":
                result = await handler()
            elif function_name == "get_moon_phase":
                if isinstance(arguments, dict):
                    year = arguments.get("year")
                    month = arguments.get("month")
                    day = arguments.get("day")
                    try:
                        year = int(year) if year is not None else None
                        month = int(month) if month is not None else None
                        day = int(day) if day is not None else None
                    except (ValueError, TypeError):
                        year = month = day = None
                else:
                    year = month = day = None
                result = await handler(year, month, day)
            elif function_name == "get_tasks":
                # FlowTask 工具需要 user_id 和 access_token
                access_token = get_user_access_token(user_id)
                if not access_token:
                    return {
                        "success": False,
                        "error": "无法获取用户的访问令牌，请确保用户已登录 FlowTask"
                    }
                
                # 提取参数
                if isinstance(arguments, dict):
                    year = arguments.get("year")
                    month = arguments.get("month")
                    day = arguments.get("day")
                    done = arguments.get("done")
                    date_field = arguments.get("date_field", "createddatetime")
                    
                    # 类型转换
                    try:
                        year = int(year) if year is not None else None
                        month = int(month) if month is not None else None
                        day = int(day) if day is not None else None
                        if done is not None:
                            done = bool(done)
                    except (ValueError, TypeError) as e:
                        logger.warning(f"参数类型转换失败: {e}")
                    
                    result = await handler(
                        user_id=user_id,
                        access_token=access_token,
                        year=year,
                        month=month,
                        day=day,
                        done=done,
                        date_field=date_field
                    )
                else:
                    result = await handler(user_id=user_id, access_token=access_token)
            else:
                # 其他工具直接调用 handler，传递 arguments
                if isinstance(arguments, dict):
                    result = await handler(**arguments)
                else:
                    result = await handler(arguments)
            
            logger.info(f"工具执行成功: {function_name}, 结果: {result}")
            return result
        except Exception as e:
            logger.error(f"工具执行出错: {function_name}, 错误: {e}")
            import traceback
            traceback.print_exc()
            return {
                "success": False,
                "error": f"工具执行出错: {str(e)}"
            }
    else:
        result = {
            "success": False,
            "error": f"未知的工具: {function_name} (在路径 {current_domain} 下)"
        }
        logger.warning(f"工具执行失败: {function_name}, 错误: {result['error']}")
        return result

# 导入配置
try:
    from config import LITELLM_OPENROUTER_API_KEY, LITELLM_MODEL
except ImportError:
    # 如果 config.py 不存在，使用环境变量作为后备
    LITELLM_OPENROUTER_API_KEY = os.getenv("LITELLM_OPENROUTER_API_KEY", "")
    LITELLM_MODEL = os.getenv("LITELLM_MODEL", "deepseek/deepseek-chat")

# uvicorn server:app --host 0.0.0.0 --port 8300 --reload

app = FastAPI()

# 配置 CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # 在生产环境中应该限制具体域名
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# 配置 litellm
if LITELLM_OPENROUTER_API_KEY:
    os.environ["LITELLM_OPENROUTER_API_KEY"] = LITELLM_OPENROUTER_API_KEY
    os.environ["OPENROUTER_API_KEY"] = LITELLM_OPENROUTER_API_KEY  # 有些版本可能需要这个
else:
    print("⚠️ 警告: LITELLM_OPENROUTER_API_KEY 未设置")
    print("   请检查 config.py 文件或设置环境变量 LITELLM_OPENROUTER_API_KEY")

# 连接到 Redis 数据库
# redis_client (db=21): 存储云盘文件/文件夹等业务数据
# redis_client_user (db=7): 存储用户相关数据（用户信息、访问令牌）
# 使用连接池提高性能
redis_client = Redis(
    host='localhost', 
    port=6379, 
    db=21,
    decode_responses=False,  # 保持bytes格式，避免重复编码
    socket_connect_timeout=5,
    socket_timeout=5,
    retry_on_timeout=True,
    health_check_interval=30
)
redis_client_user = Redis(
    host='localhost', 
    port=6379, 
    db=7,
    decode_responses=False,
    socket_connect_timeout=5,
    socket_timeout=5,
    retry_on_timeout=True,
    health_check_interval=30
)

# 设置导航工具的 Redis 客户端
set_redis_client(redis_client_user)

def get_user_access_token(user_id: str) -> str:
    """
    从 Redis 获取用户的一个有效 access_token（用于调用 FlowTaskServer）
    
    Args:
        user_id: 用户ID
    
    Returns:
        str: access_token，如果找不到则返回 None
    """
    # 查找用户的所有 access_token
    all_token_keys = redis_client_user.keys(f"access_token:{user_id}:*")
    if not all_token_keys:
        return None
    
    # 返回第一个有效的 token
    for token_key in all_token_keys:
        if redis_client_user.exists(token_key):
            # 提取 token（格式：access_token:{user_id}:{token}）
            token = token_key.decode('utf-8').split(":")[-1]
            return token
    
    return None


# -------------------- 文件上传接口 --------------------
@app.post("/api/file_to_url")
async def upload_file(file: UploadFile = File(...), folder: str = Form("")):
    """
    上传文件到云存储：
      - 接收文件和可选的文件夹名称
      - 调用 file_to_url 上传文件
      - 返回 JSON 格式的 {"url": "上传后的文件 URL"}
    """
    result_url = file_to_url(file, folder_name=folder)
    return {"url": result_url}


# -------------------- User APIs --------------------
# Redis 结构说明（与用户相关）：
# - 键：user:{user_id} -> JSON 用户对象
# - 键：user_deleted:{user_id} -> JSON（被删除用户的快照）
# - 键：access_token:{user_id}:{token} -> String deviceName（并设置TTL=30天）
#
# 访问控制：
# - 绝大多数按 user_id 查询的场景需要 access_token 校验；
# - 超级命令 super_command == "just do it" 可跳过校验用于管理/初始化。

visitor_userinfo_keys = ["id", "nickname", "avatarUrl"]
self_userinfo_keys_mask = ["password"]

@app.get("/api/users")
async def get_users(super_command: str = None):
    """Retrieve all users from Redis. not commonly used."""
    if super_command == "just do it":
        # 如果是超级命令，返回所有用户信息
        users = []
        for key in redis_client_user.keys("user:*"):
            user_info = json.loads(redis_client_user.get(key))
            users.append(user_info)
    else:
        # 否则只返回部分用户信息
        users = []
        for key in redis_client_user.keys("user:*"):
            user_info = json.loads(redis_client_user.get(key))
            processed_user_info = {k: v for k, v in user_info.items() if k in visitor_userinfo_keys}
            users.append(processed_user_info)
    return users

@app.get("/api/user/{user_id}")
async def get_user(user_id: str, access_token: str = None):
    """Retrieve a single user by ID"""
    key = f"user:{user_id}"
    if not redis_client_user.exists(key):
        raise HTTPException(status_code=404, detail="User not found")
    
    userInfo = json.loads(redis_client_user.get(key))
    is_self = False
    
    # 检查 access token 是否存在
    if access_token:
        authed, device_name = check_access_token(access_token, user_id)
        if not authed:
            raise HTTPException(status_code=403, detail="Invalid access token")
        # 如果有 access token，返回完整用户信息
        is_self = True

    processedUserInfo = {}
    
    if not is_self:
        # 如果不是访问自己的用户信息，则只返回部分信息
        processedUserInfo = {k: v for k, v in userInfo.items() if k in visitor_userinfo_keys}
    else:
        # 如果是访问自己的用户信息，则返回完整信息，但按照mask隐藏部分字段
        processedUserInfo = {k: v for k, v in userInfo.items() if k not in self_userinfo_keys_mask}
    
    return processedUserInfo

@app.post("/api/user")
async def update_or_create_user(user_data: dict):
    """Add or update a user in Redis"""
    user_id = user_data.get("id")
    if not user_id:
        raise HTTPException(status_code=400, detail="User ID is required")
    key = f"user:{user_id}"
    if redis_client_user.exists(key):
        # 更新用户信息
        existing_user = json.loads(redis_client_user.get(key))
        existing_user.update(user_data)
        redis_client_user.set(key, json.dumps(existing_user))
        return {"message": "User updated successfully", "user": existing_user}
    else:
        # 添加新用户
        redis_client_user.set(key, json.dumps(user_data))
        return {"message": "User added successfully", "user": user_data}

@app.post("/api/delete_user")
async def delete_user(user_data: dict):
    """Delete a user by ID"""
    user_id = user_data.get("id")
    if not user_id:
        raise HTTPException(status_code=400, detail="User ID is required")
    key = f"user:{user_id}"
    if not redis_client_user.exists(key):
        raise HTTPException(status_code=404, detail="User not found")
    redis_client_user.delete(key)

    # 备份已删除用户数据至 deleted_user 表
    deleted_key = f"user_deleted:{user_id}"
    redis_client_user.set(deleted_key, json.dumps(user_data))

    return {"message": f"User {user_id} deleted successfully"}

@app.post("/api/change_user_password")
async def change_user_password(change_request: dict):
    """Change a user's password"""
    user_id = change_request.get("id")
    if not user_id:
        raise HTTPException(status_code=400, detail="User ID is required")
    key = f"user:{user_id}"
    if not redis_client_user.exists(key):
        raise HTTPException(status_code=404, detail="User not found")
    user = json.loads(redis_client_user.get(key))
    new_password = change_request.get("password")
    old_password = change_request.get("old_password")
    super_command = change_request.get("super_command")
    
    if not new_password:
        raise HTTPException(status_code=400, detail="New password is required")
    if not old_password:
        raise HTTPException(status_code=400, detail="Old password is required")

    # 如果原本user数据有password字段，则验证旧密码 (可以用 super command 跳过)
    if "password" in user and user["password"] != old_password and super_command != "just do it":
        raise HTTPException(status_code=400, detail="Old password is incorrect")

    user["password"] = new_password
    redis_client_user.set(key, json.dumps(user))

    user_hidding_password = user.copy()
    user_hidding_password.pop("password", None)
    return {"message": "Password changed successfully", "user": user_hidding_password}

@app.post("/api/login")
async def login(login_request: dict):
    """User login"""
    user_id = login_request.get("id")
    if not user_id:
        raise HTTPException(status_code=400, detail="User ID is required")
    key = f"user:{user_id}"
    if not redis_client_user.exists(key):
        raise HTTPException(status_code=404, detail="User not found")
    user = json.loads(redis_client_user.get(key))
    password = login_request.get("password")
    if not password:
        raise HTTPException(status_code=400, detail="Password is required")
    
    # 验证密码
    if "password" in user and user["password"] != password:
        raise HTTPException(status_code=400, detail="Incorrect password")

    # 获取 Device Name (尽量确保 Device Name 独特)
    device_name = login_request.get("device_name", "Unknown Device")

    # 检查是否有 access token 对应该设备
    existing_token = None
    all_tokens_records = redis_client_user.keys(f"access_token:{user_id}:*")
    for token_key in all_tokens_records:
        if redis_client_user.get(token_key).decode('utf-8') == device_name:
            # 如果找到匹配的 access token，直接返回
            existing_token = token_key.decode('utf-8').split(":")[-1]
            # 刷新 access token 的有效期
            redis_client_user.expire(token_key, 30 * 24 * 60 * 60)  # 设置有效期为 30 天

    # 如果没有找到匹配的 access token，则创建一个新的
    if not existing_token:
        # 创建 access token 用 uuid
        new_access_token = uuid.uuid4().hex
        new_access_token_key = f"access_token:{user_id}:{new_access_token}"
        # 设置 access token 有效期为 30 天
        redis_client_user.set(new_access_token_key, device_name, ex=30 * 24 * 60 * 60)
        existing_token = new_access_token

    return {"message": "Login successful", "user": user, "access_token": existing_token}

def check_access_token(token: str, user_id: str):
    """Check if the access token is valid for the user."""
    key = f"access_token:{user_id}:{token}"
    if not redis_client_user.exists(key):
        return False, ""
    return True, redis_client_user.get(key).decode('utf-8')

def get_user_id_from_token(token: str) -> str | None:
    """从token获取user_id（通过遍历所有access_token键）"""
    # 遍历所有access_token键，查找匹配的token
    all_token_keys = redis_client_user.keys("access_token:*")
    for token_key in all_token_keys:
        key_parts = token_key.decode('utf-8').split(":")
        if len(key_parts) >= 3 and key_parts[-1] == token:
            # 格式：access_token:{user_id}:{token}
            user_id = key_parts[1]
            # 验证token是否有效
            if redis_client_user.exists(token_key):
                return user_id
    return None

async def get_current_user_id(authorization: str = Header(None)) -> str:
    """从请求头获取当前用户ID（用于需要认证的API）"""
    if not authorization:
        raise HTTPException(status_code=401, detail="Authorization header is required")
    
    # 提取Bearer token
    if not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Invalid authorization format")
    
    token = authorization[7:]  # 移除 "Bearer " 前缀
    
    # 从token获取user_id
    user_id = get_user_id_from_token(token)
    if not user_id:
        raise HTTPException(status_code=403, detail="Invalid access token")
    
    return user_id

@app.get("/api/validate_login")
async def validate_login(user_id: str, access_token: str):
    """Validate user login with access token"""
    if not user_id or not access_token:
        raise HTTPException(status_code=400, detail="User ID and access token are required")
    
    authed, device_name = check_access_token(access_token, user_id)
    if not authed:
        raise HTTPException(status_code=403, detail="Invalid access token")

    #更新 access token 的有效期
    token_key = f"access_token:{user_id}:{access_token}"
    redis_client_user.expire(token_key, 30 * 24 * 60 * 60)  # 设置有效期为 30 天

    # 获取用户信息
    key = f"user:{user_id}"
    if not redis_client_user.exists(key):
        raise HTTPException(status_code=404, detail="User not found")
    
    user = json.loads(redis_client_user.get(key))
    return {"message": "Login validated successfully", "user": user, "device_name": device_name}

@app.post("/api/logout")
async def logout(logout_request: dict):
    """Logout user from a specific device"""
    user_id = logout_request.get("id")
    if not user_id:
        raise HTTPException(status_code=400, detail="User ID is required")
    key = f"user:{user_id}"
    if not redis_client_user.exists(key):
        raise HTTPException(status_code=404, detail="User not found")

    # 检查权限
    access_token = logout_request.get("access_token")
    if not access_token:
        raise HTTPException(status_code=400, detail="Access token is required")
    authed, device_name = check_access_token(access_token, user_id)

    if not authed:
        raise HTTPException(status_code=403, detail="Invalid access token")

    # 删除对应的 access token
    token_key = f"access_token:{user_id}:{access_token}"
    if redis_client_user.exists(token_key):
        redis_client_user.delete(token_key)
        print(f"User {user_id} logged out from device {device_name}.")
        return {"message": "Logged out successfully"}
    
    raise HTTPException(status_code=404, detail="Access token not found")

@app.post("/api/logout_all_devices")
async def logout_all_devices(logout_request: dict):
    """Logout user from all devices"""
    user_id = logout_request.get("id")
    if not user_id:
        raise HTTPException(status_code=400, detail="User ID is required")
    key = f"user:{user_id}"
    if not redis_client_user.exists(key):
        raise HTTPException(status_code=404, detail="User not found")

    # 检查权限
    access_token = logout_request.get("access_token")
    if not access_token:
        raise HTTPException(status_code=400, detail="Access token is required")
    authed, device_name = check_access_token(access_token, user_id)

    if not authed:
        raise HTTPException(status_code=403, detail="Invalid access token")

    # 删除所有 access token
    all_tokens_records = redis_client_user.keys(f"access_token:{user_id}:*")
    for token_key in all_tokens_records:
        redis_client_user.delete(token_key)

    print(f"User {user_id} logged out all devices (from device {device_name}).")

    return {"message": "Logged out from all devices successfully"}

# -------------------- Admin APIs --------------------
@app.get("/api/admin/users")
async def get_all_users(
    filter_column: str = None,
    filter_value: str = None,
    user_id: str = Depends(get_current_user_id)
):
    """管理员接口：获取所有用户列表（仅限 steven），支持筛选"""
    # 检查用户是否是管理员
    key = f"user:{user_id}"
    if not redis_client_user.exists(key):
        raise HTTPException(status_code=404, detail="User not found")
    user = json.loads(redis_client_user.get(key))
    if user.get("id") != "steven":
        raise HTTPException(status_code=403, detail="Access denied. Admin only.")
    
    # 返回所有用户信息（隐藏密码）
    users = []
    for key in redis_client_user.keys("user:*"):
        user_info = json.loads(redis_client_user.get(key))
        # 隐藏密码字段
        user_info_hidden = {k: v for k, v in user_info.items() if k not in self_userinfo_keys_mask}
        users.append(user_info_hidden)
    
    # 应用筛选
    if filter_column and filter_value:
        users = [
            u for u in users
            if str(u.get(filter_column, "")).lower().find(str(filter_value).lower()) != -1
        ]
    
    return users

@app.get("/api/admin/conversations")
async def get_all_conversations(
    filter_column: str = None,
    filter_value: str = None,
    user_id: str = Depends(get_current_user_id)
):
    """管理员接口：获取所有用户的对话列表（仅限 steven），支持筛选"""
    # 检查用户是否是管理员
    key = f"user:{user_id}"
    if not redis_client_user.exists(key):
        raise HTTPException(status_code=404, detail="User not found")
    user = json.loads(redis_client_user.get(key))
    if user.get("id") != "steven":
        raise HTTPException(status_code=403, detail="Access denied. Admin only.")
    
    # 获取所有对话
    all_conversations = []
    # 遍历所有 conversation 键
    for key in redis_client_user.keys("conversation:*"):
        if redis_client_user.exists(key):
            conv_data = json.loads(redis_client_user.get(key))
            # 只返回对话基本信息，不包括完整消息列表
            all_conversations.append({
                "id": conv_data["id"],
                "user_id": conv_data["user_id"],
                "title": conv_data["title"],
                "created_at": conv_data["created_at"],
                "updated_at": conv_data["updated_at"],
                "message_count": len(conv_data.get("messages", []))
            })
    
    # 应用筛选
    if filter_column and filter_value:
        all_conversations = [
            conv for conv in all_conversations
            if str(conv.get(filter_column, "")).lower().find(str(filter_value).lower()) != -1
        ]
    
    # 按更新时间倒序排序
    all_conversations.sort(key=lambda x: x["updated_at"], reverse=True)
    return all_conversations

@app.get("/api/admin/column-widths")
async def get_column_widths(user_id: str = Depends(get_current_user_id)):
    """获取用户的列宽设置（仅限 steven）"""
    # 检查用户是否是管理员
    key = f"user:{user_id}"
    if not redis_client_user.exists(key):
        raise HTTPException(status_code=404, detail="User not found")
    user = json.loads(redis_client_user.get(key))
    if user.get("id") != "steven":
        raise HTTPException(status_code=403, detail="Access denied. Admin only.")
    
    # 从 Redis 获取列宽设置
    column_widths_key = f"admin_column_widths:{user_id}"
    if redis_client_user.exists(column_widths_key):
        column_widths_data = redis_client_user.get(column_widths_key)
        return json.loads(column_widths_data)
    else:
        return {}

@app.post("/api/admin/column-widths")
async def save_column_widths(column_widths: dict, user_id: str = Depends(get_current_user_id)):
    """保存用户的列宽设置（仅限 steven）"""
    # 检查用户是否是管理员
    key = f"user:{user_id}"
    if not redis_client_user.exists(key):
        raise HTTPException(status_code=404, detail="User not found")
    user = json.loads(redis_client_user.get(key))
    if user.get("id") != "steven":
        raise HTTPException(status_code=403, detail="Access denied. Admin only.")
    
    # 保存列宽设置到 Redis
    column_widths_key = f"admin_column_widths:{user_id}"
    redis_client_user.set(column_widths_key, json.dumps(column_widths))
    
    return {"message": "Column widths saved successfully", "column_widths": column_widths}

@app.get("/api/admin/messages")
async def get_all_messages(
    filter_column: str = None,
    filter_value: str = None,
    user_id: str = Depends(get_current_user_id)
):
    """管理员接口：获取所有消息列表（仅限 steven），支持筛选"""
    # 检查用户是否是管理员
    key = f"user:{user_id}"
    if not redis_client_user.exists(key):
        raise HTTPException(status_code=404, detail="User not found")
    user = json.loads(redis_client_user.get(key))
    if user.get("id") != "steven":
        raise HTTPException(status_code=403, detail="Access denied. Admin only.")
    
    # 获取所有消息
    all_messages = []
    # 遍历所有 conversation 键
    for key in redis_client_user.keys("conversation:*"):
        if redis_client_user.exists(key):
            conv_data = json.loads(redis_client_user.get(key))
            conversation_id = conv_data.get("id")
            user_id_conv = conv_data.get("user_id")
            messages = conv_data.get("messages", [])
            
            # 为每条消息添加对话ID和用户ID
            for index, msg in enumerate(messages):
                message_item = {
                    "id": f"{conversation_id}-{index}",
                    "conversation_id": conversation_id,
                    "user_id": user_id_conv,
                    "index": index,
                    "role": msg.get("role", ""),
                    "content": msg.get("content", ""),
                    "tool_calls": msg.get("tool_calls"),
                }
                all_messages.append(message_item)
    
    # 应用筛选
    if filter_column and filter_value:
        all_messages = [
            msg for msg in all_messages
            if str(msg.get(filter_column, "")).lower().find(str(filter_value).lower()) != -1
        ]
    
    # 按对话ID和索引排序
    all_messages.sort(key=lambda x: (x["conversation_id"], x["index"]))
    return all_messages

# -------------------- Chatbot APIs --------------------
# Redis 结构说明（对话相关，使用 redis_client_user，db=7）：
# - 键：conversation:{user_id}:{conversation_id} -> JSON 对话对象
#   {
#     "id": "conversation_id",
#     "user_id": "user_id",
#     "title": "对话标题",
#     "created_at": "2024-01-01T00:00:00",
#     "updated_at": "2024-01-01T00:00:00",
#     "messages": [
#       {"role": "user", "content": "用户消息"},
#       {"role": "assistant", "content": "助手回复"}
#     ]
#   }
# - 键：conversations:{user_id} -> Set 对话ID列表

@app.post("/api/conversations")
async def create_conversation(user_id: str = Depends(get_current_user_id)):
    """创建新对话"""
    conversation_id = uuid.uuid4().hex
    now = datetime.now().isoformat()
    
    conversation = {
        "id": conversation_id,
        "user_id": user_id,
        "title": "新对话",
        "created_at": now,
        "updated_at": now,
        "messages": []
    }
    
    # 保存对话
    key = f"conversation:{user_id}:{conversation_id}"
    redis_client_user.set(key, json.dumps(conversation))
    
    # 添加到用户对话列表
    conversations_key = f"conversations:{user_id}"
    redis_client_user.sadd(conversations_key, conversation_id)
    
    return conversation

@app.get("/api/conversations")
async def get_conversations(user_id: str = Depends(get_current_user_id)):
    """获取用户的所有对话列表"""
    conversations_key = f"conversations:{user_id}"
    conversation_ids = redis_client_user.smembers(conversations_key)
    
    conversations = []
    for conv_id in conversation_ids:
        conv_id = conv_id.decode('utf-8') if isinstance(conv_id, bytes) else conv_id
        key = f"conversation:{user_id}:{conv_id}"
        if redis_client_user.exists(key):
            conv_data = json.loads(redis_client_user.get(key))
            # 只返回对话基本信息，不包括完整消息列表
            conversations.append({
                "id": conv_data["id"],
                "user_id": conv_data["user_id"],
                "title": conv_data["title"],
                "created_at": conv_data["created_at"],
                "updated_at": conv_data["updated_at"],
                "message_count": len(conv_data.get("messages", []))
            })
    
    # 按更新时间倒序排序
    conversations.sort(key=lambda x: x["updated_at"], reverse=True)
    return conversations

@app.get("/api/conversations/{conversation_id}")
async def get_conversation(conversation_id: str, user_id: str = Depends(get_current_user_id)):
    """获取单个对话的完整信息"""
    key = f"conversation:{user_id}:{conversation_id}"
    if not redis_client_user.exists(key):
        raise HTTPException(status_code=404, detail="Conversation not found")
    
    conversation = json.loads(redis_client_user.get(key))
    return conversation

@app.post("/api/conversations/{conversation_id}/chat")
async def chat_stream(conversation_id: str, request: dict, user_id: str = Depends(get_current_user_id)):
    """流式对话接口（SSE），支持工具调用"""
    request_id = uuid.uuid4().hex[:8]
    request_start_time = time.time()
    logger.info(f"[{request_id}] {get_time_offset(request_start_time)} ========== 收到聊天请求 ==========")
    logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 用户ID: {user_id}, 对话ID: {conversation_id}")
    
    message = request.get("message", "").strip()
    if not message:
        logger.warning(f"[{request_id}] {get_time_offset(request_start_time)} 消息为空，返回400错误")
        raise HTTPException(status_code=400, detail="Message is required")
    
    logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 用户消息: {message[:100]}{'...' if len(message) > 100 else ''}")
    
    # 获取对话
    key = f"conversation:{user_id}:{conversation_id}"
    if not redis_client_user.exists(key):
        logger.error(f"[{request_id}] {get_time_offset(request_start_time)} 对话不存在: {conversation_id}")
        raise HTTPException(status_code=404, detail="Conversation not found")
    
    logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 从Redis加载对话数据")
    conversation = json.loads(redis_client_user.get(key))
    messages = conversation.get("messages", [])
    logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 当前对话已有 {len(messages)} 条消息")
    
    # 获取或初始化 current_domain
    current_domain = conversation.get("current_domain", "/tools")
    logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 当前工具路径: {current_domain}")
    
    # 获取当前时间戳
    current_timestamp = datetime.now().isoformat()
    
    # 添加用户消息（包含时间戳 metadata）
    user_message = {
        "role": "user",
        "content": message,
        "metadata": {
            "timestamp": current_timestamp
        }
    }
    messages.append(user_message)
    
    # 如果是第一条消息，更新对话标题
    if len(messages) == 1:
        conversation["title"] = message[:50]  # 使用前50个字符作为标题
        logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 这是第一条消息，设置对话标题: {conversation['title']}")
    
    # 更新对话时间
    conversation["updated_at"] = current_timestamp
    conversation["current_domain"] = current_domain  # 确保 current_domain 被保存
    
    # 先保存用户消息到 Redis
    logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 保存用户消息到Redis")
    conversation["messages"] = messages
    redis_client_user.set(key, json.dumps(conversation))
    
    # 准备发送给 LLM 的消息
    # 将 metadata 中的时间戳信息整合到 content 中，让 LLM 能够看到
    llm_messages = []
    for msg in messages:
        if msg.get("role") == "user" and "metadata" in msg:
            # 用户消息：将时间戳信息添加到 content 中
            timestamp = msg["metadata"].get("timestamp", "")
            if timestamp:
                # 在消息内容前添加时间信息（以注释形式，不影响原消息）
                enhanced_content = f"[当前时间: {timestamp}]\n\n{msg['content']}"
                llm_messages.append({"role": msg["role"], "content": enhanced_content})
            else:
                llm_messages.append({"role": msg["role"], "content": msg["content"]})
        else:
            # 其他消息（assistant, tool）直接使用原格式
            llm_messages.append({"role": msg["role"], "content": msg["content"]})
            # 如果有 tool_calls，也保留
            if "tool_calls" in msg:
                llm_msg = llm_messages[-1]
                llm_msg["tool_calls"] = msg["tool_calls"]
            # 如果有 tool_call_id，也保留（tool 消息）
            if "tool_call_id" in msg:
                llm_msg = llm_messages[-1]
                llm_msg["tool_call_id"] = msg["tool_call_id"]
    logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 准备发送给LLM的消息数量: {len(llm_messages)}")
    
    async def generate_response():
        assistant_message = ""
        try:
            logger.info(f"[{request_id}] {get_time_offset(request_start_time)} ========== 开始生成响应 ==========")
            logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 使用模型: {LITELLM_MODEL}")
            
            # 检查 API Key 是否已设置
            if not LITELLM_OPENROUTER_API_KEY or LITELLM_OPENROUTER_API_KEY.strip() == "":
                logger.error(f"[{request_id}] {get_time_offset(request_start_time)} API Key 未设置")
                error_msg = "LITELLM_OPENROUTER_API_KEY 未设置。请检查 config.py 文件，确保 API Key 已正确配置。"
                yield f"data: {json.dumps({'content': '', 'error': error_msg, 'done': True})}\n\n"
                return
            
            # 按照 DEVNOTE 的架构实现工具调用循环
            logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 开始工具调用循环，最大步数: {MAX_STEPS}")
            
            # 在循环中维护 current_domain（从对话状态读取，可能被导航工具更新）
            loop_current_domain = current_domain
            
            for step in range(MAX_STEPS):
                logger.info(f"[{request_id}] {get_time_offset(request_start_time)} --- 步骤 {step + 1}/{MAX_STEPS} ---")
                logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 调用LLM API，消息数量: {len(llm_messages)}")
                
                # 重新加载对话状态，获取最新的 current_domain（可能被导航工具更新）
                try:
                    latest_conversation = json.loads(redis_client_user.get(key))
                    loop_current_domain = latest_conversation.get("current_domain", "/tools")
                    logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 当前工具路径: {loop_current_domain}")
                except Exception as e:
                    logger.warning(f"[{request_id}] {get_time_offset(request_start_time)} 重新加载对话状态失败: {e}")
                    # 使用之前的 loop_current_domain
                
                # 根据当前路径动态构建可用工具列表
                available_tools = get_tools_for_domain(loop_current_domain)
                
                # 如果不是根路径，添加退出工具
                if loop_current_domain != "/tools":
                    exit_tool = get_tools_for_domain(loop_current_domain)
                    # 检查是否已有退出工具，如果没有则添加
                    has_exit = any(tool["function"]["name"] == "exit_tool_package" for tool in available_tools)
                    if not has_exit:
                        from tools.navigation import exit_tool_package_handler
                        from tools.registry import register_tool
                        # 临时注册退出工具（如果还没有注册）
                        register_tool(
                            loop_current_domain,
                            "exit_tool_package",
                            {
                                "type": "function",
                                "function": {
                                    "name": "exit_tool_package",
                                    "description": "退出当前工具包，返回到工具导航界面。执行此工具将会使得下次任务循环退回到更general的索引性工具，以便你展开其他的工具包。",
                                    "parameters": {
                                        "type": "object",
                                        "properties": {},
                                        "required": []
                                    }
                                }
                            },
                            exit_tool_package_handler
                        )
                        available_tools = get_tools_for_domain(loop_current_domain)
                
                logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 当前路径 {loop_current_domain} 下有 {len(available_tools)} 个可用工具")
                
                # 在开始调用 LLM API 之前，立即发送"思考中"事件，让前端显示加载状态
                logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 发送 thinking 事件（步骤 {step + 1}）")
                yield f"data: {json.dumps({'type': 'thinking'})}\n\n"
                await asyncio.sleep(0)  # 让出控制权，确保事件立即发送
                
                step_start_time = time.time()
                # 使用流式调用，实时输出文本内容，并在结束时检查工具调用
                logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 开始流式调用LLM API")
                stream_response = litellm.completion(
                    model=LITELLM_MODEL,
                    messages=llm_messages,
                    tools=available_tools,  # 使用动态构建的工具列表
                    stream=True,  # 使用流式调用
                    api_key=LITELLM_OPENROUTER_API_KEY
                )
                
                # 用于收集完整响应信息
                tool_message_content = ""
                tool_calls = None
                final_choice = None
                
                # 实时流式输出文本内容
                chunk_count = 0
                for chunk in stream_response:
                    try:
                        if hasattr(chunk, 'choices') and chunk.choices:
                            choice = chunk.choices[0]
                            delta = choice.delta if hasattr(choice, 'delta') else None
                            
                            # 保存完整的choice对象（最后一个chunk可能包含完整信息）
                            if hasattr(choice, 'message') and choice.message:
                                final_choice = choice
                            
                            # 实时输出文本内容
                            if delta and hasattr(delta, 'content') and delta.content:
                                content_chunk = delta.content
                                tool_message_content += content_chunk
                                chunk_count += 1
                                # 立即发送到前端
                                data = f"data: {json.dumps({'content': content_chunk, 'done': False})}\n\n"
                                yield data
                                await asyncio.sleep(0)  # 让出控制权，确保立即发送
                            
                            # 检查是否有工具调用（在流式响应的最后几个chunk中）
                            if delta and hasattr(delta, 'tool_calls') and delta.tool_calls:
                                # 工具调用信息在流式响应中
                                logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 在流式响应中检测到工具调用增量")
                                # 如果检测到工具调用增量，立即标记，后续会处理完整的工具调用
                                # 这里不立即发送事件，因为工具调用的完整信息可能还在后续chunk中
                    except Exception as e:
                        logger.warning(f"[{request_id}] {get_time_offset(request_start_time)} 流式处理chunk时出错: {e}")
                        continue
                
                step_duration = time.time() - step_start_time
                logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 流式调用完成，耗时: {step_duration:.2f}秒，收到 {chunk_count} 个文本chunks")
                
                # 流式响应结束后，从最后一个chunk或进行非流式调用以获取完整的工具调用信息
                # 因为流式响应可能不包含完整的工具调用信息
                if final_choice and hasattr(final_choice, 'message'):
                    message = final_choice.message
                    # 检查是否有tool_calls
                    if hasattr(message, 'tool_calls') and message.tool_calls:
                        tool_calls = message.tool_calls
                        logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 从流式响应中获取到 {len(tool_calls)} 个工具调用")
                    elif hasattr(message, 'function_call') and message.function_call:
                        tool_calls = [message.function_call]
                        logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 从流式响应中获取到旧格式的工具调用")
                
                # 如果流式响应中没有工具调用信息，进行一次非流式调用以获取完整信息
                # 注意：这可能会重复调用API，但为了获取完整的工具调用信息是必要的
                # 如果流式响应已经包含了工具调用信息，则跳过这一步
                if tool_calls is None:
                    logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 流式响应中未检测到工具调用，进行非流式调用以确认")
                    # 在非流式调用之前，发送"检查工具调用"事件，让前端知道正在处理
                    yield f"data: {json.dumps({'type': 'checking_tools'})}\n\n"
                    # 使用稍长的延迟，确保事件被发送到客户端，避免被后续的阻塞调用缓冲
                    await asyncio.sleep(0.1)  # 让出控制权，确保事件立即发送到客户端
                    logger.info(f"[{request_id}] {get_time_offset(request_start_time)} checking_tools 事件已发送，开始非流式调用")
                    
                    check_start_time = time.time()
                    # 将阻塞的同步调用移到后台线程，避免阻塞事件循环
                    check_response = await asyncio.to_thread(
                        litellm.completion,
                        model=LITELLM_MODEL,
                        messages=llm_messages,
                        tools=available_tools,  # 使用动态构建的工具列表
                        stream=False,
                        api_key=LITELLM_OPENROUTER_API_KEY
                    )
                    check_duration = time.time() - check_start_time
                    choice = check_response.choices[0]
                    message = choice.message
                    
                    # 检查是否有tool_calls
                    if hasattr(message, 'tool_calls') and message.tool_calls:
                        tool_calls = message.tool_calls
                        logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 非流式调用返回了 {len(tool_calls)} 个工具调用，耗时: {check_duration:.2f}秒")
                        # 如果流式输出中没有内容，但非流式调用有内容，使用非流式的内容
                        if not tool_message_content and hasattr(message, 'content') and message.content:
                            tool_message_content = message.content
                    elif hasattr(message, 'function_call') and message.function_call:
                        tool_calls = [message.function_call]
                        logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 非流式调用返回了旧格式的工具调用，耗时: {check_duration:.2f}秒")
                    else:
                        logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 非流式调用确认：LLM返回了普通文本响应，耗时: {check_duration:.2f}秒")
                        # 如果是普通文本响应，说明是最终回答，不需要继续处理工具调用
                        # 但这里我们已经流式输出了内容，所以直接退出循环
                        assistant_message = tool_message_content
                        break
                
                # 如果LLM返回了tool_calls，执行工具并继续循环
                if tool_calls:
                    logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 开始处理工具调用")
                    if tool_message_content:
                        logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 工具调用前的文本内容已流式输出，长度: {len(tool_message_content)} 字符")
                    else:
                        logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 模型直接调用工具，未输出文本")
                    
                    # 添加assistant的响应（包含tool_calls）到消息列表
                    assistant_msg = {
                        "role": "assistant",
                        "content": tool_message_content if tool_message_content else None
                    }
                    
                    # 转换tool_calls为字典格式
                    tool_calls_dict = []
                    for tc in tool_calls:
                        if hasattr(tc, 'function'):
                            # 新格式：tool_calls是对象列表
                            tool_calls_dict.append({
                                "id": tc.id if hasattr(tc, 'id') else f"call_{uuid.uuid4().hex[:8]}",
                                "type": tc.type if hasattr(tc, 'type') else "function",
                                "function": {
                                    "name": tc.function.name if hasattr(tc.function, 'name') else "",
                                    "arguments": tc.function.arguments if hasattr(tc.function, 'arguments') else "{}"
                                }
                            })
                        else:
                            # 旧格式：function_call是单个对象
                            tool_calls_dict.append({
                                "id": f"call_{uuid.uuid4().hex[:8]}",
                                "type": "function",
                                "function": {
                                    "name": tc.name if hasattr(tc, 'name') else "",
                                    "arguments": tc.arguments if hasattr(tc, 'arguments') else "{}"
                                }
                            })
                    
                    if tool_calls_dict:
                        assistant_msg["tool_calls"] = tool_calls_dict
                    llm_messages.append(assistant_msg)
                    
                    # 执行每个tool_call
                    for i, tc in enumerate(tool_calls):
                        tool_name = tool_calls_dict[i]['function']['name']
                        tool_args = tool_calls_dict[i]['function']['arguments']
                        
                        logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 执行工具 {i+1}/{len(tool_calls)}: {tool_name}")
                        logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 工具参数: {tool_args[:200]}{'...' if len(str(tool_args)) > 200 else ''}")
                        
                        # 发送工具调用开始事件（在工具执行之前发送，让前端立即显示工具调用气泡）
                        logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 发送 tool_start 事件: {tool_name}")
                        yield f"data: {json.dumps({'type': 'tool_start', 'tool_name': tool_name, 'arguments': tool_args})}\n\n"
                        await asyncio.sleep(0)  # 让出控制权，确保事件立即发送
                        logger.info(f"[{request_id}] {get_time_offset(request_start_time)} tool_start 事件已发送，准备执行工具")
                        
                        tool_call_obj = type('ToolCall', (), {
                            'id': tool_calls_dict[i]['id'],
                            'type': tool_calls_dict[i]['type'],
                            'function': type('Function', (), {
                                'name': tool_name,
                                'arguments': tool_args
                            })()
                        })()
                        
                        tool_start_time = time.time()
                        result = await execute_tool(tool_call_obj, loop_current_domain, user_id, conversation_id)  # 传递 current_domain 和用户信息
                        tool_duration = time.time() - tool_start_time
                        
                        # 如果执行的是导航工具，更新 loop_current_domain
                        if tool_name in ["enter_tool_package", "exit_tool_package"]:
                            # 重新加载对话状态，获取更新后的 current_domain
                            try:
                                updated_conversation = json.loads(redis_client_user.get(key))
                                loop_current_domain = updated_conversation.get("current_domain", loop_current_domain)
                                logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 导航工具执行后，路径更新为: {loop_current_domain}")
                            except Exception as e:
                                logger.warning(f"[{request_id}] {get_time_offset(request_start_time)} 更新路径失败: {e}")
                        logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 工具执行完成，耗时: {tool_duration:.3f}秒")
                        logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 工具执行结果: {json.dumps(result)[:200]}{'...' if len(json.dumps(result)) > 200 else ''}")
                        
                        # 发送工具调用结果事件
                        yield f"data: {json.dumps({'type': 'tool_result', 'tool_name': tool_name, 'result': result})}\n\n"
                        await asyncio.sleep(0)  # 让出控制权，确保事件立即发送
                        
                        # 添加tool结果到消息列表
                        tool_call_id = tool_calls_dict[i]['id']
                        llm_messages.append({
                            "role": "tool",
                            "tool_call_id": tool_call_id,
                            "content": json.dumps(result)
                        })
                        logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 工具结果已添加到消息列表")
                    
                    logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 所有工具执行完成，继续下一轮循环")
                    
                    # 保存当前步骤到 Redis（包含工具调用和工具结果）
                    # llm_messages 已经包含了 assistant 消息（含 tool_calls）和所有 tool 消息
                    # 需要更新整个 conversation 对象，而不是只保存 messages
                    try:
                        # 重新加载对话对象，确保保留其他字段（如 title, created_at 等）
                        conversation = json.loads(redis_client_user.get(key))
                        # 更新 messages 字段
                        conversation["messages"] = llm_messages
                        conversation["updated_at"] = datetime.now().isoformat()
                        # 保存回 Redis
                        redis_client_user.set(key, json.dumps(conversation))
                        logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 当前步骤已保存到 Redis，消息数量: {len(llm_messages)}")
                    except Exception as e:
                        logger.error(f"[{request_id}] {get_time_offset(request_start_time)} 保存步骤到 Redis 失败: {e}")
                        # 如果加载失败，至少保存 messages
                        conversation_data = {
                            "messages": llm_messages
                        }
                        redis_client_user.set(key, json.dumps(conversation_data))
                    
                    # 在发送步骤完成信号之前，先发送"思考中"事件
                    # 这样前端在重新加载对话后，仍然能看到思考状态
                    logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 发送 thinking 事件（在 step_complete 之前，准备进入步骤 {step + 2}）")
                    yield f"data: {json.dumps({'type': 'thinking'})}\n\n"
                    await asyncio.sleep(0)  # 让出控制权，确保事件立即发送
                    
                    # 发送步骤完成信号，告知前端可以保存这一步了
                    yield f"data: {json.dumps({'type': 'step_complete'})}\n\n"
                    await asyncio.sleep(0)  # 让出控制权，确保信号立即发送
                    
                    # 继续下一轮循环
                    continue
                else:
                    # 流式响应中没有工具调用，且非流式调用确认是普通文本响应
                    # 此时已经流式输出了内容，作为当前步骤的最终回答
                    assistant_message = tool_message_content
                    
                    # 保存当前步骤到 Redis（只有说话内容，没有工具调用）
                    assistant_msg = {
                        "role": "assistant",
                        "content": assistant_message
                    }
                    llm_messages.append(assistant_msg)
                    # 需要更新整个 conversation 对象，而不是只保存 messages
                    try:
                        # 重新加载对话对象，确保保留其他字段（如 title, created_at 等）
                        conversation = json.loads(redis_client_user.get(key))
                        # 更新 messages 字段
                        conversation["messages"] = llm_messages
                        conversation["updated_at"] = datetime.now().isoformat()
                        # 保存回 Redis
                        redis_client_user.set(key, json.dumps(conversation))
                        logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 当前步骤（仅说话内容）已保存到 Redis，消息数量: {len(llm_messages)}")
                    except Exception as e:
                        logger.error(f"[{request_id}] {get_time_offset(request_start_time)} 保存步骤到 Redis 失败: {e}")
                        # 如果加载失败，至少保存 messages
                        conversation_data = {
                            "messages": llm_messages
                        }
                        redis_client_user.set(key, json.dumps(conversation_data))
                    
                    # 发送步骤完成信号
                    yield f"data: {json.dumps({'type': 'step_complete'})}\n\n"
                    await asyncio.sleep(0)  # 让出控制权，确保信号立即发送
                    
                    logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 当前步骤已流式输出，长度: {len(assistant_message)} 字符")
                    logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 工具调用循环结束，总步数: {step + 1}")
                    break
            
            # 流式传输完成
            logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 流式传输完成，发送done信号")
            yield f"data: {json.dumps({'content': '', 'done': True})}\n\n"
            
            # 保存完整对话到 Redis
            logger.info(f"[{request_id}] {get_time_offset(request_start_time)} ========== 开始保存对话到Redis ==========")
            # 重新从 Redis 加载最新的对话对象，因为 step_complete 时可能已经更新了
            try:
                latest_conversation = json.loads(redis_client_user.get(key))
                logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 从Redis重新加载对话，当前消息数量: {len(latest_conversation.get('messages', []))}")
            except Exception as e:
                logger.warning(f"[{request_id}] {get_time_offset(request_start_time)} 重新加载对话失败，使用原始conversation: {e}")
                latest_conversation = conversation
            
            # 直接使用 llm_messages 作为最终消息列表
            # 因为 step_complete 时已经保存了中间步骤，llm_messages 应该包含所有消息
            final_messages = llm_messages
            logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 使用 llm_messages 作为最终消息列表，消息数量: {len(final_messages)}")
            
            # 如果最终有内容但没有保存（可能因为最终回答没有 tool_calls 且 content 为空）
            if assistant_message:
                # 检查最后一条是否是带 tool_calls 的 assistant 消息
                if final_messages and final_messages[-1].get("role") == "assistant" and final_messages[-1].get("tool_calls"):
                    # 在工具调用后添加最终回答
                    final_messages.append({"role": "assistant", "content": assistant_message})
                elif not final_messages or final_messages[-1].get("role") != "assistant" or final_messages[-1].get("tool_calls"):
                    # 如果最后一条不是普通 assistant 消息，添加最终回答
                    final_messages.append({"role": "assistant", "content": assistant_message})
                elif final_messages[-1].get("role") == "assistant" and not final_messages[-1].get("tool_calls"):
                    # 更新最后一条 assistant 消息的内容
                    final_messages[-1]["content"] = assistant_message
            
            # 更新 conversation 对象
            latest_conversation["messages"] = final_messages
            conversation = latest_conversation
            save_start_time = time.time()
            redis_client_user.set(key, json.dumps(conversation))
            save_duration = time.time() - save_start_time
            logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 对话保存完成，耗时: {save_duration:.3f}秒")
            logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 最终消息数量: {len(final_messages)}")
            
            total_duration = time.time() - request_start_time
            logger.info(f"[{request_id}] {get_time_offset(request_start_time)} ========== 请求处理完成 ==========")
            logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 总耗时: {total_duration:.2f}秒")
            
        except Exception as e:
            import traceback
            error_str = str(e)
            logger.error(f"[{request_id}] {get_time_offset(request_start_time)} ========== 发生错误 ==========")
            logger.error(f"[{request_id}] {get_time_offset(request_start_time)} 错误类型: {type(e).__name__}")
            logger.error(f"[{request_id}] {get_time_offset(request_start_time)} 错误信息: {error_str}")
            logger.error(f"[{request_id}] {get_time_offset(request_start_time)} 错误堆栈:")
            traceback.print_exc()
            
            # 格式化错误消息，对用户更友好
            if "401" in error_str or "Unauthorized" in error_str or "No cookie auth credentials" in error_str:
                error_msg = "API Key 认证失败。请检查 config.py 中的 LITELLM_OPENROUTER_API_KEY 是否正确设置。"
                logger.error(f"[{request_id}] {get_time_offset(request_start_time)} API Key 认证失败")
            elif "500" in error_str or "Internal Server Error" in error_str:
                error_msg = "OpenRouter 服务器暂时不可用，请稍后重试。"
                logger.error(f"[{request_id}] {get_time_offset(request_start_time)} OpenRouter 服务器错误")
            elif "rate limit" in error_str.lower() or "429" in error_str:
                error_msg = "API 调用频率过高，请稍后重试。"
                logger.warning(f"[{request_id}] {get_time_offset(request_start_time)} API 调用频率限制")
            elif "timeout" in error_str.lower():
                error_msg = "请求超时，请稍后重试。"
                logger.error(f"[{request_id}] {get_time_offset(request_start_time)} 请求超时")
            else:
                error_msg = f"调用 AI 模型时发生错误: {error_str}"
                logger.error(f"[{request_id}] {get_time_offset(request_start_time)} 未知错误: {error_str}")
            
            # 打印详细错误信息
            logger.error(f"[{request_id}] {get_time_offset(request_start_time)} 完整错误堆栈:")
            traceback.print_exc()
            yield f"data: {json.dumps({'content': '', 'error': error_msg, 'done': True})}\n\n"
            total_duration = time.time() - request_start_time
            logger.info(f"[{request_id}] {get_time_offset(request_start_time)} ========== 错误处理完成 ==========")
            logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 总耗时: {total_duration:.2f}秒")
    
    return StreamingResponse(
        generate_response(), 
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",  # 禁用 nginx 缓冲
            "Content-Type": "text/event-stream",
            "Transfer-Encoding": "chunked",
        }
    )

@app.delete("/api/conversations/{conversation_id}")
async def delete_conversation(conversation_id: str, user_id: str = Depends(get_current_user_id)):
    """删除对话"""
    key = f"conversation:{user_id}:{conversation_id}"
    if not redis_client_user.exists(key):
        raise HTTPException(status_code=404, detail="Conversation not found")
    
    # 删除对话
    redis_client_user.delete(key)
    
    # 从用户对话列表中移除
    conversations_key = f"conversations:{user_id}"
    redis_client_user.srem(conversations_key, conversation_id)
    
    return {"message": "Conversation deleted successfully"}

