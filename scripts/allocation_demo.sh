#!/usr/bin/env bash
# 网段领用（新备份源域上线）端到端演示：
#   基础领用 -> 更细路由遮挡跳过 -> 多接入域裁决不一致而拒领（附原因）
#   -> /0 地址池网段级发放 -> 发放与改路交错（记录不随改路释放、凭编号归还复用）
# 用法: BASE_URL=http://127.0.0.1:8000 bash scripts/allocation_demo.sh
set -u

BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
PY="${PYTHON:-python3}"

section() {
  printf '\n======================================================================\n'
  printf '== %s\n' "$1"
  printf '======================================================================\n'
}

pretty() {
  if command -v jq >/dev/null 2>&1; then jq .;
  elif command -v "$PY" >/dev/null 2>&1; then "$PY" -m json.tool;
  else cat; fi
}

request() {
  local method="$1" path="$2" body="${3:-}"
  local tmp; tmp="$(mktemp)"
  local code
  if [ -n "$body" ]; then
    code="$(curl -sS -o "$tmp" -w '%{http_code}' \
      -X "$method" -H 'Content-Type: application/json' --data "$body" \
      "$BASE_URL$path")"
  else
    code="$(curl -sS -o "$tmp" -w '%{http_code}' -X "$method" "$BASE_URL$path")"
  fi
  printf '[HTTP %s] %s %s\n' "$code" "$method" "$path"
  pretty < "$tmp"
  rm -f "$tmp"
}

# 只打印 openapi 中与领用相关的路径，避免整份 spec 刷屏
show_allocation_paths() {
  curl -sS "$BASE_URL/openapi.json" \
    | "$PY" -c 'import sys,json; spec=json.load(sys.stdin); [print(p, sorted(m.upper() for m in ops)) for p,ops in sorted(spec["paths"].items()) if "allocation" in p or "segment" in p]'
}

echo "网段领用 · 多接入域共享同一备份源域 —— 端到端演示"
echo "目标服务: $BASE_URL"
date -u '+UTC %Y-%m-%d %H:%M:%S'

section "0. 等待 /api/health 就绪"
for i in $(seq 1 30); do
  if curl -fsS "$BASE_URL/api/health" >/dev/null 2>&1; then
    request GET /api/health
    break
  fi
  sleep 1
done

section "1. 重置为内置演示配置（同时清空历史领用占用，保证起点一致）"
request POST /api/admin/reset

section "2. /docs 对应的领用接口已出现在 OpenAPI"
show_allocation_paths

section "3. 搭建场景：新备份源域 bak-new（10.200.0.0/16 聚合）+ 遮挡源 bak-old（10.200.1.0/25 更细路由）+ 两个接入域 acc-a/acc-b"
request POST /api/domains '{"name":"bak-new","description":"新备份源域"}'
request POST /api/domains '{"name":"bak-old","description":"旧备份源域，持有更细遮挡路由"}'
request POST /api/domains '{"name":"acc-a","description":"接入域 A"}'
request POST /api/domains '{"name":"acc-b","description":"接入域 B"}'
request PUT /api/domains/bak-new/routes '{"prefix":"10.200.0.0/16","next_hop":"10.200.0.254"}'
request PUT /api/domains/bak-old/routes '{"prefix":"10.200.1.0/25","next_hop":"10.200.1.2"}'
request PUT /api/domains/acc-a/imports '{"sources":["bak-new","bak-old"]}'
request PUT /api/domains/acc-b/imports '{"sources":["bak-new","bak-old"]}'

section "4. 第一次领用：池 10.200.0.0/16、所需 /24、两个接入域、目标 bak-new（应发升序第一个干净段 10.200.0.0/24）"
request POST /api/allocations '{
  "pool_cidr": "10.200.0.0/16",
  "prefix_length": 24,
  "access_domains": ["acc-a", "acc-b"],
  "backup_source": "bak-new"
}'

section "5. 核对遮挡真实存在：10.200.1.5 落在 bak-old 的 /25；10.200.1.200 走 bak-new 的 /16"
request POST /api/lookup/batch '{"domain":"acc-a","destinations":["10.200.1.5","10.200.1.200"]}'
request POST /api/lookup/batch '{"domain":"acc-b","destinations":["10.200.1.5","10.200.1.200"]}'

