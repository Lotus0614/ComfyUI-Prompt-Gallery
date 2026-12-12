from storage.image_favorite import ImageFavoriteStorage


def test_storage_starts_empty(tmp_path):
    storage = ImageFavoriteStorage(tmp_path)

    assert storage.get_all() == set()


def test_toggle_adds_then_removes_and_persists(tmp_path):
    storage = ImageFavoriteStorage(tmp_path)
    image_path = "prompt_gallery/a.png"

    assert storage.toggle(image_path) is True
    assert storage.get_all() == {image_path}

    reloaded = ImageFavoriteStorage(tmp_path)
    assert reloaded.is_favorite(image_path) is True

    assert reloaded.toggle(image_path) is False
    assert reloaded.get_all() == set()
    assert reloaded.is_favorite(image_path) is False


def test_remove_many_only_removes_existing_paths(tmp_path):
    storage = ImageFavoriteStorage(tmp_path)
    storage.toggle("prompt_gallery/a.png")
    storage.toggle("prompt_gallery/b.png")

    removed = storage.remove_many(["prompt_gallery/a.png", "prompt_gallery/missing.png"])

    assert removed == 1
    assert storage.get_all() == {"prompt_gallery/b.png"}
    assert storage.remove_many([]) == 0


def test_empty_path_is_rejected_and_not_stored(tmp_path):
    storage = ImageFavoriteStorage(tmp_path)

    assert storage.is_favorite("") is False
    try:
        storage.toggle("")
    except ValueError:
        pass
    else:
        raise AssertionError("toggle('') should raise ValueError")
    assert storage.get_all() == set()


def test_duplicate_entries_are_impossible(tmp_path):
    storage = ImageFavoriteStorage(tmp_path)
    storage.toggle("prompt_gallery/a.png")
    storage.toggle("prompt_gallery/a.png")
    storage.toggle("prompt_gallery/a.png")

    assert storage.get_all() == {"prompt_gallery/a.png"}
    assert storage.toggle("prompt_gallery/a.png") is False
    assert storage.get_all() == set()


def test_favorites_are_stored_on_image_rows_and_filterable(tmp_path):
    from storage.image_mapping import ImageMappingStorage

    mapping_storage = ImageMappingStorage(tmp_path)
    mapping_storage.add_mapping("prompt_gallery/a.png", prompt_string="alpha")
    mapping_storage.add_mapping("prompt_gallery/b.png", prompt_string="beta")

    favorites = ImageFavoriteStorage(tmp_path)
    assert favorites.toggle("prompt_gallery/a.png") is True

    assert [m["imagePath"] for m in mapping_storage.iter_mappings(only_favorites=True)] == [
        "prompt_gallery/a.png",
    ]

    mapping_storage.delete_mappings_by_images(["prompt_gallery/a.png"])
    assert favorites.get_all() == set()
