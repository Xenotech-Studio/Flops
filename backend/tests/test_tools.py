"""
工具测试脚本
用于测试 Flops 工具的可用性
"""
import asyncio
import sys
import os
from pathlib import Path

# 添加项目根目录到路径
project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

import json
from redis import Redis
from agent.tool_system.flowtask.tools import get_tasks_handler
from agent.tool_system.flowtask.client import get_tasks_from_flowtask, FLOWTASK_SERVER_URL
from agent.tool_system.general.tools import get_current_time_handler, get_moon_phase_handler
import httpx

# 配置
TEST_USER_ID = "steven"  # 修改为你的测试用户ID
TEST_ACCESS_TOKEN = None  # 如果为 None，会尝试从 Redis 获取

def get_user_access_token_from_redis(user_id: str) -> str:
    """从 Redis 获取用户的 access_token"""
    redis_client_user = Redis(
        host='localhost',
        port=6379,
        db=7,
        decode_responses=False
    )
    
    all_token_keys = redis_client_user.keys(f"access_token:{user_id}:*")
    if not all_token_keys:
        print(f"❌ 未找到用户 {user_id} 的 access_token")
        return None
    
    for token_key in all_token_keys:
        if redis_client_user.exists(token_key):
            token = token_key.decode('utf-8').split(":")[-1]
            print(f"✅ 找到 access_token: {token[:20]}...")
            return token
    
    return None

async def test_flowtask_server_connection():
    """测试 FlowTaskServer 连接"""
    print("\n" + "="*60)
    print("测试 FlowTaskServer 连接")
    print("="*60)
    print(f"FlowTaskServer URL: {FLOWTASK_SERVER_URL}")
    
    try:
        async with httpx.AsyncClient(trust_env=False) as client:
            # 尝试连接根路径或健康检查端点
            response = await client.get(
                f"{FLOWTASK_SERVER_URL}/api/users",
                params={"super_command": "just do it"},
                timeout=5.0
            )
            print(f"✅ FlowTaskServer 连接成功 (状态码: {response.status_code})")
            return True
    except httpx.ConnectError as e:
        print(f"❌ 连接失败: {e}")
        print(f"   请确保 FlowTaskServer 正在运行在 {FLOWTASK_SERVER_URL}")
        return False
    except httpx.TimeoutException:
        print(f"❌ 连接超时")
        print(f"   请检查 FlowTaskServer 是否正常运行")
        return False
    except Exception as e:
        print(f"❌ 连接错误: {e}")
        return False

async def test_get_current_time():
    """测试 get_current_time 工具"""
    print("\n" + "="*60)
    print("测试 get_current_time 工具")
    print("="*60)
    
    try:
        result = await get_current_time_handler()
        print(f"✅ 工具执行成功")
        print(f"   结果: {json.dumps(result, indent=2, ensure_ascii=False)}")
        return True
    except Exception as e:
        print(f"❌ 工具执行失败: {e}")
        import traceback
        traceback.print_exc()
        return False

async def test_get_moon_phase():
    """测试 get_moon_phase 工具"""
    print("\n" + "="*60)
    print("测试 get_moon_phase 工具")
    print("="*60)
    
    try:
        from datetime import datetime
        now = datetime.now()
        result = await get_moon_phase_handler(now.year, now.month, now.day)
        print(f"✅ 工具执行成功")
        print(f"   结果: {json.dumps(result, indent=2, ensure_ascii=False)}")
        return True
    except Exception as e:
        print(f"❌ 工具执行失败: {e}")
        import traceback
        traceback.print_exc()
        return False

async def test_get_tasks_from_flowtask(user_id: str, access_token: str):
    """测试从 FlowTaskServer 获取任务"""
    print("\n" + "="*60)
    print("测试从 FlowTaskServer 获取任务")
    print("="*60)
    print(f"用户ID: {user_id}")
    print(f"Access Token: {access_token[:20] if access_token else 'None'}...")
    
    try:
        tasks = await get_tasks_from_flowtask(user_id, access_token)
        print(f"✅ 成功获取 {len(tasks)} 个任务")
        if tasks:
            print(f"   示例任务: {tasks[0].get('id', 'N/A')} - {tasks[0].get('title', 'N/A')[:50]}")
        return True, tasks
    except Exception as e:
        print(f"❌ 获取任务失败: {e}")
        import traceback
        traceback.print_exc()
        return False, []

async def test_get_tasks_handler(user_id: str, access_token: str):
    """测试 get_tasks 工具处理器"""
    print("\n" + "="*60)
    print("测试 get_tasks 工具处理器")
    print("="*60)
    
    test_cases = [
        {
            "name": "获取所有任务",
            "params": {}
        },
        {
            "name": "获取未完成的任务",
            "params": {"done": False}
        },
        {
            "name": "获取已完成的任务",
            "params": {"done": True}
        },
        {
            "name": "获取 2025 年的任务",
            "params": {"year": 2025}
        },
        {
            "name": "获取 2025 年 1 月的任务",
            "params": {"year": 2025, "month": 1}
        },
    ]
    
    success_count = 0
    for test_case in test_cases:
        print(f"\n--- {test_case['name']} ---")
        try:
            result = await get_tasks_handler(
                user_id=user_id,
                access_token=access_token,
                **test_case['params']
            )
            if result.get("success"):
                print(f"✅ 成功: {result.get('message', '')}")
                print(f"   任务数量: {result.get('count', 0)}")
            else:
                print(f"❌ 失败: {result.get('error', '未知错误')}")
        except Exception as e:
            print(f"❌ 异常: {e}")
            import traceback
            traceback.print_exc()
        else:
            success_count += 1
    
    print(f"\n测试完成: {success_count}/{len(test_cases)} 通过")
    return success_count == len(test_cases)

async def main():
    """主测试函数"""
    print("="*60)
    print("Flops 工具测试脚本")
    print("="*60)
    
    # 1. 测试 FlowTaskServer 连接
    server_ok = await test_flowtask_server_connection()
    if not server_ok:
        print("\n⚠️  FlowTaskServer 连接失败，将跳过 FlowTask 相关测试")
    
    # 2. 测试通用工具
    await test_get_current_time()
    await test_get_moon_phase()
    
    # 3. 测试 FlowTask 工具（如果服务器连接正常）
    if server_ok:
        # 获取 access_token
        access_token = TEST_ACCESS_TOKEN
        if not access_token:
            print(f"\n尝试从 Redis 获取用户 {TEST_USER_ID} 的 access_token...")
            access_token = get_user_access_token_from_redis(TEST_USER_ID)
        
        if access_token:
            # 测试直接调用 FlowTaskServer API
            await test_get_tasks_from_flowtask(TEST_USER_ID, access_token)
            
            # 测试工具处理器
            await test_get_tasks_handler(TEST_USER_ID, access_token)
        else:
            print(f"\n⚠️  无法获取 access_token，跳过 FlowTask 工具测试")
            print(f"   请确保用户 {TEST_USER_ID} 已在 FlowTask 中登录")
    
    print("\n" + "="*60)
    print("测试完成")
    print("="*60)

if __name__ == "__main__":
    # 检查命令行参数
    if len(sys.argv) > 1:
        TEST_USER_ID = sys.argv[1]
    if len(sys.argv) > 2:
        TEST_ACCESS_TOKEN = sys.argv[2]
    
    asyncio.run(main())

