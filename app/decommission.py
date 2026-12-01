"""Volume decommissioning with verified-copy checks.

A volume may be decommissioned only when **every** file it holds still has a
qualified copy on the other in-use volumes: same archive path, same SHA-256,
and the copy's bytes are actually read back from its TAR and re-hashed before
the decision is made.  Copies may be spread across several volumes.

Verification runs in a background thread so catalog browsing and recovery
planning never block on it.  The final commit is serialized through one lock
together with the run registry, so:

* a recovery run that is in flight and still needs the volume blocks the
  decommission (and a run can never start on a volume that is already gone);
* concurrent decommissions can never remove the last qualified copy of a
  file - each commit re-checks eligibility against the *current* in-use set.

A successful commit appends the volume id to the decommission state file
(``decommissioned.json``) and reloads the catalog; from then on the volume is
gone from the catalog, old plans can no longer mount it, and its TAR may be
removed from disk (e.g. while the service is restarted).
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .catalog import (
    Catalog,
    CatalogError,
    CatalogFile,
    CatalogStore,
    read_decommissioned_ids,
)

CHUNK_SIZE = 64 * 1024
MAX_JOBS_IN_MEMORY = 20

# Job statuses.
VERIFYING = "verifying"
SUCCEEDED = "succeeded"
FAILED = "failed"

# Failure reasons (machine readable).
REASON_MISSING_COPIES = "missing_copies"
REASON_RUN_IN_PROGRESS = "run_in_progress"
REASON_VOLUME_UNKNOWN = "volume_unknown"
REASON_ALREADY_DECOMMISSIONED = "already_decommissioned"
REASON_ALREADY_IN_PROGRESS = "already_in_progress"
REASON_STATE_UNWRITABLE = "state_unwritable"
REASON_INTERNAL = "internal_error"


class DecommissionRequestError(RuntimeError):
    """The decommission request was refused immediately."""

    def __init__(self, message: str, *, status: int = 409, reason: str):
        super().__init__(message)
        self.message = message
        self.status = status
        self.reason = reason


class VolumeUnavailableError(RuntimeError):
    """A recovery run references a volume no longer in the in-use catalog."""


def write_decommissioned_ids(state_file: str | Path, ids: set[str]) -> None:
    """Persist the decommissioned id set atomically (tmp file + rename)."""
    state_file = Path(state_file)
    state_file.parent.mkdir(parents=True, exist_ok=True)
    payload = (
        json.dumps(
            {
                "format": 1,
                "updated_at": int(time.time()),
                "decommissioned": sorted(ids),
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n"
    )
    tmp = state_file.with_name(
        f"{state_file.name}.tmp-{os.getpid()}-{secrets.token_hex(3)}"
    )
    tmp.write_text(payload, encoding="utf-8")
    os.replace(tmp, state_file)


def _empty_check(item: CatalogFile) -> dict[str, Any]:
    return {
        "id": item.file_id,
        "name": item.name,
        "size": item.size,
        "sha256": item.sha256,
        "status": "pending",  # pending | verified | missing
        "copies": [],
        "copy_volume_id": None,
    }


@dataclass
class DecommissionJob:
    """One decommission request; updated by its worker thread."""

    job_id: str
    volume_id: str
    volume_label: str
    created_at: float
    status: str = VERIFYING
    reason: str | None = None
    message: str | None = None
    files: list[dict[str, Any]] = field(default_factory=list)
    freed_bytes: int | None = None
    finished_at: float | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def update_files(self, files: list[dict[str, Any]]) -> None:
        with self._lock:
            self.files = files

    def finish(self, status: str, reason: str | None, message: str) -> None:
        with self._lock:
            self.status = status
            self.reason = reason
            self.message = message
            self.finished_at = time.time()

    def to_public(self) -> dict[str, Any]:
        with self._lock:
            done = sum(1 for item in self.files if item["status"] != "pending")
            return {
                "job_id": self.job_id,
                "volume_id": self.volume_id,
                "volume_label": self.volume_label,
                "status": self.status,
                "reason": self.reason,
                "message": self.message,
                "files": [dict(item) for item in self.files],
                "freed_bytes": self.freed_bytes,
                "created_at": self.created_at,
                "finished_at": self.finished_at,
                "progress": {"done": done, "total": len(self.files)},
            }


class DecommissionManager:
    """Coordinates decommission jobs, the run registry and the catalog."""

    def __init__(
        self,
        store: CatalogStore,
        state_file: str | Path,
        *,
        before_commit_hook: Callable[[DecommissionJob], None] | None = None,
    ):
        self._store = store
        self._state_file = Path(state_file)
        # Serializes commits and the run registry; never held during the
        # I/O-heavy verification phase.
        self._lock = threading.Lock()
        self._jobs_lock = threading.Lock()
        self._jobs: dict[str, DecommissionJob] = {}
        self._order: list[str] = []
        self._pending_volumes: set[str] = set()
        self._active_runs: dict[str, frozenset[str]] = {}
        # Test seam: called between verification and the serialized commit.
        self.before_commit_hook = before_commit_hook

    # ------------------------------------------------------------------ jobs

    def request(self, volume_id: str) -> DecommissionJob:
        """Accept a decommission request and start background verification."""
        catalog = self._store.get()
        volume = catalog.volumes_by_id.get(volume_id)
        if volume is None:
            if volume_id in catalog.decommissioned_ids:
                raise DecommissionRequestError(
                    f"卷 {volume_id} 已退役，不在在用目录中。",
                    status=409,
                    reason=REASON_ALREADY_DECOMMISSIONED,
                )
            raise DecommissionRequestError(
                f"未知卷：{volume_id}",
                status=404,
                reason=REASON_VOLUME_UNKNOWN,
            )
        with self._lock:
            if self._run_needs(volume_id):
                raise DecommissionRequestError(
                    "有正在执行的恢复任务仍需挂载该卷，请等任务结束后再申请退役。",
                    status=409,
                    reason=REASON_RUN_IN_PROGRESS,
                )
        job = DecommissionJob(
            job_id=f"ret-{int(time.time() * 1000):x}-{secrets.token_hex(3)}",
            volume_id=volume.volume_id,
            volume_label=volume.label,
            created_at=time.time(),
            files=[_empty_check(item) for item in volume.files],
        )
        with self._jobs_lock:
            if volume_id in self._pending_volumes:
                raise DecommissionRequestError(
                    f"卷 {volume_id} 已有进行中的退役任务。",
                    status=409,
                    reason=REASON_ALREADY_IN_PROGRESS,
                )
            self._pending_volumes.add(volume_id)
            self._jobs[job.job_id] = job
            self._order.append(job.job_id)
            while len(self._order) > MAX_JOBS_IN_MEMORY:
                dropped = self._order.pop(0)
                self._jobs.pop(dropped, None)
        thread = threading.Thread(
            target=self._run,
            args=(job,),
            name=f"decommission-{volume_id}",
            daemon=True,
        )
        thread.start()
        return job

    def get(self, job_id: str) -> DecommissionJob | None:
        with self._jobs_lock:
            return self._jobs.get(job_id)

    def recent(self) -> list[DecommissionJob]:
        with self._jobs_lock:
            return [self._jobs[job_id] for job_id in reversed(self._order)]

    # ----------------------------------------------------------- run registry

    def begin_run(self, run_id: str, volume_ids) -> None:
        """Register a started recovery run.

        Runs and decommission commits take the same lock, so a run either
        registers while all its volumes are still in use (and then blocks any
        decommission that needs them) or fails because one is already gone.
        """
        needed = frozenset(str(v) for v in volume_ids)
        with self._lock:
            catalog = self._store.get()
            gone = sorted(v for v in needed if v not in catalog.volumes_by_id)
            if gone:
                raise VolumeUnavailableError(
                    "所选文件所在的卷已退役，无法执行："
                    + "、".join(gone)
                    + "。请按最新目录重新选择文件。"
                )
            self._active_runs[run_id] = needed

    def end_run(self, run_id: str) -> None:
        with self._lock:
            self._active_runs.pop(run_id, None)

    def _run_needs(self, volume_id: str) -> bool:
        return any(volume_id in needed for needed in self._active_runs.values())

    # ------------------------------------------------------------- worker

    def _run(self, job: DecommissionJob) -> None:
        try:
            catalog = self._store.get()
            volume = catalog.volumes_by_id.get(job.volume_id)
            if volume is None:
                job.finish(
                    FAILED,
                    REASON_ALREADY_DECOMMISSIONED,
                    "该卷已不在在用目录中（可能已被另一任务退役）。",
                )
                return
            # Phase 1: verify a qualified copy for every file.  This performs
            # the actual reads and runs without holding the commit lock, so
            # catalog browsing and planning are never blocked by it.
            checks: list[dict[str, Any]] = []
            for item in volume.files:
                checks.append(self._verify_file(catalog, job.volume_id, item))
                job.update_files(
                    checks
                    + [_empty_check(rest) for rest in volume.files[len(checks):]]
                )
            if self.before_commit_hook is not None:
                self.before_commit_hook(job)
            # Phase 2: serialized commit, re-validated against the live state.
            with self._lock:
                self._commit(job, checks)
        except Exception as exc:  # noqa: BLE001 - a worker must never die silently
            job.finish(FAILED, REASON_INTERNAL, f"退役核验内部错误：{exc}")
        finally:
            with self._jobs_lock:
                self._pending_volumes.discard(job.volume_id)

    def _commit(self, job: DecommissionJob, checks: list[dict[str, Any]]) -> None:
        """Serialized final decision; runs while holding ``self._lock``."""
        if self._run_needs(job.volume_id):
            job.finish(
                FAILED,
                REASON_RUN_IN_PROGRESS,
                "核验期间有恢复任务开始执行且仍需挂载该卷，本次退役被拒绝。"
                "请等任务结束后重新申请。",
            )
            return
        try:
            catalog = self._store.get(force=True)
        except CatalogError as exc:
            job.finish(FAILED, REASON_INTERNAL, f"退役前重载目录失败：{exc}")
            return
        volume = catalog.volumes_by_id.get(job.volume_id)
        if volume is None:
            job.finish(
                FAILED,
                REASON_ALREADY_DECOMMISSIONED,
                "该卷已被另一退役任务移出目录。",
            )
            return

        # Re-check every file against the *current* in-use set.  Copies
        # verified in phase 1 are reused only if their volume is still in use
        # and its TAR is unchanged; anything else is re-verified by reading.
        prior_by_id = {check["id"]: check for check in checks}
        final_checks: list[dict[str, Any]] = []
        missing: list[dict[str, Any]] = []
        for item in volume.files:
            check = self._ensure_verified(
                catalog, job.volume_id, item, prior_by_id.get(item.file_id)
            )
            final_checks.append(check)
            if check["status"] != "verified":
                missing.append(check)
        job.update_files(final_checks)
        if missing:
            names = "、".join(check["name"] for check in missing)
            job.finish(
                FAILED,
                REASON_MISSING_COPIES,
                f"以下文件在其他在用卷上没有合格副本，退役被拒绝：{names}。"
                "（合格副本 = 同路径、同 SHA-256，且已实际读取核验。）",
            )
            return

        try:
            ids = read_decommissioned_ids(self._state_file)
            ids.add(job.volume_id)
            write_decommissioned_ids(self._state_file, ids)
        except (OSError, CatalogError) as exc:
            job.finish(
                FAILED,
                REASON_STATE_UNWRITABLE,
                f"无法写入退役状态文件 {self._state_file}：{exc}",
            )
            return
        try:
            self._store.get(force=True)
        except CatalogError as exc:
            # Roll the state file back so the catalog stays consistent.
            try:
                ids.discard(job.volume_id)
                write_decommissioned_ids(self._state_file, ids)
                self._store.get(force=True)
            except (OSError, CatalogError):
                pass
            job.finish(FAILED, REASON_INTERNAL, f"退役后目录重载失败：{exc}")
            return
        job.freed_bytes = volume.tar_size
        job.finish(
            SUCCEEDED,
            None,
            f"卷内 {len(volume.files)} 个文件均已在其他在用卷上读取并核验合格副本；"
            "目录已移除该卷，旧方案无法再挂载它。",
        )

    # --------------------------------------------------------- verification

    def _ensure_verified(
        self,
        catalog: Catalog,
        target_volume_id: str,
        item: CatalogFile,
        prior: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """Reuse a phase-1 verified copy when it is still valid, else re-verify."""
        if prior and prior["status"] == "verified":
            copy_volume_id = prior.get("copy_volume_id")
            volume = catalog.volumes_by_id.get(copy_volume_id or "")
            copy_record = next(
                (c for c in prior["copies"] if c["result"] == "verified"), None
            )
            if (
                volume is not None
                and copy_volume_id != target_volume_id
                and copy_record is not None
                and volume.tar_sha256 == copy_record.get("tar_sha256")
            ):
                return prior
        return self._verify_file(catalog, target_volume_id, item)

    def _verify_file(
        self, catalog: Catalog, target_volume_id: str, item: CatalogFile
    ) -> dict[str, Any]:
        """Find and actually read candidate copies of one file.

        A copy is qualified when it sits on another in-use volume, has the
        same archive path and the same SHA-256 in the catalog, and its bytes
        hash to the expected digest when read back from the TAR.
        """
        check = _empty_check(item)
        candidates = sorted(
            (
                other
                for other in catalog.files_by_id.values()
                if other.volume_id != target_volume_id
                and other.name == item.name
                and other.sha256 == item.sha256
            ),
            key=lambda other: other.volume_id,
        )
        for candidate in candidates:
            volume = catalog.volumes_by_id.get(candidate.volume_id)
            if volume is None:  # pragma: no cover - catalog is consistent
                continue
            record = self._read_and_check(volume, candidate, item.sha256)
            check["copies"].append(record)
            if record["result"] == "verified":
                check["status"] = "verified"
                check["copy_volume_id"] = candidate.volume_id
                return check
        check["status"] = "missing"
        return check

    @staticmethod
    def _read_and_check(
        volume, candidate: CatalogFile, expected_sha256: str
    ) -> dict[str, Any]:
        """Read the copy's bytes from its TAR and hash them."""
        record = {
            "volume_id": candidate.volume_id,
            "volume_label": candidate.volume_label,
            "tar_sha256": volume.tar_sha256,
            "result": "read_error",
            "detail": "",
        }
        try:
            digest = hashlib.sha256()
            remaining = candidate.size
            with volume.tar_path.open("rb") as handle:
                handle.seek(candidate.offset)
                while remaining > 0:
                    chunk = handle.read(min(CHUNK_SIZE, remaining))
                    if not chunk:
                        record["detail"] = "副本数据提前结束。"
                        return record
                    digest.update(chunk)
                    remaining -= len(chunk)
        except OSError as exc:
            record["detail"] = f"读取副本失败：{exc}"
            return record
        actual = digest.hexdigest()
        if actual != expected_sha256:
            record["result"] = "digest_mismatch"
            record["detail"] = f"实读摘要 {actual[:12]}… 与目录登记不符。"
            return record
        record["result"] = "verified"
        record["detail"] = f"已读取 {candidate.size} 字节并核对 SHA-256 一致。"
        return record
