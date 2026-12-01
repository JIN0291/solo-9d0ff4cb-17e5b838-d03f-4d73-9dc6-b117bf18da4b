# 发布核验与线上发布服务

两部分能力：

1. **发布前双路径 GCC 核验**：按发布号接收**单文件 C 源码**，每次核验取同一份源码快照，
   在两个**干净目录**里各用 GCC 编译一次，且传给 GCC 的**源码绝对路径互不相同**；
   两个可执行文件**逐字节一致**才开放下载。编译失败会指明是哪一次出错，产物不同会报告首个差异位置。
2. **线上发布与回退**：按发布号维护“线上版 / 回退版 / 切换编号”（编号初始为 0）。
   上线分两阶段（受理 prepare → 提交 commit），请求带核验代次、产物 SHA256 与所见编号做乐观并发控制；
   回退必须带当前编号、有回退版才交换两版；设备从**独立入口**下载当前线上版，
   传输中的旧文件等传输结束再清理。

## 业务规则与实现对应

### 发布前核验

| 规则 | 实现 |
| --- | --- |
| 按发布号接收单文件 C 源码 | `POST /releases/{release_id}/source`（multipart 上传） |
| 同一份源码编译两次 | 上传时先落盘为不可变快照 `gen{N}/source.c`，两次编译都从该快照复制 |
| 两个干净目录、绝对路径不同 | 每次核验新建并清空 `gen{N}/build1`、`gen{N}/build2`，GCC 分别收到 `…/build1/source.c` 与 `…/build2/source.c` |
| 逐字节一致才开放下载 | 通过后才生成 `artifact-genN.bin`，`GET /releases/{id}/download` 仅在产物存在时返回 200，否则 409 |
| 编译失败指明哪次出错 | 结果中给出 `failed_attempt`（1 或 2）与该次 GCC 的 stderr；第一次失败时第二次跳过 |
| 产物不同报告首个差异位置 | 分块逐字节扫描，返回首个差异偏移（十进制/十六进制）、两侧字节值与上下文；长度不同也会报告 |
| 核验期间可替换同一发布号源码 | 每次上传 `generation + 1`，立即删除旧下载产物并发起新一代核验 |
| 换稿即关闭旧下载 | 上传处理在锁内先 `unlink` 旧产物、置空 `artifact_path`，随后才返回 |
| 旧核验晚结束不改写当前状态 | 后台任务结束时比对自己的代次与当前代次，过期则丢弃结果并清理自身快照，绝不回写状态/重开下载 |

### 线上发布

| 规则 | 实现 |
| --- | --- |
| 按发布号查询线上版、回退版、切换编号，初始编号为 0 | `GET /releases/{id}/publish`；未发生过切换时返回 `switch_no=0`、两版均为 `null` |
| 设备从独立入口下载线上版 | `GET /devices/releases/{id}/current`，与核验下载入口 `/releases/{id}/download` 完全分离 |
| 上线请求带核验代次、产物 SHA256、所见编号 | `POST /releases/{id}/publish/prepare`，JSON 体 `generation` / `artifact_sha256` / `observed_switch` |
| 受理时选中当前通过核验的产物 | prepare 在锁内校验：编号匹配 + 当前代次与请求一致 + 当前状态 `passed` + 落盘产物实际 SHA256 与声明一致；通过后把该产物复制进独立的内容寻址发布存储并记为 `pending` |
| 准备期间照常换稿和下载，换稿后仍可上线已选中文件 | 发布存储位于 `/data/publish/`，与核验目录 `/data/releases/` 分离；换稿只清理核验目录，`pending` 已选中的文件不受影响 |
| 准备失败或提交时编号已变 -> 请求失败，保留当时的线上版和回退版 | prepare 任一校验失败返回 409 且不改状态；`POST .../publish/commit` 复核 `observed_switch`，不符返回 409，线上版/回退版原样保留 |
| 上线成功把原线上版留作回退版 | commit 成功：新文件成为线上版，原线上版（如有）成为回退版，`switch_no + 1`；首次上线回退版为空 |
| 回退须带当前编号，有回退版才交换两版 | `POST /releases/{id}/rollback`；编号不符 409、无回退版 409；通过则线上版与回退版交换、`switch_no + 1` |
| 每次成功切换编号加一 | 上线与回退共用同一计数器，初始 0，只增不减 |
| 已受理的下载须完整取得选中的文件 | 设备下载在锁内选定文件并登记到 `ACTIVE_DOWNLOADS`；回收器跳过活动下载持有的文件，`StreamingResponse` 的 `finally` 在传输结束（含客户端断开）后才释放引用 |
| 新下载取当前线上版 | 每次请求在锁内解析当时的线上版与存储路径，并经响应头 `X-Switch-No` / `X-Artifact-Sha256` 回显 |
| 线上只留两版，仍在传输的旧文件等传输结束再清理 | 每次切换后按引用回收发布存储：仅保留线上版、回退版与一个待提交 pending；无引用且无活动下载的文件删除，被活动下载持有的等其 `finally` 再次触发回收时清理 |

