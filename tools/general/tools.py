"""
通用工具实现（时间、月相等、天气等）
"""
import json
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime as dt, date
from typing import Optional, Tuple

from tools.utils import truncate_tool_output

# 内网/本地 IP 不用于公网定位
def _is_private_or_local_ip(ip: Optional[str]) -> bool:
    if not ip or not isinstance(ip, str):
        return True
    ip = ip.strip()
    if ip in ("127.0.0.1", "::1", "localhost"):
        return True
    parts = ip.split(".")
    if len(parts) != 4:
        return True
    try:
        a, b, c, d = (int(x) for x in parts)
    except ValueError:
        return True
    if a == 10:
        return True
    if a == 172 and 16 <= b <= 31:
        return True
    if a == 192 and b == 168:
        return True
    return False


def _geo_by_ip(client_ip: str) -> Optional[dict]:
    """通过 ip-api.com 根据公网 IP 获取经纬度与城市（免费、无需 key）。"""
    url = f"http://ip-api.com/json/{urllib.parse.quote(client_ip)}?fields=status,lat,lon,city,regionName,country"
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            data = json.loads(resp.read().decode())
            if data.get("status") != "success":
                return None
            return {
                "latitude": data.get("lat"),
                "longitude": data.get("lon"),
                "city": data.get("city") or "",
                "region": data.get("regionName") or "",
                "country": data.get("country") or "",
            }
    except Exception:
        return None


def _geo_by_city(city: str) -> Optional[Tuple[float, float]]:
    """通过 Open-Meteo 地理编码根据城市名解析经纬度。"""
    url = "https://geocoding-api.open-meteo.com/v1/search?" + urllib.parse.urlencode({"name": city, "count": 1})
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            data = json.loads(resp.read().decode())
            results = data.get("results") or []
            if not results:
                return None
            r = results[0]
            return (float(r["latitude"]), float(r["longitude"]))
    except Exception:
        return None


# Open-Meteo 天气代码到简短描述的映射（WMO）
_WEATHER_CODE_MAP = {
    0: "晴",
    1: "大部晴朗",
    2: "局部多云",
    3: "多云",
    45: "雾",
    48: "雾凇",
    51: "毛毛雨",
    53: "毛毛雨",
    55: "毛毛雨",
    61: "小雨",
    63: "中雨",
    65: "大雨",
    71: "小雪",
    73: "中雪",
    75: "大雪",
    77: "雪粒",
    80: "小阵雨",
    81: "阵雨",
    82: "大阵雨",
    85: "小阵雪",
    86: "大阵雪",
    95: "雷暴",
    96: "雷暴伴小冰雹",
    99: "雷暴伴大冰雹",
}


# 默认请求的变量（与 Open-Meteo 文档一致）
_DEFAULT_CURRENT = "temperature_2m,relative_humidity_2m,weather_code,wind_speed_10m,precipitation"
_DEFAULT_DAILY = "temperature_2m_max,temperature_2m_min,temperature_2m_mean,precipitation_sum,weather_code"
_DEFAULT_HOURLY = "temperature_2m,precipitation,weather_code"


def _fetch_current(lat: float, lon: float) -> Optional[dict]:
    """Open-Meteo 当前天气（forecast API current 段）。"""
    params = {
        "latitude": lat,
        "longitude": lon,
        "current": _DEFAULT_CURRENT,
        "timezone": "auto",
    }
    url = "https://api.open-meteo.com/v1/forecast?" + urllib.parse.urlencode(params)
    try:
        with urllib.request.urlopen(url, timeout=10) as resp:
            data = json.loads(resp.read().decode())
            cur = data.get("current") or {}
            code = cur.get("weather_code", 0)
            return {
                "temperature_2m": cur.get("temperature_2m"),
                "relative_humidity_2m": cur.get("relative_humidity_2m"),
                "weather_code": code,
                "weather_desc": _WEATHER_CODE_MAP.get(code, "未知"),
                "wind_speed_10m": cur.get("wind_speed_10m"),
                "precipitation": cur.get("precipitation"),
                "time": cur.get("time"),
                "timezone": data.get("timezone"),
            }
    except Exception:
        return None


