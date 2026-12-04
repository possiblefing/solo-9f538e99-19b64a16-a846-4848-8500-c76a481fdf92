# 共享制品盘 · 目录移交台与文件换版

同一数据卷上的多个制品项目通过**硬链接**共用文件。本服务提供 Flask 网页，
查看各项目配额/用量，把制品目录在项目之间移交，并对选定常规文件**上传新版换版**。

## 计费模型

- 项目用量 = 项目目录下所有可达**常规文件**按 `(st_dev, st_ino)` 去重后的
  `st_size` 之和。同一 inode 在一个项目内无论有多少个硬链接，只计一次逻辑字节。
- 跨项目的硬链接各自独立计费（两个项目都看得到这份文件），但磁盘只占一份。
- 符号链接不计入（不拥有本卷字节）。

## 文件换版语义

在网页选定项目与项目内**相对路径**的一个常规文件，上传新版后：

1. **本项目内指向原 inode 的所有硬链接一起换版**，换版后仍共用同一个新 inode；
   其他项目的链接继续指向原 inode、保留原内容（原 inode 的链接计数相应下降，
   只有当所有项目都不再引用它时才真正回收）。
2. **上传与查找链接期间不持项目锁**：新版先流式落到同卷暂存目录，再无锁扫描
   本项目所有指向原 inode 的链接；这期间同一项目的小目录移交可以先完成。
3. **提交时按实际归属重新确定更新范围**：若一次交错移交改变了其他链接的归属
   （链接被移入/移出本项目），只要所选相对路径仍指向原文件、盘面随后稳定，
   就用本次上传继续换版，更新范围以提交时重扫结果为准。
4. **所选路径不再指向原文件**（被删、被换成别的 inode、变成非常规文件）→
   `target_changed` 退回；**换版后去重用量超配额** → `quota_exceeded` 退回。
   两种退回都不改动任何硬链接。
5. 配额按**换版后的去重用量**检查：`换版后用量 = 当前用量 − 原文件大小 +
   新版大小`（原 inode 在本项目去重集合中离开，新 inode 加入）。
6. **替换中途失败则还原本次改动的硬链接**：每个被改链接先在暂存区建原 inode
   的硬链接备份（回滚日志），逐条原子 `rename(2)` 切换；任一步失败即按日志
   还原，未改动的链接从不触碰。
7. **一次只处理一笔换版**：服务级换版锁串行化换版提交段；移交只取项目锁，
   仍可与换版的上传/扫描阶段交错。

## 移交语义

1. **核算阶段不持锁**：遍历来源目录统计 inode/字节，期间其他项目（甚至同一目标
   项目）的小目录移交可以正常完成。
2. **提交阶段**取短临界区（全局提交锁 + 按项目名排序的项目锁，杜绝死锁），
   并按**提交时的实际状态**重新核算：
   - 目标已存在同名目录 → `name_conflict`，原目录留在来源项目；
   - 移交后预计用量 > 目标配额 → `quota_exceeded`，原目录留在来源项目；
   - 目标已持有的 inode（硬链接共享）自动从增量中剔除（`shared_bytes`）。
3. 检查通过后用同卷 `rename(2)` 移动目录——硬链接全部保留；移动后再次独立遍历
   目标项目，与预计值核对，不一致则回滚。

## 快速启动（Docker Compose）

```bash
docker compose up --build
# 打开 http://localhost:8000
```

- 命名卷 `artifact-data` 挂载到容器 `/data`，三个样例项目和它们共享的硬链接
  都在这一个卷上，保证移交是同文件系统 rename。
- 容器启动时 `entrypoint.sh` 幂等执行 `scripts/init_data.py` 预置样例数据，
  然后用 gunicorn（1 worker / 8 线程）启动服务。单进程保证进程内锁即为权威锁，
  线程提供真实并发。

样例项目（配额可在 `scripts/init_data.py` 调整，写入 `/data/config/quotas.json`）：

