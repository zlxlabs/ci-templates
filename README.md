# ci-templates

舰队级（50+ 自托管服务）的**版本化 GitHub Actions 复用流水线** + **服务清单（registry）单一真相源**。

每个服务的 CI 缩成 ~10 行调用本仓的 `build-deploy.yml`；两条原有 shell 脚本
（`push_to_acr.sh` / `pull_and_deploy.sh`）变成这条 reusable workflow 的内脏。

> **不做 GitOps / K8s** —— 与 compose + SSH 舰队不匹配，过度建设。
> 这是 Layer A 底座 D3，与冻结的 Layer B（web-api 重工作流）解耦。

## 仓库结构

```
.github/workflows/
  build-deploy.yml      # 复用流水线 (workflow_call)，每服务 ~10 行调它
  build-deploy-release.yml # 多镜像原子发布（独立接口，不改变单镜像 lane）
  ci.yml                # 本仓自测：registry 校验 + pytest
scripts/
  push_to_acr.sh        # build + 打 git-SHA 不可变 tag + push ACR
  pull_and_deploy.sh    # SSH 端：flock 锁 + 健康探针 + 失败自动回滚
  validate_registry.py  # registry.yaml schema + 唯一性 + DSN 明文校验
registry.schema.json    # registry 契约（JSON Schema draft 2020-12）
registry.yaml           # 舰队 host→service 单一真相源
examples/
  caller-workflow.yml   # 服务仓 caller 模板（钉 @v2）
  canary-workflow.yml   # canary 服务模板（钉 @main）
tests/                  # pytest（schema + 部署逻辑 + workflow 契约）
```

## 多镜像原子发布（release lane）

需要让 frontend、backend 等镜像一起切换的服务调用
`build-deploy-release.yml`。`images_json` 是严格 JSON 数组，每项至少包含
`image_name`、`build_context`、`dockerfile`；可选 `build_alias` 让 worker 别名共享一次
构建（同一 alias 的 context 和 Dockerfile 必须一致）。未知字段、重复 image 名、控制字符、
绝对路径和 `..` 路径都会在构建前拒绝。`probes_json` 是必填的严格 JSON 数组；生产发布
至少配置 frontend 入口和 backend API 两个探针，例如：

```json
[{"url":"http://localhost:8080/","expect_status":200},
 {"url":"http://localhost:8000/healthz","expect_status":200}]
```

Compose 必须使用不可变发布变量（Docker Compose v2，`config --images` 需可用）；公共的
nginx 等额外镜像可以继续存在：

```yaml
services:
  transcribe-backend:
    image: transcribe-backend:${D3_RELEASE_TAG:?D3_RELEASE_TAG is required}
  transcribe-frontend:
    image: transcribe-frontend:${D3_RELEASE_TAG:?D3_RELEASE_TAG is required}
```

`busy_lock_file` / `busy_lock_timeout` 是可选服务 admission 门（默认空路径关闭，兼容旧行为）。
启用后远端按服务忙锁再主机锁的顺序进入整组切换；忙时返回 rc=3，caller 只发黄色延后卡，
不会 SSH 重试或提升 last-good。

`oneshot_services` 是可选 compose 一次性/迁移服务声明（默认 `""` = 完全保持现状，50+
存量 caller 零回归）。列在这里的一次性服务同样不参与同 SHA skip-forward 的常驻运行容器检查。值为**空格分隔**的 compose 服务名（不是 ACR 镜像名）。**forward
路径行为不变**：仍是无服务参数的 `compose up -d`，migrate 照常跑。**只在回滚路径**
把 compose up 收窄为「全部服务 − 声明集合」，并加 `--no-deps`，防止 Compose 按
`depends_on` 重建并重跑已执行过的 migration（issue #24 事故根因：库已被新版本向前迁移后，
旧 migration 镜像不认识当前 revision，回滚本身失败、生产停摆）。回滚服务列表已包含全部
未声明为 oneshot 的服务，因此 `--no-deps` 不会补起被排除的迁移服务，也不再按
`depends_on` 执行启动顺序或健康等待；回滚后的探针重试仍负责验证应用健康。服务名有效性在
forward 路径、碰生产前的 `compose up` 之前校验——写错则 fail-loud 点名，不会拖到回滚时才炸。
若声明集合覆盖了 compose 中的全部服务，回滚会拒绝执行（避免空服务列表退化成全量 up）。

两条 lane 是刻意分叉，不是漏抄。release lane 相对单镜像 lane **没有**这些输入，
也不要在 caller 里给本模板传它们：

| 单镜像 lane 有、release lane 没有 | release lane 的对应做法 |
|---|---|
| `rollback_safety`（`unsafe` / `conditional`） | 不提供。不可逆只用 `oneshot_services` 表示回滚时不重跑这些服务；整组回滚仍会尝试，镜像集变化时拒绝并返回 `rc=4` |
| `deferred_deploy` | 不提供。忙锁超时仍是 `rc=3`，由 caller 自己决定是否重跑 |
| `notify_on_success` | 不提供。成功回执不由本模板发 |
| `environment` | 不提供。job 不绑定 GitHub Environment；凭据仍是调用方仓库 secrets 里显式列出的那 6 个 |

`local_registry` 在 release lane 只给构建机做构建缓存和镜像副本。`remote_cmd` 不传
`LOCAL_REGISTRY`，目标机始终从 ACR 拉取；单镜像 lane 才会把本地 registry 传给目标机。

构建仍使用不可变 `${GITHUB_SHA::12}`。远端脚本分两个阶段运行：先在锁外拉取并校验这次发布的
不可变 SHA 镜像并 retag 为 `<image_name>:<sha>`，完成本地 staging；随后才按忙锁 → host `flock`
顺序进入临界区，在双锁内仅写入统一的 `D3_RELEASE_TAG` compose 环境文件，运行
`config --images` 身份门禁、`docker compose up -d`、探针和 promote/rollback。这样等待服务忙锁时
不会写 compose/env/state，也不会在拿到锁后重复拉取或 retag。全部探针通过后才原子提升唯一权威
状态 `.deploy-state/release/last_good_release`（首行是 SHA，其余是完整 manifest 内容，同目录
rename 保证原子性）；`last_good_sha` / `last_good_manifest` 是提交后尽力而为写入的兼容视图，
供人工排查读取，可能滞后于（甚至在极端情况下缺失于）canonical 文件——排查以
`last_good_release` 为准。失败时按旧 manifest 整组回滚；回滚 compose 后还必须用同预算的
`probe_release` 证明旧版本在应答，证明通过才返回 `rc=1`。首次发布没有旧版本时拒绝伪回滚，
直接返回 `rc=4`，不会伪造 last-good。同一 commit 重跑会从 ACR 拉取并复用已有的 SHA 成品，不再重新构建；新 SHA 首次构建仍建议 Dockerfile 钉死
基镜像、锁定依赖；两次发布之间新增/删除/改名了镜像后，旧版本回滚不受
支持——脚本会显式拒绝并保持容器现状，返回 `rc=4`，绝不做部分回滚，需要立即人工介入。

