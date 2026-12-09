# AGENTS.md — ci-templates

给在本仓工作的 AI agent 的项目级约定。人类读 `README.md`（仓库结构、契约、发布流程都在那里，本文不重复）。
## 开工必读（按序）

1. 最新交接单：`~/projects/personal/agent-config/scripts/worklog/agent-worklog.sh show --latest --here`，或使用 pickup 技能。
2. 仓专属 memory 检索：`python3 ~/projects/personal/agent-config/scripts/memory/memory_read.py --memory-dir ~/projects/personal/agent-records/memory/repos/ci-templates --search '<任务实体词>'`。
3. 本仓契约文档：`README.md`。

本仓不设 `WORKLOG.md` / `docs/project-memory.md`；事实与偏好只进 memory，落点表见 agent-config `memory/README.md`。

## 与 gate-hub 的关系

本仓是 `zlxlabs/gate-hub`（控制仓）的**附属仓库**：同一 owner、同一批 agent 维护，
与 `zlxlabs/gate` 一起构成一套门禁与部署基础设施。agent-config `core.md`
「跨仓写权边界：他仓问题只去对方仓提 issue 挂证据，不跨仓改代码」**在这三个仓之间不适用**
——从 gate-hub 那边发现本仓的缺口，可以直接来改码开 PR，不必先挂 issue 等人接。
完整的豁免范围与仍然成立的约束见 gate-hub 的 `AGENTS.md`「附属仓库」节。

豁免的只有「不许跨仓改码」这一条。本仓的 `risk-tier` 仍由下面这一节自行声明、不从
gate-hub 继承；「改动纪律」一节的爆炸半径要求对来自 gate-hub 的改动同样成立，
不因为是附属仓关系就放宽。

## 风险等级：`internal`

verify-remote: ci.yml

verify-remote-main: ci.yml

risk-tier: internal

本仓按 **`internal`** 档评审。词汇与 CI gate 的 `GATE_TIER` 一致，与 `gate.yml` 的 `tier` 保持一致，由 `tests/test_gate_workflow_contract.py` 锁定。

### 为什么不是 `saas`

本仓不对外提供服务，也不接受不可信输入：所有 caller 都是 org 内仓库，输入经
`workflow_call` 的 `inputs:` 类型化声明，凭据一律走 GitHub secrets 显式注入（6 个，不
`inherit`）。因此注入类（SQLi/XSS/SSRF）、认证/授权缺陷、PII 泄露这三类 `saas` 红线在本仓
没有触发路径，相关意见按 ≤P2 处理。

### 为什么不是 `personal`

本仓是**多仓共享的部署基础设施**，消费者包含他人在用的服务（例如 fordeal 团队的
`one_translate_tts`、`web_transcibe_translate`）。一个部署缺陷可以把错版本推到别人正在用的
服务上、或让回滚静默失效，属于「损坏他人数据」，高于自用工具档。

## 本仓 P1 红线的具体形态

`internal` 档的通用红线是：数据丢失、静默出错（结果错但不报错）、崩溃、越权访问、损坏他人
数据。落到本仓，下面这些是**已知会真实发生**的形态，评审时优先盯：

| 形态 | 说明 |
|---|---|
| 部署报成功但跑的是旧镜像 | retag / compose up 顺序错位，探针探到的是没换掉的旧容器 |
| 回滚声称完成但 `last_good_tag` 未推进 | 下一次回滚会退到错误的目标，故障被放大 |
| 探针假绿 | 期望状态、warmup、重试任一配置失效导致坏版本被判健康 |
| 并发部署互相覆盖 | 每主机 flock 或 `concurrency: deploy-<host>` 任一失效 |
| 凭据出现在日志 | secrets 值被 `echo`/`set -x`/错误信息带出 |

低于本档红线的意见一律 ≤P2。典型例子：`runner` 等字符串输入缺少 enum 校验——reusable
workflow 本就不支持 enum，且拼错会导致**显式**部署失败而非静默出错。

## 改动纪律

- 本仓的爆炸半径与 `v1` 发布流程见 README「版本与爆炸半径」，改 `build-deploy.yml` /
  `build-deploy-release.yml` / `scripts/*.sh` 前必须读。
- `build-deploy.yml` 与 `build-deploy-release.yml` 是**刻意分叉**的两个模板，不是副本。
  给其中一个打的补丁禁止直接搬到另一个：release lane 有多镜像顺序构建、原子发布、飞书
  通知卡片和内联 SSH 部署脚本（不调 `scripts/pull_and_deploy.sh`）。
