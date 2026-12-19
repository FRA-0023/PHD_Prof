import os
import pathlib
from typing import List

SUPPORTED_EXTENSIONS = {".pdf", ".pptx"}
IGNORED_DIR_NAMES = {
    ".git", ".venv", "venv", "env", ".idea", ".vscode",
    "__pycache__", "staging", "node_modules", ".pytest_cache"
}


def scan_documents(folder: pathlib.Path, recursive: bool = True) -> List[pathlib.Path]:
    """
    Scans for supported academic documents (.pdf, .pptx) sorted deterministically.
    Excludes runtime directories (.git, .venv, staging) and hidden/AppleDouble files.
    """
    try:
        if not folder or not folder.is_dir():
            return []

        found: List[pathlib.Path] = []
        if recursive:
            for root, dirs, files in os.walk(folder):
                dirs[:] = [d for d in dirs if not d.startswith(".") and d.lower() not in IGNORED_DIR_NAMES]
                for file_name in files:
                    if file_name.startswith("."):
                        continue
                    ext = os.path.splitext(file_name)[1].lower()
                    if ext in SUPPORTED_EXTENSIONS:
                        found.append(pathlib.Path(root) / file_name)
        else:
            for p in folder.iterdir():
                if p.is_file() and not p.name.startswith(".") and p.suffix.lower() in SUPPORTED_EXTENSIONS:
                    found.append(p)

        return sorted(found, key=lambda p: str(p).lower())
    except (OSError, PermissionError, Exception):
        return []
