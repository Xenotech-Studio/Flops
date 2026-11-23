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
    identity={k:v for k,v in message.items() if k!='metadata'}
    # Server-derived capabilities may change between retries of the same input;
    # the user's thinking_strength is identity, the frozen translation is not.
    # Older receipts omitted null/empty choices; keep retries compatible while
    # retaining presence/null in the stored snapshot.
    identity['metadata']={k:v for k,v in cast(dict[str, Any], message.get('metadata') or {}).items() if k not in ('timestamp','device_id','origin_device_id','supersede_suspension','thinking_selection') and not (k == 'thinking_strength' and not v)}
    return inbound.accept(uid,cid,mid,stored,fingerprint(identity,key),encrypted=key is not None)


def deliver(item: dict[str,Any], *, session: Any, key: bytes | None, redis: Any,
            run_id: str | None = None, arrival: str | None = None) -> list[dict[str,Any]]:
    """Atomic SQLite append+receipt, followed by disposable cache repair before execution.

    Returns the appended messages; ``[]`` means nothing was appended (the input now
    waits for a key, or another path already delivered/cancelled it)."""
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
        if raw.get('content') is None:
            # Fail closed: decrypt_message_for_use may preserve unreadable ciphertext.
            inbound.mark_waiting_key(item,'conversation key could not decrypt input')
            return []
        raw['metadata']={**raw.get('metadata',{}),'client_msg_id':item['client_msg_id']}
        raw['arrival']=arrival or item['payload'].get('arrival','trigger')
        messages=with_user_attachment_context([raw])
        refs: list[dict[str, Any]] = raw['metadata'].get('flops_refs') or []
        if refs:
            from agent.conversation_system.message_normalize import _format_flops_refs_is_meta_content  # pyright: ignore[reportPrivateUsage] -- shared product helper
            messages.append({'role':'user','isMeta':True,'content':_format_flops_refs_is_meta_content(refs)})

    meta_patch: dict[str, Any] = {}
    def append(conn: Any, mid: str) -> None:
        if completion is not None:
            from .completion_delivery import prepare_completion_message
            # Resolve and encrypt under the same transaction as the receipt.
            raw.update(prepare_completion_message(completion, uid=item['user_id'],
                recipient=item['conversation_id'], key=key, redis=redis))
            raw['metadata'] = {'client_msg_id': item['client_msg_id']}
            raw['arrival'] = arrival or item['payload'].get('arrival', 'injection')
            messages.append(raw)
        history=conn.execute('SELECT msg_id,msg_index FROM messages WHERE conversation_id=? AND user_id=? AND is_canonical=1 ORDER BY msg_index',
                             (item['conversation_id'],item['user_id'])).fetchall()
        # Positions can have holes after historical edits. Compare identities,
        # not max(position)+1 against a logical list length; reject real stale views.
        if [row['msg_id'] for row in history] != [msg.get('_msg_id') for msg in session.messages]:
            raise inbound.Conflict('history changed before input delivery; reload required')
        tail=history[-1] if history else None
        index=tail['msg_index']+1 if tail else 0
        parent=tail['msg_id'] if tail else None
        for offset,msg in enumerate(messages):
            msg.update(_msg_id=mid if offset==0 else mid+'_'+str(offset),_msg_index=index+offset,_parent_msg_id=parent,
                       conversation_id=item['conversation_id'],user_id=item['user_id'])
            stored=encrypt_message_for_storage(msg,key) if key else msg
            if isinstance(stored.get('content'), (list, dict)):
                stored = {**stored, 'content': json.dumps(stored['content'],ensure_ascii=False),
                          'metadata': {**stored.get('metadata',{}), '_inbound_content_json':True}}
            message_data.save_message(stored,connection=conn)
            parent=msg['_msg_id']
        conv = conn.execute('SELECT meta_json FROM conversations WHERE id=?', (item['conversation_id'],)).fetchone()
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
        conn.execute('UPDATE conversations SET meta_json=? WHERE id=?',
                     (json.dumps(meta,ensure_ascii=False),item['conversation_id']))
        conn.execute('UPDATE conversations SET message_count=?,updated_at=? WHERE id=? AND user_id=?',
                     (len(history)+len(messages),time.time(),item['conversation_id'],item['user_id']))
    if inbound.deliver(item,append,run_id=run_id) is None:
        return []
    session.meta.update(meta_patch)
    repair_input_cache(item, redis)
    return messages


def repair_input_cache(item: dict[str, Any], redis: Any) -> None:
    """Rebuild from SQLite before execution. Cache failure must pause, never rewind history."""
    from infra.sqlite import get_conn
    from agent.conversation_system.data.conversation import get_conversation
    rows=get_conn().execute('SELECT msg_id,msg_index FROM messages WHERE conversation_id=? AND is_canonical=1 ORDER BY msg_index',
                            (item['conversation_id'],)).fetchall()
    record = get_conversation(item['conversation_id'])
    if record is None or record['user_id'] != item['user_id']:
        raise inbound.Conflict('conversation was removed before delivery cache repair')
    root='conversation:'+item['user_id']+':'+item['conversation_id']
    meta={**record, **record.get('meta', {}), **json.loads(redis.get(root) or '{}')}
    meta.pop('meta', None)
    meta['encrypted'] = record['encrypted']
    meta['message_count']=len(rows)
    for field in ('attachments','bound_device_id','active_device_id','mentioned_devices'):
        if field in record.get('meta', {}):
            meta[field] = record['meta'][field]
    pipe=redis.pipeline(transaction=True)
    pipe.delete(root+':message_order','conv:'+item['conversation_id'],'conv_msgs:'+item['conversation_id'])
    if rows:
        pipe.rpush(root+':message_order',*(r['msg_id'] for r in rows))
        pipe.zadd('conv_msgs:'+item['conversation_id'],{r['msg_id']:r['msg_index'] for r in rows})
    pipe.set(root,json.dumps(meta,ensure_ascii=False))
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
    from agent.conversation_system.data.conversation import get_conversation
    record = get_conversation(cid)
    if record is None or record['user_id'] != uid:
        return False
    meta = {**record, **record.get('meta', {})}
    meta.pop('meta', None)
    redis.set('conversation:'+uid+':'+cid,json.dumps(meta,ensure_ascii=False))
    return True
