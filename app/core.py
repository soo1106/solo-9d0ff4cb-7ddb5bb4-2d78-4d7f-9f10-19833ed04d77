"""园区备份网段共享 —— 虚拟路由域导入服务的核心领域逻辑。

设计要点
--------
1. 配置以不可变快照 :class:`Snapshot` 表示；写操作在锁内基于当前快照构造
   新快照，校验全部通过后才整体替换引用，因此“错误更新保留原配置”。
2. 查询只读取一次 ``store.snapshot()`` 并在该快照内完成整批解析，因此同一批
   结果一定取自同一套配置；更新只替换引用，不影响进行中的查询。
3. 导入只读取源域的**本地路由**（``Domain.routes``），绝不递归读取源域自己的
   ``sources``，所以导入项不可能被二次转供（无传递导入）。
4. 选路规则：最长前缀匹配；同前缀（掩码与网络号都相同）时本地路由优先，
   其余按入口域配置的源域顺序（列表越靠前优先级越高）。
"""

from __future__ import annotations

import ipaddress
import threading
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from types import MappingProxyType
from typing import Callable, Mapping, Sequence

IPV4_MAX = (1 << 32) - 1


class ConfigError(Exception):
    """配置/查询语义错误，携带 HTTP 状态码与机器可读 code。"""

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 400,
        code: str = "config_error",
        details: object | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code
        self.details = details


# ---------------------------------------------------------------------------
# 输入规范化与校验
# ---------------------------------------------------------------------------

def validate_domain_name(name: object) -> str:
    """域名（虚拟路由域标识）校验：1..64 字符，不含空白与 URL 保留字符。"""
    if not isinstance(name, str):
        raise ConfigError("路由域名必须是字符串")
    name = name.strip()
    if not name:
        raise ConfigError("路由域名不能为空")
    if len(name) > 64:
        raise ConfigError(f"路由域名过长（最多 64 个字符）: {name!r}")
    if any(ch.isspace() for ch in name):
        raise ConfigError(f"路由域名不能包含空白字符: {name!r}")
    if any(ch in name for ch in ("/", "?", "#", "\\", "%")):
        raise ConfigError(
            f"路由域名不能包含 / ? # \\ % 等字符: {name!r}",
            code="invalid_domain_name",
        )
    if name in (".", ".."):
        raise ConfigError(f"非法路由域名: {name!r}")
    return name


def normalize_prefix(raw: object) -> tuple[str, int, int]:
    """把 CIDR 前缀规范化为 ``(规范字符串, 网络号整数, 掩码长度)``。

    主机位非零时按 ``strict=False`` 归一到网络地址（路由表的常规做法）；
    非法输入抛 :class:`ConfigError`。
    """
    if not isinstance(raw, str) or not raw.strip():
        raise ConfigError("IPv4 前缀不能为空，例如 10.0.0.0/16")
    text = raw.strip()
    try:
        net = ipaddress.IPv4Network(text, strict=False)
    except (ValueError, TypeError) as exc:
        raise ConfigError(
            f"非法 IPv4 前缀: {raw!r}（应为 CIDR，例如 10.0.0.0/16）",
            code="invalid_prefix",
        ) from exc
    return str(net), int(net.network_address), net.prefixlen


def normalize_ipv4(raw: object, *, what: str = "IPv4 地址") -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ConfigError(f"{what}不能为空")
    try:
        return str(ipaddress.IPv4Address(raw.strip()))
    except (ValueError, TypeError) as exc:
        raise ConfigError(
            f"非法 IPv4 {what}: {raw!r}",
            code="invalid_ipv4",
        ) from exc


def ipv4_to_int(ip: str) -> int:
    return int(ipaddress.IPv4Address(ip))


def mask_bits(prefix_len: int) -> int:
    return (IPV4_MAX << (32 - prefix_len)) & IPV4_MAX


# ---------------------------------------------------------------------------
# 不可变配置对象
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class Route:
    """一条域内本地 IPv4 路由。同一域内以前缀字符串为唯一键（upsert）。"""

    prefix: str
    network: int
    mask: int
    next_hop: str

    @classmethod
    def create(cls, prefix: object, next_hop: object) -> "Route":
        canonical_prefix, network, mask = normalize_prefix(prefix)
        canonical_nh = normalize_ipv4(next_hop, what="下一跳")
        return cls(
            prefix=canonical_prefix,
            network=network,
            mask=mask,
            next_hop=canonical_nh,
        )

    def contains(self, ip_int: int) -> bool:
        return (ip_int & mask_bits(self.mask)) == self.network


@dataclass(frozen=True, slots=True)
class Domain:
    """一个虚拟路由域：本地路由表 + 有序的可导入源域列表。"""

    name: str
    description: str = ""
    routes: tuple[Route, ...] = ()
    sources: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Snapshot:
    """某一时刻的完整配置；对象不可变，可被任意查询线程安全持有。"""

    version: int
    domains: Mapping[str, Domain]

    def get_domain(self, name: str) -> Domain | None:
        return self.domains.get(name)


def make_snapshot(version: int, domains: Mapping[str, Domain]) -> Snapshot:
    return Snapshot(version=version, domains=MappingProxyType(dict(domains)))


# ---------------------------------------------------------------------------
# 配置存储：读写分离 + 写串行化 + 原子替换
# ---------------------------------------------------------------------------

