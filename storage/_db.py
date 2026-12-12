"""
SQLite 基础层：连接管理、schema 与通用查询辅助。

一个存储目录对应一个 prompt_gallery.db（WAL 模式）。每个线程各持一个连接，
由各 Storage 自己的锁串行化访问；SQLite 本身负责跨线程/跨进程的锁。
"""
import json
import sqlite3
import threading
from pathlib import Path

DB_FILENAME = "prompt_gallery.db"
SCHEMA_VERSION = 1

_instances = {}
_instances_lock = threading.Lock()


class Database:
    """按路径共享的 SQLite 数据库句柄（线程内复用连接）。"""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._local = threading.local()
        self._lock = threading.Lock()
        self._connections = []

    # ---------- connection ----------
    def connect(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            return conn

        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.path), timeout=30, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA foreign_keys=OFF")
        self._local.conn = conn
        with self._lock:
            self._connections.append(conn)
        return conn

    def close_current_thread(self):
        conn = getattr(self._local, "conn", None)
        if conn is None:
            return
        with self._lock:
            if conn in self._connections:
                self._connections.remove(conn)
        conn.close()
        self._local.conn = None

    def close_all(self):
        with self._lock:
            connections = list(self._connections)
            self._connections = []
        for conn in connections:
            try:
                conn.close()
            except Exception:
                pass
        self._local.conn = None

    # ---------- transactions ----------
    def transaction(self):
        """返回一个使用当前线程连接的 `with` 事务上下文。"""
        return self.connect()

    # ---------- meta ----------
    def get_meta(self, key: str, default=None):
        row = self.connect().execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        if row is None:
            return default
        value = row["value"]
        try:
            return json.loads(value)
        except (TypeError, ValueError):
            return value

    def set_meta(self, key: str, value):
        if not isinstance(value, str):
            value = json.dumps(value, ensure_ascii=False)
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )


def get_database(path: Path) -> Database:
    key = str(Path(path).resolve())
    with _instances_lock:
        db = _instances.get(key)
        if db is None:
            db = Database(Path(path))
            _instances[key] = db
        return db


def reset_databases():
    """测试/恢复备份后使用：关闭并丢弃所有数据库句柄。"""
    with _instances_lock:
        databases = list(_instances.values())
        _instances.clear()
    for db in databases:
        db.close_all()


