# 261202 新增 Issue 分诊与影响面分析（ci-templates）

- 主脑：agy-lead（personal 仓合集 B 分诊，2026-12-02）
- 风险等级：`internal`（`AGENTS.md` 第 18 行声明：多仓共享部署基础设施）
- 部署方式：无 `deploy.yml`（非服务端应用，但改动影响全 org 所有调用 `@v2`/`@main` 的业务仓）
- 核实基线：`origin/main` = `6e0b1d78a50ec930adda2171799666162109a98d`

## 一、范围与核实（`created:>=2026-11-28` 全部 open issue）

| issue | 类型 | 一句话 | 核实结论 | 处置 |
|---|---|---|---|---|
| #114 | type:bug | 旧固定版本 `push_to_acr.sh` 未关 provenance 推 ACR 报 `oci.empty` | 本仓自 `14c65f15` 已关 provenance/sbom；全 org 仅 `Rss2Wechat` 用 `CI_TEMPLATES_COMMIT` 且已推进到 `14c65f1554f6` 并关闭 `Rss2Wechat#71` | **已带证据关闭** |
| #115 | type:feature | [接入] fordeal 上 10 个业务仓统一迁移到 D3 | 7/10 已上线，余 3 仓（`ShoplazaAutoTranslate#40`、`web2eagle#126`、`FdImParser#98`）各自有仓内前置条件与用户确认需求 | **保持 open 跟踪**（不在本仓改码） |
| #116 | type:feature | release lane 支持按镜像传构建参数（`web2eagle` 前端前置） | 需求明确；但 `NEXT_PUBLIC_*` 为前端公开编译常量，敏感构建密钥尚无真实消费者 | **一期排卡 CT-116（仅非敏感 `build_args`）；敏感密钥通道留「待用户决定」** |
| #117 | type:feature | D3 首次部署自动以运行中容器为回滚基线 | 已核实 `pull_and_deploy.sh:577-585` 回滚在 `prev_good_digest` 非空时优先按 `$ACR_IMAGE@$prev_good_digest` 拉取；仅做单镜像 lane | **排卡 CT-117（严格 5 步证据链 + 端到端回滚测试）** |

## 二、全 org 影响面分析（合并前必读）

本仓为全 org 20+ 业务仓共享的 D3 部署流水线基础设施，每次合并对下游的影响面如下：

1. **CT-116（`build-deploy-release.yml` + `normalize_release.py` + `push_to_acr.sh`）**：
   - **受影响调用方**：所有调用 `build-deploy-release.yml@v2` 的多镜像仓（如 `web_transcibe_translate`、`MediaResolverAPI`、`WechatChatRoomSummary` 等）。
   - **零破坏保障**：`build_args` 字段严格 opt-in；未声明时 `normalize_release.py` 不产出 `.args` 文件，`BUILD_ARGS_FILE` 为空，`push_to_acr.sh` 的 `docker build` / `buildx build` 命令参数与改动前逐字节一致。
   - **安全红线**：禁止传入敏感键名（`SECRET`/`TOKEN`/`PASSWORD`/`API_KEY` 等，仅豁免 `NEXT_PUBLIC_*`）；采用文件 + bash 数组传参，严禁 `${{ }}` 拼接 shell 或打印 secret。
2. **CT-117（`scripts/seed_baseline.sh` + `scripts/pull_and_deploy.sh` + `build-deploy.yml`）**：
   - **受影响调用方**：所有调用 `build-deploy.yml@v2` 的单镜像仓。
   - **零破坏保障**：播种逻辑仅在 `.deploy-state/last_good_tag` **与** `last_good_digest` **均不存在**时触发，对全部已上线仓零影响；新增 `scripts/seed_baseline.sh` 保持 `pull_and_deploy.sh` ≤800 行，并沿用 `REMOTE_DIR` 唯一目录模式同步下发，避免并发覆盖。
   - **合并节奏（采纳双顾问意见）**：两卡可并行开发，**串行合并**——先合一张，另一张基于更新后的 `main` 复跑全部契约测试后再合。

## 三、双顾问意见与裁决

