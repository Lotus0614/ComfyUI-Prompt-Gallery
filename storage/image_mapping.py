import json
import threading
from pathlib import Path
from typing import Iterable, Iterator, List, Optional

from ._db import DB_FILENAME, ensure_schema, get_database, json_dumps, json_loads

_DELETE_CHUNK = 500


def _fts_phrase(term: str) -> str:
    """把用户输入转成 FTS5 phrase，避免被当成查询语法。"""
    return '"' + term.replace('"', '""') + '"'


def _like_pattern(term: str) -> str:
    escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _term_clause(term: str):
    """返回 (SQL 片段, 参数列表)；>=3 字符走 FTS trigram，短词回退 LIKE。"""
    term = (term or "").strip()
    if not term:
        return None
    if len(term) >= 3:
        return (
            "id IN (SELECT rowid FROM images_fts WHERE prompt_string MATCH ?)",
            [_fts_phrase(term)],
        )
    return (
        "prompt_string LIKE ? ESCAPE '\\'",
        [_like_pattern(term)],
    )


def _row_to_mapping(row) -> dict:
    mapping = {
        "type": row["type"],
        "imagePath": row["path"],
    }
    file_info = json_loads(row["file_info"], {})
    mapping["fileInfo"] = file_info if isinstance(file_info, dict) else {}
    if row["prompt_string"]:
        mapping["promptString"] = row["prompt_string"]
    if row["generate_prompt"] is not None:
        mapping["generatePrompt"] = row["generate_prompt"]
    return mapping


def _normalize_generate_prompt(value):
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return value


def _item_row(item: dict) -> tuple:
    file_info = item.get("file_info") or item.get("fileInfo") or {}
    if not isinstance(file_info, dict):
        file_info = {}
    prompt_string = item.get("prompt_string")
    if prompt_string is None:
        prompt_string = item.get("promptString") or ""
    if prompt_string is None:
        prompt_string = ""
    if not isinstance(prompt_string, str):
        prompt_string = str(prompt_string)
    return (
        item.get("image_path") or item.get("imagePath") or "",
        item.get("mapping_type") or item.get("type") or "local",
        int(file_info.get("createdAt") or 0),
        int(file_info.get("size") or 0),
        file_info.get("width"),
        file_info.get("height"),
        prompt_string,
        _normalize_generate_prompt(item.get("generate_prompt", item.get("generatePrompt"))),
        json_dumps(file_info),
        item.get("source"),
    )


_INSERT_SQL = (
    "INSERT INTO images(path,type,created_at,size,width,height,prompt_string,"
    "generate_prompt,file_info,source) VALUES(?,?,?,?,?,?,?,?,?,?)"
)

# 与 builtin_date 的 extract 代码语义一致：UTC 日期，无效时间戳归入未分类。
DATE_GROUP_EXPR = (
    "COALESCE(CASE WHEN created_at=0 THEN '未分类' "
    "ELSE strftime('%Y-%m-%d', created_at/1000, 'unixepoch') END, '未分类')"
)


