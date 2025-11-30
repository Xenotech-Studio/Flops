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
from utils.cos_upload import file_to_url
import litellm

# 导入配置
try:
    from config import LITELLM_OPENROUTER_API_KEY, LITELLM_MODEL
except ImportError:
    # 如果 config.py 不存在，使用环境变量作为后备
    LITELLM_OPENROUTER_API_KEY = os.getenv("LITELLM_OPENROUTER_API_KEY", "")
    LITELLM_MODEL = os.getenv("LITELLM_MODEL", "openrouter/openai/gpt-4o-mini")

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
    """流式对话接口（SSE）"""
    message = request.get("message", "").strip()
    if not message:
        raise HTTPException(status_code=400, detail="Message is required")
    
    # 获取对话
    key = f"conversation:{user_id}:{conversation_id}"
    if not redis_client_user.exists(key):
        raise HTTPException(status_code=404, detail="Conversation not found")
    
    conversation = json.loads(redis_client_user.get(key))
    messages = conversation.get("messages", [])
    
    # 添加用户消息
    messages.append({"role": "user", "content": message})
    
    # 如果是第一条消息，更新对话标题
    if len(messages) == 1:
        conversation["title"] = message[:50]  # 使用前50个字符作为标题
    
    # 更新对话时间
    conversation["updated_at"] = datetime.now().isoformat()
    
    # 先保存用户消息到 Redis
    conversation["messages"] = messages
    redis_client_user.set(key, json.dumps(conversation))
    
    # 准备发送给 LLM 的消息（不需要 system prompt，直接回答）
    llm_messages = [{"role": msg["role"], "content": msg["content"]} for msg in messages]
    
    async def generate_response():
        assistant_message = ""
        try:
            # 检查 API Key 是否已设置
            if not LITELLM_OPENROUTER_API_KEY or LITELLM_OPENROUTER_API_KEY.strip() == "":
                error_msg = "LITELLM_OPENROUTER_API_KEY 未设置。请检查 config.py 文件，确保 API Key 已正确配置。"
                yield f"data: {json.dumps({'content': '', 'error': error_msg, 'done': True})}\n\n"
                return
            
            # 使用 litellm 调用 openrouter
            # 显式传递 API Key，确保认证正常
            response = litellm.completion(
                model=LITELLM_MODEL,
                messages=llm_messages,
                stream=True,
                api_key=LITELLM_OPENROUTER_API_KEY
            )
            
            for chunk in response:
                if chunk.choices and len(chunk.choices) > 0:
                    delta = chunk.choices[0].delta
                    if delta and hasattr(delta, 'content') and delta.content:
                        content = delta.content
                        assistant_message += content
                        # 发送 SSE 数据
                        yield f"data: {json.dumps({'content': content, 'done': False})}\n\n"
            
            # 流式传输完成
            yield f"data: {json.dumps({'content': '', 'done': True})}\n\n"
            
            # 保存完整对话到 Redis
            messages.append({"role": "assistant", "content": assistant_message})
            conversation["messages"] = messages
            redis_client_user.set(key, json.dumps(conversation))
            
        except Exception as e:
            import traceback
            error_str = str(e)
            
            # 格式化错误消息，对用户更友好
            if "401" in error_str or "Unauthorized" in error_str or "No cookie auth credentials" in error_str:
                error_msg = "API Key 认证失败。请检查 config.py 中的 LITELLM_OPENROUTER_API_KEY 是否正确设置。"
            elif "500" in error_str or "Internal Server Error" in error_str:
                error_msg = "OpenRouter 服务器暂时不可用，请稍后重试。"
            elif "rate limit" in error_str.lower() or "429" in error_str:
                error_msg = "API 调用频率过高，请稍后重试。"
            elif "timeout" in error_str.lower():
                error_msg = "请求超时，请稍后重试。"
            else:
                error_msg = f"调用 AI 模型时发生错误: {error_str}"
            
            # 只在非认证错误时打印详细错误信息（认证错误通常很明确）
            if "401" not in error_str and "Unauthorized" not in error_str and "No cookie auth credentials" not in error_str:
                traceback.print_exc()
            yield f"data: {json.dumps({'content': '', 'error': error_msg, 'done': True})}\n\n"
    
    return StreamingResponse(
        generate_response(), 
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",  # 禁用 nginx 缓冲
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

# -------------------- Admin Column Width APIs --------------------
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

# -------------------- Admin Messages APIs --------------------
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

