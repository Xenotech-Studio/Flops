"""inbox SSE 广播槽位：server.py 在 startup 注入实现，其它包调用时读。

signature 一律 ``async (user_id: str, ...) -> None``；未注入（None）时调用方跳过。
"""
from __future__ import annotations

from typing import Any, Awaitable, Callable, Optional

#: 让同 user 的所有侧栏长连发一条 sidebar_refresh（其它标签页 silent-refresh 列表/项目/文件夹）。
#: ``(user_id, reason="structure")``
inbox_sidebar_refresh_emitter: Optional[Callable[..., Any]] = None

#: 远程听写（跨设备语音输入）的 begin/result/done 帧广播，电脑端按 forward_device_id 过滤后渲染灰字。
#: ``(user_id, payload)``
remote_dictation_emitter: Optional[Callable[..., Any]] = None

#: 手机前台时（APNs 被压掉）把远程麦克风邀请 tee 到 inbox SSE，FlopsMobile 弹应用内确认卡。
#: ``(user_id, payload)``
remote_mic_invite_emitter: Optional[Callable[..., Any]] = None

#: 内建浏览器在线代理方案/激活变更广播（方案更新、激活切换、分享 token 撤销）。
#: ``(user_id, payload)``
cobrowser_proxy_preference_emitter: Optional[Callable[..., Any]] = None

#: Invalidate persisted message history for every inbox connection owned by the user.
conversation_history_changed: Optional[Callable[[str, str], Awaitable[None]]] = None
