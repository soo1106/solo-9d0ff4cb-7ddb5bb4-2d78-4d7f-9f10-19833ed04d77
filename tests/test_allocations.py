"""网段领用专项测试。

覆盖题目验收点：
- 领用契约（CIDR / 领用编号 / 配置版本）、字段与路径别名、/docs 与 OpenAPI；
- 按现有选路规则做**网段级整段核对**：多接入域必须同时选中指定备份源域；
- 更细路由遮挡（/25 内的 /26、/24 内的 /25）会让候选段被跳过；
- /0 地址池同样按网段判断，不逐地址扫描（含性能量级断言）；
- 领不到时返回结构化原因，且占用记录/序号保持原样；
- 并发领用串行化、CIDR 互不重叠；
- 发放与改路交错：路由变动后已领段仍占用、仍记原配置版本；凭编号归还才释放；
- 管理端 reset 清空领用占用。
"""

from __future__ import annotations

import ipaddress
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from conftest import batch_post, index_results
from app.core import ConfigError, Store


ALLOC = "/api/allocations"


def allocate(client, body: dict):
    return client.post(ALLOC, json=body)


def seed_multi_domain_topology(client) -> None:
    """构造“新备份源域 + 遮挡源 + 两个接入域”的演示拓扑。"""
    for name in ("bak-new", "bak-old", "acc-a", "acc-b"):
        resp = client.post("/api/domains", json={"name": name})
        assert resp.status_code == 201, resp.text
    assert client.put(
        "/api/domains/bak-new/routes",
        json={"prefix": "10.200.0.0/16", "next_hop": "10.200.0.254"},
    ).status_code == 200
    assert client.put(
        "/api/domains/bak-old/routes",
        json={"prefix": "10.200.1.0/25", "next_hop": "10.200.1.2"},
    ).status_code == 200
    assert client.put(
        "/api/domains/acc-a/imports", json={"sources": ["bak-new", "bak-old"]}
    ).status_code == 200
    assert client.put(
        "/api/domains/acc-b/imports", json={"sources": ["bak-new", "bak-old"]}
    ).status_code == 200


# ---------------------------------------------------------------------------
# 契约与基本流程
# ---------------------------------------------------------------------------


