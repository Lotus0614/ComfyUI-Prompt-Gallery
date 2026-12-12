import json
import sys
from types import SimpleNamespace

import pytest

import storage._resolve as storage_resolve
import storage._json_import as json_import
from storage._db import get_database
from storage._json_import import import_json_to_sqlite
from storage.category import CategoryStorage
from storage._resolve import _run_startup_migrations
from storage.image_mapping import ImageMappingStorage
from storage.import_cover import apply_import_covers
from storage.migration import (
    backfill_prompt_covers,
    migrate_combinations_to_prompts,
    migrate_prompt_string_image_index,
)
from storage.prompt import PromptStorage


def write_json(path, data):
    path.write_text(json.dumps(data), encoding="utf-8")


def configure_storage_locations(tmp_path, monkeypatch):
    plugin_dir = tmp_path / "plugin"
    (plugin_dir / "storage").mkdir(parents=True)
    user_dir = tmp_path / "user"
    monkeypatch.setattr(storage_resolve, "__file__", str(plugin_dir / "storage" / "_resolve.py"))
    monkeypatch.setitem(
        sys.modules,
        "folder_paths",
        SimpleNamespace(get_user_directory=lambda: str(user_dir)),
    )
    return plugin_dir, user_dir / "default" / "prompt_gallery"


# ---------- 存储目录解析（旧 JSON 兼容） ----------

def test_resolve_storage_keeps_new_dir_with_only_legacy_main_groups(tmp_path, monkeypatch):
    plugin_dir, new_storage_dir = configure_storage_locations(tmp_path, monkeypatch)
    write_json(plugin_dir / "prompts.json", {"prompts": [{"value": "old-plugin"}]})
    new_storage_dir.mkdir(parents=True)
    write_json(new_storage_dir / "combinations.json", {"combinations": [{"outputContent": "new-user"}]})

    assert storage_resolve._resolve_storage_dir() == new_storage_dir
    assert not (new_storage_dir / "prompts.json").exists()


def test_resolve_storage_copies_legacy_group_shards_and_config(tmp_path, monkeypatch):
    plugin_dir, new_storage_dir = configure_storage_locations(tmp_path, monkeypatch)
    write_json(plugin_dir / "legacy.combinations.json", {"combinations": [{"outputContent": "legacy"}]})
    write_json(plugin_dir / "storage_config.json", {"disabled_files": ["legacy.combinations.json"]})

    assert storage_resolve._resolve_storage_dir() == new_storage_dir
    assert (new_storage_dir / "legacy.combinations.json").exists()
    assert json.loads((new_storage_dir / "storage_config.json").read_text(encoding="utf-8")) == {
        "disabled_files": ["legacy.combinations.json"],
    }


# ---------- JSON → SQLite 迁移 ----------

def test_json_import_reads_enabled_shards_and_keeps_comfy_output(tmp_path):
    write_json(tmp_path / "prompts.json", {
        "prompts": [{"value": "root-a", "name": "Root A", "categoryId": "root"}],
    })
    write_json(tmp_path / "extra.prompts.json", {
        "prompts": [{"value": "cat-a", "name": "Cat A", "categoryId": "cat-1"}],
    })
    write_json(tmp_path / "skip.prompts.json", {
        "prompts": [{"value": "skip-a", "name": "Skip A", "categoryId": "cat-1"}],
    })
    write_json(tmp_path / "storage_config.json", {"disabled_files": ["skip.prompts.json"]})
    write_json(tmp_path / "images.json", {
        "mappings": [{"imagePath": "prompt_gallery/a.png", "promptString": "a"}],
    })
    write_json(tmp_path / "comfy_output.images.json", {
        "mappings": [{"imagePath": "comfy/b.png", "promptString": "b"}],
    })

    report = import_json_to_sqlite(tmp_path)

    assert report["counts"]["images"] == 2
    storage = PromptStorage(tmp_path)
    assert [p["value"] for p in storage.get_all_prompts()] == ["root-a", "cat-a"]
    assert [p["value"] for p in storage.get_prompts_by_category("cat-1")] == ["cat-a"]
    assert ImageMappingStorage(tmp_path).get_all_image_paths() == {
        "prompt_gallery/a.png", "comfy/b.png",
    }


