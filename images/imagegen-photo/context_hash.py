"""Print the imagegen-photo source tag: localhost/imagegen-photo:src-<hash>.

The hash is the first 12 hex characters of a sha256 taken over every file in
this directory (the buildah build context), sorted by relative path, with
each entry contributing its sha256 digest followed by its relative path. The
tag changes exactly when a build input changes (Dockerfile, requirements.lock,
extra_model_paths.yaml, even this script or the README) and stays put when
nothing does. IDENTITY is excluded: it is a build OUTPUT (it records what a
build of this context produced, and the Dockerfile never copies it), so
including it would make the tag self-referential: stamping a build's identity
would change the very hash it records. Stdlib only, run from any cwd.

Usage: python3 context_hash.py
"""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path

_CHUNK_SIZE = 1 << 20


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(_CHUNK_SIZE), b""):
            digest.update(chunk)
    return digest.hexdigest()


def context_tag(context_dir: Path) -> str:
    entries = sorted(
        (path.relative_to(context_dir).as_posix(), _file_sha256(path))
        for path in context_dir.rglob("*")
        if path.is_file() and path.name != "IDENTITY"
    )
    combined = hashlib.sha256()
    for rel_path, sha in entries:
        combined.update(sha.encode("ascii"))
        combined.update(rel_path.encode("utf-8"))
    return f"localhost/imagegen-photo:src-{combined.hexdigest()[:12]}"


def main() -> int:
    context_dir = Path(__file__).resolve().parent
    print(context_tag(context_dir))
    return 0


if __name__ == "__main__":
    sys.exit(main())
