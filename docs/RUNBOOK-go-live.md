# D3 上线手册（RUNBOOK）

给要把服务接入 D3（`build-deploy.yml` / `build-deploy-release.yml`）、要把 `v1`
tag 往前挪、或要给服务开可选门禁 / release lane 的人看。按阶段推进，每阶段做完
再进下一阶段；出问题按该阶段的「回滚点」退回去，不要带着不确定状态往下走。

背景文档：

- 复用流水线接口、registry 字段清单、门禁用法、release lane 用法 —— 见
  [README.md](../README.md)。
- 忙锁门禁机制细节、锁文件挂载约定、退出码表、验收矩阵 —— 见
  [docs/design/d3-busy-lock-gate.md](design/d3-busy-lock-gate.md)。
- 已知的接受不修事项与重评触发条件 —— 见 [docs/BACKLOG.md](BACKLOG.md)。

## 阶段 0：前置 —— 仓库引用已统一到组织路径

**动作**：确认本仓（以及各服务仓的 caller）里 `uses:` / `repository:` 指向的是
`zlxlabs/ci-templates`，不是旧个人路径 `zj1123581321/ci-templates`（见
README「调用方」一节与 `examples/*.yml`）。旧路径目前靠 GitHub 仓库转移重定向
还能工作，但那是个劫持面，不是可以长期依赖的东西——舰队里存量服务仓的 caller
如果还写着旧路径，不需要专门起一轮迁移，**趁下次要改动那个服务仓的机会顺手把
`uses:` 改成新路径**即可；新接入的服务仓由 `zlxlabs/gate-hub` 的 onboard 脚本
生成，天然就是新路径，不需要人工操心。

**验证点**：

```bash
grep -rn "zj1123581321" --include="*.yml" --include="*.md" --include="*.py" .
```

本仓应为空（本手册这类历史说明性文字除外）。

**回滚点**：纯文本改动，`git revert` 对应 commit 即可，不影响任何已在跑的部署。

