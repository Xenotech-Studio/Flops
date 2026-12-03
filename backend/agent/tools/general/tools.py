"""
通用工具实现（时间、月相等、天气等）
"""
import asyncio
import json
import ssl
import urllib.parse
from datetime import date, datetime as dt
from typing import Any, Dict, Optional, Tuple, cast

import httpx

from agent.tools.output_truncate import truncate_tool_output
from infra.time_policy import DEFAULT_USER_TIME_ZONE, utc_now, zone_for

# ip-api / open-meteo 等地理天气 API 直连可达：trust_env=False 强制不走代理，免被进程 proxy env 污染
# （等价于原 ProxyHandler({})）；follow_redirects=True 对齐 urllib.request 默认重定向行为。
# 复用一次构建好的 SSLContext，避免每次请求在事件循环上同步加载 CA 证书。
_WEATHER_SSL_CONTEXT: Optional[ssl.SSLContext] = None


async def _get_weather_ssl_context() -> ssl.SSLContext:
    global _WEATHER_SSL_CONTEXT
    ctx = _WEATHER_SSL_CONTEXT
    if ctx is None:
        ctx = await asyncio.to_thread(httpx.create_ssl_context, trust_env=False)
        _WEATHER_SSL_CONTEXT = ctx
    return ctx


async def _create_http_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        trust_env=False,
        follow_redirects=True,
        verify=await _get_weather_ssl_context(),
    )


async def _http_get_json(
    url: str,
    *,
    timeout: float,
    client: Optional[httpx.AsyncClient] = None,
) -> Optional[Dict[str, Any]]:
    try:
        if client is not None:
            resp = await client.get(url, timeout=timeout)
        else:
            async with await _create_http_client() as local_client:
                resp = await local_client.get(url, timeout=timeout)
        resp.raise_for_status()
        data: Any = json.loads(resp.content.decode())
        return cast(Dict[str, Any], data) if isinstance(data, dict) else None
    except Exception:
        return None

# 农历库（可选依赖）：pip install zhdate
ZhDate: Any = None
try:
    from zhdate import ZhDate as _ZhDateImpl  # pyright: ignore[reportMissingTypeStubs] —— 三方库无类型桩，运行时已安装
    ZhDate = _ZhDateImpl
    _ZHDATE_AVAILABLE = True
except ImportError:
    _ZHDATE_AVAILABLE = False  # pyright: ignore[reportConstantRedefinition] —— 与 try 分支同名重赋值：二选一的模块加载期一次性初始化，非运行时可变状态

# 常见农历节日：名称 -> (农历月, 农历日)
LUNAR_FESTIVALS = {
    "春节": (1, 1),
    "元宵": (1, 15),
    "元宵节": (1, 15),
    "端午": (5, 5),
    "端午节": (5, 5),
    "七夕": (7, 7),
    "七夕节": (7, 7),
    "中秋": (8, 15),
    "中秋节": (8, 15),
    "重阳": (9, 9),
    "重阳节": (9, 9),
}

# 内网/本地 IP 不用于公网定位
def _is_private_or_local_ip(ip: Optional[str]) -> bool:
    if not ip:
        return True
    ip = ip.strip()
    if ip in ("127.0.0.1", "::1", "localhost"):
        return True
    parts = ip.split(".")
    if len(parts) != 4:
        return True
    try:
        a, b, _c, _d = (int(x) for x in parts)
    except ValueError:
        return True
    if a == 10:
        return True
    if a == 172 and 16 <= b <= 31:
        return True
    if a == 192 and b == 168:
        return True
    return False


async def _geo_by_ip(
    client_ip: str,
    *,
    client: Optional[httpx.AsyncClient] = None,
) -> Optional[Dict[str, Any]]:
    """通过 ip-api.com 根据公网 IP 获取经纬度与城市（免费、无需 key）。"""
    url = f"http://ip-api.com/json/{urllib.parse.quote(client_ip)}?fields=status,lat,lon,city,regionName,country"
    data = await _http_get_json(url, timeout=5, client=client)
    if not data or data.get("status") != "success":
        return None
    return {
        "latitude": data.get("lat"),
        "longitude": data.get("lon"),
        "city": data.get("city") or "",
        "region": data.get("regionName") or "",
        "country": data.get("country") or "",
    }