class Store:
    """持有当前快照。

    * ``snapshot()`` 不加锁返回不可变引用，读路径永不被写阻塞；
    * ``update(mutate)`` 在锁内基于当前快照调用 ``mutate`` 构造下一版快照，
      ``mutate`` 抛异常时引用不会被替换（错误更新保留原配置）。
    """

    def __init__(self, snapshot: Snapshot | None = None) -> None:
        self._lock = threading.Lock()
        self._snapshot: Snapshot = snapshot or make_snapshot(0, {})
        # 网段领用占用登记：与路由快照同锁串行化，保证“核对-占用”原子、并发不重叠。
        self._allocations: tuple["Allocation", ...] = ()
        self._alloc_seq = 0

    def snapshot(self) -> Snapshot:
        return self._snapshot

    def update(self, mutate: Callable[[Snapshot], Snapshot]) -> Snapshot:
        with self._lock:
            current = self._snapshot
            next_snapshot = mutate(current)
            self._snapshot = next_snapshot
            return next_snapshot

    def replace_all(self, domains: Mapping[str, Domain]) -> Snapshot:
        """整表替换（用于重置/播种），版本号单调递增。

        管理端整表重置同时清空全部领用占用（等价于恢复演示环境）；
        正常生命周期内已领网段只能凭领用编号归还（见 :meth:`release_allocation`）。
        """
        with self._lock:
            snapshot = make_snapshot(self._snapshot.version + 1, domains)
            self._snapshot = snapshot
            self._allocations = ()
            self._alloc_seq = 0
            return snapshot

    # -- 领域操作：每个方法先做输入校验，再在 update 回调内做存在性校验与提交 --

    def create_domain(self, name: object, description: str = "") -> Snapshot:
        domain_name = validate_domain_name(name)

        def mutate(snap: Snapshot) -> Snapshot:
            if domain_name in snap.domains:
                raise ConfigError(
                    f"路由域已存在: {domain_name}",
                    status_code=409,
                    code="domain_exists",
                )
            domains = dict(snap.domains)
            domains[domain_name] = Domain(
                name=domain_name, description=(description or "").strip()
            )
            return make_snapshot(snap.version + 1, domains)

        return self.update(mutate)

    def upsert_route(
        self, domain_name: object, prefix: object, next_hop: object
    ) -> tuple[Snapshot, Route, bool]:
        name = validate_domain_name(domain_name)
        route = Route.create(prefix, next_hop)  # 先校验，失败则完全不动状态
        replaced_holder: list[bool] = []

        def mutate(snap: Snapshot) -> Snapshot:
            domains = dict(snap.domains)
            domain = domains.get(name)
            replaced = False
            if domain is None:
                domain = Domain(name=name)
            routes = list(domain.routes)
            for index, existing in enumerate(routes):
                if existing.prefix == route.prefix:
                    routes[index] = route
                    replaced = True
                    break
            else:
                routes.append(route)
            routes.sort(key=lambda r: (-r.mask, r.prefix, r.next_hop))
            replaced_holder.append(replaced)
            domains[name] = replace(domain, routes=tuple(routes))
            return make_snapshot(snap.version + 1, domains)

        snapshot = self.update(mutate)
        return snapshot, route, replaced_holder[0]

    def bulk_upsert_routes(
        self,
        domain_name: object,
        routes: Sequence[tuple[object, object]],
        mode: str = "upsert",
    ) -> tuple[Snapshot, Domain]:
        """批量录入。``mode='replace'`` 时整表替换，否则按前缀 upsert。

        所有路由先全部构造/校验通过后才进入提交，任一非法即整体不生效。
        """
        name = validate_domain_name(domain_name)
        if mode not in ("upsert", "replace"):
            raise ConfigError("mode 只能是 upsert 或 replace")
        prepared = [Route.create(prefix, next_hop) for prefix, next_hop in routes]
        if not prepared:
            raise ConfigError("routes 不能为空")

        def mutate(snap: Snapshot) -> Snapshot:
            domains = dict(snap.domains)
            domain = domains.get(name) or Domain(name=name)
            if mode == "replace":
                merged: dict[str, Route] = {r.prefix: r for r in prepared}
            else:
                merged = {r.prefix: r for r in domain.routes}
                for route in prepared:
                    merged[route.prefix] = route
            ordered = tuple(
                sorted(merged.values(), key=lambda r: (-r.mask, r.prefix, r.next_hop))
            )
            domains[name] = replace(domain, routes=ordered)
            return make_snapshot(snap.version + 1, domains)

        snapshot = self.update(mutate)
        return snapshot, snapshot.domains[name]

    def delete_route(self, domain_name: object, prefix: object) -> tuple[Snapshot, Route]:
        name = validate_domain_name(domain_name)
        canonical_prefix, _, _ = normalize_prefix(prefix)
        removed_holder: list[Route] = []

        def mutate(snap: Snapshot) -> Snapshot:
            domain = snap.domains.get(name)
            if domain is None:
                raise ConfigError(
                    f"入口路由域不存在: {name}", status_code=404, code="domain_not_found"
                )
            target = next(
                (r for r in domain.routes if r.prefix == canonical_prefix), None
            )
            if target is None:
                raise ConfigError(
                    f"域 {name} 下不存在前缀 {canonical_prefix}",
                    status_code=404,
                    code="route_not_found",
                )
            remaining = [r for r in domain.routes if r.prefix != canonical_prefix]
            removed_holder.append(target)
            domains = dict(snap.domains)
            domains[name] = replace(domain, routes=tuple(remaining))
            return make_snapshot(snap.version + 1, domains)

        snapshot = self.update(mutate)
        return snapshot, removed_holder[0]

    def set_imports(self, domain_name: object, sources: Sequence[object]) -> Snapshot:
        """整体设置有序导入源列表（顺序即同前缀裁决优先级）。"""
        name = validate_domain_name(domain_name)
        ordered: list[str] = []
        seen: set[str] = set()
        for raw in sources:
            source = validate_domain_name(raw)
            if source == name:
                raise ConfigError(f"路由域 {name} 不能把自身列为导入源")
            if source in seen:
                raise ConfigError(f"导入源顺序中存在重复域: {source}")
            seen.add(source)
            ordered.append(source)

        def mutate(snap: Snapshot) -> Snapshot:
            missing = [s for s in ordered if s not in snap.domains]
            if missing:
                raise ConfigError(
                    "以下导入源域尚未录入（请先创建该域及其本地路由）: "
                    + ", ".join(missing),
                    code="unknown_import_source",
                    details={"missing": missing},
                )
            domains = dict(snap.domains)
            domain = domains.get(name) or Domain(name=name)
            domains[name] = replace(domain, sources=tuple(ordered))
            return make_snapshot(snap.version + 1, domains)

        return self.update(mutate)

    def add_import(self, domain_name: object, source: object) -> Snapshot:
        name = validate_domain_name(domain_name)
        source_name = validate_domain_name(source)
        if source_name == name:
            raise ConfigError(f"路由域 {name} 不能把自身列为导入源")

        def mutate(snap: Snapshot) -> Snapshot:
            if source_name not in snap.domains:
                raise ConfigError(
                    f"导入源域不存在: {source_name}",
                    status_code=404,
                    code="source_domain_not_found",
                )
            domains = dict(snap.domains)
            domain = domains.get(name) or Domain(name=name)
            if source_name in domain.sources:
                raise ConfigError(
                    f"导入关系已存在: {name} -> {source_name}",
                    status_code=409,
                    code="import_relation_exists",
                )
            domains[name] = replace(domain, sources=(*domain.sources, source_name))
            return make_snapshot(snap.version + 1, domains)

        return self.update(mutate)

    def remove_import(self, domain_name: object, source: object) -> Snapshot:
        name = validate_domain_name(domain_name)
        source_name = validate_domain_name(source)

        def mutate(snap: Snapshot) -> Snapshot:
            domain = snap.domains.get(name)
            if domain is None:
                raise ConfigError(
                    f"入口路由域不存在: {name}", status_code=404, code="domain_not_found"
                )
            if source_name not in domain.sources:
                raise ConfigError(
                    f"导入关系不存在: {name} -> {source_name}",
                    status_code=404,
                    code="import_relation_not_found",
                )
            domains = dict(snap.domains)
            domains[name] = replace(
                domain,
                sources=tuple(s for s in domain.sources if s != source_name),
            )
            return make_snapshot(snap.version + 1, domains)

        return self.update(mutate)

    def delete_domain(
        self, name: object
    ) -> tuple[Snapshot, list[tuple[str, str]]]:
        """删除域及其本地路由，并把它从所有域的导入顺序中级联摘除。

        返回被级联移除的引用列表 ``(入口域, 被删源域)``。
        """
        domain_name = validate_domain_name(name)
        removed_refs: list[tuple[str, str]] = []

        def mutate(snap: Snapshot) -> Snapshot:
            if domain_name not in snap.domains:
                raise ConfigError(
                    f"路由域不存在: {domain_name}",
                    status_code=404,
                    code="domain_not_found",
                )
            domains: dict[str, Domain] = {}
            for other_name, other in snap.domains.items():
                if other_name == domain_name:
                    continue
                if domain_name in other.sources:
                    removed_refs.append((other_name, domain_name))
                    other = replace(
                        other,
                        sources=tuple(s for s in other.sources if s != domain_name),
                    )
                domains[other_name] = other
            return make_snapshot(snap.version + 1, domains)

        snapshot = self.update(mutate)
        return snapshot, removed_refs

    # -- 网段领用：整段选路核对、占用登记、凭编号归还 --

    def list_allocations(self) -> tuple["Allocation", ...]:
        """返回当前全部有效领用记录（不可变元组，读路径不加锁）。"""
        return self._allocations

    def get_allocation(self, allocation_id: object) -> "Allocation":
        aid = validate_allocation_id(allocation_id)
        for allocation in self._allocations:
            if allocation.allocation_id == aid:
                return allocation
        raise ConfigError(
            f"领用编号不存在: {aid}",
            status_code=404,
            code="allocation_not_found",
        )

    def allocate_segment(
        self,
        *,
        pool_cidr: object,
        prefix_length: object,
        access_domains: Sequence[object],
        backup_source: object,
    ) -> "Allocation":
        """申请一段地址。

        流程（全部在同一把写锁内完成，故与路由更新、其他领用线性串行）：

        1. 规范化地址池 CIDR 与所需前缀长度；
        2. 校验接入域/备份源域在**当前**快照中存在；
        3. 用现有选路引擎对地址池做**网段级**裁决分区，推出每个接入域的阻挡网段；
        4. 把阻挡网段与既有占用归一到 /plen 候选网格，做叶子下标区间合并，
           取池中按地址升序的第一个合格空闲段（不枚举地址/候选段）；
        5. 成功才追加占用记录并返回（携带核对时的路由 ``config_version``）；
        6. 失败抛出 :class:`ConfigError` 并附原因，占用记录与序号完全不变。
        """
        pool_canonical, pool_network, pool_plen = normalize_prefix(pool_cidr)

        if isinstance(prefix_length, bool) or not isinstance(prefix_length, int):
            raise ConfigError(
                "所需前缀长度必须是 0..32 的整数",
                code="invalid_prefix_length",
                details={"received": prefix_length},
            )
        plen = prefix_length
        if not 0 <= plen <= 32:
            raise ConfigError(
                f"所需前缀长度必须在 0..32 之间，收到 /{plen}",
                code="invalid_prefix_length",
                details={"prefix_length": plen},
            )
        if plen < pool_plen:
            raise ConfigError(
                f"所需前缀 /{plen} 比地址池 {pool_canonical} 的 /{pool_plen} 更粗："
                "领用段必须是地址池内的等长或更细子网",
                code="invalid_prefix_length",
                details={
                    "pool_cidr": pool_canonical,
                    "pool_prefix_length": pool_plen,
                    "prefix_length": plen,
                },
            )

        if not isinstance(access_domains, Sequence) or isinstance(access_domains, (str, bytes)):
            raise ConfigError("接入域列表必须是字符串数组", code="access_domains_invalid")
        if len(access_domains) == 0:
            raise ConfigError("接入域列表不能为空", code="access_domains_empty")
        if len(access_domains) > 64:
            raise ConfigError("接入域最多 64 个", code="access_domains_too_many")

        access: list[str] = []
        for raw in access_domains:
            name = validate_domain_name(raw)
            if name not in access:  # 重复接入域只核对一次，响应回显去重后的列表
                access.append(name)
        source = validate_domain_name(backup_source)

        with self._lock:
            snap = self._snapshot
            missing_access = [d for d in access if d not in snap.domains]
            if missing_access:
                raise ConfigError(
                    "以下接入域尚未录入（请先创建域并配置本地路由/导入关系）: "
                    + ", ".join(missing_access),
                    status_code=404,
                    code="domain_not_found",
                    details={"missing": missing_access, "field": "access_domains"},
                )
            if source not in snap.domains:
                raise ConfigError(
                    f"备份源域不存在: {source}",
                    status_code=404,
                    code="source_domain_not_found",
                    details={"missing": [source], "field": "backup_source"},
                )

            plan = plan_allocation(
                snap=snap,
                pool_canonical=pool_canonical,
                pool_network=pool_network,
                pool_plen=pool_plen,
                plen=plen,
                access_domains=tuple(access),
                backup_source=source,
                allocations=self._allocations,
            )

            if plan.leaf is None:
                raise self._build_allocation_failure(plan, pool_canonical, plen, access, source)

            seq = self._alloc_seq + 1
            allocation_id = f"ALLOC-{seq:04d}"
            checks = tuple(
                describe_segment_routing(snap, domain, source, plan.leaf)
                for domain in access
            )
            allocation = Allocation(
                allocation_id=allocation_id,
                cidr=str(plan.leaf),
                network=int(plan.leaf.network_address),
                prefix_length=plen,
                pool_cidr=pool_canonical,
                pool_network=pool_network,
                pool_prefix_length=pool_plen,
                access_domains=tuple(access),
                backup_source=source,
                config_version=snap.version,
                seq=seq,
                created_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                routing_checks=checks,
            )
            # 唯一提交点：搜索与登记同在锁内，并发领用不可能拿到重叠网段。
            self._allocations = (*self._allocations, allocation)
            self._alloc_seq = seq
            return allocation

    def release_allocation(self, allocation_id: object) -> Allocation:
        """凭领用编号归还：删除占用记录，网段随即重新可领。编号不存在 → 404。"""
        aid = validate_allocation_id(allocation_id)
        with self._lock:
            for index, allocation in enumerate(self._allocations):
                if allocation.allocation_id == aid:
                    removed = allocation
                    self._allocations = (
                        self._allocations[:index] + self._allocations[index + 1 :]
                    )
                    return removed
        raise ConfigError(
            f"领用编号不存在或已归还: {aid}",
            status_code=404,
            code="allocation_not_found",
        )

    @staticmethod
    def _build_allocation_failure(
        plan: "AllocationPlan",
        pool_canonical: str,
        plen: int,
        access: Sequence[str],
        source: str,
    ) -> ConfigError:
        common = {
            "pool_cidr": pool_canonical,
            "prefix_length": plen,
            "access_domains": list(access),
            "backup_source": source,
        }
        if plan.routing_leaf is None:
            blocking = [b.to_dict() for b in plan.routing_blocks]
            return ConfigError(
                f"地址池 {pool_canonical} 中不存在这样的 /{plen} 网段：它在每个接入域内的"
                f"全部地址都必须选中备份源域 {source}；当前路由表存在更细路由遮挡或同前缀裁决不符。",
                status_code=409,
                code="no_routing_qualified_segment",
                details={
                    **common,
                    "reason": "no_routing_qualified_segment",
                    "first_candidate": str(_cidr_network(int(
                        ipaddress.IPv4Network(pool_canonical).network_address
                    ), plen)),
                    "blocking": blocking[:20],
                    "blocking_range_count": len(blocking),
                    "hint": "可增删路由/调整导入顺序消除遮挡，或更换地址池、放大前缀长度后重试；"
                            "本次领用未创建任何占用记录。",
                },
            )
        overlapping = [
            a.to_summary()
            for a in plan.occupancy_allocations
            if _networks_overlap(
                _cidr_network(a.network, a.prefix_length),
                ipaddress.IPv4Network(pool_canonical, strict=False),
            )
        ]
        return ConfigError(
            f"地址池 {pool_canonical} 内路由合格的 /{plen} 网段均已被现有领用占用；"
            "请凭领用编号归还部分网段后重试。",
            status_code=409,
            code="all_qualified_segments_occupied",
            details={
                **common,
                "reason": "all_qualified_segments_occupied",
                "first_routing_qualified_cidr": str(plan.routing_leaf),
                "active_allocations_in_pool": overlapping,
                "hint": "调用 DELETE /api/allocations/{allocation_id}（或 "
                        "POST /api/allocations/{allocation_id}/release）归还后再领用；"
                        "本次失败未改动任何占用记录。",
            },
        )


