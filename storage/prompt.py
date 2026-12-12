import threading
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from ._db import (
    DB_FILENAME,
    ensure_schema,
    get_database,
    json_dumps,
    json_loads,
    prompt_search_text,
)


def _row_to_prompt(row) -> dict:
    return {
        "value": row["value"],
        "name": row["name"],
        "alias": row["alias"],
        "categoryId": row["category_id"],
        "coverImageId": row["cover_image_id"],
        "createdAt": row["created_at"],
        "metadata": json_loads(row["metadata"], {}),
    }


class PromptStorage:
    """Prompt 数据存储（SQLite）。"""

    def __init__(self, storage_dir: Path):
        self.storage_dir = Path(storage_dir)
        self._lock = threading.RLock()
        self._db = get_database(self.storage_dir / DB_FILENAME)
        ensure_schema(self._db)

    # ---------- 兼容旧内部接口 ----------
    def _invalidate_cache(self):
        """SQLite 版本无内存缓存；保留方法供 clear_all_caches 调用。"""

    # ---------- 查询 ----------
    def get_all_prompts(self) -> List[dict]:
        with self._lock:
            rows = self._db.connect().execute(
                "SELECT * FROM prompts ORDER BY id"
            ).fetchall()
        return [_row_to_prompt(r) for r in rows]

    def get_prompt(self, category_id: str, value: str) -> Optional[dict]:
        with self._lock:
            row = self._db.connect().execute(
                "SELECT * FROM prompts WHERE category_id=? AND value=?",
                (category_id, value),
            ).fetchone()
        return _row_to_prompt(row) if row else None

    def get_prompts_by_category(self, category_id: str) -> List[dict]:
        with self._lock:
            rows = self._db.connect().execute(
                "SELECT * FROM prompts WHERE category_id=? ORDER BY id",
                (category_id,),
            ).fetchall()
        return [_row_to_prompt(r) for r in rows]

    def get_prompt_by_name(self, name: str) -> Optional[dict]:
        with self._lock:
            row = self._db.connect().execute(
                "SELECT * FROM prompts WHERE value=? ORDER BY id LIMIT 1", (name,)
            ).fetchone()
        return _row_to_prompt(row) if row else None

    def get_prompt_by_value(self, value: str) -> Optional[dict]:
        return self.get_prompt_by_name(value)

    def search_prompts(self, query: str, limit: int = 50):
        """跨分类搜索 value/name/alias，返回 (结果, 真实匹配总数)。"""
        query = (query or "").strip().lower()
        if not query:
            return [], 0
        escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        pattern = f"%{escaped}%"
        with self._lock:
            conn = self._db.connect()
            if len(query) >= 3:
                fts_query = '"' + query.replace('"', '""') + '"'
                try:
                    total = conn.execute(
                        "SELECT count(*) FROM prompts_fts WHERE search_text MATCH ?",
                        (fts_query,),
                    ).fetchone()[0]
                    rows = conn.execute(
                        "SELECT p.* FROM prompts_fts f JOIN prompts p ON p.id=f.rowid "
                        "WHERE f.search_text MATCH ? ORDER BY p.id LIMIT ?",
                        (fts_query, limit),
                    ).fetchall()
                    return [_row_to_prompt(r) for r in rows], total
                except Exception as e:
                    print(f"[PromptStorage] FTS 搜索失败，回退 LIKE: {e}")
            total = conn.execute(
                "SELECT count(*) FROM prompts WHERE search_text LIKE ? ESCAPE '\\'",
                (pattern,),
            ).fetchone()[0]
            rows = conn.execute(
                "SELECT * FROM prompts WHERE search_text LIKE ? ESCAPE '\\' ORDER BY id LIMIT ?",
                (pattern, limit),
            ).fetchall()
        return [_row_to_prompt(r) for r in rows], total

    # ---------- 新增 ----------
    def add_prompt(self, value: str, name: Optional[str] = None, alias: str = "",
                   category_id: str = "root") -> dict:
        if not name:
            name = value
        created_at = int(time.time() * 1000)
        metadata = {"description": "", "tags": [], "customFields": {}}
        with self._lock:
            conn = self._db.connect()
            with conn:
                exists = conn.execute(
                    "SELECT 1 FROM prompts WHERE category_id=? AND value=?",
                    (category_id, value),
                ).fetchone()
                if exists:
                    raise ValueError(f"分类 '{category_id}' 下Prompt值 '{value}' 已存在")
                conn.execute(
                    "INSERT INTO prompts(category_id,value,name,alias,cover_image_id,created_at,metadata,search_text) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    (category_id, value, name, alias, None, created_at,
                     json_dumps(metadata), prompt_search_text(value, name, alias)),
                )
        return {
            "value": value, "name": name, "alias": alias,
            "categoryId": category_id, "coverImageId": None,
            "createdAt": created_at, "metadata": metadata,
        }

    def add_prompts_batch(self, prompts_data: List[dict], category_id: str = "root"
                         ) -> Tuple[List[dict], List[str]]:
        success, failed = [], []
        created_at = int(time.time() * 1000)
        with self._lock:
            conn = self._db.connect()
            with conn:
                existing = {
                    row[0] for row in conn.execute(
                        "SELECT value FROM prompts WHERE category_id=?", (category_id,)
                    )
                }
                for prompt_data in prompts_data:
                    value = (prompt_data.get("value") or "").strip()
                    if not value:
                        failed.append("空值")
                        continue
                    if value in existing:
                        failed.append(value)
                        continue
                    name = prompt_data.get("name") or value
                    alias = prompt_data.get("alias", "")
                    conn.execute(
                        "INSERT INTO prompts(category_id,value,name,alias,cover_image_id,created_at,metadata,search_text) "
                        "VALUES(?,?,?,?,?,?,?,?)",
                        (category_id, value, name, alias, None, created_at, "{}",
                         prompt_search_text(value, name, alias)),
                    )
                    existing.add(value)
                    success.append({
                        "value": value, "name": name, "alias": alias,
                        "categoryId": category_id, "coverImageId": None,
                        "createdAt": created_at,
                    })
        return success, failed

    def add_prompts_import(self, items: List[dict]) -> Tuple[List[dict], List[str]]:
        success, failed = [], []
        created_at = int(time.time() * 1000)
        with self._lock:
            conn = self._db.connect()
            with conn:
                existing = {
                    (row["value"], row["category_id"])
                    for row in conn.execute("SELECT value, category_id FROM prompts")
                }
                for item in items:
                    value = (item.get("value") or "").strip()
                    cat_id = item.get("categoryId", "root")
                    if not value:
                        failed.append("(空值)")
                        continue
                    if (value, cat_id) in existing:
                        failed.append(value)
                        continue
                    name = item.get("name") or value
                    alias = item.get("alias", "")
                    conn.execute(
                        "INSERT INTO prompts(category_id,value,name,alias,cover_image_id,created_at,metadata,search_text) "
                        "VALUES(?,?,?,?,?,?,?,?)",
                        (cat_id, value, name, alias, None, created_at, "{}",
                         prompt_search_text(value, name, alias)),
                    )
                    existing.add((value, cat_id))
                    success.append({
                        "value": value, "name": name, "alias": alias,
                        "categoryId": cat_id, "coverImageId": None,
                        "createdAt": created_at,
                    })
        return success, failed

    # ---------- 更新 ----------
    def update_prompt(self, category_id: str, old_value: str, **kwargs) -> bool:
        with self._lock:
            conn = self._db.connect()
            with conn:
                row = conn.execute(
                    "SELECT * FROM prompts WHERE category_id=? AND value=?",
                    (category_id, old_value),
                ).fetchone()
                if not row:
                    return False

                new_value = kwargs.get("value", row["value"])
                new_cat = kwargs.get("categoryId", category_id)
                if (new_cat, new_value) != (category_id, old_value):
                    conflict = conn.execute(
                        "SELECT 1 FROM prompts WHERE category_id=? AND value=?",
                        (new_cat, new_value),
                    ).fetchone()
                    if conflict:
                        raise ValueError(f"分类 '{new_cat}' 下Prompt值 '{new_value}' 已存在")

                sets, params = [], []
                for key, column in (
                    ("value", "value"), ("name", "name"), ("alias", "alias"),
                    ("categoryId", "category_id"), ("coverImageId", "cover_image_id"),
                ):
                    if key in kwargs:
                        sets.append(f"{column}=?")
                        params.append(kwargs[key])
                if "metadata" in kwargs:
                    merged = json_loads(row["metadata"], {})
                    merged.update(kwargs["metadata"] or {})
                    sets.append("metadata=?")
                    params.append(json_dumps(merged))
                if any(k in kwargs for k in ("value", "name", "alias")):
                    sets.append("search_text=?")
                    params.append(prompt_search_text(
                        kwargs.get("value", row["value"]),
                        kwargs.get("name", row["name"]),
                        kwargs.get("alias", row["alias"]),
                    ))
                if sets:
                    params.extend([category_id, old_value])
                    conn.execute(
                        f"UPDATE prompts SET {', '.join(sets)} WHERE category_id=? AND value=?",
                        params,
                    )
        return True

    def batch_move(self, keys: list, new_category_id: str) -> List[dict]:
        if not keys:
            return []
        moved = []
        with self._lock:
            conn = self._db.connect()
            with conn:
                for category_id, value in keys:
                    row = conn.execute(
                        "SELECT * FROM prompts WHERE category_id=? AND value=?",
                        (category_id, value),
                    ).fetchone()
                    if not row:
                        continue
                    if conn.execute(
                        "SELECT 1 FROM prompts WHERE category_id=? AND value=?",
                        (new_category_id, value),
                    ).fetchone():
                        continue
                    conn.execute(
                        "UPDATE prompts SET category_id=? WHERE category_id=? AND value=?",
                        (new_category_id, category_id, value),
                    )
                    moved.append(_row_to_prompt(row) | {"categoryId": new_category_id})
        return moved

    def batch_move_to_categories(self, moves: list) -> List[dict]:
        if not moves:
            return []
        moved = []
        with self._lock:
            conn = self._db.connect()
            with conn:
                for old_category_id, value, new_category_id in moves:
                    if not old_category_id or not value or not new_category_id:
                        continue
                    row = conn.execute(
                        "SELECT * FROM prompts WHERE category_id=? AND value=?",
                        (old_category_id, value),
                    ).fetchone()
                    if not row:
                        continue
                    if conn.execute(
                        "SELECT 1 FROM prompts WHERE category_id=? AND value=?",
                        (new_category_id, value),
                    ).fetchone():
                        continue
                    conn.execute(
                        "UPDATE prompts SET category_id=? WHERE category_id=? AND value=?",
                        (new_category_id, old_category_id, value),
                    )
                    moved.append(_row_to_prompt(row) | {"categoryId": new_category_id})
        return moved

    def set_cover_batch(self, updates_by_value: Dict[str, str]) -> int:
        if not updates_by_value:
            return 0
        changed = 0
        with self._lock:
            conn = self._db.connect()
            with conn:
                for value, cover in updates_by_value.items():
                    if not value or not cover:
                        continue
                    cur = conn.execute(
                        "UPDATE prompts SET cover_image_id=? "
                        "WHERE value=? AND (cover_image_id IS NULL OR cover_image_id='')",
                        (cover, value),
                    )
                    changed += cur.rowcount
        return changed

    def set_cover_batch_by_key(self, updates_by_key: Dict[tuple, str]) -> int:
        if not updates_by_key:
            return 0
        changed = 0
        with self._lock:
            conn = self._db.connect()
            with conn:
                for (category_id, value), cover in updates_by_key.items():
                    if not value or not cover:
                        continue
                    cur = conn.execute(
                        "UPDATE prompts SET cover_image_id=? "
                        "WHERE category_id=? AND value=? "
                        "AND (cover_image_id IS NULL OR cover_image_id='')",
                        (cover, category_id, value),
                    )
                    changed += cur.rowcount
        return changed

    # ---------- 删除 ----------
    def delete_prompt(self, category_id: str, value: str) -> bool:
        with self._lock:
            conn = self._db.connect()
            with conn:
                cur = conn.execute(
                    "DELETE FROM prompts WHERE category_id=? AND value=?",
                    (category_id, value),
                )
        return cur.rowcount > 0

    def batch_delete_prompts(self, keys: list) -> int:
        if not keys:
            return 0
        deleted = 0
        with self._lock:
            conn = self._db.connect()
            with conn:
                for category_id, value in keys:
                    cur = conn.execute(
                        "DELETE FROM prompts WHERE category_id=? AND value=?",
                        (category_id, value),
                    )
                    deleted += cur.rowcount
        return deleted
