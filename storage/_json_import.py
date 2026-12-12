"""
JSON → SQLite 一次性迁移。

设计要点：
1. 先跑既有的 JSON 结构迁移（storage/_resolve._run_startup_migrations），
   再合并主文件 + 所有启用分片（comfy_output*.images.json 始终并入图片）。
2. 整个导入在一个事务里完成，并在同一事务里写入完成标记；
   失败回滚，下次启动重试，不会留下半份数据。
3. 导入完成后不删除 JSON 文件（当作冷备份），标记保证不会重复导入。
4. 强制导入（备份恢复）会先清空所有表再重导。
"""
import json
import re
import threading
import time
from pathlib import Path

from ._config import get_disabled_files
from ._db import (
    DB_FILENAME,
    ensure_schema,
    get_database,
    json_dumps,
    prompt_search_text,
)

IMPORT_MARKER = "json_import_complete"
IMPORT_REPORT = "json_import_report"


# ---------- JSON 数据源 ----------

def _source_files(storage_dir: Path, main_name: str, glob_pattern: str,
                  *, include_prefixes=(), always_include_prefixes=()) -> list:
    """按 SplitJsonStorage 的旧规则收集主文件 + 启用分片。"""
    disabled = get_disabled_files(storage_dir)
    files = []
    main = storage_dir / main_name
    if main.exists():
        files.append(main)
    for f in sorted(storage_dir.glob(glob_pattern)):
        if f.resolve() == main.resolve():
            continue
        name = f.name
        if include_prefixes and not any(name.startswith(p) for p in include_prefixes):
            continue
        always = any(name.startswith(p) for p in always_include_prefixes)
        if not always and name in disabled:
            continue
        files.append(f)
    return files


