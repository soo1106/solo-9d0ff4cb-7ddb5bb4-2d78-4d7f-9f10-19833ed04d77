# 实测记录：网段领用（备份源域整段共享）端到端演示与并发交错校验

本文件存档 2026-12-06 在构建沙箱中对**最终交付代码**的真实执行结果。
服务以 Dockerfile 同款入口启动：`/tmp/venv/bin/python -m uvicorn app.main:app --host 0.0.0.0 --port 8000`
（Python 3.11.2 + FastAPI 0.165.2 + Pydantic 2.14.4 + uvicorn 0.55.0 + pytest 9.2.0 / httpx 0.29.0）。
沙箱内无 docker/podman 可执行文件与 daemon，因此未实际 `docker compose up`；
已用同一 Python、同一固定依赖版本按容器 `WORKDIR /app` 布局（仅拷贝 `app/` 与
`requirements.txt` 到独立目录）以同一 uvicorn 入口在 8001 端口启动并通过
`/api/health`、`/docs` 与领用请求冒烟；`docker-compose.yml` 已用 PyYAML 解析校验。

## 0. 自动化测试

命令：`/tmp/venv/bin/python -m pytest -q`（仓库根目录）

结果：**58 passed**（基线 41 个用例全部保持通过；新增 `tests/test_allocations.py` 17 个用例，
覆盖领用契约/别名、升序首fit与占用、更细路由遮挡（/25 内 /26、/24 内 /25）、
多接入域交集为空拒领、/0 池网段级发放与性能、失败原因与占用守恒、凭编号归还复用、
输入校验、reset 清空、发放与改路交错、Store 32 线程并发、TestClient 16 线程 HTTP 并发、
领用与改路线程并发压测）。

```text
..........................................................               [100%]
=============================== warnings summary ===============================
../tmp/venv/lib/python3.11/site-packages/fastapi/testclient.py:1
  /tmp/venv/lib/python3.11/site-packages/fastapi/testclient.py:1: StarletteDeprecationWarning: Using `httpx` with `starlette.testclient` is deprecated; install `httpx2` instead.
    from starlette.testclient import TestClient as TestClient  # noqa

-- Docs: https://docs.pytest.org/en/stable/how-to/capture-warnings.html
58 passed, 1 warning in 7.45s
```

## 1. 网段领用端到端演示：`BASE_URL=http://127.0.0.1:8000 bash scripts/allocation_demo.sh`

- 退出码：`0`。
- 关键实测序列（与脚本第 4–12 步对应）：
  - 第 4 步：`POST /api/allocations`（池 `10.200.0.0/16`、`/24`、`[acc-a, acc-b]`、源 `bak-new`）
    → `201 ALLOC-0001 = 10.200.0.0/24`，`config_version=10`，两个接入域的 `routing_check`
    均显示由 `bak-new 10.200.0.0/16` 整段胜出；
  - 第 5 步：批查证实 `10.200.1.5` 命中 `bak-old 10.200.1.0/25`（更细遮挡），
    `10.200.1.200` 命中 `bak-new 10.200.0.0/16`；
  - 第 6 步：同参数第二次领用 → `ALLOC-0002 = 10.200.2.0/24`
    （`10.200.0.0/24` 已占用、`10.200.1.0/24` 被 /25 整段遮挡，均跳过）；
  - 第 7 步：种子拓扑池 `10.10.0.0/16`、`[vrf-office, vrf-dmz]`、源 `backup-core`
    → `409 no_routing_qualified_segment`，`details.blocking` 给出 9 个阻挡范围及胜出源/下一跳
    （含 office 本地 `10.10.1.0/24` 遮挡与 dmz 顺序下 peer 的各残余块）；
    随后 `GET /api/allocations` 计数仍为 2，失败未写占用；
  - 第 8 步：`0.0.0.0/0` 池 + `bak-any` 默认路由 → `ALLOC-0003 = 0.0.0.0/24`（网段级判断，无地址扫描）；
  - 第 9 步：给 `bak-old` 增加 `10.200.0.0/24 → 10.200.9.9` 更细遮挡（`config_version=15`），
    两个接入域查 `10.200.0.7` 立即改走 `bak-old`；`GET /api/allocations/ALLOC-0001`
    仍为 `10.200.0.0/24` 且 `config_version=10`（已领段不随改路释放）；
  - 第 10 步：改路后同参数领用 → `ALLOC-0004 = 10.200.3.0/24`，`config_version=15`；
  - 第 11 步：`DELETE /api/allocations/ALLOC-0001` → 200 `remaining=3`；再领 →
    `ALLOC-0005 = 10.200.4.0/24`（被新遮挡的 `10.200.0.0/24` 不会因归还而重新合格）；
  - 第 12 步：`POST /api/allocations/ALLOC-0002/release` → 200；再领 →
    `ALLOC-0006 = 10.200.2.0/24`，CIDR 复用、编号单调递增；
  - 第 13 步：列表 4 条有效记录（ALLOC-0003/0004/0005/0006）。

完整真实输出如下（1408 行）：

