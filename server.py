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

# 定义可用的工具列表
TOOLS = [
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
    }
]

def calculate_moon_phase(year=None, month=None, day=None):
    """
    计算指定日期的月相
    
    Args:
        year: 年份（整数）
        month: 月份（1-12的整数）
        day: 日期（1-31的整数）
        如果任何参数为None，则使用当前日期
        
    Returns:
        dict: 包含月相信息的字典
    """
    from datetime import datetime as dt, date
    
    # 如果没有提供完整的日期参数，使用当前日期
    if year is None or month is None or day is None:
        now = dt.now()
        year = year if year is not None else now.year
        month = month if month is not None else now.month
        day = day if day is not None else now.day
    
    # 验证并创建日期对象
    try:
        # 验证月份范围
        if not (1 <= month <= 12):
            raise ValueError(f"月份必须在1-12之间，当前值: {month}")
        
        # 验证日期范围（粗略检查，具体日期有效性由date构造函数检查）
        if not (1 <= day <= 31):
            raise ValueError(f"日期必须在1-31之间，当前值: {day}")
        
        # 创建日期对象（会自动验证日期有效性，如2月30日会报错）
        target_date = date(year, month, day)
    except (ValueError, TypeError) as e:
        # 如果日期无效，使用当前日期并记录错误
        logger.warning(f"无效的日期参数: year={year}, month={month}, day={day}, 错误: {e}，使用当前日期")
        now = dt.now()
        target_date = now.date()
        year = now.year
        month = now.month
        day = now.day
    
    # 使用一个已知的新月日期作为参考点（2024年11月1日是新月）
    # 这个日期可以根据实际情况调整，使用较近的日期可以提高精度
    reference_new_moon = date(2024, 11, 1)
    
    # 计算天数差（现在两个都是date对象）
    days_diff = (target_date - reference_new_moon).days
    
    # 月相周期约为29.53天
    lunar_cycle = 29.53059
    # 计算月相角度（0-360度，0度是新月，180度是满月）
    phase_angle = (days_diff % lunar_cycle) / lunar_cycle * 360
    
    # 计算月相百分比（0-100）
    phase_percent = (days_diff % lunar_cycle) / lunar_cycle * 100
    
    # 根据角度确定月相名称
    if phase_percent < 1.56 or phase_percent >= 98.44:
        phase_name = "新月"
        phase_emoji = "🌑"
    elif phase_percent < 23.44:
        phase_name = "蛾眉月（渐盈）"
        phase_emoji = "🌒"
    elif phase_percent < 26.56:
        phase_name = "上弦月"
        phase_emoji = "🌓"
    elif phase_percent < 48.44:
        phase_name = "盈凸月"
        phase_emoji = "🌔"
    elif phase_percent < 51.56:
        phase_name = "满月"
        phase_emoji = "🌕"
    elif phase_percent < 73.44:
        phase_name = "亏凸月"
        phase_emoji = "🌖"
    elif phase_percent < 76.56:
        phase_name = "下弦月"
        phase_emoji = "🌗"
    else:
        phase_name = "残月（渐亏）"
        phase_emoji = "🌘"
    
    return {
        "date": target_date.isoformat(),
        "phase_name": phase_name,
        "phase_emoji": phase_emoji,
        "phase_percent": round(phase_percent, 2),
        "days_since_new_moon": days_diff % lunar_cycle,
        "lunar_cycle_day": round((days_diff % lunar_cycle), 2)
    }

