import pytest

from langbot_plugin.box.errors import BoxAdmissionError, BoxSessionConflictError
from langbot_plugin.box.managed_files import ManagedFiles, QUOTA_MB


@pytest.fixture
def volumes(tmp_path, monkeypatch):
    owners, now = set(), [100]

    def slot(self, number):
        path = self.pool / str(number)
        path.mkdir(exist_ok=True)
        return path

    monkeypatch.setattr(ManagedFiles, "_slot", slot)

    def start():
        return ManagedFiles(
            tmp_path, tmp_path / "leases.db", lambda: owners, clock=lambda: now[0]
        )

    return start, owners, now


def test_last_use_survives_restart_and_compute_replacement(volumes):
    start, owners, now = volumes
    files = start()

    def acquire(owner):
        return files.acquire("tenant", "assistant", owner, 60, 40960, 65536)

    mount = acquire("first")
    data = files._slot(0) / mount[1] / "note"
    data.write_text("one")
    owners.add("first")
    now[0] += 50
    files.touch("first")
    files = start()
    owners.remove("first")
    now[0] += 55
    assert acquire("next") == mount
    assert data.read_text() == "one"
    now[0] += 60
    files.reap(60)
    assert not data.parent.exists()
    assert acquire("fresh")[1] != mount[1]


def test_workspace_and_node_reservations(volumes):
    start, owners, now = volumes
    files = start()

    def allocate(scope, name):
        return files.acquire(scope, name, scope + name, 3600, 40960, 65536)

    for number in range(10):
        owners.add("a" + str(number))
        allocate("a", str(number))
    with pytest.raises(BoxAdmissionError, match="workspace_disk_quota"):
        allocate("a", "another")
    for number in range(6):
        owners.add("b" + str(number))
        allocate("b", str(number))
    with pytest.raises(BoxAdmissionError, match="node_disk_quota"):
        allocate("c", "global")
    owners.clear()
    now[0] += 3600
    allocate("c", "global")


def test_full_pool_evicts_least_recently_used_idle_lease(volumes):
    start, owners, now = volumes
    files = start()

    def allocate(scope, name):
        mount = files.acquire(scope, name, scope + name, 3600, 40960, 65536)
        (files._slot(int(mount[0].rsplit("-", 1)[1])) / mount[1] / "f").write_text(name)
        now[0] += 1
        return mount

    first = allocate("a", "0")
    for number in range(1, 10):
        allocate("a", str(number))
    owners.add("a1")
    # The workspace cap evicts its own oldest idle lease, never a live one.
    allocate("a", "another")
    assert not (files._slot(0) / first[1]).exists()
    assert files.describe("a", 40960)["workspace_disk_reserved_bytes"] == (
        10 * QUOTA_MB * 1024**2
    )
    for number in range(6):
        allocate("b", str(number))
    # The node pool evicts the oldest idle lease of any workspace (a2; a1 is live).
    allocate("c", "global")
    assert files.describe("c", 40960)["workspace_disk_reserved_bytes"] == (
        QUOTA_MB * 1024**2
    )
    assert files.describe("a", 40960)["workspace_disk_reserved_bytes"] == (
        9 * QUOTA_MB * 1024**2
    )
    with pytest.raises(BoxSessionConflictError):
        files.acquire("a", "1", "a1-again", 3600, 40960, 65536)


def test_reset_fences_only_owned_assistant_and_retries(volumes):
    start, owners, now = volumes
    files = start()

    def allocate(scope, name, owner):
        return files.acquire(scope, name, owner, 3600, 40960, 65536)

    first = allocate("one", "assistant", "active")
    global_volume = allocate("one", "global", "agent")
    other = allocate("two", "assistant", "neighbour")
    owners.add("active")
    files.mark_reset("one")
    files.reap(3600)
    assert (
        files.describe("one", 40960)["workspace_disk_reserved_bytes"]
        == QUOTA_MB * 2 * 1024**2
    )
    with pytest.raises(BoxSessionConflictError):
        allocate("one", "assistant", "again")
    files = start()
    owners.clear()
    files.reap(3600)
    assert not (files._slot(0) / first[1]).exists()
    assert (files._slot(1) / global_volume[1]).exists()
    assert (files._slot(2) / other[1]).exists()


def test_failed_cleanup_is_reported_and_retried(volumes, monkeypatch, caplog):
    start, owners, now = volumes
    files = start()
    mount = files.acquire("tenant", "global", "agent", 60, 40960, 65536)
    now[0] += 61
    import shutil

    real = shutil.rmtree

    def denied(path, *args, **kwargs):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(shutil, "rmtree", denied)
    with caplog.at_level("WARNING"):
        files.reap(60)
    assert "managed_workspace_cleanup_failed slot=0 errno=13" in caplog.text
    assert (files._slot(0) / mount[1]).exists()
    monkeypatch.setattr(shutil, "rmtree", real)
    files.reap(60)
    assert not (files._slot(0) / mount[1]).exists()
    assert not files.describe("tenant", 40960)["workspace_disk_reserved_bytes"]