- 顾问：Codex astra（`20261202-154355-codex-astra-09e2bb`）与 CC fable5（`20261202-154322-claude-fable-09e2bb`）。
- **采纳两家一致意见（CT-116 缩范围）**：一期只做非敏感 `build_args`（`NEXT_PUBLIC_*` 本质进浏览器 JS 包，不是 secret）；若日后有真实私有构建密钥消费者，再单独立项走 BuildKit `--secret` + `RUN --mount=type=secret`（绝不用 `--build-arg` 或未逐项 mask 的 JSON secret）。一期合并后 `#116` 保持 open，待用户确认是否仍需敏感通道或直接关闭。
- **采纳两家一致意见（CT-117 严格证据链 + 仅单镜像 lane）**：驳回「风险极低」预判；要求必须同时满足「双文件均不存在 + 唯一运行容器 + 不可变镜像 ID 精确匹配 `ACR_IMAGE` 唯一 `RepoDigest` + 实际 `docker pull ACR_IMAGE@digest` 且镜像 ID 一致 + 原子落盘且用运行镜像旧 revision 而非新 `GIT_SHA`」，并以「首次部署新版本探针失败触发真实 `rollback_to_prev_good` 恢复原镜像 ID」作为端到端验收。
- **采纳两家意见（串行合并）**：两张卡独立 worktree 并行开发，合并时串行并在第二张合并前基于新 `main` 复验。

## 四、分批计划

| 卡 | 覆盖 | 文件边界 | 依赖 | 验收判据 | 状态 |
|---|---|---|---|---|---|
| CT-116 | #116（一期非敏感） | `scripts/normalize_release.py`、`scripts/push_to_acr.sh`、`scripts/push_alias_to_acr.sh`、`.github/workflows/build-deploy-release.yml`、`tests/test_release_input.py`、`tests/test_push_to_acr.py`、`tests/test_release_build_args_reuse.py`、`tests/test_release_workflow_contract.py` | 已合入 `CT-117` 后的最新 `main`（`63031610`） | 校验正反例 + 桩 docker 捕获真实 `--build-arg` argv + 同 SHA 不可变标签与旧脚本预检 + 全量 pytest 与 gate 全绿 | **PR #126（`372f3e74`）已 ready 全绿（`test:46854954361`、`gate:46855877494` attempt 2 SUCCESS），合入中** |
| CT-117 | #117（单镜像 lane） | `scripts/seed_baseline.sh`、`scripts/pull_and_deploy.sh`、`.github/workflows/build-deploy.yml`、`tests/test_seed_baseline.py`、`tests/test_workflow_contract.py` | 无（已先于 CT-116 合并） | 首发探针失败自动回滚恢复原镜像 ID + oneoff 过滤 + 6 种负向边界测试 + 全量 pytest 绿 | **已合并 PR #123 → `6303161069e8`，`#117` 已关闭** |

## 五、打回明细

