"""Visual DAO — show_visual 图卡的持久身份（SQLite）。

**为什么需要这张表.** ``show_visual`` 历史上完全无状态（校验后原样回显 code），而
``common/visual_widget_wire.py`` 会把 ``widget_code`` 从所有发往模型的投影里剥掉
（几十上百 KB 的源码每轮都带着走太贵）。两者叠加的结果是：agent 画完一张图，下一轮
就再也看不到自己的源码——剥离后留给它的提示原文就是"要改就用 show_visual 重画一张"。

给每张图一个稳定的 ``vis_xxx`` ID 并把源码落库，agent 才能做到：
  1. 用同一个 visual_id 反复更新同一张图（"持续编辑"，而不是每次重画）
  2. 用 ``get_visual(visual_id)`` 把源码读回来做增量修改
  3. 在 FlowDoc 里用 ```flowdoc-visual id=vis_xxx 引用，不必复述整份源码

**两层身份模型（不要混淆）.**
  - ``id``  = 逻辑身份，创建后永不变，类比 git branch/ref
  - ``rev`` = 物理版本 = sha256(mode + '\\n' + code)[:16]，内容变则变，类比 git commit

PNG 镜像键 ``DOC_VISUALS/<id>/<rev>.png`` 同时带上两者，各取所长：目录按 ID 归拢
（整目录回收、按图排查），文件名按内容寻址（不可变 ⇒ 可设永久缓存；且代码改了而渲染
没跟上时表现为 404 而不是**静默显示旧图**——后者在飞书里会变成一张与源码不符的图）。

**历史版本为什么单独开子表**（而不是主行里存 revs JSON 数组）：源码上限 200KB，若把
N 个版本塞进一行，每次编辑都要重写整行（20 版 ≈ 4MB 的写放大）；且 FlowDoc 里钉在旧
rev 的节点需要按 (visual_id, rev) 精确取回**那一版**的源码。对外返回的 dict 里仍带
``revs`` 列表，但只含元数据不含源码，避免读一次就把上下文撑爆。

真相归属：``code`` 同时存在于本表和 FlowDoc 的 Slate 节点里，这是**有意的冗余**。
节点那份让文档自洽（离线可开、快照回滚一致、导出自带源码）；本表这份让 ID 可解析。
两者在提交时同步，``rev`` 让偏离可被廉价检测。
"""
from __future__ import annotations

import hashlib
import secrets
import sqlite3
import threading
from typing import Any, Optional

from infra.sqlite import _ensure_columns, _now_ts, get_conn, transaction  # pyright: ignore[reportPrivateUsage] —— 同包内部共用

TABLE_NAME = "visuals"
REV_TABLE_NAME = "visual_revs"

# ID 用 16 位 hex（64 bit）而不是完整 UUID：这个 ID 要被模型逐字复现进工具调用和
# markdown 引用里，短一点意味着更少 token、更低的转写错误率。百万级 visual 下的
# 碰撞概率约 2.7e-8，且 create 时还有一次存在性检查兜底。
_ID_PREFIX = "vis_"
_ID_BYTES = 8

# 与 tools/general/visualize.py 的 _WIDGET_CODE_MAX 同源（200KB，按 UTF-8 字节）
_CODE_MAX_BYTES = 200 * 1024
_TITLE_MAX = 60

# 每个 visual 保留的历史版本数。超出后按 created_at 淘汰最旧的。
# 保留历史的意义：编辑器里可回滚；旧文档快照钉在旧 rev 时仍能取回当时的源码。
_REV_RETENTION = 20

_VALID_MODES = ("svg", "html")