caller 的触发条件与 `paths-ignore` 取舍见 [README「触发条件与 `paths-ignore`（可选）」](../README.md#触发条件与-paths-ignore可选)。

## 阶段 1：canary 试跑 —— 验证流水线本身没坏

**动作**：

1. 找 canary 仓（唯一钉 `@main` 的服务，见 `examples/canary-workflow.yml`）。
   自 2026-12-26 起常驻金丝雀是独立测试仓 `zlxlabs/ci-infra-canary`，部署到
   `n305:/opt/tools/ci-infra-canary`，不再占用业务仓 `url-parse-api`。
   **前置**：先确认 canary 自己的构建是绿的。旧常驻 canary `url-parse-api`
   在 2026-08-31 至 09-05 一直红（camoufox 撞 GitHub API 未认证限流），
   期间本阶段整个跑不了；构建红的时候别往下走，先修构建。
   推一个低风险变更（哪怕只是加一行注释）触发一次真实 build + deploy。
2. 等 GitHub Actions 跑完，确认 build → push ACR → SSH 部署 → 健康探针全绿。
3. 临时把该服务 caller 的 `healthcheck_expect_status` 改成一个明显错误的值
   （如 `599`），推一次变更，人为制造探针失败。
4. 观察：job 应标红，飞书应收到红色 P0 卡；上主机确认容器已**自动回滚**到上一个
   `last_good` 版本（单镜像看 `.deploy-state/last_good_tag`）。
5. 把 `healthcheck_expect_status` 改回正确值，推一次变更，确认恢复正常部署。

**验证点**：两次推送（正常 / 探针故意失败）在 Actions 里都能看到期望结果；故意
失败那次，飞书红卡到达，主机上跑的容器版本没有变成故障版本。

> **这个注入方法的两个坑，读之前先知道**（2026-09-06 实跑得出）：
>
> 1. **`healthcheck_expect_status: 599` 会同时污染回滚自己的健康探针。** 回滚把
>    `last_good` 镜像放回去之后，它用同一个 input 去探，探到 200 仍判不健康。所以
>    这次演练**必然**停在 `rc=4 / rollback health was not proven`，job 红。这是本方法
>    的预期终点，不是「回滚坏了」。要判回滚有没有真发生，看日志里
>    `rollback health probe FAILED for <tag>` 里的那个 tag 是不是 `last_good`。
> 2. **「服务返 200」不能当回滚成功的证据。** 注入的是错误的期望值，服务从头到尾
>    是健康的——不管回没回滚都返 200。用它当判据等于用一个恒真的东西下结论。

**回滚点**：只动了 canary 一个服务仓的一个 input 值，改回原值即可；全程未触及
`v1` tag，舰队其余 49+ 服务不受影响。

## 现状（2026-09-06 更新，先读这节再读阶段 2）

**阶段 2 描述的「移动 `v1`」方案没有被执行。** 2026-09-05 实际发生的是另一套做法，
本节记录现状，阶段 2 的原文保留作为设计意图与备选方案。

| | 阶段 2 的原设计 | 2026-09-05 实际做法 |
|---|---|---|
| 版本指针 | `v1` 一个可变 tag，`git tag -f v1 main` 推平 | 新建 `v2` tag，`v1` **不动** |
| 舰队 caller | 一行不改，被动升级 | 改了 10 个仓的 `uses:` 与 `ci_templates_ref:` |
| 当前 tag | — | `v1` = `83b231b`（2026-08-14）；`v2` = `c837cd6` |

**为什么停在这里没有回到原设计**：`v1..main` 之间横着 93 个 commit，其中 27 个动了
`scripts/` 或 `.github/workflows/`，`scripts/release_deploy.sh` 一个文件就 +289 行，
改的是对账语义（走 rc=5）、探针判健康的判据、飞书红卡分类、`oneshot_services` 处理。
一旦移动 `v1`，**所有还钉 `@v1` 的仓会在同一时刻被动吃下这 93 个 commit**，
而阶段 1 的失败注入验证当时跑不了（canary 仓构建从 2026-08-31 起一直红，
见 zlxlabs/url-parse-api#28）。

所以现在 `v2` 承担的角色是**隔离带**：钉 `@v2` 的 = 已经吃下新流水线的，
钉 `@v1` 的 = 还在老流水线上的，两拨泾渭分明。

**恢复原设计的前提**（三条都满足才动 `v1`）：

1. canary 仓构建修好（url-parse-api#28 合并且自建 runner 上真实构建绿）。
2. ~~阶段 1 的失败注入在 canary 上跑通，拿到自动回滚 + 飞书红卡的实证。~~
   **2026-09-06 已满足**，见下方「阶段 1 执行记录」。
3. ~~决定是「把 `v1` 移到 main 并让 caller 退回 `@v1`」还是「保留 v2 方案并改写阶段 2」。~~
   **2026-09-06 已拍板：两个都不选，改成「移动 `v2`」。** 见下方「版本推广模型（2026-09-06 定稿）」。

**当前钉法**（2026-09-06 逐仓核实远端字节）：

- `zlxlabs/url-parse-api` —— `@main`，当时的常驻 canary，不参与版本 tag。
- **其余 12 个仓 —— 全部 `@v2`。** 2026-09-06 起 `@v2` 是会动的 tag，见下节。
- `@v1` —— **已无使用者**，冻结在 `83b231b`（2026-08-14），仅作历史锚点保留。

**2026-12-26 起**：常驻 `@main` 金丝雀从业务仓 `zlxlabs/url-parse-api` 换成独立测试仓
`zlxlabs/ci-infra-canary`（部署到 `n305:/opt/tools/ci-infra-canary`）。上表是
2026-09-06 的快照，不是现在的观察位。

2026-09-06 之前有 3 个仓掉队（`one_translate_tts`、`shoplazza-capabilities` 停在 `@v1`，
`live-recorder` 钉着 `597641a2`，比 `v1` 还老 68 个 commit），当天已全部收敛到 `@v2`。

隔离带必须写出成员名单才有意义。此前本节只写「尚未迁移的仓」，读的人得到的印象是
「大家都在 v2」——ci-templates#45 就是这么产生的。

## 版本推广模型（2026-09-06 定稿）

**`@v2` 是会动的 tag。推广 = 移动它，不是逐仓改 caller 文件。**

### 为什么

掉队不是「漏推广」造成的，是**「各仓钉的不是同一个会动的东西」**造成的。只要推广方式
是逐仓改文件，就总会有仓被漏掉，而且漏掉没有任何信号——ci-templates#45 就是这么产生的，
发现时最老的一个已经落后 5 周半。所有仓钉同一个会动的 tag，掉队从机制上不成立。

### 节奏（这一步不能省）

```
改动合并到 main
  → canary（ci-infra-canary，钉 @main）先吃到并真实部署
  → 确认它绿
  → git tag -f v2 <main sha> && git push -f origin v2      ← 显式推广动作
```

自 2026-12-26 起常驻 `@main` 金丝雀是独立测试仓 `zlxlabs/ci-infra-canary`
（部署到 `n305:/opt/tools/ci-infra-canary`），不再占用业务仓 `url-parse-api`。
2026-12-26 之前的执行记录里，canary 仍是 `url-parse-api`。

**被动升级 ≠ 自动升级。** 移动 tag 是一个人为的推广动作，只是成本从「改 N 个仓的文件」
降到一条命令。canary 的全部价值来自「主干落地」与「移动 tag」之间那段观察时间——
合并完立刻移动 tag，等于 canary 不存在。

### 回滚

移动 tag 可逆：`git tag -f v2 <旧 sha> && git push -f origin v2`。移动前把旧 sha 记下来。

### `v1` 的处置

不动，不再使用。它冻结在 2026-08-14，作为「那之前的流水线行为」的历史锚点。
不要再往它上面移动任何东西——两个会动的 tag 等于两套推广路径，掉队会重新出现。

## 阶段 2 收敛记录（2026-09-06）

`v2` 从 `c837cd60` 移到主干 `b05690a5`（回退点 `c837cd60dc900c6d0418d178f99be38e3d450d37`）。

**选在这一刻移动是刻意的**：当时 `v2..main` 只有 2 个提交，且都只改
`docs/RUNBOOK-go-live.md`，**部署行为零变化**。第一次建立「移动 tag」这个做法时，
让它是个 no-op，是能拿到的最安全的起点。

三个掉队仓收敛到 `@v2` 的实证（改钉提交因各仓已有 `paths-ignore` 而不触发部署，
全部用 `workflow_dispatch` 手动验证）：

| 仓 | 原 ref | 首次 v2 部署 | 结果 |
|---|---|---|---|
| one_translate_tts | `@v1`（2026-08-14） | run `34011091759` | success，生产 http=200 |
| shoplazza-capabilities | `@v1`（2026-08-14） | run `34011827788` | success，生产 http=200，`reconcile passed: 698f9c9104d6` |
| live-recorder | `597641a2`（2026-07-27） | run `34011829374` | success，生产 http=200，`reconcile passed: cc7a19d4ddd3`；部署期间连续探测 6 次全 200，无中断窗口 |

起跳前做过输入项预检，三个仓对 `v2` 都兼容：无未知输入（会让 workflow 直接校验失败），
无缺失必填项（`image_name` / `host` / `deploy_dir`）。

`v1 → v2` 最值得盯的是 **rc=5「镜像身份未证明」**——`v2` 新增、`v1` 完全没有的失败态，
这些仓从没被它检查过。one_translate_tts 的日志确认它真的执行并通过：
`reconcile passed: 021bae8c0cf5 is the image ID used by latest and at least one running container`。

### 这次**没有**验证到什么（已于当日晚些时候补齐，见阶段 3）

**「移动 tag 会让舰队被动升级」这个机制本身，本次无法验证。** 因为移动前后是纯文档差异、
行为完全相同，没有任何可观测的差别能区分「用了新 `v2`」和「用了旧 `v2`」。

本次只证明了三件事：`v2` 指针确实移动了（`git ls-remote` 核实）、三个掉队仓改钉后能在
`v2` 上正常部署、`v2` 特有的对账判据真的执行并通过。

传播机制要等**下一次真实的模板改动**才验得到——那一次就是同日的 `decbf28f`，
验证记录见下方「阶段 3」。**判据别再找「只有新版才有的行为」**：那个思路要求每次模板改动
都恰好带一个日志可见的差异，多数改动没有。直接读 GitHub 给出的解析结果：

```bash
gh api repos/zlxlabs/<仓>/actions/runs/<runid> \
  --jq '.referenced_workflows[] | "\(.ref) \(.sha)"'
```

它返回的是**消费方实际解析到的那个 commit**，跟模板改了什么无关，任何一次移动都能用。

## 阶段 3 执行记录：webhook 迁 secrets + 首次验证 tag 传播（2026-09-06）

对应 issue #46。做的事：飞书告警 webhook 从 repo variable 迁到 repo secret。
起因是 GitHub Actions 不给 `vars` 打码，webhook URL 此前每次部署都完整出现在 job 日志里。

### 三步与各自的证据

| 步 | 内容 | 证据 |
|---|---|---|
| 1 | 模板声明 secret，取值加 `secrets.X \|\| vars.X` 过渡回退 | `db34a22e`，canary run 34012914681 success |
| 2 | 13 个 caller 显式传 secret | 逐仓 `grep -F` 核实远端字节 13/13 |
| 3 | 拆掉回退，只读 secret | PR #50 → `decbf28f`，canary run 34015600959 success |
| 收尾 | 删 13 个仓的 repo variable | 逐仓复查 HTTP 404 |

### 通知演练：证明 secret 这条路真能发出卡

拆回退之前必须先证明保留的那条路可用，否则拆完就是静默失效——通知只在部署失败时发，
平时无从察觉。做法：

1. **先删掉 canary 仓的 repo variable**（`HTTP 404` 确认）。这是判据成立的前提：
   留着回退的话，secret 传错也会静默落回 `vars` 照常发出，判据恒真。
2. 注入 `healthcheck_expect_status: 599` 制造失败部署（阶段 1 同款配方），
   run `34014332003` 停在 `deploy failed (rc=4); rollback health was not proven`。
3. job 日志拿到
   `feishu resp: 200 {"StatusCode":0,"StatusMessage":"success","code":0,"data":{},"msg":"success"}`。
   变量已删，这张卡只可能走 secret 发出；飞书侧 `code:0` 排除了「HTTP 200 但业务失败」。
4. 立即还原（`01ca6951`），部署 success，生产 `http=200`。

**判据的一个坑**：Actions 会把 step 的脚本源码整段回显进日志，所以
`grep -c 'skip notify'` 会同时数到源码行和执行输出。只有带实际值的那行
（`feishu resp: 200 {...}`）才是结果。

### 首次验证 tag 传播

`v2` 从 `db34a22e` 移到 `decbf28f` 后，取 **imflow**（钉 `@v2`，**未改任何文件**）
手动触发一次部署，读它实际解析到的模板 commit：

```
zlxlabs/ci-templates/.github/workflows/build-deploy.yml@v2
  ref=refs/tags/v2
  sha=decbf28fea1d2b1a6400f884ba38a638b5fa6efc
```

等于新的 `v2` 目标。**至此推广模型的核心假设有了实证。**
判据的区分力也验过：同一字段在 canary（钉 `@main`）上返回 `db34a22e`，是另一个值。

### `required` 为什么保持 false

原计划步骤 3 一并改成 `required: true`，撤销了。`shoplazza-capabilities` 合法地没有
webhook（既无 variable 也无 secret，HTTP 404 确认），它的 caller 传的表达式求值为空串，
改成必需会让那个仓每次部署卡在 workflow 校验上。迁移真正要达成的是「值不再存在 `vars` 里」，
这由拆回退保证，跟 `required` 无关。

### canary 补了 `workflow_dispatch`

`url-parse-api` 此前只有 `push` 触发口，做演练时因此只能靠推 commit 才触发得了验证部署。
补上手动口（commit `c453b6ba`），**不加 `paths-ignore`**——canary 的职责就是吃下每一次推送。

### 遗留（写在这里免得忘）

- **换 webhook 地址**：旧值已经躺在历史 CI 日志里，换存储方式不会让它失效。
  上面三步只保护将来，不追回过去。这一步需要人去飞书后台操作。
- **`shoplazza-capabilities` 零 Actions 变量**，即它的部署失败从来没有过任何飞书告警。
  存量缺口，跟本次迁移无关，需要先定它该报到哪个群。
- **两个模板对「取不到 webhook」处理不一致**：`build-deploy-release.yml` 打
  `::warning::` 在界面可见；`build-deploy.yml` 只是普通 `print`，还有一条
  `print("feishu notify failed (swallowed):", e)` 把发送失败也静默吞了。
  与「告警发送路径 fail-loud」冲突。

## 阶段 1 执行记录（2026-09-06）

四项判据全部命中，canary 为 `zlxlabs/url-parse-api`：

| 判据 | 证据 |
|---|---|
| 正常部署全绿 | run `33982274468`（09-05，url-parse-api#28 修完构建后的首次真实构建） |
| 故意失败被识别 | run `34009339238`，`probe-attempts: 200(curl=0)×5` —— 探到 200 但期望 599，判死 |
| 自动回滚到 `last_good` | 同 run，`rollback health probe FAILED for 2a037286ce9b`；`2a037286` 正是上一次成功部署（run 33982274468）的 commit |
| 飞书红卡送达 | 同 run，卡片标题 `P0 回滚健康未证`，接口返回 `StatusCode:0 / success` |
| 还原后恢复正常 | commit `a3d89302` 撤回注入，deploy run `34010017141` success，生产 http=200 |

演练顺带发现的问题另开单：ci-templates#46（飞书 webhook 存成 `vars` 而非 `secrets`，
每次部署都把完整 URL 明文打进 Actions 日志）。

---

## 阶段 2：移动 `v1` tag —— 让舰队吃到新流水线

**动作**：

```bash
git tag -f v1 main
git push -f origin v1
```

推之前记下**发布 SHA**（`git rev-parse main`）和**移动前 `v1` 指向的旧 SHA**
（移动前先跑一次 `git rev-parse v1`），写进变更记录或飞书群消息里，回滚要用。

**验证点**：全舰队钉 `@v1` 的 caller 是**被动**升级的——下次它们各自触发部署时
才会拉到新版本，`v1` tag 移动本身不会立刻触发任何服务重新部署。可选门禁
（`busy_lock_file` / `busy_lock_timeout`）在未 opt-in 的 caller 上默认关闭，
行为应与移动前逐字节一致（见 README「锁死的核心契约」表的「爆炸半径」一行）。
挑 1-2 个非 canary 服务观察它们下一次自然部署，确认无异常。

**回滚点**：

```bash
git tag -f v1 <移动前记下的旧 SHA>
git push -f origin v1
```

把 `v1` 指回旧 SHA 即可；已经用新版本部署过的服务不会自动回退，需要针对性地
再触发一次部署。

## 阶段 3：live-recorder 接入忙锁门禁（busy-lock gate）

**动作**：严格按顺序，顺序反了等于没有保护（见
[docs/design/d3-busy-lock-gate.md](design/d3-busy-lock-gate.md)「上线顺序」）：

1. live-recorder 服务侧先落地：compose 挂载 `.deploy-state` 目录、任务生命周期
   包 `LOCK_SH`、顺带补 `stop_grace_period`（60–120s）。
2. 用现有 D3 流程（未开门禁）正常部署一次，确认这套挂载 / 持锁改动本身没有把
   服务跑挂。
3. live-recorder 的 caller `with:` 块加上 `busy_lock_file` / `busy_lock_timeout`
   （见 README「部署门禁（可选）」一节）。
4. 在录制任务进行中（服务持着 `LOCK_SH`）推一次部署，确认：job 标红但通知是
   **飞书黄卡**（不 @全员）、旧容器原样保留、镜像已经推到 ACR。
5. 录制结束后，点黄卡上的按钮手动 re-run，确认这次能正常替换成功。
6. 用这套已验证的机制替换掉 live-recorder 仓里过时的
   `docs/handoff/d3-safe-deploy-drain.md` 草案（该草案的 HTTP prepare 协议方案
   已被 flock 方案取代；问题定义 / 验收矩阵部分若仍有参考价值可保留引用）。

**验证点**：录制中推送 → 黄卡到达且旧容器未被打断；录制结束后 re-run → 成功
替换；整个过程 last_good 状态没有被污染成「部署了一半」的中间态。

**回滚点**：`busy_lock_file` 是纯 opt-in input，live-recorder caller 把这一行
删掉（或留空）即可退回未开门禁前的行为，不影响其他服务；服务侧的挂载 / `LOCK_SH`
改动如需回退，按该仓自己的部署流程走（不是 D3 流水线负责的范围）。

## 阶段 4：接入 release lane（多镜像原子发布 + 随发布下发配置文件）

以 web_transcibe_translate（当前唯一 release lane 使用者）为原型。分两段：先把多
镜像原子发布本身跑通，再 opt-in 配置文件下发。每段做完再进下一段。

### 4a. 多镜像原子发布接入

**动作**：

1. 根目录 `docker-compose.yml` 里 backend/frontend 两个服务的 `image:` 改成
   `${D3_RELEASE_TAG:?D3_RELEASE_TAG is required}` 这类不可变发布变量（见
   README「多镜像原子发布（release lane）」一节）。
2. 新增 `.github/workflows/deploy.yml`，内容照抄
   [`examples/release-caller-workflow.yml`](../examples/release-caller-workflow.yml)，
   按该服务真实的 `host` / `deploy_dir` 改 `with:` 块；`uses:` 先钉 `@main`
   ——**release 模板目前没有 canary**（见 README release 节与
   [设计第 7 节](design/release-config-unit.md)），不要第一次接入就吃移动后的
   `@v2`。
3. 真实推一次发布，确认两个镜像一起 build、一起 push、一起原子切换。
4. 人为制造一次探针失败（临时改错 `probes_json` 里某条 URL 或
   `expect_status`），确认**整组**回滚到旧版本（不是只回滚一个镜像）。
5. 全部验证通过后，把 `uses:` / `ci_templates_ref` 从 `@main` / `main` 改成
   `@v2` / `v2`，正式接入既有产线。

**验证点**：正常发布时两个镜像的 tag 一致且都是本次 `GIT_SHA`；探针故意失败时
`.deploy-state/release/last_good_release` 没有被更新，旧的两个镜像都还在跑，
不存在「前端新版本 + 后端旧版本」这种半新半旧组合。

**回滚点**：探针失败已经触发脚本自动整组回滚，一般不需要人工介入；如需人工
回退到接入 release lane 之前的状态，把 `deploy.yml` 删掉、compose 的 `image:`
字段改回接入前的写法即可，不影响该服务在此之前的运行方式。

### 4b. 配置文件随发布下发（`release_files_json`，opt-in）

按[设计第 4 节](design/release-config-unit.md)执行。**Compose 先对每个文件插值、后
合并**：仓库 compose 里由主机提供值的变量（`${VAR}` / `${VAR:?}`，含 `env_file`
路径）必须在主机 `.env`（部署经 `--env-file` 传入）里有值——主机 override 吸收不了
插值差异（Compose v2.40.3 与 v5.5.0 双实测，见
[研究文档 §3](sessions/261108-gate-triage/research/R-CT71D-recon.md)）。缺了这一
步，下发仓库 compose 后主机所有 compose 命令在插值阶段直接拒绝，生产停摆于下一
次部署。

**主机前置**：声明文件的父目录必须对 `ssh_user` 可写（安装是同目录 `mv`，部署不
chmod、不 sudo，不可写时 fail-loud 打 `result=not-writable`）。不满足时先改主机
属主或把该文件移出发布集，**不要**把该路径写进 `release_files_json`。`.env` /
任何 `*.env` / `docker-compose.override.yml` / `compose.override.yml` 等在路径
denylist 里，声明它们会被 normalize 与主机双侧拒绝——凭据与主机差异**永不**随
发布下发（详见 README release 节）。

**动作**（顺序不可换）：

1. 备份主机 `docker-compose.yml`、目标配置文件与 `.env`（`cp -a` 加时间戳后缀；
   `.env` 只备份不读内容）。首份 `last_good_manifest` 没有 file 记录时回滚只回
   镜像，配置回退靠这份手工备份。
2. **补齐插值变量**（2026-11-09 修正：旧版第 1 步把主机 override 当插值前置，
   已废止——override 救不了插值差异）：仓库 compose 中由主机提供值的变量必须在
   主机 `.env` 里有值。以 web_transcibe_translate 为例：主机 `.env` 追加一行
   `ISEC_ENV_FILE=.env`，此后仓库 compose 的插值结果与主机现行 env_file 语义一致，
   该仓**不需要** override（机制保留给未来的主机结构差异，部署只读不写）。
3. 只读预检（零写盘）：把仓库 compose 字节经 stdin 送主机 compose——
   `docker compose -f - config --services` 应 exit 0 且服务齐全；再 `config`
   全量核对 `env_file` 解析结果与 `D3_RELEASE_TAG` 插值仍在。
4. caller 的 `with:` 块加 `release_files_json`（严格 JSON 数组，非空时必须恰好
   一个 compose + 它 bind 的配置文件，如
   `release_files_json: '["docker-compose.yml","nginx/nginx.conf"]'`；默认 `[]`
   = 不传输任何文件，这一步对未声明的服务零影响），`uses:` / `ci_templates_ref`
   仍钉 `@main` / `main` 观察。
5. 推一次**新 SHA**、只改注释的发布验证下发：部署日志应有
   `[release][config-install] ... result=replaced` 与
   `[release][config-verify] ... result=ok`，bind 了该文件的服务被
   `--force-recreate`（容器 `StartedAt` 晚于部署起点）。注意：主机文件已与仓库
   一致时（如 nginx.conf 已于 2026-10-21 手工同步到 main），首次下发前后哈希
   不变，判据是 `result=replaced` + 容器重建，不是「哈希从旧变新」。然后把主机
   上该配置文件人为改错，重跑同一 SHA：同 SHA 本会 skip-forward，但 live 文件与
   manifest 哈希不符时 skip-forward **被禁止**
   （日志 `same-SHA live release files mismatched; skip-forward is forbidden`），
   必须完整重新下发把正确文件装回去。
6. 验证通过后把 `uses:` / `ci_templates_ref` 拨回 `@v2` / `v2`。

**验证点（4b）**：配置文件真到达主机且哈希一致（`result=ok`）；bind 服务真被重建
（容器 `StartedAt` 晚于部署起点）；主机若持有 override（本原型仓不需要），检测
标记应为 `detected-untouched` 且字节未被改动；人为改坏主机文件后重跑同 SHA，
skip-forward 被拒绝、文件被装回正确版本。生产**不**演练探针失败回滚
（2026-11-09 决定）：整组回滚把配置文件与镜像一起带回旧版本
（`[release][config-rollback] ... result=restored`）的路径由
`tests/test_release_config_files.py` 覆盖，不在生产注入探针失败。

**回滚点**：探针失败已触发脚本自动整组回滚（4b 开启后配置文件一并回滚），一般
不需要人工介入；如需人工回退，把 caller 里的 `release_files_json` 改回 `'[]'`
（或删掉该行）即可离开下发路径——主机上已装的正确文件留着无害（旧 compose 不
再引用、回滚不删除），主机 override 始终保持主机持有、部署不碰。

## 阶段 5：deferred_deploy 推广（opt-in，忙锁延期后自动上线）

ci-templates#95：忙锁延期（rc=3）后「要部署这个版本」的意图随即丢失、只能人工
空闲后 re-run（live-recorder 曾因此连续 deferred、停摆以小时计）。解法是意图
持久化到主机 + 主机侧收敛器空闲后自动重放，写侧、收敛器与 workflow 接线
（C1–C3）已合并 main（`c49358c`）。本阶段把首个使用者（live-recorder）接上，
并按「版本推广模型」推广 v2。机制与回执语义见
[README「延期后自动上线」](../README.md#延期后自动上线deferred_deploy可选opt-in)与
[设计稿](design/deferred-deploy-converge.md)。**本阶段全部动作由人按序执行，
一步核一步，顺序不可换；agent 不代替人移动 v2 或改 caller。**

### 5.1 canary 零回归验证（未开启 deferred_deploy）

> 2026-12-26 起再做本步零回归时，对象改为 `zlxlabs/ci-infra-canary`
> （`n305:/opt/tools/ci-infra-canary`，钉 `@main`）。下面步骤原文与执行记录
> 保留 2026-11-21 当时的 canary `url-parse-api`。

1. canary（`zlxlabs/url-parse-api`，钉 `@main`）**不开** `deferred_deploy`，推一个
   低风险变更触发一次真实部署。
2. 判据：部署 success、生产 http=200；job 日志中**没有** `intent:` 与 `converge:`
   标记（未 opt-in 路径不写意图、不装收敛器工件，行为与本特性合并前逐字节一致）。

### 5.2 显式推广 v2（由人执行）

1. `git rev-parse main` 记下发布 SHA；`git rev-parse v2` 记下移动前旧 SHA
   （回滚 = `git tag -f v2 <旧 sha> && git push -f origin v2`，见「版本推广模型」
   的回滚节）。
2. `git tag -f v2 <main sha> && git push -f origin v2`。
3. 判据以远端为准：`git ls-remote origin refs/tags/v2` 返回的 sha 等于发布 SHA
   （本地 tag 不算数）。

### 5.3 目标主机 enable 收敛器 timer（需要 root，一次性）

按 [`scripts/converge/README.md`](../scripts/converge/README.md)「首次安装
（需要 root 一次）」节执行，以 live-recorder 实际的 `ssh_user` 为准。完成后核验：

```bash
systemctl list-timers d3-converge.timer          # timer 在列，下次触发 ≤2min
systemctl is-active --quiet d3-converge.timer    # exit 0（部署 run 对同一命令只回传 active|inactive）
```

此步不做，之后每张延期卡都是 P1（「timer 未启用」），意图永远不会自动上线。

### 5.4 live-recorder caller 开 opt-in

caller 的 `with:` 块加一行 `deferred_deploy: true`。前提：忙锁门禁已在该仓上线
（即阶段 3 的产物——compose 挂载 `.deploy-state`、任务持 `LOCK_SH`、caller 已配
`busy_lock_file`）；没有忙锁就没有延期路径，开了 `deferred_deploy` 只会在配置校验
阶段得到一个显式 `exit 1`。

### 5.5 生产验收演练（首选在真实录制期间触发）

按[设计稿第 7 节](design/deferred-deploy-converge.md)「生产验收判据」，在
live-recorder 实际执行：

1. **首选在真实录制期间触发**（人工持锁会占住 `busy_lock_file`，从而阻止真实录制任务启动）：
   等服务进入真实录制（例如观测主机 `/proc/locks` 确认 `busy.lock` 正被持有），再触发部署。
   仅在长期无业务窗口且确认无需运行录制时，才用人工持锁作为备选：
   `flock -x <busy_lock_file 的值> -c 'sleep 600' &`（部署脚本对这个文件申请排他锁，
   任何持有者（共享或排他）都会让它等到预算耗尽）。
2. 推一个只改注释的 commit（或触发 `workflow_dispatch`）触发部署。
3. 判据一（延期侧）：job 红（rc=3，结论 failure）；延期卡 **P2** 送达（accepted 且
   converge active）；主机 `~/.d3-converge/intents/<stem>.json` 出现且
   `status=pending`、`run_number` 与 `deploy_env.GIT_SHA` 对得上本次 commit；
   `events.jsonl` 追加 `accepted`；生产容器与 `.deploy-state/last_good_tag` 未动。
4. 等待录制结束释放锁（若使用备选人工持锁则等 sleep 到期或 kill 后台的 `flock` 进程）。
5. 判据二（收敛侧）：≤15 分钟内意图自动上线：`status=deployed`、`events.jsonl`
   追加 `deployed`、生产跑的是本次 SHA、`.deploy-state/last_deploy_result.json`
   更新、`last_good_tag` 推进。
6. 判据三（一致性）：意图 status、`events.jsonl`、通知卡三处讲的是同一个 run。

### 5.6 记录实跑证据

在本阶段下方追加「执行记录」小节（格式照阶段 1 / 阶段 3 执行记录）：每步的 run id、
`ls-remote` 核实的 v2 值、意图文件路径与 status 变化时间线、卡送达级别。没有记录
不得视为推广完成。

### 阶段 5 执行记录（2026-11-21）

| 步 | 内容 | 证据 |
|---|---|---|
| 5.1 canary | `url-parse-api` 未开启 `deferred_deploy` 零回归 | `workflow_dispatch` run `44888613586` 结论为 `success`，日志中没有出现任何 `intent`/`converge` 标记 |
| 5.2 v2 | 移动 `v2` 标签推广 | 从 `ef1f46ac472f6f3cbda55cfc2f1f842d0c28eb48`（回滚点）移到 `c514314b613ec3c19369d9d5aae7f32722033578`，已用 API 和 `git ls-remote` 两种方式回读确认 |
| 5.3 n305 | 目标主机启用 `d3-converge.timer` | `d3-converge.timer` 已 enable，`User=<部署用户>`，`ExecStart=~/.d3-converge/bin/converge.sh`（部署用户家目录），周期 2 分钟，首轮 `Result=success` |
| 5.4 live-recorder | caller 开启 `deferred_deploy` | PR `#123` 已合并，合并提交 `5d3965222e4b6b82b4e45fbdbce3bbe8cd40ee6a` |

#### 5.5 生产验收演练实测

**与 RUNBOOK 写法有偏差**：没有人工持锁（那样会阻止录制启动），而是在真实录制期间触发部署：脚本每分钟读一次 n305 的 `/proc/locks`，连续两次看到 `busy.lock` 被持有（`2026-11-21T15:51:44Z`）后，执行 `gh workflow run`。

- **判据一（延期侧）**：run `44921425074`（`run_number` `137`），job 在 `16:05:07Z` 以 exit code 3 结束，结论为 `failure`；日志含 `[deploy][evidence] intent: accepted` 和 `converge: active`，通知 severity 为 `P2`。意图文件为 `~/.d3-converge/intents/opt_media_live_recorder-0875cb9f.json`，`run_number=137`，`GIT_SHA=5d3965222e4b`；events 中有 `accepted`（`16:05:07Z`）；此时 `last_good_tag` 仍为 `5ae7da4d79e1`。
- **收敛过程**：`16:06:05Z` 起 timer 接手，`status=running`，共尝试 5 次；第 4 次在 `16:46:07Z` 因 rc=3 再次推迟（录制仍在进行），第 5 次在 `16:52:18Z` 记为 `deployed` rc=0。
- **判据二（收敛侧）**：由于 `16:46:07Z` 时锁仍被持有，锁释放到上线的间隔不超过 6 分 11 秒，满足 15 分钟以内的要求；`last_good_tag` 推进到 `5d3965222e4b`，`last_deploy_result.json` 的 `finished_at` 为 `16:52:18Z`，容器状态 `healthy`。
- **判据三（一致性）**：意图文件、events、通知卡里的 `run_number` 都是 `137`，三者一致。

### 处置命令（日常运维，部署用户在目标主机执行）

命令与 [`scripts/converge/README.md`](../scripts/converge/README.md) 一致，此处按
场景归档。意图互斥锁是 `~/.d3-converge/intents.lock`，改 status / 删文件都必须持锁：

```bash
lock=~/.d3-converge/intents.lock
file=~/.d3-converge/intents/<stem>.json   # stem 即文件名，ls intents/ 可见
```

- **停止某条延期意图自动重放**（录制无限期排队、或该版本作废）：在 `intents.lock`
  下将状态置为 `abandoned`。这只终止重放，**保留记录作为 run 序号水位**；不要删除记录来让低编号 run 接管，自动永不放弃仍由人显式决定：
  ```bash
  flock -w 30 -x "$lock" sed -i 's/"status":"[^"]*"/"status":"abandoned"/' "$file"
  ```
  确需物理删除时，必须先确认所有旧 workflow run 均不可再触发，且该部署目录不再需要单调接纳保护；否则删除会让旧 run 重新变成可接纳请求。
- **interrupted 重置**：收敛器启动时发现上次 `running` 无终态会置 `interrupted`、
  发 P0 卡、**不自动重试**（生产状态未证，与 rc=4 同语义）。先上机核对生产
  （镜像 / 容器 / `last_good_tag`），再二选一：
  ```bash
  # 生产已是目标版本：置 deployed，避免再跑
  flock -w 30 -x "$lock" sed -i 's/"status":"interrupted"/"status":"deployed"/' "$file"
  # 生产仍是旧版本、需要再试：置 pending，下一轮 timer（2min 周期）重放
  flock -w 30 -x "$lock" sed -i 's/"status":"interrupted"/"status":"pending"/' "$file"
  ```
  未核对生产前不要直接改回 pending。
- **caller workflow 文件重建 / 重命名导致 run_number 重置**：新意图的
  `(run_number, run_attempt)` 小于已接纳记录时会被拒绝（延期侧 `intent: superseded`；在线侧 rc=6），即使旧记录状态为 `abandoned` 也一样。不得删除或置 `abandoned` 来“放低水位”，那会放行仍可重跑的旧 run。优先恢复原 workflow 文件身份并触发一个 run number 更大的新 run；若编号已经重置，暂停该目录部署并另行制定可证明旧 run 已失效的迁移方案，不在本机制下强行接管。该场景不做机器自动甄别（设计稿「已否决备选方案汇总」末行）。
- **关闭 `deferred_deploy`（opt-out）**：先持 `intents.lock` 将当前 pending 意图置 `abandoned`，确认收敛器不再重放；保留这条记录作为身份水位，再从 caller 删除 `deferred_deploy: true`。若更新版本 B 已接纳，手工 re-run 更旧的 run A 会在忙锁与主机锁后被拒（rc=6、无 compose / last-good 变更）；workflow 明确提示“不要重跑旧 run，改用新触发的 workflow run”。
- **latest identity 字段损坏**（`run_number` / `run_attempt` 任一无法解析为正整数）：在线 rc=7、延期写入标 `intent: write-failed`，两者都保留原记录且不部署；先暂停并确认旧 workflow runs 已终止且不可重跑，持 `intents.lock` 备份并移走损坏记录，再触发新的高编号 run 重建有效水位，不可在旧 run 仍可执行时直接删除。

**回滚点**：caller 把 `deferred_deploy: true` 一行删掉即回到人工 re-run 模式
（存量意图按上文处置命令清理）。主机侧 `systemctl disable --now d3-converge.timer`
（需 root）会让意图不再重放——**先撤 caller 的 opt-in，再 disable timer**；顺序反
过来会出现「延期继续写意图但永不重放、每张卡都是 P1」的窗口。

## 阶段 6：单镜像部署凭据迁入 GitHub Environment（可选）

本阶段适用于调用 `build-deploy.yml` 的单镜像服务；不涉及 `build-deploy-release.yml`，也不替业务仓迁移凭据。Environment 名称由 caller 的 `with.environment` 传入，实际绑定在 reusable workflow 的 `build-deploy` job 上。未传或传空串时不绑定 Environment，旧路径不变。

### 动作（顺序不可换）

1. 在业务仓设置中预先创建目标 GitHub Environment，并把允许部署的分支限制为默认分支。不要依赖拼写错误后自动创建的 Environment：自动创建的空 Environment 没有保护规则。
2. 将需要迁移的部署凭据添加为该 Environment 的 secrets。`CI_TEMPLATES_PAT` 当前没有消费点，不必迁移。
3. caller 的 `with:` 增加 `environment: <准确的 Environment 名>`。caller 仍须在 `secrets:` 中逐名显式映射原有 secret 名称；不要改成 `inherit`。Environment secret 与映射的 caller secret 同名时，Environment 值优先。必需 secret 的声明不校验值是否非空。
4. 在默认分支触发 workflow，确认 job 绑定到预期 Environment 且部署成功；不要输出或回显 secret 值。确认之后再删除对应的仓级 secret 副本。非默认分支被 Environment 保护规则拒绝是预期行为。

**验证点**：省略 `environment` 与传 `environment: ""` 都不绑定 Environment；传入正确名称时唯一的 `build-deploy` job 绑定到该 Environment。检查 caller 仍显式传了所需 secret 名称，且 Environment 保护规则只允许默认分支。

**回滚点**：从 caller 的 `with:` 删除 `environment`（或设为空串）即可恢复不绑定 Environment 的行为。迁移验证完成前保留仓级 secret 副本；若已删除且需要回滚，先恢复仓级 secret，再移除 `environment`。

## 阶段 7：收尾 —— BACKLOG 重评触发条件巡检

**动作**：过一遍 [docs/BACKLOG.md](BACKLOG.md) 里每条「接受不修」事项的重评
触发条件，对照阶段 1-4 实际观察到的情况（canary 探针失败频率、忙锁延期频率、
release lane 是否出现同 SHA 重跑漂移等），逐条判断触发条件是否已经命中。

**验证点**：每条 BACKLOG 事项要么「未触发，继续接受不修」，要么「已触发，已拆
出新任务」——不允许停留在「不确定」状态。

**回滚点**：纯巡检，不改代码，没有回滚问题。
