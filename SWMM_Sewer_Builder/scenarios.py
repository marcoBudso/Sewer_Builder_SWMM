"""On-disk revision and simulation archives."""
import datetime
import json
import os
import re
from pathlib import Path
from tempfile import mkdtemp


def new_archive(root, collection, label):
    parent = Path(root) / collection
    parent.mkdir(parents=True, exist_ok=True)
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", label).strip("-")[:65] or "unnamed"
    stamp = datetime.datetime.now().strftime("%Y-%m-%d_%H%M%S")
    return Path(mkdtemp(prefix=f"{stamp}__{slug}__", dir=parent))


def write_manifest(folder, filename, data):
    target = Path(folder) / filename
    temporary = target.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False), encoding="utf-8")
    os.replace(temporary, target)


def read_manifest(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def saved_archives(root, collection, filename):
    records = []
    for path in sorted((Path(root) / collection).glob(f"*/{filename}"), reverse=True):
        try:
            record = read_manifest(path)
            if record.get("schema") == 1:
                records.append((path.parent, record))
        except (ValueError, OSError, AttributeError):
            continue
    return records
