"""Catalog / manifest integrity tests: damaged or hostile manifests are rejected."""

from __future__ import annotations

import json
import shutil

import pytest

from app.catalog import Catalog, CatalogError, CatalogStore
from app.decommission import write_decommissioned_ids


def _rewrite_manifest(volumes_dir, mutate):
    manifest_path = volumes_dir / "manifest.json"
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    mutate(data)
    manifest_path.write_text(json.dumps(data), encoding="utf-8")


@pytest.fixture()
def isolated_volumes(tmp_path, volumes_dir):
    target = tmp_path / "volumes"
    shutil.copytree(volumes_dir, target)
    return target


def test_manifest_tampered_tar_checksum_detected(isolated_volumes):
    tar = isolated_volumes / "tape-a.tar"
    with tar.open("r+b") as handle:
        handle.seek(2048)
        handle.write(b"\x00\xff" * 4)
    with pytest.raises(CatalogError, match="校验和不匹配"):
        Catalog.load(isolated_volumes)


def test_manifest_missing_file_record(isolated_volumes):
    _rewrite_manifest(
        isolated_volumes,
        lambda data: data["volumes"][0].__setitem__("files", []),
    )
    with pytest.raises(CatalogError):
        Catalog.load(isolated_volumes)


def test_manifest_out_of_bounds_offset(isolated_volumes):
    def mutate(data):
        data["volumes"][0]["files"][0]["offset"] = 10_000_000

    _rewrite_manifest(isolated_volumes, mutate)
    with pytest.raises(CatalogError, match="越界"):
        Catalog.load(isolated_volumes)


def test_manifest_bad_json(isolated_volumes):
    (isolated_volumes / "manifest.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(CatalogError):
        Catalog.load(isolated_volumes)


def test_manifest_tar_path_traversal_rejected(isolated_volumes):
    def mutate(data):
        data["volumes"][0]["tar_file"] = "../escape.tar"

    _rewrite_manifest(isolated_volumes, mutate)
    with pytest.raises(CatalogError, match="越界"):
        Catalog.load(isolated_volumes)


def test_store_caches_and_reloads_on_change(isolated_volumes):
    store = CatalogStore(isolated_volumes)
    first = store.get()
    assert store.get() is first
    # Rewriting the manifest changes its fingerprint, forcing a reload.
    _rewrite_manifest(
        isolated_volumes,
        lambda data: data["volumes"][0].__setitem__("label", "renamed"),
    )
    second = store.get()
    assert second is not first
    assert second.volumes[0].label == "renamed"


def test_decommissioned_volume_skipped_and_tar_not_required(isolated_volumes):
    write_decommissioned_ids(isolated_volumes / "decommissioned.json", {"tape-a"})
    (isolated_volumes / "tape-a.tar").unlink()
    catalog = Catalog.load(isolated_volumes)
    assert [v.volume_id for v in catalog.volumes] == ["tape-b", "tape-c", "tape-d"]
    assert catalog.decommissioned_ids == frozenset({"tape-a"})
    assert "tape-a:atlas/design.md" not in catalog.files_by_id


def test_missing_tar_for_in_use_volume_still_fails(isolated_volumes):
    (isolated_volumes / "tape-a.tar").unlink()
    with pytest.raises(CatalogError, match="不存在"):
        Catalog.load(isolated_volumes)


def test_decommission_state_bad_json_rejected(isolated_volumes):
    (isolated_volumes / "decommissioned.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(CatalogError, match="退役状态文件"):
        Catalog.load(isolated_volumes)


def test_store_reloads_when_state_file_appears(isolated_volumes):
    store = CatalogStore(isolated_volumes)
    first = store.get()
    assert len(first.volumes) == 4
    write_decommissioned_ids(isolated_volumes / "decommissioned.json", {"tape-b"})
    second = store.get()
    assert second is not first
    assert [v.volume_id for v in second.volumes] == ["tape-a", "tape-c", "tape-d"]