section "6. 第二次领用同参数：10.200.0.0/24 已占用、10.200.1.0/24 被 /25 整段遮挡 -> 发放 10.200.2.0/24"
request POST /api/allocations '{
  "pool_cidr": "10.200.0.0/16",
  "prefix_length": 24,
  "access_domains": ["acc-a", "acc-b"],
  "backup_source": "bak-new"
}'

section "7. 多接入域裁决不一致则拒领并说明原因（种子拓扑：池 10.10.0.0/16，office 与 dmz 导入顺序相反）"
request POST /api/allocations '{
  "pool_cidr": "10.10.0.0/16",
  "prefix_length": 24,
  "access_domains": ["vrf-office", "vrf-dmz"],
  "backup_source": "backup-core"
}'
printf '\n-- 拒领后占用记录保持原样（仍只有第 4、6 步两条）--\n'
request GET /api/allocations

section "8. /0 地址池也按网段判断：bak-any 持有 0.0.0.0/0 默认路由，acc-zero 导入它 -> 直接发 0.0.0.0/24"
request POST /api/domains '{"name":"bak-any"}'
request PUT /api/domains/bak-any/routes '{"prefix":"0.0.0.0/0","next_hop":"10.0.0.1"}'
request POST /api/domains '{"name":"acc-zero"}'
request PUT /api/domains/acc-zero/imports '{"sources":["bak-any"]}'
request POST /api/allocations '{
  "pool_cidr": "0.0.0.0/0",
  "prefix_length": 24,
  "access_domains": ["acc-zero"],
  "backup_source": "bak-any"
}'

section "9. 发放与改路交错：给 bak-old 增加一条覆盖 ALLOC-0001（10.200.0.0/24）的更细 /24 遮挡"
request PUT /api/domains/bak-old/routes '{"prefix":"10.200.0.0/24","next_hop":"10.200.9.9"}'
printf '\n-- 改路后 10.200.0.7 在两个接入域都改走 bak-old（ALLOC-0001 对应的段已不再指向 bak-new）--\n'
request POST /api/lookup/batch '{"domain":"acc-a","destinations":["10.200.0.7"]}'
request POST /api/lookup/batch '{"domain":"acc-b","destinations":["10.200.0.7"]}'
printf '\n-- 但 ALLOC-0001 仍占用、CIDR 与发放时 config_version 不变（路由变动不释放已领段）--\n'
request GET /api/allocations/ALLOC-0001

section "10. 改路后再次领用同参数：0 段被新遮挡+占用、1 段被 /25 遮挡、2 段被 ALLOC-0002 占用 -> 发 10.200.3.0/24（新版本）"
request POST /api/allocations '{
  "pool_cidr": "10.200.0.0/16",
  "prefix_length": 24,
  "access_domains": ["acc-a", "acc-b"],
  "backup_source": "bak-new"
}'

section "11. 凭编号归还 ALLOC-0001（DELETE）：释放 10.200.0.0/24；该段仍被路由遮挡，不会被重新发放"
request DELETE /api/allocations/ALLOC-0001
request POST /api/allocations '{
  "pool_cidr": "10.200.0.0/16",
  "prefix_length": 24,
  "access_domains": ["acc-a", "acc-b"],
  "backup_source": "bak-new"
}'

section "12. 归还 ALLOC-0002（10.200.2.0/24）后再次领用：该段路由仍合格且已释放 -> CIDR 复用、编号递增"
request POST /api/allocations/ALLOC-0002/release
request POST /api/allocations '{
  "pool_cidr": "10.200.0.0/16",
  "prefix_length": 24,
  "access_domains": ["acc-a", "acc-b"],
  "backup_source": "bak-new"
}'

section "13. 当前全部领用记录与健康版本"
request GET /api/allocations
request GET /api/health

printf '\n演示完成。可在浏览器打开 %s/docs，在 “网段领用” 分组中 Try it out。\n' "$BASE_URL"
