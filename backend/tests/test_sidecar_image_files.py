"""Every module the video sidecar imports must be in its image.

The sidecar's Dockerfile copies files one by one::

    COPY video_core.py video_server.py sidecar_clients.py voice_transcode.py /app/

That list is easy to forget. It was forgotten once: ``voice_transcode.py`` was
added for converting recorded voice notes and never added to the COPY line, so
the rebuilt image still had the old ``video_server.py`` importing a module that
was not there. On the server the new endpoint answered 500, the api fell back
to sending the recording unconverted, and the symptom was exactly the bug the
change was meant to fix — a voice note arriving as a file.

A unit test cannot catch that: the module exists in the repository and imports
fine locally. What is wrong is the image's file list, so the test reads the
Dockerfile.
"""

import ast
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SIDECARS = REPO / "deploy" / "sidecars"
DOCKERFILE = SIDECARS / "video.Dockerfile"


@pytest.fixture(scope="module")
def dockerfile() -> str:
    assert DOCKERFILE.is_file(), f"missing {DOCKERFILE}"
    return DOCKERFILE.read_text(encoding="utf-8")


def _copied_names(text: str) -> set[str]:
    """Module basenames the image copies into /app, without the extension.

    Normalised this way so it compares against an import statement's module
    name ("voice_transcode") rather than a filename ("voice_transcode.py").
    """
    names: set[str] = set()
    for line in text.splitlines():
        line = line.strip()
        if not line.upper().startswith("COPY "):
            continue
        parts = line.split()[1:]
        if not parts:
            continue
        # Last token is the destination.
        for source in parts[:-1]:
            names.add(Path(source).stem)
    return names


def _local_imports(module: Path) -> set[str]:
    """Modules this file imports that live beside it in deploy/sidecars."""
    tree = ast.parse(module.read_text(encoding="utf-8"))
    wanted: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                wanted.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            wanted.add(node.module.split(".")[0])
    # Keep only names that are actually files in this directory.
    return {n for n in wanted if (SIDECARS / f"{n}.py").is_file()}


def test_every_local_module_the_server_imports_is_copied(dockerfile):
    copied = _copied_names(dockerfile)
    missing = sorted(_local_imports(SIDECARS / "video_server.py") - copied)
    assert not missing, (
        "video.Dockerfile does not copy these modules that video_server.py "
        f"imports: {missing} — the rebuilt image would fail at runtime"
    )


def test_every_local_module_an_imported_module_imports_is_copied(dockerfile):
    """One level deep, which is where voice_transcode sits behind video_core."""
    copied = _copied_names(dockerfile)
    direct = _local_imports(SIDECARS / "video_server.py")
    missing: set[str] = set()
    for name in direct:
        module = SIDECARS / f"{name}.py"
        if module.is_file():
            missing |= _local_imports(module) - copied
    assert not missing, (
        f"video.Dockerfile does not copy these transitively imported modules: "
        f"{sorted(missing)}"
    )


def test_the_voice_module_is_named_explicitly(dockerfile):
    """Pins the file this test was written for, so a future tidy-up of the
    COPY line cannot quietly drop it again."""
    assert "voice_transcode.py" in dockerfile
