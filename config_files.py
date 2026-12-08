import os
from pathlib import Path
from tempfile import NamedTemporaryFile

import yaml


def read_yaml(path):
    return yaml.safe_load(path.read_text(encoding='utf-8-sig')) or {}


def atomic_bytes(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def save_yaml(path, payload):
    content = yaml.safe_dump(payload, allow_unicode=True, sort_keys=False).encode('utf-8')
    if path.is_file():
        atomic_bytes(path.with_suffix(path.suffix + '.bak'), path.read_bytes())
    atomic_bytes(path, content)


def secret_view(value, environment=None):
    secret = value.get_secret_value()
    return {'configured': bool(secret), 'masked': ('****' + (secret[-4:] if len(secret) > 8 else '')) if secret else '',
            'environment': environment}