```text
网段领用 · 多接入域共享同一备份源域 —— 端到端演示
目标服务: http://127.0.0.1:8000
UTC 2026-12-06 06:00:47

======================================================================
== 0. 等待 /api/health 就绪
======================================================================
[HTTP 200] GET /api/health
{
  "status": "ok",
  "service": "vrf-backup-segment-sharing",
  "version": "1.0.0",
  "config_version": 1
}

======================================================================
== 1. 重置为内置演示配置（同时清空历史领用占用，保证起点一致）
======================================================================
[HTTP 200] POST /api/admin/reset
{
  "reset": true,
  "config_version": 2,
  "domains": [
    "backup-core",
    "backup-peer",
    "vrf-chain",
    "vrf-dmz",
    "vrf-office"
  ]
}

======================================================================
== 2. /docs 对应的领用接口已出现在 OpenAPI
======================================================================
/api/allocations ['GET', 'POST']
/api/allocations/{allocation_id} ['DELETE', 'GET']

======================================================================
== 3. 搭建场景：新备份源域 bak-new（10.200.0.0/16 聚合）+ 遮挡源 bak-old（10.200.1.0/25 更细路由）+ 两个接入域 acc-a/acc-b
======================================================================
[HTTP 201] POST /api/domains
{
  "name": "bak-new",
  "description": "新备份源域",
  "route_count": 0,
  "import_sources": [],
  "routes": []
}
[HTTP 201] POST /api/domains
{
  "name": "bak-old",
  "description": "旧备份源域，持有更细遮挡路由",
  "route_count": 0,
  "import_sources": [],
  "routes": []
}
[HTTP 201] POST /api/domains
{
  "name": "acc-a",
  "description": "接入域 A",
  "route_count": 0,
  "import_sources": [],
  "routes": []
}
[HTTP 201] POST /api/domains
{
  "name": "acc-b",
  "description": "接入域 B",
  "route_count": 0,
  "import_sources": [],
  "routes": []
}
[HTTP 200] PUT /api/domains/bak-new/routes
{
  "domain": "bak-new",
  "replaced_existing": false,
  "config_version": 7,
  "route": {
    "prefix": "10.200.0.0/16",
    "prefix_length": 16,
    "next_hop": "10.200.0.254"
  }
}
[HTTP 200] PUT /api/domains/bak-old/routes
{
  "domain": "bak-old",
  "replaced_existing": false,
  "config_version": 8,
  "route": {
    "prefix": "10.200.1.0/25",
    "prefix_length": 25,
    "next_hop": "10.200.1.2"
  }
}
[HTTP 200] PUT /api/domains/acc-a/imports
{
  "name": "acc-a",
  "description": "接入域 A",
  "route_count": 0,
  "import_sources": [
    "bak-new",
    "bak-old"
  ],
  "routes": []
}
[HTTP 200] PUT /api/domains/acc-b/imports
{
  "name": "acc-b",
  "description": "接入域 B",
  "route_count": 0,
  "import_sources": [
    "bak-new",
    "bak-old"
  ],
  "routes": []
}

======================================================================
== 4. 第一次领用：池 10.200.0.0/16、所需 /24、两个接入域、目标 bak-new（应发升序第一个干净段 10.200.0.0/24）
======================================================================
[HTTP 201] POST /api/allocations
{
  "allocation_id": "ALLOC-0001",
  "id": "ALLOC-0001",
  "claim_id": "ALLOC-0001",
  "segment_id": "ALLOC-0001",
  "cidr": "10.200.0.0/24",
  "allocation_cidr": "10.200.0.0/24",
  "segment_cidr": "10.200.0.0/24",
  "allocated_cidr": "10.200.0.0/24",
  "prefix": "10.200.0.0/24",
  "prefix_length": 24,
  "pool_cidr": "10.200.0.0/16",
  "pool_prefix_length": 16,
  "access_domains": [
    "acc-a",
    "acc-b"
  ],
  "backup_source": "bak-new",
  "config_version": 10,
  "version": 10,
  "status": "active",
  "created_at": "2026-12-06T06:00:48+00:00",
  "routing_check": [
    {
      "domain": "acc-a",
      "target_source": "bak-new",
      "conforms": true,
      "winning_routes": [
        {
          "prefix": "10.200.0.0/16",
          "prefix_length": 16,
          "source_domain": "bak-new",
          "origin": "imported",
          "next_hop": "10.200.0.254"
        }
      ]
    },
    {
      "domain": "acc-b",
      "target_source": "bak-new",
      "conforms": true,
      "winning_routes": [
        {
          "prefix": "10.200.0.0/16",
          "prefix_length": 16,
          "source_domain": "bak-new",
          "origin": "imported",
          "next_hop": "10.200.0.254"
        }
      ]
    }
  ]
}

======================================================================
== 5. 核对遮挡真实存在：10.200.1.5 落在 bak-old 的 /25；10.200.1.200 走 bak-new 的 /16
======================================================================
[HTTP 200] POST /api/lookup/batch
{
  "domain": "acc-a",
  "config_version": 10,
  "count": 2,
  "results": [
    {
      "destination": "10.200.1.5",
      "reachable": true,
      "prefix": "10.200.1.0/25",
      "prefix_length": 25,
      "source_domain": "bak-old",
      "origin": "imported",
      "next_hop": "10.200.1.2",
      "reason": null
    },
    {
      "destination": "10.200.1.200",
      "reachable": true,
      "prefix": "10.200.0.0/16",
      "prefix_length": 16,
      "source_domain": "bak-new",
      "origin": "imported",
      "next_hop": "10.200.0.254",
      "reason": null
    }
  ]
}
[HTTP 200] POST /api/lookup/batch
{
  "domain": "acc-b",
  "config_version": 10,
  "count": 2,
  "results": [
    {
      "destination": "10.200.1.5",
      "reachable": true,
      "prefix": "10.200.1.0/25",
      "prefix_length": 25,
      "source_domain": "bak-old",
      "origin": "imported",
      "next_hop": "10.200.1.2",
      "reason": null
    },
    {
      "destination": "10.200.1.200",
      "reachable": true,
      "prefix": "10.200.0.0/16",
      "prefix_length": 16,
      "source_domain": "bak-new",
      "origin": "imported",
      "next_hop": "10.200.0.254",
      "reason": null
    }
  ]
}

======================================================================
== 6. 第二次领用同参数：10.200.0.0/24 已占用、10.200.1.0/24 被 /25 整段遮挡 -> 发放 10.200.2.0/24
======================================================================
[HTTP 201] POST /api/allocations
{
  "allocation_id": "ALLOC-0002",
  "id": "ALLOC-0002",
  "claim_id": "ALLOC-0002",
  "segment_id": "ALLOC-0002",
  "cidr": "10.200.2.0/24",
  "allocation_cidr": "10.200.2.0/24",
  "segment_cidr": "10.200.2.0/24",
  "allocated_cidr": "10.200.2.0/24",
  "prefix": "10.200.2.0/24",
  "prefix_length": 24,
  "pool_cidr": "10.200.0.0/16",
  "pool_prefix_length": 16,
  "access_domains": [
    "acc-a",
    "acc-b"
  ],
  "backup_source": "bak-new",
  "config_version": 10,
  "version": 10,
  "status": "active",
  "created_at": "2026-12-06T06:00:48+00:00",
  "routing_check": [
    {
      "domain": "acc-a",
      "target_source": "bak-new",
      "conforms": true,
      "winning_routes": [
        {
          "prefix": "10.200.0.0/16",
          "prefix_length": 16,
          "source_domain": "bak-new",
          "origin": "imported",
          "next_hop": "10.200.0.254"
        }
      ]
    },
    {
      "domain": "acc-b",
      "target_source": "bak-new",
      "conforms": true,
      "winning_routes": [
        {
          "prefix": "10.200.0.0/16",
          "prefix_length": 16,
          "source_domain": "bak-new",
          "origin": "imported",
          "next_hop": "10.200.0.254"
        }
      ]
    }
  ]
}

======================================================================
== 7. 多接入域裁决不一致则拒领并说明原因（种子拓扑：池 10.10.0.0/16，office 与 dmz 导入顺序相反）
======================================================================
[HTTP 409] POST /api/allocations
{
  "error": {
    "code": "no_routing_qualified_segment",
    "message": "地址池 10.10.0.0/16 中不存在这样的 /24 网段：它在每个接入域内的全部地址都必须选中备份源域 backup-core；当前路由表存在更细路由遮挡或同前缀裁决不符。",
    "details": {
      "pool_cidr": "10.10.0.0/16",
      "prefix_length": 24,
      "access_domains": [
        "vrf-office",
        "vrf-dmz"
      ],
      "backup_source": "backup-core",
      "reason": "no_routing_qualified_segment",
      "first_candidate": "10.10.0.0/24",
      "blocking": [
        {
          "range_cidr": "10.10.1.0/24",
          "domain": "vrf-office",
          "reason": "wrong_source",
          "winner_source_domain": "vrf-office",
          "winner_prefix": "10.10.1.0/24",
          "next_hop": "10.10.1.254"
        },
        {
          "range_cidr": "10.10.128.0/17",
          "domain": "vrf-dmz",
          "reason": "wrong_source",
          "winner_source_domain": "backup-peer",
          "winner_prefix": "10.10.0.0/16",
          "next_hop": "10.10.0.2"
        },
        {
          "range_cidr": "10.10.64.0/18",
          "domain": "vrf-dmz",
          "reason": "wrong_source",
          "winner_source_domain": "backup-peer",
          "winner_prefix": "10.10.0.0/16",
          "next_hop": "10.10.0.2"
        },
        {
          "range_cidr": "10.10.32.0/19",
          "domain": "vrf-dmz",
          "reason": "wrong_source",
          "winner_source_domain": "backup-peer",
          "winner_prefix": "10.10.0.0/16",
          "next_hop": "10.10.0.2"
        },
        {
          "range_cidr": "10.10.16.0/20",
          "domain": "vrf-dmz",
          "reason": "wrong_source",
          "winner_source_domain": "backup-peer",
          "winner_prefix": "10.10.0.0/16",
          "next_hop": "10.10.0.2"
        },
        {
          "range_cidr": "10.10.8.0/21",
          "domain": "vrf-dmz",
          "reason": "wrong_source",
          "winner_source_domain": "backup-peer",
          "winner_prefix": "10.10.0.0/16",
          "next_hop": "10.10.0.2"
        },
        {
          "range_cidr": "10.10.4.0/22",
          "domain": "vrf-dmz",
          "reason": "wrong_source",
          "winner_source_domain": "backup-peer",
          "winner_prefix": "10.10.0.0/16",
          "next_hop": "10.10.0.2"
        },
        {
          "range_cidr": "10.10.2.0/23",
          "domain": "vrf-dmz",
          "reason": "wrong_source",
          "winner_source_domain": "backup-peer",
          "winner_prefix": "10.10.0.0/16",
          "next_hop": "10.10.0.2"
        },
        {
          "range_cidr": "10.10.0.0/24",
          "domain": "vrf-dmz",
          "reason": "wrong_source",
          "winner_source_domain": "backup-peer",
          "winner_prefix": "10.10.0.0/16",
          "next_hop": "10.10.0.2"
        }
      ],
      "blocking_range_count": 9,
      "hint": "可增删路由/调整导入顺序消除遮挡，或更换地址池、放大前缀长度后重试；本次领用未创建任何占用记录。"
    }
  }
}

-- 拒领后占用记录保持原样（仍只有第 4、6 步两条）--
[HTTP 200] GET /api/allocations
{
  "count": 2,
  "current_config_version": 10,
  "allocations": [
    {
      "allocation_id": "ALLOC-0001",
      "id": "ALLOC-0001",
      "claim_id": "ALLOC-0001",
      "segment_id": "ALLOC-0001",
      "cidr": "10.200.0.0/24",
      "allocation_cidr": "10.200.0.0/24",
      "segment_cidr": "10.200.0.0/24",
      "allocated_cidr": "10.200.0.0/24",
      "prefix": "10.200.0.0/24",
      "prefix_length": 24,
      "pool_cidr": "10.200.0.0/16",
      "pool_prefix_length": 16,
      "access_domains": [
        "acc-a",
        "acc-b"
      ],
      "backup_source": "bak-new",
      "config_version": 10,
      "version": 10,
      "status": "active",
      "created_at": "2026-12-06T06:00:48+00:00",
      "routing_check": [
        {
          "domain": "acc-a",
          "target_source": "bak-new",
          "conforms": true,
          "winning_routes": [
            {
              "prefix": "10.200.0.0/16",
              "prefix_length": 16,
              "source_domain": "bak-new",
              "origin": "imported",
              "next_hop": "10.200.0.254"
            }
          ]
        },
        {
          "domain": "acc-b",
          "target_source": "bak-new",
          "conforms": true,
          "winning_routes": [
            {
              "prefix": "10.200.0.0/16",
              "prefix_length": 16,
              "source_domain": "bak-new",
              "origin": "imported",
              "next_hop": "10.200.0.254"
            }
          ]
        }
      ]
    },
    {
      "allocation_id": "ALLOC-0002",
      "id": "ALLOC-0002",
      "claim_id": "ALLOC-0002",
      "segment_id": "ALLOC-0002",
      "cidr": "10.200.2.0/24",
      "allocation_cidr": "10.200.2.0/24",
      "segment_cidr": "10.200.2.0/24",
      "allocated_cidr": "10.200.2.0/24",
      "prefix": "10.200.2.0/24",
      "prefix_length": 24,
      "pool_cidr": "10.200.0.0/16",
      "pool_prefix_length": 16,
      "access_domains": [
        "acc-a",
        "acc-b"
      ],
      "backup_source": "bak-new",
      "config_version": 10,
      "version": 10,
      "status": "active",
      "created_at": "2026-12-06T06:00:48+00:00",
      "routing_check": [
        {
          "domain": "acc-a",
          "target_source": "bak-new",
          "conforms": true,
          "winning_routes": [
            {
              "prefix": "10.200.0.0/16",
              "prefix_length": 16,
              "source_domain": "bak-new",
              "origin": "imported",
              "next_hop": "10.200.0.254"
            }
          ]
        },
        {
          "domain": "acc-b",
          "target_source": "bak-new",
          "conforms": true,
          "winning_routes": [
            {
              "prefix": "10.200.0.0/16",
              "prefix_length": 16,
              "source_domain": "bak-new",
              "origin": "imported",
              "next_hop": "10.200.0.254"
            }
          ]
        }
      ]
    }
  ],
  "items": [
    {
      "allocation_id": "ALLOC-0001",
      "id": "ALLOC-0001",
      "claim_id": "ALLOC-0001",
      "segment_id": "ALLOC-0001",
      "cidr": "10.200.0.0/24",
      "allocation_cidr": "10.200.0.0/24",
      "segment_cidr": "10.200.0.0/24",
      "allocated_cidr": "10.200.0.0/24",
      "prefix": "10.200.0.0/24",
      "prefix_length": 24,
      "pool_cidr": "10.200.0.0/16",
      "pool_prefix_length": 16,
      "access_domains": [
        "acc-a",
        "acc-b"
      ],
      "backup_source": "bak-new",
      "config_version": 10,
      "version": 10,
      "status": "active",
      "created_at": "2026-12-06T06:00:48+00:00",
      "routing_check": [
        {
          "domain": "acc-a",
          "target_source": "bak-new",
          "conforms": true,
          "winning_routes": [
            {
              "prefix": "10.200.0.0/16",
              "prefix_length": 16,
              "source_domain": "bak-new",
              "origin": "imported",
              "next_hop": "10.200.0.254"
            }
          ]
        },
        {
          "domain": "acc-b",
          "target_source": "bak-new",
          "conforms": true,
          "winning_routes": [
            {
              "prefix": "10.200.0.0/16",
              "prefix_length": 16,
              "source_domain": "bak-new",
              "origin": "imported",
              "next_hop": "10.200.0.254"
            }
          ]
        }
      ]
    },
    {
      "allocation_id": "ALLOC-0002",
      "id": "ALLOC-0002",
      "claim_id": "ALLOC-0002",
      "segment_id": "ALLOC-0002",
      "cidr": "10.200.2.0/24",
      "allocation_cidr": "10.200.2.0/24",
      "segment_cidr": "10.200.2.0/24",
      "allocated_cidr": "10.200.2.0/24",
      "prefix": "10.200.2.0/24",
      "prefix_length": 24,
      "pool_cidr": "10.200.0.0/16",
      "pool_prefix_length": 16,
      "access_domains": [
        "acc-a",
        "acc-b"
      ],
      "backup_source": "bak-new",
      "config_version": 10,
      "version": 10,
      "status": "active",
      "created_at": "2026-12-06T06:00:48+00:00",
      "routing_check": [
        {
          "domain": "acc-a",
          "target_source": "bak-new",
          "conforms": true,
          "winning_routes": [
            {
              "prefix": "10.200.0.0/16",
              "prefix_length": 16,
              "source_domain": "bak-new",
              "origin": "imported",
              "next_hop": "10.200.0.254"
            }
          ]
        },
        {
          "domain": "acc-b",
          "target_source": "bak-new",
          "conforms": true,
          "winning_routes": [
            {
              "prefix": "10.200.0.0/16",
              "prefix_length": 16,
              "source_domain": "bak-new",
              "origin": "imported",
              "next_hop": "10.200.0.254"
            }
          ]
        }
      ]
    }
  ]
}

======================================================================
== 8. /0 地址池也按网段判断：bak-any 持有 0.0.0.0/0 默认路由，acc-zero 导入它 -> 直接发 0.0.0.0/24
======================================================================
[HTTP 201] POST /api/domains
{
  "name": "bak-any",
  "description": "",
  "route_count": 0,
  "import_sources": [],
  "routes": []
}
[HTTP 200] PUT /api/domains/bak-any/routes
{
  "domain": "bak-any",
  "replaced_existing": false,
  "config_version": 12,
  "route": {
    "prefix": "0.0.0.0/0",
    "prefix_length": 0,
    "next_hop": "10.0.0.1"
  }
}
[HTTP 201] POST /api/domains
{
  "name": "acc-zero",
  "description": "",
  "route_count": 0,
  "import_sources": [],
  "routes": []
}
[HTTP 200] PUT /api/domains/acc-zero/imports
{
  "name": "acc-zero",
  "description": "",
  "route_count": 0,
  "import_sources": [
    "bak-any"
  ],
  "routes": []
}
[HTTP 201] POST /api/allocations
{
  "allocation_id": "ALLOC-0003",
  "id": "ALLOC-0003",
  "claim_id": "ALLOC-0003",
  "segment_id": "ALLOC-0003",
  "cidr": "0.0.0.0/24",
  "allocation_cidr": "0.0.0.0/24",
  "segment_cidr": "0.0.0.0/24",
  "allocated_cidr": "0.0.0.0/24",
  "prefix": "0.0.0.0/24",
  "prefix_length": 24,
  "pool_cidr": "0.0.0.0/0",
  "pool_prefix_length": 0,
  "access_domains": [
    "acc-zero"
  ],
  "backup_source": "bak-any",
  "config_version": 14,
  "version": 14,
  "status": "active",
  "created_at": "2026-12-06T06:00:48+00:00",
  "routing_check": [
    {
      "domain": "acc-zero",
      "target_source": "bak-any",
      "conforms": true,
      "winning_routes": [
        {
          "prefix": "0.0.0.0/0",
          "prefix_length": 0,
          "source_domain": "bak-any",
          "origin": "imported",
          "next_hop": "10.0.0.1"
        }
      ]
    }
  ]
}

======================================================================
== 9. 发放与改路交错：给 bak-old 增加一条覆盖 ALLOC-0001（10.200.0.0/24）的更细 /24 遮挡
======================================================================
[HTTP 200] PUT /api/domains/bak-old/routes
{
  "domain": "bak-old",
  "replaced_existing": false,
  "config_version": 15,
  "route": {
    "prefix": "10.200.0.0/24",
    "prefix_length": 24,
    "next_hop": "10.200.9.9"
  }
}

-- 改路后 10.200.0.7 在两个接入域都改走 bak-old（ALLOC-0001 对应的段已不再指向 bak-new）--
[HTTP 200] POST /api/lookup/batch
{
  "domain": "acc-a",
  "config_version": 15,
  "count": 1,
  "results": [
    {
      "destination": "10.200.0.7",
      "reachable": true,
      "prefix": "10.200.0.0/24",
      "prefix_length": 24,
      "source_domain": "bak-old",
      "origin": "imported",
      "next_hop": "10.200.9.9",
      "reason": null
    }
  ]
}
[HTTP 200] POST /api/lookup/batch
{
  "domain": "acc-b",
  "config_version": 15,
  "count": 1,
  "results": [
    {
      "destination": "10.200.0.7",
      "reachable": true,
      "prefix": "10.200.0.0/24",
      "prefix_length": 24,
      "source_domain": "bak-old",
      "origin": "imported",
      "next_hop": "10.200.9.9",
      "reason": null
    }
  ]
}

-- 但 ALLOC-0001 仍占用、CIDR 与发放时 config_version 不变（路由变动不释放已领段）--
[HTTP 200] GET /api/allocations/ALLOC-0001
{
  "allocation_id": "ALLOC-0001",
  "id": "ALLOC-0001",
  "claim_id": "ALLOC-0001",
  "segment_id": "ALLOC-0001",
  "cidr": "10.200.0.0/24",
  "allocation_cidr": "10.200.0.0/24",
  "segment_cidr": "10.200.0.0/24",
  "allocated_cidr": "10.200.0.0/24",
  "prefix": "10.200.0.0/24",
  "prefix_length": 24,
  "pool_cidr": "10.200.0.0/16",
  "pool_prefix_length": 16,
  "access_domains": [
    "acc-a",
    "acc-b"
  ],
  "backup_source": "bak-new",
  "config_version": 10,
  "version": 10,
  "status": "active",
  "created_at": "2026-12-06T06:00:48+00:00",
  "routing_check": [
    {
      "domain": "acc-a",
      "target_source": "bak-new",
      "conforms": true,
      "winning_routes": [
        {
          "prefix": "10.200.0.0/16",
          "prefix_length": 16,
          "source_domain": "bak-new",
          "origin": "imported",
          "next_hop": "10.200.0.254"
        }
      ]
    },
    {
      "domain": "acc-b",
      "target_source": "bak-new",
      "conforms": true,
      "winning_routes": [
        {
          "prefix": "10.200.0.0/16",
          "prefix_length": 16,
          "source_domain": "bak-new",
          "origin": "imported",
          "next_hop": "10.200.0.254"
        }
      ]
    }
  ]
}

======================================================================
== 10. 改路后再次领用同参数：0 段被新遮挡+占用、1 段被 /25 遮挡、2 段被 ALLOC-0002 占用 -> 发 10.200.3.0/24（新版本）
======================================================================
[HTTP 201] POST /api/allocations
{
  "allocation_id": "ALLOC-0004",
  "id": "ALLOC-0004",
  "claim_id": "ALLOC-0004",
  "segment_id": "ALLOC-0004",
  "cidr": "10.200.3.0/24",
  "allocation_cidr": "10.200.3.0/24",
  "segment_cidr": "10.200.3.0/24",
  "allocated_cidr": "10.200.3.0/24",
  "prefix": "10.200.3.0/24",
  "prefix_length": 24,
  "pool_cidr": "10.200.0.0/16",
  "pool_prefix_length": 16,
  "access_domains": [
    "acc-a",
    "acc-b"
  ],
  "backup_source": "bak-new",
  "config_version": 15,
  "version": 15,
  "status": "active",
  "created_at": "2026-12-06T06:00:49+00:00",
  "routing_check": [
    {
      "domain": "acc-a",
      "target_source": "bak-new",
      "conforms": true,
      "winning_routes": [
        {
          "prefix": "10.200.0.0/16",
          "prefix_length": 16,
          "source_domain": "bak-new",
          "origin": "imported",
          "next_hop": "10.200.0.254"
        }
      ]
    },
    {
      "domain": "acc-b",
      "target_source": "bak-new",
      "conforms": true,
      "winning_routes": [
        {
          "prefix": "10.200.0.0/16",
          "prefix_length": 16,
          "source_domain": "bak-new",
          "origin": "imported",
          "next_hop": "10.200.0.254"
        }
      ]
    }
  ]
}

======================================================================
== 11. 凭编号归还 ALLOC-0001（DELETE）：释放 10.200.0.0/24；该段仍被路由遮挡，不会被重新发放
======================================================================
[HTTP 200] DELETE /api/allocations/ALLOC-0001
{
  "released": "ALLOC-0001",
  "allocation_id": "ALLOC-0001",
  "cidr": "10.200.0.0/24",
  "config_version": 10,
  "remaining": 3
}
[HTTP 201] POST /api/allocations
{
  "allocation_id": "ALLOC-0005",
  "id": "ALLOC-0005",
  "claim_id": "ALLOC-0005",
  "segment_id": "ALLOC-0005",
  "cidr": "10.200.4.0/24",
  "allocation_cidr": "10.200.4.0/24",
  "segment_cidr": "10.200.4.0/24",
  "allocated_cidr": "10.200.4.0/24",
  "prefix": "10.200.4.0/24",
  "prefix_length": 24,
  "pool_cidr": "10.200.0.0/16",
  "pool_prefix_length": 16,
  "access_domains": [
    "acc-a",
    "acc-b"
  ],
  "backup_source": "bak-new",
  "config_version": 15,
  "version": 15,
  "status": "active",
  "created_at": "2026-12-06T06:00:49+00:00",
  "routing_check": [
    {
      "domain": "acc-a",
      "target_source": "bak-new",
      "conforms": true,
      "winning_routes": [
        {
          "prefix": "10.200.0.0/16",
          "prefix_length": 16,
          "source_domain": "bak-new",
          "origin": "imported",
          "next_hop": "10.200.0.254"
        }
      ]
    },
    {
      "domain": "acc-b",
      "target_source": "bak-new",
      "conforms": true,
      "winning_routes": [
        {
          "prefix": "10.200.0.0/16",
          "prefix_length": 16,
          "source_domain": "bak-new",
          "origin": "imported",
          "next_hop": "10.200.0.254"
        }
      ]
    }
  ]
}

======================================================================
== 12. 归还 ALLOC-0002（10.200.2.0/24）后再次领用：该段路由仍合格且已释放 -> CIDR 复用、编号递增
======================================================================
[HTTP 200] POST /api/allocations/ALLOC-0002/release
{
  "released": "ALLOC-0002",
  "allocation_id": "ALLOC-0002",
  "cidr": "10.200.2.0/24",
  "config_version": 10,
  "remaining": 3
}
[HTTP 201] POST /api/allocations
{
  "allocation_id": "ALLOC-0006",
  "id": "ALLOC-0006",
  "claim_id": "ALLOC-0006",
  "segment_id": "ALLOC-0006",
  "cidr": "10.200.2.0/24",
  "allocation_cidr": "10.200.2.0/24",
  "segment_cidr": "10.200.2.0/24",
  "allocated_cidr": "10.200.2.0/24",
  "prefix": "10.200.2.0/24",
  "prefix_length": 24,
  "pool_cidr": "10.200.0.0/16",
  "pool_prefix_length": 16,
  "access_domains": [
    "acc-a",
    "acc-b"
  ],
  "backup_source": "bak-new",
  "config_version": 15,
  "version": 15,
  "status": "active",
  "created_at": "2026-12-06T06:00:49+00:00",
  "routing_check": [
    {
      "domain": "acc-a",
      "target_source": "bak-new",
      "conforms": true,
      "winning_routes": [
        {
          "prefix": "10.200.0.0/16",
          "prefix_length": 16,
          "source_domain": "bak-new",
          "origin": "imported",
          "next_hop": "10.200.0.254"
        }
      ]
    },
    {
      "domain": "acc-b",
      "target_source": "bak-new",
      "conforms": true,
      "winning_routes": [
        {
          "prefix": "10.200.0.0/16",
          "prefix_length": 16,
          "source_domain": "bak-new",
          "origin": "imported",
          "next_hop": "10.200.0.254"
        }
      ]
    }
  ]
}

======================================================================
== 13. 当前全部领用记录与健康版本
======================================================================
[HTTP 200] GET /api/allocations
{
  "count": 4,
  "current_config_version": 15,
  "allocations": [
    {
      "allocation_id": "ALLOC-0003",
      "id": "ALLOC-0003",
      "claim_id": "ALLOC-0003",
      "segment_id": "ALLOC-0003",
      "cidr": "0.0.0.0/24",
      "allocation_cidr": "0.0.0.0/24",
      "segment_cidr": "0.0.0.0/24",
      "allocated_cidr": "0.0.0.0/24",
      "prefix": "0.0.0.0/24",
      "prefix_length": 24,
      "pool_cidr": "0.0.0.0/0",
      "pool_prefix_length": 0,
      "access_domains": [
        "acc-zero"
      ],
      "backup_source": "bak-any",
      "config_version": 14,
      "version": 14,
      "status": "active",
      "created_at": "2026-12-06T06:00:48+00:00",
      "routing_check": [
        {
          "domain": "acc-zero",
          "target_source": "bak-any",
          "conforms": true,
          "winning_routes": [
            {
              "prefix": "0.0.0.0/0",
              "prefix_length": 0,
              "source_domain": "bak-any",
              "origin": "imported",
              "next_hop": "10.0.0.1"
            }
          ]
        }
      ]
    },
    {
      "allocation_id": "ALLOC-0004",
      "id": "ALLOC-0004",
      "claim_id": "ALLOC-0004",
      "segment_id": "ALLOC-0004",
      "cidr": "10.200.3.0/24",
      "allocation_cidr": "10.200.3.0/24",
      "segment_cidr": "10.200.3.0/24",
      "allocated_cidr": "10.200.3.0/24",
      "prefix": "10.200.3.0/24",
      "prefix_length": 24,
      "pool_cidr": "10.200.0.0/16",
      "pool_prefix_length": 16,
      "access_domains": [
        "acc-a",
        "acc-b"
      ],
      "backup_source": "bak-new",
      "config_version": 15,
      "version": 15,
      "status": "active",
      "created_at": "2026-12-06T06:00:49+00:00",
      "routing_check": [
        {
          "domain": "acc-a",
          "target_source": "bak-new",
          "conforms": true,
          "winning_routes": [
            {
              "prefix": "10.200.0.0/16",
              "prefix_length": 16,
              "source_domain": "bak-new",
              "origin": "imported",
              "next_hop": "10.200.0.254"
            }
          ]
        },
        {
          "domain": "acc-b",
          "target_source": "bak-new",
          "conforms": true,
          "winning_routes": [
            {
              "prefix": "10.200.0.0/16",
              "prefix_length": 16,
              "source_domain": "bak-new",
              "origin": "imported",
              "next_hop": "10.200.0.254"
            }
          ]
        }
      ]
    },
    {
      "allocation_id": "ALLOC-0005",
      "id": "ALLOC-0005",
      "claim_id": "ALLOC-0005",
      "segment_id": "ALLOC-0005",
      "cidr": "10.200.4.0/24",
      "allocation_cidr": "10.200.4.0/24",
      "segment_cidr": "10.200.4.0/24",
      "allocated_cidr": "10.200.4.0/24",
      "prefix": "10.200.4.0/24",
      "prefix_length": 24,
      "pool_cidr": "10.200.0.0/16",
      "pool_prefix_length": 16,
      "access_domains": [
        "acc-a",
        "acc-b"
      ],
      "backup_source": "bak-new",
      "config_version": 15,
      "version": 15,
      "status": "active",
      "created_at": "2026-12-06T06:00:49+00:00",
      "routing_check": [
        {
          "domain": "acc-a",
          "target_source": "bak-new",
          "conforms": true,
          "winning_routes": [
            {
              "prefix": "10.200.0.0/16",
              "prefix_length": 16,
              "source_domain": "bak-new",
              "origin": "imported",
              "next_hop": "10.200.0.254"
            }
          ]
        },
        {
          "domain": "acc-b",
          "target_source": "bak-new",
          "conforms": true,
          "winning_routes": [
            {
              "prefix": "10.200.0.0/16",
              "prefix_length": 16,
              "source_domain": "bak-new",
              "origin": "imported",
              "next_hop": "10.200.0.254"
            }
          ]
        }
      ]
    },
    {
      "allocation_id": "ALLOC-0006",
      "id": "ALLOC-0006",
      "claim_id": "ALLOC-0006",
      "segment_id": "ALLOC-0006",
      "cidr": "10.200.2.0/24",
      "allocation_cidr": "10.200.2.0/24",
      "segment_cidr": "10.200.2.0/24",
      "allocated_cidr": "10.200.2.0/24",
      "prefix": "10.200.2.0/24",
      "prefix_length": 24,
      "pool_cidr": "10.200.0.0/16",
      "pool_prefix_length": 16,
      "access_domains": [
        "acc-a",
        "acc-b"
      ],
      "backup_source": "bak-new",
      "config_version": 15,
      "version": 15,
      "status": "active",
      "created_at": "2026-12-06T06:00:49+00:00",
      "routing_check": [
        {
          "domain": "acc-a",
          "target_source": "bak-new",
          "conforms": true,
          "winning_routes": [
            {
              "prefix": "10.200.0.0/16",
              "prefix_length": 16,
              "source_domain": "bak-new",
              "origin": "imported",
              "next_hop": "10.200.0.254"
            }
          ]
        },
        {
          "domain": "acc-b",
          "target_source": "bak-new",
          "conforms": true,
          "winning_routes": [
            {
              "prefix": "10.200.0.0/16",
              "prefix_length": 16,
              "source_domain": "bak-new",
              "origin": "imported",
              "next_hop": "10.200.0.254"
            }
          ]
        }
      ]
    }
  ],
  "items": [
    {
      "allocation_id": "ALLOC-0003",
      "id": "ALLOC-0003",
      "claim_id": "ALLOC-0003",
      "segment_id": "ALLOC-0003",
      "cidr": "0.0.0.0/24",
      "allocation_cidr": "0.0.0.0/24",
      "segment_cidr": "0.0.0.0/24",
      "allocated_cidr": "0.0.0.0/24",
      "prefix": "0.0.0.0/24",
      "prefix_length": 24,
      "pool_cidr": "0.0.0.0/0",
      "pool_prefix_length": 0,
      "access_domains": [
        "acc-zero"
      ],
      "backup_source": "bak-any",
      "config_version": 14,
      "version": 14,
      "status": "active",
      "created_at": "2026-12-06T06:00:48+00:00",
      "routing_check": [
        {
          "domain": "acc-zero",
          "target_source": "bak-any",
          "conforms": true,
          "winning_routes": [
            {
              "prefix": "0.0.0.0/0",
              "prefix_length": 0,
              "source_domain": "bak-any",
              "origin": "imported",
              "next_hop": "10.0.0.1"
            }
          ]
        }
      ]
    },
    {
      "allocation_id": "ALLOC-0004",
      "id": "ALLOC-0004",
      "claim_id": "ALLOC-0004",
      "segment_id": "ALLOC-0004",
      "cidr": "10.200.3.0/24",
      "allocation_cidr": "10.200.3.0/24",
      "segment_cidr": "10.200.3.0/24",
      "allocated_cidr": "10.200.3.0/24",
      "prefix": "10.200.3.0/24",
      "prefix_length": 24,
      "pool_cidr": "10.200.0.0/16",
      "pool_prefix_length": 16,
      "access_domains": [
        "acc-a",
        "acc-b"
      ],
      "backup_source": "bak-new",
      "config_version": 15,
      "version": 15,
      "status": "active",
      "created_at": "2026-12-06T06:00:49+00:00",
      "routing_check": [
        {
          "domain": "acc-a",
          "target_source": "bak-new",
          "conforms": true,
          "winning_routes": [
            {
              "prefix": "10.200.0.0/16",
              "prefix_length": 16,
              "source_domain": "bak-new",
              "origin": "imported",
              "next_hop": "10.200.0.254"
            }
          ]
        },
        {
          "domain": "acc-b",
          "target_source": "bak-new",
          "conforms": true,
          "winning_routes": [
            {
              "prefix": "10.200.0.0/16",
              "prefix_length": 16,
              "source_domain": "bak-new",
              "origin": "imported",
              "next_hop": "10.200.0.254"
            }
          ]
        }
      ]
    },
    {
      "allocation_id": "ALLOC-0005",
      "id": "ALLOC-0005",
      "claim_id": "ALLOC-0005",
      "segment_id": "ALLOC-0005",
      "cidr": "10.200.4.0/24",
      "allocation_cidr": "10.200.4.0/24",
      "segment_cidr": "10.200.4.0/24",
      "allocated_cidr": "10.200.4.0/24",
      "prefix": "10.200.4.0/24",
      "prefix_length": 24,
      "pool_cidr": "10.200.0.0/16",
      "pool_prefix_length": 16,
      "access_domains": [
        "acc-a",
        "acc-b"
      ],
      "backup_source": "bak-new",
      "config_version": 15,
      "version": 15,
      "status": "active",
      "created_at": "2026-12-06T06:00:49+00:00",
      "routing_check": [
        {
          "domain": "acc-a",
          "target_source": "bak-new",
          "conforms": true,
          "winning_routes": [
            {
              "prefix": "10.200.0.0/16",
              "prefix_length": 16,
              "source_domain": "bak-new",
              "origin": "imported",
              "next_hop": "10.200.0.254"
            }
          ]
        },
        {
          "domain": "acc-b",
          "target_source": "bak-new",
          "conforms": true,
          "winning_routes": [
            {
              "prefix": "10.200.0.0/16",
              "prefix_length": 16,
              "source_domain": "bak-new",
              "origin": "imported",
              "next_hop": "10.200.0.254"
            }
          ]
        }
      ]
    },
    {
      "allocation_id": "ALLOC-0006",
      "id": "ALLOC-0006",
      "claim_id": "ALLOC-0006",
      "segment_id": "ALLOC-0006",
      "cidr": "10.200.2.0/24",
      "allocation_cidr": "10.200.2.0/24",
      "segment_cidr": "10.200.2.0/24",
      "allocated_cidr": "10.200.2.0/24",
      "prefix": "10.200.2.0/24",
      "prefix_length": 24,
      "pool_cidr": "10.200.0.0/16",
      "pool_prefix_length": 16,
      "access_domains": [
        "acc-a",
        "acc-b"
      ],
      "backup_source": "bak-new",
      "config_version": 15,
      "version": 15,
      "status": "active",
      "created_at": "2026-12-06T06:00:49+00:00",
      "routing_check": [
        {
          "domain": "acc-a",
          "target_source": "bak-new",
          "conforms": true,
          "winning_routes": [
            {
              "prefix": "10.200.0.0/16",
              "prefix_length": 16,
              "source_domain": "bak-new",
              "origin": "imported",
              "next_hop": "10.200.0.254"
            }
          ]
        },
        {
          "domain": "acc-b",
          "target_source": "bak-new",
          "conforms": true,
          "winning_routes": [
            {
              "prefix": "10.200.0.0/16",
              "prefix_length": 16,
              "source_domain": "bak-new",
              "origin": "imported",
              "next_hop": "10.200.0.254"
            }
          ]
        }
      ]
    }
  ]
}
[HTTP 200] GET /api/health
{
  "status": "ok",
  "service": "vrf-backup-segment-sharing",
  "version": "1.0.0",
  "config_version": 15
}

演示完成。可在浏览器打开 http://127.0.0.1:8000/docs，在 “网段领用” 分组中 Try it out。
```