_SCHEMA: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS visuals (
        id          TEXT PRIMARY KEY,
        owner_id    TEXT NOT NULL DEFAULT '',
        title       TEXT NOT NULL DEFAULT '',
        mode        TEXT NOT NULL,
        code        TEXT NOT NULL,
        rev         TEXT NOT NULL,
        created_at  REAL NOT NULL,
        updated_at  REAL NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_visuals_owner_updated
        ON visuals (owner_id, updated_at DESC)
    """,
    """
    CREATE TABLE IF NOT EXISTS visual_revs (
        visual_id   TEXT NOT NULL,
        rev         TEXT NOT NULL,
        mode        TEXT NOT NULL,
        title       TEXT NOT NULL DEFAULT '',
        code        TEXT NOT NULL,
        created_at  REAL NOT NULL,
        PRIMARY KEY (visual_id, rev),
        FOREIGN KEY (visual_id) REFERENCES visuals(id) ON DELETE CASCADE
    )
    """,
)

_schema_ready = False
_schema_lock = threading.Lock()


def init_schema() -> None:
    """Idempotent table bootstrap; safe under concurrent callers."""
    global _schema_ready
    if _schema_ready:
        return
    with _schema_lock:
        if _schema_ready:
            return
        conn = get_conn()
        for stmt in _SCHEMA:
            conn.execute(stmt)
        # last_used_at：孤儿回收用的"最近被用到"时间戳（见 touch_visual / find_stale_visuals）。
        # 老行补成 NULL，find_stale_visuals 里用 COALESCE 退回 updated_at，
        # 于是历史数据不会因为缺这一列就被当成"从没用过"而立刻被回收。
        _ensure_columns(conn, TABLE_NAME, {"last_used_at": "REAL"})
        _schema_ready = True


# ── 纯函数：ID / rev / 校验 ────────────────────────────────────────────────


def new_visual_id() -> str:
    """生成一个 ``vis_`` 开头的随机 ID。随机而非自增：无需中心协调，离线与多宿主同样可用。"""
    return _ID_PREFIX + secrets.token_hex(_ID_BYTES)


def is_visual_id(value: Any) -> bool:
    return isinstance(value, str) and value.startswith(_ID_PREFIX) and len(value) > len(_ID_PREFIX)


def compute_rev(mode: str, code: str) -> str:
    """rev = sha256(mode + '\\n' + code)[:16]。

    把 mode 一起哈希：同一份 SVG 源码在 svg 与 html 两种模式下渲染结果不同，
    PNG 镜像也就必须是两个对象。
    """
    payload = f"{mode}\n{code}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]


class VisualNotFound(Exception):
    """visual_id 不存在（或已被回收）。"""


class VisualForbidden(Exception):
    """requester 不是该 visual 的 owner。"""


def _normalize_inputs(title: Any, mode: Any, code: Any) -> tuple[str, str, str]:
    """校验并归一化三个内容字段；不合法直接抛 ValueError（调用方转成工具错误返回体）。"""
    mode_str = str(mode or "").strip().lower()
    if mode_str not in _VALID_MODES:
        raise ValueError("mode 必须是 'svg' 或 'html'")
    if not isinstance(code, str) or not code.strip():
        raise ValueError("code 不能为空")
    if len(code.encode("utf-8")) > _CODE_MAX_BYTES:
        raise ValueError("code 超过 200KB 上限")
    title_str = str(title or "").strip()[:_TITLE_MAX] or "可视化"
    return title_str, mode_str, code


# ── 行 → dict ─────────────────────────────────────────────────────────────


def _seal_visual_value(text: str, owner: str, visual_id: str, rev: str, field: str) -> str:
    from agent.conversation_system.agent_run_crypto import active_agent_run_crypto, seal_summary

    scope = active_agent_run_crypto.get()
    if scope is None:
        return text
    if scope.authorization.account_id != owner:
        raise VisualForbidden("Protected visual owner does not match the Agent run")
    return seal_summary(text, owner, scope.authorization.conversation_id, f"visual:{visual_id}:{rev}:{field}")


def _open_visual_value(text: str, visual_id: str, rev: str, field: str) -> str:
    from agent.conversation_system.agent_run_crypto import active_agent_run_crypto, is_protected_run_text, open_summary

    if not is_protected_run_text(text):
        return text
    scope = active_agent_run_crypto.get()
    if scope is None:
        return ""
    try:
        return open_summary(text, scope.authorization.account_id, scope.authorization.conversation_id,
                            f"visual:{visual_id}:{rev}:{field}")
    except Exception:
        return ""


def _row_to_dict(row: sqlite3.Row, *, revs: Optional[list[dict[str, Any]]] = None) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": row["id"],
        "owner_id": row["owner_id"],
        "title": _open_visual_value(row["title"], row["id"], row["rev"], "title"),
        "mode": row["mode"],
        "code": _open_visual_value(row["code"], row["id"], row["rev"], "code"),
        "rev": row["rev"],
        "created_at": float(row["created_at"]),
        "updated_at": float(row["updated_at"]),
    }
    if revs is not None:
        out["revs"] = revs
    return out


def _list_revs(conn: sqlite3.Connection, visual_id: str) -> list[dict[str, Any]]:
    """历史版本的**元数据**（不含 code——一次取回全部源码会把上下文/内存打爆）。"""
    rows = conn.execute(
        """
        SELECT rev, mode, title, created_at
        FROM visual_revs
        WHERE visual_id = ?
        ORDER BY created_at DESC
        """,
        (visual_id,),
    ).fetchall()
    return [
        {
            "rev": r["rev"],
            "mode": r["mode"],
            "title": _open_visual_value(r["title"], visual_id, r["rev"], "title"),
            "created_at": float(r["created_at"]),
        }
        for r in rows
    ]


def _prune_revs(conn: sqlite3.Connection, visual_id: str) -> None:
    """只保留最近 _REV_RETENTION 个版本，淘汰更旧的（PNG 对象的回收在 GC 阶段单独处理）。"""
    conn.execute(
        """
        DELETE FROM visual_revs
        WHERE visual_id = ?
          AND rev NOT IN (
            SELECT rev FROM visual_revs
            WHERE visual_id = ?
            ORDER BY created_at DESC
            LIMIT ?
          )
        """,
        (visual_id, visual_id, _REV_RETENTION),
    )


def _check_owner(row: sqlite3.Row, requester_id: Optional[str]) -> None:
    """owner 校验。

    空 owner_id（本地开发 / 无用户上下文创建的记录）视为公共可读写——只在没有
    用户系统的场景下才会出现，线上路径一律带 ctx.user_id。
    """
    owner = row["owner_id"] or ""
    if not owner:
        return
    if requester_id and str(requester_id) == owner:
        return
    raise VisualForbidden(f"visual {row['id']} 不属于当前用户")


# ── 写路径 ────────────────────────────────────────────────────────────────


def create_visual(
    owner_id: str,
    title: Any,
    mode: Any,
    code: Any,
) -> dict[str, Any]:
    """新建一个 visual，分配 ID，写入首个 rev。返回完整记录（含 revs 元数据）。"""
    init_schema()
    title_str, mode_str, code_str = _normalize_inputs(title, mode, code)
    rev = compute_rev(mode_str, code_str)
    now = _now_ts()
    owner = str(owner_id or "")

    with transaction() as conn:
        # 随机 ID 撞车的概率可忽略，但撞了必须换一个而不是覆盖别人的图。
        visual_id = ""
        for _ in range(5):
            candidate = new_visual_id()
            hit = conn.execute("SELECT 1 FROM visuals WHERE id = ?", (candidate,)).fetchone()
            if hit is None:
                visual_id = candidate
                break
        if not visual_id:
            raise RuntimeError("visual id 生成连续冲突，放弃")

        title_str = _seal_visual_value(title_str, owner, visual_id, rev, "title")
        code_str = _seal_visual_value(code_str, owner, visual_id, rev, "code")
        conn.execute(
            """
            INSERT INTO visuals (id, owner_id, title, mode, code, rev, created_at, updated_at, last_used_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (visual_id, owner, title_str, mode_str, code_str, rev, now, now, now),
        )
        conn.execute(
            """
            INSERT INTO visual_revs (visual_id, rev, mode, title, code, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (visual_id, rev, mode_str, title_str, code_str, now),
        )
        row = conn.execute("SELECT * FROM visuals WHERE id = ?", (visual_id,)).fetchone()
        return _row_to_dict(row, revs=_list_revs(conn, visual_id))


def update_visual(
    visual_id: str,
    owner_id: Optional[str],
    title: Any,
    mode: Any,
    code: Any,
) -> dict[str, Any]:
    """把 visual_id 指向的图推进到新版本（"持续编辑"语义：ID 不变，rev 前进）。

    内容与当前版本完全相同时是幂等的——只 touch updated_at，不产生新 rev、
    不重复占用 PNG 对象。

    抛 VisualNotFound / VisualForbidden / ValueError。
    """
    init_schema()
    title_str, mode_str, code_str = _normalize_inputs(title, mode, code)
    rev = compute_rev(mode_str, code_str)
    now = _now_ts()

    with transaction() as conn:
        row = conn.execute("SELECT * FROM visuals WHERE id = ?", (visual_id,)).fetchone()
        if row is None:
            raise VisualNotFound(f"visual {visual_id} 不存在")
        _check_owner(row, owner_id)
        from agent.conversation_system.agent_run_crypto import is_protected_run_text

        if is_protected_run_text(row["code"]) and not _open_visual_value(row["code"], visual_id, row["rev"], "code"):
            raise VisualForbidden("Protected visual requires its authorized Agent binding")
        owner = str(row["owner_id"])
        title_str = _seal_visual_value(title_str, owner, visual_id, rev, "title")
        code_str = _seal_visual_value(code_str, owner, visual_id, rev, "code")
        conn.execute(
            """
            UPDATE visuals
            SET title = ?, mode = ?, code = ?, rev = ?, updated_at = ?, last_used_at = ?
            WHERE id = ?
            """,
            (title_str, mode_str, code_str, rev, now, now, visual_id),
        )
        # 同一份内容重复提交不新增 rev 行（PRIMARY KEY 冲突时保留原 created_at，
        # 这样历史版本的时间戳仍然是它**首次**出现的时刻）。
        conn.execute(
            """
            INSERT INTO visual_revs (visual_id, rev, mode, title, code, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(visual_id, rev) DO UPDATE SET
                title = excluded.title
            """,
            (visual_id, rev, mode_str, title_str, code_str, now),
        )
        _prune_revs(conn, visual_id)
        row = conn.execute("SELECT * FROM visuals WHERE id = ?", (visual_id,)).fetchone()
        return _row_to_dict(row, revs=_list_revs(conn, visual_id))


def upsert_visual(
    visual_id: Optional[str],
    owner_id: str,
    title: Any,
    mode: Any,
    code: Any,
) -> tuple[dict[str, Any], bool]:
    """visual_id 为空 → 新建；有值 → 更新。返回 (记录, created?)。"""
    if visual_id and str(visual_id).strip():
        return update_visual(str(visual_id).strip(), owner_id, title, mode, code), False
    return create_visual(owner_id, title, mode, code), True


# ── 读路径 ────────────────────────────────────────────────────────────────


def get_visual(
    visual_id: str,
    requester_id: Optional[str] = None,
    rev: Optional[str] = None,
) -> dict[str, Any]:
    """取一个 visual。``rev`` 缺省取当前版本，指定则取那一版的历史快照。

    抛 VisualNotFound / VisualForbidden。
    """
    init_schema()
    with transaction() as conn:
        row = conn.execute("SELECT * FROM visuals WHERE id = ?", (visual_id,)).fetchone()
        if row is None:
            raise VisualNotFound(f"visual {visual_id} 不存在")
        _check_owner(row, requester_id)

        # 读也算"被用到"：agent 读回源码通常是为了改这张图，是很强的在用信号。
        # 在同一个事务里顺手更新，省一次开事务；失败不影响读取本身。
        conn.execute("UPDATE visuals SET last_used_at = ? WHERE id = ?", (_now_ts(), visual_id))

        out = _row_to_dict(row, revs=_list_revs(conn, visual_id))
        wanted = str(rev or "").strip()
        if wanted and wanted != row["rev"]:
            hist = conn.execute(
                "SELECT * FROM visual_revs WHERE visual_id = ? AND rev = ?",
                (visual_id, wanted),
            ).fetchone()
            if hist is None:
                raise VisualNotFound(f"visual {visual_id} 没有 rev={wanted} 这一版")
            out["mode"] = hist["mode"]
            out["title"] = _open_visual_value(hist["title"], visual_id, wanted, "title")
            out["code"] = _open_visual_value(hist["code"], visual_id, wanted, "code")
            out["rev"] = hist["rev"]
            out["is_current"] = False
        else:
            out["is_current"] = True
        return out


def list_visuals(owner_id: str, limit: int = 50) -> list[dict[str, Any]]:
    """某用户最近更新的 visual（不含 code，只给列表页/调试用）。"""
    init_schema()
    conn = get_conn()
    rows = conn.execute(
        """
        SELECT id, owner_id, title, mode, rev, created_at, updated_at
        FROM visuals
        WHERE owner_id = ?
        ORDER BY updated_at DESC
        LIMIT ?
        """,
        (str(owner_id or ""), max(1, int(limit))),
    ).fetchall()
    return [
        {
            "id": r["id"],
            "owner_id": r["owner_id"],
            "title": _open_visual_value(r["title"], r["id"], r["rev"], "title"),
            "mode": r["mode"],
            "rev": r["rev"],
            "created_at": float(r["created_at"]),
            "updated_at": float(r["updated_at"]),
        }
        for r in rows
    ]


def delete_visual(visual_id: str, requester_id: Optional[str] = None) -> bool:
    """删除一个 visual 及其全部历史版本（FK CASCADE）。返回是否真的删掉了一行。

    COS 上的 PNG 对象不在此清理——那是 GC 阶段按 ``DOC_VISUALS/<id>/`` 整目录做的事。
    """
    init_schema()
    with transaction() as conn:
        row = conn.execute("SELECT * FROM visuals WHERE id = ?", (visual_id,)).fetchone()
        if row is None:
            return False
        _check_owner(row, requester_id)
        conn.execute("DELETE FROM visuals WHERE id = ?", (visual_id,))
        return True


def count_visuals() -> int:
    init_schema()
    row = get_conn().execute("SELECT COUNT(*) AS n FROM visuals").fetchone()
    return int(row["n"]) if row is not None else 0


# ── 孤儿回收 ──────────────────────────────────────────────────────────────
#
# **为什么可以用这么粗的启发式.** 删掉一条 visual 记录**不会破坏任何文档**——文档是自包含的
# （源码与 png URL 都在 Slate 节点里），删记录只影响两件 agent 便利功能：
#   1. get_visual(id) 读回源码
#   2. ```flowdoc-visual id=vis_x 简写插入
# 都不是数据。所以这里不需要"精确判定是否被引用"那套昂贵机制（要跨服务扫描所有文档的 Yjs
# 二进制正文），一个保守的时间阈值就够，误删的代价只是"想改这张老图时得重新画"。
#
# last_used_at 的写入点：create / update / get。将来实现 md 简写物化（id → code）时
# **务必也在那里 touch 一下**——那是最强的"这张图正在被用"信号（它正要进一篇文档）。

_GC_DEFAULT_DAYS = 90


def touch_visual(visual_id: str) -> None:
    """标记"这张图刚被用到"。best-effort：失败不抛，回收阈值本就保守。"""
    init_schema()
    try:
        with transaction() as conn:
            conn.execute("UPDATE visuals SET last_used_at = ? WHERE id = ?", (_now_ts(), visual_id))
    except Exception:  # noqa: BLE001 — 记一次"用过"失败不该让读取本身失败
        pass


def find_stale_visuals(older_than_days: float = _GC_DEFAULT_DAYS, limit: int = 500) -> list[dict[str, Any]]:
    """列出超过 older_than_days 没被用到的 visual（不删，供 dry-run 与人工确认）。

    COALESCE(last_used_at, updated_at)：本列是后加的，老行为 NULL；退回 updated_at
    才不会把"上线前就存在的记录"一律当成从未使用而立刻回收。
    """
    init_schema()
    cutoff = _now_ts() - max(0.0, float(older_than_days)) * 86400.0
    rows = get_conn().execute(
        """
        SELECT id, owner_id, title, mode, rev, created_at, updated_at,
               COALESCE(last_used_at, updated_at) AS effective_used_at,
               LENGTH(code) AS code_len
        FROM visuals
        WHERE COALESCE(last_used_at, updated_at) < ?
        ORDER BY effective_used_at ASC
        LIMIT ?
        """,
        (cutoff, max(1, int(limit))),
    ).fetchall()
    return [
        {
            "id": r["id"],
            "owner_id": r["owner_id"],
            "title": r["title"],
            "mode": r["mode"],
            "rev": r["rev"],
            "created_at": float(r["created_at"]),
            "updated_at": float(r["updated_at"]),
            "last_used_at": float(r["effective_used_at"]),
            "code_len": int(r["code_len"] or 0),
        }
        for r in rows
    ]


def gc_stale_visuals(
    older_than_days: float = _GC_DEFAULT_DAYS,
    limit: int = 500,
    dry_run: bool = True,
) -> dict[str, Any]:
    """回收过期 visual（含其全部历史版本，FK CASCADE）。

    **COS 上的 PNG 对象不在此清理** —— 那是内容寻址的不可变对象，可能仍被别的文档引用；
    删库记录不代表那些图没人看。COS 侧的策略见 scripts/gc_visuals.py 的说明。

    dry_run=True（默认）只报告不删。
    """
    stale = find_stale_visuals(older_than_days, limit)
    ids = [v["id"] for v in stale]
    if dry_run or not ids:
        return {"dry_run": dry_run, "matched": len(ids), "deleted": 0, "ids": ids}

    deleted = 0
    with transaction() as conn:
        for vid in ids:
            cur = conn.execute("DELETE FROM visuals WHERE id = ?", (vid,))
            deleted += cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
    return {"dry_run": False, "matched": len(ids), "deleted": deleted, "ids": ids}


init_schema()