async def _geo_by_city(
    city: str,
    *,
    client: Optional[httpx.AsyncClient] = None,
) -> Optional[Tuple[float, float]]:
    """通过 Open-Meteo 地理编码根据城市名解析经纬度。"""
    url = "https://geocoding-api.open-meteo.com/v1/search?" + urllib.parse.urlencode({"name": city, "count": 1})
    data = await _http_get_json(url, timeout=5, client=client)
    if not data:
        return None
    try:
        results: list[Any] = data.get("results") or []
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


async def _fetch_current(
    lat: float,
    lon: float,
    *,
    client: Optional[httpx.AsyncClient] = None,
) -> Optional[Dict[str, Any]]:
    """Open-Meteo 当前天气（forecast API current 段）。"""
    params = {
        "latitude": lat,
        "longitude": lon,
        "current": _DEFAULT_CURRENT,
        "timezone": "auto",
    }
    url = "https://api.open-meteo.com/v1/forecast?" + urllib.parse.urlencode(params)
    data = await _http_get_json(url, timeout=10, client=client)
    if not data:
        return None
    try:
        cur: Dict[str, Any] = data.get("current") or {}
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


async def _fetch_forecast_range(
    lat: float,
    lon: float,
    *,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    include_current: bool = True,
    daily_vars: Optional[str] = None,
    hourly_vars: Optional[str] = None,
    client: Optional[httpx.AsyncClient] = None,
) -> Optional[Dict[str, Any]]:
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
    return await _http_get_json(url, timeout=12, client=client)


async def _fetch_archive(
    lat: float,
    lon: float,
    start_date: str,
    end_date: str,
    *,
    daily_vars: Optional[str] = None,
    hourly_vars: Optional[str] = None,
    client: Optional[httpx.AsyncClient] = None,
) -> Optional[Dict[str, Any]]:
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
    return await _http_get_json(url, timeout=15, client=client)

def calculate_moon_phase(
    year: Optional[int] = None,
    month: Optional[int] = None,
    day: Optional[int] = None,
    *,
    time_zone: str = DEFAULT_USER_TIME_ZONE,
) -> Dict[str, Any]:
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
        now = utc_now().astimezone(zone_for(time_zone))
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
    except (ValueError, TypeError):
        now = utc_now().astimezone(zone_for(time_zone))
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

async def get_current_time_handler(*, time_zone: str = DEFAULT_USER_TIME_ZONE):
    """获取当前用户 IANA 时区中的当前时间（带明确 offset）。"""
    current_time = utc_now().astimezone(zone_for(time_zone)).isoformat()
    result = {
        "success": True,
        "result": current_time,
        "message": f"当前时间: {current_time}"
    }
    return truncate_tool_output(result)

async def get_moon_phase_handler(
    year: int,
    month: int,
    day: int,
    *,
    time_zone: str = DEFAULT_USER_TIME_ZONE,
):
    """获取月相信息"""
    moon_phase_info = calculate_moon_phase(
        year=year, month=month, day=day, time_zone=time_zone
    )
    result = {
        "success": True,
        "result": moon_phase_info,
        "message": f"{moon_phase_info['phase_emoji']} {moon_phase_info['date']} 的月相是: {moon_phase_info['phase_name']} (月相百分比: {moon_phase_info['phase_percent']}%)"
    }
    return truncate_tool_output(result)


def _lunar_festival_on_date(lunar_month: int, lunar_day: int) -> Optional[str]:
    """农历月日对应的节日名（若有）。"""
    for name, (m, d) in LUNAR_FESTIVALS.items():
        if (m, d) == (lunar_month, lunar_day):
            return name
    return None


