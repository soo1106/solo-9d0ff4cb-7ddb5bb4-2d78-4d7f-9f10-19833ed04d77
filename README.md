# 园区备份网段共享 · 虚拟路由域导入服务

用 FastAPI 实现的多虚拟路由域（VRF）路由录入、批查与**网段领用**服务：园区把**备份网段**共享给指定的虚拟路由域，各域录入自己的 IPv4 本地路由与**有序可导入源域**；查询时按入口域和目的地址批查命中的前缀、来源域与下一跳。新备份源域上线时，网管通过**领用 API** 填写地址池 CIDR、所需前缀长度、接入域列表与备份源域，服务按现有选路规则做**网段级整段核对**，把“在所有接入域内整段都选中同一备份源域”的第一个合格空闲段发放出去，并登记领用编号与配置版本。

- 只导入源域的**本地路由**，导入项**不得再转供**其他域（无传递导入）；
- 选路：**最长前缀优先**；同前缀时**本地路由优先**，再按**导入顺序**裁决；
- 撤回源路由或导入关系后，新查询自动改走剩余可用路由，无可用路由则返回不可达；
- 更新期间照常查路；**同一批结果取自同一套不可变配置快照**；**错误更新整体保留原配置**；
- **网段领用按网段代数核对整段**（路由裁决分区 + CIDR 区间合并），**绝不逐地址扫描**，`0.0.0.0/0` 地址池同样即时完成；
- **并发领用在同一把锁内“核对+登记”**，发放的 CIDR 两两不重叠；失败领用时占用记录与序号原样不变；
- **已领网段在路由变动后仍占用**，记录保留发放时的 `config_version`；只有**凭领用编号归还**才释放，归还后 CIDR 可被重新发放；
- Docker Compose 一键启动，Swagger 演示页：<http://localhost:8000/docs>（“网段领用”分组）。

---

## 1. 需求与实现对照

| 任务要求 | 实现位置 / 接口 |
| --- | --- |
| 录入各域 IPv4 路由 | `PUT /api/domains/{domain}/routes`（单条 upsert）、`POST /api/domains/{domain}/routes/bulk`（批量，支持 `upsert`/`replace`） |
| 录入可导入源域顺序 | `PUT /api/domains/{domain}/imports`（整体设置有序列表，空列表清空）、`POST .../imports`（末尾追加）、`DELETE .../imports/{source}`（撤关系） |
| 按入口域 + 目的地址批查 | `POST /api/lookup/batch`（主接口）；另有 `POST /api/lookup` 别名、`GET /api/domains/{d}/lookup?ip=` 单查 |
| 只导入源域本地路由、禁止二次转供 | `app/core.py::collect_candidates` 只遍历每个源域的 `Domain.routes`，**不递归**源域的 `sources`；种子中的 `vrf-chain` 专门验证此点 |
| 最长前缀；同前缀本地优先、再按导入顺序 | `Candidate.rank_key = (-prefix_length, tier, source_order)`，本地 `tier=0`，导入 `tier=1` 且 `source_order` 为源域在列表中的下标 |
| 撤源路由 / 撤导入关系后改走剩余或不可达 | `DELETE .../routes/{prefix}`、`DELETE .../imports/{source}`、`DELETE /api/domains/{domain}`（删域并级联清理引用） |
| 更新期间照常查路、同批同一套配置 | 配置为不可变 `Snapshot`；批处理只调用一次 `store.snapshot()`，候选表在该快照上构建一次；读路径不加写锁 |
| 错误更新保留原配置 | 所有输入先校验、候选快照在 `Store.update` 锁内基于当前快照构造，**全部成功后才替换引用**；校验/构造抛错则旧快照不动；请求体格式错误由 Pydantic 返回 422 |
| **新增领用 API：池 CIDR / 前缀长度 / 接入域列表 / 备份源域** | `POST /api/allocations`（主接口，请求字段同时接受 `pool`、`prefix_len`、`access_domains`、`source_domain` 等别名）；路径别名 `POST /api/segments/allocate`、`POST /api/segment-allocations`、`POST /api/segments` |
| **按现有选路规则核对整段，每个地址在各接入域都须选中指定源域** | `app/core.py::winner_partition` 用同一套 `collect_candidates/select_best` 把地址池切成“胜出者恒定”的 CIDR 单元格；`routing_blocked_ranges` 推出每个接入域的阻挡网格范围 |
| **按网段判断，/0 池也不能逐地址扫描** | 阻挡范围归一到 `/plen` 叶子网格后做**下标区间合并**（`first_available_leaf`，O(R log R)，与池大小无关）；递归只沿路由前缀边界下行，深度 ≤32；`tests/test_allocations.py::test_zero_pool_is_segment_based_and_fast` 验证 `/0` + 40 条无关路由 <2s |
| **有合格空闲段就发放，返回 CIDR、领用编号、配置版本** | `Store.allocate_segment` 锁内规划并登记 `Allocation`；响应含 `cidr`、`allocation_id`（如 `ALLOC-0001`）、`config_version` 及每域 `routing_check` 证据（含实际胜出路由） |
| **并发领用不得重叠** | 规划与追加占用在 `Store._lock` 同一临界区；32 线程直打 Store、16 线程经 TestClient、24 线程经真实 HTTP 三组并发测试 + `scripts/allocation_concurrency_check.py` 实测零重叠 |
| **路由变动后已领段仍占用，凭编号归还才释放** | 领用记录是独立不可变 `Allocation`，不随 `Snapshot` 更新重算/删除；`DELETE /api/allocations/{id}`（别名 `POST .../{id}/release`、`POST /api/allocations/release`、`DELETE /api/segments/{id}`）才移除占用；交错测试与演示第 9–12 步实测 |
| **领不到说明原因，占用记录保持原样** | 两类 409：`no_routing_qualified_segment`（附每域阻挡网段/胜出源/下一跳，截断前 20 条）与 `all_qualified_segments_occupied`（附首个路由合格段与池内占用清单、归还提示）；失败在提交前抛错，记录与序号不变 |
| Docker Compose 启动、/docs 演示 | `Dockerfile` + `docker-compose.yml`（未改动启动方式）；`/docs`（Swagger UI）、`/redoc`、`/openapi.json`；`/` 302 到 `/docs`；新增 `scripts/allocation_demo.sh` 全流程演示 |
| 自测更细路由遮挡、发放与改路交错 | `tests/test_allocations.py` 17 用例（含 `/25` 内 `/26`、`/24` 内 `/25` 遮挡跳过、office/dmz 顺序相反导致交集为空、改路后旧记录保版本、归还复用）；实测记录见 [`docs/allocation-demo-transcript.md`](docs/allocation-demo-transcript.md) |
| 基线自测与并发压测 | `tests/` 共 **58 个用例全部通过**（原 41 + 新增 17）；`scripts/demo.sh` 真实 HTTP 端到端；`scripts/concurrency_check.py` 并发查路/更新不变量 |

