import os
import yaml
import importlib.resources as resources
from collections.abc import Mapping

from langbot.pkg.config import model as file_model


class YAMLConfigFile(file_model.ConfigFile):
    """YAML config file"""

    def __init__(
        self,
        config_file_name: str,
        template_resource_name: str = None,
        template_data: dict = None,
    ) -> None:
        self.config_file_name = config_file_name
        self.template_resource_name = template_resource_name
        self.template_data = template_data

    def exists(self) -> bool:
        return os.path.exists(self.config_file_name)

    async def get_template_file_str(self) -> str:
        if self.template_resource_name is None:
            return None

        with (
            resources.files('langbot.templates').joinpath(self.template_resource_name).open('r', encoding='utf-8') as f
        ):
            return f.read()

    async def create(self):
        template_file_str = await self.get_template_file_str()
        if template_file_str is not None:
            with file_model.open_secure_text(self.config_file_name) as f:
                f.write(template_file_str)
        elif self.template_data is not None:
            with file_model.open_secure_text(self.config_file_name) as f:
                yaml.safe_dump(self.template_data, f, indent=4, allow_unicode=True)
        else:
            raise ValueError('template_file_name or template_data must be provided')

    async def load(self, completion: bool = True) -> dict:
        if not self.exists():
            await self.create()

        template_file_str = await self.get_template_file_str()

        if template_file_str is not None:
            self.template_data = yaml.safe_load(template_file_str)

        with open(self.config_file_name, 'r', encoding='utf-8') as f:
            try:
                cfg = yaml.safe_load(f)
            except yaml.YAMLError as e:
                raise Exception(f'Syntax error in config file {self.config_file_name}: {e}')

        if not isinstance(cfg, Mapping):
            raise ValueError(f'Config file {self.config_file_name} must contain a YAML mapping')
        if self.template_data is not None and not isinstance(self.template_data, Mapping):
            raise ValueError('template_data must be a mapping')

        if completion and self.template_data is not None:
            for key in self.template_data:
                if key not in cfg:
                    cfg[key] = self.template_data[key]

        return cfg

    async def save(self, cfg: dict):
        with file_model.open_secure_text(self.config_file_name) as f:
            yaml.safe_dump(cfg, f, indent=4, allow_unicode=True)

    def save_sync(self, cfg: dict):
        with file_model.open_secure_text(self.config_file_name) as f:
            yaml.safe_dump(cfg, f, indent=4, allow_unicode=True)