并发模型：单 uvicorn worker + 全局 `asyncio.Lock` 保护全部状态；GCC、文件哈希与复制等
阻塞操作通过 `asyncio.to_thread` 在线程池执行，不阻塞事件循环。状态保存在进程内存，
文件落盘到 `/data`（Docker 命名卷）：核验目录 `releases/` 与发布存储 `publish/` 相互独立。

## 目录结构

```
app/
  __init__.py
  main.py          FastAPI 装配、/ 与 /health
  state.py         共享配置、全局锁、发布号记录与路径约定
  verification.py  双路径 GCC 核验与 /releases/* 路由
  publishing.py    两阶段上线、回退、设备独立下载入口与发布存储回收
Dockerfile         基于 gcc:14，内含 GCC + Python + 依赖
docker-compose.yml 一键启动，命名卷持久化 /data
requirements.txt   Python 依赖（版本固定）
samples/
  hello_pass.c         样例 1：预期通过（产物逐字节一致）
  path_mismatch.c      样例 2：预期 mismatch（__FILE__ 嵌入不同绝对路径）
  compile_fail.c       样例 3：预期 failed（第 1 次编译即报错）
scripts/self_test.py   端到端自测（109 项检查，纯标准库）
```

## 用 Docker Compose 启动

```bash
docker compose up --build
# 服务监听 http://localhost:8000
```

镜像内已包含 GCC（核验工具）和全部 Python 依赖。`docker-compose.yml` 里
`VERIFY_DELAY_SECONDS=2` 会让每次核验开始前固定等待 2 秒，方便在界面上演示
“核验期间换稿”；生产环境可设为 0。`DOWNLOAD_CHUNK_DELAY_SECONDS` 默认 0，
仅在需要演示“跨切换下载”时设为 0.2 之类的小值拉长传输窗口。

## 在 /docs 演示

打开 <http://localhost:8000/docs>（Swagger UI）。

### A. 核验流程

1. `POST /releases/{release_id}/source`：`release_id` 填例如 `demo`，
   `source` 选择 `samples/hello_pass.c`，Execute。响应中 `status=verifying`、`download_open=false`。
2. `GET /releases/{release_id}`：几秒后看到 `status=passed`，
   `latest_verification.attempts` 里两次编译的 `source_path` 分别位于 `build1`、`build2`，
   两个 SHA256 相同，`download_open=true`。记下 `latest_verification.sha256_attempt1`。
3. `GET /releases/{release_id}/download`：下载核验侧 ELF（响应头带代次文件名）。

### B. 上线、回退与设备下载

4. `GET /releases/{release_id}/publish`：初始 `switch_no=0`，`online` / `rollback` / `pending` 均为 `null`。
5. `POST /releases/{release_id}/publish/prepare`，请求体：
   ```json
   {"generation": 1, "artifact_sha256": "<第 2 步记下的 sha256>", "observed_switch": 0}
   ```
   返回 202，`pending` 即受理时选中的文件。
6. 此时可再次调用上传接口换稿（例如选 `path_mismatch.c`）——核验侧代次前进、旧下载关闭，
   但 `GET .../publish` 里的 `pending` 仍指向第 5 步选中的产物。
7. `POST /releases/{release_id}/publish/commit`，请求体 `{"observed_switch": 0}`：
   上线成功，`switch_no` 变为 1，`online` 为选中产物，`rollback` 仍为 `null`。
   若先用旧编号（不等于当前编号）提交，会得到 409 且现网不变。
8. `GET /devices/releases/{release_id}/current`：设备独立入口下载当前线上版，
   响应头 `X-Switch-No`、`X-Artifact-Sha256` 标识本次下载对应的版本。
9. 再上传一版可通过核验的源码并 prepare + commit（`observed_switch=1`）：
   `switch_no=2`，原线上版自动成为 `rollback`。
10. `POST /releases/{release_id}/rollback`，请求体 `{"observed_switch": 2}`：
    线上版与回退版交换，`switch_no=3`；带旧编号调用则 409。
11. 跨切换下载演示：先发起一次设备下载（大文件或配合 `DOWNLOAD_CHUNK_DELAY_SECONDS`），
    传输途中执行回退/上线：在途连接仍完整拿到切换前选中的文件，新下载立即取新线上版；
    传输结束后失去引用的旧文件才从发布存储清理。