---

## 2. 目录结构

```
/workspace
├── app/
│   ├── __init__.py
│   ├── main.py          # FastAPI 工厂、异常处理、/ -> /docs、uvicorn 入口
│   ├── api.py           # 全部 HTTP 路由（含 /api/allocations 领用/查询/归还与别名）
│   ├── schemas.py       # Pydantic 请求/响应模型与边界校验（含 AllocationRequest 多别名）
│   ├── core.py          # 不可变快照、线程安全 Store、LPM 裁决引擎、网段领用代数核对与占用登记
│   └── seed.py          # 园区备份共享演示拓扑与预期查询矩阵
├── tests/               # pytest 套件（58 用例）
│   ├── conftest.py
│   ├── test_engine.py          # 选路规则（LPM/本地优先/顺序/禁止级联）9 项
│   ├── test_api_batch.py       # 批查 HTTP 契约、/docs、错误码 12 项
│   ├── test_config_api.py      # 录入/校验/原子性/级联 11 项
│   ├── test_withdrawal.py      # 撤回专项 5 项
│   ├── test_consistency.py     # 快照一致性 + 多线程读写压测 4 项
│   └── test_allocations.py     # 网段领用专项 17 项（遮挡/交错/并发/失败/归还）
├── scripts/
│   ├── demo.sh                      # 基线端到端 curl 演示（输出见 docs/demo-transcript.md）
│   ├── allocation_demo.sh           # 领用全流程 curl 演示（遮挡/拒领原因//0/改路交错/归还）
│   ├── concurrency_check.py         # 基线查路+改路并发压测
│   └── allocation_concurrency_check.py  # 领用并发不重叠 + 发放/改路交错 HTTP 压测
├── docs/
│   ├── demo-transcript.md                # 基线演示与并发结果存档
│   └── allocation-demo-transcript.md     # 本次领用功能的真实测试/演示/压测存档
├── Dockerfile
├── docker-compose.yml
├── .dockerignore
├── requirements.txt          # 运行依赖（已按实测版本固定）
├── requirements-dev.txt      # 加 pytest / httpx 以便自测
├── pyproject.toml            # pytest 配置
└── README.md
```

---

## 3. 快速开始

### 3.1 Docker Compose（交付的推荐方式）

```bash
# 在仓库根目录
docker compose up --build          # 前台启动；或加 -d 后台
# 打开交互式文档（“网段领用”分组即可 Try it out）：
open http://localhost:8000/docs
# 健康检查：
curl -s http://localhost:8000/api/health
# 领用全流程演示（另开终端）：
BASE_URL=http://localhost:8000 bash scripts/allocation_demo.sh
# 领用并发/交错压测：
python3 scripts/allocation_concurrency_check.py http://localhost:8000 4
# 停止：
docker compose down
```

