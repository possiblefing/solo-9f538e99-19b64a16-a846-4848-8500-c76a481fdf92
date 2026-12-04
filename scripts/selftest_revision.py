"""Self-test suite for file revision replacement.

Run inside the container (or locally with the app on PYTHONPATH)::

    python scripts/selftest_revision.py

Uses its own throw-away artifact root and the standard library only. It
verifies:

  R1. a revision repoints every in-project hard link at one new inode, while
      links owned by other projects keep the original inode/content;
  R2. multiple links inside one project still share one inode after revision;
  R3. quota is checked on the post-revision de-duplicated usage and an
      over-quota revision is rejected without touching any link;
  R4. unsafe / missing / non-regular selections are rejected;
  R5. mid-replacement failure restores every hard link this call changed;
  R6. handover interleaving: a small directory of the same project commits
      while a revision is in its unlocked scan phase, and the revision then
      commits against the recomputed actual ownership;
  R7. target changed between scan and commit -> the revision is rejected;
  R8. revisions are serialised service-wide (one at a time);
  R9. a second revision is independent and other projects stay on v1.
"""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from storage import HandoverError, Store, account_tree  # noqa: E402

PASS = 0
FAIL = 0


def check(label: str, condition: bool, detail: str = "") -> None:
    global PASS, FAIL
    if condition:
        PASS += 1
        print(f"  PASS  {label}")
    else:
        FAIL += 1
        print(f"  FAIL  {label} {detail}")


