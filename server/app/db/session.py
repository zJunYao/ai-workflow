from contextlib import contextmanager

from sqlalchemy import URL, create_engine, event, text
from sqlalchemy.orm import sessionmaker

from .models import Base


class Database:
    def __init__(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.engine = create_engine(URL.create('sqlite', database=str(path)))

        @event.listens_for(self.engine, 'connect')
        def configure(connection, _):
            cursor = connection.cursor()
            try:
                cursor.execute('PRAGMA busy_timeout=5000')
                cursor.execute('PRAGMA foreign_keys=ON')
            finally:
                cursor.close()

        with self.engine.connect() as connection:
            if connection.exec_driver_sql('PRAGMA journal_mode=WAL').scalar() != 'wal':
                raise RuntimeError('SQLite 无法启用 WAL，请使用本地磁盘。')
        Base.metadata.create_all(self.engine)
        self.read = sessionmaker(self.engine, expire_on_commit=False)

    @contextmanager
    def write(self):
        # 序列化短事务中的审批、编辑、重跑与阶段切换。事务内不做网络 I/O。
        with self.read() as session:
            session.execute(text('BEGIN IMMEDIATE'))
            yield session
            session.commit()