容器以非 root 用户 `appuser` 运行，带 `HEALTHCHECK`（访问 `/api/health`），Compose 也声明了同名健康检查；启动命令与本地实测入口一致：

```
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

> 本沙箱内没有 docker/podman 可执行文件与 `/var/run/docker.sock`，因此**镜像构建未能在该沙箱内实际执行**；已用同一 Python 3.11、同一依赖版本在虚拟环境中按相同入口启动，并模拟容器的 `WORKDIR /app` 布局（仅拷贝 `app/` 与 `requirements.txt` 到空目录）在 8001 端口验证 `/api/health`、`/docs` 与领用接口。详见第 8 节与 `docs/allocation-demo-transcript.md`。

### 3.2 本地运行（本次实测方式）

```bash
python3.11 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000
# 自测：
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/pytest -q
# 领用演示与并发压测：
BASE_URL=http://127.0.0.1:8000 bash scripts/allocation_demo.sh
.venv/bin/python scripts/allocation_concurrency_check.py http://127.0.0.1:8000 4
```

本次环境系统 Python 为 3.11.2（无 pip/ensurepip），实际用独立虚拟环境安装：`fastapi 0.165.2`、`pydantic 2.14.4`、`starlette 1.10.0`、`uvicorn 0.55.0`、`httpx 0.29.0`、`pytest 9.2.0`（与 `requirements*.txt` 固定版本一致）。

---

## 4. API 一览

所有接口前缀 `/api`，请求/响应均为 JSON；错误统一为：

```json
{ "error": { "code": "invalid_prefix", "message": "非法 IPv4 前缀: ...", "details": null } }
```

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/health` | 健康状态与当前 `config_version` |
| POST | `/api/admin/reset` | 原子恢复内置演示配置；**同时清空全部领用占用与编号序号**（演示/测试重置语义） |
| POST | `/api/domains` | 创建路由域（重名 409） |
| GET | `/api/domains` | 域列表（路由数、导入顺序、配置版本） |
| GET | `/api/domains/{domain}` | 域详情：本地路由 + 有序源列表 |
| DELETE | `/api/domains/{domain}` | 删域并**级联**摘除其他域对它的导入引用 |
| GET | `/api/domains/{domain}/effective-routes` | 每前缀裁决胜出表 |
| GET | `/api/domains/{domain}/routes` | 本地路由列表 |
| PUT | `/api/domains/{domain}/routes` | 录入/更新一条本地路由 `{prefix, next_hop}`（域不存在自动创建；同前缀覆盖） |
| POST | `/api/domains/{domain}/routes/bulk` | 批量录入 `{routes:[...], mode:"upsert\|replace"}`，整批校验原子生效 |
| DELETE | `/api/domains/{domain}/routes/{prefix}` | 撤回一条路由；`prefix` 是 CIDR，路径中可直接含 `/`（如 `/routes/10.10.0.0/16`） |
| PUT | `/api/domains/{domain}/imports` | **整体设置**有序源域 `{sources:[...]}`；源域必须已存在、不能是自身、不能重复；`[]` 清空 |
| POST | `/api/domains/{domain}/imports` | 末尾追加一个源域 `{source}`（重复 409） |
| DELETE | `/api/domains/{domain}/imports/{source}` | 撤掉一条导入关系 |
| POST | `/api/lookup/batch` | **批查主接口** `{domain, destinations:[...]}` |
| POST | `/api/lookup` | 同上的隐藏别名 |
| GET | `/api/domains/{domain}/lookup?ip=...` | 单地址查路 |
| **POST** | **`/api/allocations`** | **领用申请**（见下），成功 201 |
| **GET** | **`/api/allocations`** | **全部有效领用记录**（含 `current_config_version` 与 `items` 别名） |
| **GET** | **`/api/allocations/{allocation_id}`** | **按编号查领用记录**（不存在 404 `allocation_not_found`） |
| **DELETE** | **`/api/allocations/{allocation_id}`** | **凭编号归还**，释放占用（返回 `remaining`） |
| POST | `/api/allocations/{allocation_id}/release` | 归还别名（另有 `/return` 同义路径） |
| POST | `/api/allocations/release` | 按请求体 `{allocation_id}` 归还（别名，字段也接受 `id`/`claim_id`） |
| POST | `/api/segments/allocate`、`/api/segment-allocations`、`/api/segments`、`/api/allocate` | 领用路径别名（请求契约相同，OpenAPI 中隐藏以保持文档整洁） |
| DELETE | `/api/segments/{allocation_id}` | 归还路径别名 |

### 4.1 领用请求

```bash
curl -s http://localhost:8000/api/allocations -X POST \
  -H 'Content-Type: application/json' \
  -d '{
    "pool_cidr": "10.200.0.0/16",
    "prefix_length": 24,
    "access_domains": ["acc-a", "acc-b"],
    "backup_source": "bak-new"
  }'
```

