"""Pydantic 请求/响应模型（OpenAPI /docs 的数据契约）。"""

from __future__ import annotations

from typing import Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator

from .core import ConfigError, validate_domain_name


def _check_domain_name(value: str) -> str:
    try:
        return validate_domain_name(value)
    except ConfigError as exc:
        raise ValueError(exc.message) from exc


class DomainCreate(BaseModel):
    name: str = Field(
        min_length=1,
        max_length=64,
        description="虚拟路由域标识，如 vrf-office；不含空白与 / ? #",
        examples=["vrf-office"],
    )
    description: str = Field(default="", max_length=500, examples=["办公虚拟路由域"])

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        return _check_domain_name(value)


class RouteIn(BaseModel):
    prefix: str = Field(
        description="IPv4 CIDR 前缀，主机位会被归一到网络地址",
        examples=["10.10.0.0/16"],
    )
    next_hop: str = Field(
        description="下一跳 IPv4 地址",
        examples=["10.10.0.254"],
    )


class BulkRoutesIn(BaseModel):
    routes: list[RouteIn] = Field(min_length=1, max_length=500)
    mode: Literal["upsert", "replace"] = Field(
        default="upsert",
        description="upsert=按前缀合并；replace=用本批列表整体替换该域本地路由表",
    )


class ImportOrderIn(BaseModel):
    sources: list[str] = Field(
        min_length=0,
        max_length=64,
        description=(
            "可导入源域的有序列表；列表顺序即同前缀裁决优先级（越前越高）。"
            "传空列表表示清空全部导入关系。源域必须已存在，且不能包含自身、不能重复。"
        ),
        examples=[["backup-core", "backup-peer"]],
    )

    @field_validator("sources")
    @classmethod
    def _validate_sources(cls, value: list[str]) -> list[str]:
        return [_check_domain_name(item) for item in value]


class ImportSourceIn(BaseModel):
    source: str = Field(min_length=1, max_length=64, examples=["backup-core"])

    @field_validator("source")
    @classmethod
    def _validate_source(cls, value: str) -> str:
        return _check_domain_name(value)


class BatchLookupIn(BaseModel):
    domain: str = Field(
        min_length=1, max_length=64, description="入口（查询所在）虚拟路由域"
    )
    destinations: list[str] = Field(
        min_length=1,
        max_length=1000,
        description="待批查的 IPv4 目的地址列表；整批共用同一配置快照",
        examples=[["10.10.2.7", "192.168.100.7", "8.8.8.8"]],
    )

    @field_validator("domain")
    @classmethod
    def _validate_domain(cls, value: str) -> str:
        return _check_domain_name(value)


# ---- 响应模型 ----


class RouteOut(BaseModel):
    prefix: str
    prefix_length: int
    next_hop: str


class DomainSummaryOut(BaseModel):
    name: str
    description: str
    route_count: int
    import_sources: list[str]


class DomainDetailOut(DomainSummaryOut):
    routes: list[RouteOut]


class LookupItemOut(BaseModel):
    destination: str
    reachable: bool
    prefix: str | None = None
    prefix_length: int | None = None
    source_domain: str | None = None
    origin: Literal["local", "imported"] | None = None
    next_hop: str | None = None
    reason: str | None = None


class BatchLookupOut(BaseModel):
    domain: str
    config_version: int = Field(description="本批结果所取自的配置快照版本")
    count: int
    results: list[LookupItemOut]


class HealthOut(BaseModel):
    status: str
    service: str
    version: str
    config_version: int


# ---- 网段领用 ----


class AllocationRequest(BaseModel):
    """领用申请：地址池 CIDR + 所需前缀长度 + 接入域列表 + 备份源域。

    字段同时接受一组常见别名（``pool``/``prefix_len``/``access_domains``/
    ``source_domain`` 等），方便不同调用方与 /docs 试填。
    """

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    pool_cidr: str = Field(
        ...,
        validation_alias=AliasChoices(
            "pool_cidr", "pool", "address_pool", "pool_cidr_block", "pool_prefix", "cidr_pool"
        ),
        description="IPv4 地址池 CIDR，例如 10.0.0.0/8；主机位会归一到网络地址；允许 0.0.0.0/0",
        examples=["10.200.0.0/16"],
    )
    prefix_length: int = Field(
        ...,
        validation_alias=AliasChoices(
            "prefix_length",
            "prefix_len",
            "prefixlen",
            "required_prefix_length",
            "mask_length",
        ),
        description="所需领用段前缀长度（0..32），必须不短于地址池前缀；例如 24 表示领用 /24",
        examples=[24],
    )
    access_domains: list[str] = Field(
        ...,
        min_length=1,
        max_length=64,
        validation_alias=AliasChoices(
            "access_domains",
            "access_domain_list",
            "ingress_domains",
            "access_vrfs",
            "vrf_list",
            "domains",
        ),
        description="接入（入口）虚拟路由域列表；领用段在每个域内都必须整段选中备份源域",
        examples=[["vrf-office", "vrf-dmz"]],
    )
    backup_source: str = Field(
        ...,
        validation_alias=AliasChoices(
            "backup_source",
            "backup_source_domain",
            "backup_domain",
            "source_domain",
            "source",
        ),
        description="备份源域标识：所有接入域的选路结果都必须指向该域的本地路由",
        examples=["backup-core"],
    )

    @field_validator("access_domains")
    @classmethod
    def _validate_access_domains(cls, value: list[str]) -> list[str]:
        normalized: list[str] = []
        for item in value:
            name = _check_domain_name(item)
            if name not in normalized:
                normalized.append(name)
        return normalized

    @field_validator("backup_source")
    @classmethod
    def _validate_backup_source(cls, value: str) -> str:
        return _check_domain_name(value)


class WinningRouteOut(BaseModel):
    prefix: str
    prefix_length: int
    source_domain: str
    origin: Literal["local", "imported"]
    next_hop: str


class AllocationCheckOut(BaseModel):
    domain: str
    target_source: str
    conforms: bool
    winning_routes: list[WinningRouteOut] = Field(default_factory=list)


class AllocationOut(BaseModel):
    allocation_id: str = Field(description="领用编号，归还时凭此编号")
    id: str
    claim_id: str
    segment_id: str
    cidr: str = Field(description="实际发放的网段 CIDR")
    allocation_cidr: str
    segment_cidr: str
    allocated_cidr: str
    prefix: str
    prefix_length: int
    pool_cidr: str
    pool_prefix_length: int
    access_domains: list[str]
    backup_source: str
    config_version: int = Field(description="发放时核对所依据的路由配置快照版本")
    version: int = Field(description="config_version 的别名")
    status: Literal["active"] = "active"
    created_at: str
    routing_check: list[AllocationCheckOut] = Field(default_factory=list)


class AllocationListOut(BaseModel):
    count: int
    current_config_version: int
    allocations: list[AllocationOut]
    items: list[AllocationOut] = Field(default_factory=list)


class AllocationReleaseOut(BaseModel):
    released: str
    allocation_id: str
    cidr: str
    config_version: int
    remaining: int


class AllocationReleaseIn(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    allocation_id: str = Field(
        ...,
        validation_alias=AliasChoices("allocation_id", "id", "claim_id", "segment_id"),
        description="要归还的领用编号",
        examples=["ALLOC-0001"],
    )

    @field_validator("allocation_id")
    @classmethod
    def _validate_id(cls, value: str) -> str:
        value = value.strip()
        if not value or len(value) > 64 or any(ch.isspace() for ch in value) or "/" in value:
            raise ValueError("非法领用编号")
        return value
