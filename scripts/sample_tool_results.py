#!/usr/bin/env python3
"""
临时脚本：直接调用各测试工具的 handler，采样返回结构，用于设计 GUI 友好展示。
运行：cd Flops && python scripts/sample_tool_results.py
"""
import asyncio
import json
import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tools.general.tools import (
    get_current_time_handler,
    get_moon_phase_handler,
    get_lunar_calendar_handler,
)


async def main():
    print("=== get_current_time ===")
    r = await get_current_time_handler()
    print(json.dumps(r, ensure_ascii=False, indent=2))

    print("\n=== get_moon_phase (2025-03-02) ===")
    r = await get_moon_phase_handler(2025, 3, 2)
    print(json.dumps(r, ensure_ascii=False, indent=2))

    print("\n=== get_lunar_calendar (festival=春节, year=2025) ===")
    r = await get_lunar_calendar_handler(festival="春节", festival_year=2025)
    print(json.dumps(r, ensure_ascii=False, indent=2))

    print("\n=== get_lunar_calendar (solar_date=2025-01-29) ===")
    r = await get_lunar_calendar_handler(solar_date="2025-01-29")
    print(json.dumps(r, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