def validate_allocation_id(raw: object) -> str:
    if not isinstance(raw, str):
        raise ConfigError("领用编号必须是字符串", code="invalid_allocation_id")
    aid = raw.strip()
    if not aid or len(aid) > 64:
        raise ConfigError("领用编号长度必须在 1..64 之间", code="invalid_allocation_id")
    if any(ch.isspace() for ch in aid) or "/" in aid:
        raise ConfigError(f"非法领用编号: {aid!r}", code="invalid_allocation_id")
    return aid


# ---------------------------------------------------------------------------
# 选路引擎
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class Candidate:
    """一条可参与裁决的路由候选（已标注来源域与来源层级）。"""

    prefix: str
    prefix_length: int
    network: int
    next_hop: str
    source_domain: str
    origin: str  # "local" | "imported"
    source_order: int  # 本地为 -1；导入为源域在导入顺序中的下标

    @property
    def mask(self) -> int:
        return mask_bits(self.prefix_length)

    def contains(self, ip_int: int) -> bool:
        return (ip_int & self.mask) == self.network

    def rank_key(self) -> tuple[int, int, int]:
        # 掩码越长越优先（用负掩码做升序）；同前缀时本地(tier=0)先于导入(tier=1)；
        # 同为导入时按导入顺序下标升序。
        tier = 0 if self.origin == "local" else 1
        order = 0 if self.origin == "local" else self.source_order
        return (-self.prefix_length, tier, order)