## 2. 并发领用 + 发放/改路交错压测：`python3 scripts/allocation_concurrency_check.py http://127.0.0.1:8000 4`

仅用 Python 标准库；阶段 A 为 24 线程并发领用同一 /16 池，阶段 B 为 3 个持续领用线程
与 1 个反复改写 `backup-core 10.0.0.0/8` 下一跳的写线程交错 4 秒。实测：

```text
[phaseA] reset + 搭建并发拓扑 cc-bak/cc-acc ...
[phaseA] 24 并发领用完成，耗时 0.062s，成功 24，唯一 CIDR 24，唯一编号 24，重叠检查=OK
[phaseA] PASS
[phaseB] 领用/改路交错压测 4.0s（3 领用线程 + 1 改路线程）...
[phaseB] 领用成功 394，HTTP 码分布 {201: 394}，唯一 CIDR=394，重叠检查=OK，409 拒绝 0 条，硬错误 0 条，发放时配置版本集合 [20, 21, 22, 23, 24, 25, 26, 27]...
[phaseB] PASS
[count] 服务端领用记录数=418，本地统计 A+B=418，一致=OK
[reset] 重置后领用记录数=0（应为 0）: OK
[result] PASS（总耗时 5.0s）
```

结论：24 个并发领用全部 201、CIDR/编号唯一且两两不重叠（0.062s）；阶段 B 394 次成功领用、
零硬错误、零 409，394 个 CIDR 两两不重叠，发放记录跨越多个已提交配置版本（20..27+）；
服务端记录数 418 与本地统计 24+394 完全一致；脚本末尾 reset 后领用记录为 0；`[result] PASS`。
（并发吞吐随机器调度有 ±5% 波动，以上为最终代码本次实测值；前序运行曾测得 398/422、399/423。）

