"""Shared artifact volume storage layer.

Design rules
------------
* Every artifact project lives under ``$ARTIFACT_ROOT/projects/<name>`` on one
  data volume, so handing a directory over is a same-filesystem ``rename(2)``
  and existing hard links are preserved.
* Project usage is the sum of ``st_size`` of the distinct
  ``(st_dev, st_ino)`` pairs reachable inside the project. A hard-linked inode
  is therefore billed exactly once per project, regardless of how many links
  to it exist in that project.
* The long accounting walk holds no project lock. Locks are only taken at
  commit time, in a deterministic order, and the quota/conflict checks are
  recomputed against the state at commit time. This lets a small handover
  finish while another, large directory is still being accounted.

File revision replacement
-------------------------
``Store.replace_revision`` uploads a new version of one regular file selected
by a project-relative path. Semantics:

* Every hard link inside the *selected project* that points at the original
  inode is repointed at the new version, so those links keep sharing one new
  inode; links owned by other projects keep pointing at the original inode and
  therefore keep the original content.
* The long phases (upload materialisation, inode-link scan) hold no project
  lock, so small handovers of the same project can commit meanwhile.
* At commit time the update scope is recomputed from the *actual ownership* of
  the original inode and the selected path is re-validated: if it no longer
  points at the original inode (or vanished/turned non-regular) the revision
  is rejected. Quota is checked against the post-revision de-duplicated usage.
* A service-wide revision lock serialises revision commits (one replacement at
  a time), while handovers still take only project locks and can interleave.
* Any failure mid-replacement restores every hard link this revision changed;
  unchanged links are never touched.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import threading
import uuid
from collections import deque
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Optional


class HandoverError(Exception):
    """Raised when a handover is rejected or cannot be completed safely."""

    def __init__(self, code: str, message: str, details: Optional[dict] = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


@dataclass(frozen=True)
class TreeAccount:
    """Result of walking a directory tree."""

    inodes: dict  # {(st_dev, st_ino): logical size in bytes}
    file_entries: int  # number of regular file entries (links counted)

    @property
    def usage_bytes(self) -> int:
        return sum(self.inodes.values())

    @property
    def unique_inodes(self) -> int:
        return len(self.inodes)


def _walk_regular_files(root: str, per_file: Optional[Callable] = None):
    """Yield (dev, ino, size, path) for regular files only.

    Symlinks (to files or directories) are deliberately skipped: they do not
    own bytes on this volume and must not influence accounting. ``per_file``,
    when given, is invoked with the file path during the walk (test hook for
    simulating concurrent changes to a directory being accounted).
    """
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for name in filenames:
            path = os.path.join(dirpath, name)
            try:
                st = os.lstat(path)
            except FileNotFoundError:
                continue
            if stat.S_ISREG(st.st_mode):
                if per_file is not None:
                    per_file(path)
                yield st.st_dev, st.st_ino, st.st_size, path


def account_tree(root: str, per_file: Optional[Callable] = None) -> TreeAccount:
    """Account a tree, charging every inode only once."""
    inodes: dict = {}
    entries = 0
    if not os.path.isdir(root):
        return TreeAccount(inodes, entries)
    for dev, ino, size, _path in _walk_regular_files(root, per_file):
        entries += 1
        key = (dev, ino)
        # Same inode always has the same size; first occurrence wins.
        if key not in inodes:
            inodes[key] = size
    return TreeAccount(inodes, entries)


def safe_component(name: str) -> str:
    """Reject anything that is not a single, safe path component."""
    if not name or not isinstance(name, str):
        raise HandoverError("invalid_name", "目录名不能为空")
    if name in (".", "..") or "/" in name or "\x00" in name or name != os.path.basename(name):
        raise HandoverError("invalid_name", f"非法目录名: {name!r}")
    return name


def _is_real_dir(path: str) -> bool:
    """True only for a real directory (not a symlink)."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    return stat.S_ISDIR(st.st_mode)


