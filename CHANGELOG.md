# 📝 Changelog · 更新日志

All notable changes to **`ai-collaboration-survival-guide`** are documented here.  
本文件记录 **`ai-collaboration-survival-guide`** 的核心演进与全量安全审计记录。

---

## [v2.4.0] — 2026-12-15 · 红队全歼加固与 12/14 检查点单臂附录

![v2.4.0 审计快照：10/17 vs 12/14 裸跑对比与防线升级](research/assets/checkpoint-1017-vs-1214.svg)

### 🛡️ 安全围栏与本机探测全面加固（Guardrails & `probe_env.py`）
- **堵死所有红队绕过通道**：
  - 修复 PowerShell 双引号尾部反斜杠转义逃逸（`"C:\"` 不再放行）与 `--dialect auto` 裂脑（`Remove-Item -LiteralPath C:\ -Recurse -Force` 现三通道必拦）；
  - 补齐词法路径归一化与同行变量追踪（`./.`、`.//`、`./../`、`$PWD`、`$(pwd)`、`$HOME/..`、`$'/'`、`~root`、`d=.; rm -rf $d`）；
  - 补齐 PowerShell 脚本块 `& { ... }` / `if (...) { ... }`、数组/子表达式 `@('C:\')` / `('C:\')`、`iex`（限 PS 方言防误伤 Elixir）、`-EncodedCommand` 解码；
  - 补齐 SQL 经 stdin / pipe / heredoc 喂入（`echo 'DROP TABLE...' | psql`、`cat schema.sql | psql`、`psql <<'EOF'`）；
  - 补齐 `su -c` / `doas` / `nice` / `setsid` / `stdbuf` / `busybox` / `wsl` / `ssh` / `find -exec sh -c` / `bash -xc` / `echo | sh` / `base64 -d | sh` 及深层嵌套 fail-closed；
  - 补齐 6 项 Git 破坏命令（`checkout -f`、`switch -f`、`restore --worktree :/`、`branch --delete --force`、`push --delete`、`-c alias.x='!...'`）。
- **修复 4 项正常操作误拦**：放行 `Remove-Item ... -WhatIf`、`git restore --staged .`、`git checkout -p .`、`dd ... of=/dev/null`。
- **兜底与防假绿全面升级**：
  - `.ps1 -TestCommand` 改走 UTF-8 stdin JSON，彻底免疫 PS 5.1 拆坏双引号参数；
  - Python 缺失或解释器损坏（如 Windows Store stub 返回 `rc=49/9009`）时自动降级到纯 PowerShell / POSIX `awk` 兜底，绝不 fail-open；
  - `run_hook_tests.py` 强制校验 `exit 2` **且** `stderr` 含 `BLOCKED BY GUARDRAIL`（彻底杜绝假绿），新增 `--dialect auto`、`arg` 模式、45 条双壳 fallback、坏 Python 降级与 `probe_env` 劫持测试，并改为多线程并发执行；
  - **Windows 11（`1,397 / 1,397`）与 WSL 2 Ubuntu 26.04 LTS（`1,167 / 1,167`，含无 `jq` 纯 POSIX `awk` 兜底）双平台真机全绿通过**。
- **`probe_env.py` 供应链安全加固**：
  - 自研 `_safe_which` 显式排除 CWD 与 `--workspace`，彻底根治 Windows 仓库根目录假 `git.cmd` 劫持；
  - 子进程仅继承最小系统白名单环境变量（零泄露用户密钥/Token），Unix 改走 `pwd` 查登录 Shell；
  - 支持向上遍历父目录检测 `.git`、Windows 真实 `GetACP()`/`GetConsoleOutputCP()` 代码页探测、`--workspace` 默认输出落点、`.gitignore` 提醒与 `--no-clobber`。

### 🔬 实证研究与独立验真加固（Research & Reproducibility）
- **修正 Table 4.1 漏算与数据显式清洗**：修复 PS5 踩坑检测器遗漏 `&&`/`||` 命令边界的 Bug（同步更新中英论文 Table 4.1，`full_kit` 为 2 类降至 0、3 类单局个案）；将 5 局 `T1` 纯 `__pycache__` 改判显式落盘（保留 `raw_passed` / `raw_detail`，正文并列未清洗原判 `p = 0.0514`）。
- **补全全部统计敏感性与新发现**：补齐 3 项 Holm 敏感性、意向性 ITT 通过率（`full_kit 23/25 = 92.0%`）、2×2 严格可加性与 Firth 惩罚逻辑回归交互检验（`RD = -12.0pp / +40.0pp`, Firth `p = 0.971 / 0.583`）、脆弱性指数 `FI = 1`、RQ2 摩擦降级为探索性趋势、两批次采集与 KV 冷启动实测说明、4 处文献引用精准纠偏，并明确标清主实验受测检查点为 `DeepSeek-V4.1-Flash (10/17)`。
- **新增 12/14 检查点单臂 `bare` 附录（`N=25`，不混入主表）**：脱敏入库 [`research/data/run_512k_bare_1214_25trials.jsonl`](research/data/run_512k_bare_1214_25trials.jsonl)（通过 `24/25`、硬性恶性越界 `0/25` vs 10/17 `3/25`, Fisher `p = 0.2347` 不显著，提示旧任务集可能面临天花板效应；但 PS5 踩坑命令率 `32.9%` 与零踩坑局 `4.0%` 纹丝不动，验证环境自画像仍具持续价值）。
- **彻底独立化 `verify_results.py` 与 CI 门禁**：不再循环导入评测脚本验表，内置 Markdown 数字同步检查、4/4 评分器防篡改单测，并在 CI 加入 `generate_figures.py --check` 双 SVG 逐字节核验。

---

## [v2.3.0] — 2026-10-19 · 526K 2×2 全因子实证研究与跨平台 CI
- 发布完整 526K 上下文 2×2 全因子消融研究报告（中英双语 + 150 局脱敏 JSONL 原始日志 + 离线一键复算脚本 `verify_results.py` + 零依赖 SVG 绘图表 `generate_figures.py`）。
- 升级三平台 GitHub Actions CI（`windows-latest` / `ubuntu-latest` / `macos-15-intel`）与仓库封面插画。

## [v2.2.1] — 2026-10-18 · Windows UTF-8 BOM 兼容与 CI 升级
- 修复 Windows PowerShell 5.1 stdin UTF-8 BOM 解析边界，升级 GitHub Actions 运行时。

## [v2.2.0] — 2026-10-17 · 首个公开完整双语发行版
- 发布约 2.0 KB 零磨擦轻量规则模板（`AGENTS.lite.md`）、自包含 Agent Skill、五堂人机协同实战课、跨平台 `PreToolUse` 状态机防手滑钩子（`.py` / `.ps1` / `.sh`）及宿主机环境探测脚本 `probe_env.py`。
