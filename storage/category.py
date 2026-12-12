import threading
import time
import uuid
from pathlib import Path
from typing import List, Optional

from ._db import DB_FILENAME, ensure_schema, get_database, json_dumps, json_loads


def _row_to_category(row) -> dict:
    return {
        "id": row["id"],
        "name": row["name"],
        "parentId": row["parent_id"],
        "order": row["order_index"],
        "createdAt": row["created_at"],
        "metadata": json_loads(row["metadata"], {}),
    }


class CategoryStorage:
    """分类数据存储（SQLite）。"""

    def __init__(self, storage_dir: Path):
        self.storage_dir = Path(storage_dir)
        self._lock = threading.RLock()
        self._db = get_database(self.storage_dir / DB_FILENAME)
        ensure_schema(self._db)
        self._ensure_root()

    def _ensure_root(self):
        with self._lock:
            conn = self._db.connect()
            row = conn.execute("SELECT 1 FROM categories LIMIT 1").fetchone()
            if row:
                return
            with conn:
                conn.execute(
                    "INSERT OR IGNORE INTO categories(id,name,parent_id,order_index,created_at,metadata) "
                    "VALUES(?,?,?,?,?,?)",
                    ("root", "全部", None, 0, int(time.time() * 1000), "{}"),
                )

    def _invalidate_cache(self):
        """SQLite 版本无内存缓存；保留方法供 clear_all_caches 调用。"""

    # ---------- 查询 ----------
    def get_all_categories(self) -> List[dict]:
        with self._lock:
            rows = self._db.connect().execute(
                "SELECT * FROM categories ORDER BY order_index, rowid"
            ).fetchall()
        return [_row_to_category(r) for r in rows]

    def get_category_by_id(self, category_id: str) -> Optional[dict]:
        with self._lock:
            row = self._db.connect().execute(
                "SELECT * FROM categories WHERE id=?", (category_id,)
            ).fetchone()
        return _row_to_category(row) if row else None

    def get_children(self, parent_id: Optional[str]) -> List[dict]:
        with self._lock:
            conn = self._db.connect()
            if parent_id is None:
                rows = conn.execute(
                    "SELECT * FROM categories WHERE parent_id IS NULL ORDER BY order_index, rowid"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM categories WHERE parent_id=? ORDER BY order_index, rowid",
                    (parent_id,),
                ).fetchall()
        return [_row_to_category(r) for r in rows]

    def get_category_tree(self) -> List[dict]:
        def build_tree(parent_id=None):
            return [{
                **child,
                "children": build_tree(child["id"]),
            } for child in self.get_children(parent_id)]

        return build_tree(None)

    def get_descendant_ids(self, category_id: str) -> List[str]:
        result = [category_id]

        def collect(parent_id):
            for cat in self.get_children(parent_id):
                result.append(cat["id"])
                collect(cat["id"])

        collect(category_id)
        return result

    # ---------- 新增 ----------
    def add_category(self, name: str, parent_id: str = "root") -> dict:
        with self._lock:
            conn = self._db.connect()
            with conn:
                if conn.execute("SELECT 1 FROM categories WHERE name=?", (name,)).fetchone():
                    raise ValueError(f"分类名称 '{name}' 已存在")
                max_order = conn.execute(
                    "SELECT COALESCE(MAX(order_index), -1) FROM categories "
                    "WHERE parent_id IS ?", (parent_id,),
                ).fetchone()[0]
                new_category = {
                    "id": str(uuid.uuid4()),
                    "name": name,
                    "parentId": parent_id,
                    "order": max_order + 1,
                    "createdAt": int(time.time() * 1000),
                    "metadata": {},
                }
                conn.execute(
                    "INSERT INTO categories(id,name,parent_id,order_index,created_at,metadata) "
                    "VALUES(?,?,?,?,?,?)",
                    (new_category["id"], name, parent_id, new_category["order"],
                     new_category["createdAt"], "{}"),
                )
        return new_category

    def add_categories_batch(self, specs: List[dict]) -> List[dict]:
        created = []
        with self._lock:
            conn = self._db.connect()
            with conn:
                existing_names = {
                    row[0] for row in conn.execute("SELECT name FROM categories")
                }
                for spec in specs:
                    name = spec.get("name", "")
                    if not name:
                        continue
                    final_name = name
                    suffix = 2
                    while final_name in existing_names:
                        final_name = f"{name} ({suffix})"
                        suffix += 1
                    cat = {
                        "id": str(uuid.uuid4()),
                        "name": final_name,
                        "parentId": spec.get("parentId"),
                        "order": spec.get("order", 0),
                        "createdAt": int(time.time() * 1000),
                        "metadata": {},
                    }
                    conn.execute(
                        "INSERT INTO categories(id,name,parent_id,order_index,created_at,metadata) "
                        "VALUES(?,?,?,?,?,?)",
                        (cat["id"], final_name, cat["parentId"], cat["order"],
                         cat["createdAt"], "{}"),
                    )
                    existing_names.add(final_name)
                    created.append(cat)
        return created

    # ---------- 更新 ----------
    def update_category(self, category_id: str, **kwargs) -> bool:
        with self._lock:
            conn = self._db.connect()
            with conn:
                row = conn.execute(
                    "SELECT * FROM categories WHERE id=?", (category_id,)
                ).fetchone()
                if not row:
                    return False
                if "name" in kwargs:
                    conflict = conn.execute(
                        "SELECT 1 FROM categories WHERE id!=? AND name=?",
                        (category_id, kwargs["name"]),
                    ).fetchone()
                    if conflict:
                        raise ValueError(f"分类名称 '{kwargs['name']}' 已存在")

                sets, params = [], []
                for key, column in (("name", "name"), ("order", "order_index"),
                                    ("parentId", "parent_id")):
                    if key in kwargs:
                        sets.append(f"{column}=?")
                        params.append(kwargs[key])
                if "metadata" in kwargs:
                    merged = json_loads(row["metadata"], {})
                    merged.update(kwargs["metadata"] or {})
                    sets.append("metadata=?")
                    params.append(json_dumps(merged))
                if sets:
                    params.append(category_id)
                    conn.execute(
                        f"UPDATE categories SET {', '.join(sets)} WHERE id=?", params
                    )
        return True

    def batch_move(self, moves: List[dict]) -> List[dict]:
        move_map = {
            item.get("id"): item.get("parentId", "root")
            for item in moves if item.get("id")
        }
        if not move_map:
            return []
        moved = []
        with self._lock:
            conn = self._db.connect()
            with conn:
                for cat_id, parent_id in move_map.items():
                    row = conn.execute(
                        "SELECT * FROM categories WHERE id=?", (cat_id,)
                    ).fetchone()
                    if not row:
                        continue
                    conn.execute(
                        "UPDATE categories SET parent_id=? WHERE id=?", (parent_id, cat_id)
                    )
                    moved.append(_row_to_category(row) | {"parentId": parent_id})
        return moved

    # ---------- 删除 ----------
    def delete_category(self, category_id: str) -> bool:
        if category_id == "root":
            raise ValueError("不能删除根分类")
        with self._lock:
            conn = self._db.connect()
            with conn:
                cur = conn.execute("DELETE FROM categories WHERE id=?", (category_id,))
        return cur.rowcount > 0

    def batch_delete(self, category_ids: List[str]) -> int:
        id_set = set(category_ids)
        if not id_set:
            return 0
        if "root" in id_set:
            raise ValueError("不能删除根分类")
        deleted = 0
        with self._lock:
            conn = self._db.connect()
            with conn:
                for cat_id in id_set:
                    cur = conn.execute("DELETE FROM categories WHERE id=?", (cat_id,))
                    deleted += cur.rowcount
        return deleted