def _fetch_forecast_range(
    lat: float,
    lon: float,
    *,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    include_current: bool = True,
    daily_vars: Optional[str] = None,
    hourly_vars: Optional[str] = None,
) -> Optional[dict]:
    """Open-Meteo 预报 API：当前 + 可选日期区间（含过去几天与未来预报）。"""
    params = {
        "latitude": lat,
        "longitude": lon,
        "timezone": "auto",
    }
    if include_current:
        params["current"] = _DEFAULT_CURRENT
    if start_date and end_date:
        params["start_date"] = start_date
        params["end_date"] = end_date
    else:
        params["forecast_days"] = 7
    daily_vars = (daily_vars or _DEFAULT_DAILY).strip() or None
    hourly_vars = (hourly_vars or _DEFAULT_HOURLY).strip() or None
    if daily_vars:
        params["daily"] = daily_vars
    if hourly_vars:
        params["hourly"] = hourly_vars
    url = "https://api.open-meteo.com/v1/forecast?" + urllib.parse.urlencode(params)
    try:
        with urllib.request.urlopen(url, timeout=12) as resp:
            return json.loads(resp.read().decode())
    except Exception:
        return None


def _fetch_archive(
    lat: float,
    lon: float,
    start_date: str,
    end_date: str,
    *,
    daily_vars: Optional[str] = None,
    hourly_vars: Optional[str] = None,
) -> Optional[dict]:
    """Open-Meteo 历史天气 API（1940 年至今）。"""
    daily_vars = (daily_vars or _DEFAULT_DAILY).strip() or None
    hourly_vars = (hourly_vars or _DEFAULT_HOURLY).strip() or None
    params = {
        "latitude": lat,
        "longitude": lon,
        "start_date": start_date,
        "end_date": end_date,
        "timezone": "auto",
    }
    if daily_vars:
        params["daily"] = daily_vars
    if hourly_vars:
        params["hourly"] = hourly_vars
    url = "https://archive-api.open-meteo.com/v1/archive?" + urllib.parse.urlencode(params)
    try:
        with urllib.request.urlopen(url, timeout=15) as resp:
            return json.loads(resp.read().decode())
    except Exception:
        return None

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


def _resolve_location(
    city: Optional[str] = None,
    latitude: Optional[float] = None,
    longitude: Optional[float] = None,
    client_ip: Optional[str] = None,
) -> Tuple[Optional[float], Optional[float], str]:
    """解析位置，返回 (lat, lon, location_label)。无法解析时 raise 或返回 (None, None, '')，由调用方返回错误。"""
    lat, lon = None, None
    location_label = ""
    if city and isinstance(city, str) and city.strip():
        coords = _geo_by_city(city.strip())
        if coords:
            lat, lon = coords
            location_label = city.strip()
        else:
            return None, None, ""
    elif latitude is not None and longitude is not None:
        try:
            lat = float(latitude)
            lon = float(longitude)
            location_label = f"({lat:.4f}, {lon:.4f})"
        except (TypeError, ValueError):
            return None, None, ""
    elif client_ip and not _is_private_or_local_ip(client_ip):
        geo = _geo_by_ip(client_ip)
        if geo and geo.get("latitude") is not None and geo.get("longitude") is not None:
            lat = geo["latitude"]
            lon = geo["longitude"]
            parts = [p for p in [geo.get("city"), geo.get("region"), geo.get("country")] if p]
            location_label = ", ".join(parts) if parts else f"({lat:.4f}, {lon:.4f})"
    return lat, lon, location_label