@dataclass(frozen=True, slots=True)
class LookupOutcome:
    destination: str
    reachable: bool
    prefix: str | None = None
    prefix_length: int | None = None
    source_domain: str | None = None
    origin: str | None = None
    next_hop: str | None = None
    reason: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "destination": self.destination,
            "reachable": self.reachable,
            "prefix": self.prefix,
            "prefix_length": self.prefix_length,
            "source_domain": self.source_domain,
            "origin": self.origin,
            "next_hop": self.next_hop,
            "reason": self.reason,
        }


def collect_candidates(snapshot: Snapshot, domain_name: str) -> list[Candidate]:
    """收集入口域的全部候选路由。

    关键：导入候选只遍历源域的 ``routes``（源域本地路由），不遍历源域的
    ``sources`` ——  imported routes are never re-exported（无传递导入）。
    """
    domain = snapshot.get_domain(domain_name)
    if domain is None:
        raise ConfigError(
            f"入口虚拟路由域不存在: {domain_name}",
            status_code=404,
            code="domain_not_found",
        )

    candidates: list[Candidate] = []
    for route in domain.routes:
        candidates.append(
            Candidate(
                prefix=route.prefix,
                prefix_length=route.mask,
                network=route.network,
                next_hop=route.next_hop,
                source_domain=domain.name,
                origin="local",
                source_order=-1,
            )
        )

    for order, source_name in enumerate(domain.sources):
        source_domain = snapshot.get_domain(source_name)
        if source_domain is None:
            # 正常情况下删除域会级联清理引用；这里防御性跳过悬空引用。
            continue
        for route in source_domain.routes:  # 仅源域本地路由，不递归
            candidates.append(
                Candidate(
                    prefix=route.prefix,
                    prefix_length=route.mask,
                    network=route.network,
                    next_hop=route.next_hop,
                    source_domain=source_domain.name,
                    origin="imported",
                    source_order=order,
                )
            )
    return candidates