### 宿主机镜像 GC 契约

同一台宿主机上的 Docker 镜像清理（人工或 cron/timer 脚本）必须遵守以下契约，否则会把
并发部署或回滚打断（issue #132）：

- **必须持锁**：任何 `docker image prune` / `docker rmi` 只允许在持有
  `/var/lock/fleet-deploy.lock`（`flock` 独占）时执行；拿不到锁（短超时）就直接跳过本次
  清理，绝不无锁清理。
- **绝不触碰 `.deploy-state/**`**：回滚所需的 `last_good_release`、`last_good_manifest`、
  `last_good_sha` 与 `files/<sha>.tar` 完全不受镜像清理影响，清理脚本禁止读写或删除该目录。
- **部署脚本自身零清理代码**：`ci-templates` 的两个部署 lane（`pull_and_deploy.sh` 与
  `build-deploy-release.yml` 远端脚本）不做任何镜像删除；release lane 在锁内还会逐项核验
  本次声明镜像的 ACR 全名与本地短名，缺失即补拉/retag（`release-staged-image-restored`），
  补拉失败则阻止 `compose up`（`release-staged-image-restore-failed`），因此持锁外的偶发
  误清不会把坏版本判为健康，只会让当次部署显式失败。

### 随发布下发 compose 与配置文件（`release_files_json`，可选·opt-in）

默认 `release_files_json: "[]"`：与没有这个输入时行为逐字节一致——compose 和配置文件
仍只存在于主机，部署不传输任何文件。需要让仓库里的 compose 与它 bind 的配置文件
（如 `nginx/nginx.conf`）随发布一起下发、一起回滚时才声明它：

```yaml
    with:
      # ...其余 input 照常...
      release_files_json: '["docker-compose.yml", "nginx/nginx.conf"]'
```

值为严格 JSON 数组，元素是仓库相对路径：字符集 `^[A-Za-z0-9._/-]+$`，禁止绝对路径、
反斜杠、`.` / `..` / 空分量、以 `-` 开头；runner 上源必须是普通文件（符号链接、目录、
缺失一律拒绝）。非空时**必须恰好包含一个 compose 文件**（basename ∈
`docker-compose.yml` / `docker-compose.yaml` / `compose.yml` / `compose.yaml`）。全部校验
在构建前由 `normalize_release.py`（`--files-json`）fail-loud，上限：单文件 ≤ 1 MiB、
合计 ≤ 4 MiB、最多 32 个（`MAX_FILE_COUNT`）——这是防把 runner 凭据目录打进发布包，
不是业务配额。

**路径 denylist，永不随发布下发**：任何 `*.env`（`.env` / `ops.env` / `.d3-release.env`
等——凭据由主机持有）；`docker-compose.override.yml` / `docker-compose.override.yaml` /
`compose.override.yml` / `compose.override.yaml`（主机专属，见下）；任一分量为 `.git` /
`.deploy-state` 的路径。声明这些路径在 normalize 与主机侧双侧被拒。

主机 override（`docker-compose.override.yml`）由**主机持有**：部署只检测它是否存在
（标记 `result=detected-untouched` / `absent`），写、删、chmod 一律禁止。仓库里的
override 与主机 override 同名不同义，denylist 保证前者永远进不了发布集。

**override 吸收不了插值差异**：Compose 对每个文件先逐文件插值、后合并——仓库
compose 里由主机提供值的变量（`${VAR}` / `${VAR:?}`，含 `env_file` 路径）必须在
主机 `.env`（部署经 `--env-file` 传入）里有值，override 只能覆盖插值后的结构
字段。首次接入的迁移步骤见[设计第 4 节](docs/design/release-config-unit.md)。

安装与回滚由随每次发布一并 scp 的主机函数库 `scripts/release_files.sh` 执行（与
`release_deploy.sh` 同一 nonce 路径下发；文件内容 tar 仅在声明非空时传输）：锁内逐文件
同目录 `mv` 原子替换后 `docker compose up -d`。**bind 了被替换文件的服务会被
`--force-recreate`**：容器按 inode 持有 bind 的旧文件，只换主机字节不重建容器会让容器
继续吃旧配置（正是本特性要修的假绿）；bind 关系检测失败 fail-loud，不做「检测不到就
当无 bind」的降级。

替换后按 manifest 记录的 SHA-256 读回 live 文件字节验证，日志标记可 grep（`result=`
取值封闭；mismatch 同时打 `::error::`）：

```
[release][config-verify] path=nginx/nginx.conf sha256=<64hex> result=ok
[release][config-verify] path=nginx/nginx.conf expected=<64hex> actual=<64hex> result=mismatch
[release][config-install] path=nginx/nginx.conf result=replaced|not-writable|symlink-refused
[release][config-override] path=docker-compose.override.yml result=detected-untouched|absent
[release][config-rollback] sha=<12hex> result=restored|skipped-no-file-records|missing-tar
```

fail-loud，但「不碰 live」只对改 live 之前的失败成立，按失败点分阶段：

- **staging 读回不一致**（解包后、改 live 前）：不碰主机文件，前向失败；有
  last-good 则走既有整组回滚。
- **安装被拒**（目标不可写 / 符号链接）：不写该文件，fail-loud
  （`result=not-writable` / `symlink-refused`）。
- **安装后 / 探针后读回不一致**：主机文件已被替换，整组回滚把配置文件与镜像
  一起装回旧版本，且不提升 last-good。
- 同一 SHA 重跑时，`last_good` 只说明这个 SHA 曾经成功过。skip-forward 还要先
  核对运行中的长期服务：镜像与本次渲染结果一致才跳过前向部署、只做对账；没有
  运行中容器，或容器还在跑别的镜像，就回落正常的 `compose up` 加探针（两条 lane
  同一条规则）。live 受管文件与 manifest 不符同样禁止 skip-forward。
- 本次发布已经把受管文件写到主机，而上一份 `last_good` manifest 缺少本次已写入主机的任一受管文件的 `file` 记录时，拒绝伪回滚并返回 `rc=4`（与镜像集变化的「需人工介入」相同）。旧 manifest 一条记录都没有、或只记了其中一部分（例如只有 `config/a.conf`，没有这次新纳管的 `docker-compose.yml`）都算：缺的那些路径没有可恢复的旧字节，不能拿已被覆盖的新文件去 `compose up` 旧镜像再报 healthy。上一份发布带齐了本次写入的每一个路径时，回滚仍恢复那些字节。本次发布没有安装任何受管文件时，文件侧仍是 `skipped-no-file-records`，只回滚镜像。

**主机前置**：声明文件的父目录必须对 `ssh_user` 可写（安装是同目录 `mv`，不 chmod、
不 sudo，不可写时 fail-loud 打 `result=not-writable`）。不满足就不要把该路径写进
`release_files_json`。

