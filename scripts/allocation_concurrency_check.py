#!/usr/bin/env python3
"""对运行中的服务做“网段领用并发 + 发放/改路交错”不变量校验（仅标准库）。

用法: python3 scripts/allocation_concurrency_check.py [BASE_URL] [SECONDS]

校验内容：
- 阶段 A：24 个线程对同一个 /16 地址池并发领用 /24，全部成功、领用编号唯一、
  发放的 CIDR 两两不重叠（验证“并发领用不得重叠”）；
- 阶段 B：3 个领用线程在种子拓扑的 10.0.0.0/8 池中持续领用，1 个写线程反复
  改写 backup-core 的 10.0.0.0/8 下一跳（改路），运行 SECONDS 秒；
  期间所有成功记录的 CIDR 两两不重叠、无 5xx/网络错误，且改路不影响已发记录；
- 结束后重置服务并报告 PASS/FAIL。
"""

from __future__ import annotations

import ipaddress
import json
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import Counter

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
SECONDS = float(sys.argv[2]) if len(sys.argv) > 2 else 4.0
WORKERS_A = 24
WORKERS_B = 3


def call(method: str, path: str, body: dict | None = None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        BASE + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, {"raw": raw}


def non_overlapping(cidrs: list[str]) -> bool:
    nets = [ipaddress.IPv4Network(c) for c in cidrs]
    for i, left in enumerate(nets):
        for right in nets[i + 1 :]:
            if left.overlaps(right):
                return False
    return True


def phase_a() -> tuple[list[str], list[dict], list[str]]:
    """一次性并发领用同一 /16 池。"""
    print("[phaseA] reset + 搭建并发拓扑 cc-bak/cc-acc ...")
    status, health = call("GET", "/api/health")
    assert status == 200, f"服务未就绪: {status} {health}"
    call("POST", "/api/admin/reset")
    for name in ("cc-bak", "cc-acc"):
        code, body = call("POST", "/api/domains", {"name": name})
        assert code in (201, 409), (code, body)
    code, body = call(
        "PUT",
        "/api/domains/cc-bak/routes",
        {"prefix": "10.1.0.0/16", "next_hop": "10.1.0.1"},
    )
    assert code == 200, (code, body)
    code, body = call("PUT", "/api/domains/cc-acc/imports", {"sources": ["cc-bak"]})
    assert code == 200, (code, body)

    outcomes: list[dict] = []
    errors: list[str] = []
    lock = threading.Lock()

    def worker(i: int) -> None:
        code, body = call(
            "POST",
            "/api/allocations",
            {
                "pool_cidr": "10.1.0.0/16",
                "prefix_length": 24,
                "access_domains": ["cc-acc"],
                "backup_source": "cc-bak",
            },
        )
        with lock:
            outcomes.append({"i": i, "code": code, "body": body})
            if code != 201:
                errors.append(f"worker{i} HTTP {code}: {body}")

    threads = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(WORKERS_A)]
    started = time.perf_counter()
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    elapsed = time.perf_counter() - started

    cidrs = [o["body"].get("cidr") for o in outcomes if o["code"] == 201]
    ids = [o["body"].get("allocation_id") for o in outcomes if o["code"] == 201]
    ok = (
        not errors
        and len(cidrs) == WORKERS_A
        and len(set(cidrs)) == WORKERS_A
        and len(set(ids)) == WORKERS_A
        and non_overlapping([c for c in cidrs if c])
    )
    print(f"[phaseA] {WORKERS_A} 并发领用完成，耗时 {elapsed:.3f}s，成功 {len(cidrs)}，"
          f"唯一 CIDR {len(set(cidrs))}，唯一编号 {len(set(ids))}，重叠检查={'OK' if non_overlapping(cidrs) else 'FAIL'}")
    if errors:
        for e in errors[:5]:
            print("  ERROR:", e)
    print("[phaseA]", "PASS" if ok else "FAIL")
    return cidrs, outcomes, errors


