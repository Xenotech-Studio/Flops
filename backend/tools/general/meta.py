"""general 工具包元数据（DOMAIN_INFO 条目：name / description / 打开时注入的 system_prompt）。

本包自持文案，`tools.packages` 发现汇总后注入 registry。纯数据，无 import。
"""

PACKAGES = [
    {
        "path": '/tools/general',
        "name": "通用工具包",
        "description": "时间、天气、农历（阴历）日历等；天气覆盖 Open-Meteo；农历支持公历与农历互转及节日公历日期（需 zhdate）。",
        "system_prompt": "",
    },
    {
        "path": '/tools/astro',
        "name": "天文工具包",
        "description": "月相等天文相关能力。",
        "system_prompt": "",
    },
]