async def get_lunar_calendar_handler(
    solar_date: Optional[str] = None,
    lunar_year: Optional[int] = None,
    lunar_month: Optional[int] = None,
    lunar_day: Optional[int] = None,
    leap_month: Optional[bool] = None,
    festival: Optional[str] = None,
    festival_year: Optional[int] = None,
):
    """
    农历（阴历）日历查询：公历与农历互转、某年春节/端午/中秋等节日的公历日期。
    依赖 zhdate（pip install zhdate），支持约 1900–2100 年。
    """
    if not _ZHDATE_AVAILABLE:
        return truncate_tool_output({
            "success": False,
            "error": "未安装农历库 zhdate。请在运行环境中执行: pip install zhdate",
        })

    # 1) 某年某农历节日的公历日期（如「2026年春节是几号」）
    if festival and festival_year is not None:
        key = festival.strip()
        if key not in LUNAR_FESTIVALS:
            keys = "、".join(sorted(set(k for k in LUNAR_FESTIVALS.keys() if len(k) <= 3)))
            return truncate_tool_output({
                "success": False,
                "error": f"不支持的节日名称「{festival}」。支持: {keys}",
            })
        try:
            y = int(festival_year)
            m, d = LUNAR_FESTIVALS[key]
            z = ZhDate(y, m, d)
            g = z.to_datetime().date()
            name_cn = z.chinese()
            return truncate_tool_output({
                "success": True,
                "result": {
                    "festival": key,
                    "festival_year_lunar": y,
                    "solar_date": g.isoformat(),
                    "lunar_display": name_cn,
                },
                "message": f"{y}年{key}是公历 {g.isoformat()}（{name_cn}）",
            })
        except (ValueError, TypeError) as e:
            return truncate_tool_output({
                "success": False,
                "error": f"日期无效或超出支持范围（约1900–2100）: {e}",
            })

    # 2) 公历 -> 农历（如「今天农历几号」「2025-01-29 是农历几号」）
    if solar_date:
        try:
            parts = solar_date.strip().split("-")
            if len(parts) != 3:
                raise ValueError("solar_date 格式应为 YYYY-MM-DD")
            y, m, d = int(parts[0]), int(parts[1]), int(parts[2])
            g = date(y, m, d)
            z = ZhDate.from_datetime(dt.combine(g, dt.min.time()))
            lunar_m, lunar_d = z.lunar_month, z.lunar_day
            is_leap = getattr(z, "leap_month", False)
            name_cn = z.chinese()
            fest = _lunar_festival_on_date(lunar_m, lunar_d)
            out: Dict[str, Any] = {
                "solar_date": g.isoformat(),
                "lunar_year": z.lunar_year,
                "lunar_month": lunar_m,
                "lunar_day": lunar_d,
                "leap_month": is_leap,
                "lunar_display": name_cn,
            }
            if fest:
                out["festival"] = fest
            msg = f"{g.isoformat()} 对应农历 {name_cn}"
            if fest:
                msg += f"（{fest}）"
            return truncate_tool_output({"success": True, "result": out, "message": msg})
        except (ValueError, TypeError) as e:
            return truncate_tool_output({
                "success": False,
                "error": f"公历日期无效或超出支持范围: {e}",
            })

    # 3) 农历 -> 公历（如「农历2025正月初一公历是几号」）
    if lunar_year is not None and lunar_month is not None and lunar_day is not None:
        try:
            y = int(lunar_year)
            m = int(lunar_month)
            d = int(lunar_day)
            leap = bool(leap_month) if leap_month is not None else False
            z = ZhDate(y, m, d, leap_month=leap)
            g = z.to_datetime().date()
            name_cn = z.chinese()
            fest = _lunar_festival_on_date(m, d)
            out: Dict[str, Any] = {
                "lunar_year": y,
                "lunar_month": m,
                "lunar_day": d,
                "leap_month": leap,
                "solar_date": g.isoformat(),
                "lunar_display": name_cn,
            }
            if fest:
                out["festival"] = fest
            msg = f"农历 {name_cn} 对应公历 {g.isoformat()}"
            if fest:
                msg += f"（{fest}）"
            return truncate_tool_output({"success": True, "result": out, "message": msg})
        except (ValueError, TypeError) as e:
            return truncate_tool_output({
                "success": False,
                "error": f"农历日期无效或超出支持范围（约1900–2100）: {e}",
            })

    return truncate_tool_output({
        "success": False,
        "error": "请提供：solar_date（公历 YYYY-MM-DD）、或 lunar_year+lunar_month+lunar_day（农历年月日）、或 festival+festival_year（如春节+2026）。",
    })


