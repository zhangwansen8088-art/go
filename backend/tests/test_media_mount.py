"""The media volume must be the one MinIO actually writes to.

The deployment mounted ``mediadata:/data`` against the Bitnami MinIO image,
which keeps its objects in ``/bitnami/minio/data``. The symptom was invisible
in every way that matters:

* uploads succeeded, reads succeeded, the console showed pictures;
* the hourly backup reported "media sync OK (0 files)" — it was copying an
  empty volume and saying so cheerfully;
* a container rebuild would have silently taken every original with it, since
  the objects were in an anonymous volume nothing referred to.

So the test is a contract, not a code path: the compose file's mount point has
to be the path the image uses. It cannot run MinIO, so it reads the compose
file — which is exactly where the mistake was.
"""

from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
COMPOSE = REPO / "docker-compose.deploy.yml"

#: Where the Bitnami MinIO image actually stores objects.
BITNAMI_DATA_PATH = "/bitnami/minio/data"


@pytest.fixture(scope="module")
def compose_text() -> str:
    return COMPOSE.read_text()


def _minio_block(text: str) -> str:
    """The ``minio:`` service block, up to the next top-level service."""
    lines = text.splitlines()
    start = next(
        (i for i, line in enumerate(lines) if line.strip() == "minio:"), None
    )
    if start is None:
        pytest.fail("compose has no minio service")
    block = []
    for line in lines[start + 1 :]:
        # A new service starts at two-space indent followed by a name and colon.
        if line.startswith("  ") and not line.startswith("    ") and line.strip().endswith(":"):
            break
        block.append(line)
    return "\n".join(block)


def test_the_media_volume_is_mounted_where_bitnami_keeps_its_data(compose_text):
    block = _minio_block(compose_text)

    assert BITNAMI_DATA_PATH in block, (
        "minio must mount its volume at "
        f"{BITNAMI_DATA_PATH}; mounting /data leaves every object in an "
        "anonymous volume the backup never sees"
    )
    assert "- mediadata:/data\n" not in block, "the old, wrong mount is back"


def test_the_volume_is_named_so_the_backup_can_find_it(compose_text):
    """The backup script copies /var/lib/docker/volumes/super-agent_mediadata.

    The compose volume must be the project-scoped ``mediadata`` for that path to
    exist; an anonymous volume has a random name and a rebuild discards it.
    """
    block = _minio_block(compose_text)
    assert "mediadata:" in block


def test_the_backup_script_copies_that_same_volume():
    """The script and the compose entry have to name the same volume."""
    script = Path("/home/ubuntu/super-agent-backup.sh")
    if not script.exists():
        pytest.skip("deployment backup script is not on this machine")
    text = script.read_text()
    assert "super-agent_mediadata" in text
