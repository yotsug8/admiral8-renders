"""Acquire only the assets for the selected reproducible scene."""
import argparse
import hashlib
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.request import Request, urlopen


MANIFEST = Path(__file__).with_name("env_resources.json")


def verified(path, entry):
    if not path.is_file() or path.stat().st_size != entry["bytes"]:
        return False
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest() == entry["sha256"]


def acquire(directory, manifest=MANIFEST):
    for relative, entry in json.loads(manifest.read_text(encoding="utf-8"))["files"].items():
        target = directory / relative
        if target.exists():
            if not verified(target, entry):
                raise ValueError(f"Existing file differs from the pinned source: {target}")
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        request = Request(entry["url"], headers={"User-Agent": "Admiral8-Renders asset study/1"})
        with NamedTemporaryFile(dir=target.parent, delete=False) as tmp:
            partial = Path(tmp.name)
        try:
            with urlopen(request, timeout=45) as source, partial.open("wb") as fp:
                fp.write(source.read(entry["bytes"] + 1))
            if not verified(partial, entry):
                raise ValueError(f"Source bytes changed: {relative}")
            try:
                if os.name == 'nt':
                    partial.rename(target)
                else:
                    target.hardlink_to(partial)
            except FileExistsError:
                if not verified(target, entry):
                    raise ValueError(f"Destination changed during download: {target}")
        finally:
            partial.unlink(missing_ok=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--assets", required=True, type=Path)
    parser.add_argument("--case", choices=("forest", "acting"), default="forest")
    args = parser.parse_args()
    manifest = MANIFEST if args.case == "forest" else MANIFEST.with_name("acting_resources.json")
    acquire(args.assets.resolve(), manifest)