字段（主名；括号内为可互换的别名，Pydantic 用 `AliasChoices` 接受）：

| 字段 | 别名 | 约束 |
| --- | --- | --- |
| `pool_cidr` | `pool`、`address_pool`、`pool_cidr_block`、`pool_prefix`、`cidr_pool` | 合法 IPv4 CIDR，主机位归一；允许 `0.0.0.0/0` |
| `prefix_length` | `prefix_len`、`prefixlen`、`required_prefix_length`、`mask_length` | 整数 0..32，且 `>= pool_cidr` 的前缀长度（领用段必须是池内等长/更细子网） |
| `access_domains` | `access_domain_list`、`ingress_domains`、`access_vrfs`、`vrf_list`、`domains` | 1..64 个已存在路由域；重复自动去重 |
| `backup_source` | `backup_source_domain`、`backup_domain`、`source_domain`、`source` | 已存在的备份源域标识 |

### 4.2 领用成功响应（201，实测节选）

```json
{
  "allocation_id": "ALLOC-0001",
  "cidr": "10.200.0.0/24",
  "prefix_length": 24,
  "pool_cidr": "10.200.0.0/16",
  "access_domains": ["acc-a", "acc-b"],
  "backup_source": "bak-new",
  "config_version": 10,
  "status": "active",
  "created_at": "2026-12-06T05:51:00+00:00",
  "routing_check": [
    {"domain": "acc-a", "target_source": "bak-new", "conforms": true,
     "winning_routes": [{"prefix": "10.200.0.0/16", "prefix_length": 16,
                         "source_domain": "bak-new", "origin": "imported", "next_hop": "10.200.0.254"}]},
    {"domain": "acc-b", "target_source": "bak-new", "conforms": true,
     "winning_routes": [{"prefix": "10.200.0.0/16", "prefix_length": 16,
                         "source_domain": "bak-new", "origin": "imported", "next_hop": "10.200.0.254"}]}
  ],
  "id": "ALLOC-0001", "claim_id": "ALLOC-0001", "segment_id": "ALLOC-0001",
  "allocation_cidr": "10.200.0.0/24", "segment_cidr": "10.200.0.0/24",
  "allocated_cidr": "10.200.0.0/24", "prefix": "10.200.0.0/24"
}
```

`config_version` 是**本次核对所依据的路由快照版本**；`routing_check` 是发放段在每个接入域内分区裁决后实际胜出的路由证据（全部来自 `backup_source`）。响应同时携带若干别名键，便于不同调用方对接。

编号格式为 `ALLOC-0001` 起、进程内单调递增（管理端 reset 后重新从 `ALLOC-0001` 开始）；归还不回退序号，因此同一 CIDR 再次发放会拿到新编号。

### 4.3 领不到的原因（409，占用不变）

- `no_routing_qualified_segment`：池中不存在任何 `/plen` 段能在**全部**接入域整段选中目标源。
  `details.blocking` 给出每个归一化阻挡范围（`range_cidr`、`domain`、`reason=wrong_source|unreachable`、
  `winner_source_domain`、`winner_prefix`、`next_hop`），最多 20 条；另有 `blocking_range_count`、
  `first_candidate` 与处置提示。
- `all_qualified_segments_occupied`：路由合格的段都已被现有领用占用；`details.first_routing_qualified_cidr`
  指出第一个路由合格段，`details.active_allocations_in_pool` 列出池内占用记录并提示按编号归还。

输入/引用类错误沿用既有约定：非法 CIDR → 400 `invalid_prefix`；前缀长度非法/比池粗 → 400
`invalid_prefix_length`；接入域不存在 → 404 `domain_not_found`（`details.missing`）；
备份源域不存在 → 404 `source_domain_not_found`；请求体缺字段/类型错 → 422；编号不存在 → 404
`allocation_not_found`。

### 批查示例（基线接口不变）

```bash
curl -s http://localhost:8000/api/lookup/batch \
  -H 'Content-Type: application/json' \
  -d '{"domain":"vrf-office","destinations":["10.10.2.7","192.168.100.7","8.8.8.8"]}'
```

`config_version` 是本批结果所取自的快照版本；同一响应内所有结果必然来自同一版本配置。

---

## 5. 内置演示拓扑与预期矩阵

启动即播种（也可 `POST /api/admin/reset` 恢复），完整对应题目场景：

