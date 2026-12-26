# 运行与验收工具

本项目只有管理员和普通用户。兑换码和邀请码由管理员直接完整查看、复制；不增加员工权限、验证器或额外查看步骤。不启用周期备份。

## 只读站外健康检查

站点和发送质量分别监测。检查经过香港桥接，只读取公开状态，不触发发送。GitHub 上的两项定时检查共用仓库变量 `DYFIRE_MONITOR_ENABLED=true`，按 15 分钟计划错开执行，实际开始时间受队列影响。

| 工作流 | 手动验收命令 | 检查内容 |
|---|---|---|
| Public availability | `python scripts/check_availability.py --scope site` | 网站就绪、执行心跳和版本接口 |
| Delivery quality | `python scripts/check_availability.py --scope delivery` | `/health/delivery` 的发送确认质量 |

直接运行 `python scripts/check_availability.py` 仍会严格检查全部端点。手动验收和手动触发的工作流始终报告当前故障，任何一项异常都返回退出码 1。定时检查保留每一项的 HTTP 状态和摘要。新异常首次触发失败，持续异常显示警告，恢复会写一条恢复通知。定时任务成功只表示本轮没有新增异常，当前状态请看运行摘要。GitHub 的站外推送取决于个人通知设置。Actions 缓存仅保存检查项和未结束的异常类型，缓存丢失时会再次提醒。不要将同一份状态文件用于不同检查范围。

发送质量接口明确返回 `503 degraded` 表示近期任务确认异常。超时、无效响应和网关错误单独记为接口不可用，不清除已有告警。最近 5 分钟的记录留给延迟核对。样本不足 5 条时保留原就绪响应并增加 `X-Dyfire-Delivery: observing`，不确认恢复。管理员站内提醒按异常发生和恢复各生成一次，使用监控历史库保存状态，每分钟评估一次。升级时需要同时更新 Web、监控、执行和认证服务。已提交但没有可靠回执的记录保持待核实，系统不会因此补发。

也可以在独立的 Linux 监控主机上安装五分钟检查。只需 Python 3、系统证书和 systemd。服务使用临时用户，无需复制生产配置。先从项目根目录执行以下命令。

```sh
sudo install -D -m 0644 scripts/check_availability.py /opt/dyfire-monitor/check_availability.py
sudo install -m 0644 deploy/dyfire-availability.service deploy/dyfire-availability.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl start dyfire-availability.service
sudo journalctl -u dyfire-availability.service -n 25
sudo systemctl enable --now dyfire-availability.timer
```

定时服务将异常状态保存在 `/var/lib/dyfire-monitor/checks.json`，仅新增异常返回退出码 1。日志中 `opened`、`active` 和 `closed` 分别表示新增、所有持续中和本次已恢复的异常。启用站外提醒时，可把这些状态变化接入已有告警渠道。停用时运行 `sudo systemctl disable --now dyfire-availability.timer`。

## 发布与验收

- 在已审查的干净主分支检出中先提交相应的 `docs/release-X.Y.Z.md`。本机运行 `python -m scripts.publish patch` 只预览。确认发布后才用 `python -m scripts.publish patch --execute`，它会更新版本、推送主分支、等待确切提交通过构建和清单签名验证，再推送标签并等待正式 Release，最后由本机同步至 CNB。不会登录生产服务器。需要支持 `gh attestation verify --source-digest` 的 GitHub CLI。
- 中途失败先确认已提交的版本和远端标签。版本已更新时用 `current` 继续，避免多加一个补丁版本。旧版无签名的候选清单不适用。仅需补同步已发布版本时，先核实最新 Release，再按已有 CNB 流程操作。
- 运行环境维护单独进行。用 `python -m scripts.runtime_review RUN_ID` 核对成功的主分支构建和输入指纹。加 `--apply` 才更新本地锁文件，仍需重新验证和审查。
- 完整升级后核实当前运行版本和服务摘要，查看四个公网检查结果。发送质量按计划时间计算，忽略最近 5 分钟。近 24 小时至少 5 条，待核实至少 3 条且占四分之一以上，或失败占一半以上时告警。当前版本最近 5 条中至少 3 条未取得确认也会告警。样本不足时健康端点不触发告警，管理员面板显示观察进度。
- 只核对自然到期的结果。若新版异常集中，暂停扩大使用范围，保留本次数据库与在途任务记录，核实前一版本兼容性后按更新器回滚流程恢复应用。不要把升级前的数据库覆盖到已有新发送记录的库上。

## 浏览器回收测量

`python scripts/browser_capacity.py --slots 2 --rounds 2` 使用真实 Chromium、假 Cookie、本地 DOM 和截图，并拦截全部网络。部署镜像不默认包含运维脚本，可从检出的同版本源码在隔离容器中挂载运行。禁止挂载生产数据或凭据，容器使用 `--network none`。

2026-11-07 成都测量：1 CPU / 768 MiB 限额隔离容器，两个浏览器、两轮操作；各轮约 0.266–0.296 秒；开启时 12 个浏览器进程，关闭后 0；重开仍可读取假 Cookie。RSS 加总为 790668 KiB，会重复计算共享页，不能当作容器实际物理内存。此实验验证回收/恢复，**不证明真实抖音账号容量或发送吞吐**。

## 密钥轮换

`python -m spark_console.key_rotation --database SOURCE --old-key OLD --new-key NEW --output NEW_DIRECTORY` 仅生成新目录的数据库副本与校验报告，覆盖账号、邮件、邀请码和兑换码密文。不会覆盖运行库或自动启用新密钥。新旧密钥文件应由管理员单独妥善保存，不打印内容；不能把旧库配上新密钥直接启动。

更换时需要先停止写入、确认没有发送中的任务，核对输出数据库完整性、外键、报告的 key id 和已有资料解密。尚未使用的重置码/邮件验证码因 HMAC 换钥而失效，需要重新申请。切换操作必须同时更换数据库和密钥，并保留配套恢复点；本批部署不轮换生产密钥。

## 更新恢复点

`python deploy/snapshot_inventory.py --verify` 默认只读，列出已有恢复点、大小及清单验证结果。旧副本没有 manifest 时保留为 legacy；新副本检查 DB/WAL 的哈希和数据库完整性。只有显式 `--apply` 才按预算删除候选项；没有后台自动清理。

## 仍需实际条件的验收

苹果/安卓实体键盘、读屏和系统返回；真实抖音挑战与同设备扫码；真实抖音混合负载；SMTP 实际送达。上述验证不能由桌面模拟宽度、假 SMTP、隔离 DOM 或截图替代。自检不会发送消息；不确定的已提交消息只有精确原回执证据才能转为成功，否则保留待核实，不重发。