def safe_relative_path(rel: str) -> str:
    """Validate a project-relative path to a regular file.

    Rejects empty input, absolute paths, NUL bytes, ``..`` traversal and any
    component that is ``.``/``..``. The returned value is the normalised
    relative path (always with POSIX-style separators); callers still join it
    onto a trusted project root, so escape is impossible even on platforms
    where the separator differs.
    """
    if not rel or not isinstance(rel, str):
        raise HandoverError("invalid_path", "相对路径不能为空")
    if "\x00" in rel:
        raise HandoverError("invalid_path", "路径含非法空字节")
    if os.path.isabs(rel):
        raise HandoverError("invalid_path", f"必须是项目内相对路径，不接受绝对路径: {rel!r}")
    normalised = os.path.normpath(rel).replace(os.sep, "/")
    parts = [p for p in normalised.split("/") if p != ""]
    if not parts or any(p in (".", "..") for p in parts):
        raise HandoverError("invalid_path", f"非法相对路径: {rel!r}")
    return "/".join(parts)


def find_inode_links(project_root: str, target_key: tuple) -> list[str]:
    """Return absolute paths of every regular-file link in the project tree
    whose ``(st_dev, st_ino)`` equals ``target_key``.

    The walk holds no locks: it is a point-in-time observation. Symlinks are
    skipped, matching the billing rules. The result is re-validated under the
    project lock at commit time.
    """
    matches: list[str] = []
    for dev, ino, _size, path in _walk_regular_files(project_root):
        if (dev, ino) == target_key:
            matches.append(path)
    matches.sort()
    return matches


def materialise_upload(stream, dest_path: str) -> int:
    """Stream an upload to ``dest_path`` on the artifact volume.

    Writing directly onto the volume (via a sibling temp file) guarantees the
    later ``rename(2)`` into the project tree is same-filesystem and atomic.
    Returns the number of bytes written.
    """
    os.makedirs(os.path.dirname(dest_path), exist_ok=True)
    total = 0
    read = getattr(stream, "read", None)
    if read is None:
        raise HandoverError("invalid_upload", "上传内容不可读")
    with open(dest_path, "wb") as fh:
        while True:
            chunk = read(1024 * 1024)
            if not chunk:
                break
            if not isinstance(chunk, (bytes, bytearray)):
                raise HandoverError("invalid_upload", "上传内容必须是字节流")
            fh.write(chunk)
            total += len(chunk)
    return total