def test_json_import_merges_duplicate_prompts_and_keeps_cover(tmp_path):
    write_json(tmp_path / "prompts.json", {
        "prompts": [{"value": "alpha", "name": "First", "categoryId": "root",
                     "coverImageId": None, "metadata": {"a": 1}}],
    })
    write_json(tmp_path / "extra.prompts.json", {
        "prompts": [{"value": "alpha", "name": "Second", "categoryId": "root",
                     "coverImageId": "cover.png", "metadata": {"b": 2}}],
    })

    import_json_to_sqlite(tmp_path)

    prompts = PromptStorage(tmp_path).get_all_prompts()
    assert len(prompts) == 1
    assert prompts[0]["name"] == "Second"
    assert prompts[0]["coverImageId"] == "cover.png"


def test_json_import_is_idempotent(tmp_path):
    write_json(tmp_path / "images.json", {
        "mappings": [{"imagePath": "a.png", "promptString": "a"}],
    })
    import_json_to_sqlite(tmp_path)
    prompts = PromptStorage(tmp_path)
    prompts.add_prompt("kept")

    second = import_json_to_sqlite(tmp_path)

    assert second["skipped"] is True
    assert prompts.get_prompt("root", "kept") is not None
    assert len(ImageMappingStorage(tmp_path).get_all_mappings()) == 1


def test_force_import_rebuilds_from_json(tmp_path):
    write_json(tmp_path / "images.json", {
        "mappings": [{"imagePath": "a.png", "promptString": "a"}],
    })
    import_json_to_sqlite(tmp_path)
    PromptStorage(tmp_path).add_prompt("temporary")

    report = import_json_to_sqlite(tmp_path, force=True)

    assert report["counts"]["images"] == 1
    assert PromptStorage(tmp_path).get_prompt("root", "temporary") is None
    assert len(ImageMappingStorage(tmp_path).get_all_mappings()) == 1


def test_failed_import_rolls_back_and_leaves_no_marker(tmp_path, monkeypatch):
    write_json(tmp_path / "images.json", {
        "mappings": [{"imagePath": "a.png", "promptString": "a"}],
    })

    def boom(_conn):
        raise RuntimeError("boom")

    monkeypatch.setattr(json_import, "_counts_with_conn", boom)

    with pytest.raises(RuntimeError, match="boom"):
        import_json_to_sqlite(tmp_path)

    db = get_database(tmp_path / "prompt_gallery.db")
    assert db.get_meta("json_import_complete") is None
    assert ImageMappingStorage(tmp_path).get_all_mappings() == []


# ---------- SQLite 存储行为 ----------

def test_prompt_category_index_after_write(tmp_path):
    storage = PromptStorage(tmp_path)

    assert storage.get_prompts_by_category("root") == []

    storage.add_prompt("new-value", category_id="root")

    assert [p["value"] for p in storage.get_prompts_by_category("root")] == ["new-value"]


def test_category_indexes_after_write(tmp_path):
    categories = CategoryStorage(tmp_path)
    child = categories.add_category("Child", parent_id="root")

    assert categories.get_category_by_id(child["id"])["name"] == "Child"
    assert [c["id"] for c in categories.get_children("root")] == [child["id"]]


def test_get_descendant_ids_includes_all_nested_categories(tmp_path):
    categories = CategoryStorage(tmp_path)
    parent = categories.add_category("Parent", parent_id="root")
    child = categories.add_category("Child", parent_id=parent["id"])
    grandchild = categories.add_category("Grandchild", parent_id=child["id"])

    assert categories.get_descendant_ids(parent["id"]) == [
        parent["id"], child["id"], grandchild["id"],
    ]


def test_deleting_last_prompt_leaves_empty_storage(tmp_path):
    prompts = PromptStorage(tmp_path)
    prompts.add_prompt("only-prompt", category_id="root")

    assert prompts.delete_prompt("root", "only-prompt") is True

    assert prompts.get_all_prompts() == []


def test_image_mapping_prompt_index_after_write(tmp_path):
    storage = ImageMappingStorage(tmp_path)

    assert storage.get_mappings_by_prompt("a") == []

    storage.add_mapping("one.png", ["a", "b"])
    storage.add_mapping("two.png", ["b"])

    assert [m["imagePath"] for m in storage.get_mappings_by_prompt("a")] == ["one.png"]
    prompt_index = storage.build_prompt_index_for_values(["b"])
    assert [m["imagePath"] for m in prompt_index["b"]] == ["one.png", "two.png"]


