"""End-to-end HTTP checks for the Flask console (standard library + Flask).

Exercises the real WSGI stack via Flask's test client: project listing,
multipart revision upload, handover, events and rejection status codes.
Run with a Python that has Flask installed::

    python scripts/e2e_http.py
"""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from web import create_app  # noqa: E402

PASS = 0
FAIL = 0


def check(label, condition, detail=""):
    global PASS, FAIL
    if condition:
        PASS += 1
        print(f"  PASS  {label}")
    else:
        FAIL += 1
        print(f"  FAIL  {label} {detail}")


def write(path, size, tag):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        line = f"t:{tag}\n".encode()
        left = size
        while left:
            chunk = line[: min(left, len(line))]
            fh.write(chunk)
            left -= len(chunk)


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="e2e-") as root:
        projects = os.path.join(root, "projects")
        for name in ("alpha", "beta", "gamma"):
            os.makedirs(os.path.join(projects, name))
        os.makedirs(os.path.join(root, "config"))
        with open(os.path.join(root, "config", "quotas.json"), "w") as fh:
            json.dump({"alpha": 10_000_000, "beta": 10_000_000,
                       "gamma": 20_000}, fh)

        shared = os.path.join(projects, "alpha", "assets", "shared.bin")
        write(shared, 10_000, "v1")
        os.link(shared, os.path.join(projects, "alpha", "mirror.bin"))
        os.link(shared, os.path.join(projects, "beta", "shared.bin"))
        os.link(shared, os.path.join(projects, "gamma", "vendor.bin"))
        v1 = os.stat(shared).st_ino

        os.environ["ARTIFACT_ROOT"] = root
        os.environ["QUOTA_FILE"] = os.path.join(root, "config", "quotas.json")
        app = create_app()
        client = app.test_client()

        print("\n[E1] 页面与项目清单")
        page = client.get("/")
        check("GET / 返回 200 且含换版表单",
              page.status_code == 200 and b"revision-form" in page.data)
        r = client.get("/api/projects")
        data = r.get_json()
        check("GET /api/projects 200", r.status_code == 200)
        alpha = next(p for p in data["projects"] if p["name"] == "alpha")
        shared_entries = [f for f in alpha["files"]
                          if f["path"] in ("assets/shared.bin", "mirror.bin")]
        check("文件清单含相对路径，且 alpha 内同 inode 有两个链接条目",
              len(shared_entries) == 2
              and len({f["inode"] for f in shared_entries}) == 1
              and all(f["nlink"] == 4 for f in shared_entries),
              str(alpha["files"]))

        print("\n[E2] multipart 上传换版")
        new_bytes = b"HTTP-REV2-" + b"k" * 12_000
        resp = client.post(
            "/api/revision",
            data={
                "project": "alpha",
                "path": "assets/shared.bin",
                "file": (io.BytesIO(new_bytes), "new-version.bin"),
            },
            content_type="multipart/form-data",
        )
        check("POST /api/revision 200", resp.status_code == 200,
              resp.get_data(as_text=True))
        body = resp.get_json()
        check("返回更新路径 2 条",
              sorted(body["updated_paths"]) ==
              ["assets/shared.bin", "mirror.bin"], str(body))
        check("所选文件内容已更新", open(shared, "rb").read() == new_bytes)
        new_ino = os.stat(shared).st_ino
        check("alpha 内两链接共用新 inode",
              os.stat(os.path.join(projects, "alpha", "mirror.bin")).st_ino
              == new_ino != v1)
        check("beta/gamma 仍为原 inode",
              os.stat(os.path.join(projects, "beta", "shared.bin")).st_ino == v1
              and os.stat(os.path.join(projects, "gamma", "vendor.bin")).st_ino
              == v1)

        print("\n[E3] 超配额换版返回 409 且原链接不动")
        big = b"Q" * 50_000  # gamma usage 10000 -> would become 50000 > 20000
        resp = client.post(
            "/api/revision",
            data={
                "project": "gamma",
                "path": "vendor.bin",
                "file": (io.BytesIO(big), "big.bin"),
            },
            content_type="multipart/form-data",
        )
        check("超额返回 409", resp.status_code == 409,
              resp.get_data(as_text=True))
        check("错误码 quota_exceeded",
              resp.get_json()["code"] == "quota_exceeded")
        check("gamma 链接仍为原 inode",
              os.stat(os.path.join(projects, "gamma", "vendor.bin")).st_ino
              == v1)

        print("\n[E4] 非法路径/缺失文件返回 400")
        resp = client.post(
            "/api/revision",
            data={"project": "alpha", "path": "../escape.bin",
                  "file": (io.BytesIO(b"x"), "x")},
            content_type="multipart/form-data",
        )
        check("路径穿越 400 invalid_path",
              resp.status_code == 400
              and resp.get_json()["code"] == "invalid_path",
              resp.get_data(as_text=True))
        resp = client.post(
            "/api/revision",
            data={"project": "alpha", "path": "nope.bin",
                  "file": (io.BytesIO(b"x"), "x")},
            content_type="multipart/form-data",
        )
        check("缺失文件 400 file_not_found",
              resp.status_code == 400
              and resp.get_json()["code"] == "file_not_found")
        resp = client.post(
            "/api/revision",
            data={"project": "alpha", "path": "assets/shared.bin"},
            content_type="multipart/form-data",
        )
        check("缺少文件 400 invalid_upload",
              resp.status_code == 400
              and resp.get_json()["code"] == "invalid_upload")

        print("\n[E5] 移交接口仍工作且与换版共存")
        os.makedirs(os.path.join(projects, "beta", "parcel"))
        write(os.path.join(projects, "beta", "parcel", "note.txt"), 2_000, "p")
        resp = client.post("/api/handover",
                           json={"source": "beta", "target": "gamma",
                                 "directory": "parcel"})
        check("移交 200", resp.status_code == 200,
              resp.get_data(as_text=True))
        check("parcel 已到 gamma",
              os.path.isdir(os.path.join(projects, "gamma", "parcel")))

        print("\n[E6] 事件流同时包含换版与移交")
        events = client.get("/api/events").get_json()["events"]
        kinds = {(e["type"], e["status"]) for e in events}
        check("含成功/失败换版事件",
              ("revision", "success") in kinds
              and ("revision", "failed") in kinds, str(kinds))
        check("含成功移交事件", ("handover", "success") in kinds, str(kinds))
        rev_ok = next(e for e in events
                      if e["type"] == "revision" and e["status"] == "success")
        check("换版事件带 updated_paths",
              rev_ok.get("updated_paths") ==
              ["assets/shared.bin", "mirror.bin"], str(rev_ok))

        print("\n[E7] 暂存区无残留")
        leftovers = []
        for dirpath, _dirs, names in os.walk(os.path.join(root, "tmp")):
            leftovers.extend(os.path.join(dirpath, n) for n in names)
        check("uploads 下无 .part / 日志残留", not leftovers, str(leftovers))

    print(f"\n结果: {PASS} 通过, {FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
