#!/usr/bin/env bash
# 本脚本可在同一服务器上任意移动、复制或改名；固定使用下方项目目录和共享 lade 环境。
# 默认执行 all 查询包，共 20 轮、1 个 Ray worker，每个 worker 的连接池上限为 2。
# 追加参数可以覆盖默认值，例如：--queries i0-i5 --repeat 5 --seed 42。
# 输出文件路径相对于调用者的当前目录，不要求写入项目目录。
set -euo pipefail

# 数据库连接配置；更换实例时可修改这里，或通过命令行参数覆盖。
NEO4J_PORT=56687
export NEO4J_PASSWORD='neo4j123456'

PROJECT_DIR=/data/zc/datasets/LaDe/viewer
CONDA_ROOT=/data/zc/apps/miniconda3
LADE_ENV="$CONDA_ROOT/envs/lade"
QUERY_SCRIPT="$PROJECT_DIR/scripts/random/single_queries_ray.py"

if [[ ! -r "$CONDA_ROOT/etc/profile.d/conda.sh" || ! -x "$LADE_ENV/bin/python" ]]; then
    printf '错误：无法访问共享 lade 环境：%s\n' "$LADE_ENV" >&2
    exit 1
fi
if [[ ! -r "$QUERY_SCRIPT" ]]; then
    printf '错误：无法读取查询脚本：%s\n' "$QUERY_SCRIPT" >&2
    exit 1
fi

source "$CONDA_ROOT/etc/profile.d/conda.sh"
conda activate "$LADE_ENV"
export PYTHONDONTWRITEBYTECODE=1

exec "$LADE_ENV/bin/python" "$QUERY_SCRIPT" \
    --uri "bolt://127.0.0.1:$NEO4J_PORT" \
    --user neo4j \
    --database neo4j \
    --run-id hangzhou-0621-headless-002 \
    --queries all \
    --max-workers 1 \
    --repeat 20 \
    --max-connection-pool-size 2 \
    "$@"