| 域 | 角色 | 本地路由（前缀 → 下一跳） | 导入顺序 |
| --- | --- | --- | --- |
| `backup-core` | 园区备份主源域 | `10.0.0.0/8→10.255.255.1`；`10.10.0.0/16→10.10.0.254`；`10.10.1.0/24→10.10.1.1`；`172.16.0.0/12→172.16.0.1`；`192.168.100.0/24→192.168.100.1` | — |
| `backup-peer` | 第二备份源域（同前缀重叠） | `10.10.0.0/16→10.10.0.2`；`172.31.0.0/16→172.31.0.1`；`192.168.100.0/24→192.168.100.2` | — |
| `vrf-office` | 办公域 | `10.10.1.0/24→10.10.1.254`（本地） | `[backup-core, backup-peer]` |
| `vrf-dmz` | DMZ 域（顺序相反） | 无 | `[backup-peer, backup-core]` |
| `vrf-chain` | 链式域（验证不级联） | `192.0.2.0/24→192.0.2.1` | `[vrf-office]` |

关键查询预期（已被测试与演示双重核对）：

| 入口域 | 目的 | 命中前缀 | 来源域 | 下一跳 | 说明 |
| --- | --- | --- | --- | --- | --- |
| vrf-office | `10.10.1.5` | `10.10.1.0/24` | **vrf-office（本地）** | `10.10.1.254` | 同前缀本地胜过 core 导入 |
| vrf-office | `10.10.2.7` | `10.10.0.0/16` | backup-core | `10.10.0.254` | 同前缀按导入顺序 core 在前 |
| vrf-office | `172.31.5.5` | `172.31.0.0/16` | backup-peer | `172.31.0.1` | /16 长于 core 的 /12 |
| vrf-office | `10.20.0.1` | `10.0.0.0/8` | backup-core | `10.255.255.1` | 仅聚合路由命中 |
| vrf-office | `192.168.100.7` | `192.168.100.0/24` | backup-core | `192.168.100.1` | 同 /24 顺序裁决 |
| vrf-office | `8.8.8.8` / `192.168.5.5` | — | — | — | 不可达 |
| vrf-dmz | `10.10.2.7` | `10.10.0.0/16` | **backup-peer** | `10.10.0.2` | 顺序相反，结果随之改变 |
| vrf-dmz | `10.10.1.5` | `10.10.1.0/24` | backup-core | `10.10.1.1` | 最长前缀压过顺序 |
| vrf-chain | `10.10.1.5` | `10.10.1.0/24` | **vrf-office** | `10.10.1.254` | 只拿到 office 的本地路由 |
| vrf-chain | `10.10.2.7` / `10.20.0.1` | — | — | — | office 转供的 core/peer 路由**不可见** |

撤回链路（`scripts/demo.sh` 第 6–7 步实测）：

1. 删除 `backup-core` 的 `10.10.0.0/16` → office 查 `10.10.2.7` 立即改走 `backup-peer / 10.10.0.2`；core 的 `10/8` 等其他路由仍有效。
2. 删除关系 `vrf-office → backup-core` → office 查 `10.20.0.1`（依赖 core 的 `10/8`）变为**不可达**；`192.168.100.7`、`10.10.2.7` 改走 peer；本地 `10.10.1.5` 不受影响。
3. （测试覆盖）删除整个 `backup-peer` 域 → 级联从 office/dmz 的导入顺序中摘除，dmz 的同前缀查询改走 core。

---

## 6. 网段领用：网段级核对算法与生命周期语义

### 6.1 为什么不能逐地址扫描

题目要求“核对整段，每个地址在各接入域都须选中指定源域”，同时明确“按网段判断，/0 地址池也不能逐地址扫描”。实现没有对段内地址做任何枚举，而是复用选路引擎的前缀裁决结构做代数判断：

1. **裁决分区**（`winner_partition`）：对地址池 `P`，取覆盖整个 `P` 的候选（前缀不长于 `P` 且包含 `P` 网络号；CIDR 对齐块满足此条件即覆盖整段），用既有 `select_best` 得到“基础胜出者” `base`；再找出落在 `P` 内的所有更细路由前缀，用 `address_exclude` 求出 `P` 减去这些更细块后的残余 CIDR 集合——残余区内胜出者恒为 `base`；每个更细块递归分区（深度 ≤32）。最终把 `P` 切成若干**胜出者恒定的 CIDR 单元格**，与逐地址 LPM 完全等价。
2. **阻挡范围归一**（`routing_blocked_ranges`）：单元格胜出源不是目标源（或不可达）即为阻挡。把阻挡单元格归一到申请的 `/plen` 候选网格：比 `/plen` 粗的坏单元格整体阻挡其下所有候选；比 `/plen` 细的坏单元格归到它所在的那个 `/plen` 候选（段内只要有一个地址不对就不合格）。
3. **占用归一**（`occupancy_blocked_ranges`）：既有领用段按同样规则归一——更细的占用只封死其所在 `/plen` 候选，更粗的占用封死其覆盖的全部候选。
4. **首个合格空闲段**（`first_available_leaf`）：把每个阻挡范围映射成它覆盖的 `/plen` 叶子下标区间（池中共有 `2^(plen - pool_plen)` 个候选），排序合并区间后找第一个空隙，直接算出网段整数。复杂度 O(R log R)，与池大小无关；`0.0.0.0/0` + `/24` 也只做几次区间运算。

