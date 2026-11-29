import os

from sqlalchemy import create_engine

from .models import dossier_metadata

_DEFAULT_PATH = os.environ.get(
    "DOSSIER_DB_PATH", "/tmp/dossier_reconciliation.sqlite3")

# 调用方可用 set_engine 注入内存库做测试；默认落本地文件，进程重启可恢复。
engine = create_engine(
    f"sqlite:///{_DEFAULT_PATH}",
    connect_args={"check_same_thread": False},
)


def init_db(storage_engine=None) -> None:
    target = storage_engine or engine
    dossier_metadata.create_all(target)
