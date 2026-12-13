# 服务器更新

标准目录为 `/opt/dyfire`，Compose 项目名为 `douyin-spark-console`（沿用线上项目名）。更新器只操作这个标准部署目录。

## 启用条件

1. 首次部署使用经过验证的完整摘要。支持 `docker.cnb.cool/chichi-ai/dyfire@sha256:...` 和 `ghcr.io/dh666i/dyfire@sha256:...`，Web 与 Browser 各有独立摘要。
2. `installed.json` 记录实际部署的 `version`、数据兼容 `schema`（目前为 1）、`image`；组件发行还记录 `components.web/browser` 与 `compatibility`。新 Release 清单的 `schema: 2` 是保护旧更新器的清单版本，新更新器会把 `compatibility.database` 规范化为安装记录的 `schema`。不得填写尚未部署的镜像。
3. CNB 的公开更新清单和镜像可匿名读取。需要在 CNB 故障时使用私有 GHCR 或回滚到未同步的旧版本时，可保留宿主机的 GHCR 只读登录。可选的 GitHub API 只读令牌放在 `secrets/github.read.token`，root 所有、0600 权限。
4. 每个可更新发行版使用 `vX.Y.Z` 标签。main 同一提交的质量门禁、两类候选容器验收和安全扫描通过后，标签工作流直接提升已验证摘要并发布 Release，不重新构建。发行说明包含 `dyfire-manifest` JSON 注释，记录与镜像实际一致的版本、组件摘要及兼容协议。草稿和预发行版永不参与自动更新。
5. 复制 `dyfire-updater.service` 到 systemd 服务目录并启用。没有完成上述配置，网页保持“更新服务暂未连接”。

## 同步正式版到 CNB

GitHub Actions 通过验证并发布正式版后，在已登录 GitHub CLI 和 CNB CLI 的维护电脑上，从项目根目录运行一次：

```powershell
python -m scripts.cnb_sync
```

