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

在 Unraid 上准备目录：

Unraid创建以下几个固定目录

```bash
/mnt/user/appdata/moviemuse
/mnt/user/media
/mnt/user/media/downloads
/mnt/user/media/processed
/mnt/user/media/trash
```
这些是我的固定目录，懂目录映射的就随便写就好了，不懂的就按我这个一模一样做

新目录名只作为新安装默认值；升级不会自动移动已有文件或覆盖 WebUI 中保存的旧路径。

复制粘贴以下docker compose：

```bash
name: moviemuse
services:
  moviemuse:
    image: ghcr.io/jeron-lgy/moviemuse:${MOVIEMUSE_IMAGE_TAG:-latest}
    container_name: moviemuse
    user: "99:100"
    mem_limit: 2g
    memswap_limit: 2g

    ports:
      # 左边是 Unraid 对外 WebUI 端口，冲突时只改左边。
      - "${MOVIEMUSE_HTTP_PORT:-18188}:18180"

    environment:
      MEDIA_DIRS: /media
      TRASH_DIR: /media/trash
      APP_DATA_DIR: /data
      MOVIEMUSE_SAFE_MODE: "${MOVIEMUSE_SAFE_MODE:-0}"
      MOVIEMUSE_UPGRADE_APPROVAL: "${MOVIEMUSE_UPGRADE_APPROVAL:-}"
      UNRAID_MOUNT_ROOT: /unraid
      UNRAID_TRASH_RELATIVE: media/trash
      MOVIEMUSE_TIMEZONE: Asia/Shanghai
      WHISPER_MODEL: large-v3-turbo
      NO_PROXY: localhost,127.0.0.1,192.168.0.0/16,10.0.0.0/8,172.16.0.0/12
      no_proxy: localhost,127.0.0.1,192.168.0.0/16,10.0.0.0/8,172.16.0.0/12

    volumes:
      # 左边换成你的 Unraid 媒体真实目录。
      # /mnt/user/media:/media
      - ${MOVIEMUSE_MEDIA_DIR:-/mnt/user/media}:/media
      - ${MOVIEMUSE_DATA_DIR:-/mnt/user/appdata/moviemuse/data}:/data
      # 同盘快速移动需要保留；回收站默认在 /mnt/user/media/trash。
      - /mnt:/unraid

    command: >
      sh -c "umask 022 && exec uvicorn app.main:app --host 0.0.0.0 --port 18180"

    restart: unless-stopped
```
如果你是按照我上面目录创建的话
最终目录映射就是
```bash
    volumes:
      - /mnt/user/media:/media
      - /mnt/user/appdata/moviemuse/data:/data
      - /mnt:/unraid
```

首次安装初始化数据目录权限：

```bash
mkdir -p /mnt/user/appdata/moviemuse/data
chown -R 99:100 /mnt/user/appdata/moviemuse/data
chmod -R u+rwX,g+rwX /mnt/user/appdata/moviemuse/data
```

编辑 `docker-compose.release.yml`，通常只需要确认：

| 参数 | 说明 |
| --- | --- |
| `MOVIEMUSE_MEDIA_DIR` | Unraid 媒体目录，例如 `/mnt/user/media`。 |
| `MOVIEMUSE_DATA_DIR` | 配置和任务数据目录，例如 `/mnt/user/appdata/moviemuse/data`。 |
| `MOVIEMUSE_HTTP_PORT` | WebUI 对外端口，默认 `18188`。 |

Windows 算力端地址、Unraid 回调地址、路径映射、翻译 API 和后处理目录都在 WebUI 里配置，不需要写进正式 yml。

启动：

```bash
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
