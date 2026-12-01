"""Decommission flow: verified copies, refusals, concurrency, persistence."""

from __future__ import annotations

import hashlib
import json
import shutil
import threading
import time

import pytest

from app import create_app
from app.catalog import CatalogStore, read_decommissioned_ids
from app.decommission import DecommissionManager, VolumeUnavailableError
from scripts.build_sample_volumes import build_volumes


@pytest.fixture()
def retired_dir(tmp_path, volumes_dir):
    """Private copy of the sample library so state writes stay isolated."""
    target = tmp_path / "volumes"
    shutil.copytree(volumes_dir, target)
    return target


@pytest.fixture()
def app(retired_dir):
    return create_app(volumes_dir=retired_dir, testing=True)


@pytest.fixture()
def client(app):
    return app.test_client()


def request_retire(client, volume_id):
    return client.post("/api/decommission", json={"volume_id": volume_id})


def wait_job(client, job_id, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        payload = client.get(f"/api/decommission/{job_id}").get_json()
        if payload["status"] != "verifying":
            return payload
        time.sleep(0.02)
    raise AssertionError(f"decommission job {job_id} did not finish in time")


def wait_manager_job(manager, job_id, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = manager.get(job_id)
        if job.status != "verifying":
            return job
        time.sleep(0.02)
    raise AssertionError(f"decommission job {job_id} did not finish in time")


def plan_and_run(client, order, staging_limit=262_144, max_mounts=8):
    plan_response = client.post(
        "/api/plan",
        json={
            "order": order,
            "staging_limit": staging_limit,
            "max_mounts": max_mounts,
        },
    )
    assert plan_response.status_code == 200, plan_response.get_json()
    assert plan_response.get_json()["feasible"] is True
    run_response = client.post(
        "/api/run",
        json={
            "order": order,
            "plan": plan_response.get_json()["plan"],
            "staging_limit": staging_limit,
            "max_mounts": max_mounts,
        },
    )
    assert run_response.status_code == 200, run_response.get_json()
    return run_response.get_json()


# --------------------------------------------------------------- happy path


def test_decommission_success_with_copies_spread_across_volumes(client, retired_dir):
    response = request_retire(client, "tape-a")
    assert response.status_code == 202
    initial = response.get_json()
    assert initial["status"] == "verifying"
    assert len(initial["files"]) == 3

    job = wait_job(client, initial["job_id"])
    assert job["status"] == "succeeded"
    by_name = {item["name"]: item for item in job["files"]}
    # Copies are spread across two other in-use volumes.
    assert by_name["atlas/design.md"]["copy_volume_id"] == "tape-d"
    assert by_name["atlas/drawing.dxf"]["copy_volume_id"] == "tape-d"
    assert by_name["shared/glossary.txt"]["copy_volume_id"] == "tape-c"
    for item in job["files"]:
        assert item["status"] == "verified"
        assert item["copies"][0]["result"] == "verified"

    # The decision is persisted next to the tapes.
    assert read_decommissioned_ids(retired_dir / "decommissioned.json") == {"tape-a"}

    # The catalog drops the volume immediately.
    volumes = client.get("/api/volumes").get_json()["volumes"]
    assert [v["id"] for v in volumes] == ["tape-b", "tape-c", "tape-d"]

    # Planning with a file of the retired volume fails...
    bad_plan = client.post(
        "/api/plan",
        json={
            "order": ["tape-a:atlas/design.md"],
            "staging_limit": 262_144,
            "max_mounts": 4,
        },
    )
    assert bad_plan.status_code == 400

    # ...and executing an old plan can no longer mount it.
    stale = client.post(
        "/api/run",
        json={
            "order": ["tape-a:atlas/design.md"],
            "plan": {"steps": [{"type": "mount", "volume_id": "tape-a"}]},
            "staging_limit": 262_144,
            "max_mounts": 4,
        },
    )
    assert stale.status_code == 400

    # Requesting the same volume again reports it as already decommissioned.
    again = request_retire(client, "tape-a")
    assert again.status_code == 409
    assert again.get_json()["reason"] == "already_decommissioned"


def test_recovery_on_remaining_volumes_after_decommission(client):
    job = wait_job(client, request_retire(client, "tape-a").get_json()["job_id"])
    assert job["status"] == "succeeded"
    # The files that used to live on tape-a are recovered from their copies.
    record = plan_and_run(client, ["tape-d:atlas/design.md", "tape-c:shared/glossary.txt"])
    assert record["status"] == "delivered"
    assert len(record["delivered"]) == 2


# ----------------------------------------------------------------- refusals


def test_decommission_refused_when_no_copies_exist(client):
    job = wait_job(client, request_retire(client, "tape-b").get_json()["job_id"])
    assert job["status"] == "failed"
    assert job["reason"] == "missing_copies"
    assert all(item["status"] == "missing" for item in job["files"])
    assert {item["name"] for item in job["files"]} == {
        "atlas/model.step",
        "shared/logo.png",
        "legacy/runbook.pdf",
    }
    # The volume stays in the catalog.
    volumes = client.get("/api/volumes").get_json()["volumes"]
    assert "tape-b" in [v["id"] for v in volumes]


def test_decommission_refused_when_only_some_files_have_copies(client):
    job = wait_job(client, request_retire(client, "tape-c").get_json()["job_id"])
    assert job["status"] == "failed"
    assert job["reason"] == "missing_copies"
    by_name = {item["name"]: item for item in job["files"]}
    assert by_name["shared/glossary.txt"]["status"] == "verified"
    assert by_name["shared/glossary.txt"]["copy_volume_id"] == "tape-a"
    assert by_name["atlas/report.pdf"]["status"] == "missing"
    assert by_name["shared/photo.jpg"]["status"] == "missing"


def test_unknown_volume_rejected(client):
    response = request_retire(client, "tape-z")
    assert response.status_code == 404
    assert response.get_json()["reason"] == "volume_unknown"


def test_missing_volume_id_rejected(client):
    assert client.post("/api/decommission", json={}).status_code == 400


def test_unknown_job_status_404(client):
    assert client.get("/api/decommission/ret-nope").status_code == 404


def test_duplicate_request_while_pending_rejected(client, app):
    manager = app.extensions["decommission_manager"]
    entered = threading.Event()
    release = threading.Event()

    def hook(job):
        entered.set()
        release.wait(timeout=10)

    manager.before_commit_hook = hook
    first = request_retire(client, "tape-a")
    assert first.status_code == 202
    assert entered.wait(timeout=5)
    second = request_retire(client, "tape-a")
    assert second.status_code == 409
    assert second.get_json()["reason"] == "already_in_progress"
    release.set()
    job = wait_job(client, first.get_json()["job_id"])
    assert job["status"] == "succeeded"


# --------------------------------------------------------- runs vs. retiring


def test_active_run_blocks_decommission_request(client, app):
    manager = app.extensions["decommission_manager"]
    manager.begin_run("run-1", {"tape-a"})
    try:
        response = request_retire(client, "tape-a")
        assert response.status_code == 409
        assert response.get_json()["reason"] == "run_in_progress"
    finally:
        manager.end_run("run-1")
    # Once the run is over the request is accepted again.
    job = wait_job(client, request_retire(client, "tape-a").get_json()["job_id"])
    assert job["status"] == "succeeded"


def test_run_started_during_verification_blocks_commit(retired_dir):
    state_file = retired_dir / "decommissioned.json"
    store = CatalogStore(retired_dir, state_file=state_file)
    manager = DecommissionManager(store, state_file)

    def hook(job):
        # A recovery run starts after verification finished but before the
        # serialized commit: the commit must notice and refuse.
        manager.begin_run("run-late", {"tape-a"})

    manager.before_commit_hook = hook
    job = wait_manager_job(manager, manager.request("tape-a").job_id)
    assert job.status == "failed"
    assert job.reason == "run_in_progress"
    manager.end_run("run-late")
    assert "tape-a" in store.get(force=True).volumes_by_id


def test_run_cannot_start_on_decommissioned_volume(client, app):
    job = wait_job(client, request_retire(client, "tape-a").get_json()["job_id"])
    assert job["status"] == "succeeded"
    manager = app.extensions["decommission_manager"]
    with pytest.raises(VolumeUnavailableError):
        manager.begin_run("run-x", {"tape-a"})


def test_catalog_and_plan_do_not_wait_for_verification(client, app):
    manager = app.extensions["decommission_manager"]
    entered = threading.Event()
    release = threading.Event()

    def hook(job):
        entered.set()
        release.wait(timeout=10)

    manager.before_commit_hook = hook
    response = request_retire(client, "tape-a")
    assert response.status_code == 202
    assert entered.wait(timeout=5)
    try:
        # The job is still in progress; browsing and planning answer at once.
        start = time.monotonic()
        assert client.get("/api/volumes").status_code == 200
        plan_response = client.post(
            "/api/plan",
            json={
                "order": ["tape-b:shared/logo.png"],
                "staging_limit": 262_144,
                "max_mounts": 4,
            },
        )
        assert plan_response.status_code == 200
        assert plan_response.get_json()["feasible"] is True
        assert time.monotonic() - start < 2
    finally:
        release.set()
    job = wait_job(client, response.get_json()["job_id"])
    assert job["status"] == "succeeded"


# --------------------------------------------------------------- concurrency


def _build_two_volume_library(dest):
    build_volumes(
        dest,
        volumes=[
            {
                "volume_id": "t1",
                "label": "T1",
                "description": "",
                "files": [{"name": "shared/x.bin", "size": 4096}],
            },
            {
                "volume_id": "t2",
                "label": "T2",
                "description": "",
                "files": [{"name": "shared/x.bin", "size": 4096}],
            },
        ],
        quiet=True,
    )


def test_concurrent_decommission_keeps_last_qualified_copy(tmp_path):
    dest = tmp_path / "volumes"
    _build_two_volume_library(dest)
    state_file = dest / "decommissioned.json"
    store = CatalogStore(dest, state_file=state_file)
    # Both jobs finish verification, then race into the serialized commit.
    barrier = threading.Barrier(2, timeout=10)
    manager = DecommissionManager(
        store, state_file, before_commit_hook=lambda job: barrier.wait()
    )
    job1 = manager.request("t1")
    job2 = manager.request("t2")
    wait_manager_job(manager, job1.job_id)
    wait_manager_job(manager, job2.job_id)

    statuses = sorted([job1.status, job2.status])
    assert statuses == ["failed", "succeeded"]
    failed = job1 if job1.status == "failed" else job2
    assert failed.reason == "missing_copies"

    # The surviving volume still holds the only qualified copy of x.bin.
    catalog = store.get(force=True)
    remaining = [volume.volume_id for volume in catalog.volumes]
    assert len(remaining) == 1
    assert f"{remaining[0]}:shared/x.bin" in catalog.files_by_id


def test_last_qualified_copy_survives_sequential_decommissions(client):
    first = wait_job(client, request_retire(client, "tape-a").get_json()["job_id"])
    assert first["status"] == "succeeded"
    # tape-d's files only had copies on tape-a, which is now gone.
    second = wait_job(client, request_retire(client, "tape-d").get_json()["job_id"])
    assert second["status"] == "failed"
    assert second["reason"] == "missing_copies"
    volumes = client.get("/api/volumes").get_json()["volumes"]
    assert "tape-d" in [v["id"] for v in volumes]


# ---------------------------------------------------- verification by reading


def test_verification_actually_reads_copy_bytes(tmp_path):
    """A manifest may claim a matching SHA-256; the bytes must still be read."""
    dest = tmp_path / "volumes"
    _build_two_volume_library(dest)
    manifest_path = dest / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    t2 = next(v for v in manifest["volumes"] if v["volume_id"] == "t2")
    offset = t2["files"][0]["offset"]
    # Corrupt the copy's bytes inside t2's TAR, then re-sign the TAR so the
    # catalog accepts it.  The member's claimed sha256 keeps its old value,
    # so only actually reading the copy can detect the mismatch.
    tar_path = dest / "t2.tar"
    with tar_path.open("r+b") as handle:
        handle.seek(offset)
        original = handle.read(1)
        handle.seek(offset)
        handle.write(bytes([original[0] ^ 0xFF]))
    t2["tar_sha256"] = hashlib.sha256(tar_path.read_bytes()).hexdigest()
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    app = create_app(volumes_dir=dest, testing=True)
    client = app.test_client()
    job = wait_job(client, request_retire(client, "t1").get_json()["job_id"])
    assert job["status"] == "failed"
    assert job["reason"] == "missing_copies"
    copy_record = job["files"][0]["copies"][0]
    assert copy_record["volume_id"] == "t2"
    assert copy_record["result"] == "digest_mismatch"


# ------------------------------------------------------------------ restart


def test_restart_without_decommissioned_tar_still_recovers(retired_dir):
    app_one = create_app(volumes_dir=retired_dir, testing=True)
    client_one = app_one.test_client()
    job = wait_job(client_one, request_retire(client_one, "tape-a").get_json()["job_id"])
    assert job["status"] == "succeeded"

    # The operator shelves the TAR and the service restarts.
    (retired_dir / "tape-a.tar").unlink()
    app_two = create_app(volumes_dir=retired_dir, testing=True)
    client_two = app_two.test_client()

    volumes = client_two.get("/api/volumes").get_json()["volumes"]
    assert [v["id"] for v in volumes] == ["tape-b", "tape-c", "tape-d"]

    # Files whose originals sat on tape-a are recovered from their copies.
    order = ["tape-d:atlas/design.md", "tape-c:shared/glossary.txt"]
    record = plan_and_run(client_two, order)
    assert record["status"] == "delivered"
    catalog = app_two.extensions["catalog_store"].get()
    for index, file_id in enumerate(order):
        download = client_two.get(f"/download/{record['run_id']}/{index}")
        assert download.status_code == 200
        assert (
            hashlib.sha256(download.data).hexdigest()
            == catalog.files_by_id[file_id].sha256
        )

    # Old plans referencing the retired volume still cannot run.
    stale = client_two.post(
        "/api/run",
        json={
            "order": ["tape-a:atlas/design.md"],
            "plan": {},
            "staging_limit": 262_144,
            "max_mounts": 4,
        },
    )
    assert stale.status_code == 400