- 使用 Git、Python、Node.js、npm 和 `gh`。首次授权或授权过期时，可运行 `npx --yes @cnbcool/cnb-cli@1.25.39 login --host cnb.cool`。无需在服务器或 GitHub 设置 CNB 个人令牌。
- 命令核对最新正式版、标签与原始 `release-candidate` 构建记录。请在构建记录保留期内完成首次同步。只推送 GitHub 上已有的 main 与本次标签，遇到历史分叉或镜像标签冲突即停止。
- GitHub 仅导出正式版的两份运行清单、镜像配置和 CNB 缺少的压缩层。本机核对后上传一天有效的中转包。CNB 使用本次流水线的授权导入，镜像标签为 `web-X.Y.Z` 和 `browser-X.Y.Z`。
- 两个组件的摘要经匿名校验后，发布 [dyfire-releases.json](https://cnb.cool/chichi-ai/dyfire/-/releases/latest/download/dyfire-releases.json)。相同版本可以重复运行，已就绪的镜像会跳过传输。同步与安装分开，安装仍从后台「检查更新」进入。
- 新版宿主更新器请一并安装 `deploy/cnb.py`、`deploy/image_pull.py`、`deploy/updater.py` 和原有更新模块。安装后重启 `dyfire-updater`。无需为切换下载源重建业务容器。

## 更新过程

更新过程：从固定仓库读取版本 → 校验版本与数据结构 → 检查扫码/发送及空间 → 从运行中的 Web 容器解析 `/data` 主机绑定目录 → 下载固定镜像 → 停止写入服务 → 生成部署前快照 → 启动新版本 → 校验健康与实际版本。镜像拉取最多等待 1 小时，停止/启动服务等本机操作最多等待 10 分钟。失败恢复旧镜像。不会自动恢复旧数据库，避免回滚执行记录后重复发送。完整更新和回滚都会在下载前、停止服务前检查活跃发送与扫码会话；发现任一操作进行中就拒绝切换，不中断现有抖音登录态或消息任务。

管理员也可以选择 Web-only 更新：只拉取并重建 `spark-web` 容器，保留 `spark-auth`、`spark-worker` 和 `spark-monitor` 的进程与镜像不变。此模式只适用于兼容的前端/API 改动；需要更新执行服务的版本使用完整更新。Web-only 版本记录在 `web-installed.json`，不覆盖完整服务的 `installed.json`。启用 [Web 切换](../docs/web-handoff.md) 后，临时候选先通过健康与版本检查再接流量；整个过程不在服务器构建镜像。

仅相同 schema 的版本可以自动更新。包含不兼容迁移的版本必须另行制定迁移方案；此机制不承诺任意版本之间回滚。

更新请求目录由应用写入，其余更新状态及部署目录由主机拥有。网页仅允许管理员提交 check/install，检查 CSRF，已有请求不会重复排队。默认不会自动安装或启用周期性宿主机备份；正式更新仍会在切换前保存可回退快照。

## 邮件与数据维护

`sudo python3 deploy/install-maintenance.py` 默认只列出安装动作；带 `--apply`
安装一分钟一次的邮件消费者和每日有界记录清理。使用运行中的 Web 镜像，不新增
第五个容器，不创建周期备份。SMTP 未配置时不会发送任何邮件。

管理员邮件页显示消费者心跳、队列数量和最久等待时间。未连接消费者时不接受
验证/密码找回邮件请求。SMTP 接受与收件箱送达不是同一事实；结果不确定不重发。

快照只在正式更新前创建，跳过数据目录中的 backups/snapshots，避免复制套娃。
`python3 deploy/snapshot_inventory.py` 只读盘点并给出超预算的旧副本候选；
默认保留至少最近 5 份、14 天内的副本，2 GiB 是预算而非强制删除上限。
只有单独带 `--apply` 才会清理，不由 timer 自动调用，不会删除当前已有恢复点。

更新器 systemd 收紧文件写入范围、资源和凭据权限，但访问 Docker 仍接近 root
权限；这些防护不能替代宿主机隔离。Web 仅有请求目录写权限；monitor 不挂载
密钥或更新请求，auth/worker 只挂载抖音资料密钥。

## 备份清单和校验

`backup-db` 只有在 SQLite 在线备份成功、完整性和外键检查通过后，才会把数据库
和同名 `.db.manifest.json` 清单原子提交到 `data/backups`。清单包含格式版本、文件
大小、SHA-256、schema 版本和 SQLite 检查结果，不包含 Cookie 或用户数据。清单缺失、
被改动、孤立或对应数据库损坏，都不能算作可恢复备份。可单独核验一个备份或整个
目录：

```bash
cd /opt/dyfire
python3 -m spark_console.cli verify-backup data/backups/spark-20261001T120000000000Z.db
python3 -m spark_console.cli verify-backups data/backups
```

`verify-backups` 返回非零表示至少一个备份、清单或孤立清单不可信；该命令只读，
不会删除文件、写入数据库或停止服务。历史旧文件缺少清单时，可用
`verify-backup --allow-legacy` 做 SQLite 检查和迁移盘点，但结果会明确标记
`manifest.verified=false`，不可作为正式恢复点。恢复演练仍应使用下文的
`deploy/recovery_drill.py`，并在演练前先通过清单校验。

## 反向代理安全配置

在 `.env.console` 中设置 `SPARK_TRUSTED_PROXY_CIDRS` 为应用容器看到的直接反向代理 IP/CIDR，多个值用逗号分隔；不要填公网客户端网段，也不要使用 `0.0.0.0/0`。留空时应用完全忽略 `X-Forwarded-For` 和 `X-Forwarded-Proto`。反向代理必须先清理客户端携带的同名请求头，再追加它自己计算的值，并将 HTTPS 终止状态写入 `X-Forwarded-Proto`。

应用只会对直连 HTTPS 或已信任代理报告的 HTTPS 响应发送 HSTS。确认所有子域名都支持 HTTPS 后，才设置 `SPARK_HSTS_INCLUDE_SUBDOMAINS=true`；默认关闭该选项以免误锁定尚未迁移的子域名。

安装 `dyfire-updater.service` 后，让 `/opt/dyfire/updates` 同时作为 Web 容器的只读状态目录和请求目录的宿主路径。完整更新前会检查正在运行的容器确实把 `/opt/dyfire` 下的数据目录绑定到 `/data`，避免误用旧卷路径。

## 恢复演练

备份文件不能只看文件存在或 SQLite 的单次完整性检查。可以在不接触线上数据库的情况下运行隔离恢复演练：

```bash
cd /opt/dyfire
python3 deploy/recovery_drill.py \
  data/backups/spark-20261001T120000000000Z.db \
  --cookie-key secrets/cookie.key
```

命令以只读方式打开源备份，在临时目录创建全新副本，然后验证表集合、逐表内容指纹、SQLite 完整性、外键和 schema migration。提供 `--cookie-key` 后还会逐个验证现有账号 Cookie 可以解密；报告只包含数量和哈希，不输出 Cookie。默认副本在命令结束时删除；需要人工抽查时显式指定一个全新的 `--output` 路径：

```bash
python3 deploy/recovery_drill.py \
  data/backups/spark-20261001T120000000000Z.db \
  --cookie-key secrets/cookie.key \
  --output /var/tmp/dyfire-recovery-check/restored.db
```

演练不会停止服务、写入源备份、覆盖 `/opt/dyfire/data/spark.db` 或自动回放任务。生产更新失败时更新器只恢复镜像并保留新的执行记录，这是为了避免恢复旧数据库造成重复发送；数据库恢复必须先在隔离目录完成本演练，再按人工审批和 RPO/RTO 流程执行。

更新器的 Docker 客户端凭据独立保存在 `secrets/docker/config.json`（root、0600），
配合 `ProtectHome=true` 无需读取整个 root 主目录。维护安装器仅迁移 ghcr.io 的现有认证条目；
如需要重新登录，使用 `sudo env DOCKER_CONFIG=/opt/dyfire/secrets/docker docker login ghcr.io`。

基础系统和 Python/Chromium 依赖由独立 `runtime.yml` 每周或手动维护。维护候选通过验收与
扫描后更新 `deploy/runtime-images.json`，应用构建只消费固定摘要；普通页面改动不会因为
跨周就重新安装整个运行层。Web/监控使用轻量镜像，登录/发送共享浏览器镜像。首次组件
迁移先同步宿主更新器及新 Compose，旧单镜像更新器会因 Release 清单 schema 不同而拒绝
自动安装。所有发行仍验证同一提交、运行镜像和安全扫描。详见[更新体积与发布约定](../docs/update-delivery.md)。

## 需要浏览器的维护命令

`account-identities` 会使用原登录态读取抖音账号身份，需要 Playwright。拆分后不能在轻量
`spark-web` 中执行。现有 CLI 初始化还需要站内 session key，而长期运行的 auth/worker
不挂载该密钥；需要人工核对时，在已部署的同版本浏览器镜像中启动一次性维护容器：

```bash
cd /opt/dyfire
docker compose --project-name douyin-spark-console --env-file .env.console \
  --file compose.console.yml run --rm --no-deps \
  --volume /opt/dyfire/secrets/session.key:/run/secrets/session.key:ro \
  spark-auth python -m spark_console.cli account-identities --active-only
```

此命令覆盖容器命令，只运行身份核对，不启动另一个 auth/worker 循环；完成后删除一次性
容器，不改变长期服务的密钥挂载。先确认镜像版本与当前数据库匹配，因为 CLI 初始化会
核对 schema。默认不保存身份登记结果，明确需要保存时才加 `--apply`。它会读取真实平台，
不纳入 CI 或自动部署验收。
