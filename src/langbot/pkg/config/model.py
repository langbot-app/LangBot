import abc
import os


def open_secure_text(path: str):
    """Open a configuration file for writing with owner-only permissions."""
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.chmod(path, 0o600)
        return os.fdopen(descriptor, 'w', encoding='utf-8')
    except BaseException:
        os.close(descriptor)
        raise


class ConfigFile(metaclass=abc.ABCMeta):
    """Config file abstract class"""

    config_file_name: str = None
    """Config file name"""

    template_file_name: str = None
    """Template file name"""

    template_data: dict = None
    """Template data"""

    @abc.abstractmethod
    def exists(self) -> bool:
        pass

    @abc.abstractmethod
    async def create(self):
        pass

    @abc.abstractmethod
    async def load(self, completion: bool = True) -> dict:
        pass

    @abc.abstractmethod
    async def save(self, data: dict):
        pass

    @abc.abstractmethod
    def save_sync(self, data: dict):
        pass