def test_image_mapping_short_query_falls_back_to_like(tmp_path):
    storage = ImageMappingStorage(tmp_path)
    storage.add_mapping("one.png", prompt_string="Alpha, beta")
    storage.add_mapping("two.png", prompt_string="gamma")

    assert [m["imagePath"] for m in storage.get_mappings_by_prompt("al")] == ["one.png"]
    assert [m["imagePath"] for m in storage.get_mappings_by_prompt("ALP")] == ["one.png"]


def test_prompt_search_spans_categories_and_reports_total(tmp_path):
    prompts = PromptStorage(tmp_path)
    prompts.add_prompt("cat", name="Watercolor Cat", category_id="root")
    prompts.add_prompt("cat", name="Ink Cat", category_id="cat-1")
    prompts.add_prompt("dog", name="Dog", category_id="cat-1")

    results, total = prompts.search_prompts("cat", limit=1)

    assert total == 2
    assert len(results) == 1
    assert results[0]["categoryId"] == "root"

    prompts.update_prompt("root", "cat", name="Bird")
    assert prompts.search_prompts("watercolor")[1] == 0


def test_json_import_populates_prompt_search_text(tmp_path):
    write_json(tmp_path / "prompts.json", {
        "prompts": [{"value": "cat", "name": "Watercolor Cat", "categoryId": "root"}],
    })
    import_json_to_sqlite(tmp_path)

    results, total = PromptStorage(tmp_path).search_prompts("watercolor")

    assert total == 1
    assert results[0]["value"] == "cat"


def test_prompt_fts_is_rebuilt_for_existing_database(tmp_path):
    storage = PromptStorage(tmp_path)
    storage.add_prompt("watercolor cat", category_id="root")

    # 模拟旧库：FTS 索引缺失，但内容表仍有数据
    conn = storage._db.connect()
    with conn:
        conn.execute("DROP TABLE prompts_fts")

    rebuilt = PromptStorage(tmp_path)
    results, total = rebuilt.search_prompts("watercolor")

    assert total == 1
    assert results[0]["value"] == "watercolor cat"


def test_cleanup_missing_local_image_mappings_preserves_existing_remote(tmp_path):
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    (output_dir / "prompt_gallery").mkdir()
    (output_dir / "prompt_gallery" / "kept.png").write_bytes(b"ok")
    (output_dir / "prompt_gallery" / "shard-kept.png").write_bytes(b"ok")

    write_json(tmp_path / "images.json", {
        "mappings": [
            {"imagePath": "prompt_gallery/kept.png", "type": "local"},
            {"imagePath": "prompt_gallery/missing.png", "type": "local"},
            {"imagePath": "https://example.com/remote.png", "type": "remote"},
        ],
    })
    write_json(tmp_path / "extra.images.json", {
        "mappings": [
            {"imagePath": "prompt_gallery/shard-kept.png", "type": "local"},
            {"imagePath": "prompt_gallery/shard-missing.png", "type": "local"},
        ],
    })
    import_json_to_sqlite(tmp_path)

    storage = ImageMappingStorage(tmp_path)
    result = storage.cleanup_missing_local_mappings(output_dir)

    assert result["removed"] == 2
    assert result["scanned"] == 4
    assert result["bySource"] == {"images.json": 1, "extra.images.json": 1}
    assert [m["imagePath"] for m in storage.get_all_mappings()] == [
        "prompt_gallery/kept.png",
        "https://example.com/remote.png",
        "prompt_gallery/shard-kept.png",
    ]


def test_batch_move_updates_prompts_and_categories(tmp_path):
    prompts = PromptStorage(tmp_path)
    prompts.add_prompt("a", category_id="root")
    prompts.add_prompt("b", category_id="root")
    moved_prompts = prompts.batch_move([("root", "a"), ("root", "b")], "cat-2")
    assert [p["value"] for p in moved_prompts] == ["a", "b"]
    assert prompts.get_prompts_by_category("root") == []
    assert [p["value"] for p in prompts.get_prompts_by_category("cat-2")] == ["a", "b"]

    categories = CategoryStorage(tmp_path)
    child = categories.add_category("Move Me", parent_id="root")
    categories.batch_move([{"id": child["id"], "parentId": None}])
    assert categories.get_category_by_id(child["id"])["parentId"] is None
    assert child["id"] not in [c["id"] for c in categories.get_children("root")]


