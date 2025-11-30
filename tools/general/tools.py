"""
通用工具实现（时间、月相等）
"""
from datetime import datetime as dt, date
from tools.utils import truncate_tool_output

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
    # 如果没有提供完整的日期参数，使用当前日期
    if year is None or month is None or day is None:
        now = dt.now()
        year = year if year is not None else now.year
        month = month if month is not None else now.month
        day = day if day is not None else now.day
    
    # 验证并创建日期对象
    try:
        if not (1 <= month <= 12):
            raise ValueError(f"月份必须在1-12之间，当前值: {month}")
        if not (1 <= day <= 31):
            raise ValueError(f"日期必须在1-31之间，当前值: {day}")
        target_date = date(year, month, day)
    except (ValueError, TypeError) as e:
        now = dt.now()
        target_date = now.date()
        year = now.year
        month = now.month
        day = now.day
    
    # 使用一个已知的新月日期作为参考点
    reference_new_moon = date(2024, 11, 1)
    days_diff = (target_date - reference_new_moon).days
    lunar_cycle = 29.53059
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

async def get_current_time_handler():
    """获取当前时间"""
    current_time = dt.now().isoformat()
    result = {
        "success": True,
        "result": current_time,
        "message": f"当前时间: {current_time}"
    }
    return truncate_tool_output(result)

async def get_moon_phase_handler(year: int, month: int, day: int):
    """获取月相信息"""
    moon_phase_info = calculate_moon_phase(year=year, month=month, day=day)
    result = {
        "success": True,
        "result": moon_phase_info,
        "message": f"{moon_phase_info['phase_emoji']} {moon_phase_info['date']} 的月相是: {moon_phase_info['phase_name']} (月相百分比: {moon_phase_info['phase_percent']}%)"
    }
    return truncate_tool_output(result)

