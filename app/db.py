"""数据库连接管理。

用模块级单例是为了让 FastAPI 的依赖注入和 worker 进程共用同一套配置，
同时方便测试里换成临时 SQLite 文件。
"""

import threading
from contextlib import contextmanager
from typing import Iterator

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker


class Base(DeclarativeBase):
    pass


_lock = threading.Lock()
_engine: Engine | None = None
_session_factory: sessionmaker[Session] | None = None


def _tune_sqlite(engine: Engine) -> None:
    """SQLite 默认配置扛不住并发写，压测时会出现 database is locked。

    三个 PRAGMA：
      journal_mode=WAL  读写不互斥，进程内并发大幅提升
      synchronous=NORMAL WAL 下足够安全，比 FULL 快很多
      busy_timeout=30000 遇到锁时等 30 秒而不是立刻报错
    """

    @event.listens_for(engine, "connect")
    def _set_pragmas(dbapi_connection, _connection_record) -> None:
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.execute("PRAGMA busy_timeout=30000")
        finally:
            cursor.close()


def configure(database_url: str) -> Engine:
    """初始化（或重置）数据库连接。测试里每个用例调一次。"""
    global _engine, _session_factory
    is_sqlite = database_url.startswith("sqlite")
    with _lock:
        if _engine is not None:
            _engine.dispose()
        connect_args = (
            # timeout: 等锁的超时（秒），和 PRAGMA busy_timeout 一起兜底
            {"check_same_thread": False, "timeout": 30}
            if is_sqlite
            else {}
        )
        engine = create_engine(
            database_url,
            connect_args=connect_args,
            pool_pre_ping=True,
            future=True,
        )
        if is_sqlite:
            _tune_sqlite(engine)
        _engine = engine
        _session_factory = sessionmaker(bind=engine, expire_on_commit=False)
        return engine


def get_engine() -> Engine:
    if _engine is None:
        raise RuntimeError("数据库尚未初始化，请先调用 db.configure(...)")
    return _engine


def get_session_factory() -> sessionmaker[Session]:
    if _session_factory is None:
        raise RuntimeError("数据库尚未初始化，请先调用 db.configure(...)")
    return _session_factory


def create_all() -> None:
    # 先 import models，保证表都注册到 Base.metadata 上
    from app import models  # noqa: F401

    Base.metadata.create_all(get_engine())


@contextmanager
def session_scope() -> Iterator[Session]:
    """一次性事务：正常提交，异常回滚，最后一定关闭。"""
    session = get_session_factory()()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def get_db() -> Iterator[Session]:
    """FastAPI 依赖：每个请求一个 session。"""
    with session_scope() as session:
        yield session
