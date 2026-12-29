# Unraid Docker 部署

这个目录包含 MovieMuse 控制台的 Docker 部署文件。

MovieMuse 控制台不在容器内运行 Whisper。字幕和转码任务会转发到 Windows 算力端。

`monitoring/` 是独立运行在 Unraid 宿主机的临时稳定性监控工具，不会打包进控制台镜像，也不属于 Compose 服务。它的部署、数据和授权边界见 [`monitoring/README.md`](monitoring/README.md)。

## Compose 文件

| 文件 | 场景 | 镜像来源 | 说明 |
| --- | --- | --- | --- |
| `docker-compose.release.yml` | 正式发布 | `ghcr.io/jeron-lgy/moviemuse` | 普通用户部署首选，不需要源码构建。 |
| `docker-compose.beta.yml` | 升级核对 | 固定提交的 GHCR 镜像 | 默认强制安全模式，独立数据副本，媒体只读。 |
| `docker-compose.yml` | 本地源码构建 | 本地 `docker build` | 开发者或发布前验证使用。 |
| `docker-compose.ui-test.yml` | 联调测试 | 本地 `docker build` | 默认只读挂载媒体，避免误移动。 |

## 升级保护和 Beta 部署

### 先保留可以回滚的旧环境

1. 记录旧容器镜像摘要、端口、环境变量和卷映射，保留旧镜像。备份中可能含有凭据，请限制访问。
2. 等待在途任务结束，停止所有访问原数据目录的进程，再完整备份原数据目录。保留 SQLite 主库及其 WAL 等配套文件。在独立目录验证备份可读，禁止两个实例共写同一目录。
3. 内测只使用独立副本。准备 `/mnt/user/appdata/moviemuse-beta/data` 和 `/mnt/user/appdata/moviemuse-beta/test-media`，确保容器用户 `99:100` 可读写。前者存放复制的数据，后者只放可丢弃的测试文件。不要用符号链接或硬链接指向正式文件。

### 核对首次启动

Beta 配置要求 `MOVIEMUSE_BETA_SHA` 为已发布镜像对应的完整 40 位提交号。默认容器为 `moviemuse-beta`，端口为 `18189`。只读挂载真实媒体库到 `/media`，可写测试目录挂载到 `/sandbox`，没有 `/mnt:/unraid`。没有指定提交号或缺少挂载目录时应停止部署。

普通全新安装直接启动。首次加载旧的 `subscriptions.sqlite3` 或历史 `subscriptions.json` 时，控制端会在迁移前将订阅和任务库保存到数据目录的 `pre-upgrade-v10/<指纹>/`。快照包含已提交的 WAL 内容。空间不足、快照写入或校验失败会阻止启动。该目录独立于轮换快照，不自动清理，不能代替整个数据目录备份。

登录首页后核对备份位置、任务统计和待处理记录。安全模式允许登录、退出、查看升级信息及健康检查，业务接口返回 423，后台调度、转码恢复、通知和接收端回调均暂停。管理员提示文件可能在首次登录前生成。强制模式也会保护已经确认过的数据库副本。

### 确认恢复和回滚

- 正式版或源码版需在确认后设置 `MOVIEMUSE_UPGRADE_APPROVAL` 为核对页显示的完整指纹，并设置 `MOVIEMUSE_SAFE_MODE=0`，重建容器。核对后数据发生变化，原指纹将失效。成功后可以移除确认变量。自动轮询和自动派发同时关闭时，调度器推迟启动恢复，任一开启后恢复。手动操作和已授权回调仍可执行。
- Beta 配置固定 `MOVIEMUSE_SAFE_MODE=1`。如需验证写入，先在副本中隔离原接收端、下载器、媒体服务和通知配置，确认远程路径映射也只指向测试副本。容器内的只读挂载无法限制 Windows 接收端通过共享目录直接写入。随后使用单独的本地 Compose 覆盖文件设置上述两个变量，保留只读媒体挂载。恢复后原任务可能自动入库或移走旧版本。
- 回滚时先停止新版，保留现场副本，再使用旧镜像和完整的原始数据备份。单独验证升级前数据库时，把指纹目录中的文件复制到干净的离线数据副本，不要混入其他版本的 WAL、SHM 或日志文件。不要让旧版直接打开迁移后的库。

### 恢复自动化时只处理新任务

控制端支持可选的 `automation_since` 起始时间。未设定时沿用原有的全队列行为。此设置保存在任务库内，重启、更新普通策略或修改旧记录的时间都不会解除暂停。

