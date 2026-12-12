"""
自定义筛查项存储（SQLite）。
"""
import json
import threading
import time
import uuid
from pathlib import Path
from typing import List, Optional

from ._db import DB_FILENAME, ensure_schema, get_database


# 内置筛选项
_BUILTIN_FILTERS = [
    {
        "id": "builtin_global_search",
        "name": "全局查找",
        "placeholder": "用 & 表示且，| 表示或，如：cat&dog | bird",
        "filterCode": (
            "def filter_func(item, keywords):\n"
            "    if not keywords:\n"
            "        return True\n"
            "    gen_prompt = item.get('generatePrompt', '')\n"
            "    if not gen_prompt:\n"
            "        return False\n"
            "    gp = gen_prompt.lower()\n"
            "    or_groups = [g.strip() for g in keywords.split('|') if g.strip()]\n"
            "    for group in or_groups:\n"
            "        and_parts = [p.strip() for p in group.split('&') if p.strip()]\n"
            "        if and_parts and all(p in gp for p in and_parts):\n"
            "            return True\n"
            "    return False"
        ),
        "extractCode": "",
        "builtin": True,
        "options": [],
        "createdAt": 0,
    },
]


class CustomFilterStorage:
    """自定义筛查项管理。"""

    def __init__(self, storage_dir: Path):
        self.storage_dir = Path(storage_dir)
        self._lock = threading.RLock()
        self._db = get_database(self.storage_dir / DB_FILENAME)
        ensure_schema(self._db)
        self._ensure_builtins()

    def _invalidate_cache(self):
        """SQLite 版本无内存缓存；保留方法供 clear_all_caches 调用。"""

    def _load_all(self, conn=None) -> List[dict]:
        conn = conn or self._db.connect()
        rows = conn.execute(
            "SELECT data FROM custom_filters ORDER BY sort_order, rowid"
        ).fetchall()
        items = []
        for row in rows:
            try:
                items.append(json.loads(row["data"]))
            except (TypeError, ValueError):
                continue
        return items

    def _ensure_builtins(self):
        with self._lock:
            conn = self._db.connect()
            with conn:
                items = self._load_all(conn)
                by_id = {i.get("id"): i for i in items}
                changed = False
                for builtin in _BUILTIN_FILTERS:
                    existing = by_id.get(builtin["id"])
                    if existing is None:
                        order = conn.execute(
                            "SELECT COALESCE(MAX(sort_order), -1) + 1 FROM custom_filters"
                        ).fetchone()[0]
                        conn.execute(
                            "INSERT INTO custom_filters(id, sort_order, data) VALUES(?,?,?)",
                            (builtin["id"], order,
                             json.dumps(dict(builtin), ensure_ascii=False)),
                        )
                        changed = True
                    else:
                        for key in ("name", "placeholder", "filterCode"):
                            if existing.get(key) != builtin[key]:
                                existing[key] = builtin[key]
                                changed = True
                if changed:
                    for order, item in enumerate(self._load_all(conn)):
                        conn.execute(
                            "UPDATE custom_filters SET sort_order=?, data=? WHERE id=?",
                            (order, json.dumps(item, ensure_ascii=False), item["id"]),
                        )

    def get_all(self) -> List[dict]:
        with self._lock:
            return self._load_all()

    def get_by_id(self, filter_id: str) -> Optional[dict]:
        for f in self.get_all():
            if f.get("id") == filter_id:
                return f
        return None

    def create(self, name: str, filter_code: str, extract_code: str = "",
               placeholder: str = "") -> dict:
        with self._lock:
            conn = self._db.connect()
            with conn:
                order = conn.execute(
                    "SELECT COALESCE(MAX(sort_order), -1) + 1 FROM custom_filters"
                ).fetchone()[0]
                item = {
                    "id": uuid.uuid4().hex[:12],
                    "name": name,
                    "placeholder": placeholder,
                    "filterCode": filter_code,
                    "extractCode": extract_code,
                    "builtin": False,
                    "options": [],
                    "createdAt": time.time_ns() // 1_000_000,
                }
                conn.execute(
                    "INSERT INTO custom_filters(id, sort_order, data) VALUES(?,?,?)",
                    (item["id"], order, json.dumps(item, ensure_ascii=False)),
                )
        return item

    def update(self, filter_id: str, name: str = None, filter_code: str = None,
               extract_code: str = None, options: list = None,
               placeholder: str = None) -> Optional[dict]:
        with self._lock:
            conn = self._db.connect()
            with conn:
                row = conn.execute(
                    "SELECT data FROM custom_filters WHERE id=?", (filter_id,)
                ).fetchone()
                if not row:
                    return None
                item = json.loads(row["data"])
                is_builtin = item.get("builtin", False)
                if name is not None and not is_builtin:
                    item["name"] = name
                if placeholder is not None:
                    item["placeholder"] = placeholder
                if filter_code is not None:
                    item["filterCode"] = filter_code
                if extract_code is not None:
                    item["extractCode"] = extract_code
                if options is not None:
                    item["options"] = options
                conn.execute(
                    "UPDATE custom_filters SET data=? WHERE id=?",
                    (json.dumps(item, ensure_ascii=False), filter_id),
                )
        return item

    def delete(self, filter_id: str) -> bool:
        with self._lock:
            conn = self._db.connect()
            with conn:
                row = conn.execute(
                    "SELECT data FROM custom_filters WHERE id=?", (filter_id,)
                ).fetchone()
                if not row:
                    return False
                if json.loads(row["data"]).get("builtin", False):
                    return False
                conn.execute("DELETE FROM custom_filters WHERE id=?", (filter_id,))
        return True