async def get_weather_handler(
    city: Optional[str] = None,
    latitude: Optional[float] = None,
    longitude: Optional[float] = None,
    client_ip: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    include_current: Optional[bool] = None,
    daily: Optional[bool] = None,
    hourly: Optional[bool] = None,
    daily_variables: Optional[str] = None,
    hourly_variables: Optional[str] = None,
):
    """
    查询天气（Open-Meteo 全能力）：当前状况、指定日期区间的历史或预报。
    不指定 start_date/end_date 时仅返回当前天气；指定区间时使用历史 API（纯过去）或预报 API（含今天/未来），
    可按日(daily)或按小时(hourly)返回，变量可自定义或使用默认（温度、降水、天气现象等）。
    """
    lat, lon, location_label = _resolve_location(city=city, latitude=latitude, longitude=longitude, client_ip=client_ip)
    if lat is None or lon is None:
        if location_label == "" and (city or latitude is not None or longitude is not None):
            return truncate_tool_output({
                "success": False,
                "error": f"未找到城市「{city or ''}」对应的坐标或经纬度无效，请检查或改用经纬度。" if city else "经纬度格式无效。",
            })
        return truncate_tool_output({
            "success": False,
            "error": "未提供城市或经纬度，且当前无法根据网络位置定位。请指定 city 或 latitude/longitude。",
        })

    today = dt.now().date().isoformat()
    has_range = start_date and end_date and start_date.strip() and end_date.strip()

    if not has_range:
        # 仅当前
        weather = _fetch_current(lat, lon)
        if not weather:
            return truncate_tool_output({
                "success": False,
                "error": f"获取「{location_label}」当前天气失败，请稍后重试。",
            })
        desc = weather.get("weather_desc", "")
        temp = weather.get("temperature_2m")
        hum = weather.get("relative_humidity_2m")
        wind = weather.get("wind_speed_10m")
        msg = f"{location_label} 当前天气: {desc}"
        if temp is not None:
            msg += f"，气温 {temp}°C"
        if hum is not None:
            msg += f"，湿度 {hum}%"
        if wind is not None:
            msg += f"，风速 {wind} km/h"
        return truncate_tool_output({
            "success": True,
            "result": {"location": location_label, "current": weather},
            "message": msg,
        })

    start_date = start_date.strip()
    end_date = end_date.strip()
    request_daily = daily if daily is not None else True
    request_hourly = hourly if hourly is not None else False
    if not request_daily and not request_hourly:
        request_daily = True
    use_archive = end_date < today

    if use_archive:
        data = _fetch_archive(
            lat, lon, start_date, end_date,
            daily_vars=daily_variables if request_daily else None,
            hourly_vars=hourly_variables if request_hourly else None,
        )
    else:
        data = _fetch_forecast_range(
            lat, lon,
            start_date=start_date,
            end_date=end_date,
            include_current=include_current if include_current is not None else False,
            daily_vars=daily_variables if request_daily else None,
            hourly_vars=hourly_variables if request_hourly else None,
        )

    if not data:
        return truncate_tool_output({
            "success": False,
            "error": f"获取「{location_label}」{start_date}～{end_date} 天气数据失败，请稍后重试。",
        })

    # 只放入用户请求的粒度，避免 API 多返回 hourly 时把结果撑爆并触发全局截断
    out = {"location": location_label, "start_date": start_date, "end_date": end_date}
    if "current" in data and (include_current if include_current is not None else False):
        out["current"] = data["current"]
    if request_daily and "daily" in data:
        out["daily"] = data["daily"]
    if request_hourly and "hourly" in data:
        out["hourly"] = data["hourly"]
    if "timezone" in data:
        out["timezone"] = data["timezone"]

    summary = f"{location_label} {start_date}～{end_date}"
    if "daily" in out and out["daily"].get("time"):
        summary += f"，共 {len(out['daily']['time'])} 天"
    if "hourly" in out and out["hourly"].get("time"):
        summary += f"，{len(out['hourly']['time'])} 个时次"

    return truncate_tool_output({
        "success": True,
        "result": out,
        "message": summary,
    })

