import json

from storage._json_import import import_json_to_sqlite
from storage.backup import BackupManager, get_max_backups, set_max_backups
from storage.prompt import PromptStorage


def write_json(path, data):
    path.write_text(json.dumps(data), encoding="utf-8")


def test_database_backup_roundtrip(tmp_path):
    write_json(tmp_path / "prompts.json", {
        "prompts": [{"value": "original", "categoryId": "root"}],
    })
    write_json(tmp_path / "images.json", {
        "mappings": [{"imagePath": "a.png", "promptString": "original"}],
    })
    import_json_to_sqlite(tmp_path)
    prompts = PromptStorage(tmp_path)
    prompts.add_prompt("before-backup")

    bm = BackupManager(tmp_path, max_backups=3)
    backup = bm.create_backup()

    assert backup is not None
    assert (backup / "prompt_gallery.db").exists()

    prompts.add_prompt("after-backup")
    assert prompts.get_prompt("root", "after-backup") is not None

    result = bm.apply_backup(backup)

    assert result["mode"] == "sqlite"
    assert prompts.get_prompt("root", "after-backup") is None
    assert prompts.get_prompt("root", "before-backup") is not None


def test_legacy_json_backup_restores_and_rebuilds_database(tmp_path):
    write_json(tmp_path / "prompts.json", {
        "prompts": [{"value": "original", "categoryId": "root"}],
    })
    import_json_to_sqlite(tmp_path)
    PromptStorage(tmp_path).add_prompt("added")

    legacy_backup = tmp_path / "backup_20200101_000000"
    legacy_backup.mkdir()
    write_json(legacy_backup / "prompts.json", {
        "prompts": [{"value": "restored", "categoryId": "root"}],
    })

    bm = BackupManager(tmp_path)
    result = bm.apply_backup(legacy_backup)

    assert result["mode"] == "json"
    values = [p["value"] for p in PromptStorage(tmp_path).get_all_prompts()]
    assert values == ["restored"]


def test_max_backups_is_stored_in_database_meta(tmp_path):
    import_json_to_sqlite(tmp_path)

    assert get_max_backups(tmp_path) == 3
    assert set_max_backups(tmp_path, 7) == 7
    assert get_max_backups(tmp_path) == 7
