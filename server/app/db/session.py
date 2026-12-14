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
        with self.engine.begin() as connection:
            connection.exec_driver_sql('BEGIN IMMEDIATE')
            columns = {row[1] for row in connection.exec_driver_sql('PRAGMA table_info(merge_module_runs)')}
            for name, definition in {'rollback_rev': 'INTEGER', 'rolled_back_at': 'VARCHAR',
                                     'rolled_back_by': "VARCHAR NOT NULL DEFAULT ''"}.items():
                if name not in columns:
                    connection.exec_driver_sql(f'ALTER TABLE merge_module_runs ADD COLUMN {name} {definition}')
            batch_columns = {row[1] for row in connection.exec_driver_sql('PRAGMA table_info(release_batches)')}
            for name, definition in {
                'auto_package': 'BOOLEAN NOT NULL DEFAULT 0',
                'auto_translate': 'BOOLEAN NOT NULL DEFAULT 0',
                'auto_commit_text': 'BOOLEAN NOT NULL DEFAULT 0',
                'translate_types_json': "JSON NOT NULL DEFAULT '[]'",
            }.items():
                if name not in batch_columns:
                    connection.exec_driver_sql(f'ALTER TABLE release_batches ADD COLUMN {name} {definition}')
        self.read = sessionmaker(self.engine, expire_on_commit=False)

    @contextmanager
    def write(self):
        # 序列化短事务中的审批、编辑、重跑与阶段切换。事务内不做网络 I/O。
        with self.read() as session:
            session.execute(text('BEGIN IMMEDIATE'))
            yield session
            session.commit()