def _load_json(path: Path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _salvage_list(text: str, item_key: str):
    """从截断/损坏的 JSON 中逐条抢救 item_key 数组里的对象。"""
    marker = f'"{item_key}"'
    key_pos = text.find(marker)
    if key_pos < 0:
        return [], 0
    start = text.find("[", key_pos)
    if start < 0:
        return [], 0

    decoder = json.JSONDecoder()
    items = []
    skipped = 0
    index = start + 1
    length = len(text)
    while index < length:
        while index < length and text[index] in " \t\r\n,":
            index += 1
        if index >= length or text[index] == "]":
            break
        try:
            item, end = decoder.raw_decode(text, index)
        except json.JSONDecodeError:
            # 跳到下一个对象起始行，跳过损坏的这一条
            next_match = re.search(r"\n\s*\{", text[index:])
            if not next_match:
                break
            index = index + next_match.start() + 1
            while index < length and text[index] in " \t":
                index += 1
            skipped += 1
            continue
        if isinstance(item, dict):
            items.append(item)
        index = end
    return items, skipped


def load_json_tolerant(path: Path, item_key: str):
    """
    读取 JSON；文件损坏时尝试逐条抢救。

    :return: (data, warning)；warning 为 None 表示完整解析成功
    """
    text = path.read_text(encoding="utf-8")
    try:
        return json.loads(text), None
    except json.JSONDecodeError as error:
        items, skipped = _salvage_list(text, item_key)
        if not items:
            raise
        warning = {
            "file": path.name,
            "error": str(error),
            "recovered": len(items),
            "skipped": skipped,
        }
        print(
            f"[PromptGallery-Migrate] {path.name} 已损坏，抢救出 {len(items)} 条记录"
            f"（跳过 {skipped} 条）: {error}"
        )
        return {item_key: items}, warning


def _iter_items(files, key, warnings=None):
    for path in files:
        try:
            data, warning = load_json_tolerant(path, key)
        except Exception as e:
            print(f"[PromptGallery-Migrate] 读取 {path.name} 失败，已跳过: {e}")
            if warnings is not None:
                warnings.append({"file": path.name, "error": str(e)})
            continue
        if warning and warnings is not None:
            warnings.append(warning)
        items = data.get(key) if isinstance(data, dict) else None
        if not isinstance(items, list):
            continue
        for item in items:
            if isinstance(item, dict):
                yield path, item


def _dedupe_ordered(items, key_fn, merge_fn=None):
    """按 key 去重：保留首次出现的顺序，后者覆盖前者数据（与旧索引 last-wins 一致）。"""
    order = []
    merged = {}
    for item in items:
        key = key_fn(item)
        if key not in merged:
            order.append(key)
            merged[key] = item
        else:
            prev = merged[key]
            merged[key] = merge_fn(prev, item) if merge_fn else item
    return [merged[k] for k in order]


def _merge_prompt(prev: dict, new: dict) -> dict:
    """重复 Prompt 合并：新记录为准，但保留非空封面。"""
    result = dict(new)
    if not result.get("coverImageId") and prev.get("coverImageId"):
        result["coverImageId"] = prev["coverImageId"]
    return result


# ---------- 导入 ----------

def _reset_tables(db):
    conn = db.connect()
    conn.executescript("""
        DROP TRIGGER IF EXISTS images_fts_ai;
        DROP TRIGGER IF EXISTS images_fts_ad;
        DROP TRIGGER IF EXISTS images_fts_au;
        DROP TABLE IF EXISTS images_fts;
        DELETE FROM images;
        DELETE FROM prompts;
        DELETE FROM categories;
        DELETE FROM custom_filters;
        DELETE FROM image_fields;
    """)
    ensure_schema(db)


def _counts(db) -> dict:
    conn = db.connect()
    counts = {
        table: conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        for table in ("images", "prompts", "categories", "custom_filters", "image_fields")
    }
    counts["image_favorites"] = conn.execute(
        "SELECT count(*) FROM images WHERE favorite=1"
    ).fetchone()[0]
    return counts


def import_json_to_sqlite(storage_dir: Path, *, force: bool = False) -> dict:
    """
    把存储目录中的 JSON 数据导入 SQLite。

    :return: 报告 dict；已导入过时返回 {"skipped": True, ...}
    """
    storage_dir = Path(storage_dir)
    db = get_database(storage_dir / DB_FILENAME)
    ensure_schema(db)

    if not force and db.get_meta(IMPORT_MARKER):
        return {"skipped": True, "reason": "already imported"}

    if not force and any(v for v in _counts(db).values() if v):
        print("[PromptGallery-Migrate] 数据库已有数据但缺少导入标记，跳过自动导入以免覆盖数据")
        return {"skipped": True, "reason": "db has data but no marker"}

    started = time.time()
    images_files = _source_files(
        storage_dir, "images.json", "*.images.json",
        always_include_prefixes=("comfy_output",),
    )
    prompt_files = _source_files(storage_dir, "prompts.json", "*.prompts.json")
    category_files = _source_files(storage_dir, "categories.json", "*.categories.json")

    favorites_file = storage_dir / "image_favorites.json"
    filters_file = storage_dir / "custom_filters.json"
    fields_file = storage_dir / "image_fields.json"
    config_file = storage_dir / "storage_config.json"

    print(
        f"[PromptGallery-Migrate] 开始导入 SQLite: "
        f"images={len(images_files)} files, prompts={len(prompt_files)}, categories={len(category_files)}"
    )

    if force:
        _reset_tables(db)

    conn = db.connect()
    image_count = 0
    prompt_chars = 0
    warnings = []
    try:
        conn.execute("BEGIN IMMEDIATE")

        # ---- categories ----
        categories = _dedupe_ordered(
            (item for _f, item in _iter_items(category_files, "categories", warnings)),
            key_fn=lambda c: c.get("id"),
        )
        if not categories:
            categories = [{
                "id": "root", "name": "全部", "parentId": None,
                "order": 0, "createdAt": int(time.time() * 1000),
            }]
        for cat in categories:
            if not cat.get("id"):
                continue
            conn.execute(
                "INSERT OR REPLACE INTO categories(id,name,parent_id,order_index,created_at,metadata) "
                "VALUES(?,?,?,?,?,?)",
                (
                    cat["id"], cat.get("name") or cat["id"], cat.get("parentId"),
                    int(cat.get("order") or 0), int(cat.get("createdAt") or 0),
                    json_dumps(cat.get("metadata") or {}),
                ),
            )

        # ---- prompts ----
        prompts = _dedupe_ordered(
            (item for _f, item in _iter_items(prompt_files, "prompts", warnings)),
            key_fn=lambda p: (p.get("categoryId", "root"), p.get("value", "")),
            merge_fn=_merge_prompt,
        )
        for p in prompts:
            value = p.get("value")
            if value is None:
                continue
            conn.execute(
                "INSERT OR REPLACE INTO prompts(category_id,value,name,alias,cover_image_id,created_at,metadata,search_text) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (
                    p.get("categoryId", "root"), value, p.get("name") or value,
                    p.get("alias", "") or "", p.get("coverImageId"),
                    int(p.get("createdAt") or 0), json_dumps(p.get("metadata") or {}),
                    prompt_search_text(value, p.get("name") or value, p.get("alias", "") or ""),
                ),
            )

        # ---- images（流式读取单个文件，避免同时驻留多份大 JSON） ----
        for path in images_files:
            try:
                data, warning = load_json_tolerant(path, "mappings")
            except Exception as e:
                print(f"[PromptGallery-Migrate] 读取 {path.name} 失败，已跳过: {e}")
                warnings.append({"file": path.name, "error": str(e)})
                continue
            if warning:
                warnings.append(warning)
            rows = []
            for mapping in data.get("mappings", []) if isinstance(data, dict) else []:
                if not isinstance(mapping, dict):
                    continue
                image_path = mapping.get("imagePath")
                if not image_path:
                    continue
                file_info = mapping.get("fileInfo")
                if not isinstance(file_info, dict):
                    file_info = {}
                prompt_string = mapping.get("promptString") or ""
                if not isinstance(prompt_string, str):
                    prompt_string = str(prompt_string)
                generate_prompt = mapping.get("generatePrompt")
                if isinstance(generate_prompt, (dict, list)):
                    generate_prompt = json.dumps(generate_prompt, ensure_ascii=False)
                rows.append((
                    image_path, mapping.get("type") or "local",
                    int(file_info.get("createdAt") or 0), int(file_info.get("size") or 0),
                    file_info.get("width"), file_info.get("height"),
                    prompt_string, generate_prompt,
                    json_dumps(file_info), path.name,
                ))
                image_count += 1
                prompt_chars += len(prompt_string)
            if rows:
                conn.executemany(
                    "INSERT INTO images(path,type,created_at,size,width,height,"
                    "prompt_string,generate_prompt,file_info,source) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    rows,
                )

        # ---- favorites（写入 images.favorite 字段） ----
        favorite_paths = []
        if favorites_file.exists():
            try:
                favorites = _load_json(favorites_file).get("favorites") or []
            except Exception:
                favorites = []
            favorite_paths = list(dict.fromkeys(
                p for p in favorites if isinstance(p, str) and p
            ))
        matched_favorites = 0
        orphan_favorites = []
        for path in favorite_paths:
            cur = conn.execute("UPDATE images SET favorite=1 WHERE path=?", (path,))
            if cur.rowcount:
                matched_favorites += 1
            else:
                orphan_favorites.append(path)
        conn.execute(
            "INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)",
            ("orphan_favorites", json.dumps(orphan_favorites, ensure_ascii=False)),
        )

        # ---- custom filters / image fields ----
        def _import_config_list(file_path: Path, key: str, table: str) -> int:
            if not file_path.exists():
                return 0
            try:
                items = _load_json(file_path).get(key) or []
            except Exception:
                items = []
            items = _dedupe_ordered(
                [i for i in items if isinstance(i, dict) and i.get("id")],
                key_fn=lambda i: i["id"],
            )
            for order, item in enumerate(items):
                conn.execute(
                    f"INSERT OR REPLACE INTO {table}(id, sort_order, data) VALUES(?,?,?)",
                    (item["id"], order, json_dumps(item)),
                )
            return len(items)

        filter_count = _import_config_list(filters_file, "filters", "custom_filters")
        field_count = _import_config_list(fields_file, "fields", "image_fields")

        # ---- 旧的设置项 ----
        if config_file.exists():
            try:
                config = _load_json(config_file)
                if "max_backups" in config:
                    conn.execute(
                        "INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)",
                        ("max_backups", json.dumps(config["max_backups"])),
                    )
            except Exception:
                pass

        report = {
            "importedAt": int(time.time() * 1000),
            "durationMs": int((time.time() - started) * 1000),
            "counts": {
                "images": image_count,
                "prompts": len(prompts),
                "categories": len(categories),
                "image_favorites": matched_favorites,
                "custom_filters": filter_count,
                "image_fields": field_count,
            },
            "orphanFavorites": len(orphan_favorites),
            "warnings": warnings,
            "promptChars": prompt_chars,
            "sources": {
                "images": [p.name for p in images_files],
                "prompts": [p.name for p in prompt_files],
                "categories": [p.name for p in category_files],
            },
        }

        # 校验：写入行数与来源行数一致
        actual = _counts_with_conn(conn)
        expected = {
            "images": image_count,
            "prompts": len(prompts),
            "categories": len(categories),
            "image_favorites": matched_favorites,
            "custom_filters": filter_count,
            "image_fields": field_count,
        }
        if any(actual[k] < v for k, v in expected.items()):
            raise RuntimeError(f"导入校验失败: expected={expected}, actual={actual}")
        report["verified"] = actual

        conn.execute(
            "INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)",
            (IMPORT_MARKER, json.dumps({"version": 1, "at": report["importedAt"]})),
        )
        conn.execute(
            "INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)",
            (IMPORT_REPORT, json.dumps(report, ensure_ascii=False)),
        )
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise

    print(
        f"[PromptGallery-Migrate] 导入完成（{report['durationMs']}ms）: "
        f"images={image_count}, prompts={len(prompts)}, categories={len(categories)}"
    )
    return report


def _counts_with_conn(conn) -> dict:
    counts = {
        table: conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        for table in ("images", "prompts", "categories", "custom_filters", "image_fields")
    }
    counts["image_favorites"] = conn.execute(
        "SELECT count(*) FROM images WHERE favorite=1"
    ).fetchone()[0]
    return counts


_import_lock = threading.Lock()


def ensure_json_imported(storage_dir: Path) -> dict:
    """启动时调用：有 JSON 数据且未导入时执行导入；失败只记录，不阻塞启动。"""
    with _import_lock:
        try:
            return import_json_to_sqlite(storage_dir)
        except Exception as e:
            import traceback
            traceback.print_exc()
            print(f"[PromptGallery-Migrate] JSON 导入 SQLite 失败，将在下次启动重试: {e}")
            return {"success": False, "error": str(e)}
