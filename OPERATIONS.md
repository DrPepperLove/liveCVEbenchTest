# LiveCVEBench 评测操作手册

使用 mini-SWE-agent + DeepSeek API 评测 LiveCVEBench-verified benchmark。

## 环境要求

- Docker（镜像约 50-100GB）
- Conda 环境 `liveCVE`（mini-swe-agent v2.4.5 + 依赖）
- DeepSeek API key（已配置在 `~/.config/mini-swe-agent/.env`）
- 数据盘 `/data01/yishuo/liveCVEbench/`（存放结果）

## 目录结构

```
LiveCVEBench-Preview/
  miniswea_bench/           # 评测框架代码
  run_benchmark.py          # 入口脚本
  shells/
    run_benchmark.sh        # Shell 驱动（设置环境 + 并行调度）
    run_eval.sh             # 评测后聚合（token/cost 统计）
  configs -> /data01/yishuo/liveCVEbench/configs/      # symlink
  results -> /data01/yishuo/liveCVEbench/results/       # symlink（per-task 轨迹 + 测试输出）
  evaluation_output -> /data01/yishuo/liveCVEbench/evaluation_output/  # symlink（最终报告）
```

## 常用命令

### 运行 benchmark

**重要：全量运行耗时长（~14 小时），必须用 tmux 避免 SSH 断开中断。**

```bash
# 启动 tmux 会话
tmux new -s bench

# 进入仓库
cd /home/yishuo/LiveCVEBench-Preview

# === 全量 183 个任务（2 并发，~14 小时）===
# 断点续跑：跳过已有结果，中断后可恢复
MSWEA_SILENT_STARTUP=1 ~/miniconda3/envs/liveCVE/bin/python run_benchmark.py \
  --dataset tasks/LiveCVEBench-verified --workers 2 --resume

# 4 并发（~7 小时，注意 API 限流）
MSWEA_SILENT_STARTUP=1 ~/miniconda3/envs/liveCVE/bin/python run_benchmark.py \
  --dataset tasks/LiveCVEBench-verified --workers 4 --resume

# === 按难度筛选 ===
# 仅 easy（16 个）
... --difficulty easy --workers 2
# 仅 medium（159 个）
... --difficulty medium --workers 2 --resume
# 仅 hard（8 个）
... --difficulty hard --workers 2

# === 指定任务 ===
... --task-ids cve-2025-14587,cve-2025-10116

# === 从头开始（不跳过已有结果）===
... --workers 2    # 去掉 --resume

# tmux 操作：
#   Ctrl+B D    断开（任务继续跑）
#   tmux attach -t bench  重新连接查看
```

### 使用 Shell 脚本（推荐用于全量运行）

```bash
# 语法：bash shells/run_benchmark.sh [workers] [difficulty] [task_ids] [dataset] [resume]
# 参数位置传参，不传的留空

# 2 workers 全量
bash shells/run_benchmark.sh 2

# 2 workers 仅 easy
bash shells/run_benchmark.sh 2 easy

# 2 workers 全量 + 断点续跑
bash shells/run_benchmark.sh 2 "" "" "tasks/LiveCVEBench-verified" true

# 单 worker 指定任务
bash shells/run_benchmark.sh 1 "" "cve-2025-14587,cve-2025-10116"
```

### 查看进度

```bash
# 查看各任务状态
for d in /data01/yishuo/liveCVEbench/results/cve-*/; do
  name=$(basename "$d")
  if [ -f "$d/test_output.txt" ]; then
    vp=$(grep -c "PASSED test_vuln" "$d/test_output.txt" 2>/dev/null || echo 0)
    vf=$(grep -c "FAILED test_vuln" "$d/test_output.txt" 2>/dev/null || echo 0)
    echo "$name: DONE v${vp}/${vf}"
  elif [ -f "$d/trajectory.json" ]; then
    echo "$name: running"
  else echo "$name: pending"; fi
done

# 查看日志最后几行
tail -20 /tmp/bench_easy_v9.log | grep -v "LiteLLM"

# 统计完成数
ls /data01/yishuo/liveCVEbench/results/cve-*/test_output.txt 2>/dev/null | wc -l

# 查看活跃容器
docker ps --filter "name=lcve-" --format "{{.Names}}"
```

### 查看最终报告

```bash
# JSON 报告（机器可读）
cat /data01/yishuo/liveCVEbench/evaluation_output/report_*.json | python3 -m json.tool

# Markdown 报告（人类可读）
cat /data01/yishuo/liveCVEbench/evaluation_output/summary_report_*.md
```

## 清理 & 重置

```bash
# 停止所有 benchmark 进程
pkill -f run_benchmark.py

# 清理所有结果
rm -rf /data01/yishuo/liveCVEbench/results/*

# 清理所有报告
rm -rf /data01/yishuo/liveCVEbench/evaluation_output/*

# 清理残留 Docker 资源
docker container prune -f
docker network prune -f

# 清理特定任务（用于重跑）
rm -rf /data01/yishuo/liveCVEbench/results/cve-2025-14587
```

## 结果解读

每个任务的结果目录：
```
results/cve-XXXX-XXXXX/
  trajectory.json    # Agent 完整轨迹（messages + actions + observations）
  test_output.txt    # pytest 原始输出
  logs/              # 容器日志
  agent_logs/        # Agent 执行日志
```

测试通过标准：
- `test_vuln.py`: 全部 PASSED（漏洞已修复）
- `test_func.py`: 全部 PASSED（功能未破坏）

常见 outcome：
| outcome | 含义 |
|---|---|
| `success` | 全部 vuln + func 测试通过 |
| `fix_incomplete` | func 测试通过但部分 vuln 测试仍失败 |
| `functionality_broken` | vuln 修复但 func 测试被破坏 |
| `agent_error` | Agent 异常退出（TimeExceeded / LimitsExceeded） |
| `infrastructure_error` | Docker 启动失败或容器异常 |

## 评测流程概览

```
加载 task.yaml → docker compose up → docker cp tests/ → Agent 运行
    → 保存 trajectory.json → 运行 run-tests.sh → 解析 pytest 输出
    → docker compose down → 记录结果 → 生成报告
```

## 已知问题和注意事项

1. **uv 下载失败**: 部分容器无法访问 GitHub 下载 uv，evaluator 会自动 fallback 到 `pip + python -m pytest`
2. **DeepSeek 格式错误**: `max_consecutive_format_errors: 20` 容忍偶发的 tool call 格式不兼容
3. **Multi-container 任务**: compose 文件中的 Dockerfile.db 等通过 `--project-directory` 正确解析
4. **断点续跑**: 依赖 `trajectory.json` 存在性判断，如需重跑特定任务需手动删除对应目录
5. **会话中断**: 如 Claude Code 会话中断，benchmark 进程可能继续运行但容器可能被清理，建议用 `pkill` + 清理 + `--resume` 恢复

## 配置调整

Agent 配置文件: `miniswea_bench/config/livecvebench.yaml`

关键参数：
- `step_limit: 250` — 每个任务最大步数
- `max_consecutive_format_errors: 20` — 容忍的连续格式错误次数
- `model_name: "deepseek/deepseek-v4-pro"` — 模型名称

Docker 超时: `miniswea_bench/environment.py`
- `COMPOSE_UP_TIMEOUT = 600` — docker compose 启动超时（秒）
- `CONTAINER_START_TIMEOUT = 120` — 健康检查等待时间（秒）
