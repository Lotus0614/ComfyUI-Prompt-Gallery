# AGENTS.md

Development notes for Prompt Gallery, a ComfyUI custom node extension for organizing reusable prompts, selecting them in workflows, saving generated images, and browsing image history.

## Architecture

The active domain model has three primary entities:

- Category: hierarchical organization.
- Prompt: identified by `(categoryId, value)`.
- Image mapping: image path plus `promptString` and generation metadata.

There is no persisted Image-to-Prompt ID relation. Prompt images are derived at query time with a case-insensitive substring check:

```python
prompt.value.lower() in image.promptString.lower()
```

`coverImageId` is a persisted display optimization. It does not establish image ownership.

## Backend

### Nodes

`nodes.py` defines:

- `PromptGallery`: legacy utility node; the gallery is normally opened with the floating button.
- `PromptSelector`: selects direct Prompt entries or categories, applies partition formatting, random/cycle modes, and weights.
- `SaveToGallery`: writes PNG files synchronously, then registers image mappings and fills empty Prompt covers in a daemon thread; the optional `auto_fill_cover` widget (default on) turns Prompt matching off while keeping the mapping write.
- `SavePrompt`: creates Prompt entries from workflow text.
- `ReadPromptFromCategory`: reads Prompt values from a category.

`SaveToGallery.prompt_string` is required. The node does not consume `PromptSelector.metadata_json`.

### Storage

All active data lives in one SQLite database, `prompt_gallery.db` (WAL mode), in the storage directory. `storage.get_storage()` returns:

```python
(PromptStorage, ImageMappingStorage, CategoryStorage)
```

| Module | Table(s) | Responsibility |
| --- | --- | --- |
| `storage/_db.py` | - | connection registry, schema, meta helpers |
| `storage/prompt.py` | `prompts` | Prompt CRUD and cover updates |
| `storage/image_mapping.py` | `images`, `images_fts` | image index, promptString matching, history grouping |
| `storage/category.py` | `categories` | category tree and CRUD |
| `storage/image_favorite.py` | `images.favorite` | favorites (orphan paths kept in `meta`) |
| `storage/custom_filter.py` | `custom_filters` | user-defined image filters |
| `storage/image_field.py` | `image_fields` | extracted image fields |

Key details:

- `images.prompt_string` is indexed with FTS5's trigram tokenizer (`images_fts`). Terms with 3+ characters use `MATCH`; shorter terms fall back to `LIKE`.
- Prompt search uses the same scheme: `prompts.search_text` (lowercased value/name/alias) is indexed by `prompts_fts`, so cross-category search in the gallery and prompt selector stays fast.
- Favorites are the indexed `images.favorite` column, not a separate table, so filtering works with pagination.
- `images.external` is a generated column derived from `source`, so excluding `comfy_output` imports stays index-backed.
- There is no shard/split-file routing anymore. `storage/_json_import.py` imports legacy JSON once, in a single transaction with a completion marker and count/character verification. Corrupt or truncated shards are salvaged object by object.
- JSON files are kept on disk as a cold backup after import, and remain the import/export format (`IMPORT_FORMAT.md`).

### Routes

| Module | Main responsibility |
| --- | --- |
| `routes/gallery.py` | Category-scoped Prompt and child-category listing |
| `routes/prompts.py` | Prompt CRUD, copy, search, batch resolve, detail image lookup |
| `routes/categories.py` | Category CRUD and movement |
| `routes/images.py` | Image registration, deletion, restore, metadata |
| `routes/history.py` | Grouped history query; SQL date fast path, summary and per-group paging |
| `routes/import_export.py` | ZIP and local image import/export |
| `routes/import_output.py` | SSE-based ComfyUI output indexing |
| `routes/batch.py` | Batch delete, move, and copy |
| `routes/settings.py` | Database info, backups, cleanup, cover backfill, FAQ |
| `routes/custom_filters.py` | User-defined image filters |
| `routes/image_fields.py` | Extracted image fields and grouping |

Shared SSE helpers are in `routes/_sse.py`; the frontend client is `web/services/sseClient.js`.

### Startup migrations

`storage/_resolve.py` first runs the legacy JSON migrations once (version marker), then `ensure_json_imported()` moves that data into SQLite. Migrations must be idempotent and must not perform full image scans during normal startup.

The JSON import is transactional: it reads the main files plus enabled shards (always including `comfy_output*.images.json`), merges duplicate Prompts while keeping a non-empty cover, writes a completion marker in the same transaction, and rolls back on failure. A failed import retries on the next start; a completed import is never repeated.

Backups copy the SQLite database with SQLite's backup API. Applying an old JSON-only backup copies those files back, reruns the JSON migrations, and rebuilds the database.

Cover backfill is manual from Settings because it scans normal image mappings. It uses `pyahocorasick` and does not overwrite existing covers.

## Frontend

The frontend uses Preact-compatible modules from `web/lib/`.

### Gallery

- `GalleryContext.js`: shared state and operations.
- `GalleryModal.js`: view routing and dialog composition.
- `GalleryGrid.js`: mixed Category and Prompt card list.
- `GalleryCard.js`: Prompt card.
- `CategoryCard.js`: Category card.
- `PromptDetailView.js`: lazy grouped image detail.
- `ImageGroupView.js`: grouped image list shared with history.
- `Lightbox.js`: image details, workflow copy, API prompt copy, and preview editing.

Gallery list responses contain persisted cover paths but not full image arrays. Prompt images load only when entering detail view.

### Prompt selector

`web/nodes/components/PromptSelectorWidget.js` renders the custom node UI.

Partition state is stored in the hidden `metadata` widget:

```javascript
{
  version: 1,
  partitions: [{
    id: 'partition-default',
    enabled: true,
    config: {
      format: '{content}',
      randomMode: false,
      randomCount: 3,
      cycleMode: false,
    },
    orderItems: [
      { type: 'prompt', key: 'categoryId:value' },
      { type: 'category', key: 'categoryId' },
    ],
  }],
  promptWeights: {},
  globalConfig: {},
}
```

Key modules:

- `usePromptSelector.js`: browsing, search, selection, hydration, cover cache.
- `usePartitionState.js`: partition/member state and ordering.
- `useNodeSync.js`: writes state back to ComfyUI widgets.
- `usePartitionPreview.js`: on-demand cover preview.

## Import formats

- v1: Prompt and images imported into the selected category.
- v2: Category tree, Prompt, and images.

See `IMPORT_FORMAT.md`. Legacy v2 fields outside the current schema are ignored. Imported images use `promptString`; old `prompts` or `promptNames` arrays are only a fallback source for constructing that string.

## Performance rules

- Never scan all images in gallery list APIs.
- Use SQL filtering and date grouping for history; only fall back to per-row Python grouping for custom group fields or custom filters.
- Do not send `promptString` in image list payloads; it is only needed for matching on the server.
- Do not block the event loop: run scans, imports, and cleanup via `asyncio.to_thread`.
- Prefer the FTS trigram index for searches of 3+ characters; short terms fall back to `LIKE`.
- Keep `promptString` matching out of synchronous PNG save latency.
- Use structured JSON handling rather than string rewriting.
- Do not restore `imageCount` as a maintained field.
- Do not introduce persisted Prompt IDs into image mappings.

## Validation

Run focused tests with:

```bash
python3 -m pytest -q
```

For Python syntax without writing project `__pycache__` files:

```bash
PYTHONPYCACHEPREFIX=/tmp/prompt-gallery-pycache python3 -m compileall -q nodes.py routes storage tests
```

JavaScript files are browser ES modules. Syntax checking must use module mode.
