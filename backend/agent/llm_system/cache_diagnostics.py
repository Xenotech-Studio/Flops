"""Opt-in, tenant-bound subscription wire diagnostics. Default off; no prompts or credentials.

A local operator may create a mode-0600 /tmp/flops-siwc-cache-observe.json with
user_id, conversation_id, nonce (32 hex chars), expires_at (within one hour),
max_requests (1..12), and used (initially 0). Each reservation atomically consumes
one slot. Codex uses a separate /tmp/flops-codex-cache-observe.json with the same
contract. Deleting/expiring either file disables its observation without a reload.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import stat
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, cast

_CONTROL = Path('/tmp/flops-siwc-cache-observe.json')
_CODEX_CONTROL = Path('/tmp/flops-codex-cache-observe.json')
CACHE_DIAGNOSTIC_KWARG = '_flops_cache_probe'
_NUMBER_FIELDS = frozenset({'input_tokens', 'output_tokens', 'total_tokens',
    'cached_tokens', 'cache_write_tokens', 'reasoning_tokens', 'ttl_30m_tokens', 'ttl_12h_tokens'})
_DETAIL_FIELDS = frozenset({'input_tokens_details', 'output_tokens_details', 'cache_write_tokens_details'})


def safe_usage(value: Any) -> Dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    out: Dict[str, Any] = {}
    for key, child in cast(Dict[str, Any], value).items():
        if key in _NUMBER_FIELDS and type(child) is int and child >= 0:
            out[key] = child
        elif key in _DETAIL_FIELDS and isinstance(child, dict):
            out[key] = safe_usage(child)
    return out


def _encoded(value: Any) -> bytes:
    # Same compact JSON order as the HTTP encoder; arrays and schema order are not sorted.
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode()


def _fingerprint(value: Any) -> Dict[str, Any]:
    encoded = _encoded(value)
    return {'sha256': hashlib.sha256(encoded).hexdigest(), 'bytes': len(encoded)}


def wire_fingerprint(payload: Mapping[str, Any]) -> Dict[str, Any]:
    """Fixed field allowlist; content/tool arguments/summary/ciphertext are only hashed."""
    instructions = str(payload.get('instructions') or '')
    items = payload.get('input')
    tools = payload.get('tools')
    item_list = cast(list[Any], items) if isinstance(items, list) else []
    tool_list = cast(list[Any], tools) if isinstance(tools, list) else []
    rows: list[Dict[str, Any]] = []
    for item in item_list[:4096]:
        row = _fingerprint(item)
        if isinstance(item, dict):
            item = cast(Dict[str, Any], item)
            if item.get('role') in ('system', 'developer', 'user', 'assistant'):
                row['role'] = item['role']
            if item.get('type') in ('message', 'function_call', 'function_call_output', 'reasoning'):
                row['type'] = item['type']
        rows.append(row)
    reasoning = payload.get('reasoning')
    reasoning = cast(Dict[str, Any], reasoning) if isinstance(reasoning, dict) else {}
    return {'instructions': _fingerprint(instructions),
            'instruction_parts': [_fingerprint(part) for part in instructions.split('\n\n')[:4096]],
            'tools': _fingerprint(tool_list), 'tool_items': [_fingerprint(t) for t in tool_list[:512]],
            'input': rows, 'input_count': len(item_list), 'tool_count': len(tool_list),
            'payload': _fingerprint(payload),
            'settings': _fingerprint({k: v for k, v in payload.items() if k not in ('instructions', 'input', 'tools')}),
            'reasoning': {k: v for k, v in reasoning.items()
                          if k in ('effort', 'summary') and v in ('none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'auto', 'concise', 'detailed')}}


@dataclass(frozen=True)
class CacheProbe:
    path: Path
    sample: int
    model: str
    request_hash: str

    def _write(self, data: Dict[str, Any]) -> None:
        try:
            record = {'sample': self.sample, 'model': self.model, 'request_hash': self.request_hash,
                      'at': time.time(), **data}
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, 'a') as file:
                info = os.fstat(file.fileno())
                if info.st_uid != os.getuid() or info.st_mode & 0o077 or not stat.S_ISREG(info.st_mode):
                    return
                fcntl.flock(file, fcntl.LOCK_EX)
                file.write(json.dumps(record, ensure_ascii=False, separators=(',', ':')) + '\n')
        except (OSError, ValueError, TypeError):
            pass  # Diagnostic failure must not change inference or expose its error payload.

    def request(self, payload: Mapping[str, Any]) -> None:
        try:
            self._write({'kind': 'request', 'wire': wire_fingerprint(payload)})
        except (ValueError, TypeError):
            pass

    def terminal(self, event: Dict[str, Any]) -> None:
        if event.get('type') not in ('response.completed', 'response.incomplete', 'response.failed'):
            return
        response = event.get('response')
        response = cast(Dict[str, Any], response) if isinstance(response, dict) else {}
        self._write({'kind': 'terminal', 'terminal': event['type'], 'usage': safe_usage(response.get('usage'))})


def for_request(*, user_id: str, conversation_id: str, model_id: str,
                run_id: str, request_id: str, step: int) -> Optional[CacheProbe]:
    """Only the product's authenticated owner and conversation may reserve an observation."""
    if not user_id or not conversation_id:
        return None
    if model_id.startswith(user_id + ':siwc/'):
        control, provider = _CONTROL, 'siwc'
    elif model_id.startswith(user_id + ':codex/'):
        control, provider = _CODEX_CONTROL, 'codex'
    else:
        return None
    try:
        fd = os.open(control, os.O_RDWR | os.O_NOFOLLOW)
        with os.fdopen(fd, 'r+') as file:
            info = os.fstat(file.fileno())
            if (info.st_uid != os.getuid() or info.st_mode & 0o077
                    or not stat.S_ISREG(info.st_mode) or info.st_size > 4096):
                return None
            fcntl.flock(file, fcntl.LOCK_EX)
            config: Dict[str, Any] = json.load(file)
            now = time.time()
            expires, limit, used = config.get('expires_at'), config.get('max_requests'), config.get('used', 0)
            if (config.get('user_id') != user_id or config.get('conversation_id') != conversation_id
                    or not isinstance(expires, (int, float)) or not now < expires <= now + 3600
                    or type(limit) is not int or not 1 <= limit <= 12
                    or type(used) is not int or not 0 <= used < limit):
                return None
            nonce = config.get('nonce')
            if not isinstance(nonce, str) or not re.fullmatch('[0-9a-f]{32}', nonce):
                return None
            config['used'] = used + 1
            file.seek(0)
            json.dump(config, file)
            file.truncate()
        identity = [user_id, conversation_id, run_id, request_id, step]
        return CacheProbe(control.parent / f'flops-{provider}-cache-wire-{nonce}.jsonl', used + 1,
                          model_id.split(':', 1)[1], hashlib.sha256(_encoded(identity)).hexdigest())
    except (OSError, ValueError, TypeError, AttributeError):
        return None
