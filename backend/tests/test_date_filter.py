"""
测试日期过滤功能
用于调试 get_tasks 工具的日期过滤逻辑
"""
import asyncio
import sys
import os
from pathlib import Path
from datetime import datetime

project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

from redis import Redis
from agent.tool_system.flowtask.tools import filter_tasks_by_date, parse_datetime
from agent.tool_system.flowtask.client import get_tasks_from_flowtask

# 配置
TEST_USER_ID = "steven"
TEST_ACCESS_TOKEN = None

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
            return token
    
    return None

async def test_parse_datetime():
    """测试日期解析函数"""
    print("="*60)
    print("测试日期解析函数")
    print("="*60)
    
    test_cases = [
        "2025-12-01T10:30:45.123456",
        "2025-12-01T10:30:45",
        "2025-12-01 10:30:45",
        "2025-12-01",
        "2025-01-15T08:00:00",
        None,
        "",
    ]
    
    for dt_str in test_cases:
        result = parse_datetime(dt_str)
        print(f"输入: {dt_str}")
        print(f"输出: {result}")
        if result:
            print(f"  年份: {result.year}, 月份: {result.month}, 日期: {result.day}")
        print()

async def test_date_filter():
    """测试日期过滤函数"""
    print("="*60)
    print("测试日期过滤函数")
    print("="*60)
    
    # 创建测试任务数据
    test_tasks = [
        {
            "id": "task1",
            "title": "任务1 - 2025-12-01",
            "enddatetime": "2025-12-01T10:30:45.123456",
            "done": False
        },
        {
            "id": "task2",
            "title": "任务2 - 2025-12-01",
            "enddatetime": "2025-12-01T15:00:00",
            "done": False
        },
        {
            "id": "task3",
            "title": "任务3 - 2025-12-02",
            "enddatetime": "2025-12-02T10:00:00",
            "done": False
        },
        {
            "id": "task4",
            "title": "任务4 - 2025-01-15",
            "enddatetime": "2025-01-15T08:00:00",
            "done": False
        },
        {
            "id": "task5",
            "title": "任务5 - 无日期",
            "done": False
        },
    ]
    
    test_cases = [
        {
            "name": "过滤 2025-12-01 (enddatetime)",
            "year": 2025,
            "month": 12,
            "day": 1,
            "date_field": "enddatetime",
            "expected_count": 2
        },
        {
            "name": "过滤 2025-12 (enddatetime)",
            "year": 2025,
            "month": 12,
            "day": None,
            "date_field": "enddatetime",
            "expected_count": 3
        },
        {
            "name": "过滤 2025 (enddatetime)",
            "year": 2025,
            "month": None,
            "day": None,
            "date_field": "enddatetime",
            "expected_count": 4
        },
    ]
    
    for test_case in test_cases:
        print(f"\n--- {test_case['name']} ---")
        filtered = filter_tasks_by_date(
            test_tasks,
            year=test_case["year"],
            month=test_case["month"],
            day=test_case["day"],
            date_field=test_case["date_field"]
        )
        print(f"过滤参数: year={test_case['year']}, month={test_case['month']}, day={test_case['day']}, date_field={test_case['date_field']}")
        print(f"结果数量: {len(filtered)} (期望: {test_case['expected_count']})")
        if len(filtered) != test_case['expected_count']:
            print(f"❌ 测试失败！")
            print(f"   实际结果:")
            for task in filtered:
                print(f"     - {task['id']}: {task.get('enddatetime', 'N/A')}")
        else:
            print(f"✅ 测试通过")
        print()

async def test_real_data():
    """测试真实数据"""
    print("="*60)
    print("测试真实数据")
    print("="*60)
    
    # 获取 access_token
    access_token = TEST_ACCESS_TOKEN
    if not access_token:
        print(f"尝试从 Redis 获取用户 {TEST_USER_ID} 的 access_token...")
        access_token = get_user_access_token_from_redis(TEST_USER_ID)
    
    if not access_token:
        print("❌ 无法获取 access_token，跳过真实数据测试")
        return
    
    print(f"✅ 获取到 access_token: {access_token[:20]}...")
    
    # 获取所有任务
    print("\n获取所有任务...")
    try:
        all_tasks = await get_tasks_from_flowtask(TEST_USER_ID, access_token)
        print(f"✅ 获取到 {len(all_tasks)} 个任务")
        
        # 检查任务的日期字段
        print("\n检查任务的日期字段...")
        date_fields = ["enddatetime", "startdatetime", "createddatetime", "lastediteddatetime"]
        for field in date_fields:
            tasks_with_field = [t for t in all_tasks if t.get(field)]
            print(f"  {field}: {len(tasks_with_field)} 个任务有此字段")
            if tasks_with_field:
                # 显示前几个示例
                for task in tasks_with_field[:3]:
                    print(f"    示例: {task.get('id', 'N/A')} - {task.get(field, 'N/A')}")
        
        # 测试过滤 2025-12-01
        print("\n--- 测试过滤 2025-12-01 (enddatetime) ---")
        filtered = filter_tasks_by_date(
            all_tasks,
            year=2025,
            month=12,
            day=1,
            date_field="enddatetime"
        )
        print(f"过滤结果: {len(filtered)} 个任务")
        
        if filtered:
            print("找到的任务:")
            for task in filtered[:10]:
                task_id = task.get("id", "N/A")
                title = task.get("title", "无标题")[:50]
                enddatetime = task.get("enddatetime", "N/A")
                print(f"  - {task_id}: {title} (enddatetime: {enddatetime})")
        else:
            print("❌ 没有找到任务")
            print("\n检查是否有 2025-12-01 的任务（所有日期字段）:")
            for task in all_tasks:
                for field in date_fields:
                    dt_str = task.get(field)
                    if dt_str:
                        dt = parse_datetime(dt_str)
                        if dt and dt.year == 2025 and dt.month == 12 and dt.day == 1:
                            print(f"  找到: {task.get('id', 'N/A')} - {field}: {dt_str}")
        
        # 测试过滤今天
        print("\n--- 测试过滤今天 ---")
        today = datetime.now()
        filtered_today = filter_tasks_by_date(
            all_tasks,
            year=today.year,
            month=today.month,
            day=today.day,
            date_field="enddatetime"
        )
        print(f"今天的任务 (enddatetime): {len(filtered_today)} 个")
        
        # 检查所有日期字段中是否有今天的任务
        print("\n检查所有日期字段中是否有今天的任务:")
        for field in date_fields:
            filtered = filter_tasks_by_date(
                all_tasks,
                year=today.year,
                month=today.month,
                day=today.day,
                date_field=field
            )
            print(f"  {field}: {len(filtered)} 个任务")
            if filtered:
                for task in filtered[:3]:
                    print(f"    示例: {task.get('id', 'N/A')} - {task.get(field, 'N/A')}")
        
    except Exception as e:
        print(f"❌ 获取任务失败: {e}")
        import traceback
        traceback.print_exc()

async def main():
    """主测试函数"""
    print("="*60)
    print("日期过滤功能测试")
    print("="*60)
    
    # 1. 测试日期解析
    await test_parse_datetime()
    
    # 2. 测试日期过滤（模拟数据）
    await test_date_filter()
    
    # 3. 测试真实数据
    if len(sys.argv) > 1:
        TEST_USER_ID = sys.argv[1]
    if len(sys.argv) > 2:
        TEST_ACCESS_TOKEN = sys.argv[2]
    
    await test_real_data()
    
    print("\n" + "="*60)
    print("测试完成")
    print("="*60)

if __name__ == "__main__":
    asyncio.run(main())

