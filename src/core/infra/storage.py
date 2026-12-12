import os
import shutil
from pathlib import Path
from uuid import UUID, uuid4

from core.schemas.worker import ModelFailure


class SourceStore:
    def __init__(self, root):
        self.root = Path(root).absolute()
        if self.root.is_symlink():
            raise ModelFailure("source_storage")
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.root.resolve() != self.root:
            raise ModelFailure("source_storage")
        marker = self.root / ".store-id"
        if marker.is_symlink():
            raise ModelFailure("source_storage")
        if not marker.exists():
            with marker.open("x") as output:
                output.write(str(uuid4()))
            marker.chmod(0o600)
        self.identity = str(UUID(marker.read_text().strip()))

    def case(self, case_id):
        return self.path(str(UUID(str(case_id))))

    def path(self, key):
        parts = Path(key).parts
        if not parts or Path(key).is_absolute() or any(p in {"..", "."} for p in parts):
            raise ModelFailure("source_path")
        current = self.root
        for part in parts:
            current /= part
            if current.is_symlink():
                raise ModelFailure("source_path")
        if not current.resolve().is_relative_to(self.root):
            raise ModelFailure("source_path")
        return current

    def stage(self, case_id):
        path = self.case(case_id) / "staging" / uuid4().hex
        path.mkdir(parents=True, mode=0o700)
        return path

    def commit(self, case_id, stage, version_id):
        destination = self.case(case_id) / "versions" / str(UUID(str(version_id)))
        destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if stage.is_symlink() or not stage.resolve().is_relative_to(self.case(case_id)):
            raise ModelFailure("source_path")
        if destination.exists():
            raise ModelFailure("source_storage")
        for p in stage.rglob("*"):
            if p.is_symlink():
                raise ModelFailure("source_path")
        stage.rename(destination)
        for p in destination.rglob("*"):
            p.chmod(0o500 if p.is_dir() else 0o400)
        destination.chmod(0o500)
        return str(destination.relative_to(self.root))

    def remove(self, key):
        path = self.path(key)
        if not path.exists():
            return
        # Do not follow links, including links introduced after acquisition.
        if path.is_dir():
            for parent, directories, files in os.walk(path, followlinks=False):
                Path(parent).chmod(0o700)
                for name in directories + files:
                    item = Path(parent) / name
                    if item.is_symlink():
                        item.unlink()
                    else:
                        item.chmod(0o700 if item.is_dir() else 0o600)
            shutil.rmtree(path)
        else:
            path.unlink()

    def purge(self, case_id):
        self.remove(str(UUID(str(case_id))))
