# 业务仓自助接入 D3

面向业务仓维护者与 agent。D3 是本仓提供的 GitHub Actions 部署模板；接入前先决定谁有权发布，再按步骤操作。以下命令在业务仓根目录执行；所有 `<...>` 都要替换为本仓实值，不要把密钥写进仓库。

### fordeal 上的业务仓

如果你接的是 fordeal 主机上的业务仓，先看已有试点：首批 7 个仓（token-stats、lark-provisioner、video-understand-api-cloud、key-proxy、AdCommentsPlatform、duola-api-proxy、MultiSearchSystem）已按本文接入，各自的参照 PR 见 [ci-templates#115 的进展评论](https://github.com/zlxlabs/ci-templates/issues/115#issuecomment-7309770297)。这批仓共用同一台目标主机、同一个 SSH 用户和同一把既有部署钥（经用户确认，不再逐仓生成新钥），所以第 3 步的 `DEPLOY_HOST_IP` 与私钥路径就沿用该评论记录的值。目标主机地址、SSH 用户名与部署钥文件名统一从该评论取，不写进本文、也不复制进业务仓文档。

## 1. 选部署 lane

- 一个自建镜像、一次部署：使用 `zlxlabs/ci-templates/.github/workflows/build-deploy.yml@v2`。
- 多个自建镜像，或多个服务必须在同一次原子发布中一起切换：使用 `build-deploy-release.yml@v2`。它没有 canary；不能把普通 lane 的 canary 能力当作 release lane 能力。
- 同一镜像构建结果要给两个服务/镜像名使用时，在 `images_json` 对应项设置相同的 `build_alias`，复用一次构建并拆成各自的发布名；同 alias 的 build context 和 Dockerfile 必须一致。

检查现有 compose 镜像与服务关系：

```sh
grep -nE '^[[:space:]]*image:' docker-compose.yml
```

判据：确定本次是单镜像还是必须原子切换的多镜像组；不能确定时先不要接入。

## 2. 定风险与发布触发

发布按风险分三档：高风险（共享基础设施、钱、鉴权或启动迁移）只允许用户手动触发；高频合并且重启有感的服务可用定时发布列车；轻量无状态服务可在主干全量验证通过后自动上线。系列 PR 在途时暂停自动部署。列车读取最近 20 次主干 push 验证中的最新成功 SHA；HEAD 未绿时会告警并可能部署较旧的绿版本。`last_good_tag` 只是部署记录，不是运行态健康证明；同 SHA 跳过不会重新对账。

以下是二档示例（试点时两个 `@v2` 和 `ci_templates_ref` 一起改为 `main`；推广前必须真机验证）。caller 必须具备 `actions: read`、`contents: read` 权限，验证 workflow 必须在 main 的 push 上运行。人工紧急强制发布会绕过 CI 检查，仅限用户手动触发。

```yaml
name: deploy-train
on:
  schedule:
    - cron: '0 */2 * * *'
  workflow_dispatch:
    inputs:
      force_deploy:
        type: boolean
        default: false
permissions:
  contents: read
  actions: read
concurrency:
  group: deploy-<service>
  cancel-in-progress: false
jobs:
  gate:
    uses: zlxlabs/ci-templates/.github/workflows/release-train-gate.yml@v2
    with:
      verify_workflow: ci.yml
      host: example.tailnet
      ssh_user: deploy
      deploy_dir: /srv/app
      ci_templates_ref: v2
      force_deploy: ${{ github.event_name == 'workflow_dispatch' && inputs.force_deploy || false }}
    secrets:
      SSH_DEPLOY_KEY: ${{ secrets.SSH_DEPLOY_KEY }}
      KNOWN_HOSTS: ${{ secrets.KNOWN_HOSTS }}
      TS_AUTHKEY: ${{ secrets.TS_AUTHKEY }}
  deploy:
    needs: gate
    if: ${{ needs.gate.outputs.should_deploy == 'true' }}
    uses: zlxlabs/ci-templates/.github/workflows/build-deploy.yml@v2
    with:
      deploy_sha: ${{ needs.gate.outputs.target_sha }}
      image_name: app
      host: example.tailnet
      ssh_user: deploy
      deploy_dir: /srv/app
      healthcheck_url: <http-health-url>
      ci_templates_ref: v2
    secrets:
      ACR_USERNAME: ${{ secrets.ACR_USERNAME }}
      ACR_PASSWORD: ${{ secrets.ACR_PASSWORD }}
      SSH_DEPLOY_KEY: ${{ secrets.SSH_DEPLOY_KEY }}
      KNOWN_HOSTS: ${{ secrets.KNOWN_HOSTS }}
      TS_AUTHKEY: ${{ secrets.TS_AUTHKEY }}
      CI_TEMPLATES_PAT: ${{ secrets.CI_TEMPLATES_PAT }}
```

满足以下任一项即为**高风险**：关键共享基础设施（例如全舰队凭据都经过的 key-proxy）；涉及资金或鉴权；启动时执行数据库迁移或改变表结构。其余低风险且无状态的内部服务可以 push 到默认分支自动部署。判断依据不明时按高风险处理。

低风险 caller：把 `main` 换成业务仓真实默认分支名（例如 `master`）；其余参数按第 4 步核实。

```yaml
name: deploy
on:
  push:
    branches: [main]
    # 可选 paths-ignore（见第 4 步）：只忽略确知不影响部署的路径，绝不能忽略 .github/**
  workflow_dispatch:  # 手动补发口：workflow 或参数调整后不必靠空提交触发
jobs:
  ship:
    uses: zlxlabs/ci-templates/.github/workflows/build-deploy.yml@v2
    with:
      image_name: <compose-image-name>
      host: <tailscale-ip-or-magicdns>
      ssh_user: deploy
      deploy_dir: <server-deploy-dir>
      healthcheck_url: <http-health-url>
      ci_templates_ref: v2
    secrets:
      ACR_USERNAME: ${{ secrets.ACR_USERNAME }}
      ACR_PASSWORD: ${{ secrets.ACR_PASSWORD }}
      SSH_DEPLOY_KEY: ${{ secrets.SSH_DEPLOY_KEY }}
      KNOWN_HOSTS: ${{ secrets.KNOWN_HOSTS }}
      TS_AUTHKEY: ${{ secrets.TS_AUTHKEY }}
      CI_TEMPLATES_PAT: ${{ secrets.CI_TEMPLATES_PAT }}
      # 可选：仓里没配也能跑，配了才发部署告警
      FEISHU_CI_WEBHOOK: ${{ secrets.FEISHU_CI_WEBHOOK }}
```

低风险片段同时保留 `workflow_dispatch`：合并 push 是默认通道，手动补发是备用通道，两者都走同一套部署与探针逻辑。

高风险 caller 必须只有手动触发；不要保留 `push`：

```yaml
name: deploy
on:
  workflow_dispatch:
jobs:
  ship:
    uses: zlxlabs/ci-templates/.github/workflows/build-deploy.yml@v2
    with:
      image_name: <compose-image-name>
      host: <tailscale-ip-or-magicdns>
      ssh_user: deploy
      deploy_dir: <server-deploy-dir>
      healthcheck_url: <http-health-url>
      ci_templates_ref: v2
    secrets:
      ACR_USERNAME: ${{ secrets.ACR_USERNAME }}
      ACR_PASSWORD: ${{ secrets.ACR_PASSWORD }}
      SSH_DEPLOY_KEY: ${{ secrets.SSH_DEPLOY_KEY }}
      KNOWN_HOSTS: ${{ secrets.KNOWN_HOSTS }}
      TS_AUTHKEY: ${{ secrets.TS_AUTHKEY }}
      CI_TEMPLATES_PAT: ${{ secrets.CI_TEMPLATES_PAT }}
      # 可选：仓里没配也能跑，配了才发部署告警
      FEISHU_CI_WEBHOOK: ${{ secrets.FEISHU_CI_WEBHOOK }}
```

在该业务仓 `AGENTS.md` 明确写：**部署只能由用户触发；agent 不得自行触发 workflow_dispatch**。只有用户本人点 GitHub Actions 的 Run workflow，或用户在当前会话明确指示，才可以发布。不要用 GitHub Environment 的 required reviewers 替代这条规则：zlxlabs 是 Free 组织，私有仓 required reviewers 因套餐限制无法配置（API 返回 422）；升级 Team 后可用 Environment required reviewers 作为额外审批闸，但仍应保留仓内角色约定。

检查触发器并按风险判据验收（PyYAML 会把 `on` 读到布尔键 `True`，所以取 `on` 失败时回退 `True`；不要去装 yq）：

```sh
python3 -c "import yaml;d=yaml.safe_load(open('.github/workflows/deploy.yml'));print(d.get('on', d.get(True)))"
```

判据：低风险同时出现默认分支 `push` 和 `workflow_dispatch`；高风险只出现 `workflow_dispatch`、没有 `push`，且 `AGENTS.md` 有用户触发限制。

## 3. 配置 secrets

在 ci-templates 仓库根目录按其脚本用法为目标仓设置舰队 secrets：

```sh
DEPLOY_HOST_IP='<tailscale-ip>' scripts/set-fleet-secrets.sh <owner/repo> <ssh_key_path>
```

`DEPLOY_HOST_IP` 必须是 runner 可达的 Tailscale IP/MagicDNS；第二参数 `<ssh_key_path>` 必填，必须是该服务/目标主机的专用部署私钥路径，禁止传个人通用私钥（例如 `~/.ssh/id_ed25519`）。执行前核对目标仓与 host；完成后在业务仓 Settings → Secrets and variables → Actions 确认所需 secret 值已配置（只确认非空，不打印值）。自托管 runner 不需要 `TS_AUTHKEY` / `CI_TEMPLATES_PAT`，但 caller 仍须照常映射这两个 secret，因为 reusable workflow 的 secrets 接口要求显式传入。六个必需 secret（`ACR_USERNAME`、`ACR_PASSWORD`、`SSH_DEPLOY_KEY`、`KNOWN_HOSTS`、`TS_AUTHKEY`、`CI_TEMPLATES_PAT`）逐个映射，外加可选的 `FEISHU_CI_WEBHOOK`（`required: false`：仓里没配也能部署，配了才发部署告警，取不到值时通知层打 warning 后跳过）。不使用 `secrets: inherit`。

## 4. 核对 caller 与 compose

1. `on.push.branches` 必须写该仓默认分支，先核对：
   ```sh
   git remote show origin | grep 'HEAD branch'
   ```
2. `image_name` 必须等于服务器 compose 中服务 `image` 去掉 `:latest` 后的名字。查看 compose：
   ```sh
   grep -nE '^[[:space:]]*image:' docker-compose.yml
   ```
   例如 `image: myapp:latest` 对应 `image_name: myapp`；不能猜名。
3. `deploy_dir` 以运行中容器的 Compose 标签为准，在服务器执行：
   ```sh
   docker inspect --format '{{ index .Config.Labels "com.docker.compose.project.working_dir" }}' <container>
   ```
   将输出的目录作为 `deploy_dir`，不要按仓库名推断。
4. 主机 compose 文件名必须是 `docker-compose.yml`。在部署目录验证：
   ```sh
   test -f <deploy_dir>/docker-compose.yml && echo compose-ok
   ```
5. 可选 `paths-ignore` 只忽略确知不影响部署的路径；不要忽略 `.github/**`，否则 caller 参数更改可能不触发部署。核对：
   ```sh
   grep -nA12 'paths-ignore' .github/workflows/deploy.yml
   ```
   没有配置时该 grep 无命中是正常的；若配置，确认列表中没有 `.github/**`，也没有宽泛的 `**`。

## 5. 退役手工部署通道

迁移前先查明 `docker/deploy_targets.json` 的所有消费者，不要直接删除：

```sh
rg -n 'deploy_targets\.json|deploy_targets' . --glob '!docker/deploy_targets.json'
```

逐项检查命中的脚本和测试。若脚本读取它，把部署目录改成脚本内常量默认值，例如 `DEPLOY_DIR="${DEPLOY_DIR:-/srv/example}"`，并同步清理相关手工通道调用；测试也应改为验证新的事实。完成判据：`rg` 再次检查后没有遗留生产脚本读取；确认所需测试仍覆盖路径后，才删除 JSON 文件。不要因为检索无命中而跳过人工核实命令和测试。

## 6. 首发前清单（逐项完成）

- [ ] 对比当前生产 `GIT_SHA` 到业务仓默认分支 HEAD 之间的 schema 变更与必需环境变量变更；逐项确认数据库兼容、环境值已备齐。不要让首发同时承担未审查的迁移。
- [ ] 在生产主机给当前运行镜像建立保留快照，记录镜像 ID 并打标签：
  ```sh
  docker tag <running-image-id> <image>:pre-d3-<sha12>
  ```
  判据：`docker image inspect <image>:pre-d3-<sha12>` 成功。
- [ ] 备份 `.env`、`ops.env`、`docker-compose.yml` 到受控备份位置（权限保持私有，不打印内容）。若有 SQLite 数据库，在应用一致性允许的维护窗口执行：
  ```sh
  sqlite3 <database.sqlite> '.backup <backup.sqlite>'
  ```
  判据：备份文件存在且非空；不要用普通文件复制替代在线 SQLite `.backup`。
- [ ] 预置回滚基线。运行镜像的 ACR RepoDigest 可取：
  ```sh
  docker image inspect --format '{{range .RepoDigests}}{{println .}}{{end}}' <running-image-id>
  ```
  把当前运行版本的裸 SHA 写入 `<deploy_dir>/.deploy-state/last_good_tag`（该字段是 SHA tag），把 ACR RepoDigest 写入 `last_good_digest`；两者分别对应版本与不可变镜像身份，不能把 digest 字符串误写成 SHA tag。确认目录及文件权限正确，并回读非空。未预置基线时首发探针失败只能报 `rc=4`，没有已知版本可回滚（见 [#117](https://github.com/zlxlabs/ci-templates/issues/117)）。
- [ ] 核实服务冷启动耗时。默认探针窗口约 25 秒（warmup 10 秒 + 5 次探测、每次约 3 秒）；超过窗口的服务应在 caller 明确放宽 warmup/重试参数后再首发，不能把冷启动误判成版本故障。

## 7. 系列 PR 在途处理

如果业务仓有互相依赖的系列 PR 尚未合并，先不接入 D3；或者临时把 caller 改为只保留 `workflow_dispatch`，并确保只有用户本人触发。等系列 PR 全部合入、检查默认分支与生产差异后，再按风险等级恢复自动 push（仅低风险）。判据：`gh pr list --state open` 确认该系列已合并或明确处于人工触发模式；不得让中间态自动发布。

## 8. 首发与验收

只有低风险可以由合并 push 自动首发；高风险须由用户手动点 Run workflow 或明确指示。首发后逐项验收：

- [ ] GitHub Actions deploy run 为绿：`gh run list --workflow deploy.yml --limit 5`。
- [ ] 取本次合并 SHA，在服务器查运行容器的 `GIT_SHA`，只输出这一行，绝不打印完整 Env（其中可能有凭据）：
  ```sh
  docker inspect --format '{{range .Config.Env}}{{println .}}{{end}}' <container> | grep '^GIT_SHA='
  ```
  判据：输出值等于业务仓合并 SHA。
- [ ] 从能访问服务的主机验证健康端点返回 200：
  ```sh
  curl -fsS -o /dev/null -w '%{http_code}\n' <healthcheck_url>
  ```
- [ ] 在服务器确认 `<deploy_dir>/.deploy-state/last_good_tag` 已更新为本次 SHA：
  ```sh
  cat <deploy_dir>/.deploy-state/last_good_tag
  ```

## 9. 常见失败对照

| 现象 | 常见原因 / 下一步 |
|---|---|
| `rc=4`，首发失败 | 没有可用 last-good 基线；先停止重复发布，核对 `last_good_tag`、`last_good_digest` 与快照，再由用户决定恢复。无基线时不能自动回滚。 |
| 探针 HTTP `000` 或 `curl=56` | 常见为服务仍在冷启动或连接被关闭；查看服务启动耗时与健康日志，按实际启动时间放宽探针窗口后再由有权者重试。 |
| deploy run 排队 | 检查 GitHub Actions 同 host 的并发部署是否仍在运行；等前一 run 完成并核实生产状态，不要并发手工部署。 |
| 镜像与 compose 不一致、对账失败 | `image_name`、compose `image`、服务容器标签不匹配；核对第 4 步并修正 caller，不要把失败当作已发布。 |

所有步骤完成后，记录 workflow run、合并 SHA、健康检查结果和 last-good 状态；不要记录 secret 值。