def test_allocate_seed_returns_cidr_id_and_config_version(client):
    resp = allocate(
        client,
        {
            "pool_cidr": "10.0.0.0/8",
            "prefix_length": 24,
            "access_domains": ["vrf-office", "vrf-dmz"],
            "backup_source": "backup-core",
        },
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["allocation_id"] == "ALLOC-0001"
    assert body["cidr"] == "10.0.0.0/24"
    assert body["prefix_length"] == 24
    assert body["pool_cidr"] == "10.0.0.0/8"
    assert body["access_domains"] == ["vrf-office", "vrf-dmz"]
    assert body["backup_source"] == "backup-core"
    assert body["config_version"] == 1  # 种子快照版本
    assert body["status"] == "active"
    # 响应同时提供常见别名键
    assert body["id"] == body["allocation_id"]
    assert body["allocated_cidr"] == body["cidr"]
    # 核对证据：两个接入域在该段内都由 backup-core 的 10/8 聚合胜出
    check_by_domain = {c["domain"]: c for c in body["routing_check"]}
    assert set(check_by_domain) == {"vrf-office", "vrf-dmz"}
    for check in check_by_domain.values():
        assert check["conforms"] is True
        assert all(r["source_domain"] == "backup-core" for r in check["winning_routes"])
        assert check["winning_routes"][0]["prefix"] == "10.0.0.0/8"

    # 记录可查、可列表
    got = client.get(f"{ALLOC}/ALLOC-0001")
    assert got.status_code == 200 and got.json()["cidr"] == "10.0.0.0/24"
    listing = client.get(ALLOC).json()
    assert listing["count"] == 1
    assert listing["allocations"][0]["allocation_id"] == "ALLOC-0001"


def test_first_fit_ascending_and_occupancy_skips_taken_segment(client):
    body_req = {
        "pool_cidr": "10.0.0.0/8",
        "prefix_length": 24,
        "access_domains": ["vrf-office", "vrf-dmz"],
        "backup_source": "backup-core",
    }
    first = allocate(client, body_req).json()
    second = allocate(client, body_req).json()
    assert first["cidr"] == "10.0.0.0/24"
    # 第一个候选已占用 -> 升序下一个空闲段
    assert second["cidr"] == "10.0.1.0/24"
    assert second["allocation_id"] == "ALLOC-0002"
    cidrs = {a["cidr"] for a in client.get(ALLOC).json()["allocations"]}
    assert cidrs == {"10.0.0.0/24", "10.0.1.0/24"}


def test_alias_fields_and_alias_path_and_openapi(client):
    # 使用别名请求字段 + 别名路径
    resp = client.post(
        "/api/segments/allocate",
        json={
            "pool": "192.168.100.0/24",
            "prefix_len": 24,
            "access_domains": ["vrf-office"],
            "source_domain": "backup-core",
        },
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["cidr"] == "192.168.100.0/24"

    # 另一个别名路径同样可用
    resp2 = client.post(
        "/api/segment-allocations",
        json={
            "pool_cidr": "192.0.2.0/24",
            "prefix_length": 24,
            "access_domains": ["vrf-chain"],
            "backup_source": "vrf-chain",  # 自身本地 /24 即目标源
        },
    )
    assert resp2.status_code == 201, resp2.text
    assert resp2.json()["cidr"] == "192.0.2.0/24"

    spec = client.get("/openapi.json").json()
    assert "/api/allocations" in spec["paths"]
    assert "/api/allocations/{allocation_id}" in spec["paths"]
    # 别名路径已实际注册可用（上面两个 POST 均 201；归还别名在下方用例覆盖），
    # 按现有 /lookup 别名惯例 include_in_schema=False，保持 /docs 契约整洁。
    assert "/api/segments/allocate" not in spec["paths"]
    docs = client.get("/docs")
    assert docs.status_code == 200
    assert "Swagger UI" in docs.text


def test_extra_alias_routes_and_envelope_keys(client):
    # vrf-chain 自身持有 192.0.2.0/24 本地路由，目标源就是它自己 -> 整段合格
    resp = client.post(
        "/api/segments",
        json={"pool_cidr": "192.0.2.0/24", "prefix_length": 24,
              "access_domains": ["vrf-chain"], "backup_source": "vrf-chain"},
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["cidr"] == body["segment_cidr"] == body["allocation_cidr"] == "192.0.2.0/24"
    assert body["version"] == body["config_version"] == 1
    listing = client.get(ALLOC).json()
    assert listing["count"] == 1 and listing["items"][0]["allocation_id"] == body["allocation_id"]

    deleted = client.delete(f"/api/segments/{body['allocation_id']}")
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["remaining"] == 0
    assert client.get(ALLOC).json()["count"] == 0

    # 动词式路径 + cidr_pool 字段别名 + /return 归还别名
    resp2 = client.post(
        "/api/allocate",
        json={"cidr_pool": "192.0.2.0/24", "prefix_length": 24,
              "access_domains": ["vrf-chain"], "backup_source": "vrf-chain"},
    )
    assert resp2.status_code == 201, resp2.text
    aid = resp2.json()["allocation_id"]
    ret = client.post(f"{ALLOC}/{aid}/return")
    assert ret.status_code == 200, ret.text
    assert ret.json()["remaining"] == 0


# ---------------------------------------------------------------------------
# 更细路由遮挡（题目明确要求自测）
# ---------------------------------------------------------------------------


def test_finer_route_occlusion_makes_candidate_segment_skip(client):
    seed_multi_domain_topology(client)
    req = {
        "pool_cidr": "10.200.0.0/16",
        "prefix_length": 24,
        "access_domains": ["acc-a", "acc-b"],
        "backup_source": "bak-new",
    }
    first = allocate(client, req)
    assert first.status_code == 201, first.text
    # 升序第一个 /24 干净 -> 发放 10.200.0.0/24
    assert first.json()["cidr"] == "10.200.0.0/24"

    # 遮挡真实存在：10.200.1.0/25（bak-old 的更细路由）覆盖 10.200.1.0/24 的前半
    for domain in ("acc-a", "acc-b"):
        by_ip = index_results(
            batch_post(client, domain, ["10.200.1.5", "10.200.1.200", "10.200.0.7"])
        )
        assert by_ip["10.200.1.5"]["source_domain"] == "bak-old"
        assert by_ip["10.200.1.5"]["prefix"] == "10.200.1.0/25"
        assert by_ip["10.200.1.200"]["source_domain"] == "bak-new"
        assert by_ip["10.200.0.7"]["source_domain"] == "bak-new"

    # 第二次领用：10.200.0.0/24 已占用；10.200.1.0/24 被 /25 遮挡不合格；
    # 应跳过两者，发放 10.200.2.0/24。
    second = allocate(client, req)
    assert second.status_code == 201, second.text
    assert second.json()["cidr"] == "10.200.2.0/24"
    issued = {a["cidr"] for a in client.get(ALLOC).json()["allocations"]}
    assert "10.200.1.0/24" not in issued
    assert issued == {"10.200.0.0/24", "10.200.2.0/24"}

    # 新段在两个接入域内整段都选 bak-new（抽边界地址核对）
    for domain in ("acc-a", "acc-b"):
        by_ip = index_results(
            batch_post(client, domain, ["10.200.2.0", "10.200.2.255"])
        )
        assert by_ip["10.200.2.0"]["source_domain"] == "bak-new"
        assert by_ip["10.200.2.255"]["source_domain"] == "bak-new"


def test_even_finer_slash26_occludes_half_of_slash25_candidate(client):
    """所需前缀 /25，候选 10.0.0.0/25 内含 /26 遮挡 -> 跳到 10.0.0.128/25。"""
    for name in ("bak", "old", "acc"):
        client.post("/api/domains", json={"name": name})
    client.put(
        "/api/domains/bak/routes", json={"prefix": "10.0.0.0/24", "next_hop": "10.0.0.254"}
    )
    client.put(
        "/api/domains/old/routes", json={"prefix": "10.0.0.0/26", "next_hop": "10.0.0.2"}
    )
    client.put("/api/domains/acc/imports", json={"sources": ["bak", "old"]})

    resp = allocate(
        client,
        {
            "pool_cidr": "10.0.0.0/24",
            "prefix_length": 25,
            "access_domains": ["acc"],
            "backup_source": "bak",
        },
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["cidr"] == "10.0.0.128/25"


def test_cross_domain_requirement_intersection_empty_fails_with_reason(client):
    """office 与 dmz 导入顺序相反：池 10.10/16 内没有任何 /24 能同时选 core。"""
    before = client.get(ALLOC).json()
    assert before["count"] == 0
    resp = allocate(
        client,
        {
            "pool_cidr": "10.10.0.0/16",
            "prefix_length": 24,
            "access_domains": ["vrf-office", "vrf-dmz"],
            "backup_source": "backup-core",
        },
    )
    assert resp.status_code == 409, resp.text
    error = resp.json()["error"]
    assert error["code"] == "no_routing_qualified_segment"
    details = error["details"]
    assert details["reason"] == "no_routing_qualified_segment"
    assert details["backup_source"] == "backup-core"
    assert details["access_domains"] == ["vrf-office", "vrf-dmz"]
    # 诊断里能看到 office 本地 /24 遮挡 10.10.1.0/24
    office_local_block = [
        b for b in details["blocking"]
        if b["range_cidr"] == "10.10.1.0/24" and b["domain"] == "vrf-office"
    ]
    assert office_local_block and office_local_block[0]["winner_source_domain"] == "vrf-office"
    # 领不到：占用记录原样（仍为空），序号未消耗
    assert client.get(ALLOC).json()["count"] == 0
    ok = allocate(
        client,
        {
            "pool_cidr": "10.0.0.0/8",
            "prefix_length": 24,
            "access_domains": ["vrf-office"],
            "backup_source": "backup-core",
        },
    )
    assert ok.status_code == 201
    assert ok.json()["allocation_id"] == "ALLOC-0001"


def test_zero_pool_is_segment_based_and_fast(store):
    """ /0 地址池 + 默认路由：直接给 0.0.0.0/24，且不枚举 2^32 地址。"""
    store.create_domain("bak")
    store.upsert_route("bak", "0.0.0.0/0", "10.0.0.1")
    store.create_domain("acc")
    store.set_imports("acc", ["bak"])
    for i in range(40):  # 铺一批无关细路由，证明复杂度不随地址空间膨胀
        d = f"occl{i % 8}"
        if d not in store.snapshot().domains:
            store.create_domain(d)
        store.upsert_route(d, f"172.{i}.0.0/24", f"172.{i}.0.1")
        if d not in store.snapshot().domains["acc"].sources:
            store.add_import("acc", d)

    started = time.perf_counter()
    allocation = store.allocate_segment(
        pool_cidr="0.0.0.0/0",
        prefix_length=24,
        access_domains=["acc"],
        backup_source="bak",
    )
    elapsed = time.perf_counter() - started
    assert allocation.cidr == "0.0.0.0/24"
    assert elapsed < 2.0, f"/0 领用耗时异常: {elapsed:.3f}s"

    # /0 池中存在 10.1.0.0/24 遮挡时，首个干净候选仍是 0.0.0.0/24
    store.create_domain("intruder")
    store.upsert_route("intruder", "10.1.0.0/24", "10.1.0.1")
    store.add_import("acc", "intruder")
    again = store.allocate_segment(
        pool_cidr="0.0.0.0/0",
        prefix_length=24,
        access_domains=["acc"],
        backup_source="bak",
    )
    # 上一段 0.0.0.0/24 已占用 -> 下一个升序干净段
    assert again.cidr == "0.0.1.0/24"


# ---------------------------------------------------------------------------
# 失败原因、占用守恒、凭编号归还
# ---------------------------------------------------------------------------


def test_routing_failure_is_explained_and_occupancy_unchanged(client):
    for name in ("bak", "old", "acc"):
        client.post("/api/domains", json={"name": name})
    # 池就是唯一候选 /24；old 的同前缀路由在导入顺序中更靠前 -> bak 永远不胜出
    client.put("/api/domains/bak/routes", json={"prefix": "10.0.0.0/24", "next_hop": "10.0.0.1"})
    client.put("/api/domains/old/routes", json={"prefix": "10.0.0.0/24", "next_hop": "10.0.0.2"})
    client.put("/api/domains/acc/imports", json={"sources": ["old", "bak"]})

    resp = allocate(
        client,
        {"pool_cidr": "10.0.0.0/24", "prefix_length": 24,
         "access_domains": ["acc"], "backup_source": "bak"},
    )
    assert resp.status_code == 409
    body = resp.json()["error"]
    assert body["code"] == "no_routing_qualified_segment"
    assert body["details"]["blocking"][0]["winner_source_domain"] == "old"
    assert client.get(ALLOC).json()["count"] == 0

    # 路由修正（调整顺序让 bak 在前）后即可发放
    assert client.put(
        "/api/domains/acc/imports", json={"sources": ["bak", "old"]}
    ).status_code == 200
    ok = allocate(
        client,
        {"pool_cidr": "10.0.0.0/24", "prefix_length": 24,
         "access_domains": ["acc"], "backup_source": "bak"},
    )
    assert ok.status_code == 201, ok.text
    assert ok.json()["cidr"] == "10.0.0.0/24"


def test_occupancy_exhaustion_then_release_by_id_reuses_cidr(client):
    for name in ("bak", "acc"):
        client.post("/api/domains", json={"name": name})
    client.put("/api/domains/bak/routes", json={"prefix": "10.0.0.0/24", "next_hop": "10.0.0.1"})
    client.put("/api/domains/acc/imports", json={"sources": ["bak"]})
    req = {"pool_cidr": "10.0.0.0/24", "prefix_length": 24,
           "access_domains": ["acc"], "backup_source": "bak"}

    first = allocate(client, req)
    assert first.status_code == 201
    assert first.json()["allocation_id"] == "ALLOC-0001"

    busy = allocate(client, req)
    assert busy.status_code == 409
    err = busy.json()["error"]
    assert err["code"] == "all_qualified_segments_occupied"
    assert err["details"]["first_routing_qualified_cidr"] == "10.0.0.0/24"
    assert err["details"]["active_allocations_in_pool"][0]["allocation_id"] == "ALLOC-0001"
    assert client.get(ALLOC).json()["count"] == 1

    # 凭编号归还（DELETE 主接口）
    released = client.delete(f"{ALLOC}/ALLOC-0001")
    assert released.status_code == 200, released.text
    assert released.json()["released"] == "ALLOC-0001"
    assert released.json()["remaining"] == 0

    # 归还后网段可再次发放，CIDR 复用但编号递增（历史序号不回退）
    again = allocate(client, req)
    assert again.status_code == 201
    assert again.json()["cidr"] == "10.0.0.0/24"
    assert again.json()["allocation_id"] == "ALLOC-0002"

    # 归还别名与按 body 归还别名
    assert client.post(f"{ALLOC}/ALLOC-0002/release").status_code == 200
    third = allocate(client, req)
    assert third.status_code == 201
    assert third.json()["allocation_id"] == "ALLOC-0003"
    body_release = client.post(f"{ALLOC}/release", json={"allocation_id": "ALLOC-0003"})
    assert body_release.status_code == 200
    assert client.get(ALLOC).json()["count"] == 0


def test_release_and_get_unknown_id_404(client):
    assert client.get(f"{ALLOC}/ALLOC-9999").status_code == 404
    resp = client.delete(f"{ALLOC}/ALLOC-9999")
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "allocation_not_found"
    assert client.post(f"{ALLOC}/release", json={"allocation_id": "bad/id"}).status_code == 422


# ---------------------------------------------------------------------------
# 输入校验
# ---------------------------------------------------------------------------


def test_allocation_input_validation(client):
    base = {"pool_cidr": "10.0.0.0/8", "prefix_length": 24,
            "access_domains": ["vrf-office"], "backup_source": "backup-core"}

    bad_pool = allocate(client, {**base, "pool_cidr": "10.9.9.9/33"})
    assert bad_pool.status_code == 400
    assert bad_pool.json()["error"]["code"] == "invalid_prefix"

    bad_plen = allocate(client, {**base, "prefix_length": 33})
    assert bad_plen.status_code == 400
    assert bad_plen.json()["error"]["code"] == "invalid_prefix_length"

    too_coarse = allocate(client, {**base, "pool_cidr": "10.0.0.0/16", "prefix_length": 8})
    assert too_coarse.status_code == 400
    assert too_coarse.json()["error"]["code"] == "invalid_prefix_length"

    negative = allocate(client, {**base, "prefix_length": -1})
    assert negative.status_code == 400

    empty_domains = allocate(client, {**base, "access_domains": []})
    assert empty_domains.status_code == 422

    missing_field = client.post(ALLOC, json={"pool_cidr": "10.0.0.0/8"})
    assert missing_field.status_code == 422

    unknown_access = allocate(
        client, {**base, "access_domains": ["vrf-ghost"]}
    )
    assert unknown_access.status_code == 404
    assert unknown_access.json()["error"]["code"] == "domain_not_found"
    assert "vrf-ghost" in unknown_access.json()["error"]["details"]["missing"]

    unknown_source = allocate(
        client, {**base, "backup_source": "backup-ghost"}
    )
    assert unknown_source.status_code == 404
    assert unknown_source.json()["error"]["code"] == "source_domain_not_found"

    # 任何失败都没有产生占用
    assert client.get(ALLOC).json()["count"] == 0


def test_reset_clears_allocations(client):
    resp = allocate(
        client,
        {"pool_cidr": "10.0.0.0/8", "prefix_length": 24,
         "access_domains": ["vrf-office"], "backup_source": "backup-core"},
    )
    assert resp.status_code == 201
    assert client.get(ALLOC).json()["count"] == 1
    reset = client.post("/api/admin/reset")
    assert reset.status_code == 200
    assert client.get(ALLOC).json()["count"] == 0
    again = allocate(
        client,
        {"pool_cidr": "10.0.0.0/8", "prefix_length": 24,
         "access_domains": ["vrf-office"], "backup_source": "backup-core"},
    )
    assert again.json()["allocation_id"] == "ALLOC-0001"


# ---------------------------------------------------------------------------
# 发放与改路交错（题目明确要求自测）
# ---------------------------------------------------------------------------


def test_allocation_survives_route_change_and_rejudges_next_allocation(client):
    req = {
        "pool_cidr": "10.0.0.0/8",
        "prefix_length": 24,
        "access_domains": ["vrf-office", "vrf-dmz"],
        "backup_source": "backup-core",
    }
    a = allocate(client, req)
    assert a.status_code == 201, a.text
    a_body = a.json()
    assert a_body["cidr"] == "10.0.0.0/24"
    assert a_body["config_version"] == 1

    # 发放时该段在两个域都走 core 的 10/8
    for domain in ("vrf-office", "vrf-dmz"):
        by_ip = index_results(batch_post(client, domain, ["10.0.0.5"]))
        assert by_ip["10.0.0.5"]["source_domain"] == "backup-core"

    # ---- 路由变动：新增一个更细 /24 遮挡源，并把它插到两个接入域导入顺序最前 ----
    assert client.post("/api/domains", json={"name": "backup-intruder"}).status_code == 201
    assert client.put(
        "/api/domains/backup-intruder/routes",
        json={"prefix": "10.0.0.0/24", "next_hop": "10.0.0.66"},
    ).status_code == 200
    assert client.put(
        "/api/domains/vrf-office/imports",
        json={"sources": ["backup-intruder", "backup-core", "backup-peer"]},
    ).status_code == 200
    assert client.put(
        "/api/domains/vrf-dmz/imports",
        json={"sources": ["backup-intruder", "backup-peer", "backup-core"]},
    ).status_code == 200
    current_version = client.get("/api/health").json()["config_version"]
    assert current_version == 5  # 建域 + 录路由 + 两次设置导入

    # 改路后 A 段实际已被 intruder 的更细 /24 遮挡
    for domain in ("vrf-office", "vrf-dmz"):
        by_ip = index_results(batch_post(client, domain, ["10.0.0.5"]))
        assert by_ip["10.0.0.5"]["source_domain"] == "backup-intruder"
        assert by_ip["10.0.0.5"]["next_hop"] == "10.0.0.66"

    # 但已领网段仍占用、记录原样（CIDR 与发放时版本都不变）
    got = client.get(f"{ALLOC}/ALLOC-0001").json()
    assert got["cidr"] == "10.0.0.0/24"
    assert got["config_version"] == 1
    assert got["status"] == "active"
    assert client.get(ALLOC).json()["count"] == 1

    # 新领用按新路由 + 现有占用裁决：10.0.0.0/24 既被遮挡又被占用 -> 10.0.1.0/24
    b = allocate(client, req)
    assert b.status_code == 201, b.text
    b_body = b.json()
    assert b_body["cidr"] == "10.0.1.0/24"
    assert b_body["allocation_id"] == "ALLOC-0002"
    assert b_body["config_version"] == current_version
    for domain in ("vrf-office", "vrf-dmz"):
        by_ip = index_results(batch_post(client, domain, ["10.0.1.9"]))
        assert by_ip["10.0.1.9"]["source_domain"] == "backup-core"

    # 凭编号归还 A 后，被遮挡的 10.0.0.0/24 仍因路由不合格而不会被发；
    # 10.0.1.0/24 仍被 B 占用 -> 下一段是 10.0.2.0/24
    assert client.delete(f"{ALLOC}/ALLOC-0001").status_code == 200
    c = allocate(client, req)
    assert c.status_code == 201, c.text
    assert c.json()["cidr"] == "10.0.2.0/24"
    assert c.json()["allocation_id"] == "ALLOC-0003"
    assert client.get(ALLOC).json()["count"] == 2  # B 与 C

    # 归还 B、C 后占用清空；路由遮挡仍在：池级新领用会跳过被遮挡的 10.0.0.0/24，
    # 重新发放升序第一个干净段 10.0.1.0/24（即刚归还的 B 段，CIDR 可复用）。
    client.delete(f"{ALLOC}/ALLOC-0002")
    client.delete(f"{ALLOC}/ALLOC-0003")
    assert client.get(ALLOC).json()["count"] == 0
    reused = allocate(client, req)
    assert reused.status_code == 201, reused.text
    assert reused.json()["cidr"] == "10.0.1.0/24"
    assert reused.json()["allocation_id"] == "ALLOC-0004"

    # 而把地址池直接限定为被遮挡的 10.0.0.0/24（池长=所需前缀）时，必然领不到，
    # 错误原因指向 intruder 的更细 /24 遮挡。
    exact_blocked = allocate(
        client,
        {
            "pool_cidr": "10.0.0.0/24",
            "prefix_length": 24,
            "access_domains": ["vrf-office", "vrf-dmz"],
            "backup_source": "backup-core",
        },
    )
    assert exact_blocked.status_code == 409
    assert exact_blocked.json()["error"]["code"] == "no_routing_qualified_segment"
    assert client.get(ALLOC).json()["count"] == 1  # 失败未产生记录


# ---------------------------------------------------------------------------
# 并发：线程直接打 Store，核对-占用临界区保证不重叠
# ---------------------------------------------------------------------------


def test_concurrent_store_allocations_never_overlap(store):
    store.create_domain("bak")
    store.upsert_route("bak", "10.0.0.0/16", "10.0.0.254")
    store.create_domain("acc")
    store.set_imports("acc", ["bak"])

    results: list = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def worker() -> None:
        try:
            allocation = store.allocate_segment(
                pool_cidr="10.0.0.0/16",
                prefix_length=24,
                access_domains=["acc"],
                backup_source="bak",
            )
            with lock:
                results.append(allocation)
        except BaseException as exc:  # noqa: BLE001
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(32)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert not errors, errors[:3]
    assert len(results) == 32
    ids = [a.allocation_id for a in results]
    cidrs = [a.cidr for a in results]
    assert len(set(ids)) == 32
    assert len(set(cidrs)) == 32
    networks = [ipaddress.IPv4Network(c) for c in cidrs]
    for i, left in enumerate(networks):
        for right in networks[i + 1 :]:
            assert not left.overlaps(right), (left, right)
    assert len(store.list_allocations()) == 32


def test_concurrent_http_allocations_via_testclient(client):
    """16 个线程经 HTTP 同时领用同一 /16 池：全部 201 且网段两两不重叠。"""
    # 用 API 搭好干净拓扑
    client.post("/api/domains", json={"name": "bak"})
    client.post("/api/domains", json={"name": "acc"})
    client.put("/api/domains/bak/routes", json={"prefix": "10.1.0.0/16", "next_hop": "10.1.0.1"})
    client.put("/api/domains/acc/imports", json={"sources": ["bak"]})

    def one(_index: int) -> dict:
        resp = client.post(
            ALLOC,
            json={
                "pool_cidr": "10.1.0.0/16",
                "prefix_length": 24,
                "access_domains": ["acc"],
                "backup_source": "bak",
            },
        )
        return {"status": resp.status_code, "body": resp.json() if resp.status_code == 201 else resp.json()}

    with ThreadPoolExecutor(max_workers=16) as pool:
        outcomes = list(pool.map(one, range(16)))

    assert all(o["status"] == 201 for o in outcomes), [o for o in outcomes if o["status"] != 201]
    cidrs = [o["body"]["cidr"] for o in outcomes]
    assert len(set(cidrs)) == 16
    nets = [ipaddress.IPv4Network(c) for c in cidrs]
    for i, left in enumerate(nets):
        for right in nets[i + 1 :]:
            assert not left.overlaps(right)
    assert client.get(ALLOC).json()["count"] == 16


def test_allocation_vs_route_writer_threads_inprocess(store):
    """领用与路由改写并发跑 1.5 秒：无异常、记录不重叠、版本号都来自已提交快照。"""
    store.create_domain("bak")
    store.upsert_route("bak", "10.0.0.0/8", "10.0.0.1")
    store.create_domain("acc")
    store.set_imports("acc", ["bak"])

    stop = threading.Event()
    allocations: list = []
    errors: list[BaseException] = []
    lock = threading.Lock()
    seen_versions: set[int] = set()

    def allocator() -> None:
        while not stop.is_set():
            try:
                allocation = store.allocate_segment(
                    pool_cidr="10.0.0.0/8",
                    prefix_length=24,
                    access_domains=["acc"],
                    backup_source="bak",
                )
                with lock:
                    allocations.append(allocation)
                    seen_versions.add(allocation.config_version)
            except ConfigError as exc:
                # 池很大，理论上不应出现“领不到”；若出现也必须是受控业务错误
                with lock:
                    errors.append(exc)
            except BaseException as exc:  # noqa: BLE001
                with lock:
                    errors.append(exc)

    def route_writer() -> None:
        toggle = False
        while not stop.is_set():
            try:
                if toggle:
                    store.upsert_route("bak", "10.0.0.0/8", "10.0.0.1")
                else:
                    store.upsert_route("bak", "10.0.0.0/8", "10.0.0.254")
                toggle = not toggle
            except BaseException as exc:  # noqa: BLE001
                with lock:
                    errors.append(exc)

    threads = [threading.Thread(target=allocator) for _ in range(4)]
    threads.append(threading.Thread(target=route_writer))
    for thread in threads:
        thread.start()
    time.sleep(1.5)
    stop.set()
    for thread in threads:
        thread.join(timeout=5)

    assert not errors, errors[:3]
    assert len(allocations) > 20
    cidrs = [a.cidr for a in allocations]
    assert len(set(cidrs)) == len(cidrs)  # 同一进程内每次成功都写入唯一占用
    nets = [ipaddress.IPv4Network(c) for c in cidrs]
    for i, left in enumerate(nets):
        for right in nets[i + 1 :]:
            assert not left.overlaps(right)
    # 发放记录的配置版本都是该 Store 已发布过的快照版本
    assert all(v >= 1 for v in seen_versions)
    assert len(store.list_allocations()) == len(allocations)
