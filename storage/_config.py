"""
旧 JSON 存储配置读取（仅用于一次性迁移）。

分片禁用状态属于旧的分离存储机制；数据库迁移完成后不再使用。
"""
import json
from pathlib import Path


def get_storage_config_path(storage_dir: Path) -> Path:
    return Path(storage_dir) / "storage_config.json"


def get_disabled_files(storage_dir: Path) -> set:
    """读取已禁用的分片文件名集合，配置文件不存在或解析失败时返回空集合。"""
    config_path = get_storage_config_path(storage_dir)
    try:
        with open(config_path, 'r', encoding='utf-8') as f:
            data = json.load(f)
        return set(data.get("disabled_files", []))
    except Exception:
        return set()