**升序确定性**：候选按网络号升序，总是发放第一个合格空闲段；因此同一请求在同一状态下结果可复现，并发下由锁保证只有一个请求拿到该段。

### 6.2 关键语义（与题目逐条对应）

- **以发放时的路由和占用为准**：领用在 `Store._lock` 内读取当前不可变快照 `snap` 与当前占用元组，规划与登记是一个原子临界区；记录保存 `config_version = snap.version` 与核对证据。
- **并发不重叠**：路由写（`Store.update`/`replace_all`）与领用/归还共用同一把锁；领用的“检查阻挡+占用→追加记录”不会被其他领用或路由更新插入。测试包含 32 线程直调 Store、16 线程经 TestClient、24 线程经真实 HTTP 三组并发，以及 3 领用线程 + 1 改路线程 4 秒交错压测，全部 CIDR 两两不重叠。
- **路由变动不影响已领占用**：后续路由增删/顺序切换只产生新快照；`Allocation` 是独立 frozen 记录，不会被重算、失效或删除。演示第 9 步加入覆盖 `ALLOC-0001` 的更细 `/24` 后，该段实际查路已改走遮挡源，但 `GET /api/allocations/ALLOC-0001` 仍返回原 CIDR 与 `config_version=10`。
- **凭编号归还才释放**：只有 `DELETE /api/allocations/{id}` 等归还入口移除记录；归还后其范围退出占用集合，CIDR 可被后续领用复用（编号继续递增）。被路由遮挡的段即使归还也不会重新合格（演示第 11 步）。
- **失败保持原样**：规划为纯函数；只有 `plan.leaf` 非空才构造并追加记录、递增序号。任何 409/400/404 都发生在提交前，占用列表与 `ALLOC-xxxx` 序号不变（测试显式断言失败后首个成功编号仍是 `ALLOC-0001`）。
- **管理端 reset**：`POST /api/admin/reset` 恢复种子路由并清空领用占用/序号，属于演示环境的整表重置（与基线 reset 语义一致）；正常运行期的释放路径只有按编号归还。

### 6.3 演示拓扑（`scripts/allocation_demo.sh` 自动搭建）

| 域 | 角色 | 本地路由 | 导入顺序 |
| --- | --- | --- | --- |
| `bak-new` | 新备份源域（领用目标） | `10.200.0.0/16 → 10.200.0.254` | — |
| `bak-old` | 旧源/遮挡源 | `10.200.1.0/25 → 10.200.1.2`；交错阶段追加 `10.200.0.0/24 → 10.200.9.9` | — |
| `acc-a` / `acc-b` | 两个接入域 | 无 | `[bak-new, bak-old]` |
| `bak-any` / `acc-zero` | /0 池演示 | `bak-any: 0.0.0.0/0 → 10.0.0.1` | `acc-zero → [bak-any]` |

实测发放序列（完整输出存档于 [`docs/allocation-demo-transcript.md`](docs/allocation-demo-transcript.md)）：
`ALLOC-0001=10.200.0.0/24` → `ALLOC-0002=10.200.2.0/24`（跳过被 /25 遮挡的 `10.200.1.0/24`）→
拒领 `10.10.0.0/16` 跨域交集为空（409 + 9 条阻挡证据）→ `ALLOC-0003=0.0.0.0/24` →
改路后 `ALLOC-0004=10.200.3.0/24`（v15）→ 归还 0001 后 `ALLOC-0005=10.200.4.0/24` →
归还 0002 后 `ALLOC-0006=10.200.2.0/24`（CIDR 复用）。

---

## 7. 一致性与并发设计

- **不可变快照**：`Snapshot` 为 frozen dataclass，`domains` 包成 `MappingProxyType`；`Domain`/`Route` 同样 frozen，路由元组不可变。每次成功路由写操作产生 `version+1` 的新快照，旧快照可被在途查询无限期安全持有。
- **写串行、读无锁**：`Store.update` 在一把 `threading.Lock` 内基于当前快照构造下一版并替换引用；`snapshot()` 不加锁直接返回引用（CPython 引用赋值原子，且对象不可变）。**领用/归还复用同一把锁**，因此领用与路由写也线性串行。
- **批内一致**：`POST /lookup/batch` 处理器只取一次 `store.snapshot()`，`resolve_batch` 在该快照上一次性构建候选表并解析全部目的地址；响应带 `config_version`。
- **领用核对的快照一致性**：一次领用在锁内固定 `snap` 并完成全部域的分区核对与登记；`routing_check` 证据与响应 `config_version` 来自同一快照。
- **原子失败**：路由/导入的全部输入校验与“源域是否存在/是否重复/是否自引”等检查都在构造新快照期间完成；领用的域存在性检查、规划与失败原因构造均在提交前；任何 `ConfigError` 在赋值前抛出，`self._snapshot` 与 `self._allocations` 保持原对象，版本号/领用序号也不递增。Pydantic 层格式错误在进处理器前即返回 422。
- **并发实测**：`tests/test_consistency.py` 用 4 读线程 + 2 写线程压测 2 秒并断言同快照重复解析完全一致；`tests/test_allocations.py` 含 32 线程 Store 并发领用、16 线程 TestClient HTTP 并发、4 领用 + 1 改路线程 1.5 秒交错；`scripts/concurrency_check.py` 对真实 uvicorn 跑查路/改路压测，`scripts/allocation_concurrency_check.py` 对真实 uvicorn 跑领用并发与交错（见第 8 节）。