| 项目 | 配额 | 预置内容 |
| --- | --- | --- |
| project-a | 8 MiB | blueprints/、shared-assets/（logo、font） |
| project-b | 6 MiB | builds/、shared-assets/（与 a 共享 logo/font 的硬链接） |
| project-c | 3 MiB | releases/（含指向同一 logo inode 的第三个硬链接） |

另外预置 `shared-assets/version.txt`：同一个 inode 在三个项目共 4 个硬链接
（project-a 内 2 个、project-b/project-c 各 1 个），专用于演示换版——从任一
项目上传新版，只切换该项目的链接，其余项目仍读到 v1。

## HTTP API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 移交台与换版页面 |
| GET | `/api/projects` | 全部项目的配额、用量、目录与常规文件清单（含相对路径、inode、链接数） |
| POST | `/api/handover` | 入参 JSON `{source,target,directory}`，执行移交 |
| POST | `/api/revision` | `multipart/form-data`：`project`、`path`（项目内相对路径）、`file`，执行换版 |
| GET | `/api/events` | 最近 100 条事件（移交/换版，成功/失败） |

`/api/revision` 成功返回 `updated_paths`（本次实际换版的全部路径）、
`updated_links`、`old_inode/new_inode`、`delta_bytes`、`usage_before/after`、
`scope_changed_at_commit`（提交时归属是否发生过变化）。失败返回 HTTP 400/409/413，
JSON 含 `code`（换版：`quota_exceeded` / `target_changed` / `file_not_found` /
`not_regular_file` / `invalid_path` / `invalid_upload` / `revision_failed` /
`cross_device`；移交：`quota_exceeded` / `name_conflict` / `directory_not_found` /
`invalid_name` / `unknown_project` 等）。上传大小上限由环境变量
`MAX_UPLOAD_BYTES` 控制，默认 64 MiB。

## 自测

```bash
# 容器内（推荐，等价于 Compose 环境）
docker compose run --rm artifact-console python /app/scripts/selftest.py
docker compose run --rm artifact-console python /app/scripts/selftest_revision.py

# 或本地（仅需 Python 3.11，自测只用标准库）
python scripts/selftest.py
python scripts/selftest_revision.py
```

- `selftest.py`：inode 去重、跨项目硬链接、rename 后硬链接保留、超额/重名拒绝且
  来源不动、共享 inode 增量剔除、大目录核算期间小目录并发先入同一目标、同来源
  竞争一成一败、非法路径拒绝（56 项）。
- `selftest_revision.py`：换版只切本项目链接且其他项目保留原 inode/内容、项目内
  多链接换版后仍共用一个 inode、超额退回且原链接不动、非法/缺失/符号链接拒绝、
  中途失败按回滚日志还原、换版扫描期间同项目小目录先移交并按实际归属换版、
  所选路径改指他物则 `target_changed` 退回、换版提交段全局串行、二次换版独立、
  换版变小释放配额、同路径多次失败/重试的事件均独立记录（80 项）。
- `e2e_http.py`（需 Flask）：经真实 WSGI 栈验证页面、multipart 上传换版、
  409/400 状态码、移交共存、事件流与暂存区清理（20 项）。

## 目录结构

```
app/__init__.py           包标识（使 gunicorn "app.web:app" 可导入）
app/storage.py            存储层：遍历计费、锁、移交、文件换版与回滚
app/web.py                Flask API（兼容包导入与顶层导入两种方式）
app/templates/index.html  页面（原生 JS）：移交表单、换版表单、文件清单与结果
scripts/init_data.py      幂等预置三个样例项目、硬链接与换版演示文件
scripts/selftest.py       移交自测套件
scripts/selftest_revision.py  换版自测套件
scripts/e2e_http.py       Flask WSGI 端到端检查
Dockerfile / docker-compose.yml / entrypoint.sh
```

> 注：基线 `entrypoint.sh` 以包路径 `app.web:app` 启动，但 `app/` 缺少
> `__init__.py` 且 `web.py` 使用顶层 `from storage import ...`，容器内 gunicorn
> 无法引导。本次已新增 `app/__init__.py` 并把导入改为“包相对导入优先、顶层导入
> 兜底”，两种启动方式与现有自测脚本均可用。
