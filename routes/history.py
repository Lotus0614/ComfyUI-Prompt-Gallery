"""
历史图片与分组图片 API
"""
import asyncio
import json
from aiohttp import web
import server
from ..storage import (
    get_storage,
    get_custom_filter_storage,
    get_image_field_storage,
)
from ._sandbox import compile_filter as _compile_custom_filter, compile_extract as _compile_extract


def _sort_groups(groups):
    """日期倒序，未分类固定放最后。"""
    groups.sort(key=lambda g: (g["date"] == "未分类", g["date"]), reverse=True)
    if groups and groups[0].get("date") == "未分类":
        groups.append(groups.pop(0))
    return groups


def _history_item(path, mapping_type, saved_at, size):
    return {
        "path": path,
        "type": mapping_type,
        "savedAt": saved_at,
        "mtime": saved_at,
        "size": size,
        "prompts": [],
    }


def _build_groups_sql(mapping_storage, prompt_filter, prompt_filters, search_query,
                      favorites_only, target_group, offset, limit, summary,
                      include_comfy_output):
    """builtin_date 的纯 SQL 快路径：分组、计数、翻页都在数据库里完成。"""
    prompt_terms = []
    if prompt_filter:
        prompt_terms.append(prompt_filter)
    prompt_terms.extend(prompt_filters or [])
    exclude_comfy = not include_comfy_output

    groups = {}
    total = 0
    if target_group is not None:
        # 单组请求不需要全部计数：只查这一组，省掉一次全表分组。
        info = mapping_storage.group_count_by_date(
            target_group, prompt_terms=prompt_terms, search=search_query,
            exclude_comfy_output=exclude_comfy, only_favorites=favorites_only,
        )
        total = info["count"]
        if info["count"] > 0:
            groups[target_group] = {
                "date": target_group,
                "timestamp": info["timestamp"],
                "images": [],
                "count": info["count"],
            }
            for row in mapping_storage.iter_date_group_items(
                    prompt_terms=prompt_terms, search=search_query,
                    exclude_comfy_output=exclude_comfy, only_favorites=favorites_only,
                    group_key=target_group, offset=offset, limit=limit):
                groups[target_group]["images"].append(_history_item(
                    row["path"], row["type"], row["savedAt"], row["size"]))
    else:
        counts = mapping_storage.group_counts_by_date(
            prompt_terms=prompt_terms, search=search_query,
            exclude_comfy_output=exclude_comfy, only_favorites=favorites_only,
        )
        for row in counts:
            groups[row["date"]] = {
                "date": row["date"],
                "timestamp": row["timestamp"],
                "images": [],
                "count": row["count"],
            }
            total += row["count"]
        if not summary:
            for row in mapping_storage.iter_date_group_items(
                    prompt_terms=prompt_terms, search=search_query,
                    exclude_comfy_output=exclude_comfy, only_favorites=favorites_only):
                group = groups.get(row["groupKey"])
                if group is not None:
                    group["images"].append(_history_item(
                        row["path"], row["type"], row["savedAt"], row["size"]))

    sorted_groups = _sort_groups(list(groups.values()))
    return {
        "success": True,
        "groups": sorted_groups,
        "totalImages": total,
        "dateList": [g["date"] for g in sorted_groups],
    }


def _build_groups(mapping_storage, prompt_filter, prompt_filters, search_query,
                  active_filters, group_extract_fn, favorites_only,
                  target_group, offset, limit, summary, include_comfy_output):
    """在工作线程里执行：过滤、分组、计数、按需物化图片。"""
    prompt_terms = []
    if prompt_filter:
        prompt_terms.append(prompt_filter)
    prompt_terms.extend(prompt_filters or [])

    groups = {}
    total = 0
    for mapping in mapping_storage.iter_mappings(
            prompt_terms=prompt_terms, search=search_query,
            exclude_comfy_output=not include_comfy_output,
            only_favorites=favorites_only):
        if active_filters:
            skip = False
            for af in active_filters:
                try:
                    if not af["fn"](mapping, af["value"]):
                        skip = True
                        break
                except Exception:
                    skip = True
                    break
            if skip:
                continue

        try:
            group_key = group_extract_fn(mapping) if group_extract_fn else "未分类"
            if group_key is None or group_key == "":
                group_key = "未分类"
            group_key = str(group_key)
        except Exception:
            group_key = "未分类"

        total += 1
        group = groups.get(group_key)
        if group is None:
            group = {"date": group_key, "timestamp": 0, "images": [], "count": 0}
            groups[group_key] = group
        group["count"] += 1
        saved_at = (mapping.get("fileInfo") or {}).get("createdAt") or 0
        if saved_at > group["timestamp"]:
            group["timestamp"] = saved_at

        if summary or (target_group is not None and group_key != target_group):
            continue

        if target_group is not None:
            index = group["count"] - 1
            if index < offset or index >= offset + limit:
                continue

        group["images"].append({
            "path": mapping.get("imagePath"),
            "type": mapping.get("type", "local"),
            "savedAt": saved_at,
            "mtime": saved_at,
            "size": (mapping.get("fileInfo") or {}).get("size", 0),
            "prompts": [],
        })
    sorted_groups = _sort_groups(list(groups.values()))
    return {
        "success": True,
        "groups": sorted_groups,
        "totalImages": total,
        "dateList": [g["date"] for g in sorted_groups],
    }