# ---------- 旧 JSON 迁移函数（导入 SQLite 之前运行） ----------

def test_prompt_string_migration_removes_old_mapping_fields_and_keeps_prompt_data(tmp_path):
    write_json(tmp_path / "images.json", {
        "mappings": [
            {"imagePath": "one.png", "prompts": ["alpha", "beta"]},
            {"imagePath": "two.png", "promptIds": ["legacy-id"]},
            {"imagePath": "three.png", "promptString": "kept", "prompts": ["ignored"]},
        ],
    })
    write_json(tmp_path / "prompts.json", {
        "prompts": [
            {"value": "alpha", "imageCount": 10},
        ],
    })

    result = migrate_prompt_string_image_index(tmp_path)

    assert result["success"] is True
    migrated_images = json.loads((tmp_path / "images.json").read_text(encoding="utf-8"))["mappings"]
    assert migrated_images == [
        {"imagePath": "one.png", "promptString": "alpha, beta"},
        {"imagePath": "two.png", "promptString": "legacy-id"},
        {"imagePath": "three.png", "promptString": "kept"},
    ]
    migrated_prompts = json.loads((tmp_path / "prompts.json").read_text(encoding="utf-8"))["prompts"]
    assert migrated_prompts == [{"value": "alpha", "imageCount": 10}]


def test_apply_import_covers_updates_prompts_without_global_scan(tmp_path):
    prompt_storage = PromptStorage(tmp_path)
    prompt_storage.add_prompt("alpha", category_id="root")
    prompt_storage.add_prompt("beta", category_id="root")
    prompt_storage.add_prompt("manual", category_id="root")
    prompt_storage.update_prompt("root", "manual", coverImageId="manual.png")

    prompt_specs = [
        {"categoryId": "root", "value": "alpha"},
        {"categoryId": "root", "value": "beta"},
        {"categoryId": "root", "value": "manual"},
    ]
    mapping_specs = [
        {"image_path": "old.png", "prompt_string": "alpha", "file_info": {"createdAt": 100}},
        {"image_path": "new.png", "prompt_string": "alpha, beta", "file_info": {"createdAt": 200}},
        {"image_path": "manual-new.png", "prompt_string": "manual", "file_info": {"createdAt": 300}},
    ]

    result = apply_import_covers(prompt_storage, prompt_specs, mapping_specs)

    assert result == {"prompts": 2}
    assert prompt_storage.get_prompt("root", "alpha")["coverImageId"] == "new.png"
    assert prompt_storage.get_prompt("root", "beta")["coverImageId"] == "new.png"
    assert prompt_storage.get_prompt("root", "manual")["coverImageId"] == "manual.png"


def test_backfill_prompt_covers_uses_latest_matching_image(tmp_path):
    pytest.importorskip("ahocorasick")

    prompt_storage = PromptStorage(tmp_path)
    prompt_storage.add_prompt("alpha", category_id="root")
    prompt_storage.add_prompt("beta", category_id="root")
    prompt_storage.add_prompt("missing", category_id="root")

    mapping_storage = ImageMappingStorage(tmp_path)
    mapping_storage.add_mapping("old.png", prompt_string="alpha", file_info={"createdAt": 100})
    mapping_storage.add_mapping("new.png", prompt_string="alpha, beta", file_info={"createdAt": 200})
    mapping_storage.add_mapping("other.png", prompt_string="gamma", file_info={"createdAt": 300})

    result = backfill_prompt_covers(prompt_storage, mapping_storage)

    assert result["prompts"] == 2
    assert prompt_storage.get_prompt("root", "alpha")["coverImageId"] == "new.png"
    assert prompt_storage.get_prompt("root", "beta")["coverImageId"] == "new.png"
    assert prompt_storage.get_prompt("root", "missing")["coverImageId"] is None