class Store:
    """Facade over the artifact volume."""

    def __init__(self, root: str, quota_file: Optional[str] = None):
        self.root = os.path.abspath(root)
        self.projects_root = os.path.join(self.root, "projects")
        self.quota_file = quota_file or os.path.join(self.root, "config", "quotas.json")
        self.uploads_dir = os.path.join(self.root, "tmp", "uploads")
        self._project_locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()
        # Serialises the short commit sections; never held during accounting.
        self._commit_lock = threading.Lock()
        # One file revision replacement at a time, service-wide. Handover
        # commits only take project locks, so they can still interleave with
        # the (lock-free) upload/scan phases of a revision.
        self._revision_lock = threading.Lock()
        self._events: deque = deque(maxlen=100)
        self._events_lock = threading.Lock()
        # Test/extension hooks:
        #   accounting_callback: invoked once before the walk starts;
        #   per_file_callback:   invoked with each file path *during* the walk,
        #                        e.g. to simulate concurrent tree mutations;
        #   revision_hook:       invoked with ("uploaded"|"scanned"|"locked",
        #                        payload) at the corresponding phase of a
        #                        revision, to drive interleaving tests.
        self.accounting_callback: Optional[Callable[[str], None]] = None
        self.per_file_callback: Optional[Callable[[str], None]] = None
        self.revision_hook: Optional[Callable[[str, dict], None]] = None
        self.quotas = self._load_quotas()

    # ------------------------------------------------------------------ setup
    def _load_quotas(self) -> dict:
        try:
            with open(self.quota_file, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            return {str(k): int(v) for k, v in data.items()}
        except FileNotFoundError:
            return {}

    def _project_lock(self, name: str) -> threading.Lock:
        with self._locks_guard:
            lock = self._project_locks.get(name)
            if lock is None:
                lock = threading.Lock()
                self._project_locks[name] = lock
            return lock

    def _project_path(self, project: str) -> str:
        safe_component(project)
        path = os.path.join(self.projects_root, project)
        if not _is_real_dir(path):
            raise HandoverError("unknown_project", f"项目不存在: {project}")
        return path

    # ------------------------------------------------------------------ reads
    def list_projects(self) -> list[str]:
        if not os.path.isdir(self.projects_root):
            return []
        return sorted(
            name
            for name in os.listdir(self.projects_root)
            if _is_real_dir(os.path.join(self.projects_root, name))
        )

    def project_detail(self, project: str) -> dict:
        path = self._project_path(project)
        with self._project_lock(project):
            account = account_tree(path)
            dirs = []
            for name in sorted(os.listdir(path)):
                child = os.path.join(path, name)
                if _is_real_dir(child):
                    sub = account_tree(child)
                    dirs.append(
                        {
                            "name": name,
                            "usage_bytes": sub.usage_bytes,
                            "file_entries": sub.file_entries,
                            "unique_inodes": sub.unique_inodes,
                        }
                    )
            files = []
            for dev, ino, size, fpath in _walk_regular_files(path):
                try:
                    nlink = os.lstat(fpath).st_nlink
                except FileNotFoundError:
                    nlink = 0
                files.append(
                    {
                        "path": os.path.relpath(fpath, path).replace(os.sep, "/"),
                        "size_bytes": size,
                        "nlink": nlink,
                        "inode": ino,
                        "dev": dev,
                    }
                )
            files.sort(key=lambda item: item["path"])
        return {
            "name": project,
            "quota_bytes": self.quotas.get(project),
            "usage_bytes": account.usage_bytes,
            "available_bytes": (
                self.quotas[project] - account.usage_bytes
                if project in self.quotas
                else None
            ),
            "unique_inodes": account.unique_inodes,
            "file_entries": account.file_entries,
            "directories": dirs,
            "files": files,
        }

    def overview(self) -> list[dict]:
        return [self.project_detail(name) for name in self.list_projects()]

    def events(self) -> list[dict]:
        with self._events_lock:
            return list(self._events)

    def _record(self, event: dict) -> None:
        event.setdefault(
            "timestamp",
            datetime.now(timezone.utc).isoformat(timespec="seconds"),
        )
        with self._events_lock:
            event["id"] = len(self._events) + 1
            self._events.append(event)

    # ---------------------------------------------------------------- handover
    def handover(self, source: str, target: str, directory: str) -> dict:
        """Move artifact ``directory`` from ``source`` project to ``target``.

        On failure (quota, name conflict, vanished source) the source
        directory is left untouched in the source project.
        """
        safe_component(source)
        safe_component(target)
        safe_component(directory)
        if source == target:
            raise HandoverError(
                "invalid_handover", "接手项目必须与来源项目不同"
            )

        src_root = self._project_path(source)
        dst_root = self._project_path(target)
        src_dir = os.path.join(src_root, directory)
        dst_dir = os.path.join(dst_root, directory)
        if not _is_real_dir(src_dir):
            raise HandoverError(
                "directory_not_found",
                f"来源项目中不存在目录: {directory}",
            )

        # Phase 1: the potentially long accounting walk. No project locks are
        # held here, so other handovers targeting other projects (including
        # the same target project) can commit concurrently.
        if self.accounting_callback is not None:
            self.accounting_callback(src_dir)
        planned = account_tree(src_dir, self.per_file_callback)

        # Phase 2: short, serialised commit section.
        with self._commit_lock:
            lock_names = sorted({source, target})
            with ExitStack() as stack:
                for name in lock_names:
                    stack.enter_context(self._project_lock(name))

                # Revalidate against commit-time state, not accounting-time.
                if not _is_real_dir(src_dir):
                    err = HandoverError(
                        "directory_not_found",
                        f"目录在移交前已被移走: {directory}",
                    )
                    self._record(
                        {
                            "type": "handover",
                            "status": "failed",
                            "from": source,
                            "to": target,
                            "directory": directory,
                            "code": err.code,
                            "message": err.message,
                        }
                    )
                    raise err

                current = account_tree(src_dir)
                revalidated = current.inodes != planned.inodes
                planned = current

                if os.path.lexists(dst_dir):
                    err = HandoverError(
                        "name_conflict",
                        f"目标项目已存在同名目录: {directory}",
                        {"conflict_path": dst_dir},
                    )
                    self._record(
                        {
                            "type": "handover",
                            "status": "failed",
                            "from": source,
                            "to": target,
                            "directory": directory,
                            "code": err.code,
                            "message": err.message,
                        }
                    )
                    raise err

                src_before = account_tree(src_root)
                dst_before = account_tree(dst_root)

                # Inodes the target already owns (possibly via hard links)
                # must not be billed again.
                union_inodes = dict(dst_before.inodes)
                shared_keys = set(union_inodes).intersection(planned.inodes)
                shared_bytes = sum(planned.inodes[k] for k in shared_keys)
                union_inodes.update(planned.inodes)
                projected_usage = sum(union_inodes.values())
                delta_bytes = projected_usage - dst_before.usage_bytes

                quota = self.quotas.get(target)
                if quota is not None and projected_usage > quota:
                    err = HandoverError(
                        "quota_exceeded",
                        (
                            f"移交后 {target} 用量 {projected_usage} 字节 "
                            f"超过配额 {quota} 字节"
                        ),
                        {
                            "quota_bytes": quota,
                            "current_usage_bytes": dst_before.usage_bytes,
                            "projected_usage_bytes": projected_usage,
                            "delta_bytes": delta_bytes,
                        },
                    )
                    self._record(
                        {
                            "type": "handover",
                            "status": "failed",
                            "from": source,
                            "to": target,
                            "directory": directory,
                            "code": err.code,
                            "message": err.message,
                        }
                    )
                    raise err

                # Same volume -> atomic rename, hard links survive intact.
                try:
                    os.rename(src_dir, dst_dir)
                except OSError as exc:
                    raise HandoverError(
                        "rename_failed",
                        f"目录移动失败: {exc}",
                    ) from exc

                # Verify the post-rename reality matches the prediction.
                dst_after = account_tree(dst_root)
                if dst_after.usage_bytes != projected_usage:
                    # Best-effort rollback so the source never silently loses
                    # a directory.
                    try:
                        os.rename(dst_dir, src_dir)
                        rolled_back = True
                    except OSError:
                        rolled_back = False
                    raise HandoverError(
                        "verification_failed",
                        "移交后用量与核算结果不一致，已中止"
                        if rolled_back
                        else "移交后用量异常且回滚失败，需要人工介入",
                        {
                            "rolled_back": rolled_back,
                            "expected_bytes": projected_usage,
                            "actual_bytes": dst_after.usage_bytes,
                        },
                    )

                src_after = account_tree(src_root)

        result = {
            "status": "ok",
            "from": source,
            "to": target,
            "directory": directory,
            "moved_path": dst_dir,
            "revalidated_at_commit": revalidated,
            "moved_file_entries": planned.file_entries,
            "moved_unique_inodes": planned.unique_inodes,
            "shared_inodes": len(shared_keys),
            "shared_bytes": shared_bytes,
            "delta_bytes": delta_bytes,
            "before": {
                source: {"usage_bytes": src_before.usage_bytes},
                target: {"usage_bytes": dst_before.usage_bytes},
            },
            "after": {
                source: {"usage_bytes": src_after.usage_bytes},
                target: {"usage_bytes": dst_after.usage_bytes},
            },
        }
        self._record(
            {
                "type": "handover",
                "status": "success",
                "from": source,
                "to": target,
                "directory": directory,
                "delta_bytes": delta_bytes,
                "shared_bytes": shared_bytes,
            }
        )
        return result

    # ---------------------------------------------------- revision replacement
    def _record_revision(self, status: str, **fields) -> None:
        event = {"type": "revision", "status": status}
        event.update(fields)
        self._record(event)

    def replace_revision(self, project: str, rel_path: str, stream) -> dict:
        """Replace one regular file with an uploaded new revision.

        Every hard link *inside this project* that points at the original
        inode is repointed at the uploaded version and ends up sharing the
        single new inode; links in other projects keep the original inode and
        content. The update scope is recomputed at commit time from actual
        inode ownership. Failures roll back every link this call changed.
        """
        safe_component(project)
        rel = safe_relative_path(rel_path)
        proj_root = self._project_path(project)
        target = os.path.join(proj_root, *rel.split("/"))

        upload_path: Optional[str] = None
        journal_dir: Optional[str] = None

        try:
            # Phase 0: validate the selection. No project lock is held yet.
            try:
                sel_st = os.lstat(target)
            except FileNotFoundError:
                raise HandoverError(
                    "file_not_found", f"项目内不存在该文件: {rel}"
                )
            if not stat.S_ISREG(sel_st.st_mode):
                raise HandoverError(
                    "not_regular_file", f"所选路径不是常规文件: {rel}"
                )

            original_key = (sel_st.st_dev, sel_st.st_ino)
            original_size = sel_st.st_size

            # Phase 1: materialise the upload on the same volume. The long
            # byte transfer holds no lock, so handovers (including small
            # directories of this same project) can commit meanwhile.
            os.makedirs(self.uploads_dir, exist_ok=True)
            upload_path = os.path.join(self.uploads_dir, f"{uuid.uuid4().hex}.part")
            new_size = materialise_upload(stream, upload_path)
            up_st = os.stat(upload_path)
            if up_st.st_dev != original_key[0]:
                raise HandoverError(
                    "cross_device",
                    "上传暂存文件与项目不在同一文件系统，无法原子换版",
                )
            if self.revision_hook is not None:
                self.revision_hook("uploaded", {"project": project, "path": rel})

            # Phase 2: unlocked point-in-time scan of the project links that
            # currently share the original inode.
            scanned_links = find_inode_links(proj_root, original_key)
            if target not in scanned_links:
                raise HandoverError(
                    "target_changed",
                    "所选路径在扫描期间已不再指向原文件，本次换版退回",
                    {"path": rel},
                )
            if self.revision_hook is not None:
                self.revision_hook(
                    "scanned", {"project": project, "links": list(scanned_links)}
                )

            # Phase 3: serialised commit section. One revision at a time,
            # service-wide; handovers still interleave via project locks.
            with self._revision_lock:
                with self._project_lock(project):
                    if self.revision_hook is not None:
                        self.revision_hook(
                            "locked", {"project": project, "path": rel}
                        )

                    # 3a: the selected path must still point at the original.
                    try:
                        st2 = os.lstat(target)
                    except FileNotFoundError:
                        raise HandoverError(
                            "target_changed",
                            "所选路径在提交前已消失，本次换版退回",
                            {"path": rel},
                        )
                    if not stat.S_ISREG(st2.st_mode) or (
                        st2.st_dev,
                        st2.st_ino,
                    ) != original_key:
                        raise HandoverError(
                            "target_changed",
                            "所选路径已不再指向原文件，本次换版退回",
                            {"path": rel},
                        )

                    # 3b: recompute the update scope from actual ownership at
                    # commit time. A handover that landed during the unlocked
                    # phases may have moved links in or out of the project; as
                    # long as the selected path still targets the original
                    # inode, the revision proceeds with the current scope.
                    links = find_inode_links(proj_root, original_key)
                    if target not in links:
                        raise HandoverError(
                            "target_changed",
                            "提交时所选路径已不再指向原文件，本次换版退回",
                            {"path": rel},
                        )
                    scope_changed = links != scanned_links

                    # 3c: quota against the post-revision de-duplicated usage.
                    # The original inode is billed once today and leaves the
                    # project's inode set; the freshly uploaded inode (nlink 1,
                    # no other project reference) joins it.
                    before = account_tree(proj_root)
                    usage_before = before.usage_bytes
                    projected_usage = usage_before - original_size + new_size
                    delta_bytes = new_size - original_size
                    quota = self.quotas.get(project)
                    if quota is not None and projected_usage > quota:
                        raise HandoverError(
                            "quota_exceeded",
                            (
                                f"换版后 {project} 用量 {projected_usage} 字节 "
                                f"超过配额 {quota} 字节，本次换版退回"
                            ),
                            {
                                "quota_bytes": quota,
                                "current_usage_bytes": usage_before,
                                "projected_usage_bytes": projected_usage,
                                "delta_bytes": delta_bytes,
                            },
                        )

                    # 3d: repoint every link, with a hardlink rollback
                    # journal. Each backup is itself a hard link to the
                    # original inode, so the inode stays alive even while the
                    # project entries are being swapped.
                    journal_dir = os.path.join(
                        self.uploads_dir, f"rev-{uuid.uuid4().hex}"
                    )
                    os.makedirs(journal_dir)
                    changed: list[tuple[int, str]] = []

                    def _rollback() -> int:
                        restored = 0
                        for idx, link_path in changed:
                            backup = os.path.join(
                                journal_dir, f"link-{idx}"
                            )
                            tmp = (
                                f"{link_path}.revrestore-"
                                f"{uuid.uuid4().hex[:8]}"
                            )
                            os.link(backup, tmp)
                            os.replace(tmp, link_path)
                            restored += 1
                        return restored

                    try:
                        for idx, link_path in enumerate(links):
                            backup = os.path.join(journal_dir, f"link-{idx}")
                            os.link(link_path, backup)
                            if self.revision_hook is not None:
                                self.revision_hook(
                                    "replace",
                                    {"index": idx, "path": link_path},
                                )
                            if idx == 0:
                                # Atomic swap; the upload inode takes over the
                                # first directory entry.
                                os.replace(upload_path, link_path)
                            else:
                                tmp = (
                                    f"{link_path}.revtmp-"
                                    f"{uuid.uuid4().hex[:8]}"
                                )
                                os.link(links[0], tmp)
                                os.replace(tmp, link_path)
                            changed.append((idx, link_path))
                    except Exception as exc:  # noqa: BLE001
                        try:
                            restored = _rollback()
                            rolled_back = True
                        except OSError:
                            restored = len(changed)
                            rolled_back = False
                        raise HandoverError(
                            "revision_failed",
                            (
                                "换版中途失败，本次改动的硬链接已还原"
                                if rolled_back
                                else "换版中途失败且回滚未完成，需要人工介入"
                            ),
                            {
                                "rolled_back": rolled_back,
                                "restored_links": restored,
                                "changed_links": len(changed),
                            },
                        ) from exc

                    # 3e: verify the committed reality before declaring ok.
                    new_key = (os.lstat(links[0]).st_dev,
                               os.lstat(links[0]).st_ino)
                    for link_path in links:
                        vst = os.lstat(link_path)
                        if not stat.S_ISREG(vst.st_mode) or (
                            vst.st_dev,
                            vst.st_ino,
                        ) != new_key:
                            try:
                                _rollback()
                                rolled_back = True
                            except OSError:
                                rolled_back = False
                            raise HandoverError(
                                "revision_failed",
                                "换版后链接状态与预期不一致，已还原"
                                if rolled_back
                                else "换版后链接状态异常且回滚失败，需要人工介入",
                                {"rolled_back": rolled_back, "path": link_path},
                            )

                    after = account_tree(proj_root)
                    if after.usage_bytes != projected_usage:
                        try:
                            _rollback()
                            rolled_back = True
                        except OSError:
                            rolled_back = False
                        raise HandoverError(
                            "revision_failed",
                            "换版后去重用量与核算不一致，已还原"
                            if rolled_back
                            else "换版后用量异常且回滚失败，需要人工介入",
                            {
                                "rolled_back": rolled_back,
                                "expected_bytes": projected_usage,
                                "actual_bytes": after.usage_bytes,
                            },
                        )

                    updated_paths = [
                        os.path.relpath(p, proj_root).replace(os.sep, "/")
                        for p in links
                    ]

            result = {
                "status": "ok",
                "project": project,
                "path": rel,
                "updated_paths": updated_paths,
                "updated_links": len(links),
                "scope_changed_at_commit": scope_changed,
                "old_inode": list(original_key),
                "new_inode": list(new_key),
                "old_size": original_size,
                "new_size": new_size,
                "delta_bytes": delta_bytes,
                "usage_before": usage_before,
                "usage_after": after.usage_bytes,
                "projected_usage_bytes": projected_usage,
                "quota_bytes": quota,
            }
            self._record_revision(
                "success",
                project=project,
                path=rel,
                updated_links=len(links),
                updated_paths=updated_paths,
                scope_changed=scope_changed,
                delta_bytes=delta_bytes,
                old_size=original_size,
                new_size=new_size,
            )
            return result

        except HandoverError as exc:
            # Single failure-recording point for the whole revision call, so
            # every rejection/rollback is visible exactly once on the console.
            self._record_revision(
                "failed", project=project, path=rel,
                code=exc.code, message=exc.message,
            )
            raise
        finally:
            if upload_path is not None and os.path.lexists(upload_path):
                try:
                    os.unlink(upload_path)
                except OSError:
                    pass
            if journal_dir is not None and os.path.isdir(journal_dir):
                shutil.rmtree(journal_dir, ignore_errors=True)
