"""
快速检查脚本 - 诊断连接问题
"""
import asyncio
import sys
import os
from pathlib import Path

project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

import httpx
from redis import Redis

# 检查配置
def check_config():
    """检查配置"""
    print("="*60)
    print("1. 检查配置")
    print("="*60)
    
    # 检查 FlowTaskServer URL
    try:
        from config import FLOWTASK_SERVER_URL
        print(f"✅ 从 config.py 读取: FLOWTASK_SERVER_URL = {FLOWTASK_SERVER_URL}")
    except ImportError:
        url = os.getenv("FLOWTASK_SERVER_URL", "https://task.xenotech.studio")
        print(f"⚠️  使用默认值: FLOWTASK_SERVER_URL = {url}")
        print("   提示: 可以在 config.py 中设置 FLOWTASK_SERVER_URL")
    
    # 检查 Redis
    try:
        redis = Redis(host='localhost', port=6379, db=7)
        redis.ping()
        print("✅ Redis 连接正常")
    except Exception as e:
        print(f"❌ Redis 连接失败: {e}")
        return False
    
    return True

async def check_flowtask_server():
    """检查 FlowTaskServer"""
    print("\n" + "="*60)
    print("2. 检查 FlowTaskServer")
    print("="*60)
    
    try:
        from agent.tools.flowtask.client import FLOWTASK_SERVER_URL
    except:
        FLOWTASK_SERVER_URL = os.getenv("FLOWTASK_SERVER_URL", "https://task.xenotech.studio")
    
    print(f"尝试连接: {FLOWTASK_SERVER_URL}")
    
    # 测试多个端点
    endpoints = [
        "/api/users?super_command=just%20do%20it",
        "/api/projects",
        "/",
    ]
    
    async with httpx.AsyncClient(trust_env=False) as client:
        for endpoint in endpoints:
            try:
                url = f"{FLOWTASK_SERVER_URL}{endpoint}"
                print(f"\n测试: {url}")
                response = await client.get(url, timeout=3.0)
                print(f"✅ 连接成功 (状态码: {response.status_code})")
                return True
            except httpx.ConnectError:
                print(f"❌ 连接失败: 无法连接到服务器")
            except httpx.TimeoutException:
                print(f"❌ 连接超时")
            except Exception as e:
                print(f"❌ 错误: {e}")
    
    print(f"\n💡 建议:")
    print(f"   1. 确保 FlowTaskServer 正在运行")
    print(f"   2. 检查 URL 是否正确: {FLOWTASK_SERVER_URL}")
    print(f"   3. 检查防火墙/网络设置")
    return False

def check_redis_tokens(user_id: str = "steven"):
    """检查 Redis 中的 access_token"""
    print("\n" + "="*60)
    print(f"3. 检查 Redis 中的 access_token (用户: {user_id})")
    print("="*60)
    
    try:
        redis = Redis(host='localhost', port=6379, db=7, decode_responses=False)
        
        # 查找用户的 token
        pattern = f"access_token:{user_id}:*"
        keys = redis.keys(pattern)
        
        if not keys:
            print(f"❌ 未找到用户 {user_id} 的 access_token")
            print(f"   提示: 请在 FlowTask 中登录用户 {user_id}")
            return None
        
        print(f"✅ 找到 {len(keys)} 个 access_token")
        for key in keys:
            token = key.decode('utf-8').split(":")[-1]
            device = redis.get(key).decode('utf-8')
            print(f"   Token: {token[:20]}... (设备: {device})")
        
        # 返回第一个 token
        first_key = keys[0]
        token = first_key.decode('utf-8').split(":")[-1]
        return token
    except Exception as e:
        print(f"❌ 检查失败: {e}")
        return None

async def main():
    """主函数"""
    print("\n" + "="*60)
    print("Flops 快速诊断工具")
    print("="*60)
    
    # 1. 检查配置
    if not check_config():
        print("\n❌ 配置检查失败，请修复后重试")
        return
    
    # 2. 检查 FlowTaskServer
    server_ok = await check_flowtask_server()
    
    # 3. 检查 access_token
    user_id = sys.argv[1] if len(sys.argv) > 1 else "steven"
    token = check_redis_tokens(user_id)
    
    # 总结
    print("\n" + "="*60)
    print("诊断总结")
    print("="*60)
    if server_ok:
        print("✅ FlowTaskServer: 连接正常")
    else:
        print("❌ FlowTaskServer: 连接失败")
    
    if token:
        print(f"✅ Access Token: 已找到 (用户: {user_id})")
    else:
        print(f"❌ Access Token: 未找到 (用户: {user_id})")
    
    if server_ok and token:
        print("\n✅ 所有检查通过，可以运行完整测试:")
        print(f"   python tests/manual_flowtask_tools.py {user_id}")
    else:
        print("\n⚠️  存在问题，请先修复后再测试")

if __name__ == "__main__":
    asyncio.run(main())

