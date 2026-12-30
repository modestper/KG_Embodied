#!/usr/bin/env bash
# Run persistent Ray actor(s) that randomly vary (drone_id, step_index) per context.
set -euo pipefail

usage() {
  cat <<'EOF'
用法：
  ./scripts/run_varying_context_queries.sh [选项]

说明：
  启动一次本地 Ray 常驻 Actor，在数据库有效范围内随机抽样 (drone_id, step_index)
  组合并连续执行上下文查询（避免每个 step 重启 Ray，退出自动清理 /tmp 临时目录）。

常用选项：
  --run-id ID                   运行 ID（默认 hangzhou-0621-headless-002，也可通过 RUN_ID 设置）
  --total-contexts N            总随机上下文次数，默认 100
  --seed N                      随机种子（未指定时自动生成并打印，便于复现）
  --drone-range START-END       候选无人机编号范围，例如 1-100（未指定则自动从库内读取全部 Drone）
  --drone-ids LIST              手工指定候选无人机 ID 列表（逗号分隔，与 --drone-range 互斥）
  --step-range START-END        候选 step 范围，例如 1-10000（未指定则自动从库内读取全部 Step）
  --queries SPEC                查询包、ID、范围或类别，默认 all
  --max-workers N               常驻 Ray Actor 进程数，默认 1
  --max-connection-pool-size N  每个 Actor 的 Neo4j 连接池上限，默认 2
  --cpu-ids LIST                指定逻辑 CPU 编号（数量须等于 --max-workers 且属不同物理核）
  --progress-every N            每完成 N 个 context 打印进度，默认 20（0 关闭）

输出文件开关（默认全部不落盘，仅传入对应参数时写入）：
  --summary-json PATH           写入跨 step 统一汇总统计 JSON
  --query-log-jsonl PATH        写入逐条查询耗时 JSONL
  --context-jsonl PATH          写入 LLM 上下文 JSONL

其他选项：
  --dry-run                     仅预览抽样计划与命令，不连数据库、不启动 Ray、不写文件
  --help, -h                    查看帮助
  -- [额外参数...]              原样透传给 lade_llm_context_queries_ray_varying.py

环境变量：
  RUN_ID                        默认 hangzhou-0621-headless-002
  NEO4J_URI                     默认 bolt://127.0.0.1:56687
  NEO4J_USER                    默认 neo4j
  NEO4J_PASSWORD                未设置时从终端静默读取（--dry-run 不要求）
  NEO4J_DATABASE                可选，透传给 Python 入口
EOF
}

die() { printf '错误：%s\n' "$*" >&2; exit 2; }

repo_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
cd -- "$repo_root"

run_id="${RUN_ID:-hangzhou-0621-headless-002}"
total_contexts=100
queries="all"
max_workers=1
max_connection_pool_size=2
progress_every=20
seed=""
drone_range=""
drone_ids=""
step_range=""
cpu_ids=""
summary_json=""
query_log_jsonl=""
context_jsonl=""
dry_run=0
extra_args=()

while (($#)); do
  case "$1" in
    --help|-h)
      usage
      exit 0
      ;;
    --dry-run)
      dry_run=1
      shift
      ;;
    --)
      shift
      extra_args+=("$@")
      break
      ;;
    --run-id|--total-contexts|--seed|--drone-range|--drone-ids|--step-range|\
    --queries|--max-workers|--max-connection-pool-size|--cpu-ids|--progress-every|\
    --summary-json|--query-log-jsonl|--context-jsonl)
      (($# >= 2)) && [[ -n "$2" ]] || die "$1 缺少参数"
      case "$1" in
        --run-id) run_id="$2" ;;
        --total-contexts) total_contexts="$2" ;;
        --seed) seed="$2" ;;
        --drone-range) drone_range="$2" ;;
        --drone-ids) drone_ids="$2" ;;
        --step-range) step_range="$2" ;;
        --queries) queries="$2" ;;
        --max-workers) max_workers="$2" ;;
        --max-connection-pool-size) max_connection_pool_size="$2" ;;
        --cpu-ids) cpu_ids="$2" ;;
        --progress-every) progress_every="$2" ;;
        --summary-json) summary_json="$2" ;;
        --query-log-jsonl) query_log_jsonl="$2" ;;
        --context-jsonl) context_jsonl="$2" ;;
      esac
      shift 2
      ;;
    *)
      die "未知参数：$1；请使用 --help（额外 Python 参数请放在 -- 后）"
      ;;
  esac