1. 暂停订阅轮询和队列自动派发，等在途任务结束。停服后备份数据，核对控制端镜像包含 `PostprocessService.set_automation_since`。
2. 用该镜像启动一次性、断网的维护进程，加载现有 `/data`。在控制端的 Python 环境调用 `get_postprocess_service().set_automation_since(int(time.time()) + 1)`，其中 `get_postprocess_service` 从 `app.main` 导入，`time` 为 Python 标准库。起始时间使用 Unix 秒。选择下一整秒可以排除同一秒已有的下载。
3. 恢复轮询和自动派发，确认“自动任务”页显示起始时间。早于该时间的未完成任务在“任务中心 → 历史任务”显示为“已暂停”，数据库保留原状态。单条、批量和自动派发都不会运行这些记录。新任务仍受同番号冲突保护。

自动下载按单片订阅时间筛选，洗版按请求时间筛选。外部 qB 接管还需要能核实原始添加时间、下载目录、分类和标签。已绑定的旧下载不会被重新接管。新产生的订阅仍按原定时策略处理。

要解除隔离，先再次停用轮询与派发、排空在途任务并备份。确认可以恢复历史任务后，在同样的离线维护环境中调用 `get_postprocess_service().set_automation_since(None)`。回退到不支持此设置的镜像前必须先关闭轮询和自动派发，避免旧程序处理整个队列。

已下载的旧任务可在控制端维护环境用 `app.main.task_queue.resume_downloaded_task(task_id)` 逐条恢复。先复核路径、种子与现有版本，按选定编号调用。该操作沿用原任务及下载绑定，不改变起始时间和创建时间。已恢复任务使用正式成品目录，保留原视频与配套文件。新任务优先，自动派发和轮询均开启时，后台检查会利用空闲槽位继续处理。批量恢复不逐条发送字幕和订阅入库通知。未恢复的下载、订阅和其他历史任务仍按原起始时间过滤。

外部 qB 接管默认保留下载源。开启转码并保持“外部接管完成后移动源文件”关闭时，控制端把匹配的 NFO、海报等复制到成品旁，已有同名文件会跳过。复制失败会记录 `metadata_sidecars_failed` 事件，视频继续验收。普通订阅沿用原有的元数据移动策略。

### 凭据与发布渠道

控制端的算力、字幕和 Jellyfin 集成接口要求登录会话或有效 API Token。外部调用方需配置 Token。接收端保持配对鉴权。新派发的转码任务使用单次派发专属回调凭据，历史任务仅兼容已配置的控制端 Token。没有凭据的旧回调会被拒绝，请核对接收端执行清单，避免重复派发。

手动构建仅发布 `sha-<完整提交号>`。推送 `vX.Y.Z-beta.N` 等预发布标签时额外发布固定版本和 `beta`。推送纯版本标签仅生成提交镜像，正式版本号与 `latest` 在发布非预发布的 `vX.Y.Z` GitHub Release 后更新。测试版始终使用带后缀的版本号。

## 离线备份和回滚工具

仓库中的 `offline_backup.py` 使用 Python 3.11 或更高版本的标准库，面向已有 `subscriptions.sqlite3` 的控制端。示例路径为占位符。该工具不停止、删除或重启任何容器。备份前先排空接收端任务，停掉所有会写入该目录的进程，检查可用空间。不要在正式实例运行中直接复制 SQLite 文件。

```bash
python3 offline_backup.py create --data /path/to/stopped-data --backup /path/to/new-backup --confirm-offline
python3 offline_backup.py verify --backup /path/to/new-backup
python3 offline_backup.py restore --backup /path/to/new-backup --to /path/to/new-rollback-data --owner 99:100
```

- 需要同时留存 Docker 信息时，在创建命令中追加 `--container moviemuse --compose /path/to/docker-compose.release.yml`。仅在本机 Docker 环境使用，并核对当前 Docker 上下文。工具检查容器已停止且 `/data` 绑定到指定目录，再按镜像 ID 导出 `image.tar`。配置、容器详情、数据和校验清单存放在备份目录。单独保存 Compose 引用的外部环境文件和其他卷。
- 备份含有凭据，未加密。请限制访问并单独保存可信的清单摘要。工具拒绝链接、特殊文件、已有目标和嵌套目标。校验会比较文件集合和 SHA-256，并用临时副本检查数据库完整性。请确保临时目录空间足够。
- 恢复只写入全新数据目录。Linux 下以有权限的用户指定 `--owner`，Windows 或同一运行用户可省略。回滚前再次停服并保留新版现场。校验通过后可手动加载 `image.tar`，对照 `container.json` 的 `Image` 字段核实镜像 ID，使用旧配置和恢复目录启动。不要把旧版指向迁移后的数据目录。
- 该工具不备份媒体文件或 Windows 算力端目录，也不会撤销媒体库已经发生的移动。回滚时应先核对下载器、成品和接收端队列，避免重复执行。