class ImageMappingStorage:
    """图片索引存储（SQLite）。Prompt 关联由 promptString 运行时匹配推导。"""

    def __init__(self, storage_dir: Path):
        self.storage_dir = Path(storage_dir)
        self._lock = threading.RLock()
        self._db = get_database(self.storage_dir / DB_FILENAME)
        ensure_schema(self._db)

    def _invalidate_cache(self):
        """SQLite 版本无内存缓存；保留方法供 clear_all_caches 调用。"""

    # ---------- 通用查询 ----------
    def _build_where(self, prompt_terms=None, search=None,
                     exclude_comfy_output=False, only_favorites=False):
        clauses, params = [], []
        for term in list(prompt_terms or []) + ([search] if search else []):
            clause = _term_clause(term)
            if clause:
                clauses.append(clause[0])
                params.extend(clause[1])
        if exclude_comfy_output:
            clauses.append("external=0")
        if only_favorites:
            clauses.append("favorite=1")
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        return where, params

    def _build_filter_sql(self, prompt_terms=None, search=None,
                          exclude_comfy_output=False, only_favorites=False):
        where, params = self._build_where(
            prompt_terms, search, exclude_comfy_output, only_favorites
        )
        return "SELECT * FROM images" + where + " ORDER BY id", params

    def iter_mappings(self, prompt_terms=None, search=None,
                      exclude_comfy_output=False, only_favorites=False) -> Iterator[dict]:
        """
        按条件逐行迭代映射（用于历史视图，避免一次性物化全部 dict）。

        注意：迭代期间持有本存储的锁；不要在迭代过程中调用其它写方法。
        """
        sql, params = self._build_filter_sql(
            prompt_terms, search, exclude_comfy_output, only_favorites
        )
        conn = self._db.connect()
        with self._lock:
            cursor = conn.execute(sql, params)
            try:
                for row in cursor:
                    yield _row_to_mapping(row)
            finally:
                cursor.close()

    def get_all_mappings(self) -> List[dict]:
        with self._lock:
            rows = self._db.connect().execute(
                "SELECT * FROM images ORDER BY id"
            ).fetchall()
        return [_row_to_mapping(r) for r in rows]

    def get_all_image_paths(self) -> set:
        with self._lock:
            rows = self._db.connect().execute(
                "SELECT DISTINCT path FROM images WHERE path != ''"
            ).fetchall()
        return {r[0] for r in rows}

    # ---------- 日期分组快路径 ----------
    def group_counts_by_date(self, prompt_terms=None, search=None,
                             exclude_comfy_output=False, only_favorites=False) -> List[dict]:
        where, params = self._build_where(
            prompt_terms, search, exclude_comfy_output, only_favorites
        )
        sql = (
            f"SELECT {DATE_GROUP_EXPR} AS group_key, count(*) AS count, "
            f"max(created_at) AS ts FROM images{where} GROUP BY group_key"
        )
        with self._lock:
            rows = self._db.connect().execute(sql, params).fetchall()
        return [
            {"date": r["group_key"], "count": r["count"], "timestamp": r["ts"] or 0}
            for r in rows
        ]

    def group_count_by_date(self, group_key, prompt_terms=None, search=None,
                            exclude_comfy_output=False, only_favorites=False) -> dict:
        where, params = self._build_where(
            prompt_terms, search, exclude_comfy_output, only_favorites
        )
        clause = f"({DATE_GROUP_EXPR}) = ?"
        where = (where + " AND " if where else " WHERE ") + clause
        params.append(group_key)
        with self._lock:
            row = self._db.connect().execute(
                f"SELECT count(*) AS count, max(created_at) AS ts FROM images{where}",
                params,
            ).fetchone()
        return {"count": row["count"], "timestamp": row["ts"] or 0}

    def iter_date_group_items(self, prompt_terms=None, search=None,
                              exclude_comfy_output=False, only_favorites=False,
                              group_key=None, offset=0, limit=None) -> Iterator[dict]:
        """按日期分组逐行返回 {groupKey,path,type,createdAt,size}，按时间倒序。"""
        where, params = self._build_where(
            prompt_terms, search, exclude_comfy_output, only_favorites
        )
        if group_key is not None:
            extra = f"({DATE_GROUP_EXPR}) = ?"
            where = (where + " AND " if where else " WHERE ") + extra
            params.append(group_key)
        sql = (
            f"SELECT {DATE_GROUP_EXPR} AS group_key, path, type, created_at, size "
            f"FROM images{where} ORDER BY created_at DESC, id DESC"
        )
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend([limit, offset])
        conn = self._db.connect()
        with self._lock:
            cursor = conn.execute(sql, params)
            try:
                for row in cursor:
                    yield {
                        "groupKey": row["group_key"],
                        "path": row["path"],
                        "type": row["type"],
                        "savedAt": row["created_at"],
                        "size": row["size"],
                    }
            finally:
                cursor.close()

    # ---------- 新增 ----------
    def add_mapping(self, image_path: str, prompt_values: Optional[List[str]] = None,
                    file_info: Optional[dict] = None, prompt_string: str = "",
                    generate_prompt=None, mapping_type: str = "local") -> dict:
        file_info = file_info or {}
        final_prompt_string = prompt_string or ", ".join(prompt_values or [])
        mapping = {
            "type": mapping_type,
            "imagePath": image_path,
            "fileInfo": file_info,
        }
        if final_prompt_string:
            mapping["promptString"] = final_prompt_string
        if generate_prompt is not None:
            mapping["generatePrompt"] = _normalize_generate_prompt(generate_prompt)

        with self._lock:
            conn = self._db.connect()
            with conn:
                conn.execute(_INSERT_SQL, (
                    image_path, mapping_type,
                    int(file_info.get("createdAt") or 0),
                    int(file_info.get("size") or 0),
                    file_info.get("width"), file_info.get("height"),
                    final_prompt_string,
                    mapping.get("generatePrompt"),
                    json_dumps(file_info), None,
                ))
        return mapping

    def add_mappings_import(self, items: List[dict]) -> int:
        if not items:
            return 0
        rows = [_item_row(i) for i in items]
        with self._lock:
            conn = self._db.connect()
            with conn:
                conn.executemany(_INSERT_SQL, rows)
        return len(rows)

    def add_mappings_batch(self, items: List[dict], source: Optional[str] = None) -> int:
        if not items:
            return 0
        rows = []
        for item in items:
            row = list(_item_row(item))
            row[9] = row[9] or source
            rows.append(tuple(row))
        with self._lock:
            conn = self._db.connect()
            with conn:
                conn.executemany(_INSERT_SQL, rows)
        return len(rows)

    # ---------- 按 Prompt 匹配 ----------
    def get_mappings_by_prompt(self, prompt_value: str) -> List[dict]:
        if not (prompt_value or "").strip():
            return []
        return list(self.iter_mappings(prompt_terms=[prompt_value]))

    def build_prompt_index_for_values(self, prompt_values: List[str]) -> dict:
        values = [v for v in prompt_values if v]
        lowered = [(v, v.lower()) for v in values]
        index = {v: [] for v in values}
        if not lowered:
            return index
        for mapping in self.iter_mappings():
            prompt_string = (mapping.get("promptString") or "").lower()
            if not prompt_string:
                continue
            for value, query in lowered:
                if query in prompt_string:
                    index[value].append(mapping)
        return index

    # ---------- 按路径 ----------
    def get_mappings_by_image(self, image_path: str) -> Optional[dict]:
        with self._lock:
            row = self._db.connect().execute(
                "SELECT * FROM images WHERE path=? ORDER BY id DESC LIMIT 1",
                (image_path,),
            ).fetchone()
        return _row_to_mapping(row) if row else None

    def update_mapping(self, image_path: str, prompt_values: Optional[List[str]] = None,
                       file_info: Optional[dict] = None,
                       prompt_string: Optional[str] = None) -> bool:
        with self._lock:
            conn = self._db.connect()
            with conn:
                row = conn.execute(
                    "SELECT * FROM images WHERE path=? ORDER BY id LIMIT 1",
                    (image_path,),
                ).fetchone()
                if not row:
                    return False
                sets, params = [], []
                if file_info is not None:
                    merged = json_loads(row["file_info"], {})
                    merged.update(file_info or {})
                    sets.extend(["file_info=?", "width=?", "height=?", "size=?", "created_at=?"])
                    params.extend([
                        json_dumps(merged), merged.get("width"), merged.get("height"),
                        int(merged.get("size") or 0), int(merged.get("createdAt") or 0),
                    ])
                if prompt_string is not None:
                    sets.append("prompt_string=?")
                    params.append(prompt_string)
                elif prompt_values is not None:
                    sets.append("prompt_string=?")
                    params.append(", ".join(prompt_values))
                if sets:
                    params.append(row["id"])
                    conn.execute(f"UPDATE images SET {', '.join(sets)} WHERE id=?", params)
        return True

    # ---------- 删除 ----------
    def delete_mappings_by_images(self, image_paths: List[str]) -> List[dict]:
        path_set = {p for p in image_paths if p}
        if not path_set:
            return []
        removed = []
        paths = list(path_set)
        with self._lock:
            conn = self._db.connect()
            with conn:
                for start in range(0, len(paths), _DELETE_CHUNK):
                    chunk = paths[start:start + _DELETE_CHUNK]
                    placeholders = ",".join("?" for _ in chunk)
                    rows = conn.execute(
                        f"SELECT * FROM images WHERE path IN ({placeholders})", chunk
                    ).fetchall()
                    removed.extend(_row_to_mapping(r) for r in rows)
                    conn.execute(
                        f"DELETE FROM images WHERE path IN ({placeholders})", chunk
                    )
        return removed

    def cleanup_missing_local_mappings(self, output_dir: Path, sample_limit: int = 20) -> dict:
        def is_remote(mapping: dict) -> bool:
            image_path = mapping.get("imagePath") or ""
            mapping_type = mapping.get("type", "")
            return (mapping_type == "remote"
                    or image_path.startswith("http://")
                    or image_path.startswith("https://"))

        output_dir = Path(output_dir)
        removed = 0
        scanned = 0
        samples = []
        by_source = {}
        to_delete = []

        with self._lock:
            conn = self._db.connect()
            cursor = conn.execute("SELECT id,path,type,source FROM images")
            for row in cursor:
                image_path = row["path"] or ""
                mapping = {"imagePath": image_path, "type": row["type"] or ""}
                if is_remote(mapping):
                    continue
                scanned += 1
                if image_path and (output_dir / image_path).exists():
                    continue
                removed += 1
                to_delete.append(row["id"])
                source_name = Path(row["source"]).name if row["source"] else "unknown"
                by_source[source_name] = by_source.get(source_name, 0) + 1
                if len(samples) < sample_limit:
                    samples.append(image_path or "(empty imagePath)")
            cursor.close()

            if to_delete:
                with conn:
                    for start in range(0, len(to_delete), _DELETE_CHUNK):
                        chunk = to_delete[start:start + _DELETE_CHUNK]
                        placeholders = ",".join("?" for _ in chunk)
                        conn.execute(f"DELETE FROM images WHERE id IN ({placeholders})", chunk)

        return {
            "removed": removed,
            "scanned": scanned,
            "samples": samples,
            "bySource": by_source,
        }
