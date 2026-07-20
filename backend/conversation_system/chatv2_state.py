"""Compatibility shim — moved to ``flops_agent.run.state``.

Kept so ``from conversation_system.chatv2_state import ChatV2RunMeta, ChatV2RunStore``
keeps working after the chat_v2 detached-run-state kernel extraction.
"""
from flops_agent.run.state import *  # noqa: F401,F403
from flops_agent.run.state import ChatV2RunMeta, ChatV2RunStore  # noqa: F401