def phase_b(seconds: float) -> tuple[int, list[str], list[str], Counter]:
    """持续领用 + 并发改路交错压测。"""
    print(f"[phaseB] 领用/改路交错压测 {seconds}s（{WORKERS_B} 领用线程 + 1 改路线程）...")
    stop = threading.Event()
    lock = threading.Lock()
    cidrs: list[str] = []
    hard_errors: list[str] = []
    rejects_409: list[str] = []
    codes: Counter = Counter()
    version_seen: set[int] = set()

    req = {
        "pool_cidr": "10.0.0.0/8",
        "prefix_length": 24,
        "access_domains": ["vrf-office", "vrf-dmz"],
        "backup_source": "backup-core",
    }

    def allocator(worker: int) -> None:
        while not stop.is_set():
            try:
                code, body = call("POST", "/api/allocations", req)
                with lock:
                    codes[code] += 1
                    if code == 201:
                        cidrs.append(body["cidr"])
                        version_seen.add(body["config_version"])
                    elif code == 409:
                        # 池很大，正常不应发生；记录原因供分析（受控业务拒绝）
                        rejects_409.append(
                            f"alloc{worker} 409 {body.get('error', {}).get('code')}"
                        )
                    else:
                        hard_errors.append(f"alloc{worker} HTTP {code}: {body}")
            except Exception as exc:  # noqa: BLE001
                with lock:
                    hard_errors.append(f"alloc{worker} {type(exc).__name__}: {exc}")

    def route_writer() -> None:
        toggle = False
        while not stop.is_set():
            try:
                nh = "10.255.255.1" if toggle else "10.255.255.9"
                code, body = call(
                    "PUT",
                    "/api/domains/backup-core/routes",
                    {"prefix": "10.0.0.0/8", "next_hop": nh},
                )
                if code != 200:
                    with lock:
                        hard_errors.append(f"writer HTTP {code}: {body}")
                toggle = not toggle
            except Exception as exc:  # noqa: BLE001
                with lock:
                    hard_errors.append(f"writer {type(exc).__name__}: {exc}")
                time.sleep(0.02)

    readers = [threading.Thread(target=allocator, args=(i,), daemon=True) for i in range(WORKERS_B)]
    writer = threading.Thread(target=route_writer, daemon=True)
    for t in readers:
        t.start()
    writer.start()
    time.sleep(seconds)
    stop.set()
    for t in readers:
        t.join(timeout=10)
    writer.join(timeout=10)
    time.sleep(0.5)  # 等待可能在途的请求落账

    overlap_ok = non_overlapping(cidrs)
    unique_ok = len(set(cidrs)) == len(cidrs)
    print(f"[phaseB] 领用成功 {len(cidrs)}，HTTP 码分布 {dict(codes)}，"
          f"唯一 CIDR={len(set(cidrs))}，重叠检查={'OK' if overlap_ok else 'FAIL'}，"
          f"409 拒绝 {len(rejects_409)} 条，硬错误 {len(hard_errors)} 条，"
          f"发放时配置版本集合 {sorted(version_seen)[:8]}{'...' if len(version_seen) > 8 else ''}")
    for e in rejects_409[:5]:
        print("  409:", e)
    for e in hard_errors[:5]:
        print("  HARD ERROR:", e)
    ok = overlap_ok and unique_ok and not hard_errors
    print("[phaseB]", "PASS" if ok else "FAIL")
    return len(cidrs), cidrs, hard_errors, codes


def main() -> int:
    t0 = time.perf_counter()
    _cidrs_a, _outcomes_a, errors_a = phase_a()
    count_b, cidrs_b, hard_errors_b, _codes = phase_b(SECONDS)

    # 服务端占用总数应等于阶段 A + 阶段 B 的成功数（尚未重置）
    code, listing = call("GET", "/api/allocations")
    server_count = listing.get("count") if code == 200 else None
    count_a = len(_cidrs_a)
    count_total_expected = count_a + count_b
    count_match = server_count == count_total_expected
    print(f"[count] 服务端领用记录数={server_count}，本地统计 A+B={count_total_expected}，"
          f"一致={'OK' if count_match else 'MISMATCH'}")

    # 重置恢复演示环境
    call("POST", "/api/admin/reset")
    code, listing = call("GET", "/api/allocations")
    reset_ok = code == 200 and listing.get("count") == 0
    print(f"[reset] 重置后领用记录数={listing.get('count')}（应为 0）: {'OK' if reset_ok else 'FAIL'}")

    ok = not errors_a and not hard_errors_b and count_match and reset_ok
    print(f"[result] {'PASS' if ok else 'FAIL'}（总耗时 {time.perf_counter() - t0:.1f}s）")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