> ⚠️ **release 模板目前没有 canary**（普通模板的常驻 canary 是 url-parse-api；release
> lane 唯一使用者 `web_transcibe_translate` 钉 `@v2`，没有钉 `@main` 的观察位）。因此
> 本特性与 release lane 的一切新特性都必须 opt-in，且首次接入按
> [RUNBOOK 阶段 4](docs/RUNBOOK-go-live.md) 先临时钉 `@main` 真机验证，通过后再随版本
> 推广移 `@v2`，详见[设计第 7 节](docs/design/release-config-unit.md)。

## 调用方（每服务 ~10 行）

把 `examples/caller-workflow.yml` 放进服务仓 `.github/workflows/deploy.yml`；新仓按步骤接入见[业务仓自助接入 D3 指引](docs/ONBOARDING-self-service.md)。

```yaml
on:
  push:
    branches: [main]

jobs:
  ship:
    uses: zlxlabs/ci-templates/.github/workflows/build-deploy.yml@v2
    with:
      image_name: web-api
      host: <tailscale-ip>           # Tailscale 可达 IP/MagicDNS（runner 无 ~/.ssh/config，不能用别名 host-1）
      ssh_user: deploy
      deploy_dir: /srv/automation/web-api
      healthcheck_url: http://localhost:8001/healthz
      ci_templates_ref: v2
    secrets:                       # 6 个显式传，不用 inherit
      ACR_USERNAME: ${{ secrets.ACR_USERNAME }}
      ACR_PASSWORD: ${{ secrets.ACR_PASSWORD }}
      SSH_DEPLOY_KEY: ${{ secrets.SSH_DEPLOY_KEY }}
      KNOWN_HOSTS: ${{ secrets.KNOWN_HOSTS }}
      TS_AUTHKEY: ${{ secrets.TS_AUTHKEY }}             # runner 临时入 tailnet 连内网目标机
      CI_TEMPLATES_PAT: ${{ secrets.CI_TEMPLATES_PAT }} # 仓库已公开，当前版本此 secret 保留但未使用，传任意占位值即可
```

### 部署凭据使用 GitHub Environment（可选）

单镜像 caller 可在 `with:` 中传 `environment`，让模板唯一的 `build-deploy` job 绑定到对应的
GitHub Environment；不传或传空串都不绑定 Environment，保持原有行为。`build-deploy-release.yml`
不在本特性范围内。

```yaml
    with:
      environment: production
    secrets:  # secret 仍须由 caller 显式逐名传递，不能省略或改成 inherit
      ACR_USERNAME: ${{ secrets.ACR_USERNAME }}
      # ...其余显式 secret 同上...
```

caller 仍须显式传入每个 secret 名称；同名时，绑定的 Environment secret 值优先于 caller 传来的
secret 值。`environment` 是可选字符串，不会校验它是否非空：拼错名称时 GitHub 会自动创建一个
没有保护规则的空 Environment，因此**先在仓库设置中创建 Environment，并把部署分支限制为默认分支**，
再让 workflow 使用它。只把需要的部署凭据迁入 Environment；验证新路径后，才删除对应的仓级
secret 副本。`CI_TEMPLATES_PAT` 当前没有消费点，不必为本功能迁移。

推荐迁移顺序：预建并限制 Environment → 迁入凭据 → caller 加 `environment` 并验证默认分支部署
→ 确认凭据取值正确后删除仓级副本。不要先删除仓级凭据再验证。

### 触发条件与 `paths-ignore`（可选）

默认情况下，`main` 上的每次 push 都会触发部署，包括只改文档或账本的提交。是否配置
`paths-ignore` 取决于服务的取舍：文档改动频繁、每次重建对可用性有感知的服务，配置它通常
更划算；发版稀疏、优先追求「main HEAD == 线上运行 SHA」恒等的服务，保持现状更简单可靠。

配置后，线上 `GIT_SHA` 会落后于 `main HEAD`。排查「线上跑的是哪个 commit」时要多一步
推断；对账本身不受影响（下次部署的 expected SHA 仍是当时的 HEAD），但「看一眼 main
就知道线上是什么」的便利没了。需要时可在 caller 的 `on.push` 下采用这个保守模板：

```yaml
on:
  push:
    branches: [main]
    paths-ignore:
      - '**/*.md'
      - 'docs/**'
      - 'retro/**'
```

配 `paths-ignore` 时还要注意：

1. GitHub 的语义是「本次 push 的所有改动文件都匹配 ignore 才跳过」；混合了代码与文档的提交仍会正常部署。这点容易被误解成「带了文档就不部署」。
2. **不要 ignore `.github/workflows/**`**，否则调整部署参数后不会立即生效，会产生「我改了 host 怎么没变」的困惑。
3. 模式不要写宽（如 `**`），否则会静默跳过代码部署；失败方向是「以为部署了其实没有」，比多部署几次危险得多，只列举确定无副作用的路径。

> `host` 自 D3 激活起是 **Tailscale 可达地址**（IP/MagicDNS），不再是 `~/.ssh/config` 别名 ——
> GitHub runner 上没有用户的 ssh config，临时入 tailnet 后只能按 IP 连。别名 `host-1` 仍用于 registry 与人读。

## 本地网络 registry 拉取（self 模式默认开启）

D3 部署链路现状是「VM201 构建 → push 公网阿里云 ACR → 目标机从公网 ACR 拉取」，
2026-07-27/28 两天 4 次部署失败均由「目标机→ACR」这条公网链路超时导致（实测约
20% 失败率 + 偶发分钟级完全中断）。已在 VM201 上搭一个可写的本地网络 registry
（同网段拉取实测 0.458 秒），本仓支持把它接为部署的主拉取源，ACR 降级为异地存档
+ 拉取回退。

**默认语义（2026-12-03 起）**：`runner=self`（默认）的调用方**不再需要逐仓配置**——
`local_registry` input 留空时自动继承组织/仓库级 Variable `LOCAL_REGISTRY`，
全组织零配置启用本地 registry。`runner=hosted` 保持关闭（GitHub-hosted runner
够不到内网 registry）。变量值由组织管理员统一配置，本仓源码不写任何具体内网域名。

优先级（高 → 低）：
1. `local_registry` 显式传值（如 `local_registry: <local-registry-host>:5001`）→ 用它；
2. 显式传 `off` 或 `none` → 本次调用显式关闭（逃生口）；
3. 以上都没有且 `runner=self` → 继承 Variable `LOCAL_REGISTRY`（为空则等同关闭）；
4. `runner=hosted` → 关闭。

```yaml
    with:
      # ...其余 input 照常...
      local_registry: <local-registry-host>:5001   # 可省略：self 模式继承组织级 Variable
```

开启后：
- **构建阶段**双推:本地 registry(部署关键路径)+ ACR(异地存档 + 拉取回退)。本地
  registry 推送失败会打醒目 `::warning::` 并降级为纯 ACR；ACR 推送失败则始终致命，
  即使本地 registry 已成功也会让部署判红，避免静默丢失异地归档。
