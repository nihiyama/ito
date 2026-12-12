from pathlib import Path

from core.infra.config import Settings


class SourceSettings(Settings):
    ito_source_enabled: bool = False
    ito_source_storage_dir: Path = Path(".data/sources")
    ito_git_repositories_file: Path | None = None
