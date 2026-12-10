import os
from pathlib import Path
from typing import Literal

from pydantic import AnyHttpUrl, Field, SecretStr, model_validator

from .schemas import Model, ProjectCreate, RelativeFile
from config_files import read_yaml, save_yaml

ROOT = Path(__file__).resolve().parents[2]


class RunnerSettings(Model):
    base_url: AnyHttpUrl = AnyHttpUrl('http://127.0.0.1:8081')
    token: SecretStr = SecretStr('')
    timeout_seconds: float = Field(default=10800, gt=0)


class LLMSettings(Model):
    vlm_enabled: bool = False
    base_url: AnyHttpUrl = AnyHttpUrl('http://127.0.0.1:8010/v1')
    api_key: SecretStr = SecretStr('')
    vlm_model: str = ''
    text_model: str = ''
    reasoning_effort: Literal['', 'none', 'minimal', 'low', 'medium', 'high'] = ''
    copilot_enabled: bool = True
    max_vlm_concurrency: int = Field(default=2, ge=1, le=32)
    timeout_seconds: float = Field(default=45, gt=0)

    @model_validator(mode='after')
    def model_required(self):
        if self.vlm_enabled and not self.vlm_model.strip():
            raise ValueError('启用 VLM 时必须配置 vlm_model。')
        return self


class WebhookSettings(Model):
    provider: str = Field(default='wecom', pattern=r'^(wecom|dingtalk|feishu)$')
    url: SecretStr = SecretStr('')
    public_url: str = ''


class QAWorkspace(Model):
    # 由部署配置加载，或由设置中心校验并同步。
    art_root: Path
    branch_root: Path
    unity_path: RelativeFile = 'trunk/config/3dclient'
    status_paths: list[RelativeFile] = Field(default_factory=list)
    module_paths: dict[str, RelativeFile] = Field(default_factory=dict)

    @model_validator(mode='after')
    def absolute_roots(self):
        for path in (self.art_root, self.branch_root):
            if not path.is_absolute() or '..' in path.parts:
                raise ValueError('质检工作区必须配置绝对路径。')
        return self


class Settings(Model):
    db_path: Path = ROOT / 'server_data/workflow.sqlite3'
    runner: RunnerSettings = Field(default_factory=RunnerSettings)
    llm: LLMSettings = Field(default_factory=LLMSettings)
    webhook: WebhookSettings = Field(default_factory=WebhookSettings)
    cors_origins: list[str] = ['http://127.0.0.1:5173', 'http://localhost:5173']
    projects: list[ProjectCreate] = []
    qa_workspaces: dict[str, QAWorkspace] = Field(default_factory=dict)


SECRET_ENV = {'runner': ('RUNNER_TOKEN', 'token'), 'llm': ('VLM_API_KEY', 'api_key'),
              'webhook': ('TRIAGE_WEBHOOK_URL', 'url')}


def config_path():
    return Path(os.environ.get('SERVER_CONFIG', ROOT / 'configs/server.yaml'))


def config_payload(path):
    if not path.exists() and path == ROOT / 'configs/server.yaml' and 'SERVER_CONFIG' not in os.environ:
        return read_yaml(ROOT / 'configs/server.example.yaml')
    return read_yaml(path)


def apply_environment(data):
    data = dict(data)
    for section, (env, field) in SECRET_ENV.items():
        if env in os.environ:
            data[section] = {**data.get(section, {}), field: os.environ[env]}
    return data


def load_settings(path=None) -> Settings:
    data = apply_environment(config_payload(path or config_path()))
    settings = Settings.model_validate(data)
    settings.db_path = (ROOT / settings.db_path).resolve()
    return settings


def persist_settings(state, section, values):
    if state.settings_path is None:
        return  # 注入配置的测试实例不写入部署文件。
    payload = config_payload(state.settings_path)
    payload[section] = values
    save_yaml(state.settings_path, payload)