def select_best(candidates: Sequence[Candidate], ip_int: int) -> Candidate | None:
    best: Candidate | None = None
    best_key: tuple[int, int, int] | None = None
    for candidate in candidates:
        if not candidate.contains(ip_int):
            continue
        key = candidate.rank_key()
        if best_key is None or key < best_key:
            best, best_key = candidate, key
    return best


def resolve_one(
    snapshot: Snapshot,
    domain_name: str,
    destination: object,
    *,
    candidates: Sequence[Candidate] | None = None,
) -> LookupOutcome:
    ip_text = normalize_ipv4(destination, what="目的地址")
    ip_int = ipv4_to_int(ip_text)
    if candidates is None:
        candidates = collect_candidates(snapshot, domain_name)
    best = select_best(candidates, ip_int)
    if best is None:
        return LookupOutcome(
            destination=ip_text,
            reachable=False,
            reason="no matching prefix in local or imported source routes",
        )
    return LookupOutcome(
        destination=ip_text,
        reachable=True,
        prefix=best.prefix,
        prefix_length=best.prefix_length,
        source_domain=best.source_domain,
        origin=best.origin,
        next_hop=best.next_hop,
    )


def resolve_batch(
    snapshot: Snapshot, domain_name: str, destinations: Sequence[object]
) -> list[LookupOutcome]:
    """整批解析：候选表只构建一次，且全程使用同一个快照。"""
    if not destinations:
        raise ConfigError("destinations 不能为空", code="empty_batch")
    candidates = collect_candidates(snapshot, domain_name)
    # 先统一校验全部目的地址，任一非法则整批 400，不返回半批结果。
    normalized = [normalize_ipv4(dest, what="目的地址") for dest in destinations]
    return [
        resolve_one(snapshot, domain_name, ip, candidates=candidates)
        for ip in normalized
    ]