- **部署阶段**拉取时先试本地 registry(默认 2 次快速失败,基础延迟 1 秒,总预算
  ~3 秒——同网段链路真出问题大概率是"整个不可达",给它套 ACR 的 150 秒预算纯属
  浪费),不通就无缝回退到未改动的 ACR 拉取预算(`PULL_RETRIES`,默认 6 次、线性
  退避、累计 150 秒)。本地拉到的字节会 retag 成规范 `ACR_IMAGE:tag` 名字——
  `last_good_tag` / 回滚逻辑只认这个名字,不关心字节来自哪个 registry。这段
  「内网优先、ACR 兜底」只属于单镜像 lane；release lane 见上面的输入差表，
  目标机始终从 ACR 拉取，预算同样是默认 6 次、线性退避、累计 150 秒。
- 目标机若够不到那个内网 registry（tailnet 不通 / 域名解析不了），用
  `local_registry: off` 显式关掉这一条调用，或把 Variable 清空。

## 部署门禁（可选）

有的服务在跑不可打断任务（如录制、转写）时不希望被替换容器打断。开启后：
服务侧对一个锁文件持**共享锁**（表示"有任务在跑，别打断我"）；部署脚本替换容器前
对同一个文件申请**排他锁**——拿到即证明当前无任务在跑、且新任务也进不来，随即
完成 `compose up -d` + 探针 +（如需）回滚；等待超过预算仍拿不到锁，则本次**延期**：
旧容器原样保留，不做任何替换。

opt-in 用法，在 caller 的 `with:` 块加两个 input（不加则行为与现状完全一致）：

```yaml
    with:
      # ...其余 input 照常...
      busy_lock_file: /srv/automation/web-api/.deploy-state/busy.lock
      busy_lock_timeout: "600"   # 可选，默认 600s（10 分钟）
```

延期时 GitHub job 仍是**失败态**（标红，诚实反映"新 SHA 未上线"），但不再发通知——这是正常延期，Agent 从 GitHub run 处理即可。
新镜像已经推到 ACR（不可变 SHA tag），空闲后重跑该 workflow 即可补上线；重跑会从 ACR 拉取并复用已有的 SHA 成品，不再重新构建或重推该 tag。

> ⚠️ **上线顺序**：必须先让服务侧完成持锁实现并挂载好 `.deploy-state` 目录，
> 用现有 D3 流程验证过一次正常部署之后，再给 caller 打开 `busy_lock_file`。
> 顺序反了 = 锁文件没人持有 = 形同没有保护——部署脚本发现锁文件缺失时只会创建
> 它并打一条显著 `WARN`，**不会**拦住部署（warn-and-proceed，不 fail-closed）。

机制细节、锁文件挂载约定、退出码表、验收矩阵见
[`docs/design/d3-busy-lock-gate.md`](docs/design/d3-busy-lock-gate.md)。

### 延期后自动上线（`deferred_deploy`，可选·opt-in）

忙锁延期的默认出路是人工空闲后 re-run。caller 加开 `deferred_deploy` 后改为**主机自动
补上线**：延期时把「要部署这个版本」的意图（本次 run 的 env 白名单快照 + 本次实际执行
的部署脚本字节）持久化到目标主机 `~/.d3-converge/`，忙锁空闲后由主机侧收敛器
（systemd timer，2 分钟周期）自动重放同一段脚本字节完成上线。**GitHub job 结论仍是
failure**（rc=3 不变，诚实反映「新 SHA 未上线」）；与默认路径的差别是延期时多发一张
延期卡（级别见下表），且不需要手动 re-run。

opt-in 用法，在 caller 的 `with:` 块加一个 input（不加则行为与现状完全一致）：

```yaml
    with:
      # ...其余 input 照常...
      deferred_deploy: true
```

**主机前置（一次性，需要 root）**：目标主机必须先以 root 身份执行一次收敛器的安装与
timer enable，步骤见 [`scripts/converge/README.md`](scripts/converge/README.md)（unit
是 system 级，enable 需要 root；root 之后的收敛器工件更新随每次部署 run 自动下发，
无需 root）。未 enable 时意图只是躺在盘上、不会重放，延期通知会升级为 **P1**。

每个部署目录的意图文件也是「最新已接纳请求」记录：在线部署在持 busy lock、主机锁后、首次线上变更前写入 `status=admitted`，该记录不含重放载荷，收敛器将其视为终态。延期请求写入 `pending` 并携带脚本与环境快照。run 序号按 `(run_number, run_attempt)` 单调比较；已接纳 B 后手工重跑旧 run A 会被锁内 admission 拒绝（rc=6），不调用 compose、不改 `last_good_tag`，workflow 会提示改用新触发的 run。`rc=7` 表示 admission 状态未能可靠写入，部署同样不会开始，需修复主机状态后触发新 run。

**延期通知的级别**（按意图持久化结果与 timer 状态分流，未开启本开关的延期不发卡）：

| 意图标记 | timer 状态 | 级别 | 含义与处置 |
|---|---|---|---|
| `accepted` | active | **P2** | 意图已持久化，空闲后自动上线，无需手动 re-run |
| `accepted` | inactive / 未启用 | **P1** | timer 未启用，意图不会自动重放；按 converge README 用 root enable 一次 |
| `superseded` | —（不参与分流） | **P2** | 已有更新的部署意图排队，本次不会上线（被覆盖），re-run 本 run 无效 |
| `write-failed` 或标记缺失 | —（不参与分流） | **P1** | 意图持久化失败，自动收敛不会发生，需人工空闲后 re-run 或上机 |

**回执查询**（以部署用户在目标主机执行。意图 JSON 含通知 webhook，权限 `0600`，不要
把文件内容贴进工单或群）：

```bash
ls -l ~/.d3-converge/intents/          # 每个部署目录一个意图文件（<stem>.json）
cat ~/.d3-converge/intents/*.json      # pending→running→deployed/failed/interrupted；在线已接纳为 admitted
cat ~/.d3-converge/events.jsonl        # append-only 历史（accepted/admitted/superseded/deployed/…）
journalctl -u d3-converge.service      # 收敛器执行日志
```

人工放弃意图、interrupted 重置、caller workflow 文件重建导致 run_number 重置的处置
命令，见 RUNBOOK「[阶段 5：deferred_deploy 推广](docs/RUNBOOK-go-live.md)」；机制细节
（意图按 `(run_number, run_attempt)` 单调判定、脚本固化、锁模型）见
[`docs/design/deferred-deploy-converge.md`](docs/design/deferred-deploy-converge.md)。

带 migration/一次性 compose 服务的 caller 可在 `with:` 块加一行（两条 lane 均支持；不加则
行为与现状逐字节一致）：

```yaml
    with:
      # ...其余 input 照常...
      # oneshot_services: migrate   # 空格分隔；只在回滚跳过这些服务，forward 仍全量 up
```