---

## 8. 实测记录（本次环境真实执行）

### 8.1 自动化测试

命令：`/tmp/venv/bin/python -m pytest -q`（Python 3.11.2 + 上述固定版本）

结果：**58 passed, 1 warning in 7.45s**（多次运行稳定在 7–8 秒）。其中原基线 41 个用例全部保持通过（选路规则 9、HTTP 批查/文档 12、配置管理与原子性 11、撤回专项 5、一致性/并发 4）；新增 `tests/test_allocations.py` **17 个用例全部通过**：

1. `test_allocate_seed_returns_cidr_id_and_config_version`（契约/证据/列表）
2. `test_first_fit_ascending_and_occupancy_skips_taken_segment`（升序首 fit + 占用）
3. `test_alias_fields_and_alias_path_and_openapi`（别名字段/路径/OpenAPI/docs）
4. `test_extra_alias_routes_and_envelope_keys`（`POST /api/segments`、`POST /api/allocate`、`DELETE /api/segments/{id}`、`/return`、`cidr_pool`、`version`、`items`）
5. `test_finer_route_occlusion_makes_candidate_segment_skip`（/25 遮挡 /24，双域 + 真实批查佐证）
6. `test_even_finer_slash26_occludes_half_of_slash25_candidate`（/26 遮挡 /25 候选 → 跳 `10.0.0.128/25`）
7. `test_cross_domain_requirement_intersection_empty_fails_with_reason`（office/dmz 交集为空 + 诊断 + 序号不消耗）
8. `test_zero_pool_is_segment_based_and_fast`（`0/0` 池 + 40 条路由 <2s；遮挡后跳过首叶）
9. `test_routing_failure_is_explained_and_occupancy_unchanged`（同前缀顺序致败 + 修路由后成功）
10. `test_occupancy_exhaustion_then_release_by_id_reuses_cidr`（占用耗尽 409 + 三种归还方式 + CIDR 复用/序号递增）
11. `test_release_and_get_unknown_id_404`（编号 404、非法编号 422）
12. `test_allocation_input_validation`（非法池/前缀/比池粗/空列表/缺字段/未知域/未知源）
13. `test_reset_clears_allocations`（reset 清占用、序号重置）
14. `test_allocation_survives_route_change_and_rejudges_next_allocation`（发放-改路-再领-归还全交错，版本号断言）
15. `test_concurrent_store_allocations_never_overlap`（32 线程直调 Store）
16. `test_concurrent_http_allocations_via_testclient`（16 线程经 HTTP）
17. `test_allocation_vs_route_writer_threads_inprocess`（4 领用 + 1 改路线程 1.5s）

### 8.2 领用端到端演示（真实 uvicorn + curl）

以 Dockerfile 同款命令启动 `uvicorn app.main:app --host 0.0.0.0 --port 8000`，执行 `BASE_URL=http://127.0.0.1:8000 bash scripts/allocation_demo.sh`，退出码 0；13 个小节、30+ 个 HTTP 请求的完整真实输出（1400+ 行）存档于 [`docs/allocation-demo-transcript.md`](docs/allocation-demo-transcript.md)。关键结果见第 6.3 节序列；`GET /docs` → 200（Swagger UI），`/openapi.json` 含 `/api/allocations` 与 `/api/allocations/{allocation_id}` 主路径。

### 8.3 领用并发/交错压测（真实 uvicorn）

命令：`/tmp/venv/bin/python scripts/allocation_concurrency_check.py http://127.0.0.1:8000 4`

```
[phaseA] 24 并发领用完成，耗时 0.062s，成功 24，唯一 CIDR 24，唯一编号 24，重叠检查=OK
[phaseA] PASS
[phaseB] 领用成功 394，HTTP 码分布 {201: 394}，唯一 CIDR=394，重叠检查=OK，409 拒绝 0 条，硬错误 0 条，
         发放时配置版本集合 [20..27+]
[phaseB] PASS
[count] 服务端领用记录数=418，本地统计 A+B=418，一致=OK
[reset] 重置后领用记录数=0（应为 0）: OK
[result] PASS（总耗时 5.0s）
```

