"""
设置相关 API 接口
- 备份管理（查看、创建、应用）
- 图片索引维护
"""
import asyncio
import json
from pathlib import Path
from aiohttp import web
import server

from ..storage._resolve import clear_all_caches, _resolve_storage_dir, get_storage
from ..storage._db import DB_FILENAME, ensure_schema, get_database
from ..storage.backup import BackupManager, get_max_backups, set_max_backups
from ..storage.migration import backfill_prompt_covers


def _format_size(size_bytes):
    if size_bytes < 1024:
        return f"{size_bytes} B"
    elif size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    else:
        return f"{size_bytes / (1024 * 1024):.1f} MB"


@server.PromptServer.instance.routes.get("/prompt_gallery/settings/database_info")
async def get_database_info(request):
    """当前 SQLite 数据库的位置、大小和记录数。"""
    try:
        storage_dir = _resolve_storage_dir()
        db_path = storage_dir / DB_FILENAME
        db = get_database(db_path)
        ensure_schema(db)
        conn = db.connect()
        counts = {
            table: conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            for table in ("images", "prompts", "categories",
                          "custom_filters", "image_fields")
        }
        counts["image_favorites"] = conn.execute(
            "SELECT count(*) FROM images WHERE favorite=1"
        ).fetchone()[0]
        report = db.get_meta("json_import_report", None)
        return web.json_response({
            "success": True,
            "path": str(db_path),
            "size": db_path.stat().st_size if db_path.exists() else 0,
            "sizeFormatted": _format_size(db_path.stat().st_size if db_path.exists() else 0),
            "walSize": (storage_dir / (DB_FILENAME + "-wal")).stat().st_size
                       if (storage_dir / (DB_FILENAME + "-wal")).exists() else 0,
            "counts": counts,
            "lastImport": report,
        })
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)


@server.PromptServer.instance.routes.get("/prompt_gallery/settings/backups")
async def get_backups(request):
    try:
        storage_dir = _resolve_storage_dir()
        max_bk = get_max_backups(storage_dir)
        bm = BackupManager(storage_dir, max_backups=max_bk)
        backups = bm.list_backups()
        for b in backups:
            b["sizeFormatted"] = _format_size(b["total_size"])
        return web.json_response({"success": True, "backups": backups, "maxBackups": max_bk})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)


@server.PromptServer.instance.routes.post("/prompt_gallery/settings/backups/create")
async def create_backup(request):
    try:
        storage_dir = _resolve_storage_dir()
        max_bk = get_max_backups(storage_dir)
        bm = BackupManager(storage_dir, max_backups=max_bk)
        result = await asyncio.to_thread(bm.create_backup)
        if result:
            return web.json_response({"success": True, "backup": result.name})
        return web.json_response({"success": True, "backup": None, "message": "无文件可备份"})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)


@server.PromptServer.instance.routes.post("/prompt_gallery/settings/max_backups")
async def update_max_backups(request):
    try:
        data = await request.json()
        try:
            value = int(data.get("value", 3))
        except (TypeError, ValueError):
            return web.json_response({"error": "value 必须是整数"}, status=400)
        storage_dir = _resolve_storage_dir()
        saved = set_max_backups(storage_dir, value)
        return web.json_response({"success": True, "maxBackups": saved})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)


@server.PromptServer.instance.routes.post("/prompt_gallery/settings/cleanup_ghost_images")
async def cleanup_ghost_image_mappings(request):
    """清理图片文件已不存在的本地图片映射。"""
    try:
        import folder_paths

        output_dir = Path(folder_paths.get_output_directory())
        _, mapping_storage, _ = get_storage()
        result = await asyncio.to_thread(
            mapping_storage.cleanup_missing_local_mappings, output_dir
        )
        return web.json_response({"success": True, **result})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)


@server.PromptServer.instance.routes.post("/prompt_gallery/settings/backfill_covers")
async def backfill_covers(request):
    """扫描所有图片映射，为没有封面的 Prompt 补封面。"""
    try:
        import folder_paths

        output_dir = Path(folder_paths.get_output_directory())
        prompt_storage, mapping_storage, _ = get_storage()
        result = await asyncio.to_thread(
            backfill_prompt_covers, prompt_storage, mapping_storage, output_dir
        )
        return web.json_response({"success": True, **result})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)


@server.PromptServer.instance.routes.post("/prompt_gallery/settings/backups/{name}/apply")
async def apply_backup(request):
    try:
        name = request.match_info["name"]
        # 防路径穿越：备份名不允许包含路径成分
        if "/" in name or "\\" in name or ".." in name:
            return web.json_response({"error": "非法的备份名称"}, status=400)

        storage_dir = _resolve_storage_dir()
        backup_dir = storage_dir / name

        if not backup_dir.is_dir() or not name.startswith("backup_"):
            return web.json_response({"error": "备份不存在"}, status=404)

        # 二次校验：备份目录必须直接位于存储目录之下
        if backup_dir.resolve().parent != storage_dir.resolve():
            return web.json_response({"error": "非法的备份名称"}, status=400)

        # 先创建安全备份
        max_bk = get_max_backups(storage_dir)
        bm = BackupManager(storage_dir, max_backups=max_bk)
        safety = bm.create_backup()

        result = await asyncio.to_thread(bm.apply_backup, backup_dir)

        clear_all_caches()

        response = {
            "success": True,
            "mode": result.get("mode"),
            "safety_backup": safety.name if safety else None,
        }
        report = result.get("report") or {}
        if report.get("counts"):
            response["imported"] = report["counts"]
        return web.json_response(response)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return web.json_response({"error": str(e)}, status=500)


_FAQ_PATH = Path(__file__).parent.parent / "web" / "faq.json"


@server.PromptServer.instance.routes.get("/prompt_gallery/faq")
async def get_faq(request):
    try:
        if not _FAQ_PATH.exists():
            return web.json_response({"success": True, "items": []})
        with open(_FAQ_PATH, 'r', encoding='utf-8') as f:
            items = json.load(f)
        return web.json_response({"success": True, "items": items})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)