## API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查，回显 GCC 路径与发布存储目录 |
| GET | `/releases` | 列出全部发布号核验状态 |
| POST | `/releases/{release_id}/source` | 上传/替换源码并自动发起核验（201） |
| GET | `/releases/{release_id}` | 查询核验状态与最近一次核验详情 |
| GET | `/releases/{release_id}/download` | 下载核验通过的产物（未开放时 409） |
| GET | `/releases/{release_id}/publish` | 查询线上版、回退版、pending 与切换编号 |
| POST | `/releases/{release_id}/publish/prepare` | 上线第一步：受理并选中当前通过核验的产物（202） |
| POST | `/releases/{release_id}/publish/commit` | 上线第二步：凭所见编号提交切换 |
| POST | `/releases/{release_id}/rollback` | 回退：交换线上版与回退版并编号加一 |
| GET | `/devices/releases/{release_id}/current` | 设备独立下载入口：当前线上版 |
| GET | `/debug/active-downloads` | 调试：活动设备下载引用（不在 Swagger 展示，自测用） |

`release_id` 限 1–64 位字母、数字、点、下划线、短横线；源码默认上限 1 MiB（`MAX_SOURCE_BYTES`）。
冲突类错误统一使用 409 并在 `detail` 中说明所见值与当前值；请求体字段不合法由 Pydantic 返回 422。

## 本地自测

自测脚本自带服务启动逻辑，也可对已运行的服务执行：

```bash
# 方式一：脚本自行拉起临时服务（需要环境中已有 fastapi/uvicorn，可用 VERIFY_SELFTEST_PYLIBS 指依赖目录）
python3 -I scripts/self_test.py

# 方式二：对 compose 启动的服务执行（文件系统级回收断言仅方式一生效）
python3 -I scripts/self_test.py --base-url http://localhost:8000
```

覆盖（共 109 项断言）：

- 核验侧（第 1–8 节，49 项）：健康检查、路径差异（产物一致/不一致）、失败 attempt 定位、
  首个差异偏移、换稿关闭下载、**重型核验在途换稿的交错场景（旧核验晚结束不改写状态）**、
  失败后恢复、输入校验。
- **换稿期间上线**（第 10 节）：prepare 的编号/代次/SHA 三类冲突均 409 且不改状态；
  受理后换稿，pending 仍指向选中文件并可成功上线；commit 编号过期失败且现网保留。
- **过期回退**（第 11 节）：旧编号回退 409 且三要素不变；当前编号回退交换两版、编号加一，可连续回退。
- **跨切换下载**（第 12 节）：在途下载登记引用、切换后旧文件受保护、在途连接完整取得
  切换前选中文件、新下载取新线上版；失去两版引用的旧文件在传输结束后被回收，
  最终发布存储只剩线上版与回退版两个文件。

## 配置项（环境变量）

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `DATA_DIR` | `/data` | 快照、构建目录、核验产物与发布存储的根目录 |
| `GCC_BIN` | `gcc` | GCC 可执行文件 |
| `MAX_SOURCE_BYTES` | `1048576` | 单次上传源码大小上限 |
| `COMPILE_TIMEOUT` | `120` | 单次编译超时秒数 |
| `VERIFY_DELAY_SECONDS` | `0`（compose 为 `2`） | 核验开始前固定等待，仅用于演示交错 |
| `DOWNLOAD_CHUNK_DELAY_SECONDS` | `0`（自测为 `0.2`） | 设备下载分块等待，仅用于拉长在途窗口，生产保持 0 |

## 已知边界 / 余项

- 状态保存在进程内存，重启后需重新上传与上线；文件在命名卷中保留但不会自动恢复内存状态。
- 单 uvicorn worker 设计；多 worker 水平扩展需要把状态、锁与活动下载引用迁移到外部存储（如 Redis/数据库）。
- 未做身份认证与限流，默认假设部署在可信内网；对外暴露前需补认证、配额与操作审计（尤其上线/回退接口）。
- `/debug/active-downloads` 为自测便利端点，会暴露存储绝对路径；对外部署应在网关层屏蔽或加权限。
- 逐字节可复现依赖工具链本身的可复现性；本服务固定编译参数（`-O2 -std=c11 -Wall`），
  不使用会注入路径的 `-g`。若源码主动嵌入路径（如 `__FILE__`、`__DATE__` 相关宏），
  两次产物会不同——这正是 `path_mismatch.c` 演示的预期行为。
- 两阶段上线没有自动过期机制：prepare 后若长期不 commit，pending 会一直保留直到被新的
  prepare 取代或服务重启；需要的话可增加 TTL 与主动取消接口。