def effective_prefix_table(snapshot: Snapshot, domain_name: str) -> list[dict[str, object]]:
    """返回该域每个前缀的裁决胜出路由（同前缀按 本地 > 导入顺序）。"""
    candidates = collect_candidates(snapshot, domain_name)
    winners: dict[str, Candidate] = {}
    for candidate in candidates:
        current = winners.get(candidate.prefix)
        if current is None or candidate.rank_key()[1:] < current.rank_key()[1:]:
            # 同一前缀掩码相同，只需比较 tier 与导入顺序。
            winners[candidate.prefix] = candidate
    table = [
        {
            "prefix": c.prefix,
            "prefix_length": c.prefix_length,
            "source_domain": c.source_domain,
            "origin": c.origin,
            "next_hop": c.next_hop,
        }
        for c in winners.values()
    ]
    table.sort(key=lambda row: (-int(row["prefix_length"]), str(row["prefix"])))
    return table


# ---------------------------------------------------------------------------
# 网段领用：网段级整段核对（绝不逐地址扫描）
# ---------------------------------------------------------------------------
#
# 核对思路（与选路引擎使用同一套 Candidate / rank_key 规则）：
# 1. 对每个接入域，把地址池按现有路由裁决**分区**成若干 CIDR 单元格，
#    每个单元格内胜出源域恒定（``winner_partition``）；分区只沿路由前缀
#    边界递归，复杂度只与路由条数相关，/0 池也不会枚举地址。
# 2. 胜出源域不是指定备份源域（或不可达）的单元格是“阻挡区”。把阻挡区
#    归一到目标前缀长度 plen 的候选网格：比 plen 粗的坏单元格整体阻挡其下
#    所有 /plen 候选；比 plen 细的坏单元格归到它所在的那个 /plen 候选。
# 3. 既有领用占用按同样规则归一为阻挡区（更细的占用只封死其所在 /plen 段，
#    更粗的占用封死其覆盖的全部候选）。
# 4. 用 CIDR 差集从地址池中减去全部阻挡区，剩余块中按地址升序取第一个
#    /plen 网段即“第一个合格空闲段”。该结果与逐地址核对完全等价。


@dataclass(frozen=True, slots=True)
class Allocation:
    """一条已发放的网段领用记录（占用登记）；发放后不随路由变动自动释放。"""

    allocation_id: str
    cidr: str
    network: int
    prefix_length: int
    pool_cidr: str
    pool_network: int
    pool_prefix_length: int
    access_domains: tuple[str, ...]
    backup_source: str
    config_version: int  # 发放时所核对的路由快照版本
    seq: int
    created_at: str
    routing_checks: tuple[dict[str, object], ...] = ()

    def to_summary(self) -> dict[str, object]:
        return {
            "allocation_id": self.allocation_id,
            "cidr": self.cidr,
            "prefix_length": self.prefix_length,
            "pool_cidr": self.pool_cidr,
            "pool_prefix_length": self.pool_prefix_length,
            "access_domains": list(self.access_domains),
            "backup_source": self.backup_source,
            "config_version": self.config_version,
            "created_at": self.created_at,
            "status": "active",
        }

    def to_dict(self) -> dict[str, object]:
        data = self.to_summary()
        data["id"] = self.allocation_id
        data["claim_id"] = self.allocation_id
        data["segment_id"] = self.allocation_id
        data["version"] = self.config_version
        data["allocation_cidr"] = self.cidr
        data["segment_cidr"] = self.cidr
        data["allocated_cidr"] = self.cidr
        data["prefix"] = self.cidr
        data["routing_check"] = list(self.routing_checks)
        return data


@dataclass(frozen=True, slots=True)
class BlockedRange:
    """一个阻挡候选网格的 CIDR 范围及其裁决证据。"""

    range_cidr: str
    domain: str
    kind: str  # wrong_source | unreachable | occupied
    winner_source: str | None = None
    winner_prefix: str | None = None
    next_hop: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "range_cidr": self.range_cidr,
            "domain": self.domain,
            "reason": self.kind,
            "winner_source_domain": self.winner_source,
            "winner_prefix": self.winner_prefix,
            "next_hop": self.next_hop,
        }