_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS categories (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    parent_id TEXT,
    order_index INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL DEFAULT 0,
    metadata TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_categories_parent ON categories(parent_id, order_index);

CREATE TABLE IF NOT EXISTS prompts (
    id INTEGER PRIMARY KEY,
    category_id TEXT NOT NULL,
    value TEXT NOT NULL,
    name TEXT,
    alias TEXT NOT NULL DEFAULT '',
    cover_image_id TEXT,
    created_at INTEGER NOT NULL DEFAULT 0,
    metadata TEXT NOT NULL DEFAULT '{}',
    search_text TEXT NOT NULL DEFAULT '',
    UNIQUE(category_id, value)
);
CREATE INDEX IF NOT EXISTS idx_prompts_category ON prompts(category_id, value);

CREATE VIRTUAL TABLE IF NOT EXISTS prompts_fts USING fts5(
    search_text,
    content='prompts',
    content_rowid='id',
    tokenize=trigram
);

CREATE TRIGGER IF NOT EXISTS prompts_fts_ai AFTER INSERT ON prompts BEGIN
    INSERT INTO prompts_fts(rowid, search_text) VALUES (new.id, new.search_text);
END;
CREATE TRIGGER IF NOT EXISTS prompts_fts_ad AFTER DELETE ON prompts BEGIN
    INSERT INTO prompts_fts(prompts_fts, rowid, search_text) VALUES ('delete', old.id, old.search_text);
END;
CREATE TRIGGER IF NOT EXISTS prompts_fts_au AFTER UPDATE OF search_text ON prompts BEGIN
    INSERT INTO prompts_fts(prompts_fts, rowid, search_text) VALUES ('delete', old.id, old.search_text);
    INSERT INTO prompts_fts(rowid, search_text) VALUES (new.id, new.search_text);
END;

CREATE TABLE IF NOT EXISTS images (
    id INTEGER PRIMARY KEY,
    path TEXT NOT NULL,
    type TEXT NOT NULL DEFAULT 'local',
    created_at INTEGER NOT NULL DEFAULT 0,
    size INTEGER NOT NULL DEFAULT 0,
    width INTEGER,
    height INTEGER,
    prompt_string TEXT NOT NULL DEFAULT '',
    generate_prompt TEXT,
    file_info TEXT NOT NULL DEFAULT '{}',
    source TEXT,
    favorite INTEGER NOT NULL DEFAULT 0,
    external INTEGER GENERATED ALWAYS AS (COALESCE(source,'') LIKE 'comfy_output%') VIRTUAL
);
CREATE INDEX IF NOT EXISTS idx_images_path ON images(path);
CREATE INDEX IF NOT EXISTS idx_images_created ON images(created_at);

CREATE VIRTUAL TABLE IF NOT EXISTS images_fts USING fts5(
    prompt_string,
    content='images',
    content_rowid='id',
    tokenize=trigram
);

CREATE TRIGGER IF NOT EXISTS images_fts_ai AFTER INSERT ON images BEGIN
    INSERT INTO images_fts(rowid, prompt_string) VALUES (new.id, new.prompt_string);
END;
CREATE TRIGGER IF NOT EXISTS images_fts_ad AFTER DELETE ON images BEGIN
    INSERT INTO images_fts(images_fts, rowid, prompt_string) VALUES ('delete', old.id, old.prompt_string);
END;
CREATE TRIGGER IF NOT EXISTS images_fts_au AFTER UPDATE OF prompt_string ON images BEGIN
    INSERT INTO images_fts(images_fts, rowid, prompt_string) VALUES ('delete', old.id, old.prompt_string);
    INSERT INTO images_fts(rowid, prompt_string) VALUES (new.id, new.prompt_string);
END;

CREATE TABLE IF NOT EXISTS custom_filters (
    id TEXT PRIMARY KEY,
    sort_order INTEGER NOT NULL DEFAULT 0,
    data TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS image_fields (
    id TEXT PRIMARY KEY,
    sort_order INTEGER NOT NULL DEFAULT 0,
    data TEXT NOT NULL
);
"""


def ensure_schema(db: Database):
    conn = db.connect()
    with conn:
        # 旧库先补列，再执行含触发器的 schema，避免触发器引用不存在的列。
        if _table_exists(conn, "images"):
            _ensure_image_columns(conn)
        prompt_backfilled = False
        if _table_exists(conn, "prompts"):
            prompt_backfilled = _ensure_prompt_columns(conn)
        had_images_fts = _table_exists(conn, "images_fts")
        had_prompts_fts = _table_exists(conn, "prompts_fts")
        conn.executescript(_SCHEMA)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_images_favorite ON images(favorite) WHERE favorite=1")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_images_external ON images(external)")
        conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
    # 外部内容 FTS 表新建（或刚回填内容）时，从内容表重建索引。
    if not had_images_fts:
        _rebuild_fts(conn, "images_fts")
    if not had_prompts_fts or prompt_backfilled:
        _rebuild_fts(conn, "prompts_fts")


def _table_exists(conn, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def _rebuild_fts(conn, fts: str):
    try:
        with conn:
            conn.execute(f"INSERT INTO {fts}({fts}) VALUES('rebuild')")
    except sqlite3.Error as e:
        print(f"[PromptGallery-DB] FTS 重建失败 ({fts}): {e}")


def row_to_dict(row) -> dict:
    return dict(row) if row is not None else None


def _ensure_image_columns(conn):
    columns = {row[1] for row in conn.execute("PRAGMA table_xinfo(images)")}
    if "favorite" not in columns:
        conn.execute("ALTER TABLE images ADD COLUMN favorite INTEGER NOT NULL DEFAULT 0")
    if "external" not in columns:
        conn.execute(
            "ALTER TABLE images ADD COLUMN external INTEGER GENERATED ALWAYS AS "
            "(COALESCE(source,'') LIKE 'comfy_output%') VIRTUAL"
        )


def _ensure_prompt_columns(conn):
    columns = {row[1] for row in conn.execute("PRAGMA table_xinfo(prompts)")}
    if "search_text" not in columns:
        conn.execute("ALTER TABLE prompts ADD COLUMN search_text TEXT NOT NULL DEFAULT ''")
        rows = conn.execute("SELECT id, value, name, alias FROM prompts").fetchall()
        conn.executemany(
            "UPDATE prompts SET search_text=? WHERE id=?",
            [
                (prompt_search_text(row[1], row[2], row[3]), row[0])
                for row in rows
            ],
        )
        return True
    return False


def json_loads(value, default):
    if value is None or value == "":
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def json_dumps(value) -> str:
    return json.dumps(value if value is not None else {}, ensure_ascii=False)


def prompt_search_text(value, name, alias) -> str:
    """Prompt 搜索文本：value/name/alias 小写拼接，供 LIKE 全库搜索使用。"""
    parts = [str(p) for p in (value or "", name or "", alias or "") if p]
    return " ".join(parts).lower()