async def _resolve_location(
    city: Optional[str] = None,
    latitude: Optional[float] = None,
    longitude: Optional[float] = None,
    client_ip: Optional[str] = None,
    *,
    client: Optional[httpx.AsyncClient] = None,
) -> Tuple[Optional[float], Optional[float], str]:
    """解析位置，返回 (lat, lon, location_label)。无法解析时 raise 或返回 (None, None, '')，由调用方返回错误。"""
    lat, lon = None, None
    location_label = ""
    if city and city.strip():
        coords = await _geo_by_city(city.strip(), client=client)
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
        geo = await _geo_by_ip(client_ip, client=client)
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
    time_zone: str = DEFAULT_USER_TIME_ZONE,
):
    """
    查询天气（Open-Meteo 全能力）：当前状况、指定日期区间的历史或预报。
    不指定 start_date/end_date 时仅返回当前天气；指定区间时使用历史 API（纯过去）或预报 API（含今天/未来），
    可按日(daily)或按小时(hourly)返回，变量可自定义或使用默认（温度、降水、天气现象等）。
    """
    async with await _create_http_client() as client:
        lat, lon, location_label = await _resolve_location(
            city=city,
            latitude=latitude,
            longitude=longitude,
            client_ip=client_ip,
            client=client,
        )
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

        today = utc_now().astimezone(zone_for(time_zone)).date().isoformat()
        has_range = start_date and end_date and start_date.strip() and end_date.strip()

        if not has_range:
            # 仅当前
            weather = await _fetch_current(lat, lon, client=client)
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

        assert start_date is not None and end_date is not None
        start_date = start_date.strip()
        end_date = end_date.strip()
        request_daily = daily if daily is not None else True
        request_hourly = hourly if hourly is not None else False
        if not request_daily and not request_hourly:
            request_daily = True
        use_archive = end_date < today

        if use_archive:
            data = await _fetch_archive(
                lat, lon, start_date, end_date,
                daily_vars=daily_variables if request_daily else None,
                hourly_vars=hourly_variables if request_hourly else None,
                client=client,
            )
        else:
            data = await _fetch_forecast_range(
                lat, lon,
                start_date=start_date,
                end_date=end_date,
                include_current=include_current if include_current is not None else False,
                daily_vars=daily_variables if request_daily else None,
                hourly_vars=hourly_variables if request_hourly else None,
                client=client,
            )

    if not data:
        return truncate_tool_output({
            "success": False,
            "error": f"获取「{location_label}」{start_date}～{end_date} 天气数据失败，请稍后重试。",
        })

    # 只放入用户请求的粒度，避免 API 多返回 hourly 时把结果撑爆并触发全局截断
    out: Dict[str, Any] = {"location": location_label, "start_date": start_date, "end_date": end_date}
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

# ── 工具 schema 常量（本模块 handler 的 function schema；从 tools/__init__.py 迁入）──
TOOL_GET_CURRENT_TIME: Dict[str, Any] = {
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
}

