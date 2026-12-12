"""
图片收藏存储。

收藏直接写在 images.favorite 字段上，筛选时可以走 SQL 索引；
不在图片索引中的收藏（例如映射已被清理的孤儿路径）保存在 meta 里，避免数据丢失。
"""
import json
import threading
from pathlib import Path
from typing import Iterable, Set

from ._db import DB_FILENAME, ensure_schema, get_database

_ORPHANS_KEY = "orphan_favorites"


class ImageFavoriteStorage:
    """按图片路径记录收藏状态。"""

    def __init__(self, storage_dir: Path):
        self.storage_dir = Path(storage_dir)
        self._lock = threading.RLock()
        self._db = get_database(self.storage_dir / DB_FILENAME)
        ensure_schema(self._db)

    def _invalidate_cache(self):
        """SQLite 版本无内存缓存；保留方法供 clear_all_caches 调用。"""

    @staticmethod
    def _read_orphans(conn) -> list:
        row = conn.execute(
            "SELECT value FROM meta WHERE key=?", (_ORPHANS_KEY,)
        ).fetchone()
        if not row or not row[0]:
            return []
        try:
            value = json.loads(row[0])
            return [p for p in value if isinstance(p, str) and p] if isinstance(value, list) else []
        except (TypeError, ValueError):
            return []

    @staticmethod
    def _write_orphans(conn, orphans: list):
        conn.execute(
            "INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)",
            (_ORPHANS_KEY, json.dumps(orphans, ensure_ascii=False)),
        )

    def get_all(self) -> Set[str]:
        with self._lock:
            conn = self._db.connect()
            rows = conn.execute("SELECT path FROM images WHERE favorite=1").fetchall()
            orphans = self._read_orphans(conn)
        return {r[0] for r in rows if r[0]} | set(orphans)

    def is_favorite(self, image_path: str) -> bool:
        if not image_path:
            return False
        return image_path in self.get_all()

    def toggle(self, image_path: str) -> bool:
        if not image_path:
            raise ValueError("imagePath 不能为空")
        with self._lock:
            conn = self._db.connect()
            with conn:
                row = conn.execute(
                    "SELECT favorite FROM images WHERE path=? ORDER BY id DESC LIMIT 1",
                    (image_path,),
                ).fetchone()
                if row is not None:
                    favorite = 0 if row[0] else 1
                    conn.execute(
                        "UPDATE images SET favorite=? WHERE path=?",
                        (favorite, image_path),
                    )
                    return bool(favorite)

                orphans = self._read_orphans(conn)
                if image_path in orphans:
                    orphans = [p for p in orphans if p != image_path]
                    favorite = False
                else:
                    orphans.append(image_path)
                    favorite = True
                self._write_orphans(conn, orphans)
                return favorite

    def remove_many(self, image_paths: Iterable[str]) -> int:
        path_set = {p for p in (image_paths or []) if p}
        if not path_set:
            return 0
        removed = 0
        paths = list(path_set)
        with self._lock:
            conn = self._db.connect()
            with conn:
                for start in range(0, len(paths), 500):
                    chunk = paths[start:start + 500]
                    placeholders = ",".join("?" for _ in chunk)
                    rows = conn.execute(
                        f"SELECT DISTINCT path FROM images "
                        f"WHERE favorite=1 AND path IN ({placeholders})",
                        chunk,
                    ).fetchall()
                    removed += len(rows)
                    conn.execute(
                        f"UPDATE images SET favorite=0 WHERE path IN ({placeholders})",
                        chunk,
                    )
                orphans = self._read_orphans(conn)
                kept = [p for p in orphans if p not in path_set]
                removed += len(orphans) - len(kept)
                if len(kept) != len(orphans):
                    self._write_orphans(conn, kept)
        return removed