即：24 个并发领用在 62ms 内全部成功且无重叠；4 秒内 394 次领用与持续改路交错，零错误、零重叠，服务端计数与客户端统计精确一致（不同机器调度下吞吐有小幅波动，前序实测为 398/422、399/423，结论不变）。

### 8.4 基线回归（绝对最终代码上重跑）

- `bash scripts/demo.sh` → 退出码 0；13 个业务 200，两个故意错误更新仍为 400（`invalid_prefix` / `unknown_import_source`）。
- `python3 scripts/concurrency_check.py http://127.0.0.1:8000 3` → `read batches=1278 write cycles=81`，
  `errors=0 invariant_violations=0`；`10.10.2.7` 胜者分布 `backup-core:10.10.0.254` 311 次、
  `backup-peer:10.10.0.2` 967 次（均为某一已提交快照下的合法结果）；reset 后种子矩阵恢复，`[result] PASS`。
  （集成过程中另一次 3 秒运行测得 1265 批/79 周期、312/953，结论一致。）
- 容器布局等价验证：复制 `app/` + `requirements.txt` 到 `/tmp/container-layout/` 后，用容器同款 console
  命令 `/tmp/venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8001` 启动，
  `/api/health` 200、`/docs` 200、`POST /api/allocations` 201。
- `docker-compose.yml` 已用 PyYAML 解析，服务名/镜像/端口 `8000:8000`/健康检查字段正确。

---

## 9. 余项与局限

1. **未在本沙箱实际构建 Docker 镜像**（环境无 docker/podman/daemon 与 docker.sock）；Dockerfile/compose 未改动启动方式且通过 YAML 校验与等价运行验证，目标环境首跑需联网拉取 `python:3.11-slim` 与 pip 依赖。
2. **纯内存存储**：路由配置与领用占用都在单进程内存；重启容器回到内置种子且领用记录清空。题目未要求持久化；如需保留，可加 SQLite/PostgreSQL，把 `Store` 的快照与 `_allocations` 替换为持久化实现（锁与核对算法可原样复用）。
3. **单进程模型**：Compose 未开 `--workers`，所有状态在单进程内一致；若横向多 worker/多副本，需要外置共享存储或 sticky 会话，否则各进程的路由快照与占用登记独立，无法保证跨进程不重叠。
4. **无鉴权/审计**：接口面向可信园区内网演示；生产使用应加认证、授权、TLS 与操作审计（领用/归还尤其需要审计）。
5. **路由能力边界**：仅静态 IPv4 CIDR + 单下一跳，不支持 IPv6、ECMP 多下一跳、路由属性/度量、BGP/OSPF 等动态协议；领用核对严格基于当前已录入的静态路由，不会探测真实网络可达性。
6. **领用策略为确定性首 fit**：总是发放池内地址升序第一个合格空闲 `/plen` 段；不支持指定具体 CIDR、保留段、标签/审批流、领用期限或续租。如需“指定段领用”，可在现有 `plan_allocation` 上增加候选约束。
7. **管理端 reset 会清空领用占用**：`POST /api/admin/reset` 是演示/测试用整表重置（与基线一致）；生产化时建议把 reset 限制为管理员并与领用生命周期解耦（例如 reset 只重置路由、占用另走归还/归档）。
8. **批量上限**：单批目的最多 1000、导入源最多 64、单域批量路由最多 500、单次领用接入域最多 64（可按需要调整 `schemas.py`/`core.py` 边界）。
9. 并发压测为本机 HTTP/进程内量级（领用脚本 4 秒、pytest 交错 1.5 秒）；未做长稳与性能基准（QPS/延迟分位），后续可加 `locust` 或 `pytest-benchmark`。算法本身为 O(R log R) 级，/0 池与大路由表下的单请求耗时在毫秒级（原型中“粗错误胜者覆盖整个 /8、/24 网格全败”的极端场景从朴素 DFS 的 ~5.7s 降到区间算法的 ~0.1ms）。

---

## 10. 复现实验的命令清单

```bash
# 1) 全部测试（58 用例）
python -m pytest -q

# 2) 本地起服务（或 docker compose up --build）
uvicorn app.main:app --host 0.0.0.0 --port 8000

# 3) 基线端到端演示（输出归档于 docs/demo-transcript.md）
BASE_URL=http://127.0.0.1:8000 bash scripts/demo.sh

# 4) 领用功能端到端演示（输出归档于 docs/allocation-demo-transcript.md）
BASE_URL=http://127.0.0.1:8000 bash scripts/allocation_demo.sh

# 5) 领用并发 + 发放/改路交错压测
python scripts/allocation_concurrency_check.py http://127.0.0.1:8000 4

# 6) 基线查路/改路并发一致性压测
python scripts/concurrency_check.py http://127.0.0.1:8000 6

# 7) 浏览器交互演示
#    http://localhost:8000/docs  -> “网段领用”分组 POST /api/allocations
```