TOOL_GET_MOON_PHASE = {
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

TOOL_GET_WEATHER: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": "查询天气（Open-Meteo 全能力）。位置：可指定 city 或 latitude/longitude，都不指定则按当前请求公网 IP 定位。时间：不填 start_date/end_date 时仅返回当前天气；填写 start_date 与 end_date（YYYY-MM-DD）时返回该区间的历史或预报（纯过去用历史 API，含今天/未来用预报 API）。可同时要日聚合(daily)、逐小时(hourly)，变量可用 daily_variables/hourly_variables 指定或使用默认（温度、降水、天气现象等）。",
        "parameters": {
            "type": "object",
            "properties": {
                "city": {
                    "type": "string",
                    "description": "城市名（可选），如「北京」「Shanghai」。与经纬度二选一；都不提供则按 IP 定位。",
                },
                "latitude": {
                    "type": "number",
                    "description": "纬度（可选），与 longitude 一起使用。",
                },
                "longitude": {
                    "type": "number",
                    "description": "经度（可选），与 latitude 一起使用。",
                },
                "start_date": {
                    "type": "string",
                    "description": "区间开始日期，YYYY-MM-DD。与 end_date 同时提供时返回该区间天气（历史或预报），否则仅返回当前天气。",
                },
                "end_date": {
                    "type": "string",
                    "description": "区间结束日期，YYYY-MM-DD。与 start_date 同时使用。",
                },
                "include_current": {
                    "type": "boolean",
                    "description": "在请求了 start_date/end_date 时，是否同时包含当前时刻天气。默认 false。",
                },
                "daily": {
                    "type": "boolean",
                    "description": "区间数据是否包含日聚合（日最高/最低/平均温、降水等）。有区间时默认 true。",
                },
                "hourly": {
                    "type": "boolean",
                    "description": "区间数据是否包含逐小时数据。有区间时默认 false（数据量较大）。",
                },
                "daily_variables": {
                    "type": "string",
                    "description": "日变量列表，逗号分隔，如 temperature_2m_max,temperature_2m_min,precipitation_sum。不填则用默认（温度、降水、天气码）。",
                },
                "hourly_variables": {
                    "type": "string",
                    "description": "小时变量列表，逗号分隔，如 temperature_2m,precipitation,weather_code。不填则用默认。",
                },
            },
            "required": [],
        },
    },
}

TOOL_GET_LUNAR_CALENDAR: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "get_lunar_calendar",
        "description": "查询农历（阴历）日历：公历与农历互转、某年春节/端午/中秋等节日的公历日期。支持约1900–2100年。三种用法任选其一：① solar_date（公历 YYYY-MM-DD）→ 得到农历日期及是否节日；② lunar_year + lunar_month + lunar_day（农历年月日，闰月可设 leap_month=true）→ 得到公历日期；③ festival + festival_year（如春节、端午、中秋、元宵、七夕、重阳 + 年份）→ 得到该年该节日的公历日期。",
        "parameters": {
            "type": "object",
            "properties": {
                "solar_date": {
                    "type": "string",
                    "description": "公历日期 YYYY-MM-DD。传入则返回该日对应的农历日期及是否为常见节日。",
                },
                "lunar_year": {
                    "type": "integer",
                    "description": "农历年。与 lunar_month、lunar_day 一起使用，得到对应公历日期。",
                },
                "lunar_month": {
                    "type": "integer",
                    "description": "农历月（1–12）。与 lunar_year、lunar_day 一起使用。",
                },
                "lunar_day": {
                    "type": "integer",
                    "description": "农历日。与 lunar_year、lunar_month 一起使用。",
                },
                "leap_month": {
                    "type": "boolean",
                    "description": "是否为闰月。仅在与农历年月日一起使用时有效。",
                },
                "festival": {
                    "type": "string",
                    "description": "农历节日名：春节、元宵/元宵节、端午/端午节、七夕/七夕节、中秋/中秋节、重阳/重阳节。与 festival_year 一起使用，得到该年该节日的公历日期。",
                },
                "festival_year": {
                    "type": "integer",
                    "description": "农历年份。与 festival 一起使用，如查询「2026年春节是几号」则 festival=春节、festival_year=2026。",
                },
            },
            "required": [],
        },
    },
}
