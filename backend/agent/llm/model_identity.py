"""
模型 id 的「归属命名空间」方案：``<owner>:<market_id>``。

- ``owner``：拥有这套 key 的主体。
    - ``flops_official``：官方精选套餐，用后台服务器配置的订阅 key 路由。
    - ``<user_id>``：某个用户自配的第三方 key（BYOK，bring-your-own-key）。
- ``market_id``：市面真实模型 id（``openrouter/...`` / ``deepseek/...`` / ``dashscope/...`` 等），
  决定 provider 路由、api_base、litellm model 改写。

历史背景：老版所有供应商的所有模型在同一命名空间，靠市面 id 天然唯一来隔离。现在每个用户、
以及官方，都可以各配一套覆盖全市面的 key，需要再加一层 Flops 系统内的归属隔离。

切分约定（无歧义）：
- ``user_id`` 创建时即禁止包含 ``:``（见 server.py 建用户校验），``flops_official`` 同样无 ``:``/``/``。
- ``market_id`` 一定以 ``provider/`` 开头，含 ``/``。
- 因此「首个 ``:`` 且其左侧不含 ``/``」即 owner 分隔点；像 ``openrouter/google/gemma-3-27b-it:free``
  这种 market_id 自带的 ``:free`` 不会被误判为 owner（其左侧含 ``/``）。
"""
from __future__ import annotations

OFFICIAL_OWNER = "flops_official"


def split_owner(full_id: str) -> tuple[str | None, str]:
    """``<owner>:<market_id>`` → ``(owner, market_id)``。

    若不是 owner 限定形态（老的 bare market id），返回 ``(None, market_id)``。
    """
    s = (full_id or "").strip()
    if not s:
        return (None, "")
    idx = s.find(":")
    if idx > 0 and "/" not in s[:idx]:
        return (s[:idx], s[idx + 1 :])
    return (None, s)


def market_id_of(full_id: str) -> str:
    """取 ``full_id`` 的市面 id 部分（无 owner 时即原值）。"""
    return split_owner(full_id)[1]


def owner_of(full_id: str) -> str | None:
    """取 ``full_id`` 的 owner（无 owner 限定时为 None）。"""
    return split_owner(full_id)[0]


def make_model_id(owner: str, market_id: str) -> str:
    """``(owner, market_id)`` → ``<owner>:<market_id>``。owner 为空则退回 bare market id。"""
    o = (owner or "").strip()
    m = (market_id or "").strip()
    if not o:
        return m
    return f"{o}:{m}"


def is_official(owner: str | None) -> bool:
    return owner == OFFICIAL_OWNER


def with_same_owner(full_id: str, other_market_id: str) -> str:
    """把 ``other_market_id`` 套上 ``full_id`` 的 owner（用于辅助模型继承主模型的 key 来源）。"""
    owner, _ = split_owner(full_id)
    return make_model_id(owner, other_market_id) if owner else other_market_id


__all__ = [
    "OFFICIAL_OWNER",
    "is_official",
    "make_model_id",
    "market_id_of",
    "owner_of",
    "split_owner",
    "with_same_owner",
]
