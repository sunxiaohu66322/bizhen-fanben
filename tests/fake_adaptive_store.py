"""内存版 AdaptiveStore（供单元测试与本地无依赖验证使用）。

接口与 app.services.adaptive.store.AdaptiveStore 对齐；不依赖 PostgreSQL。
"""

from __future__ import annotations

import copy
import hashlib
import json
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterable, Sequence

_NS = uuid.UUID("6f1d2c1e-9a54-5b0e-8a51-2f6f2f6e0a11")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class _FakeResult:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def mappings(self) -> "_FakeResult":
        return self

    def first(self) -> dict[str, Any] | None:
        return dict(self._rows[0]) if self._rows else None

    def all(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self._rows]

    def scalars(self) -> "_FakeScalars":
        return _FakeScalars(self._rows)


class _FakeScalars:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return [r.get("id") for r in self._rows]


class _FakeConnection:
    def __init__(self, store: "FakeStore") -> None:
        self._store = store

    def execute(self, statement: Any, params: dict[str, Any] | None = None) -> _FakeResult:
        sql = str(statement).lower()
        params = params or {}
        if "from books" in sql:
            book = self._store.books.get(int(params.get("b") or 0))
            return _FakeResult([book] if book else [])
        if "from longform_runs" in sql:
            book_id = params.get("b")
            rows = [r for r in self._store.longform_runs
                    if book_id is None or int(r.get("book_id") or 0) == int(book_id)]
            rows.sort(key=lambda r: int(r.get("id") or 0), reverse=True)
            limit = params.get("l")
            if limit is not None:
                rows = rows[: int(limit)]
            return _FakeResult(rows)
        return _FakeResult([])


class _FakeEngine:
    def __init__(self, store: "FakeStore") -> None:
        self._store = store

    @contextmanager
    def connect(self):
        yield _FakeConnection(self._store)

    @contextmanager
    def begin(self):
        yield _FakeConnection(self._store)


def _norm_ws(value: str) -> str:
    return "".join(str(value or "").split())


