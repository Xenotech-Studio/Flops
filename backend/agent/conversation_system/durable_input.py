"""Product input delivery: SQLite receipt on accept, one-transaction move into history on deliver."""
from __future__ import annotations
import base64
import hashlib
import hmac
import json
import time
from typing import Any, cast

from agent.conversation_system.data import inbound, message as message_data
from agent.conversation_system.message_crypto import encrypt_message_for_storage, decrypt_message_for_use
from agent.conversation_system.message_normalize import with_user_attachment_context


def fingerprint(message: Any, key: bytes | None = None) -> str:
    raw=json.dumps(message,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode()
    return hmac.new(key,raw,hashlib.sha256).hexdigest() if key else hashlib.sha256(raw).hexdigest()


def receive(uid: str, cid: str, mid: str, message: dict[str,Any], key: bytes | None) -> dict[str,Any]:
    stored=encrypt_message_for_storage(message,key) if key else message
    # Timestamp/device metadata is not message identity; retries may traverse another device.
    identity={k:v for k,v in message.items() if k not in ('metadata','_expected_agent_binding')}
    # Server-derived capabilities may change between retries of the same input;
    # the user's thinking_strength is identity, the frozen translation is not.
    # Older receipts omitted null/empty choices; keep retries compatible while
    # retaining presence/null in the stored snapshot.
    identity['metadata']={k:v for k,v in cast(dict[str, Any], message.get('metadata') or {}).items() if k not in ('timestamp','device_id','origin_device_id','supersede_suspension','thinking_selection') and not (k == 'thinking_strength' and not v) and not (k == 'speed_preference' and (not v or (isinstance(v, str) and v.strip().lower() == 'standard')))}
    return inbound.accept(uid,cid,mid,stored,fingerprint(identity,key),encrypted=key is not None)


class _ExpectedBindingMismatch(Exception):
    """Internal rollback signal when an encrypted-agent binding changed before delivery."""


def _expected_binding_tuple(raw: Any) -> tuple[str, str, str] | None:
    if isinstance(raw, (list, tuple)):
        seq = cast(list[Any] | tuple[Any, ...], raw)
        if len(seq) == 3:
            a, b, c = str(seq[0]), str(seq[1]), str(seq[2])
            if a and b and c:
                return (a, b, c)
    return None


def deliver(item: dict[str,Any], *, session: Any, key: bytes | None, redis: Any,
            run_id: str | None = None, arrival: str | None = None,
            expected_arrival: str | None = None) -> list[dict[str,Any]]:
    """Atomic SQLite append+receipt, followed by disposable cache repair before execution.

    Returns the appended messages; ``[]`` means nothing was appended (the input now
    waits for a key, or another path already delivered/cancelled it)."""
    has_expected_binding = '_expected_agent_binding' in item['payload']
    expected_binding = _expected_binding_tuple(item['payload'].get('_expected_agent_binding')) if has_expected_binding else None
    if has_expected_binding:
        from . import protected_reply
        if expected_binding is None or protected_reply.binding(redis, item['user_id'], item['conversation_id']) != expected_binding:
            inbound.cancel(item['user_id'], item['conversation_id'], item['client_msg_id'], clear_payload=True)
            return []
    completion = item['payload'].get('_completion_ref')
    if completion is not None:
        from . import conversation_refs
        parent = conversation_refs.owned_meta(redis, item['user_id'], item['conversation_id'])
        if parent.get('encrypted'):
            try:
                conversation_refs._validate_key(parent, item['conversation_id'], key)  # pyright: ignore[reportPrivateUsage] -- strict product key validation
            except conversation_refs.RefError:
                inbound.mark_waiting_key(item, 'recipient_key_unavailable')
                return []
        raw: dict[str, Any] = {'metadata': {}}
        messages: list[dict[str, Any]] = []
    else:
        if item['encrypted'] and key is None:
            inbound.mark_waiting_key(item,'waiting for conversation key')
            return []
        if item['encrypted']:
            assert key is not None
            from flops_agent.crypto.aes import aes_gcm_decrypt
            try:
                json.loads(aes_gcm_decrypt(base64.b64decode(item['payload']['content_ciphertext']),key))
            except Exception:
                inbound.mark_waiting_key(item,'conversation key could not decrypt input')
                return []
        raw=decrypt_message_for_use(item['payload'],key) if key else dict(item['payload'])
        raw.pop('_expected_agent_binding', None)
        if raw.get('content') is None:
            # Fail closed: decrypt_message_for_use may preserve unreadable ciphertext.
            inbound.mark_waiting_key(item,'conversation key could not decrypt input')
            return []
        raw['metadata']={**raw.get('metadata',{}),'client_msg_id':item['client_msg_id']}
        raw['arrival']=arrival or item['payload'].get('arrival','trigger')
        messages=with_user_attachment_context([raw])
        refs: list[dict[str, Any]] = raw['metadata'].get('flops_refs') or []
        if refs:
            from agent.conversation_system.conversation_refs import resolve_meta_refs
            from agent.conversation_system.message_normalize import _format_flops_refs_is_meta_content  # pyright: ignore[reportPrivateUsage] -- shared product helper
            meta_refs = resolve_meta_refs(redis, item['user_id'], item['conversation_id'], key, refs)
            messages.append({'role':'user','isMeta':True,'content':_format_flops_refs_is_meta_content(meta_refs)})

    from .message_list import MessageList

    meta_patch: dict[str, Any] = {}
    head_state: dict[str, message_data.HistoryHead | None] = {'pre': None, 'post': None}

    def append(conn: Any, mid: str) -> None:
        if has_expected_binding:
            from . import protected_reply
            if expected_binding is None or protected_reply.binding(redis, item['user_id'], item['conversation_id']) != expected_binding:
                raise _ExpectedBindingMismatch()
        if completion is not None:
            from .completion_delivery import prepare_completion_message
            # Resolve and encrypt under the same transaction as the receipt.
            raw.update(prepare_completion_message(completion, uid=item['user_id'],
                recipient=item['conversation_id'], key=key, redis=redis))
            raw['metadata'] = {'client_msg_id': item['client_msg_id']}
            raw['arrival'] = arrival or item['payload'].get('arrival', 'injection')
            messages.append(raw)
        cid, uid = item['conversation_id'], item['user_id']
        pre_head = message_data.load_head_state(cid, owner_id=uid, connection=conn)
        if pre_head is None:
            raise inbound.Conflict('history changed before input delivery; reload required')
        sess_msgs = session.messages
        if isinstance(sess_msgs, MessageList) and sess_msgs.is_bound_to(cid, uid):
            base = sess_msgs.base_head
            if (
                base is None
                or sess_msgs.has_pending_changes
                or base.history_rev != pre_head.history_rev
                or len(sess_msgs) != pre_head.canonical_count
                or (pre_head.canonical_count > 0 and sess_msgs.raw_at(-1).get('_msg_id') != pre_head.leaf_msg_id)
            ):
                raise inbound.Conflict('history changed before input delivery; reload required')
        else:
            # Untrusted plain list: reject count/leaf mismatch in O(1), then verify exact ids.
            if (
                len(sess_msgs) != pre_head.canonical_count
                or (pre_head.canonical_count > 0 and sess_msgs[-1].get('_msg_id') != pre_head.leaf_msg_id)
            ):
                raise inbound.Conflict('history changed before input delivery; reload required')
            if pre_head.canonical_count > 0:
                history = conn.execute(
                    'SELECT msg_id FROM messages WHERE conversation_id=? AND user_id=? AND is_canonical=1 ORDER BY msg_index',
                    (cid, uid),
                ).fetchall()
                if [row['msg_id'] for row in history] != [msg.get('_msg_id') for msg in sess_msgs]:
                    raise inbound.Conflict('history changed before input delivery; reload required')
        index = pre_head.leaf_storage_index + 1 if pre_head.canonical_count > 0 else 0
        parent = pre_head.leaf_msg_id if pre_head.canonical_count > 0 else None
        for offset, msg in enumerate(messages):
            msg.update(_msg_id=mid if offset==0 else mid+'_'+str(offset),_msg_index=index+offset,_parent_msg_id=parent,
                       conversation_id=cid,user_id=uid)
            stored=encrypt_message_for_storage(msg,key) if key else msg
            if isinstance(stored.get('content'), (list, dict)):
                stored = {**stored, 'content': json.dumps(stored['content'],ensure_ascii=False),
                          'metadata': {**stored.get('metadata',{}), '_inbound_content_json':True}}
            message_data.save_message(stored,connection=conn,defer_head_sync=True)
            parent=msg['_msg_id']
        post_head = message_data.sync_head_state(
            conn,
            cid,
            branch_changed=False,
            count_delta=len(messages),
            new_leaf=(messages[-1]['_msg_id'], index + len(messages) - 1),
            pre_head=pre_head,
        )
        head_state['pre'] = pre_head
        head_state['post'] = post_head
        conv = conn.execute('SELECT meta_json FROM conversations WHERE id=?', (cid,)).fetchone()
        meta = json.loads(conv['meta_json'] or '{}')
        attachments = list(meta.get('attachments') or [])
        known = {a.get('url') for a in attachments}
        for attachment in messages[0].get('metadata', {}).get('flops_attachments', []):
            if attachment.get('url') not in known:
                attachments.append({**attachment, 'source':'user'})
                known.add(attachment.get('url'))
        if attachments:
            meta['attachments'] = attachments
        device_id = str(raw['metadata'].get('device_id') or '')
        if device_id:
            from agent.conversation_system.message_normalize import _touch_conversation_mentioned_device  # pyright: ignore[reportPrivateUsage] -- shared product helper
            meta.setdefault('bound_device_id', device_id)
            meta['active_device_id'] = device_id
            _touch_conversation_mentioned_device(meta,device_id=device_id,at=raw['metadata'].get('timestamp'))
        for field in ('attachments','bound_device_id','active_device_id','mentioned_devices'):
            if field in meta:
                meta_patch[field] = meta[field]
        new_count = post_head.canonical_count if post_head is not None else pre_head.canonical_count + len(messages)
        conn.execute('UPDATE conversations SET meta_json=? WHERE id=?',
                     (json.dumps(meta,ensure_ascii=False),cid))
        conn.execute('UPDATE conversations SET message_count=?,updated_at=? WHERE id=? AND user_id=?',
                     (new_count,time.time(),cid,uid))
    try:
        delivered_mid = inbound.deliver(item, append, run_id=run_id, expected_arrival=expected_arrival)
    except _ExpectedBindingMismatch:
        inbound.cancel(item['user_id'], item['conversation_id'], item['client_msg_id'], clear_payload=True)
        return []
    if delivered_mid is None:
        return []
    if head_state['post'] is not None and isinstance(session.messages, MessageList):
        session.messages.expect_external_append(messages, head_state['post'])
    session.meta.update(meta_patch)
    repair_input_cache(
        item,
        redis,
        appended=messages,
        pre_head=head_state['pre'],
        new_head=head_state['post'],
    )
    return messages


def repair_input_cache(
    item: dict[str, Any],
    redis: Any,
    *,
    appended: list[dict[str, Any]] | None = None,
    pre_head: message_data.HistoryHead | None = None,
    new_head: message_data.HistoryHead | None = None,
) -> None:
    """Update or rebuild disposable Redis indexes from SQLite before execution.

    When called immediately after ``deliver`` with ``appended`` + head states and
    the existing ``message_order`` matches ``pre_head``, performs an O(k) incremental
    update without scanning SQLite or rewriting the full Redis list/ZSET. Falls back
    to a full rebuild when the cache is absent or out of sync.
    """
    from infra.sqlite import get_conn
    from agent.conversation_system.data.conversation import get_conversation
    cid, uid = item['conversation_id'], item['user_id']
    record = get_conversation(cid)
    if record is None or record['user_id'] != uid:
        raise inbound.Conflict('conversation was removed before delivery cache repair')
    root = 'conversation:' + uid + ':' + cid
    order_key = root + ':message_order'
    meta = {**record, **record.get('meta', {}), **json.loads(redis.get(root) or '{}')}
    meta.pop('meta', None)
    meta['encrypted'] = record['encrypted']
    for field in ('attachments', 'bound_device_id', 'active_device_id', 'mentioned_devices'):
        if field in record.get('meta', {}):
            meta[field] = record['meta'][field]

    if appended and pre_head is not None and new_head is not None:
        raw_len: Any = redis.llen(order_key)
        cache_ok = (
            isinstance(raw_len, int)
            and not isinstance(raw_len, bool)
            and raw_len == pre_head.canonical_count
        )
        if cache_ok and raw_len > 0:
            tail_raw: list[Any] = list(redis.lrange(order_key, -1, -1) or [])
            tail_val: Any = tail_raw[0] if tail_raw else None
            tail_id = (
                tail_val.decode('utf-8', errors='replace')
                if isinstance(tail_val, bytes)
                else (str(tail_val) if tail_val is not None else None)
            )
            cache_ok = tail_id == pre_head.leaf_msg_id
        if cache_ok:
            meta['message_count'] = new_head.canonical_count
            pipe = redis.pipeline(transaction=True)
            pipe.delete('conv:' + cid)
            pipe.rpush(order_key, *(m['_msg_id'] for m in appended))
            pipe.set(root, json.dumps(meta, ensure_ascii=False))
            pipe.execute()
            return

    rows = get_conn().execute(
        'SELECT msg_id,msg_index FROM messages WHERE conversation_id=? AND is_canonical=1 ORDER BY msg_index',
        (cid,),
    ).fetchall()
    meta['message_count'] = len(rows)
    pipe = redis.pipeline(transaction=True)
    pipe.delete(order_key, 'conv:' + cid)
    if rows:
        mids = [r['msg_id'] for r in rows]
        for i in range(0, len(mids), 1000):
            pipe.rpush(order_key, *mids[i : i + 1000])
    pipe.set(root, json.dumps(meta, ensure_ascii=False))
    pipe.execute()


def import_legacy_queues(redis: Any) -> int:
    """Upgrade Redis-only inputs before serving requests; remove copies only after commit.

    Existing queue entries carry stable IDs. Unknown formats fail closed and remain
    in Redis for reconciliation; never deduplicate independent inputs by their text.
    """
    count = 0
    for pattern in ('pending_send_queue:*', 'pending_user_injection:*'):
        for key in redis.scan_iter(match=pattern):
            text_key = key.decode() if isinstance(key, bytes) else str(key)
            _, uid, cid = text_key.split(':', 2)
            for raw in redis.lrange(key, 0, -1):
                payload = json.loads(raw)
                mid = str(payload.get('id') or payload.get('client_msg_id') or '')
                if not mid:
                    raise ValueError('legacy queued input has no stable ID; retained for reconciliation')
                inbound.accept(uid,cid,mid,payload,fingerprint(payload),encrypted=bool(payload.get('content_ciphertext')))
                if pattern.startswith('pending_user_injection'):
                    inbound.request_injection(uid,cid,mid)
                # A crash before this removal reimports the same ID idempotently.
                redis.lrem(key,1,raw)
                count += 1
    return count


def restore_conversation_cache(redis: Any, uid: str, cid: str) -> bool:
    """A missing disposable Redis root must not strand a durable pending input."""
    from datetime import datetime, timezone
    from agent.conversation_system.data.conversation import get_conversation
    record = get_conversation(cid)
    if record is None or record['user_id'] != uid:
        return False
    meta = {**record, **record.get('meta', {})}
    meta.pop('meta', None)
    for ts_key in ('created_at', 'updated_at'):
        v = meta.get(ts_key)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            meta[ts_key] = datetime.fromtimestamp(float(v), tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    root_key = 'conversation:' + uid + ':' + cid
    payload = json.dumps(meta, ensure_ascii=False)
    try:
        redis.set(root_key, payload, nx=True)
    except TypeError:
        if not redis.exists(root_key):
            redis.set(root_key, payload)
    try:
        redis.sadd('conversations:' + uid, cid)
    except Exception:
        pass
    return True