@server.PromptServer.instance.routes.get("/prompt_gallery/images_grouped")
async def get_images_grouped(request):
    """
    获取图片列表，按日期/字段分组。

    Query params:
      prompt / prompts_json: 按 prompt value 过滤（多个取交集）
      search: 按 promptString 内容搜索
      filters: 自定义筛查 JSON
      group_by: 分组字段 ID
      summary: 1 = 只返回分组和计数，不返回图片
      group: 只返回该分组的图片（配合 offset/limit 翻页）
      offset / limit: 分组内翻页（默认 0 / 200，最大 1000）
      favorites_only: 1 = 只看收藏
      include_comfy_output: 兼容旧参数，已无意义（所有来源统一在 SQLite 中）
    """
    try:
        prompt_filter = request.query.get("prompt", "").strip()
        prompts_param = request.query.get("prompts", "").strip()
        prompts_json_param = request.query.get("prompts_json", "").strip()
        search_query = request.query.get("search", "").strip()
        filters_param = request.query.get("filters", "").strip()
        group_by = request.query.get("group_by", "").strip() or "builtin_date"
        include_comfy_output = request.query.get("include_comfy_output", "").strip() == "1"
        summary = request.query.get("summary", "").strip() == "1"
        target_group = request.query.get("group")
        if target_group == "":
            target_group = None
        favorites_only = request.query.get("favorites_only", "").strip() == "1"
        try:
            offset = max(0, int(request.query.get("offset", "0")))
        except ValueError:
            offset = 0
        try:
            limit = max(1, min(1000, int(request.query.get("limit", "200"))))
        except ValueError:
            limit = 200

        # 多个 prompt 取交集。优先使用 JSON，避免 prompt value 中的逗号被拆坏。
        prompt_filters = None
        if prompts_json_param:
            try:
                parsed_prompts = json.loads(prompts_json_param)
                if isinstance(parsed_prompts, list):
                    prompt_filters = [str(p).strip() for p in parsed_prompts if str(p).strip()]
            except json.JSONDecodeError:
                prompt_filters = []
        elif prompts_param:
            prompt_filters = [p.strip() for p in prompts_param.split(",") if p.strip()]

        # 自定义筛查：解析 filters JSON 参数
        active_filters = []
        if filters_param:
            try:
                filters_list = json.loads(filters_param)
                if isinstance(filters_list, list) and filters_list:
                    filter_storage = get_custom_filter_storage()
                    for fi in filters_list:
                        flt = filter_storage.get_by_id(fi.get("id", ""))
                        if flt:
                            compiled_fn = _compile_custom_filter(flt["filterCode"])
                            if compiled_fn:
                                active_filters.append({
                                    "fn": compiled_fn,
                                    "value": fi.get("value", ""),
                                })
            except (json.JSONDecodeError, Exception):
                pass

        _, mapping_storage, _ = get_storage()

        # 预编译分组字段
        group_extract_fn = None
        field_storage = get_image_field_storage()
        group_field = field_storage.get_by_id(group_by)
        if group_field and group_field.get("groupable", False):
            extract_code = group_field.get("extractCode", "").strip()
            if extract_code:
                group_extract_fn = _compile_extract(extract_code)
        if not group_extract_fn:
            group_by = "builtin_date"
            fallback_field = field_storage.get_by_id(group_by)
            extract_code = (fallback_field or {}).get("extractCode", "").strip()
            if extract_code:
                group_extract_fn = _compile_extract(extract_code)

        if group_by == "builtin_date" and not active_filters:
            payload = await asyncio.to_thread(
                _build_groups_sql,
                mapping_storage, prompt_filter, prompt_filters, search_query,
                favorites_only, target_group, offset, limit, summary,
                include_comfy_output,
            )
        else:
            payload = await asyncio.to_thread(
                _build_groups,
                mapping_storage, prompt_filter, prompt_filters, search_query,
                active_filters, group_extract_fn, favorites_only,
                target_group, offset, limit, summary, include_comfy_output,
            )
        return web.json_response(
            payload,
            dumps=lambda d: json.dumps(d, ensure_ascii=False),
        )
    except Exception as e:
        import traceback
        traceback.print_exc()
        return web.json_response({"success": False, "error": str(e)}, status=500)
