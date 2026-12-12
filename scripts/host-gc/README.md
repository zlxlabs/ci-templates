# d3-docker-image-gc：宿主机持锁水位 Docker 镜像回收

共享部署宿主机上，每次发布都会留下不可变 `git_sha` 镜像。这些镜像不会自己释放，根分区会随发布频率线性涨。本目录的 `docker-image-gc.sh` 是唯一允许的回收入口：它与 `release_deploy.sh` / `pull_and_deploy.sh` 互斥同一把宿主机锁 `/var/lock/fleet-deploy.lock`，拿不到锁就干净跳过，绝不拦住部署。

脚本不读不写 `.deploy-state/**`，也不访问远端 registry。部署脚本本身不做镜像清理。

## 清理策略

判定目标挂载点默认是 `docker info` 的 DockerRootDir 所在挂载点，取不到时退回 `/`。用 `GC_DISK_PATH` 覆盖。

- **拿不到锁**：`flock -w ${GC_LOCK_WAIT_SECONDS}`（默认 10 秒）失败后打印 `host-image-gc-skipped-lock-busy` 并以 0 退出。不调用任何 `docker` 清理命令。
- **持锁上限**：清理动作整段被 `timeout --kill-after=5s ${GC_HOLD_TIMEOUT_SECONDS}s`（默认 120 秒）包住。超时打印 `host-image-gc-timeout` 并非零退出，锁随进程退出释放。
- **常规档**（使用率 `< GC_EMERGENCY_DISK_PCT`，默认 85）：只删除「没有任何容器（含已退出）引用」且本机 `Metadata.LastTagTime` 早于 `GC_RETENTION_HOURS`（默认 72 小时）的镜像，按 image ID 执行 `docker image rm -f`，并清理构建缓存（`docker builder prune -f`）。`LastTagTime` 缺失、空或零值（`0001-01-01...`）的镜像保守保留。**不使用 `docker image prune --filter until=`**，因为它按 `Created` 计算，会误删老 SHA 重跑或回滚后重新打上的镜像。
- **紧急档**（使用率 `>= GC_EMERGENCY_DISK_PCT`）：仍在同一把锁内执行 `docker image prune -af` 与 `docker builder prune -f`。清理后仍 `>= GC_ALERT_DISK_PCT`（默认 85）则打印 `host-image-gc-disk-still-high` 并非零退出；非零退出仅记录进 systemd 单元状态与 journal，无自动告警联动，需人工通过 `systemctl --failed`、`systemctl status d3-docker-image-gc.service` 或 `journalctl -u d3-docker-image-gc.service` 查看。

数值参数非法（非正整数，或百分比不在 1–100）时打印 `host-image-gc-invalid-config` 并立即非零退出。

## 首次安装（需要 root 一次）

把 `__DEPLOY_USER__` 换成实际 `ssh_user`（部署用户，必须能调用 `docker`）。

```bash
# 在 ci-templates 仓根，以 root 执行一次
ssh_user=实际ssh用户
home=$(getent passwd "$ssh_user" | cut -d: -f6)
install -m 644 scripts/host-gc/systemd/d3-docker-image-gc.service /etc/systemd/system/d3-docker-image-gc.service
install -m 644 scripts/host-gc/systemd/d3-docker-image-gc.timer   /etc/systemd/system/d3-docker-image-gc.timer
sed -i -e "s/__DEPLOY_USER__/${ssh_user}/g" \
       -e "s#__GC_SH__#${home}/.d3-host-gc/bin/docker-image-gc.sh#" \
       /etc/systemd/system/d3-docker-image-gc.service
install -d -o "$ssh_user" -g "$ssh_user" -m 700 \
  "${home}/.d3-host-gc" \
  "${home}/.d3-host-gc/bin"
install -o "$ssh_user" -g "$ssh_user" -m 755 \
  scripts/host-gc/docker-image-gc.sh "${home}/.d3-host-gc/bin/docker-image-gc.sh"
systemctl daemon-reload
systemctl enable --now d3-docker-image-gc.timer
```

确认 timer 已挂上：

```bash
systemctl list-timers d3-docker-image-gc.timer
systemctl cat d3-docker-image-gc.service
```

`User=` 与 `ExecStart=` 必须指向同一部署用户。unit 是 system 级，enable 需要 root。timer 每 6 小时跑一次（`OnBootSec=15min`、`OnUnitActiveSec=6h`、`RandomizedDelaySec=10min`、`Persistent=true`），错开部署密集窗口。

## 替换旧 cron

旧的无锁 cron（部署用户 crontab 里调用 `ops/docker-prune.sh` 的那一行）既不持 `/var/lock/fleet-deploy.lock`，又用 `docker image prune --filter until=` 和水位到线后的无锁全量清理，会撞上并发部署与锁外 staging。启用本 timer 后立即删掉那一行，不要两者并存。

```bash
# old_user 是现在跑无锁 prune 的账号，不是安装本 timer 的 ssh_user 时也要查它
old_user=部署用户
crontab -l -u "$old_user"
# 删掉调用 ops/docker-prune.sh 的那一行后重装
crontab -e -u "$old_user"
# 确认不再有无锁 prune
crontab -l -u "$old_user" | grep -n docker-prune || echo "old cron gone"
```

## 手工验证

以部署用户：

```bash
# 空闲时跑一次：应打印 tier=normal 或 tier=emergency，并以 0 退出（水位仍高则非零且含 host-image-gc-disk-still-high）
systemctl start d3-docker-image-gc.service
systemctl status d3-docker-image-gc.service --no-pager
journalctl -u d3-docker-image-gc.service -n 80 --no-pager

# 锁被占时应跳过而不是等待部署结束
sudo -u "$ssh_user" flock -w 30 /var/lock/fleet-deploy.lock sleep 30 &
sudo -u "$ssh_user" GC_LOCK_WAIT_SECONDS=2 \
  "$home/.d3-host-gc/bin/docker-image-gc.sh"
# 期望：输出 host-image-gc-skipped-lock-busy，退出码 0
```

## 停用

```bash
systemctl disable --now d3-docker-image-gc.timer
systemctl daemon-reload
```

停用后宿主机不再自动回收镜像。不要改回无锁 cron 顶替。
