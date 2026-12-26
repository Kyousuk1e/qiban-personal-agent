"""python -m qiban.backup: private local snapshot; never included in Git."""

import sqlite3
import tempfile
import uuid
import zipfile
from contextlib import closing
from pathlib import Path

from .storage import Store


def backup(store):
    folder = store.root / "data" / "backups"
    folder.mkdir(exist_ok=True)
    target = folder / ("qiban-" + str(uuid.uuid4()) + ".zip")
    with tempfile.TemporaryDirectory() as tmp:
        snapshot = Path(tmp) / "agent.sqlite"
        with (
            closing(sqlite3.connect(store.path)) as source,
            closing(sqlite3.connect(snapshot)) as destination,
        ):
            source.backup(destination)
        with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.write(snapshot, "data/agent.sqlite")
            for base in (store.root / "workspace", store.root / "data"):
                for path in base.rglob("*"):
                    if (
                        not path.is_file()
                        or path.is_symlink()
                        or folder in path.parents
                        or path.name.startswith("agent.sqlite")
                    ):
                        continue
                    archive.write(path, path.relative_to(store.root))
    return target


if __name__ == "__main__":
    print("已保存私密备份（含本机授权凭据，请妥善保管）：", backup(Store()))