### 部署退出码与处置

两条 lane 共用以下退出码语义。每次部署的生产状态和 on-call 处置以这张表为准：

回执回答的是「本次运行有没有改变生产上跑的东西，改成了什么」，不是「脚本退出码是多少」。
只有进入替换窗口后的 `do_deploy()` 终结路径才写回执；配置校验、锁参数/`flock` 错误、
忙锁 deferred、以及替换窗口前的预拉取失败都已知没有改变正在运行的容器，因此不写回执。
没有回执既不等于部署成功，也不等于部署失败；它的含义是「本次运行没有改变生产上跑的东西」，
具体原因看退出码。消费端不得把回执缺失读成任何一种部署结局。若 SSH 传输在远端结果回传前
以 `rc=255` 中断，远端是否执行仍按传输层不确定规则处理，不能把本地缺少 evidence 当成结论。

| 退出码 | 语义 | 回执 `outcome` | 生产状态 | on-call 处置 |
|---|---|---|---|---|
| `rc=0` | 新版本已上线、通过健康探针**且通过三段镜像对账** | `deployed`（已部署）或 `skipped_already_deployed`（已是 last-good） | 新版本，已验证在应答 | 无需动作 |
| `rc=1` | 新版本探针失败，**或**前向 pull/retag/compose up 失败；已回滚到 last_good，且**回滚后的同预算探针已通过** | `rolled_back` | `last_good` 且已验证 | 不需要紧急上机。前向失败触发时日志含 `rollback triggered by forward deploy failure` |
| `rc=3` | busy-lock 门禁超时，本次延期，未替换容器 | —（部署未进入回执终结路径） | 上一版本，完全未动 | 默认路径空闲后重跑；opt-in 且 `intent: accepted` 时由主机自动收敛，不要重跑 |
| `rc=4` | 新版本探针失败或前向部署失败之后：`rollback_safety=safe` 时已回滚但同预算探针未证实旧版应答（或回滚动作本身失败）；非 `safe` 时自动回滚未执行（守卫同时覆盖探针失败与前向失败） | `rollback_unhealthy`（safe）/ `rollback_skipped_<safety>`（非 safe） | safe：旧版是否应答未证实；非 safe：生产状态未证实 | safe：先确认生产是否应答；非 safe：确认生产状态并决定是否手动回滚 |
| `rc=5` | 探针已过、`last_good` 已推进、镜像对账失败 | `reconcile_failed` | 新版本在跑但身份未证明 | **立即上机核对**，不自动回滚，不要重跑 |
| `rc=6` | 已有更新身份接纳，本次旧 run 被 superseded | —（部署未开始） | 当前已接纳版本保持不变 | 不要 re-run 这个旧 run；触发新的 workflow run |
| `rc=7` | latest admission 未能可靠写入 | —（部署未开始） | 当前已接纳版本保持不变 | 修复 `~/.d3-converge` 写入 / 锁问题后触发新 run |
| `rc=130` | 收到 `INT` / `TERM` / `HUP`（仅 release lane 有此码） | —（仅 release lane 定义） | 发布可能被中断，状态需确认 | 立即确认远端状态 |
| `rc=255` | SSH 传输层失败 | —（远端脚本未必执行） | 未知；若远端已推进，不能据此假设未上线 | 重跑；若本 run 早前出过 `255`，存疑就上机确认 |
| 其他前向非零码 | pull/retag/compose 失败，且**没有**可回滚的 `prev_good`（≠ 本次 GIT_SHA） | `deploy_failed` | 未发生回滚，生产状态未证实 | 按失败处置并确认主机 |

`deploy_failed` 只在前向 pull/retag/compose 失败、并且没有可回滚的 `prev_good` 时出现。
有 `prev_good`（且不等于本次 GIT_SHA）时，单镜像 lane 走与探针失败同一套回滚：成功则
`rolled_back` / `rc=1`（日志含 `rollback triggered by forward deploy failure`），回滚失败或
回滚后探针失败则 `rollback_unhealthy` / `rc=4`。因此前向 compose 返回 `23` 且存在 last_good
时，回执不再是 `deploy_failed`。

`rollback_safety` 为 `unsafe` 或 `conditional` 时，`build-deploy.yml` 注入的守卫打在这道
共用回滚门上，探针失败与前向部署失败都会跳过自动回滚，结局是 `rollback_skipped_<safety>` /
`rc=4`，**不是** `deploy_failed` + 原 rc。`safe`（默认）不注入守卫，行为如上一段。

`rc=1` 的已回滚情形对 on-call 是同一条指引。

**情形一：已执行回滚，且回滚后的旧版本在同一探针预算内通过了探针。** 这是本次新增的证明
步骤；在此之前 `rc=1` 只证明回滚 compose 被执行过，并不证明旧版本真的在应答。单镜像 lane
里前向 pull/retag/compose up 失败、只要存在 `prev_good`，也走同一条路径。release lane 里
「新版本还没走到 `compose up -d` 就失败」（例如身份门禁不通过）**同样落进这一类**——只要
存在 `last_good_release`，脚本仍会执行一次旧版本的 `compose up -d` 并探针验证。
也就是说生产确实发生过一次 compose 行为（旧版本可能被重启），只是结果已被证明健康。

**情形二：本次运行从未执行过任何 `compose up -d`。** 只在没有 `last_good_release` 可回滚、
新版本又没走到替换那一步时出现（release lane 特有），此时生产真的一动没动。

两种情形下生产要么停在已验证的 `last_good`、要么根本没被碰过，都不需要紧急上机。
`rc=1` 与 `rc=4` 的处置严格互斥。

`rc=4` 的具体来源因 lane 略有不同。单镜像 lane 包括：无 `last_good_tag` 可回滚（含首次部署；`last_good` 已等于本次 SHA 时走
skip-forward 只对账，不再是 rc=4 来源）、回滚的 pull/compose 执行失败、回滚 compose 成功但回滚后探针仍失败、
以及 `rollback_safety` 非 `safe` 时守卫跳过自动回滚（探针失败与前向失败都算）。
release lane 包括：无 `last_good_release` 可回滚（refusing pseudo-rollback）、镜像集较上次发布已变化
而不支持回滚（rollback impossible）、回滚的 `deploy_group` 执行失败、回滚 compose 成功但
`probe_release` 仍失败。无论来源是哪一项，`rc=4` 都表示生产可能不可用，不能按「未上线、无需处理」理解。

对 `rollback_safety=safe` 的自动回滚路径，仍有前提：**本次发布必须已经实际执行过至少一次
`docker compose up -d`**（正向替换或回滚替换都算）。没碰过生产容器、又没有 `prev_good` 可回滚时
写 `deploy_failed` 并返回原 rc，不发 `rc=4` 紧急卡——那种误报会让这条唯一的强告警通道失去可信度。