def execute_tool(tool_call):
    """
    执行工具调用
    
    Args:
        tool_call: litellm工具调用对象，包含name和arguments
        
    Returns:
        dict: 工具执行结果
    """
    function_name = tool_call.function.name
    arguments = json.loads(tool_call.function.arguments) if isinstance(tool_call.function.arguments, str) else tool_call.function.arguments
    
    logger.info(f"执行工具: {function_name}, 参数: {arguments}")
    
    if function_name == "get_current_time":
        # 获取当前时间
        current_time = datetime.now().isoformat()
        result = {
            "success": True,
            "result": current_time,
            "message": f"当前时间: {current_time}"
        }
        logger.info(f"工具执行成功: {function_name}, 结果: {result}")
        return result
    elif function_name == "get_moon_phase":
        # 获取月相信息
        if isinstance(arguments, dict):
            year = arguments.get("year")
            month = arguments.get("month")
            day = arguments.get("day")
            
            # 尝试将字符串转换为整数（如果模型传的是字符串）
            try:
                year = int(year) if year is not None else None
                month = int(month) if month is not None else None
                day = int(day) if day is not None else None
            except (ValueError, TypeError) as e:
                logger.warning(f"月相工具参数类型转换失败: year={year}, month={month}, day={day}, 错误: {e}")
                year = month = day = None
        else:
            year = month = day = None
        
        moon_phase_info = calculate_moon_phase(year=year, month=month, day=day)
        result = {
            "success": True,
            "result": moon_phase_info,
            "message": f"{moon_phase_info['phase_emoji']} {moon_phase_info['date']} 的月相是: {moon_phase_info['phase_name']} (月相百分比: {moon_phase_info['phase_percent']}%)"
        }
        logger.info(f"工具执行成功: {function_name}, 结果: {result}")
        return result
    else:
        result = {
            "success": False,
            "error": f"未知的工具: {function_name}"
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
    
    # 添加用户消息
    messages.append({"role": "user", "content": message})
    
    # 如果是第一条消息，更新对话标题
    if len(messages) == 1:
        conversation["title"] = message[:50]  # 使用前50个字符作为标题
        logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 这是第一条消息，设置对话标题: {conversation['title']}")
    
    # 更新对话时间
    conversation["updated_at"] = datetime.now().isoformat()
    
    # 先保存用户消息到 Redis
    logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 保存用户消息到Redis")
    conversation["messages"] = messages
    redis_client_user.set(key, json.dumps(conversation))
    
    # 准备发送给 LLM 的消息（不需要 system prompt，直接回答）
    llm_messages = [{"role": msg["role"], "content": msg["content"]} for msg in messages]
    logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 准备发送给LLM的消息数量: {len(llm_messages)}")
    
    async def generate_response():
        assistant_message = ""
        try:
            logger.info(f"[{request_id}] {get_time_offset(request_start_time)} ========== 开始生成响应 ==========")
            logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 使用模型: {LITELLM_MODEL}")
            logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 可用工具数量: {len(TOOLS)}")
            
            # 检查 API Key 是否已设置
            if not LITELLM_OPENROUTER_API_KEY or LITELLM_OPENROUTER_API_KEY.strip() == "":
                logger.error(f"[{request_id}] {get_time_offset(request_start_time)} API Key 未设置")
                error_msg = "LITELLM_OPENROUTER_API_KEY 未设置。请检查 config.py 文件，确保 API Key 已正确配置。"
                yield f"data: {json.dumps({'content': '', 'error': error_msg, 'done': True})}\n\n"
                return
            
            # 按照 DEVNOTE 的架构实现工具调用循环
            logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 开始工具调用循环，最大步数: {MAX_STEPS}")
            for step in range(MAX_STEPS):
                logger.info(f"[{request_id}] {get_time_offset(request_start_time)} --- 步骤 {step + 1}/{MAX_STEPS} ---")
                logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 调用LLM API，消息数量: {len(llm_messages)}")
                
                step_start_time = time.time()
                # 先进行非流式调用以检查是否有tool_calls
                check_response = litellm.completion(
                    model=LITELLM_MODEL,
                    messages=llm_messages,
                    tools=TOOLS,
                    stream=False,
                    api_key=LITELLM_OPENROUTER_API_KEY
                )
                step_duration = time.time() - step_start_time
                logger.info(f"[{request_id}] {get_time_offset(request_start_time)} LLM API调用完成，耗时: {step_duration:.2f}秒")
                
                choice = check_response.choices[0]
                message = choice.message
                tool_calls = None
                
                # 检查是否有tool_calls
                if hasattr(message, 'tool_calls') and message.tool_calls:
                    tool_calls = message.tool_calls
                    logger.info(f"[{request_id}] {get_time_offset(request_start_time)} LLM返回了 {len(tool_calls)} 个工具调用")
                elif hasattr(message, 'function_call') and message.function_call:
                    # 兼容旧格式
                    tool_calls = [message.function_call]
                    logger.info(f"[{request_id}] {get_time_offset(request_start_time)} LLM返回了旧格式的工具调用")
                else:
                    logger.info(f"[{request_id}] {get_time_offset(request_start_time)} LLM返回了普通文本响应")
                
                # 如果LLM返回了tool_calls，执行工具并继续循环
                if tool_calls:
                    logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 开始处理工具调用")
                    # 输出assistant的消息内容（如果有）
                    tool_message_content = message.content if hasattr(message, 'content') and message.content else ""
                    
                    # 明确记录是否有content内容
                    if tool_message_content:
                        logger.info(f"[{request_id}] {get_time_offset(request_start_time)} Assistant消息内容: {tool_message_content[:100]}{'...' if len(tool_message_content) > 100 else ''} (长度: {len(tool_message_content)} 字符)")
                        # 直接输出完整内容（工具调用前的文本通常很短，不需要模拟流式）
                        data = f"data: {json.dumps({'content': tool_message_content, 'done': False})}\n\n"
                        yield data
                        await asyncio.sleep(0)  # 让出控制权，确保内容立即发送
                        logger.info(f"[{request_id}] {get_time_offset(request_start_time)} Assistant消息内容已输出")
                    else:
                        logger.info(f"[{request_id}] {get_time_offset(request_start_time)} Assistant消息内容: 无 (模型直接调用工具，未输出文本)")
                    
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
                        
                        # 发送工具调用开始事件
                        yield f"data: {json.dumps({'type': 'tool_start', 'tool_name': tool_name, 'arguments': tool_args})}\n\n"
                        await asyncio.sleep(0)  # 让出控制权，确保事件立即发送
                        
                        tool_call_obj = type('ToolCall', (), {
                            'id': tool_calls_dict[i]['id'],
                            'type': tool_calls_dict[i]['type'],
                            'function': type('Function', (), {
                                'name': tool_name,
                                'arguments': tool_args
                            })()
                        })()
                        
                        tool_start_time = time.time()
                        result = execute_tool(tool_call_obj)
                        tool_duration = time.time() - tool_start_time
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
                    
                    # 继续下一轮循环
                    continue
                else:
                    # 模型已经给出最终回答，使用真正的流式输出
                    logger.info(f"[{request_id}] {get_time_offset(request_start_time)} LLM返回最终回答，开始真正的流式输出")
                    
                    # 先发送一个信号告知前端开始流式输出
                    yield f"data: {json.dumps({'type': 'stream_start', 'done': False})}\n\n"
                    await asyncio.sleep(0)  # 让出控制权，确保信号立即发送
                    
                    # 使用流式调用获取最终回答
                    stream_start_time = time.time()
                    logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 开始调用流式LLM API")
                    stream_response = litellm.completion(
                        model=LITELLM_MODEL,
                        messages=llm_messages,
                        tools=TOOLS,
                        stream=True,  # 真正的流式调用
                        api_key=LITELLM_OPENROUTER_API_KEY
                    )
                    
                    # 实时流式输出
                    chunk_count = 0
                    first_chunk_time = None
                    last_chunk_time = None
                    
                    logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 开始接收流式chunks")
                    for chunk in stream_response:
                        try:
                            chunk_received_time = time.time()
                            if first_chunk_time is None:
                                first_chunk_time = chunk_received_time
                                first_chunk_delay = chunk_received_time - stream_start_time
                                logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 收到第一个chunk，延迟: {first_chunk_delay:.2f}秒")
                            
                            # 检查chunk的结构
                            if hasattr(chunk, 'choices') and chunk.choices:
                                delta = chunk.choices[0].delta
                                if hasattr(delta, 'content') and delta.content:
                                    content_chunk = delta.content
                                    assistant_message += content_chunk
                                    chunk_count += 1
                                    last_chunk_time = chunk_received_time
                                    
                                    # 立即发送到前端
                                    data = f"data: {json.dumps({'content': content_chunk, 'done': False})}\n\n"
                                    yield data
                                    # 让出控制权，确保数据立即发送
                                    await asyncio.sleep(0)
                                    
                                    # 每10个chunk记录一次进度
                                    if chunk_count % 10 == 0:
                                        logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 已处理 {chunk_count} 个chunks，当前内容长度: {len(assistant_message)}")
                            else:
                                # 记录chunk的结构以便调试
                                logger.debug(f"[{request_id}] {get_time_offset(request_start_time)} 收到非标准chunk: {type(chunk)}, 属性: {dir(chunk)}")
                        except Exception as e:
                            logger.warning(f"[{request_id}] {get_time_offset(request_start_time)} 流式输出处理chunk时出错: {e}, chunk类型: {type(chunk)}")
                            import traceback
                            logger.debug(traceback.format_exc())
                            continue
                    
                    stream_duration = time.time() - stream_start_time
                    if first_chunk_time:
                        time_to_first_chunk = first_chunk_time - stream_start_time
                        logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 流式输出完成，共 {chunk_count} 个chunk，总耗时: {stream_duration:.2f}秒，首chunk延迟: {time_to_first_chunk:.2f}秒")
                    else:
                        logger.warning(f"[{request_id}] {get_time_offset(request_start_time)} 流式输出完成，但没有收到任何chunk！")
                    
                    if not assistant_message:
                        logger.warning(f"[{request_id}] {get_time_offset(request_start_time)} LLM返回的最终回答为空")
                    
                    # 退出循环
                    logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 工具调用循环结束，总步数: {step + 1}")
                    break
            
            # 流式传输完成
            logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 流式传输完成，发送done信号")
            yield f"data: {json.dumps({'content': '', 'done': True})}\n\n"
            
            # 保存完整对话到 Redis
            logger.info(f"[{request_id}] {get_time_offset(request_start_time)} ========== 开始保存对话到Redis ==========")
            # 保存完整的对话历史，包括所有工具调用过程
            final_messages = conversation.get("messages", [])
            
            # 计算已有消息的数量（用于判断哪些是新消息）
            original_message_count = len(messages)
            logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 原始消息数量: {original_message_count}, LLM消息数量: {len(llm_messages)}")
            
            # 从 llm_messages 中提取所有新的 assistant 和 tool 消息
            # llm_messages 的前 original_message_count 条是已有消息，后面的都是新的
            new_messages_count = 0
            for i, msg in enumerate(llm_messages):
                if i < original_message_count:
                    continue  # 跳过已有消息
                
                new_messages_count += 1
                if msg["role"] == "assistant":
                    # 如果包含 tool_calls，保存完整的工具调用信息
                    if "tool_calls" in msg:
                        logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 保存assistant消息（含工具调用）: {len(msg.get('tool_calls', []))} 个工具")
                        final_messages.append(msg)
                    # 如果是最终回答（没有 tool_calls），保存内容
                    elif msg.get("content"):
                        logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 保存assistant消息（最终回答）: {len(msg['content'])} 字符")
                        # 检查最后一条是否是带 tool_calls 的 assistant 消息
                        if final_messages and final_messages[-1].get("role") == "assistant" and final_messages[-1].get("tool_calls"):
                            # 在工具调用后添加最终回答
                            final_messages.append({"role": "assistant", "content": msg["content"]})
                        else:
                            # 更新或添加最终回答
                            if final_messages and final_messages[-1].get("role") == "assistant" and not final_messages[-1].get("tool_calls"):
                                final_messages[-1]["content"] = msg["content"]
                            else:
                                final_messages.append({"role": "assistant", "content": msg["content"]})
                elif msg["role"] == "tool":
                    # 保存工具执行结果
                    logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 保存tool消息: tool_call_id={msg.get('tool_call_id', 'unknown')}")
                    final_messages.append(msg)
            
            logger.info(f"[{request_id}] {get_time_offset(request_start_time)} 处理了 {new_messages_count} 条新消息")
            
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
            
            conversation["messages"] = final_messages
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