@dataclass(frozen=True, slots=True)
class AllocationPlan:
    """一次领用规划的结果：``leaf`` 为可发放段（None 表示领不到）。"""

    leaf: ipaddress.IPv4Network | None
    routing_leaf: ipaddress.IPv4Network | None
    routing_blocks: tuple[BlockedRange, ...]
    occupancy_blocks: tuple[BlockedRange, ...]
    occupancy_allocations: tuple[Allocation, ...]


def _cidr_network(network_int: int, prefix_len: int) -> ipaddress.IPv4Network:
    return ipaddress.IPv4Network((network_int, prefix_len), strict=False)


def _networks_overlap(a: ipaddress._BaseNetwork, b: ipaddress._BaseNetwork) -> bool:
    return a.overlaps(b)


def subtract_cidr_blocks(
    parent: ipaddress.IPv4Network,
    removals: Sequence[ipaddress.IPv4Network],
) -> list[ipaddress.IPv4Network]:
    """返回 ``parent - union(removals)`` 的 CIDR 分块（块间互不重叠）。

    入参的 removals 允许比 parent 更粗（此时 parent 被整体扣除）或与 parent
    不相交（原样保留）；CIDR 对齐块之间只有相等/包含/不相交三种关系。
    """
    result: list[ipaddress.IPv4Network] = [parent]
    for rem in removals:
        next_result: list[ipaddress.IPv4Network] = []
        for block in result:
            if rem == block:
                continue
            if rem.subnet_of(block):
                next_result.extend(block.address_exclude(rem))
            elif block.subnet_of(rem):
                continue
            else:
                next_result.append(block)
        result = next_result
    return result


def winner_partition(
    block: ipaddress.IPv4Network,
    candidates: Sequence[Candidate],
    memo: dict[str, list[tuple[ipaddress.IPv4Network, Candidate | None]]] | None = None,
) -> list[tuple[ipaddress.IPv4Network, Candidate | None]]:
    """把 ``block`` 切分为若干“胜出者恒定”的 CIDR 单元格。

    每个单元格返回 ``(单元格网段, 该单元格内任意地址的裁决胜出候选)``；
    无任何匹配路由时胜出者为 ``None``。递归只沿更长的路由前缀下行，
    深度 ≤ 32。
    """
    key = str(block)
    if memo is not None and key in memo:
        return memo[key]

    bl = block.prefixlen
    block_net = int(block.network_address)

    # 整段覆盖候选：前缀不长于 block 且包含 block 网络号 => 覆盖整个 block。
    wholesale = [c for c in candidates if c.prefix_length <= bl and c.contains(block_net)]
    base = select_best(wholesale, block_net)

    # 落在 block 内部的更细路由前缀（按网络号、前缀长排序，保证确定性）。
    finer = [
        c
        for c in candidates
        if c.prefix_length > bl and (c.network & mask_bits(bl)) == block_net
    ]
    distinct_prefixes = sorted(
        {c.prefix for c in finer},
        key=lambda p: (int(ipaddress.IPv4Network(p).network_address), int(p.rsplit("/", 1)[1])),
    )
    finer_blocks = [ipaddress.IPv4Network(p) for p in distinct_prefixes]

    # block 中不被任何更细路由块覆盖的“残余区”，其胜出者恒为 base。
    cells: list[tuple[ipaddress.IPv4Network, Candidate | None]] = [
        (piece, base) for piece in subtract_cidr_blocks(block, finer_blocks)
    ]
    # 每个更细路由块内部继续按同一规则分区（含其中的嵌套遮挡）。
    for finer_block in finer_blocks:
        cells.extend(winner_partition(finer_block, candidates, memo))

    if memo is not None:
        memo[key] = cells
    return cells


def _normalize_to_grid(cell: ipaddress.IPv4Network, plen: int) -> ipaddress.IPv4Network:
    """把一个阻挡单元格归一到 ``plen`` 候选网格上的阻挡范围。"""
    if cell.prefixlen <= plen:
        return cell
    return _cidr_network(int(cell.network_address) & mask_bits(plen), plen)


def routing_blocked_ranges(
    snapshot: Snapshot,
    domain_name: str,
    target_source: str,
    pool: ipaddress.IPv4Network,
    plen: int,
) -> tuple[BlockedRange, ...]:
    """单个接入域内，所有不能让 ``target_source`` 胜出的 /plen 候选范围。"""
    candidates = collect_candidates(snapshot, domain_name)
    cells = winner_partition(pool, candidates, memo={})
    ranges: list[BlockedRange] = []
    seen: set[str] = set()
    for cell, winner in cells:
        if winner is not None and winner.source_domain == target_source:
            continue
        grid_range = _normalize_to_grid(cell, plen)
        range_text = str(grid_range)
        # 同一网格范围可能由多个单元格归一而来，保留首个证据即可。
        if range_text in seen:
            continue
        seen.add(range_text)
        ranges.append(
            BlockedRange(
                range_cidr=range_text,
                domain=domain_name,
                kind="unreachable" if winner is None else "wrong_source",
                winner_source=winner.source_domain if winner is not None else None,
                winner_prefix=winner.prefix if winner is not None else None,
                next_hop=winner.next_hop if winner is not None else None,
            )
        )
    return tuple(ranges)