def test_combination_migration_converts_and_merges_prompts(tmp_path):
    write_json(tmp_path / "prompts.json", {
        "prompts": [
            {"value": "@alpha,@beta", "name": "Existing", "categoryId": "root", "coverImageId": None},
        ],
    })
    write_json(tmp_path / "combinations.json", {
        "combinations": [
            {
                "id": "merge",
                "name": "Merged Combo",
                "categoryId": "root",
                "prompts": ["alpha", "beta"],
                "outputContent": "@alpha,@beta",
                "coverImageId": "merged.png",
            },
            {
                "id": "new",
                "name": "New Combo",
                "categoryId": "cat-1",
                "prompts": ["alpha", "beta"],
                "outputContent": "custom output",
                "coverImageId": "artist_gallery/new.png",
                "createdAt": 123,
                "metadata": {"pinned": True},
            },
            {
                "id": "fallback",
                "name": "Fallback Combo",
                "categoryId": "root",
                "prompts": ["one", None, "", "two"],
                "outputContent": "",
            },
        ],
    })

    result = migrate_combinations_to_prompts(tmp_path)

    assert result == {"success": True, "created": 2, "merged": 1, "skipped": 0, "files": 1}
    assert not (tmp_path / "combinations.json").exists()
    prompts = json.loads((tmp_path / "prompts.json").read_text(encoding="utf-8"))["prompts"]
    assert prompts[0]["name"] == "Existing"
    assert prompts[0]["coverImageId"] == "merged.png"
    assert prompts[1] == {
        "value": "custom output",
        "name": "New Combo",
        "alias": "",
        "categoryId": "cat-1",
        "coverImageId": "prompt_gallery/new.png",
        "createdAt": 123,
        "metadata": {"pinned": True},
    }
    assert prompts[2]["value"] == "one,two"
    assert migrate_combinations_to_prompts(tmp_path)["created"] == 0


def test_startup_migration_converts_artists_before_legacy_groups(tmp_path):
    write_json(tmp_path / "artists.json", {
        "artists": [
            {"name": "artist value", "displayName": "Artist Name", "categoryId": "root"},
        ],
    })
    write_json(tmp_path / "combinations.json", {
        "combinations": [
            {"name": "Group Name", "categoryId": "root", "outputContent": "group output"},
        ],
    })

    _run_startup_migrations(tmp_path)

    prompts = json.loads((tmp_path / "prompts.json").read_text(encoding="utf-8"))["prompts"]
    assert [(prompt["value"], prompt["name"]) for prompt in prompts] == [
        ("artist value", "Artist Name"),
        ("group output", "Group Name"),
    ]
    assert not (tmp_path / "artists.json").exists()
    assert not (tmp_path / "combinations.json").exists()


def test_startup_migration_does_not_mark_failed_return_as_complete(tmp_path, monkeypatch):
    monkeypatch.setattr(
        storage_resolve,
        "migrate_to_prompt_schema",
        lambda _storage_dir: {"success": False, "message": "expected failure"},
    )
    monkeypatch.setattr(storage_resolve, "migrate_image_schema", lambda _storage_dir: {"success": True})
    monkeypatch.setattr(
        storage_resolve,
        "migrate_prompt_string_image_index",
        lambda _storage_dir: {"success": True},
    )
    monkeypatch.setattr(
        storage_resolve,
        "migrate_combinations_to_prompts",
        lambda _storage_dir: {"success": True},
    )

    _run_startup_migrations(tmp_path)

    assert not (tmp_path / ".migration_version").exists()


def test_get_storage_imports_json_once_and_returns_singletons(tmp_path, monkeypatch):
    _plugin_dir, new_storage_dir = configure_storage_locations(tmp_path, monkeypatch)
    new_storage_dir.mkdir(parents=True)
    write_json(new_storage_dir / "prompts.json", {
        "prompts": [{"value": "p1", "categoryId": "root"}],
    })
    write_json(new_storage_dir / "images.json", {
        "mappings": [{"imagePath": "a.png", "promptString": "p1"}],
    })
    monkeypatch.setattr(storage_resolve, "_storage_instances", None)

    prompt_storage, mapping_storage, _category_storage = storage_resolve.get_storage()

    assert (new_storage_dir / "prompt_gallery.db").exists()
    assert prompt_storage.get_prompt("root", "p1") is not None
    assert len(mapping_storage.get_all_mappings()) == 1

    prompt_storage.add_prompt("p2")
    again = storage_resolve.get_storage()

    assert again[0] is prompt_storage
    assert again[0].get_prompt("root", "p2") is not None
    assert len(again[1].get_all_mappings()) == 1