def write(path: str, size: int, tag: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    line = f"t:{tag}\n".encode()
    with open(path, "wb") as fh:
        left = size
        while left:
            chunk = line[: min(left, len(line))]
            fh.write(chunk)
            left -= len(chunk)


def link(src: str, dst: str) -> None:
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    os.link(src, dst)


def stream(data: bytes) -> io.BytesIO:
    return io.BytesIO(data)


def new_store(root: str, quotas: dict | None = None) -> Store:
    os.makedirs(os.path.join(root, "projects"), exist_ok=True)
    cfg = os.path.join(root, "config")
    os.makedirs(cfg, exist_ok=True)
    with open(os.path.join(cfg, "quotas.json"), "w", encoding="utf-8") as fh:
        json.dump(quotas or {}, fh)
    return Store(root=root)


def ino(path: str) -> int:
    return os.stat(path).st_ino


def read(path: str) -> bytes:
    with open(path, "rb") as fh:
        return fh.read()


def build_shared_layout(root: str) -> dict:
    """Three projects sharing one inode; project-a holds two links to it."""
    pa = os.path.join(root, "projects", "alpha")
    pb = os.path.join(root, "projects", "beta")
    pc = os.path.join(root, "projects", "gamma")
    shared = os.path.join(pa, "assets", "shared.bin")
    write(shared, 10_000, "shared-v1")
    link(shared, os.path.join(pa, "mirror", "shared-copy.bin"))
    link(shared, os.path.join(pb, "inbox", "shared.bin"))
    link(shared, os.path.join(pc, "rel", "vendor.bin"))
    # Unrelated regular files so projects have other inodes too.
    write(os.path.join(pa, "notes", "a.txt"), 3_000, "a")
    write(os.path.join(pb, "build", "b.bin"), 5_000, "b")
    return {
        "alpha": pa,
        "beta": pb,
        "gamma": pc,
        "shared": shared,
        "v1_ino": ino(shared),
    }


# --------------------------------------------------------------------- tests
def test_revision_repoints_in_project_only(root: str) -> None:
    print("\n[R1] 换版：本项目硬链接全部换版，其他项目保留原 inode/内容")
    store = new_store(root, quotas={"alpha": 10 ** 9, "beta": 10 ** 9, "gamma": 10 ** 9})
    lay = build_shared_layout(root)
    v1 = lay["v1_ino"]
    new_bytes = b"REV2-" + b"x" * 12_000

    result = store.replace_revision("alpha", "assets/shared.bin", stream(new_bytes))

    check("接口返回成功", result["status"] == "ok")
    check("报告更新 2 个本项目链接", result["updated_links"] == 2,
          str(result["updated_links"]))
    paths = sorted(result["updated_paths"])
    check("已更新路径正确",
          paths == ["assets/shared.bin", "mirror/shared-copy.bin"], str(paths))
    new_ino = ino(lay["shared"])
    check("所选文件已是新 inode", new_ino != v1, f"{new_ino} == {v1}")
    check("项目内第二个链接一起换版且共用新 inode",
          ino(os.path.join(lay["alpha"], "mirror", "shared-copy.bin")) == new_ino)
    check("beta 的链接仍是原 inode",
          ino(os.path.join(lay["beta"], "inbox", "shared.bin")) == v1)
    check("gamma 的链接仍是原 inode",
          ino(os.path.join(lay["gamma"], "rel", "vendor.bin")) == v1)
    check("beta 内容仍为 v1",
          read(os.path.join(lay["beta"], "inbox", "shared.bin")) != new_bytes)
    check("alpha 内容为新版", read(lay["shared"]) == new_bytes)
    check("新 inode 在 alpha 内链接数 = 2",
          os.stat(lay["shared"]).st_nlink == 2,
          str(os.stat(lay["shared"]).st_nlink))
    check("原 inode 仍被 beta/gamma 持有，链接数 = 2",
          os.stat(os.path.join(lay["beta"], "inbox", "shared.bin")).st_nlink == 2)
    # Billing: alpha inodes were shared(10000)+notes(3000); now 12003-ish new.
    detail = store.project_detail("alpha")
    expected_alpha = len(new_bytes) + 3_000
    check("alpha 按换版后去重用量计费",
          detail["usage_bytes"] == expected_alpha,
          f"{detail['usage_bytes']} != {expected_alpha}")
    check("beta 用量未变 = 15000",
          store.project_detail("beta")["usage_bytes"] == 15_000)
    check("成功换版事件已记录",
          any(e["type"] == "revision" and e["status"] == "success"
              for e in store.events()))


def test_revision_quota_rejected(root: str) -> None:
    print("\n[R3] 换版超配额：退回且原硬链接全部不动")
    # alpha holds 13000 logical bytes; quota 14000 leaves room only for +1000.
    store = new_store(root, quotas={"alpha": 14_000, "beta": 10 ** 9, "gamma": 10 ** 9})
    lay = build_shared_layout(root)
    v1 = lay["v1_ino"]
    too_big = b"Q" * 20_000
    try:
        store.replace_revision("alpha", "assets/shared.bin", stream(too_big))
        check("应抛出 quota_exceeded", False)
    except HandoverError as exc:
        check("错误码 = quota_exceeded", exc.code == "quota_exceeded", exc.code)
        d = exc.details
        check("携带核算明细",
              d.get("current_usage_bytes") == 13_000
              and d.get("projected_usage_bytes") == 23_000
              and d.get("delta_bytes") == 10_000
              and d.get("quota_bytes") == 14_000,
              str(d))
    check("所选文件仍是原 inode", ino(lay["shared"]) == v1)
    check("项目内第二链接仍是原 inode",
          ino(os.path.join(lay["alpha"], "mirror", "shared-copy.bin")) == v1)
    check("其他项目链接仍是原 inode",
          ino(os.path.join(lay["beta"], "inbox", "shared.bin")) == v1)
    check("alpha 用量未变化 = 13000",
          store.project_detail("alpha")["usage_bytes"] == 13_000)
    check("暂存目录无残留 .part",
          not any(n.endswith(".part")
                  for n in os.listdir(store.uploads_dir)))
    check("失败换版事件已记录",
          any(e["type"] == "revision" and e.get("code") == "quota_exceeded"
              for e in store.events()))


def test_revision_invalid_selection(root: str) -> None:
    print("\n[R4] 非法选择：路径穿越、缺失、非常规文件一律拒绝")
    store = new_store(root)
    build_shared_layout(root)
    for bad in ("../etc/passwd", "/absolute/path", "a/../../b", "", "..", "a//"):
        try:
            store.replace_revision("alpha", bad, stream(b"x"))
            check(f"拒绝相对路径 {bad!r}", False)
        except HandoverError as exc:
            check(f"拒绝相对路径 {bad!r} -> {exc.code}",
                  exc.code in {"invalid_path", "file_not_found"})
    try:
        store.replace_revision("alpha", "no/such/file.bin", stream(b"x"))
        check("缺失文件应拒绝", False)
    except HandoverError as exc:
        check("缺失文件错误码 = file_not_found",
              exc.code == "file_not_found", exc.code)
    # A symlink to the regular file is not a regular file itself.
    link_path = os.path.join(root, "projects", "alpha", "link-to-shared")
    os.symlink("assets/shared.bin", link_path)
    try:
        store.replace_revision("alpha", "link-to-shared", stream(b"x"))
        check("符号链接应拒绝", False)
    except HandoverError as exc:
        check("符号链接错误码 = not_regular_file",
              exc.code == "not_regular_file", exc.code)
    try:
        store.replace_revision("ghost-project", "assets/shared.bin", stream(b"x"))
        check("未知项目应拒绝", False)
    except HandoverError as exc:
        check("未知项目错误码 = unknown_project",
              exc.code == "unknown_project", exc.code)


def test_revision_rollback_on_mid_failure(root: str) -> None:
    print("\n[R5] 替换中途失败：本次改动的硬链接全部还原")
    store = new_store(root, quotas={"alpha": 10 ** 9, "beta": 10 ** 9, "gamma": 10 ** 9})
    lay = build_shared_layout(root)
    v1 = lay["v1_ino"]

    def hook(phase: str, payload: dict) -> None:
        # Fail when the second entry starts: the first directory entry has
        # already been swapped onto the new inode and must be rolled back.
        if phase == "replace" and payload.get("index") == 1:
            raise RuntimeError("simulated disk fault")

    store.revision_hook = hook
    try:
        store.replace_revision(
            "alpha", "assets/shared.bin", stream(b"Z" * 9_000)
        )
        check("应抛出 revision_failed", False)
    except HandoverError as exc:
        check("错误码 = revision_failed", exc.code == "revision_failed", exc.code)
        check("报告已回滚", exc.details.get("rolled_back") is True,
              str(exc.details))
        check("回滚链接数 = 1（仅本次已改动的条目）",
              exc.details.get("restored_links") == 1
              and exc.details.get("changed_links") == 1,
              str(exc.details))
    check("首个链接还原为原 inode", ino(lay["shared"]) == v1)
    check("第二个链接从未改动，仍是原 inode",
          ino(os.path.join(lay["alpha"], "mirror", "shared-copy.bin")) == v1)
    check("其他项目链接仍是原 inode",
          ino(os.path.join(lay["beta"], "inbox", "shared.bin")) == v1)
    check("alpha 用量未变化 = 13000",
          store.project_detail("alpha")["usage_bytes"] == 13_000)
    check("回滚日志目录已清理",
          not any(name.startswith("rev-")
                  for name in os.listdir(store.uploads_dir)))
    check("失败事件已记录",
          any(e["type"] == "revision" and e.get("code") == "revision_failed"
              for e in store.events()))


def test_revision_interleaved_with_handover(root: str) -> None:
    print("\n[R6] 移交交错：换版扫描期间同项目小目录先完成移交，随后按实际归属换版")
    store = new_store(
        root,
        quotas={"alpha": 10 ** 9, "beta": 10 ** 9, "gamma": 10 ** 9},
    )
    lay = build_shared_layout(root)
    v1 = lay["v1_ino"]
    # beta will hand a small directory (containing another v1 link) to alpha
    # while alpha's revision is parked in the scan phase.
    write(os.path.join(lay["beta"], "parcel", "note.txt"), 2_000, "parcel")
    link(
        os.path.join(lay["beta"], "inbox", "shared.bin"),
        os.path.join(lay["beta"], "parcel", "shared-again.bin"),
    )

    scanned = threading.Event()
    release = threading.Event()
    handover_done = threading.Event()

    def hook(phase: str, payload: dict) -> None:
        if phase == "scanned":
            scanned.set()
            release.wait(timeout=10)

    store.revision_hook = hook

    revision_error: list[BaseException] = []

    def revision_job() -> None:
        try:
            store.replace_revision(
                "alpha", "assets/shared.bin", stream(b"N" * 11_000)
            )
        except BaseException as exc:  # noqa: BLE001
            revision_error.append(exc)

    t = threading.Thread(target=revision_job)
    t.start()
    check("换版已进入扫描后等待", scanned.wait(timeout=5))

    start = time.monotonic()
    hresult = store.handover("beta", "alpha", "parcel")
    elapsed = time.monotonic() - start
    check("小目录在换版扫描期间完成移交（未被阻塞）",
          hresult["status"] == "ok" and elapsed < 5, f"elapsed={elapsed:.2f}s")
    check("parcel 已进入 alpha",
          os.path.isdir(os.path.join(lay["alpha"], "parcel")))
    handover_done.set()
    release.set()
    t.join(timeout=15)
    check("换版线程正常结束", not t.is_alive())
    check("换版无异常", not revision_error, str(revision_error))

    new_ino = ino(lay["shared"])
    check("换版后所选文件为新 inode", new_ino != v1)
    # The link handed over mid-flight belongs to alpha at commit time, so it
    # must be included in the actual update scope.
    arrived = os.path.join(lay["alpha"], "parcel", "shared-again.bin")
    check("交错期间移交进来的同 inode 链接也一起换版",
          ino(arrived) == new_ino, f"{ino(arrived)} != {new_ino}")
    check("alpha 原有两个链接均换版",
          ino(os.path.join(lay["alpha"], "mirror", "shared-copy.bin")) == new_ino)
    # beta still owns its original inbox link -> stays on v1.
    check("beta 自留链接仍指向原 inode",
          ino(os.path.join(lay["beta"], "inbox", "shared.bin")) == v1)
    check("gamma 链接仍指向原 inode",
          ino(os.path.join(lay["gamma"], "rel", "vendor.bin")) == v1)
    # Reconcile the reported usage against an independent fresh walk.
    detail = store.project_detail("alpha")
    independent = account_tree(lay["alpha"])
    check("alpha 接口用量与独立重算一致",
          detail["usage_bytes"] == independent.usage_bytes,
          f"{detail['usage_bytes']} != {independent.usage_bytes}")
    check("成功事件含一次移交、一次换版",
          sum(1 for e in store.events() if e["status"] == "success") == 2)


def test_revision_target_changed(root: str) -> None:
    print("\n[R7] 所选路径在提交前不再指向原文件：换版退回")
    store = new_store(root, quotas={"alpha": 10 ** 9, "beta": 10 ** 9, "gamma": 10 ** 9})
    lay = build_shared_layout(root)
    v1 = lay["v1_ino"]

    def hook(phase: str, payload: dict) -> None:
        if phase == "scanned":
            # Another actor replaces the selected directory entry with a
            # different regular file before the revision takes its lock.
            os.unlink(lay["shared"])
            write(lay["shared"], 4_000, "different-content")

    store.revision_hook = hook
    try:
        store.replace_revision(
            "alpha", "assets/shared.bin", stream(b"N" * 6_000)
        )
        check("应抛出 target_changed", False)
    except HandoverError as exc:
        check("错误码 = target_changed", exc.code == "target_changed", exc.code)
    check("替换进来的异内容文件保持不动",
          read(lay["shared"])[:1] == b"t")
    check("alpha 另一链接仍指向原 inode",
          ino(os.path.join(lay["alpha"], "mirror", "shared-copy.bin")) == v1)
    check("其他项目链接仍指向原 inode",
          ino(os.path.join(lay["beta"], "inbox", "shared.bin")) == v1)
    check("失败事件已记录",
          any(e.get("code") == "target_changed" for e in store.events()))


def test_revisions_serialised(root: str) -> None:
    print("\n[R8] 一次只处理一笔换版：换版提交段全局串行")
    store = new_store(root, quotas={"alpha": 10 ** 9, "beta": 10 ** 9})
    pa = os.path.join(root, "projects", "alpha")
    pb = os.path.join(root, "projects", "beta")
    write(os.path.join(pa, "d", "f1.bin"), 5_000, "f1")
    write(os.path.join(pb, "d", "f2.bin"), 5_000, "f2")

    in_commit = threading.Event()
    release = threading.Event()
    order: list[str] = []
    order_lock = threading.Lock()

    def hook(phase: str, payload: dict) -> None:
        if phase == "locked":
            with order_lock:
                order.append("start:" + payload["project"])
            in_commit.set()
            release.wait(timeout=10)
            with order_lock:
                order.append("end:" + payload["project"])

    store.revision_hook = hook
    errors: list[BaseException] = []

    def job(project: str, path: str, data: bytes) -> None:
        try:
            store.replace_revision(project, path, stream(data))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    t1 = threading.Thread(
        target=job, args=("alpha", "d/f1.bin", b"A" * 6_000)
    )
    t2 = threading.Thread(
        target=job, args=("beta", "d/f2.bin", b"B" * 7_000)
    )
    t1.start()
    check("第一笔换版进入提交段", in_commit.wait(timeout=5))
    t2.start()
    # Give t2 a chance to reach (and block on) the revision lock.
    time.sleep(0.3)
    check("第二笔在第一笔结束前不得进入提交段",
          order == ["start:alpha"], str(order))
    release.set()
    t1.join(timeout=15)
    t2.join(timeout=15)
    check("两个线程均结束", not t1.is_alive() and not t2.is_alive())
    check("无异常", not errors, str(errors))
    check("提交段严格串行（start/end 不交错）",
          order[0] == "start:alpha" and order[1] == "end:alpha"
          and order[2] == "start:beta" and order[3] == "end:beta",
          str(order))
    check("两笔换版各自生效",
          read(os.path.join(pa, "d", "f1.bin")) == b"A" * 6_000
          and read(os.path.join(pb, "d", "f2.bin")) == b"B" * 7_000)


def test_second_revision_independent(root: str) -> None:
    print("\n[R9] 再次换版独立生效，其他项目始终保留 v1")
    store = new_store(root, quotas={"alpha": 10 ** 9, "beta": 10 ** 9, "gamma": 10 ** 9})
    lay = build_shared_layout(root)
    v1 = lay["v1_ino"]
    r2 = store.replace_revision(
        "alpha", "assets/shared.bin", stream(b"2" * 11_000)
    )
    ino2 = ino(lay["shared"])
    r3 = store.replace_revision(
        "alpha", "assets/shared.bin", stream(b"3" * 9_500)
    )
    ino3 = ino(lay["shared"])
    check("第二次换版产生第三个 inode", ino3 != ino2 and ino2 != v1)
    check("alpha 两个链接始终共用当前 inode",
          ino(os.path.join(lay["alpha"], "mirror", "shared-copy.bin")) == ino3)
    check("beta/gamma 自始至终仍是 v1 inode",
          ino(os.path.join(lay["beta"], "inbox", "shared.bin")) == v1
          and ino(os.path.join(lay["gamma"], "rel", "vendor.bin")) == v1)
    check("两次事件都记录了更新路径",
          all(len(e.get("updated_paths", [])) == 2
              for e in store.events()
              if e["type"] == "revision" and e["status"] == "success"))
    check("第二次换版用量核算正确（9500 + 3000）",
          r3["usage_after"] == 12_500, str(r3["usage_after"]))


def test_revision_smaller_version_frees_quota(root: str) -> None:
    print("\n[R10] 换版后变小：配额余量增加且去重用量正确")
    store = new_store(root, quotas={"alpha": 14_000, "beta": 10 ** 9, "gamma": 10 ** 9})
    lay = build_shared_layout(root)  # alpha usage = 13000
    result = store.replace_revision(
        "alpha", "assets/shared.bin", stream(b"s" * 4_000)
    )
    check("增量为负", result["delta_bytes"] == -6_000, str(result["delta_bytes"]))
    check("换版后用量 = 7000", result["usage_after"] == 7_000,
          str(result["usage_after"]))
    check("接口重算一致",
          store.project_detail("alpha")["usage_bytes"] == 7_000)
    check("其他项目用量不变（beta=15000）",
          store.project_detail("beta")["usage_bytes"] == 15_000)
    check("beta 链接仍为原 inode",
          ino(os.path.join(lay["beta"], "inbox", "shared.bin")) == lay["v1_ino"])


def test_revision_failure_events_not_swallowed(root: str) -> None:
    print("\n[R11] 同路径多次失败/重试：每次失败都独立记录一条事件")
    # alpha usage = 13000; quota 14000 rejects a 20000-byte revision.
    store = new_store(root, quotas={"alpha": 14_000, "beta": 10 ** 9, "gamma": 10 ** 9})
    lay = build_shared_layout(root)

    def failed_revisions() -> list[dict]:
        return [
            e for e in store.events()
            if e["type"] == "revision" and e["status"] == "failed"
            and e.get("path") == "assets/shared.bin"
        ]

    for _ in range(2):
        try:
            store.replace_revision(
                "alpha", "assets/shared.bin", stream(b"Q" * 20_000)
            )
            check("应抛出 quota_exceeded", False)
        except HandoverError as exc:
            check("超额错误码 quota_exceeded", exc.code == "quota_exceeded")
    check("两次失败各记录一条（共 2 条）", len(failed_revisions()) == 2,
          str(len(failed_revisions())))

    # A successful retry in between must not suppress a later failure record.
    ok = store.replace_revision(
        "alpha", "assets/shared.bin", stream(b"n" * 9_000)
    )
    check("重试成功", ok["status"] == "ok" and ok["usage_after"] == 12_000,
          str(ok.get("usage_after")))
    # New version is 9000; quota 14000 leaves room only for +5000, so another
    # 20000-byte revision is over quota again.
    try:
        store.replace_revision(
            "alpha", "assets/shared.bin", stream(b"Q" * 20_000)
        )
        check("应再次抛出 quota_exceeded", False)
    except HandoverError as exc:
        check("再次超额错误码 quota_exceeded", exc.code == "quota_exceeded")
    check("第三次失败仍被记录（共 3 条失败事件）",
          len(failed_revisions()) == 3, str(len(failed_revisions())))
    check("原文件当前仍是上一次成功换版的内容（9000 字节）",
          os.path.getsize(lay["shared"]) == 9_000)


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="revision-selftest-") as tmp:
        tests = [
            test_revision_repoints_in_project_only,
            test_revision_quota_rejected,
            test_revision_invalid_selection,
            test_revision_rollback_on_mid_failure,
            test_revision_interleaved_with_handover,
            test_revision_target_changed,
            test_revisions_serialised,
            test_second_revision_independent,
            test_revision_smaller_version_frees_quota,
            test_revision_failure_events_not_swallowed,
        ]
        for idx, fn in enumerate(tests):
            case_root = os.path.join(tmp, f"case{idx}")
            os.makedirs(case_root, exist_ok=True)
            fn(case_root)
    print(f"\n结果: {PASS} 通过, {FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