`rollback_safety` 为 `unsafe`/`conditional` 时例外：守卫拒绝自动回滚，**故意**走 `rc=4` /
`rollback_skipped_<safety>`，即使前向步骤在 compose 之前就失败。因为回滚被跳过，生产状态未证实，
on-call 必须上机看，不能当成「未上线、无需处理」。

`rollback_safety=safe` 时，`rc=4` 与 `rc=130` 的优先级仍按是否替换过容器：已经替换过、又未能自证健康时返回 `4`，
因为生产状态的坏消息比「被中断」更需要人知道；而尚未替换过容器时收到信号，就老实返回 `130`。
通知仅用于生产状态未证实：单镜像 lane 的 `rc=4` 回滚健康未证与 `rc=5` 镜像身份未证分别发 P0；release lane 的回滚健康未证、Reconcile 失败，以及远端状态未证（远端 rc 缺失或不等于 `1`）发 P0。已健康回滚（`rc=1`）、构建等普通失败、`rc=3` 延期和 busy defer 不发通知，由 Agent 从 GitHub run 处理。

### 回滚前现场取证

回滚 compose 会永久销毁新版本容器的日志，因此脚本在**回滚之前**先把现场取下：`docker compose ps`、
容器尾部日志，以及探针每次尝试的 HTTP code 与 curl 退出码。这三段证据统一使用
`[deploy][evidence]` 前缀。

其中 `compose-ps` 与 `container-logs` 的**正文只落主机上的取证文件**：`STATE_DIR` 下
`evidence-<kind>-<sha|tag>-XXXXXX.log`，权限 `0600`（`mktemp` 在 `umask 077` 下创建，生来就是 0600），
同一类型只保留最近 20 份，其余自动清理。Actions 日志里只留路径、行数和退出码，不带正文——
远端脚本的 stdout 会被原样 print 进公开仓的 Actions 日志，而容器日志里可能有凭据或业务数据。
需要正文就上机读那个文件：

```
[deploy][evidence] container-logs file=/opt/demo/.deploy-state/evidence-container-logs-abc1234-Ab3dEf.log lines=100 rc=0
```

`probe-attempts` 仍直接打在日志里（只有 HTTP code 与 curl 退出码，没有正文）：

```
[deploy][evidence] probe-attempts: 000(curl=28),000(curl=28),000(curl=7)
```

证据用于判断回滚是否可能是误判：探针序列全为 `000` 说明连不上（很可能只是服务还没起来），而
`5xx` 说明服务活着但返回了坏结果。回滚前保留的这组信号，是 on-call 判断「刚才那次回滚是不是误判」
的关键信息。

### 探针预算与冷启动调参

**两条 lane 的默认值不同**，但现在都通过 workflow input 暴露前三项探针参数；caller 不传时，
单镜像 lane 吃 `build-deploy.yml` 的 input 默认值，release lane 吃与脚本默认值一致的 input 默认值。

| 参数 | 单镜像 lane（workflow input） | release lane（workflow input） |
|---|---:|---:|
| warmup | `10` 秒 | `5` 秒 |
| retries | `5` 次 | `5` 次 |
| interval | `3` 秒 | `3` 秒 |
| timeout（每次 curl） | `5` 秒 | `5` 秒 |

两条 lane 的 `warmup` input 默认值刻意不同：单镜像是 `10` 秒，release 是 `5` 秒；不要将前者
复制到 release lane。

最坏耗时不是 `warmup + retries×(timeout+interval)`——**最后一次尝试之后不再 sleep**，
所以 interval 只乘 `retries-1`。caller 覆盖 `healthcheck_warmup` / `healthcheck_retries` /
`healthcheck_interval` 后，公式中的对应值也随之变化；`healthcheck_timeout` 仍没有 input，保持
脚本默认的 `5` 秒：

```
单次探针最坏 = warmup + retries×timeout + (retries-1)×interval
单镜像 lane（默认） = 10 + 5×5 + 4×3 = 47 秒
release lane（默认） = 5 + N×(5×5 + 4×3) = 5 + 37N 秒   # N = probes_json 里的探针条数
             = 79 秒（N=2，即 README 上文推荐的 frontend + backend 两条）
```

release lane 的 N 个探针**共用一次 warmup、但各自跑满自己的重试预算**，所以探针数直接线性
放大总时间。最好的情况都是 warmup 结束后首探即过。

以上都是**单次探针**的预算，不是一次部署的总预算：回滚后的旧版本要**再独立跑一遍完整预算**
才可以返回 `rc=1`。所以一次「探针失败 → 回滚」的部署最坏花在探针上的时间是上面的两倍——
单镜像约 `47×2 = 94` 秒，release（N=2）约 `79×2 = 158` 秒，外加两次 `compose up -d`。
**设置 job timeout 时按这个两倍值估算**，否则可能在回滚探针还没跑完时就被 timeout 砍掉，
那时生产状态反而需要人工确认。

Python、Node 等冷启动较慢，或启动时还需连接外部依赖的服务，应显式调大预算；否则服务可能只是
尚未完成启动，就被判定为不健康并触发**误回滚**。但**能调什么按 lane 有硬性差别**：

- **单镜像 lane**：caller 可传 `healthcheck_warmup` / `healthcheck_retries` /
  `healthcheck_interval` 三项。**`healthcheck_timeout` 没有对应 input**，改不了
  （走脚本默认 5 秒）；照着写会在 `workflow_call` 处报 `Unexpected input`。
- **release lane**：caller 同样可传 `healthcheck_warmup` / `healthcheck_retries` /
  `healthcheck_interval` 三项，值会经 SSH 传给 `release_deploy.sh`；三个 input 默认分别为
  `5` / `5` / `3`，与脚本原有默认值一致。**`healthcheck_timeout` 没有对应 input**，仍走脚本
  默认 5 秒；照着写会在 `workflow_call` 处报 `Unexpected input`。
误回滚会在生产中连续做两次容器替换，可用性抖动是不回滚时的两倍。默认值本次刻意不改，因为静默
调大它会改变 50+ 个存量服务的部署行为；请服务方根据自己的启动时间显式调参。

### 部署后镜像事实对账（单镜像 lane）

`build-deploy.yml` 的健康探针通过后，`pull_and_deploy.sh` 仍持有 host flock，在同一
ssh 会话内对账三段事实：本次 `${GIT_SHA}` 镜像 tag 可 inspect、`<image_name>:latest`
与它拥有相同 image ID、以及 `docker compose ps -q --status running` **加上非 oneshot
服务过滤**后找到的至少一个运行容器通过 `docker inspect` 使用该 image ID。
三段中任一不成立，脚本以 **rc=5** 退出（与 rc=1 已回滚 / rc=3 deferred 区分），
workflow 判红并打印 expected / latest / running 的实际值；对账失败**不**自动回滚
（`last_good_tag` 已推进）。`rc=3` 延期、`rc=1` 已回滚和 `rc=4` 的部署不会执行对账。

### 部署后镜像事实对账（release lane）

