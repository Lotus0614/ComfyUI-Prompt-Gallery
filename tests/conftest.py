import pytest

from storage._db import reset_databases


@pytest.fixture(autouse=True)
def _reset_database_singletons():
    """每个测试结束后关闭并丢弃 SQLite 连接，避免 tmp_path 实例泄漏。"""
    yield
    reset_databases()