## 3. 基线回归（绝对最终代码上重跑既有脚本）

- `BASE_URL=http://127.0.0.1:8000 bash scripts/demo.sh` → 退出码 0；13 个业务 200，
  两个故意错误更新仍为 400（`invalid_prefix` / `unknown_import_source`），演示结尾正常。
- `python3 scripts/concurrency_check.py http://127.0.0.1:8000 3` →
  `read batches=1278 write cycles=81`，`errors=0 invariant_violations=0`，
  争议地址 `10.10.2.7` 胜者分布 `backup-core:10.10.0.254` 311 次、
  `backup-peer:10.10.0.2` 967 次（均为某一已提交快照下的合法结果），
  reset 后种子矩阵恢复，`[result] PASS`。
- 容器布局等价验证：将 `app/` 与 `requirements.txt` 复制到空目录 `/tmp/container-layout/`，
  执行 `/tmp/venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8001`，
  `/api/health` 200（种子 v1）、`/docs` 200、`POST /api/allocations` 201
  （响应含 `allocation_cidr`/`segment_cidr` 别名键）。
- 最终别名补充：`POST /api/allocate`、`POST /api/allocations/{id}/return`、请求字段
  `cidr_pool` 与响应 `version` 别名均由 `tests/test_allocations.py::test_extra_alias_routes_and_envelope_keys`
  覆盖并通过；最终全量 `pytest -q` 为 **58 passed**。