`build-deploy-release.yml` 在原子发布探针通过、远端脚本已 promote `last_good_release`
之后，还会在同一目标机上做**两段** per-image 对账：manifest 里每个 declared image 的
`<image_name>:<D3_RELEASE_TAG>` 可 inspect 出 expected image ID，且至少一个**非 one-shot**
compose 服务的 running 容器通过 `docker inspect` 使用该 ID。release lane **刻意不使用**
`<image_name>:latest` 中间段——该 lane 全程只用不可变 SHA tag（见
`release_deploy.sh` 头部注释），对账也是 expected vs running 两段，不是单镜像 lane 的三段。

与远端 `compose config --images` **身份门禁**（`release_deploy.sh` 在 `compose up` 前校验
compose **声明**里每个 declared image 都解析为 `<name>:<tag>`）不同：对账 step 校验的是
**实际在跑的容器**用了哪些 image ID。身份门禁防「compose 文件还指着旧 tag 就 up」；
对账防「探针 200 但某个 long-running 容器仍是旧镜像」——两者防的不是同一件事。

`oneshot_services` 声明的一次性/迁移服务在取 running 容器时被排除（`compose ps -q
--status running` 只查非 one-shot 服务）；某个 declared image **仅**被 one-shot 服务引用时，
不要求有 running 容器，避免 migrate 容器已退出导致假红。

两条边界值得单独记住：

- **`oneshot_services` 覆盖全部 compose 服务时，对账 fail-loud 拒绝**，不会「全部 skip 然后
  报绿」——那样对账就成了一道恒返回通过的闸，恰好放过它要防的东西。这与回滚路径已有的
  `rollback refused: oneshot_services covers every compose service` 是同一条约束的两侧。
  注意探针可以打 compose 之外的网关（`normalize_release.py` 不要求 probe URL 对应 compose
  服务），所以「全部服务都是 one-shot 而部署仍然成功」是真实可达的形态，不是理论情形。
- **这个 input 同时决定回滚范围与对账 skip 范围，无法分开表达。** 把一个长期运行的服务误写
  进 `oneshot_services`，后果是回滚时不切换它、且对账不再要求它有 running 容器（会打
  `::notice::` 说明该镜像未被任何非 one-shot 服务引用）。声明前请确认那确实是跑完即退出的
  一次性服务。

任一需要 running 检查的 declared image 对不上，workflow 判红并打印该镜像的 expected /
running 全景；错误信息同时说明 `last_good_release` **已经**被推进到本次 SHA（promote 发生在
远端脚本内、早于本 step），且本 step 红**不会**触发自动回滚——需要人工上机确认。SSH 对账
连接只对传输层 `rc=255` 做有限重试。`busy_deferred`（rc=3）、`rc=1`/`rc=4` 部署失败和
传输耗尽不会执行对账。

部署通知经 `zlxlabs/gate` 的共用 action `.github/actions/notify@v2` 发送，按 webhook
主机名分派企业微信 markdown / 飞书卡。只在回滚健康未证、镜像 Reconcile 失败或 release 远端状态未证时发送；成功回执仍由 `notify_on_success` opt-in 控制，普通失败、部署延期与 busy defer 不发。读取调用方配置:
- `FEISHU_CI_WEBHOOK`（secret）: 通知 webhook 地址（名字沿旧约定，值可为企微或飞书机器人地址）。
- `FEISHU_CI_TITLE_PREFIX`（repo variable）: 标题前缀；未配置时默认 `[zlxlabs·CI]`。

这两个变量通常由 `zlxlabs/gate-hub` 的 `scripts/onboard-repo.sh` 按 `registry.yaml`
里的 `notify_category` 写入，避免个人 / fordeal / 合伙人项目的 CI 卡混到同一群。

## 门禁（pre-merge）在哪