| 卡号 | PR | 第几轮 | 打回来源 | 问题类型 | 一句话原因 | 返修方式 |
|---|---|---|---|---|---|---|
| CT-116 | #120 | 1 | Codex 终审 | 语义（逻辑） | P1-1 同 SHA 变更 `build_args` 仍静默复用旧镜像（命中「部署报成功但跑旧镜像」红线）；P2-1 Unicode 换行符、P2-2 缺 `--build-args-dir` 静默丢参 | 改写新卡 `CT-116-r2`（`codex-pi-sol`），引入 `io.zlxlabs.build_args_sha256` 镜像 label 校验 |
| CT-117 | #121 | 1 | Codex 终审 | 语义（契约） | P1 `docker compose ps -q --status running` 在 Compose v2 会包含 `com.docker.compose.oneoff=True` 一次性容器；P2-1 等锁期间模块丢失静默跳过 | 改写新卡 `CT-117-r2`（`codex-pi-sol`），按 `com.docker.compose.oneoff` 过滤一次性容器并补缺失模块告警；r2 终审 PASS + gate 全绿合并（PR #123 → `63031610`） |
| CT-116 | #122 | 2 | Codex 终审 | 语义（逻辑/契约） | P1-1 同 SHA 清空参数复用带旧 label 镜像；P1-2 同 SHA 调整 `build_alias` 归组覆写已发布标签；P2-1 显式不存在的 `BUILD_ARGS_FILE` 静默丢参 | 先跑 `codex-astra` 第一性原理复核（`20261202-163830-codex-astra-09e2bb`），再改写新卡 `CT-116-r3`（`codex-pi-sol`）加 `VERIFY_BUILD_ARGS_LABEL` 与 `VERIFY_IMMUTABLE_TARGET` |
| CT-116 | #124 | 3 | Codex 终审 + draft CI | 语义（兼容性）+ 机械（抖动） | Codex P1-1 新工作流搭旧版 `v2` `push_alias_to_acr.sh` 丢失 `docker tag`；`gate/quality` 存量测试 `probe_elapsed_s` 1 秒抖动 | 合入最新 `main`（`63031610`）后改写新卡 `CT-116-r4`（`codex-pi-sol`）恢复旧脚本无参 `docker tag` 兼容 |
| CT-116 | #125 | 4 | gate 主审 | 语义（兼容性） | `gate/primary` major `correctness.legacy-build-script-ignores-build-args`：有非空 `build_args` 时未预检 `push_to_acr.sh` 能力 | 改写新卡 `CT-116-r5`（`codex-pi-sol`）在构建循环前预检 `BUILD_ARGS_FILE` 与 `VERIFY_BUILD_ARGS_LABEL` |
| CT-116 | #126 | 5 | gate 主审 | 语义（误报） | `gate/primary` 误报 `correctness.empty-build-args-label-reuse`（无参数时 `"" == ""` 放行已由单测与 Docker CLI 29.10.1 实测锁死） | 在 PR #126 正文补写契约与反证说明后重跑 `--failed`，run `46855877494` attempt 2 全绿 |

## 六、待用户决定

1. **`#116` 敏感构建密钥通道**：`web2eagle` 前端所需的 `NEXT_PUBLIC_*` 属于公开编译常量，已由 `CT-116`（一期）覆盖。是否还存在需要私有构建密钥（如私有 npm/pip token，须走 BuildKit `--secret`）的真实消费者？若无，`CT-116` 合并后即可关闭 `#116`；若有，请指明目标仓与 Dockerfile 形态以便另开二期卡。

## 七、流程摩擦记录

- **双顾问改变的关键决策**：
  - `CC fable5` 与 `Codex astra` 一致反对在 `CT-116` 中用 `--build-arg` 或未逐项 mask 的 JSON 传构建密钥，直接将 `CT-116` 收缩为一期非敏感 `build_args`，规避了本仓 P1 凭据泄露红线；
  - 两家一致驳回 `CT-117`「风险极低」预判，要求建立「唯一运行容器 + 精确匹配 `ACR_IMAGE` + 实际 `docker pull` 且镜像 ID 一致 + 端到端探针失败回滚」证据链，并在两轮原生 Codex 终审中抓出了 Compose v2 `oneoff` 一次性容器真实 P1；
  - `codex-astra` 在 `CT-116-r3` 第一性原理复核中补齐了「显式缺失文件必须早于 Docker 探测报错」「`manifest inspect` 严格区分不存在与鉴权/网络故障」「先固定不可变 `source_id` 再 tag」三项边界。
- **卡点与耗时**：
  - `CT-116` 共经历 5 轮迭代（耗时约 90 分钟），核心摩擦是 `ci-templates` 支持调用方独立固定 `ci_templates_ref` 导致跨版本协议组合复杂，以及 `ledger-collect.service` 处于 `singleton-stale` 导致 `Mechanism-Redesign-Ack` 无法查到刚发布的 `lane/consult/*` 事件，改由 `Mechanism-Distinct-Ack` 显式引用该事件分支后放行。
  - `ci-templates` 尚未接入 `gate-disposition.yml`，PR #126 遇到 `gate/primary` 误报时无法走标准误报处置通道，改为补写 PR 正文契约说明并重跑失败 job 后一次通过。
  - 合并 PR #126 时遇到宿主 `ghx` 限流排队（`merge_gate_transport_unavailable`），需重试合并。