done

[[ "$total_contexts" =~ ^[1-9][0-9]{0,8}$ ]] || die "--total-contexts 必须为正整数"
[[ "$max_workers" =~ ^[1-9][0-9]{0,8}$ ]] || die "--max-workers 必须为正整数"
[[ "$max_connection_pool_size" =~ ^[1-9][0-9]{0,8}$ ]] || die "--max-connection-pool-size 必须为正整数"
[[ "$progress_every" =~ ^(0|[1-9][0-9]{0,8})$ ]] || die "--progress-every 必须为非负整数"
if [[ -n "$seed" ]]; then
  [[ "$seed" =~ ^-?[0-9]+$ ]] || die "--seed 必须为整数"
fi
if [[ -n "$drone_ids" && -n "$drone_range" ]]; then
  die "--drone-ids 与 --drone-range 不能同时指定"
fi
if [[ -n "$drone_range" ]]; then
  [[ "$drone_range" =~ ^[0-9]+-[0-9]+$ ]] || die "--drone-range 格式必须为 START-END，例如 1-100"
fi
if [[ -n "$step_range" ]]; then
  [[ "$step_range" =~ ^[0-9]+-[0-9]+$ ]] || die "--step-range 格式必须为 START-END，例如 1-10000"
fi

export NEO4J_URI="${NEO4J_URI:-bolt://127.0.0.1:56687}"
export NEO4J_USER="${NEO4J_USER:-neo4j}"

cmd=(
  env -u KG_TIME_MINUTE -u KG_STEP_INDEX
  "$repo_root/run_in_lade.sh" python -B
  "$repo_root/scripts/lade_llm_context_queries_ray_varying.py"
  --uri "$NEO4J_URI"
  --user "$NEO4J_USER"
  --run-id "$run_id"
  --queries "$queries"
  --total-contexts "$total_contexts"
  --max-workers "$max_workers"
  --max-connection-pool-size "$max_connection_pool_size"
  --progress-every "$progress_every"
)

[[ -n "$seed" ]] && cmd+=(--seed "$seed")
[[ -n "$drone_range" ]] && cmd+=(--drone-range "$drone_range")
[[ -n "$drone_ids" ]] && cmd+=(--drone-ids "$drone_ids")
[[ -n "$step_range" ]] && cmd+=(--step-range "$step_range")
[[ -n "$cpu_ids" ]] && cmd+=(--cpu-ids "$cpu_ids")
[[ -n "$summary_json" ]] && cmd+=(--summary-json "$summary_json")
[[ -n "$query_log_jsonl" ]] && cmd+=(--query-log-jsonl "$query_log_jsonl")
[[ -n "$context_jsonl" ]] && cmd+=(--context-jsonl "$context_jsonl")
((dry_run)) && cmd+=(--dry-run)
if ((${#extra_args[@]})); then
  cmd+=("${extra_args[@]}")
fi

if ((dry_run)); then
  exec "${cmd[@]}"
fi

if [[ -z "${NEO4J_PASSWORD:-}" ]]; then
  if ! { read -r -s -p 'Neo4j 密码（不回显）：' NEO4J_PASSWORD < /dev/tty; }; then
    die "无法从终端读取密码，请设置 NEO4J_PASSWORD 环境变量"
  fi
  printf '\n' > /dev/tty
  [[ -n "$NEO4J_PASSWORD" ]] || die "密码不能为空"
fi
export NEO4J_PASSWORD

exec "${cmd[@]}"
