from abc import ABC, abstractmethod
from pathlib import Path
from typing import Optional


class IStagingStorage(ABC):
    """
    Port for decoupling LLM inference from Notion loading.
    Saves generated Markdown and auxiliary staging artifacts to ensure zero token waste on network drop.
    """
    @abstractmethod
    def exists(self, file_hash: str) -> bool:
        """Checks if generated markdown already exists in staging."""
        pass

    @abstractmethod
    def read(self, file_hash: str) -> Optional[str]:
        """Reads cached markdown from staging."""
        pass

    @abstractmethod
    def save(self, file_hash: str, content: str) -> None:
        """Persists generated markdown into staging."""
        pass

    def get_subdir(self, name: str) -> Path:
        """Returns a staging subdirectory path (defaults to 'staging/<name>')."""
        return Path("staging") / name

    def get_artifact_path(self, filename: str) -> Path:
        """Returns a file path inside the root staging directory."""
        return Path("staging") / filename
