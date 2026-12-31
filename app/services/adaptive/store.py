"""自适应拆书 · 持久化层（PostgreSQL，raw SQL）。

约定：
- 资产使用稳定 asset_id（uuid5(book, source_hash, type, key)）+ 递增 revision；旧版本保留；
- 任何 JSONB 写入都走 cast(:x as jsonb)；
- 所有时间由数据库 now() 生成。
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from typing import Any, Iterable, Sequence

from sqlalchemy import text

from app.services.adaptive import schema as ar_schema
from app.services.adaptive import modes

_WS_RE = re.compile(r"\s+")
_NS = uuid.UUID("6f1d2c1e-9a54-5b0e-8a51-2f6f2f6e0a11")


def _j(value: Any) -> str:
    return json.dumps(value if value is not None else {}, ensure_ascii=False, default=str)


def normalize_ws(value: str) -> str:
    return _WS_RE.sub("", value or "")


def find_in_text(text_value: str, excerpt: str) -> tuple[int, int] | None:
    """在原文里定位短句（忽略空白差异），返回原文中的 [start, end)。"""

    key = normalize_ws(excerpt)
    if not key or not text_value:
        return None
    # 快路径：原文直接包含
    direct = text_value.find(excerpt)
    if direct >= 0:
        return direct, direct + len(excerpt)
    norm_chars: list[str] = []
    index_map: list[int] = []
    for idx, ch in enumerate(text_value):
        if not ch.isspace():
            norm_chars.append(ch)
            index_map.append(idx)
    haystack = "".join(norm_chars)
    pos = haystack.find(key)
    if pos < 0:
        return None
    start = index_map[pos]
    end = index_map[pos + len(key) - 1] + 1
    return start, end


class AdaptiveStore:
    def __init__(self, engine: Any) -> None:
        self.engine = engine

    def ensure_schema(self) -> None:
        ar_schema.ensure_schema(self.engine)

    # ------------------------------------------------------------ config
    def get_config_value(self, scope: str, key: str) -> Any:
        self.ensure_schema()
        with self.engine.connect() as connection:
            row = connection.execute(
                text("select value from ar_config where scope = :s and key = :k"),
                {"s": scope, "k": key},
            ).scalar()
        return row

    def set_config_value(self, scope: str, key: str, value: Any) -> None:
        self.ensure_schema()
        with self.engine.begin() as connection:
            connection.execute(
                text(
                    "insert into ar_config (scope, key, value, updated_at) "
                    "values (:s, :k, cast(:v as jsonb), now()) "
                    "on conflict (scope, key) do update set value = excluded.value, updated_at = now()"
                ),
                {"s": scope, "k": key, "v": _j(value)},
            )

    def resolve_config(self, book_id: int | None, overrides: dict[str, Any] | None = None) -> dict[str, Any]:
        global_cfg = None
        book_cfg = None
        try:
            global_cfg = self.get_config_value("global", "adaptive_config")
            if book_id:
                book_cfg = self.get_config_value(f"book:{book_id}", "adaptive_config")
        except Exception:  # noqa: BLE001
            global_cfg, book_cfg = None, None
        provider = "local"
        try:
            from app.config import get_settings, uses_network_api

            provider = "api" if uses_network_api(get_settings()) else "local"
        except Exception:  # noqa: BLE001
            provider = "local"
        return modes.resolve_config(db_config=book_cfg, global_config=global_cfg,
                                    overrides=overrides, provider=provider)

    def save_config(self, book_id: int | None, patch: dict[str, Any], *, global_scope: bool = False) -> dict[str, Any]:
        scope = "global" if (global_scope or not book_id) else f"book:{book_id}"
        current = self.get_config_value(scope, "adaptive_config") or {}
        merged = modes.deep_merge(current, patch or {})
        self.set_config_value(scope, "adaptive_config", merged)
        return self.resolve_config(book_id, None) if not global_scope and book_id else merged

    # ---------------------------------------------------------- snapshots
    def get_or_create_snapshot(
        self, *, book_id: int, source_hash: str, source_path: str,
        total_chapters: int, total_chars: int, total_lines: int,
        publication_status: str = "unknown", meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self.ensure_schema()
        with self.engine.begin() as connection:
            row = connection.execute(
                text(
                    """
                    insert into ar_snapshots (book_id, source_hash, source_path, total_chapters,
                        total_chars, total_lines, publication_status, meta)
                    values (:b, :h, :p, :tc, :tch, :tl, :ps, cast(:m as jsonb))
                    on conflict (book_id, source_hash) do update set
                        source_path = excluded.source_path,
                        total_chapters = excluded.total_chapters,
                        total_chars = excluded.total_chars,
                        total_lines = excluded.total_lines,
                        publication_status = excluded.publication_status,
                        meta = ar_snapshots.meta || excluded.meta
                    returning *
                    """
                ),
                {"b": book_id, "h": source_hash, "p": source_path, "tc": total_chapters,
                 "tch": total_chars, "tl": total_lines, "ps": publication_status, "m": _j(meta or {})},
            ).mappings().first()
        return dict(row)

    def get_snapshot(self, snapshot_id: int) -> dict[str, Any] | None:
        self.ensure_schema()
        with self.engine.connect() as connection:
            row = connection.execute(
                text("select * from ar_snapshots where id = :id"), {"id": snapshot_id}
            ).mappings().first()
        return dict(row) if row else None

    def latest_snapshot(self, book_id: int) -> dict[str, Any] | None:
        self.ensure_schema()
        with self.engine.connect() as connection:
            row = connection.execute(
                text("select * from ar_snapshots where book_id = :b order by id desc limit 1"),
                {"b": book_id},
            ).mappings().first()
        return dict(row) if row else None

    def snapshot_by_hash(self, book_id: int, source_hash: str) -> dict[str, Any] | None:
        self.ensure_schema()
        with self.engine.connect() as connection:
            row = connection.execute(
                text("select * from ar_snapshots where book_id = :b and source_hash = :h"),
                {"b": book_id, "h": source_hash},
            ).mappings().first()
        return dict(row) if row else None

    def replace_chapters(self, snapshot_id: int, book_id: int, chapters: Sequence[dict[str, Any]]) -> int:
        self.ensure_schema()
        with self.engine.begin() as connection:
            connection.execute(text("delete from ar_paragraphs where snapshot_id = :s"), {"s": snapshot_id})
            connection.execute(text("delete from ar_chapters where snapshot_id = :s"), {"s": snapshot_id})
            for ch in chapters:
                connection.execute(
                    text(
                        """
                        insert into ar_chapters (snapshot_id, book_id, chapter_id, chapter_number,
                            chapter_occurrence, chapter_title, chapter_hash, word_count, char_count,
                            start_line, end_line, start_offset, end_offset, duplicate_candidate,
                            duplicate_of, text, meta)
                        values (:s, :b, :cid, :num, :occ, :title, :hash, :wc, :cc, :sl, :el, :so, :eo,
                            :dup, :dupo, :txt, cast(:meta as jsonb))
                        """
                    ),
                    {
                        "s": snapshot_id, "b": book_id, "cid": ch["chapter_id"],
                        "num": ch["chapter_number"], "occ": ch["chapter_occurrence"],
                        "title": ch["chapter_title"], "hash": ch["chapter_hash"],
                        "wc": ch["word_count"], "cc": ch["char_count"],
                        "sl": ch["start_line"], "el": ch["end_line"],
                        "so": ch["start_offset"], "eo": ch["end_offset"],
                        "dup": bool(ch.get("duplicate_candidate")),
                        "dupo": ch.get("duplicate_of") or "",
                        "txt": ch["text"], "meta": _j(ch.get("meta") or {}),
                    },
                )
                for para in ch.get("paragraphs") or []:
                    connection.execute(
                        text(
                            """
                            insert into ar_paragraphs (snapshot_id, book_id, chapter_id, paragraph_id,
                                paragraph_index, start_line, end_line, start_offset, end_offset,
                                local_start, local_end, text_hash)
                            values (:s, :b, :cid, :pid, :idx, :sl, :el, :so, :eo, :ls, :le, :th)
                            """
                        ),
                        {
                            "s": snapshot_id, "b": book_id, "cid": ch["chapter_id"],
                            "pid": f"{ch['chapter_id']}_p{int(para['paragraph_index']):03d}",
                            "idx": para["paragraph_index"], "sl": para["start_line"],
                            "el": para["end_line"], "so": para["start_offset"],
                            "eo": para["end_offset"], "ls": para["local_start"],
                            "le": para["local_end"], "th": para["text_hash"],
                        },
                    )
        return len(chapters)

    def list_chapters(self, snapshot_id: int) -> list[dict[str, Any]]:
        self.ensure_schema()
        with self.engine.connect() as connection:
            rows = connection.execute(
                text("select * from ar_chapters where snapshot_id = :s order by chapter_number, id"),
                {"s": snapshot_id},
            ).mappings().all()
        return [dict(r) for r in rows]

    def get_chapter(self, snapshot_id: int, *, chapter_id: str | None = None,
                    chapter_number: int | None = None) -> dict[str, Any] | None:
        self.ensure_schema()
        with self.engine.connect() as connection:
            if chapter_id:
                row = connection.execute(
                    text("select * from ar_chapters where snapshot_id = :s and chapter_id = :c"),
                    {"s": snapshot_id, "c": chapter_id},
                ).mappings().first()
            else:
                row = connection.execute(
                    text("select * from ar_chapters where snapshot_id = :s and chapter_number = :n "
                         "order by chapter_occurrence, id limit 1"),
                    {"s": snapshot_id, "n": int(chapter_number or 0)},
                ).mappings().first()
        return dict(row) if row else None

    def list_paragraphs(self, snapshot_id: int, chapter_id: str | None = None) -> list[dict[str, Any]]:
        self.ensure_schema()
        base_sql = (
            "select p.*, c.text as chapter_text from ar_paragraphs p "
            "join ar_chapters c on c.snapshot_id = p.snapshot_id and c.chapter_id = p.chapter_id "
            "where p.snapshot_id = :s "
        )
        with self.engine.connect() as connection:
            if chapter_id:
                rows = connection.execute(
                    text(base_sql + "and p.chapter_id = :c order by p.paragraph_index"),
                    {"s": snapshot_id, "c": chapter_id},
                ).mappings().all()
            else:
                rows = connection.execute(
                    text(base_sql + "order by p.chapter_id, p.paragraph_index"),
                    {"s": snapshot_id},
                ).mappings().all()
        out: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            chapter_text = str(item.pop("chapter_text", "") or "")
            item["text"] = chapter_text[int(item.get("local_start") or 0):int(item.get("local_end") or 0)]
            out.append(item)
        return out

    def mark_all_scanned(self, snapshot_id: int, book_id: int) -> int:
        """预处理完成后批量标记 scanned（确定性索引，不代表已阅读）。"""

        self.ensure_schema()
        with self.engine.begin() as connection:
            result = connection.execute(
                text(
                    """
                    insert into ar_chapter_read_state (snapshot_id, chapter_id, book_id, scanned)
                    select snapshot_id, chapter_id, book_id, true from ar_chapters
                    where snapshot_id = :s
                    on conflict (snapshot_id, chapter_id) do update set
                        scanned = true, updated_at = now()
                    """
                ),
                {"s": snapshot_id},
            )
        return int(getattr(result, "rowcount", 0) or 0)

    # --------------------------------------------------------- read state
    def mark_read_state(self, snapshot_id: int, book_id: int, chapter_id: str,
                        *, skim_chars: int = 0, **flags: Any) -> None:
        self.ensure_schema()
        cols = ("scanned", "skimmed", "sampled", "deep_read", "outline_generated",
                "metadata_indexed", "reviewed", "corrected")
        values = {c: bool(flags.get(c, False)) for c in cols}
        with self.engine.begin() as connection:
            connection.execute(
                text(
                    """
                    insert into ar_chapter_read_state (snapshot_id, chapter_id, book_id,
                        scanned, skimmed, sampled, deep_read, outline_generated,
                        metadata_indexed, reviewed, corrected, skim_chars)
                    values (:s, :c, :b, :sc, :sk, :sa, :dr, :og, :mi, :rv, :co, :skc)
                    on conflict (snapshot_id, chapter_id) do update set
                        scanned = ar_chapter_read_state.scanned or excluded.scanned,
                        skimmed = ar_chapter_read_state.skimmed or excluded.skimmed,
                        sampled = ar_chapter_read_state.sampled or excluded.sampled,
                        deep_read = ar_chapter_read_state.deep_read or excluded.deep_read,
                        outline_generated = ar_chapter_read_state.outline_generated or excluded.outline_generated,
                        metadata_indexed = ar_chapter_read_state.metadata_indexed or excluded.metadata_indexed,
                        reviewed = ar_chapter_read_state.reviewed or excluded.reviewed,
                        corrected = ar_chapter_read_state.corrected or excluded.corrected,
                        skim_chars = greatest(ar_chapter_read_state.skim_chars, excluded.skim_chars),
                        updated_at = now()
                    """
                ),
                {"s": snapshot_id, "c": chapter_id, "b": book_id, "sc": values["scanned"],
                 "sk": values["skimmed"], "sa": values["sampled"], "dr": values["deep_read"],
                 "og": values["outline_generated"], "mi": values["metadata_indexed"],
                 "rv": values["reviewed"], "co": values["corrected"], "skc": int(skim_chars or 0)},
            )

    def read_states(self, snapshot_id: int) -> dict[str, dict[str, Any]]:
        self.ensure_schema()
        with self.engine.connect() as connection:
            rows = connection.execute(
                text("select * from ar_chapter_read_state where snapshot_id = :s"),
                {"s": snapshot_id},
            ).mappings().all()
        return {r["chapter_id"]: dict(r) for r in rows}

    # -------------------------------------------------------------- tasks
    def create_task(self, *, book_id: int, snapshot_id: int | None, task_type: str,
                    reading_mode: str = "adaptive_fast", target_range: dict[str, Any] | None = None,
                    priority: int = 0, meta: dict[str, Any] | None = None,
                    status: str = "pending") -> dict[str, Any]:
        self.ensure_schema()
        task_id = str(uuid.uuid4())
        with self.engine.begin() as connection:
            connection.execute(
                text(
                    """
                    insert into ar_tasks (task_id, book_id, snapshot_id, task_type, reading_mode,
                        target_range, status, priority, meta)
                    values (:tid, :b, :s, :tt, :rm, cast(:tr as jsonb), :st, :pr, cast(:m as jsonb))
                    """
                ),
                {"tid": task_id, "b": book_id, "s": snapshot_id, "tt": task_type,
                 "rm": reading_mode, "tr": _j(target_range or {}), "st": status,
                 "pr": int(priority or 0), "m": _j(meta or {})},
            )
        return self.get_task(task_id) or {}

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        self.ensure_schema()
        with self.engine.connect() as connection:
            row = connection.execute(
                text("select * from ar_tasks where task_id = :t"), {"t": task_id}
            ).mappings().first()
        return dict(row) if row else None

    def update_task(self, task_id: str, **fields: Any) -> dict[str, Any] | None:
        self.ensure_schema()
        json_fields = {"progress", "resume_cursor", "result", "meta", "target_range"}
        pieces = ["updated_at = now()"]
        params: dict[str, Any] = {"t": task_id}
        for key, value in fields.items():
            if key in json_fields:
                pieces.append(f"{key} = cast(:{key} as jsonb)")
                params[key] = _j(value)
            elif key == "finished":
                if value:
                    pieces.append("finished_at = now()")
                else:
                    pieces.append("finished_at = null")
            else:
                pieces.append(f"{key} = :{key}")
                params[key] = value
        with self.engine.begin() as connection:
            connection.execute(
                text(f"update ar_tasks set {', '.join(pieces)} where task_id = :t"), params
            )
        return self.get_task(task_id)

    def list_tasks(self, book_id: int, *, task_type: str | None = None,
                   status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        self.ensure_schema()
        clauses = ["book_id = :b"]
        params: dict[str, Any] = {"b": book_id, "limit": limit}
        if task_type:
            clauses.append("task_type = :tt")
            params["tt"] = task_type
        if status:
            clauses.append("status = :st")
            params["st"] = status
        with self.engine.connect() as connection:
            rows = connection.execute(
                text(f"select * from ar_tasks where {' and '.join(clauses)} "
                     f"order by created_at desc, task_id desc limit :limit"),
                params,
            ).mappings().all()
        return [dict(r) for r in rows]

    def active_pipeline(self, book_id: int) -> dict[str, Any] | None:
        self.ensure_schema()
        with self.engine.connect() as connection:
            row = connection.execute(
                text("select * from ar_tasks where book_id = :b and task_type = 'PIPELINE' "
                     "and status in ('pending','running','paused') order by created_at desc limit 1"),
                {"b": book_id},
            ).mappings().first()
        return dict(row) if row else None

    def recover_running_tasks(self) -> int:
        self.ensure_schema()
        with self.engine.begin() as connection:
            count = connection.execute(
                text("update ar_tasks set status = 'pending', updated_at = now() "
                     "where status = 'running'")
            ).rowcount
        return int(count or 0)

    # ----------------------------------------------------------- evidence
    def verify_excerpt(self, snapshot_id: int, excerpt: str, *,
                       chapter_id: str | None = None) -> dict[str, Any] | None:
        """把模型给的原文短句回查原文：返回真实章节/行号/偏移；找不到返回 None。"""

        if not excerpt or not str(excerpt).strip():
            return None
        self.ensure_schema()
        with self.engine.connect() as connection:
            if chapter_id:
                rows = connection.execute(
                    text("select chapter_id, chapter_number, chapter_title, text, start_line "
                         "from ar_chapters where snapshot_id = :s and chapter_id = :c"),
                    {"s": snapshot_id, "c": chapter_id},
                ).mappings().all()
            else:
                rows = connection.execute(
                    text("select chapter_id, chapter_number, chapter_title, text, start_line "
                         "from ar_chapters where snapshot_id = :s order by chapter_number, id"),
                    {"s": snapshot_id},
                ).mappings().all()
        for row in rows:
            found = find_in_text(str(row["text"] or ""), str(excerpt))
            if not found:
                continue
            local_start, local_end = found
            body = str(row["text"] or "")
            start_line = int(row["start_line"]) + body[:local_start].count("\n")
            end_line = int(row["start_line"]) + body[:local_end].count("\n")
            chapter_row = self.get_chapter(snapshot_id, chapter_id=str(row["chapter_id"]))
            base_offset = int((chapter_row or {}).get("start_offset") or 0)
            return {
                "chapter_id": str(row["chapter_id"]),
                "chapter_number": int(row["chapter_number"]),
                "start_line": start_line,
                "end_line": end_line,
                "start_offset": base_offset + local_start,
                "end_offset": base_offset + local_end,
                "excerpt": str(excerpt).strip()[:200],
                "evidence_hash": hashlib.sha256(normalize_ws(str(excerpt)).encode("utf-8")).hexdigest(),
            }
        return None

    def add_evidence(self, *, book_id: int, snapshot_id: int, chapter_id: str,
                     excerpt: str, verified: bool, match: dict[str, Any] | None = None) -> str:
        self.ensure_schema()
        evidence_id = str(uuid.uuid4())
        m = match or {}
        with self.engine.begin() as connection:
            connection.execute(
                text(
                    """
                    insert into ar_evidence (evidence_id, book_id, snapshot_id, chapter_id,
                        start_line, end_line, start_offset, end_offset, excerpt, verified, evidence_hash)
                    values (:eid, :b, :s, :c, :sl, :el, :so, :eo, :ex, :v, :h)
                    """
                ),
                {"eid": evidence_id, "b": book_id, "s": snapshot_id, "c": chapter_id,
                 "sl": int(m.get("start_line") or 0), "el": int(m.get("end_line") or 0),
                 "so": int(m.get("start_offset") or 0), "eo": int(m.get("end_offset") or 0),
                 "ex": str(excerpt or "")[:300], "v": bool(verified),
                 "h": str(m.get("evidence_hash") or hashlib.sha256(normalize_ws(excerpt).encode("utf-8")).hexdigest())},
            )
        return evidence_id

    # ------------------------------------------------------------- assets
    @staticmethod
    def stable_asset_id(book_id: int, source_hash: str, asset_type: str, key: str) -> str:
        raw = f"novel-rag:{book_id}:{source_hash}:{asset_type}:{key}"
        return str(uuid.uuid5(_NS, raw))

    def get_asset(self, asset_id: str, revision: int | None = None) -> dict[str, Any] | None:
        self.ensure_schema()
        with self.engine.connect() as connection:
            if revision is not None:
                row = connection.execute(
                    text("select * from ar_assets where asset_id = :a and revision = :r"),
                    {"a": asset_id, "r": int(revision)},
                ).mappings().first()
            else:
                row = connection.execute(
                    text("select * from ar_assets where asset_id = :a order by revision desc limit 1"),
                    {"a": asset_id},
                ).mappings().first()
        return dict(row) if row else None

    def upsert_asset(
        self, *, book_id: int, snapshot_id: int | None, asset_type: str, key: str,
        title: str, content: Any, scope: dict[str, Any] | None = None,
        confidence: str = "medium", status: str = "provisional",
        evidence_refs: list[Any] | None = None, revision_reason: str = "",
        actor: str = "system", source_hash: str = "", review_status: str = "unverified",
    ) -> dict[str, Any]:
        """按稳定 ID 写入资产；内容/状态无变化时不产生新版本（幂等，避免重复资产）。"""

        self.ensure_schema()
        asset_id = self.stable_asset_id(book_id, source_hash, asset_type, key)
        latest = self.get_asset(asset_id)
        scope = scope or {}
        evidence_refs = evidence_refs or []
        if latest is not None:
            same = (
                latest.get("content") == content
                and latest.get("status") == status
                and latest.get("title") == title
                and (latest.get("scope") or {}) == scope
                and latest.get("confidence") == confidence
                and (latest.get("evidence_refs") or []) == evidence_refs
            )
            if same:
                return {"asset": latest, "created": False, "changed": False,
                        "asset_id": asset_id, "revision": int(latest["revision"])}
            revision = int(latest["revision"]) + 1
            supersedes = f"{asset_id}@r{int(latest['revision'])}"
        else:
            revision = 1
            supersedes = ""
        with self.engine.begin() as connection:
            connection.execute(
                text(
                    """
                    insert into ar_assets (asset_id, revision, book_id, snapshot_id, asset_type,
                        asset_key, title, content, scope, confidence, status, evidence_refs,
                        supersedes, revision_reason, review_status, actor)
                    values (:aid, :rev, :b, :s, :t, :k, :title, cast(:content as jsonb),
                        cast(:scope as jsonb), :conf, :st, cast(:ev as jsonb), :sup, :reason,
                        :rs, :actor)
                    """
                ),
                {"aid": asset_id, "rev": revision, "b": book_id, "s": snapshot_id, "t": asset_type,
                 "k": key, "title": title[:200], "content": _j(content), "scope": _j(scope),
                 "conf": confidence, "st": status, "ev": _j(evidence_refs), "sup": supersedes,
                 "reason": revision_reason[:300], "rs": review_status, "actor": actor},
            )
        asset = self.get_asset(asset_id)
        return {"asset": asset, "created": latest is None, "changed": True,
                "asset_id": asset_id, "revision": revision}

    def list_assets(self, book_id: int, *, asset_type: str | None = None,
                    status: str | None = None, include_inactive: bool = False,
                    limit: int = 1000) -> list[dict[str, Any]]:
        """返回每个 asset_id 的最新版本（可按类型/状态过滤）。"""

        self.ensure_schema()
        clauses = ["a.book_id = :b"]
        params: dict[str, Any] = {"b": book_id, "limit": limit}
        if asset_type:
            clauses.append("a.asset_type = :t")
            params["t"] = asset_type
        if status:
            clauses.append("a.status = :st")
            params["st"] = status
        elif not include_inactive:
            clauses.append("a.status not in ('invalidated')")
        with self.engine.connect() as connection:
            rows = connection.execute(
                text(
                    f"""
                    select a.* from ar_assets a
                    join (select asset_id, max(revision) as max_rev from ar_assets
                          where book_id = :b group by asset_id) m
                      on m.asset_id = a.asset_id and m.max_rev = a.revision
                    where {' and '.join(clauses)}
                    order by a.asset_type, a.asset_key
                    limit :limit
                    """
                ),
                params,
            ).mappings().all()
        return [dict(r) for r in rows]

    def list_asset_revisions(self, asset_id: str) -> list[dict[str, Any]]:
        self.ensure_schema()
        with self.engine.connect() as connection:
            rows = connection.execute(
                text("select * from ar_assets where asset_id = :a order by revision"),
                {"a": asset_id},
            ).mappings().all()
        return [dict(r) for r in rows]

    def set_asset_status(self, asset_id: str, status: str, *, reason: str = "",
                         actor: str = "system") -> dict[str, Any] | None:
        """只改状态（不产生内容新版本），并记录到历史。"""

        latest = self.get_asset(asset_id)
        if latest is None:
            return None
        if latest.get("status") == status:
            return latest
        with self.engine.begin() as connection:
            connection.execute(
                text("update ar_assets set status = :st, revision_reason = :r, actor = :a, "
                     "updated_at = now() where asset_id = :id and revision = :rev"),
                {"st": status, "r": reason[:300], "a": actor, "id": asset_id,
                 "rev": int(latest["revision"])},
            )
        return self.get_asset(asset_id)

    def append_asset_revision(self, *, asset_id: str, book_id: int, snapshot_id: int | None,
                              asset_type: str, asset_key: str, title: str, content: Any,
                              scope: dict[str, Any], confidence: str, status: str,
                              evidence_refs: list[Any], revision_reason: str,
                              actor: str, review_status: str = "unverified",
                              expected_revision: int | None = None) -> dict[str, Any]:
        """带乐观锁的版本提交：expected_revision 与当前最新版本不一致则拒绝。"""

        self.ensure_schema()
        latest = self.get_asset(asset_id)
        current_rev = int(latest["revision"]) if latest else 0
        if expected_revision is not None and current_rev != int(expected_revision):
            raise RuntimeError(
                f"revision conflict: expected r{expected_revision}, current r{current_rev}"
            )
        new_rev = current_rev + 1
        with self.engine.begin() as connection:
            connection.execute(
                text(
                    """
                    insert into ar_assets (asset_id, revision, book_id, snapshot_id, asset_type,
                        asset_key, title, content, scope, confidence, status, evidence_refs,
                        supersedes, revision_reason, review_status, actor)
                    values (:aid, :rev, :b, :s, :t, :k, :title, cast(:content as jsonb),
                        cast(:scope as jsonb), :conf, :st, cast(:ev as jsonb), :sup, :reason,
                        :rs, :actor)
                    """
                ),
                {"aid": asset_id, "rev": new_rev, "b": book_id, "s": snapshot_id, "t": asset_type,
                 "k": asset_key, "title": title[:200], "content": _j(content), "scope": _j(scope),
                 "conf": confidence, "st": status, "ev": _j(evidence_refs),
                 "sup": f"{asset_id}@r{current_rev}" if current_rev else "",
                 "reason": revision_reason[:300], "rs": review_status, "actor": actor},
            )
        return self.get_asset(asset_id) or {}

    # ------------------------------------------------------- dependencies
    def add_dependency(self, *, book_id: int, source_asset_id: str, target_asset_id: str,
                       dependency_type: str = "derived_from",
                       source_revision: int = 0, target_revision: int = 0) -> None:
        if not source_asset_id or not target_asset_id or source_asset_id == target_asset_id:
            return
        self.ensure_schema()
        dep_id = str(uuid.uuid5(_NS, f"dep:{source_asset_id}:{target_asset_id}:{dependency_type}"))
        with self.engine.begin() as connection:
            connection.execute(
                text(
                    """
                    insert into ar_asset_dependencies (dependency_id, book_id, source_asset_id,
                        target_asset_id, dependency_type, source_revision, target_revision, status)
                    values (:d, :b, :s, :t, :ty, :sr, :tr, 'fresh')
                    on conflict (source_asset_id, target_asset_id, dependency_type) do update set
                        source_revision = excluded.source_revision,
                        target_revision = excluded.target_revision,
                        updated_at = now()
                    """
                ),
                {"d": dep_id, "b": book_id, "s": source_asset_id, "t": target_asset_id,
                 "ty": dependency_type, "sr": int(source_revision or 0), "tr": int(target_revision or 0)},
            )

    def list_dependencies(self, book_id: int) -> list[dict[str, Any]]:
        self.ensure_schema()
        with self.engine.connect() as connection:
            rows = connection.execute(
                text("select * from ar_asset_dependencies where book_id = :b"), {"b": book_id}
            ).mappings().all()
        return [dict(r) for r in rows]

    def dependents_of(self, book_id: int, asset_id: str) -> list[dict[str, Any]]:
        deps = self.list_dependencies(book_id)
        edges: dict[str, list[dict[str, Any]]] = {}
        for dep in deps:
            edges.setdefault(dep["source_asset_id"], []).append(dep)
        seen: set[str] = {asset_id}
        out: list[dict[str, Any]] = []
        queue = [asset_id]
        while queue:
            current = queue.pop(0)
            for dep in edges.get(current, []):
                target = dep["target_asset_id"]
                if target in seen:
                    continue
                seen.add(target)
                out.append(dep)
                queue.append(target)
        return out

    def mark_dependency_stale(self, dependency_id: str) -> None:
        self.set_dependency_status(dependency_id, "stale")

    def set_dependency_status(self, dependency_id: str, status: str) -> None:
        self.ensure_schema()
        with self.engine.begin() as connection:
            connection.execute(
                text("update ar_asset_dependencies set status = :st, updated_at = now() "
                     "where dependency_id = :d"),
                {"st": status, "d": dependency_id},
            )

    # ------------------------------------------------------------- events
    def replace_events_range(self, *, book_id: int, snapshot_id: int,
                             chapter_start: int, chapter_end: int,
                             events: Iterable[dict[str, Any]], asset_id: str = "") -> int:
        self.ensure_schema()
        with self.engine.begin() as connection:
            connection.execute(
                text("delete from ar_events where book_id = :b and snapshot_id = :s "
                     "and chapter_number between :a and :z"),
                {"b": book_id, "s": snapshot_id, "a": int(chapter_start), "z": int(chapter_end)},
            )
            count = 0
            for ev in events:
                connection.execute(
                    text(
                        """
                        insert into ar_events (event_id, book_id, snapshot_id, chapter_id,
                            chapter_number, summary, characters, cause, result, state_changes,
                            unresolved, evidence_refs, confidence, asset_id, needs_review)
                        values (:eid, :b, :s, :cid, :num, :sum, cast(:chars as jsonb), :cause,
                            :res, cast(:sc as jsonb), cast(:un as jsonb), cast(:ev as jsonb),
                            :conf, :aid, :nr)
                        """
                    ),
                    {"eid": ev["event_id"], "b": book_id, "s": snapshot_id, "cid": ev["chapter_id"],
                     "num": int(ev.get("chapter_number") or 0), "sum": ev.get("summary") or "",
                     "chars": _j(ev.get("characters") or []), "cause": ev.get("cause") or "",
                     "res": ev.get("result") or "", "sc": _j(ev.get("state_changes") or []),
                     "un": _j(ev.get("unresolved") or []), "ev": _j(ev.get("evidence_refs") or []),
                     "conf": ev.get("confidence") or "medium", "aid": asset_id,
                     "nr": bool(ev.get("needs_review"))},
                )
                count += 1
        return count

    def replace_events_for_chapters(self, *, book_id: int, snapshot_id: int,
                                    chapter_numbers: Iterable[int],
                                    events: Iterable[dict[str, Any]]) -> int:
        """只替换指定章节号的事件（补充模式用：不触碰其它章节已有事件）。"""

        self.ensure_schema()
        nums = sorted({int(x) for x in chapter_numbers})
        if not nums:
            return 0
        with self.engine.begin() as connection:
            connection.execute(
                text("delete from ar_events where book_id = :b and snapshot_id = :s "
                     "and chapter_number = any(:nums)"),
                {"b": book_id, "s": snapshot_id, "nums": nums},
            )
            count = 0
            for ev in events:
                connection.execute(
                    text(
                        """
                        insert into ar_events (event_id, book_id, snapshot_id, chapter_id,
                            chapter_number, summary, characters, cause, result, state_changes,
                            unresolved, evidence_refs, confidence, asset_id, needs_review)
                        values (:eid, :b, :s, :cid, :num, :sum, cast(:chars as jsonb), :cause,
                            :res, cast(:sc as jsonb), cast(:un as jsonb), cast(:ev as jsonb),
                            :conf, :aid, :nr)
                        """
                    ),
                    {"eid": ev["event_id"], "b": book_id, "s": snapshot_id, "cid": ev["chapter_id"],
                     "num": int(ev.get("chapter_number") or 0), "sum": ev.get("summary") or "",
                     "chars": _j(ev.get("characters") or []), "cause": ev.get("cause") or "",
                     "res": ev.get("result") or "", "sc": _j(ev.get("state_changes") or []),
                     "un": _j(ev.get("unresolved") or []), "ev": _j(ev.get("evidence_refs") or []),
                     "conf": ev.get("confidence") or "medium", "aid": "",
                     "nr": bool(ev.get("needs_review"))},
                )
                count += 1
        return count

    def replace_events_for_chapter_ids(self, *, book_id: int, snapshot_id: int,
                                       chapter_ids: Iterable[str],
                                       events: Iterable[dict[str, Any]]) -> int:
        """只替换指定 chapter_id 的事件（同一章号可能对应多章，补充模式必须按 id 精确替换）。"""

        self.ensure_schema()
        ids = sorted({str(x) for x in chapter_ids if str(x)})
        if not ids:
            return 0
        with self.engine.begin() as connection:
            connection.execute(
                text("delete from ar_events where book_id = :b and snapshot_id = :s "
                     "and chapter_id = any(:ids)"),
                {"b": book_id, "s": snapshot_id, "ids": ids},
            )
            count = 0
            for ev in events:
                connection.execute(
                    text(
                        """
                        insert into ar_events (event_id, book_id, snapshot_id, chapter_id,
                            chapter_number, summary, characters, cause, result, state_changes,
                            unresolved, evidence_refs, confidence, asset_id, needs_review)
                        values (:eid, :b, :s, :cid, :num, :sum, cast(:chars as jsonb), :cause,
                            :res, cast(:sc as jsonb), cast(:un as jsonb), cast(:ev as jsonb),
                            :conf, :aid, :nr)
                        """
                    ),
                    {"eid": ev["event_id"], "b": book_id, "s": snapshot_id, "cid": ev["chapter_id"],
                     "num": int(ev.get("chapter_number") or 0), "sum": ev.get("summary") or "",
                     "chars": _j(ev.get("characters") or []), "cause": ev.get("cause") or "",
                     "res": ev.get("result") or "", "sc": _j(ev.get("state_changes") or []),
                     "un": _j(ev.get("unresolved") or []), "ev": _j(ev.get("evidence_refs") or []),
                     "conf": ev.get("confidence") or "medium", "aid": "",
                     "nr": bool(ev.get("needs_review"))},
                )
                count += 1
        return count

    def list_events(self, book_id: int, *, chapter_start: int | None = None,
                    chapter_end: int | None = None, limit: int = 2000) -> list[dict[str, Any]]:
        self.ensure_schema()
        clauses = ["book_id = :b"]
        params: dict[str, Any] = {"b": book_id, "limit": limit}
        if chapter_start is not None:
            clauses.append("chapter_number >= :cs")
            params["cs"] = int(chapter_start)
        if chapter_end is not None:
            clauses.append("chapter_number <= :ce")
            params["ce"] = int(chapter_end)
        with self.engine.connect() as connection:
            rows = connection.execute(
                text(f"select * from ar_events where {' and '.join(clauses)} "
                     f"order by chapter_number, event_id limit :limit"),
                params,
            ).mappings().all()
        return [dict(r) for r in rows]

    def events_in_chapters(self, book_id: int, chapter_ids: Sequence[str]) -> list[dict[str, Any]]:
        if not chapter_ids:
            return []
        self.ensure_schema()
        with self.engine.connect() as connection:
            rows = connection.execute(
                text("select * from ar_events where book_id = :b and chapter_id = any(:ids) "
                     "order by chapter_number, event_id"),
                {"b": book_id, "ids": list(chapter_ids)},
            ).mappings().all()
        return [dict(r) for r in rows]

    # ------------------------------------------------------ content index
    def replace_content_index_chapter(self, *, book_id: int, snapshot_id: int, chapter_id: str,
                                      chapter_number: int, source_hash: str,
                                      rows: Sequence[dict[str, Any]]) -> int:
        self.ensure_schema()
        with self.engine.begin() as connection:
            connection.execute(
                text("delete from ar_content_index where book_id = :b and snapshot_id = :s "
                     "and chapter_id = :c"),
                {"b": book_id, "s": snapshot_id, "c": chapter_id},
            )
            for row in rows:
                connection.execute(
                    text(
                        """
                        insert into ar_content_index (scene_id, book_id, snapshot_id, chapter_id,
                            chapter_number, source_hash, start_offset, end_offset, start_line,
                            end_line, content_label, narrative_context, confidence, review_status)
                        values (:sid, :b, :s, :c, :num, :sh, :so, :eo, :sl, :el, :lbl,
                            cast(:ctx as jsonb), :conf, :rs)
                        """
                    ),
                    {"sid": row["scene_id"], "b": book_id, "s": snapshot_id, "c": chapter_id,
                     "num": int(chapter_number), "sh": source_hash, "so": int(row["start_offset"]),
                     "eo": int(row["end_offset"]), "sl": int(row["start_line"]),
                     "el": int(row["end_line"]), "lbl": row["content_label"],
                     "ctx": _j(row.get("narrative_context") or {}),
                     "conf": row.get("confidence") or "medium",
                     "rs": row.get("review_status") or "unverified"},
                )
        return len(rows)

    def list_content_index(self, book_id: int, *, chapter_number: int | None = None,
                           content_label: str | None = None, limit: int = 1000) -> list[dict[str, Any]]:
        self.ensure_schema()
        clauses = ["book_id = :b"]
        params: dict[str, Any] = {"b": book_id, "limit": limit}
        if chapter_number is not None:
            clauses.append("chapter_number = :n")
            params["n"] = int(chapter_number)
        if content_label:
            clauses.append("content_label = :l")
            params["l"] = content_label
        with self.engine.connect() as connection:
            rows = connection.execute(
                text(f"select * from ar_content_index where {' and '.join(clauses)} "
                     f"order by chapter_number, start_offset limit :limit"),
                params,
            ).mappings().all()
        return [dict(r) for r in rows]

    def content_index_chapters(self, book_id: int) -> set[int]:
        self.ensure_schema()
        with self.engine.connect() as connection:
            rows = connection.execute(
                text("select distinct chapter_number from ar_content_index where book_id = :b"),
                {"b": book_id},
            ).scalars().all()
        return {int(x) for x in rows}

    def content_index_chapter_ids(self, book_id: int) -> set[str]:
        """已建立内容索引的 chapter_id 集合（重复章号章节也能正确统计覆盖）。"""

        self.ensure_schema()
        with self.engine.connect() as connection:
            rows = connection.execute(
                text("select distinct chapter_id from ar_content_index where book_id = :b"),
                {"b": book_id},
            ).scalars().all()
        return {str(x) for x in rows}

    # ------------------------------------------------- reviews / patches
    def create_review(self, *, book_id: int, snapshot_id: int | None, instruction: str,
                      locator: dict[str, Any], target_assets: list[str], user_claim: str,
                      feedback_type: str, review_scope: str, auto_expand: bool,
                      propagate_changes: bool, apply_mode: str, priority: str,
                      status: str = "pending") -> dict[str, Any]:
        self.ensure_schema()
        review_id = str(uuid.uuid4())
        with self.engine.begin() as connection:
            connection.execute(
                text(
                    """
                    insert into ar_reviews (review_id, book_id, snapshot_id, instruction, locator,
                        target_assets, user_claim, feedback_type, review_scope, auto_expand,
                        propagate_changes, apply_mode, priority, status)
                    values (:rid, :b, :s, :ins, cast(:loc as jsonb), cast(:ta as jsonb), :uc,
                        :ft, :rs, :ae, :pc, :am, :pr, :st)
                    """
                ),
                {"rid": review_id, "b": book_id, "s": snapshot_id, "ins": instruction[:2000],
                 "loc": _j(locator or {}), "ta": _j(target_assets or []), "uc": user_claim[:1000],
                 "ft": feedback_type, "rs": review_scope, "ae": bool(auto_expand),
                 "pc": bool(propagate_changes), "am": apply_mode, "pr": priority, "st": status},
            )
        return self.get_review(review_id) or {}

    def get_review(self, review_id: str) -> dict[str, Any] | None:
        self.ensure_schema()
        with self.engine.connect() as connection:
            row = connection.execute(
                text("select * from ar_reviews where review_id = :r"), {"r": review_id}
            ).mappings().first()
        return dict(row) if row else None

    def update_review(self, review_id: str, **fields: Any) -> dict[str, Any] | None:
        self.ensure_schema()
        json_fields = {"locator", "target_assets", "result"}
        pieces = ["updated_at = now()"]
        params: dict[str, Any] = {"r": review_id}
        for key, value in fields.items():
            if key in json_fields:
                pieces.append(f"{key} = cast(:{key} as jsonb)")
                params[key] = _j(value)
            elif key == "finished":
                if value:
                    pieces.append("finished_at = now()")
            else:
                pieces.append(f"{key} = :{key}")
                params[key] = value
        with self.engine.begin() as connection:
            connection.execute(
                text(f"update ar_reviews set {', '.join(pieces)} where review_id = :r"), params
            )
        return self.get_review(review_id)

    def list_reviews(self, book_id: int, *, status: str | None = None,
                     limit: int = 100) -> list[dict[str, Any]]:
        self.ensure_schema()
        clauses = ["book_id = :b"]
        params: dict[str, Any] = {"b": book_id, "limit": limit}
        if status:
            clauses.append("status = :st")
            params["st"] = status
        with self.engine.connect() as connection:
            rows = connection.execute(
                text(f"select * from ar_reviews where {' and '.join(clauses)} "
                     f"order by created_at desc limit :limit"),
                params,
            ).mappings().all()
        return [dict(r) for r in rows]

    def create_patch(self, *, review_id: str, book_id: int, snapshot_id: int | None,
                     asset_id: str, asset_type: str, revision_from: int, before: Any,
                     after: Any, diff: dict[str, Any], reason: str,
                     evidence_refs: list[Any], status: str = "preview") -> dict[str, Any]:
        self.ensure_schema()
        patch_id = str(uuid.uuid4())
        with self.engine.begin() as connection:
            connection.execute(
                text(
                    """
                    insert into ar_patches (patch_id, review_id, book_id, snapshot_id, asset_id,
                        asset_type, revision_from, before, after, diff, reason, status, evidence_refs)
                    values (:pid, :rid, :b, :s, :aid, :at, :rf, cast(:before as jsonb),
                        cast(:after as jsonb), cast(:diff as jsonb), :reason, :st, cast(:ev as jsonb))
                    """
                ),
                {"pid": patch_id, "rid": review_id, "b": book_id, "s": snapshot_id,
                 "aid": asset_id, "at": asset_type, "rf": int(revision_from),
                 "before": _j(before), "after": _j(after), "diff": _j(diff),
                 "reason": reason[:300], "st": status, "ev": _j(evidence_refs or [])},
            )
        return self.get_patch(patch_id) or {}

    def get_patch(self, patch_id: str) -> dict[str, Any] | None:
        self.ensure_schema()
        with self.engine.connect() as connection:
            row = connection.execute(
                text("select * from ar_patches where patch_id = :p"), {"p": patch_id}
            ).mappings().first()
        return dict(row) if row else None

    def list_patches(self, review_id: str | None = None, *, book_id: int | None = None,
                     status: str | None = None) -> list[dict[str, Any]]:
        self.ensure_schema()
        clauses: list[str] = []
        params: dict[str, Any] = {}
        if review_id:
            clauses.append("review_id = :r")
            params["r"] = review_id
        if book_id is not None:
            clauses.append("book_id = :b")
            params["b"] = book_id
        if status:
            clauses.append("status = :st")
            params["st"] = status
        where = f"where {' and '.join(clauses)}" if clauses else ""
        with self.engine.connect() as connection:
            rows = connection.execute(
                text(f"select * from ar_patches {where} order by created_at"), params
            ).mappings().all()
        return [dict(r) for r in rows]

    def update_patch(self, patch_id: str, **fields: Any) -> dict[str, Any] | None:
        self.ensure_schema()
        pieces: list[str] = []
        params: dict[str, Any] = {"p": patch_id}
        for key, value in fields.items():
            if key == "applied":
                if value:
                    pieces.append("applied_at = now()")
            elif key == "rolled_back":
                if value:
                    pieces.append("rolled_back_at = now()")
            elif key in {"before", "after", "diff", "evidence_refs"}:
                pieces.append(f"{key} = cast(:{key} as jsonb)")
                params[key] = _j(value)
            else:
                pieces.append(f"{key} = :{key}")
                params[key] = value
        if not pieces:
            return self.get_patch(patch_id)
        with self.engine.begin() as connection:
            connection.execute(
                text(f"update ar_patches set {', '.join(pieces)} where patch_id = :p"), params
            )
        return self.get_patch(patch_id)

    # ------------------------------------------------------------ history
    def add_history(self, *, book_id: int, review_id: str = "", action: str,
                    detail: dict[str, Any] | None = None) -> None:
        self.ensure_schema()
        with self.engine.begin() as connection:
            connection.execute(
                text("insert into ar_repair_history (review_id, book_id, action, detail) "
                     "values (:r, :b, :a, cast(:d as jsonb))"),
                {"r": review_id, "b": book_id, "a": action, "d": _j(detail or {})},
            )

    def list_history(self, book_id: int, *, review_id: str | None = None,
                     limit: int = 200) -> list[dict[str, Any]]:
        self.ensure_schema()
        clauses = ["book_id = :b"]
        params: dict[str, Any] = {"b": book_id, "limit": limit}
        if review_id:
            clauses.append("review_id = :r")
            params["r"] = review_id
        with self.engine.connect() as connection:
            rows = connection.execute(
                text(f"select * from ar_repair_history where {' and '.join(clauses)} "
                     f"order by id desc limit :limit"),
                params,
            ).mappings().all()
        return [dict(r) for r in rows]

    # ---------------------------------------------------------- llm calls
    def record_llm_call(self, *, task_type: str, model_id: str = "", prompt_version: str = "",
                        input_tokens: int = 0, output_tokens: int = 0, elapsed_seconds: float = 0.0,
                        retry_count: int = 0, cache_hit: bool = False, validation_result: str = "",
                        affected_asset_count: int = 0, task_id: str = "", book_id: int | None = None) -> None:
        try:
            self.ensure_schema()
            with self.engine.begin() as connection:
                connection.execute(
                    text(
                        """
                        insert into ar_llm_calls (task_id, book_id, task_type, model_id,
                            prompt_version, input_tokens, output_tokens, elapsed_seconds,
                            retry_count, cache_hit, validation_result, affected_asset_count)
                        values (:tid, :b, :tt, :m, :pv, :it, :ot, :es, :rc, :ch, :vr, :ac)
                        """
                    ),
                    {"tid": task_id, "b": book_id, "tt": task_type, "m": model_id,
                     "pv": prompt_version, "it": int(input_tokens), "ot": int(output_tokens),
                     "es": float(elapsed_seconds), "rc": int(retry_count), "ch": bool(cache_hit),
                     "vr": validation_result[:120], "ac": int(affected_asset_count)},
                )
        except Exception:  # noqa: BLE001 - 指标写入失败不影响主流程
            pass

    def list_llm_calls(self, *, task_type: str | None = None, task_id: str | None = None,
                       book_id: int | None = None, limit: int = 50) -> list[dict[str, Any]]:
        self.ensure_schema()
        clauses: list[str] = []
        params: dict[str, Any] = {"limit": limit}
        if task_type:
            clauses.append("task_type = :tt")
            params["tt"] = task_type
        if task_id:
            clauses.append("task_id = :tid")
            params["tid"] = task_id
        if book_id is not None:
            clauses.append("book_id = :b")
            params["b"] = book_id
        where = f"where {' and '.join(clauses)}" if clauses else ""
        with self.engine.connect() as connection:
            rows = connection.execute(
                text(f"select * from ar_llm_calls {where} order by id desc limit :limit"), params
            ).mappings().all()
        return [dict(r) for r in rows]

    def llm_usage_summary(self, *, book_id: int | None = None, task_type: str | None = None,
                          since_hours: float | None = None,
                          group_by: str = "task_type") -> dict[str, Any]:
        """模型用量统计：按 task_type / model_id / day / book_id 汇总 token 与耗时。"""

        self.ensure_schema()
        dim = {
            "task_type": "task_type",
            "model": "model_id",
            "day": "to_char(created_at at time zone 'UTC', 'YYYY-MM-DD')",
            "book": "coalesce(book_id::text, '(none)')",
        }.get(group_by, "task_type")
        clauses = ["1 = 1"]
        params: dict[str, Any] = {}
        if book_id is not None:
            clauses.append("book_id = :b")
            params["b"] = book_id
        if task_type:
            clauses.append("task_type = :tt")
            params["tt"] = task_type
        if since_hours is not None:
            clauses.append("created_at >= now() - (:h * interval '1 hour')")
            params["h"] = float(since_hours)
        where = " and ".join(clauses)
        with self.engine.connect() as connection:
            rows = connection.execute(
                text(
                    f"""
                    select {dim} as key,
                           count(*) as calls,
                           coalesce(sum(input_tokens), 0) as input_tokens,
                           coalesce(sum(output_tokens), 0) as output_tokens,
                           coalesce(sum(input_tokens) + sum(output_tokens), 0) as total_tokens,
                           round(coalesce(sum(elapsed_seconds), 0)::numeric, 1) as elapsed_seconds,
                           coalesce(sum(retry_count), 0) as retries,
                           count(*) filter (where cache_hit) as cache_hits,
                           count(*) filter (where validation_result like 'error:%') as errors,
                           count(distinct task_id) filter (where task_id <> '') as tasks
                    from ar_llm_calls where {where}
                    group by {dim} order by total_tokens desc limit 200
                    """
                ),
                params,
            ).mappings().all()
            totals = connection.execute(
                text(
                    f"""
                    select count(*) as calls,
                           coalesce(sum(input_tokens), 0) as input_tokens,
                           coalesce(sum(output_tokens), 0) as output_tokens,
                           coalesce(sum(input_tokens) + sum(output_tokens), 0) as total_tokens,
                           round(coalesce(sum(elapsed_seconds), 0)::numeric, 1) as elapsed_seconds,
                           coalesce(sum(retry_count), 0) as retries,
                           count(*) filter (where cache_hit) as cache_hits,
                           count(*) filter (where validation_result like 'error:%') as errors
                    from ar_llm_calls where {where}
                    """
                ),
                params,
            ).mappings().first()
        # ---- 本地模型 vs 网络 API 拆分 + 每秒速率 ----
        with self.engine.connect() as connection:
            backend_rows = connection.execute(
                text(
                    f"""
                    select case
                             when coalesce(model_id, '') = '' then 'unknown'
                             when model_id like 'deepseek/%' or model_id like 'claude%'
                               or model_id like 'gpt-%' or model_id like 'minimax%'
                               or model_id like 'glm-%' then 'api'
                             else 'local'
                           end as backend,
                           count(*) as calls,
                           coalesce(sum(input_tokens), 0) as input_tokens,
                           coalesce(sum(output_tokens), 0) as output_tokens,
                           coalesce(sum(input_tokens) + sum(output_tokens), 0) as total_tokens,
                           round(coalesce(sum(elapsed_seconds), 0)::numeric, 1) as elapsed_seconds,
                           coalesce(sum(retry_count), 0) as retries,
                           count(*) filter (where cache_hit) as cache_hits,
                           count(*) filter (where validation_result like 'error:%') as errors
                    from ar_llm_calls where {where}
                    group by 1
                    """
                ),
                params,
            ).mappings().all()

        def _with_rate(row: dict[str, Any]) -> dict[str, Any]:
            out = dict(row)
            total_tokens = int(out.get("total_tokens") or 0)
            elapsed = float(out.get("elapsed_seconds") or 0.0)
            out["tokens_per_second"] = round(total_tokens / elapsed, 2) if elapsed > 0 else 0.0
            out["input_tokens_per_second"] = round(
                int(out.get("input_tokens") or 0) / elapsed, 2) if elapsed > 0 else 0.0
            out["output_tokens_per_second"] = round(
                int(out.get("output_tokens") or 0) / elapsed, 2) if elapsed > 0 else 0.0
            return out

        totals_dict = _with_rate(dict(totals)) if totals else {}
        rows_list = []
        for r in rows:
            rr = dict(r)
            elapsed = float(rr.get("elapsed_seconds") or 0.0)
            rr["tokens_per_second"] = round(
                int(rr.get("total_tokens") or 0) / elapsed, 2) if elapsed > 0 else 0.0
            rows_list.append(rr)
        backends: dict[str, Any] = {"local": {}, "api": {}, "unknown": {}}
        for r in backend_rows:
            rr = _with_rate(dict(r))
            backends[rr.get("backend") or "unknown"] = rr

        return {
            "group_by": group_by,
            "filters": {"book_id": book_id, "task_type": task_type, "since_hours": since_hours},
            "totals": totals_dict,
            "rows": rows_list,
            "by_backend": backends,
            "backend_labels": {"local": "本地模型", "api": "网络 API", "unknown": "未知"},
        }

    # -------------------------------------------------------------- cache
    def get_cache(self, cache_key: str) -> dict[str, Any] | None:
        self.ensure_schema()
        with self.engine.begin() as connection:
            row = connection.execute(
                text("update ar_cache set last_hit_at = now() where cache_key = :k "
                     "returning result"),
                {"k": cache_key},
            ).mappings().first()
        return dict(row["result"]) if row and row.get("result") is not None else None

    def put_cache(self, *, cache_key: str, book_id: int | None, task_type: str,
                  source_hash: str, input_hash: str, input_range: str,
                  prompt_version: str, config_hash: str, schema_version: str,
                  model_id: str, result: Any) -> None:
        self.ensure_schema()
        with self.engine.begin() as connection:
            connection.execute(
                text(
                    """
                    insert into ar_cache (cache_key, book_id, task_type, source_hash, input_hash,
                        input_range, prompt_version, config_hash, schema_version, model_id, result)
                    values (:k, :b, :tt, :sh, :ih, :ir, :pv, :ch, :sv, :m, cast(:r as jsonb))
                    on conflict (cache_key) do update set result = excluded.result,
                        model_id = excluded.model_id, last_hit_at = now()
                    """
                ),
                {"k": cache_key, "b": book_id, "tt": task_type, "sh": source_hash,
                 "ih": input_hash, "ir": input_range, "pv": prompt_version,
                 "ch": config_hash, "sv": schema_version, "m": model_id, "r": _j(result)},
            )

    # ------------------------------------------------------------ prompts
    def get_prompt_override(self, task_id: str) -> dict[str, Any] | None:
        self.ensure_schema()
        with self.engine.connect() as connection:
            row = connection.execute(
                text("select * from ar_prompt_overrides where task_id = :t and active = true "
                     "order by version desc limit 1"),
                {"t": task_id},
            ).mappings().first()
        return dict(row) if row else None

    def save_prompt_override(self, task_id: str, body: dict[str, Any]) -> dict[str, Any]:
        self.ensure_schema()
        with self.engine.begin() as connection:
            version = int(connection.execute(
                text("select coalesce(max(version), 0) + 1 from ar_prompt_overrides where task_id = :t"),
                {"t": task_id},
            ).scalar() or 1)
            connection.execute(
                text("insert into ar_prompt_overrides (task_id, version, body, active) "
                     "values (:t, :v, cast(:b as jsonb), true)"),
                {"t": task_id, "v": version, "b": _j(body)},
            )
        return {"task_id": task_id, "version": version, "body": body}

    def deactivate_prompt_overrides(self, task_id: str) -> None:
        self.ensure_schema()
        with self.engine.begin() as connection:
            connection.execute(
                text("update ar_prompt_overrides set active = false where task_id = :t"),
                {"t": task_id},
            )

    # ------------------------------------------------------------ exports
    def save_export(self, *, export_id: str, book_id: int, mode: str, path: str,
                    manifest: dict[str, Any]) -> None:
        self.ensure_schema()
        with self.engine.begin() as connection:
            connection.execute(
                text("insert into ar_exports (export_id, book_id, mode, path, manifest) "
                     "values (:e, :b, :m, :p, cast(:mf as jsonb))"),
                {"e": export_id, "b": book_id, "m": mode, "p": path, "mf": _j(manifest)},
            )

    def latest_export(self, book_id: int, mode: str | None = None) -> dict[str, Any] | None:
        self.ensure_schema()
        with self.engine.connect() as connection:
            if mode:
                row = connection.execute(
                    text("select * from ar_exports where book_id = :b and mode = :m "
                         "order by created_at desc limit 1"),
                    {"b": book_id, "m": mode},
                ).mappings().first()
            else:
                row = connection.execute(
                    text("select * from ar_exports where book_id = :b order by created_at desc limit 1"),
                    {"b": book_id},
                ).mappings().first()
        return dict(row) if row else None

    def list_exports(self, book_id: int, limit: int = 50) -> list[dict[str, Any]]:
        self.ensure_schema()
        with self.engine.connect() as connection:
            rows = connection.execute(
                text("select * from ar_exports where book_id = :b order by created_at desc limit :l"),
                {"b": book_id, "l": limit},
            ).mappings().all()
        return [dict(r) for r in rows]

    # ------------------------------------------------------- legacy import
    def save_legacy_import(self, *, import_id: str, book_id: int, snapshot_id: int | None,
                           run_id: int, status: str, dry_run: bool,
                           metrics: dict[str, Any], report: dict[str, Any]) -> None:
        self.ensure_schema()
        with self.engine.begin() as connection:
            connection.execute(
                text(
                    "insert into ar_legacy_imports (import_id, book_id, snapshot_id, run_id, "
                    "status, dry_run, metrics, report) values (:i, :b, :s, :r, :st, :d, "
                    "cast(:m as jsonb), cast(:rp as jsonb))"
                ),
                {"i": import_id, "b": book_id, "s": snapshot_id, "r": int(run_id),
                 "st": status, "d": bool(dry_run), "m": _j(metrics), "rp": _j(report)},
            )

    def list_legacy_imports(self, book_id: int, limit: int = 20) -> list[dict[str, Any]]:
        self.ensure_schema()
        with self.engine.connect() as connection:
            rows = connection.execute(
                text("select * from ar_legacy_imports where book_id = :b "
                     "order by created_at desc limit :l"),
                {"b": book_id, "l": int(limit)},
            ).mappings().all()
        out: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            for key in ("metrics", "report"):
                value = item.get(key)
                if isinstance(value, str):
                    try:
                        item[key] = json.loads(value)
                    except Exception:  # noqa: BLE001
                        item[key] = {}
            out.append(item)
        return out