def occupancy_blocked_ranges(
    allocations: Sequence[Allocation], plen: int
) -> tuple[BlockedRange, ...]:
    """把既有领用占用归一为 /plen 网格上的阻挡范围。"""
    ranges: list[BlockedRange] = []
    for allocation in allocations:
        occupied = _cidr_network(allocation.network, allocation.prefix_length)
        grid_range = _normalize_to_grid(occupied, plen)
        ranges.append(
            BlockedRange(
                range_cidr=str(grid_range),
                domain="<occupancy>",
                kind="occupied",
                winner_prefix=allocation.cidr,
            )
        )
    return tuple(ranges)


def first_available_leaf(
    pool: ipaddress.IPv4Network,
    plen: int,
    blocked_ranges: Sequence[ipaddress.IPv4Network],
) -> ipaddress.IPv4Network | None:
    """返回池中地址升序第一个未被阻挡范围覆盖的 /plen 候选段。

    所有阻挡范围都已归一到 ``prefixlen <= plen`` 的网格范围；把每个范围
    映射成它覆盖的 /plen 叶子下标区间，合并区间后找第一个空隙即可。
    复杂度 O(R log R)，与地址池大小无关（/0 池也不枚举地址或候选段）。
    """
    pool_net = int(pool.network_address)
    pool_plen = pool.prefixlen
    leaf_size = 1 << (32 - plen)
    leaf_count = 1 << (plen - pool_plen)  # 池中 /plen 候选段总数

    intervals: list[tuple[int, int]] = []
    for rng in blocked_ranges:
        r_net = int(rng.network_address)
        r_plen = rng.prefixlen
        if r_plen > plen:  # 防御：更细范围归并到其所在的单个 /plen 叶子
            index = (r_net - pool_net) >> (32 - plen)
            intervals.append((index, index))
            continue
        start_index = (r_net - pool_net) // leaf_size
        covered = 1 << (plen - r_plen)
        lo = max(0, start_index)
        hi = min(leaf_count - 1, start_index + covered - 1)
        if lo <= hi:
            intervals.append((lo, hi))

    intervals.sort()
    cursor = 0  # 下一个尚未确认被阻挡的叶子下标
    for lo, hi in intervals:
        if hi < cursor:
            continue
        if lo > cursor:
            return _cidr_network(pool_net + cursor * leaf_size, plen)
        cursor = max(cursor, hi + 1)
        if cursor >= leaf_count:
            return None
    if cursor < leaf_count:
        return _cidr_network(pool_net + cursor * leaf_size, plen)
    return None


def plan_allocation(
    *,
    snap: Snapshot,
    pool_canonical: str,
    pool_network: int,
    pool_plen: int,
    plen: int,
    access_domains: tuple[str, ...],
    backup_source: str,
    allocations: Sequence[Allocation],
) -> AllocationPlan:
    """执行网段级核对 + 占用叠加，产出领用规划（纯函数，不修改状态）。"""
    pool = _cidr_network(pool_network, pool_plen)

    routing_blocks: list[BlockedRange] = []
    for domain in access_domains:
        routing_blocks.extend(
            routing_blocked_ranges(snap, domain, backup_source, pool, plen)
        )

    occupancy_blocks = occupancy_blocked_ranges(allocations, plen)

    routing_nets = [ipaddress.IPv4Network(b.range_cidr, strict=False) for b in routing_blocks]
    occupancy_nets = [
        ipaddress.IPv4Network(b.range_cidr, strict=False) for b in occupancy_blocks
    ]

    routing_leaf = first_available_leaf(pool, plen, routing_nets)
    leaf = first_available_leaf(pool, plen, [*routing_nets, *occupancy_nets])

    return AllocationPlan(
        leaf=leaf,
        routing_leaf=routing_leaf,
        routing_blocks=tuple(routing_blocks),
        occupancy_blocks=occupancy_blocks,
        occupancy_allocations=tuple(allocations),
    )


def describe_segment_routing(
    snapshot: Snapshot,
    domain_name: str,
    target_source: str,
    segment: ipaddress.IPv4Network,
) -> dict[str, object]:
    """发放后核对证据：列出该段分区内实际参与裁决的胜出路由（应全部来自目标源域）。"""
    candidates = collect_candidates(snapshot, domain_name)
    cells = winner_partition(segment, candidates, memo={})
    winners: dict[tuple[str, str, str], dict[str, object]] = {}
    conforms = True
    for _cell, winner in cells:
        if winner is None or winner.source_domain != target_source:
            conforms = False
            continue
        key = (winner.prefix, winner.source_domain, winner.next_hop)
        winners.setdefault(
            key,
            {
                "prefix": winner.prefix,
                "prefix_length": winner.prefix_length,
                "source_domain": winner.source_domain,
                "origin": winner.origin,
                "next_hop": winner.next_hop,
            },
        )
    return {
        "domain": domain_name,
        "target_source": target_source,
        "conforms": conforms,
        "winning_routes": sorted(
            winners.values(), key=lambda row: (-int(row["prefix_length"]), str(row["prefix"]))
        ),
    }