本仓 PR 的 pre-merge 门禁是 `.github/workflows/gate.yml` 调用
**[`zlxlabs/gate`](https://github.com/zlxlabs/gate)** 的 gate v2（模型主审 +
`scripts/gate-quality`）；reusable workflow 本体仍在 gate 仓（org runner group 的
`restricted_to_workflows` 白名单只接受 **org 内仓库**的 workflow）。`ci.yml` 仍跑 pytest。

## 锁死的核心契约（来自 plan-eng-review）

| # | 契约 | 落点 |
|---|------|------|
| **A4** | secrets **显式声明，不 `inherit`** —— 只 6 个 secret 可见，最小权限 | `build-deploy.yml` `secrets:` 块 + `test_workflow_contract.py` |
| 爆炸半径 | 稳定 caller 钉 `@v2`；canary 先吃 `@main`，验证后手动推广 v2 | `examples/*` / [go-live runbook](docs/RUNBOOK-go-live.md) |
| **A3** | 每主机 **flock** 串行化 + GitHub **concurrency group** `deploy-<host>` | `pull_and_deploy.sh` + `build-deploy.yml` |
| **A3** | git SHA **不可变 image tag**；记录"上一个 good"；回滚不覆盖并发部署 | `push_to_acr.sh` / `pull_and_deploy.sh` |
| 上传边界 | SHA tag 首次缺失时才构建并推送；重跑先查 ACR，已存在则 pull 复用且不重建、不重推；存在性查询无法确认时直接失败。ACR `docker push` 最多 **5 分钟**（TERM 后 15 秒强杀）、最多 **3 次**、间隔 10 秒。部署机再将已验证的 SHA 本地 retag 为短名 `latest` 供 compose 使用 | `push_to_acr.sh` / `pull_and_deploy.sh` |
| **A3** | 健康探针真定义（endpoint/超时/重试/期望状态/warmup；判健康需 HTTP code 匹配且 curl rc=0），失败 → **自动回滚**；前向 pull/retag/compose up 失败且有 last_good 时走同一套回滚（日志 `rollback triggered by forward deploy failure`）；回滚本身同样受探针门约束，未通过则升级为 `rc=4`；`rollback_safety` 非 `safe` 时守卫跳过自动回滚 | `pull_and_deploy.sh` `health_probe()` / `rollback_to_prev_good()` |
| **A3** | 健康探针通过后仍需证明本次 SHA 已实际运行：expected SHA image → `latest` → running container image ID 三段对账（持 host 锁，失败 rc=5） | `pull_and_deploy.sh` 对账函数 + `build-deploy.yml` 薄壳 |
| **A3** | release lane 探针通过后仍需证明每个 long-running declared image 的 running 容器 image ID 与 `<name>:<sha>` 一致（两段，无 `latest`） | `build-deploy-release.yml` 镜像对账 step |
| **A1** | registry **JSON Schema** + 唯一性约束 + **只存 DSN 引用** → CI fail fast | `registry.schema.json` / `validate_registry.py` |

## registry.yaml 字段清单（D4/D5/D7 共用）

每服务一条，全部必填（校验器强制）：

| 字段 | 说明 | 约束 |
|------|------|------|
| `id` | 服务 id（kebab-case），即 ACR image 名 | **唯一**，`^[a-z0-9][a-z0-9-]*$` |
| `git_url` | 源码仓 URL | `http(s)://` 或 `git@` |
| `default_branch` | 默认分支 | 非空 |
| `host` | 部署主机（`~/.ssh/config` 别名） | 非空 |
| `deploy_dir` | 主机上绝对路径（含 compose） | 绝对路径；`(host, deploy_dir)` **唯一** |
| `port` | 对外端口 | 1–65535，**唯一** |
| `glitchtip_project` | GlitchTip 项目名 | 非空 |
| `sentry_dsn_secret` | DSN 的 **secret 名**（如 `SENTRY_DSN_FOO`） | `^[A-Z][A-Z0-9_]*$`，**绝不存 DSN 明文** |
| `monitor_slug` | GlitchTip cron monitor slug | **唯一**，kebab-case |
| `heartbeat_url_secret` | （cron 服务才需）GlitchTip Heartbeat check-in URL 的 **secret 名**（如 `ZLX_HEARTBEAT_URL_FOO`） | `^[A-Z][A-Z0-9_]*$`，**绝不存 URL 明文**；运行时经 `ZLX_HEARTBEAT_URL` 注入 |
| `tier` | 环境/爆炸半径分层（D7） | enum `dev`/`staging`/`prod` |
| `rollback_safety` | 回滚是否安全。`safe`（默认）允许自动回滚；`unsafe`/`conditional` 时 `build-deploy.yml` 注入守卫，探针失败与前向部署失败都跳过回滚，结局 `rollback_skipped_<safety>` / `rc=4` | enum `safe`/`unsafe`/`conditional` |
| `healthcheck_url` | （可选）覆盖默认探针 URL | — |

校验本地跑：

```bash
python scripts/validate_registry.py registry.yaml
```

CI 在 PR 时自动跑 —— 漏字段 / 重复 slug / 重复端口 / DSN 明文 一律 **fail fast**。

### 多镜像（release lane）服务怎么登记

registry 仍然**一服务一条**，schema 不变。`id` 的语义是「服务标识」（对多镜像
服务而言就是 compose 项目本身），**不是** ACR 镜像名——release lane 服务的镜像名
不来自 registry，而来自 caller 自己声明的 `images_json`（见
[`examples/release-caller-workflow.yml`](examples/release-caller-workflow.yml)），
一个服务对应多个镜像，例如 `<id>-backend` / `<id>-frontend`。这是上表
「`id` 即 ACR image 名」这条假设的**显式例外**：该假设只对单镜像（`build-deploy.yml`）
服务成立；`healthcheck_url` 同理不适用（release lane 的探针配置在 caller 的
`probes_json` 里，registry 不重复登记）。`deploy_dir` 仍指向该服务 compose 文件
所在目录，两条 lane 共用同一套 host/deploy_dir 唯一性约束。

## 测试

```bash
pip install pytest pyyaml jsonschema
python -m pytest -q
```

- `test_registry_schema.py` —— 8 个坏 fixture（缺字段/重复 id/port/slug/路径、DSN 明文、heartbeat 明文、坏 enum）全部报错；好 registry 通过。
- `test_pull_and_deploy.py` —— flock 并发串行化、不可变 SHA tag、探针失败自动回滚、前向 pull/compose 失败且有 last_good 时同样回滚、回滚后探针、`rc=4` 分流、回滚不提升坏 tag、本地 registry 快速路径 + 不可达时回退 ACR（docker/curl mock，无需真实守护进程）。
- `test_release_deploy.py` —— release lane 多镜像发布与整组回滚、回滚后探针、`rc=4` 分流（docker/curl mock，无需真实守护进程）。
- `test_push_to_acr.py` —— ACR SHA tag 只写一次、显式构建参数、存在性探测三态、工具链指纹、本地 registry 双推与 ACR 推送致命语义。
- `test_workflow_contract.py` —— workflow 只声明 6 个 secret、无 `inherit`、per-host concurrency、`local_registry` input 默认值与解析分支（self 继承组织级 Variable / off·none 禁用 / 换行拒绝）。
- `test_caller_examples.py` —— `examples/*.yml` 与真实接口对齐:6 secret、`ssh_user`、host 是 Tailscale IP、单镜像 caller 钉 `@v2` 且脚本 ref 同为 v2、canary 钉 `@main`。

## 端到端 / canary（需真实凭证与主机，未在本机执行）

`workflow_call` 本体 + 真机 SSH 部署属**集成**，本地无法纯单测。推荐流程：

1. 配 secrets（个人账号无 org secrets，每 repo 配一遍）：
   `DEPLOY_HOST_IP='<tailscale-ip>' scripts/set-fleet-secrets.sh <owner/repo> <ssh_key_path>`。
   `ACR_USERNAME` / `ACR_PASSWORD` 从 Infisical 项目 `shared-infra`（env `dev`，路径 `/ci-templates`）读取，不读本仓 `.env`。
   `<ssh_key_path>` 必填，必须是该服务/目标主机的专用部署私钥，禁止传个人通用私钥（例如 `~/.ssh/id_ed25519`）。`KNOWN_HOSTS` 由 `ssh-keyscan` 现扫。
   `CI_TEMPLATES_PAT` 模板已不消费，默认不写（caller 仍可传空占位；需要占位值时设环境变量 `CI_TEMPLATES_PAT`）。
   `TS_AUTHKEY` 只在 `runner: hosted` 时消费；默认 self 模式不写，hosted 应急设环境变量 `TS_AUTHKEY`。
2. 建一个低风险 canary 服务仓，用 `examples/canary-workflow.yml`（钉 `@main`）。
3. push → 观察 build→ACR→SSH 部署→探针→（人为让探针失败）→自动回滚。
4. 合并到 `main` 后先让 canary 实际部署验证；全绿后按 [go-live runbook](docs/RUNBOOK-go-live.md) 手动推广 v2。CI 全绿本身不等于推广完成。

> ⚠️ 真实 canary 会向生产主机 `host-1` 部署并推 ACR，属对外不可逆操作，需人工授权后执行。

## 版本与爆炸半径

稳定调用方的 `build-deploy.yml` 使用 `@v2`，并传 `ci_templates_ref: v2`；唯一 canary（url-parse-api）使用 `@main`，并传 `ci_templates_ref: main`。模板默认值随 workflow 版本对齐（#82）：`ci_templates_ref` 的默认值等于 workflow 所在 major（现为 `v2`），caller 漏传参数不再静默拿到旧版部署脚本；现有 caller 全部显式传参，默认值只兜新 caller。`@v2` 是会动的 tag：合并到 `main` 后先由 canary 实际部署验证，确认通过后再手动移动 `v2` 推广。完整推广节奏、回滚与历史记录以[部署 go-live runbook](docs/RUNBOOK-go-live.md)为唯一依据；不要逐仓改 caller 来推广版本。