class FakeStore:
    def __init__(self) -> None:
        self.snapshots: dict[int, dict[str, Any]] = {}
        self._snap_key: dict[tuple[int, str], int] = {}
        self.chapters: dict[int, dict[str, dict[str, Any]]] = {}
        self.paragraphs: dict[int, dict[str, list[dict[str, Any]]]] = {}
        self._read_states: dict[tuple[int, str], dict[str, Any]] = {}
        self.tasks: dict[str, dict[str, Any]] = {}
        self.assets: list[dict[str, Any]] = []
        self.dependencies: list[dict[str, Any]] = []
        self.events: list[dict[str, Any]] = []
        self.content_index: list[dict[str, Any]] = []
        self.reviews: dict[str, dict[str, Any]] = {}
        self.patches: dict[str, dict[str, Any]] = {}
        self.history: list[dict[str, Any]] = []
        self.llm_calls: list[dict[str, Any]] = []
        self.cache: dict[str, dict[str, Any]] = {}
        self.prompt_overrides: dict[str, list[dict[str, Any]]] = {}
        self.exports: list[dict[str, Any]] = []
        self.config_store: dict[str, dict[str, Any]] = {}
        self.books: dict[int, dict[str, Any]] = {}
        self.legacy_imports: list[dict[str, Any]] = []
        self.longform_runs: list[dict[str, Any]] = []
        self._snapshot_seq = 0

    def ensure_schema(self) -> None:
        return None

    # ------------------------------------------------------------- books
    def add_book(self, book_id: int, title: str = "测试书", author: str = "测试作者",
                 source_path: str = "", converted_path: str = "", source_format: str = "txt") -> dict[str, Any]:
        row = {
            "id": int(book_id), "title": title, "author": author,
            "source_path": source_path, "converted_path": converted_path,
            "source_format": source_format, "source_sha256": "",
            "status": "ready", "current_version": 1,
        }
        self.books[int(book_id)] = row
        return dict(row)

    @property
    def engine(self) -> _FakeEngine:
        return _FakeEngine(self)

    # ---------------------------------------------------------- config
    def resolve_config(self, book_id: int | None, overrides: dict[str, Any] | None = None) -> dict[str, Any]:
        from app.services.adaptive import modes

        cfg = modes.resolve_config(
            db_config=self.config_store.get(f"book:{book_id}") if book_id is not None else None,
            global_config=self.config_store.get("global"),
            overrides=overrides,
        )
        return cfg

    def save_config(self, book_id: int | None, patch: dict[str, Any], *, global_scope: bool = False) -> dict[str, Any]:
        from app.services.adaptive import modes

        scope = "global" if (global_scope or book_id is None) else f"book:{book_id}"
        current = self.config_store.get(scope) or {}
        merged = modes.deep_merge(current, patch)
        self.config_store[scope] = merged
        return self.resolve_config(None if scope == "global" else book_id)

    def get_config_value(self, scope: str, key: str) -> Any:
        return (self.config_store.get(scope) or {}).get(key)

    def set_config_value(self, scope: str, key: str, value: Any) -> None:
        self.config_store.setdefault(scope, {})[key] = value

    # ------------------------------------------------------- snapshots
    def get_or_create_snapshot(self, *, book_id: int, source_hash: str, source_path: str,
                               total_chapters: int, total_chars: int, total_lines: int,
                               publication_status: str = "unknown",
                               meta: dict[str, Any] | None = None) -> dict[str, Any]:
        key = (book_id, source_hash)
        if key in self._snap_key:
            snap = self.snapshots[self._snap_key[key]]
            snap.update({"source_path": source_path, "total_chapters": total_chapters,
                         "total_chars": total_chars, "total_lines": total_lines,
                         "publication_status": publication_status,
                         "meta": {**(snap.get("meta") or {}), **(meta or {})}})
            return copy.deepcopy(snap)
        self._snapshot_seq += 1
        sid = self._snapshot_seq
        snap = {
            "id": sid, "book_id": book_id, "source_hash": source_hash, "source_path": source_path,
            "total_chapters": total_chapters, "total_chars": total_chars, "total_lines": total_lines,
            "publication_status": publication_status, "meta": meta or {}, "imported_at": _now(),
        }
        self.snapshots[sid] = snap
        self._snap_key[key] = sid
        self.chapters[sid] = {}
        self.paragraphs[sid] = {}
        return copy.deepcopy(snap)

    def get_snapshot(self, snapshot_id: int) -> dict[str, Any] | None:
        snap = self.snapshots.get(int(snapshot_id))
        return copy.deepcopy(snap) if snap else None

    def latest_snapshot(self, book_id: int) -> dict[str, Any] | None:
        snaps = [s for s in self.snapshots.values() if int(s["book_id"]) == int(book_id)]
        if not snaps:
            return None
        return copy.deepcopy(max(snaps, key=lambda s: int(s["id"])))

    def snapshot_by_hash(self, book_id: int, source_hash: str) -> dict[str, Any] | None:
        sid = self._snap_key.get((int(book_id), source_hash))
        return copy.deepcopy(self.snapshots[sid]) if sid else None

    def replace_chapters(self, snapshot_id: int, book_id: int, chapters: Sequence[dict[str, Any]]) -> int:
        self.chapters[snapshot_id] = {}
        self.paragraphs[snapshot_id] = {}
        for ch in chapters:
            record = dict(ch)
            paragraphs = record.pop("paragraphs", []) or []
            self.chapters[snapshot_id][str(record["chapter_id"])] = record
            plist = []
            for para in paragraphs:
                item = dict(para)
                item["paragraph_id"] = f"{record['chapter_id']}_p{int(item['paragraph_index']):03d}"
                item["chapter_id"] = str(record["chapter_id"])
                text_value = str(record.get("text") or "")
                item["text"] = text_value[int(item.get("local_start") or 0):int(item.get("local_end") or 0)]
                plist.append(item)
            self.paragraphs[snapshot_id][str(record["chapter_id"])] = plist
        return len(chapters)

    def list_chapters(self, snapshot_id: int) -> list[dict[str, Any]]:
        items = list(self.chapters.get(snapshot_id, {}).values())
        items.sort(key=lambda c: (int(c["chapter_number"]), str(c["chapter_id"])))
        return copy.deepcopy(items)

    def get_chapter(self, snapshot_id: int, *, chapter_id: str | None = None,
                    chapter_number: int | None = None) -> dict[str, Any] | None:
        if chapter_id:
            ch = self.chapters.get(snapshot_id, {}).get(str(chapter_id))
            return copy.deepcopy(ch) if ch else None
        for ch in self.chapters.get(snapshot_id, {}).values():
            if int(ch["chapter_number"]) == int(chapter_number or 0):
                return copy.deepcopy(ch)
        return None

    def list_paragraphs(self, snapshot_id: int, chapter_id: str | None = None) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for cid, items in self.paragraphs.get(snapshot_id, {}).items():
            if chapter_id and cid != str(chapter_id):
                continue
            out.extend(copy.deepcopy(items))
        out.sort(key=lambda p: (str(p["chapter_id"]), int(p.get("paragraph_index") or 0)))
        return out

    def mark_read_state(self, snapshot_id: int, book_id: int, chapter_id: str,
                        *, skim_chars: int = 0, **flags: Any) -> None:
        key = (int(snapshot_id), str(chapter_id))
        state = self._read_states.setdefault(key, {
            "snapshot_id": int(snapshot_id), "chapter_id": str(chapter_id), "book_id": int(book_id),
            "scanned": False, "skimmed": False, "sampled": False, "deep_read": False,
            "outline_generated": False, "metadata_indexed": False, "reviewed": False,
            "corrected": False, "skim_chars": 0,
        })
        for flag in ("scanned", "skimmed", "sampled", "deep_read", "outline_generated",
                     "metadata_indexed", "reviewed", "corrected"):
            state[flag] = bool(state.get(flag) or flags.get(flag, False))
        state["skim_chars"] = max(int(state.get("skim_chars") or 0), int(skim_chars or 0))

    def read_states(self, snapshot_id: int) -> dict[str, dict[str, Any]]:
        return {cid: copy.deepcopy(st) for (sid, cid), st in self._read_states.items() if sid == int(snapshot_id)}

    def mark_all_scanned(self, snapshot_id: int, book_id: int) -> int:
        count = 0
        for cid in self.chapters.get(snapshot_id, {}):
            self.mark_read_state(snapshot_id, book_id, cid, scanned=True)
            count += 1
        return count

    # ----------------------------------------------------------- tasks
    def create_task(self, *, book_id: int, snapshot_id: int | None, task_type: str,
                    reading_mode: str = "adaptive_fast", target_range: dict[str, Any] | None = None,
                    priority: int = 0, meta: dict[str, Any] | None = None,
                    status: str = "pending") -> dict[str, Any]:
        tid = str(uuid.uuid4())
        now = _now()
        task = {
            "task_id": tid, "book_id": int(book_id), "snapshot_id": snapshot_id,
            "task_type": task_type, "reading_mode": reading_mode,
            "target_range": target_range or {}, "status": status, "progress": {},
            "resume_cursor": {}, "priority": int(priority), "result": None, "error": "",
            "elapsed_ms": 0, "meta": meta or {}, "created_at": now, "updated_at": now,
            "finished_at": None,
        }
        self.tasks[tid] = task
        return copy.deepcopy(task)

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        task = self.tasks.get(str(task_id))
        return copy.deepcopy(task) if task else None

    def update_task(self, task_id: str, **fields: Any) -> dict[str, Any] | None:
        task = self.tasks.get(str(task_id))
        if task is None:
            return None
        finished = fields.pop("finished", False)
        task.update(fields)
        task["updated_at"] = _now()
        if finished:
            task["finished_at"] = _now()
        return copy.deepcopy(task)

    def list_tasks(self, book_id: int, *, task_type: str | None = None,
                   status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        items = [t for t in self.tasks.values() if int(t["book_id"]) == int(book_id)]
        if task_type:
            items = [t for t in items if t["task_type"] == task_type]
        if status:
            items = [t for t in items if t["status"] == status]
        items.sort(key=lambda t: (str(t.get("created_at") or ""), str(t["task_id"])), reverse=True)
        return copy.deepcopy(items[:limit])

    def active_pipeline(self, book_id: int) -> dict[str, Any] | None:
        items = [t for t in self.tasks.values()
                 if int(t["book_id"]) == int(book_id) and t["task_type"] == "PIPELINE"
                 and t["status"] in ("pending", "running", "paused")]
        return copy.deepcopy(items[-1]) if items else None

    def recover_running_tasks(self) -> int:
        count = 0
        for task in self.tasks.values():
            if task["status"] == "running":
                task["status"] = "pending"
                count += 1
        return count

    # -------------------------------------------------------- evidence
    def verify_excerpt(self, snapshot_id: int, excerpt: str, *,
                       chapter_id: str | None = None) -> dict[str, Any] | None:
        key = _norm_ws(excerpt)
        if not key:
            return None
        chapters = self.chapters.get(snapshot_id, {})
        targets = [chapters[str(chapter_id)]] if chapter_id and str(chapter_id) in chapters else list(chapters.values())
        for ch in targets:
            text = str(ch.get("text") or "")
            norm_chars: list[str] = []
            idx_map: list[int] = []
            for idx, char in enumerate(text):
                if not char.isspace():
                    norm_chars.append(char)
                    idx_map.append(idx)
            norm = "".join(norm_chars)
            pos = norm.find(key)
            if pos < 0:
                continue
            start_off = idx_map[pos]
            end_off = idx_map[pos + len(key) - 1] + 1
            start_line = int(ch["start_line"]) + text[:start_off].count("\n")
            end_line = int(ch["start_line"]) + text[:max(start_off, end_off - 1)].count("\n")
            return {
                "verified": True, "chapter_id": str(ch["chapter_id"]),
                "chapter_number": int(ch["chapter_number"]),
                "start_line": start_line, "end_line": end_line,
                "start_offset": int(ch.get("start_offset") or 0) + start_off,
                "end_offset": int(ch.get("start_offset") or 0) + end_off,
                "excerpt": str(excerpt)[:300],
                "evidence_hash": hashlib.sha256(key.encode("utf-8")).hexdigest(),
            }
        return None

    def add_evidence(self, *, book_id: int, snapshot_id: int, chapter_id: str,
                     excerpt: str, **_: Any) -> str:
        eid = str(uuid.uuid4())
        return eid

    # ---------------------------------------------------------- assets
    @staticmethod
    def stable_asset_id(book_id: int, source_hash: str, asset_type: str, key: str) -> str:
        raw = f"novel-rag:{book_id}:{source_hash}:{asset_type}:{key}"
        return str(uuid.uuid5(_NS, raw))

    def get_asset(self, asset_id: str, revision: int | None = None) -> dict[str, Any] | None:
        rows = [a for a in self.assets if a["asset_id"] == str(asset_id)]
        if not rows:
            return None
        if revision is not None:
            match = [a for a in rows if int(a["revision"]) == int(revision)]
            return copy.deepcopy(match[0]) if match else None
        return copy.deepcopy(max(rows, key=lambda a: int(a["revision"])))

    def _insert_asset(self, **row: Any) -> dict[str, Any]:
        now = _now()
        record = {
            "asset_id": row["asset_id"], "revision": int(row["revision"]),
            "book_id": int(row["book_id"]), "snapshot_id": row.get("snapshot_id"),
            "asset_type": row["asset_type"], "asset_key": row["asset_key"],
            "title": row.get("title") or "", "content": copy.deepcopy(row.get("content")),
            "scope": copy.deepcopy(row.get("scope") or {}),
            "confidence": row.get("confidence") or "medium",
            "status": row.get("status") or "provisional",
            "evidence_refs": copy.deepcopy(row.get("evidence_refs") or []),
            "supersedes": row.get("supersedes") or "",
            "revision_reason": row.get("revision_reason") or "",
            "review_status": row.get("review_status") or "unverified",
            "actor": row.get("actor") or "system",
            "created_at": now, "updated_at": now,
        }
        self.assets.append(record)
        return copy.deepcopy(record)

    def upsert_asset(self, *, book_id: int, snapshot_id: int | None, asset_type: str, key: str,
                     title: str, content: Any, scope: dict[str, Any] | None = None,
                     confidence: str = "medium", status: str = "provisional",
                     evidence_refs: list[Any] | None = None, revision_reason: str = "",
                     actor: str = "system", source_hash: str = "",
                     review_status: str = "unverified") -> dict[str, Any]:
        asset_id = self.stable_asset_id(book_id, source_hash, asset_type, key)
        latest = self.get_asset(asset_id)
        scope = scope or {}
        evidence_refs = evidence_refs or []
        if latest is not None:
            same = (
                latest.get("content") == content and latest.get("status") == status
                and latest.get("title") == title and (latest.get("scope") or {}) == scope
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
        self._insert_asset(
            asset_id=asset_id, revision=revision, book_id=book_id, snapshot_id=snapshot_id,
            asset_type=asset_type, asset_key=key, title=title[:200], content=content,
            scope=scope, confidence=confidence, status=status, evidence_refs=evidence_refs,
            supersedes=supersedes, revision_reason=revision_reason, actor=actor,
            review_status=review_status,
        )
        asset = self.get_asset(asset_id)
        return {"asset": asset, "created": latest is None, "changed": True,
                "asset_id": asset_id, "revision": revision}

    def list_assets(self, book_id: int, *, asset_type: str | None = None,
                    status: str | None = None, include_inactive: bool = False,
                    limit: int = 1000) -> list[dict[str, Any]]:
        latest_by_id: dict[str, dict[str, Any]] = {}
        for row in self.assets:
            if int(row["book_id"]) != int(book_id):
                continue
            aid = row["asset_id"]
            if aid not in latest_by_id or int(row["revision"]) > int(latest_by_id[aid]["revision"]):
                latest_by_id[aid] = row
        out = []
        for row in latest_by_id.values():
            if asset_type and row["asset_type"] != asset_type:
                continue
            if status:
                if row["status"] != status:
                    continue
            elif not include_inactive and row["status"] == "invalidated":
                continue
            out.append(copy.deepcopy(row))
        out.sort(key=lambda r: (str(r.get("asset_type")), str(r.get("asset_key"))))
        return out[:limit]

    def list_asset_revisions(self, asset_id: str) -> list[dict[str, Any]]:
        rows = [copy.deepcopy(a) for a in self.assets if a["asset_id"] == str(asset_id)]
        rows.sort(key=lambda a: int(a["revision"]))
        return rows

    def set_asset_status(self, asset_id: str, status: str, *, reason: str = "",
                         actor: str = "system") -> dict[str, Any] | None:
        latest = self.get_asset(asset_id)
        if latest is None:
            return None
        if latest.get("status") == status:
            return latest
        for row in reversed(self.assets):
            if row["asset_id"] == str(asset_id) and int(row["revision"]) == int(latest["revision"]):
                row["status"] = status
                row["revision_reason"] = reason[:300]
                row["actor"] = actor
                row["updated_at"] = _now()
                break
        return self.get_asset(asset_id)

    def append_asset_revision(self, *, asset_id: str, book_id: int, snapshot_id: int | None,
                              asset_type: str, asset_key: str, title: str, content: Any,
                              scope: dict[str, Any], confidence: str, status: str,
                              evidence_refs: list[Any], revision_reason: str,
                              actor: str, review_status: str = "unverified",
                              expected_revision: int | None = None) -> dict[str, Any]:
        latest = self.get_asset(asset_id)
        current_rev = int(latest["revision"]) if latest else 0
        if expected_revision is not None and current_rev != int(expected_revision):
            raise RuntimeError(
                f"revision conflict: expected r{expected_revision}, current r{current_rev}"
            )
        new_rev = current_rev + 1
        self._insert_asset(
            asset_id=asset_id, revision=new_rev, book_id=book_id, snapshot_id=snapshot_id,
            asset_type=asset_type, asset_key=asset_key, title=title[:200], content=content,
            scope=scope, confidence=confidence, status=status, evidence_refs=evidence_refs,
            supersedes=f"{asset_id}@r{current_rev}" if current_rev else "",
            revision_reason=revision_reason, actor=actor, review_status=review_status,
        )
        return self.get_asset(asset_id) or {}

    # ---------------------------------------------------- dependencies
    def add_dependency(self, *, book_id: int, source_asset_id: str, target_asset_id: str,
                       dependency_type: str = "derived_from", source_revision: int = 0,
                       target_revision: int = 0) -> None:
        if not source_asset_id or not target_asset_id or source_asset_id == target_asset_id:
            return
        dep_id = str(uuid.uuid5(_NS, f"dep:{source_asset_id}:{target_asset_id}:{dependency_type}"))
        for dep in self.dependencies:
            if (dep["source_asset_id"] == source_asset_id and dep["target_asset_id"] == target_asset_id
                    and dep["dependency_type"] == dependency_type):
                dep["source_revision"] = int(source_revision or 0)
                dep["target_revision"] = int(target_revision or 0)
                dep["updated_at"] = _now()
                return
        self.dependencies.append({
            "dependency_id": dep_id, "book_id": int(book_id),
            "source_asset_id": source_asset_id, "target_asset_id": target_asset_id,
            "dependency_type": dependency_type, "source_revision": int(source_revision or 0),
            "target_revision": int(target_revision or 0), "status": "fresh",
            "updated_at": _now(),
        })

    def list_dependencies(self, book_id: int) -> list[dict[str, Any]]:
        return copy.deepcopy([d for d in self.dependencies if int(d["book_id"]) == int(book_id)])

    def dependents_of(self, book_id: int, asset_id: str) -> list[dict[str, Any]]:
        deps = self.list_dependencies(book_id)
        edges: dict[str, list[dict[str, Any]]] = {}
        for dep in deps:
            edges.setdefault(dep["source_asset_id"], []).append(dep)
        seen = {str(asset_id)}
        out: list[dict[str, Any]] = []
        queue = [str(asset_id)]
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
        for dep in self.dependencies:
            if dep["dependency_id"] == dependency_id:
                dep["status"] = status
                dep["updated_at"] = _now()

    # ---------------------------------------------------------- events
    def replace_events_range(self, *, book_id: int, snapshot_id: int, chapter_start: int,
                             chapter_end: int, events: Iterable[dict[str, Any]],
                             asset_id: str = "") -> int:
        self.events = [
            e for e in self.events
            if not (int(e["book_id"]) == int(book_id) and int(e.get("snapshot_id") or 0) == int(snapshot_id)
                    and int(chapter_start) <= int(e.get("chapter_number") or 0) <= int(chapter_end))
        ]
        count = 0
        for ev in events:
            row = {
                "event_id": ev["event_id"], "book_id": int(book_id), "snapshot_id": int(snapshot_id),
                "chapter_id": ev["chapter_id"], "chapter_number": int(ev.get("chapter_number") or 0),
                "summary": ev.get("summary") or "", "characters": ev.get("characters") or [],
                "cause": ev.get("cause") or "", "result": ev.get("result") or "",
                "state_changes": ev.get("state_changes") or [], "unresolved": ev.get("unresolved") or [],
                "evidence_refs": ev.get("evidence_refs") or [], "confidence": ev.get("confidence") or "medium",
                "asset_id": asset_id or ev.get("asset_id") or "", "needs_review": bool(ev.get("needs_review")),
            }
            self.events.append(row)
            count += 1
        return count

    def replace_events_for_chapters(self, *, book_id: int, snapshot_id: int,
                                    chapter_numbers: Iterable[int],
                                    events: Iterable[dict[str, Any]]) -> int:
        nums = {int(x) for x in chapter_numbers}
        self.events = [
            e for e in self.events
            if not (int(e["book_id"]) == int(book_id) and int(e.get("snapshot_id") or 0) == int(snapshot_id)
                    and int(e.get("chapter_number") or 0) in nums)
        ]
        count = 0
        for ev in events:
            row = {
                "event_id": ev["event_id"], "book_id": int(book_id), "snapshot_id": int(snapshot_id),
                "chapter_id": ev["chapter_id"], "chapter_number": int(ev.get("chapter_number") or 0),
                "summary": ev.get("summary") or "", "characters": ev.get("characters") or [],
                "cause": ev.get("cause") or "", "result": ev.get("result") or "",
                "state_changes": ev.get("state_changes") or [], "unresolved": ev.get("unresolved") or [],
                "evidence_refs": ev.get("evidence_refs") or [], "confidence": ev.get("confidence") or "medium",
                "asset_id": "", "needs_review": bool(ev.get("needs_review")),
            }
            self.events.append(row)
            count += 1
        return count

    def list_events(self, book_id: int, *, chapter_start: int | None = None,
                    chapter_end: int | None = None, limit: int = 2000) -> list[dict[str, Any]]:
        out = [copy.deepcopy(e) for e in self.events if int(e["book_id"]) == int(book_id)]
        if chapter_start is not None:
            out = [e for e in out if int(e["chapter_number"]) >= int(chapter_start)]
        if chapter_end is not None:
            out = [e for e in out if int(e["chapter_number"]) <= int(chapter_end)]
        out.sort(key=lambda e: (int(e["chapter_number"]), str(e["event_id"])))
        return out[:limit]

    def events_in_chapters(self, book_id: int, chapter_ids: Sequence[str]) -> list[dict[str, Any]]:
        ids = {str(c) for c in chapter_ids}
        return [copy.deepcopy(e) for e in self.events
                if int(e["book_id"]) == int(book_id) and str(e["chapter_id"]) in ids]

    # --------------------------------------------------- content index
    def replace_content_index_chapter(self, *, book_id: int, snapshot_id: int, chapter_id: str,
                                      chapter_number: int, source_hash: str,
                                      rows: Sequence[dict[str, Any]]) -> int:
        self.content_index = [
            r for r in self.content_index
            if not (int(r["book_id"]) == int(book_id) and int(r.get("snapshot_id") or 0) == int(snapshot_id)
                    and r["chapter_id"] == str(chapter_id))
        ]
        for row in rows:
            item = copy.deepcopy(row)
            item.update({"book_id": int(book_id), "snapshot_id": int(snapshot_id),
                         "chapter_id": str(chapter_id), "chapter_number": int(chapter_number),
                         "source_hash": source_hash, "created_at": _now()})
            self.content_index.append(item)
        return len(rows)

    def list_content_index(self, book_id: int, *, chapter_number: int | None = None,
                           content_label: str | None = None, limit: int = 1000) -> list[dict[str, Any]]:
        out = [copy.deepcopy(r) for r in self.content_index if int(r["book_id"]) == int(book_id)]
        if chapter_number is not None:
            out = [r for r in out if int(r["chapter_number"]) == int(chapter_number)]
        if content_label:
            out = [r for r in out if r["content_label"] == content_label]
        out.sort(key=lambda r: (int(r["chapter_number"]), int(r.get("start_offset") or 0)))
        return out[:limit]

    def content_index_chapters(self, book_id: int) -> set[int]:
        return {int(r["chapter_number"]) for r in self.content_index if int(r["book_id"]) == int(book_id)}

    def content_index_chapter_ids(self, book_id: int) -> set[str]:
        return {str(r["chapter_id"]) for r in self.content_index if int(r["book_id"]) == int(book_id)}

    # -------------------------------------------------- reviews/patches
    def create_review(self, *, book_id: int, snapshot_id: int | None, instruction: str,
                      locator: dict[str, Any], target_assets: list[str], user_claim: str,
                      feedback_type: str, review_scope: str, auto_expand: bool,
                      propagate_changes: bool, apply_mode: str, priority: str,
                      status: str = "pending") -> dict[str, Any]:
        rid = str(uuid.uuid4())
        now = _now()
        review = {
            "review_id": rid, "book_id": int(book_id), "snapshot_id": snapshot_id,
            "instruction": instruction, "locator": locator or {}, "target_assets": target_assets or [],
            "user_claim": user_claim, "feedback_type": feedback_type, "review_scope": review_scope,
            "auto_expand": bool(auto_expand), "propagate_changes": bool(propagate_changes),
            "apply_mode": apply_mode, "priority": priority, "status": status, "result": {},
            "error": "", "created_at": now, "updated_at": now, "finished_at": None,
        }
        self.reviews[rid] = review
        return copy.deepcopy(review)

    def get_review(self, review_id: str) -> dict[str, Any] | None:
        review = self.reviews.get(str(review_id))
        return copy.deepcopy(review) if review else None

    def update_review(self, review_id: str, **fields: Any) -> dict[str, Any] | None:
        review = self.reviews.get(str(review_id))
        if review is None:
            return None
        finished = fields.pop("finished", False)
        review.update(fields)
        review["updated_at"] = _now()
        if finished:
            review["finished_at"] = _now()
        return copy.deepcopy(review)

    def list_reviews(self, book_id: int, *, status: str | None = None,
                     limit: int = 100) -> list[dict[str, Any]]:
        items = [r for r in self.reviews.values() if int(r["book_id"]) == int(book_id)]
        if status:
            items = [r for r in items if r["status"] == status]
        items.sort(key=lambda r: str(r.get("created_at") or ""), reverse=True)
        return copy.deepcopy(items[:limit])

    def create_patch(self, *, review_id: str, book_id: int, snapshot_id: int | None,
                     asset_id: str, asset_type: str, revision_from: int, before: Any,
                     after: Any, diff: dict[str, Any], reason: str,
                     evidence_refs: list[Any], status: str = "preview") -> dict[str, Any]:
        pid = str(uuid.uuid4())
        patch = {
            "patch_id": pid, "review_id": str(review_id), "book_id": int(book_id),
            "snapshot_id": snapshot_id, "asset_id": str(asset_id), "asset_type": asset_type,
            "revision_from": int(revision_from), "revision_to": None,
            "before": copy.deepcopy(before), "after": copy.deepcopy(after),
            "diff": copy.deepcopy(diff), "reason": reason, "status": status,
            "evidence_refs": copy.deepcopy(evidence_refs or []), "created_at": _now(),
            "applied_at": None, "rolled_back_at": None,
        }
        self.patches[pid] = patch
        return copy.deepcopy(patch)

    def get_patch(self, patch_id: str) -> dict[str, Any] | None:
        patch = self.patches.get(str(patch_id))
        return copy.deepcopy(patch) if patch else None

    def list_patches(self, review_id: str | None = None, *, book_id: int | None = None,
                     status: str | None = None) -> list[dict[str, Any]]:
        items = list(self.patches.values())
        if review_id:
            items = [p for p in items if p["review_id"] == str(review_id)]
        if book_id is not None:
            items = [p for p in items if int(p["book_id"]) == int(book_id)]
        if status:
            items = [p for p in items if p["status"] == status]
        items.sort(key=lambda p: str(p.get("created_at") or ""))
        return copy.deepcopy(items)

    def update_patch(self, patch_id: str, **fields: Any) -> dict[str, Any] | None:
        patch = self.patches.get(str(patch_id))
        if patch is None:
            return None
        if fields.pop("applied", False):
            patch["applied_at"] = _now()
        if fields.pop("rolled_back", False):
            patch["rolled_back_at"] = _now()
        patch.update(fields)
        return copy.deepcopy(patch)

    # --------------------------------------------------------- history
    def add_history(self, *, book_id: int, review_id: str = "", action: str,
                    detail: dict[str, Any] | None = None) -> None:
        self.history.append({
            "id": len(self.history) + 1, "review_id": review_id or "", "book_id": int(book_id),
            "action": action, "detail": copy.deepcopy(detail or {}), "created_at": _now(),
        })

    def list_history(self, book_id: int, *, review_id: str | None = None,
                     limit: int = 200) -> list[dict[str, Any]]:
        items = [h for h in self.history if int(h["book_id"]) == int(book_id)]
        if review_id:
            items = [h for h in items if h["review_id"] == str(review_id)]
        items = list(reversed(items))
        return copy.deepcopy(items[:limit])

    # ------------------------------------------------------- llm calls
    def record_llm_call(self, *, task_type: str, model_id: str = "", prompt_version: str = "",
                        input_tokens: int = 0, output_tokens: int = 0, elapsed_seconds: float = 0.0,
                        retry_count: int = 0, cache_hit: bool = False, validation_result: str = "",
                        affected_asset_count: int = 0, task_id: str = "",
                        book_id: int | None = None) -> None:
        self.llm_calls.append({
            "id": len(self.llm_calls) + 1, "task_id": task_id, "book_id": book_id,
            "task_type": task_type, "model_id": model_id, "prompt_version": prompt_version,
            "input_tokens": input_tokens, "output_tokens": output_tokens,
            "elapsed_seconds": elapsed_seconds, "retry_count": retry_count,
            "cache_hit": cache_hit, "validation_result": validation_result,
            "affected_asset_count": affected_asset_count, "created_at": _now(),
        })

    def list_llm_calls(self, *, task_type: str | None = None, task_id: str | None = None,
                       book_id: int | None = None, limit: int = 50) -> list[dict[str, Any]]:
        items = list(reversed(self.llm_calls))
        if task_type:
            items = [i for i in items if i["task_type"] == task_type]
        if task_id:
            items = [i for i in items if i["task_id"] == task_id]
        if book_id is not None:
            items = [i for i in items if i.get("book_id") == book_id]
        return copy.deepcopy(items[:limit])

    # ----------------------------------------------------------- cache
    def get_cache(self, cache_key: str) -> dict[str, Any] | None:
        item = self.cache.get(str(cache_key))
        return copy.deepcopy(item["result"]) if item else None

    def put_cache(self, *, cache_key: str, book_id: int | None, task_type: str,
                  source_hash: str, input_hash: str, input_range: str,
                  prompt_version: str, config_hash: str, schema_version: str,
                  model_id: str, result: Any) -> None:
        self.cache[str(cache_key)] = {
            "book_id": book_id, "task_type": task_type, "source_hash": source_hash,
            "input_hash": input_hash, "input_range": input_range,
            "prompt_version": prompt_version, "config_hash": config_hash,
            "schema_version": schema_version, "model_id": model_id,
            "result": copy.deepcopy(result),
        }

    # --------------------------------------------------------- prompts
    def get_prompt_override(self, task_id: str) -> dict[str, Any] | None:
        items = [o for o in self.prompt_overrides.get(str(task_id), []) if o.get("active")]
        if not items:
            return None
        return copy.deepcopy(max(items, key=lambda o: int(o["version"])))

    def save_prompt_override(self, task_id: str, body: dict[str, Any]) -> dict[str, Any]:
        versions = self.prompt_overrides.setdefault(str(task_id), [])
        version = max([int(v["version"]) for v in versions] or [0]) + 1
        entry = {"task_id": str(task_id), "version": version, "body": copy.deepcopy(body), "active": True}
        versions.append(entry)
        return copy.deepcopy(entry)

    def deactivate_prompt_overrides(self, task_id: str) -> None:
        for entry in self.prompt_overrides.get(str(task_id), []):
            entry["active"] = False

    # --------------------------------------------------------- exports
    def save_export(self, *, export_id: str, book_id: int, mode: str, path: str,
                    manifest: dict[str, Any]) -> None:
        self.exports.append({
            "export_id": export_id, "book_id": int(book_id), "mode": mode, "path": path,
            "manifest": copy.deepcopy(manifest), "created_at": _now(),
        })

    def latest_export(self, book_id: int, mode: str | None = None) -> dict[str, Any] | None:
        items = [e for e in self.exports if int(e["book_id"]) == int(book_id)]
        if mode:
            items = [e for e in items if e["mode"] == mode]
        if not items:
            return None
        return copy.deepcopy(max(items, key=lambda e: str(e.get("created_at") or "")))

    def list_exports(self, book_id: int, limit: int = 50) -> list[dict[str, Any]]:
        items = [e for e in self.exports if int(e["book_id"]) == int(book_id)]
        items.sort(key=lambda e: str(e.get("created_at") or ""), reverse=True)
        return copy.deepcopy(items[:limit])

    # ---------------------------------------------------- legacy imports
    def save_legacy_import(self, *, import_id: str, book_id: int, snapshot_id: int | None,
                           run_id: int, status: str, dry_run: bool,
                           metrics: dict[str, Any], report: dict[str, Any]) -> None:
        self.legacy_imports.append({
            "import_id": import_id, "book_id": int(book_id), "snapshot_id": snapshot_id,
            "run_id": int(run_id), "status": status, "dry_run": bool(dry_run),
            "metrics": copy.deepcopy(metrics), "report": copy.deepcopy(report),
            "created_at": _now(),
        })

    def list_legacy_imports(self, book_id: int, limit: int = 20) -> list[dict[str, Any]]:
        items = [r for r in self.legacy_imports if int(r["book_id"]) == int(book_id)]
        items.sort(key=lambda r: str(r.get("created_at") or ""), reverse=True)
        return copy.deepcopy(items[: int(limit)])