## 正式发布部署

将 [docker-compose.release.yml](docker-compose.release.yml) 保存到部署目录，在同目录的 `.env` 设置版本和路径。以下为新安装示例。

```dotenv
MOVIEMUSE_IMAGE_TAG=v3.2.11
MOVIEMUSE_MEDIA_DIR=/mnt/user/media
MOVIEMUSE_DATA_DIR=/mnt/user/appdata/moviemuse/data
MOVIEMUSE_HTTP_PORT=18188
```

容器将媒体根目录映射到 `/media`，数据目录映射到 `/data`。正式配置还为同盘移动挂载 `/mnt:/unraid`，需要核对宿主机写权限。新安装请在 `/media/moviemuse` 下准备 `downloads`、`processing/transcode`、`library` 和 `trash` 四个目录。qB 使用 `moviemuse-new` 分类，Jellyfin 和 MDC-NG 只监控 `library`。详见[标准库迁移说明](../../docs/releases/v3.2.0.md)。升级会保留 WebUI 中已保存的路径，先按上文完成备份和核对。

### 缓存池空间与 SQLite

批量压制时，媒体和应用数据可能共用缓存池。若轮询日志出现 `unable to open database file`，同时检查阵列和缓存池可用空间、[共享目录与池的预留空间](https://docs.unraid.net/unraid-os/using-unraid-to/manage-storage/cache-pools/)及 UID 99 对数据目录的实际新建文件能力。SQLite 在 WAL 模式下还要在数据库旁创建日志和共享内存文件。已有数据库可读、目录权限显示可写，并不能证明新文件能创建。

如果 `appdata` 固定在单一缓存池，没有次级存储，也不会由 Mover 迁移，可以让 `MOVIEMUSE_DATA_DIR` 直接指向该池中已有的数据目录。例如池名为 `cache` 时可用 `/mnt/cache/appdata/moviemuse/data`。容器内仍使用 `/data`。此设置只适用于数据确实全部位于该池的情况，仍需监控真实可用空间。

切换前先备份并停止写入，核实原目录和池目录的数据库、配置及文件清单一致。若数据跨池或分散在阵列上，应先查明实际位置，避免空目录初始化。只更改 Compose 的绑定来源，切勿在两个路径间复制、移动同一份数据或同时经两条路径打开生产数据库。启动后核实原任务数量、Worker 连接及下一轮自动轮询。保留相同的挂载来源供后续升级和备份使用。

### 初始权限与启动

首次安装初始化数据目录权限：

```bash
mkdir -p /mnt/user/appdata/moviemuse/data
chown -R 99:100 /mnt/user/appdata/moviemuse/data
chmod -R u+rwX,g+rwX /mnt/user/appdata/moviemuse/data
```

Windows 算力端地址、Unraid 回调地址、路径映射、翻译 API 和后处理目录都在 WebUI 里配置，不需要写进正式 yml。

核对展开后的镜像、端口和路径，再拉取并启动。

```bash
docker compose -f docker-compose.release.yml config
docker compose -f docker-compose.release.yml pull
docker compose -f docker-compose.release.yml up -d
```

访问：

```text
http://UNRAID-IP:18188
```

首次启动会自动生成控制台初始密码。用户名默认为 `admin`，密码仅写入数据目录的提示文件。容器日志不会打印密码。

```bash
cat /mnt/user/appdata/moviemuse/data/initial_admin_password.txt
```

首次登录后建议到“系统 / 用户设置”里修改密码；修改后提示文件会自动删除。

## 本地源码构建

从项目根目录运行：

```bash
docker compose -f deploy/unraid-frontend/docker-compose.yml up -d --build
```

## 联调测试

测试 yml 默认只读挂载媒体目录：

```bash
docker compose -f deploy/unraid-frontend/docker-compose.ui-test.yml up -d --build
```

如需验证移动/回收站行为，再按测试范围去掉媒体挂载的 `:ro`。
