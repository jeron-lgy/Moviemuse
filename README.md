# MovieMuse

[下载 v3.2.10 正式版](https://github.com/jeron-lgy/Moviemuse/releases/tag/v3.2.10) · [本版更新与回退](docs/releases/v3.2.10.md) · [标准库迁移说明](docs/releases/v3.2.0.md)

[v3.2.11 本地开发版](docs/releases/v3.2.11.md)支持空闲时自动核对历史成品、暂停期间单独核对，以及批量忽略和撤销归档。

在订阅的「已入库」卡片或媒体库影片详情中打开「洗版」。厂牌发售和榜单恢复独立缓存计划，刷新缺页时保留可用的旧数据。两端升级后，暂停算力可保留到期的工作副本，历史成品支持预览和批量核对。

`main` 是唯一维护主线。正式控制端和 Windows Worker 使用同一发布标签构建。控制端通过 `18188` 调度标准库，Worker 通过 `18181` 接单。

MovieMuse 是一个面向 NAS / Unraid 媒体库的整理控制台，重点解决重复视频清理、洗版后处理、字幕生成和字幕翻译这些日常维护问题。

| 应用 | 职责 | 后端服务 | 前端页面 |
| --- | --- | --- | --- |
| MovieMuse 本体 | 管理媒体、订阅、任务调度和入库 | [controller](app/controller/) | [控制台](frontend/src/) |
| Windows 接收端（Worker） | 接收任务，使用本机 GPU 识别字幕、执行转码，管理模型和运行环境 | [worker](app/worker/) | [客户端](frontend/worker/src/) |

两端复用[共享服务](app/shared/)。Unraid 主机监控独立运行，按需启用。开发、联调和部署请查看[项目结构与分工](PROJECT_STRUCTURE.md)。

## 实现功能
- [x] 扫描 NAS 媒体目录，按番号/标题识别重复视频和不同版本。
- [x] [封面选片与回收站](docs/releases/v3.2.2.md)支持跨页清理、Jellyfin 删除核对、关联种子备份和不再下载。
- [x] [洗版历史与种子恢复](docs/releases/v3.2.9.md)可在影片详情追溯旧版、字幕和原种。含种子的回收记录恢复后，在后台核对已有数据并保持停止。
- [x] [订阅与媒体库分工](docs/releases/v3.2.8.md)支持从订阅直达影片和任务，缺图或缺 NFO 时按实际播放来源继续处理。
- [x] [媒体库智能整理](docs/releases/v3.2.7.md)区分播放版和做种原片，按优先级选择多余副本，确认后保留外挂字幕并回收选中版本。
- [x] [统一媒体库](docs/releases/v3.2.4.md)支持封面选片、版本对比、跨页批量操作和回收预览。
- [x] [重复分组与 Jellyfin 删除联动](docs/releases/v3.2.3.md)支持原片关联、整文件比对和可选的自动回收。
- [x] 管理番号订阅、下载状态、洗版任务和后处理队列。
- [x] 把字幕任务发送到 Windows GPU 主机，用 Whisper / faster-whisper 生成字幕。
- [x] 支持 Google 免费翻译、DeepL API、DeepSeek API、本地 Ollama 等字幕翻译后端。
- [x] 通过 [Jellyfin 浏览器扩展](browser-extension/moviemuse_jellyfin/) 辅助提交字幕和转码任务。

## 项目截图

![](assets/2026-06-21-23-54-31.png)

| 订阅 | 榜单 |
|---|---|
| ![](assets/2026-06-21-23-54-31.png) | ![](assets/2026-06-21-23-59-09.png) |

| 效果图 A | 翻译 | 设置 |
|---|---|---|
| ![](assets/2026-06-21-23-59-09.png) | ![](assets/2026-06-21-23-59-19.png) | ![](assets/2026-06-21-23-59-41.png) |

## 需要准备什么

| 项目 | 用途 | 是否必须 |
| --- | --- | --- |
| Unraid 或 Linux Docker 环境 | 运行 MovieMuse Web 控制台 | 必须 |
| Windows GPU 主机 | 运行字幕/转码算力端 | 字幕和转码功能需要 |
| Mteam账号 | 资源搜索拉取唯一途径 | 必须 |
| qBittorrent  / Jellyfin | 下载、洗版、媒体库联动 | 必须 |

### 标准库目录

正式 Compose 将 `/mnt/user/media` 挂到 `/media`，把独立的 `/mnt/user/appdata/moviemuse/data` 挂到 `/data`。升级时沿用现有数据目录。若应用数据固定在单一缓存池，请参阅[缓存池配置](deploy/unraid-frontend/README.md#缓存池空间与-sqlite)。

| 控制端目录 | 用途 |
| --- | --- |
| `/media/moviemuse/downloads` | qB 分类 `moviemuse-new`，保留下载原片做种 |
| `/media/moviemuse/processing/transcode` | 按任务存放压制文件和工作字幕 |
| `/media/moviemuse/library` | 先硬链接原片，验收后同路径切换 AV1，保留中文字幕 |
| `/media/moviemuse/trash` | 回收站 |

qB、MDC-NG、Jellyfin 和控制端使用同一个媒体挂载。MDC-NG 和 Jellyfin 只需监控标准库的 `library` 子目录。请在升级前核对已保存的下载和转码目录。升级不会自动迁移媒体。

## 部署结构

| 端 | 运行位置 | 职责 | 默认端口 |
| --- | --- | --- | --- |
| 控制台 | Unraid Docker | 扫描媒体库、选择移动文件、管理字幕任务和算力端配置 | `18188` |
| 算力端 | Windows GPU 主机 | Whisper 转写、翻译、写入字幕文件 | `18181` |

推荐链路：

```text
Unraid /media 下的视频
    -> MovieMuse 控制台选择任务
    -> Windows Worker 通过共享路径读取视频
    -> 生成同目录 .srt 字幕文件
```

## Docker 部署

### 镜像状态

仅发布正式版 GitHub Release 会更新 `latest`。内测请先阅读[升级保护和 Beta 部署](deploy/unraid-frontend/README.md#升级保护和-beta-部署)。镜像仓库如下。

```text
ghcr.io/jeron-lgy/moviemuse
```

正式部署使用 `deploy/unraid-frontend/docker-compose.release.yml`，从 GHCR 拉取镜像，不需要在 Unraid 上保留完整源码。

| 场景 | Compose 文件 | 镜像来源 | 媒体挂载 | 用途 |
| --- | --- | --- | --- | --- |
| 正式发布 | `deploy/unraid-frontend/docker-compose.release.yml` | `ghcr.io/jeron-lgy/moviemuse` | 默认读写 | 普通用户一键部署 |

### 正式发布部署

首次安装只需要准备一个目录保存 compose 文件和数据目录，例如：

```bash
mkdir -p /mnt/user/appdata/moviemuse
cd /mnt/user/appdata/moviemuse
```

下载 [v3.2.10 的 Compose 文件](https://github.com/jeron-lgy/Moviemuse/releases/download/v3.2.10/docker-compose.release.yml)，按需在同目录的 `.env` 设置 `MOVIEMUSE_IMAGE_TAG=v3.2.10`、媒体目录和端口。正式配置允许写入媒体目录，并为同盘移动挂载 `/mnt:/unraid`，请先核对路径和用户权限。

**从旧版本升级**时，先等待任务结束，停服并备份整个数据目录。首次启动如出现升级核对页，请按[升级保护与回滚步骤](deploy/unraid-frontend/README.md#确认恢复和回滚)确认备份、任务和数据库指纹。不要让两个实例共写一个数据库。

初始化配置目录权限：

```bash
mkdir -p /mnt/user/appdata/moviemuse/data
chown -R 99:100 /mnt/user/appdata/moviemuse/data
chmod -R u+rwX,g+rwX /mnt/user/appdata/moviemuse/data
```

编辑 `docker-compose.release.yml`，通常只需要确认媒体目录和 WebUI 端口，然后启动：

```bash
docker compose -f docker-compose.release.yml up -d
```

访问控制台：

```text
http://UNRAID-IP:18188
```

首次启动会自动生成控制台初始密码。用户名默认为 `admin`，密码仅写入数据目录的提示文件。容器日志不会打印密码。

```bash
cat /mnt/user/appdata/moviemuse/data/initial_admin_password.txt
```

首次登录后建议到“系统 / 用户设置”里修改密码；修改后提示文件会自动删除。

### 正式 yml 关键参数

| 参数 | 默认值 | 必填 | 说明 |
| --- | --- | --- | --- |
| `MOVIEMUSE_IMAGE_TAG` | `latest` | 否 | 建议固定为 `v3.2.10`，便于控制升级时间。 |
| `MOVIEMUSE_HTTP_PORT` | `18188` | 否 | Unraid 对外 WebUI 端口；容器内固定为 `18180`。 |
| `MOVIEMUSE_MEDIA_DIR` | `/mnt/user/media` | 是 | Unraid 上真实媒体库目录，挂载到容器 `/media`。 |
| `MOVIEMUSE_DATA_DIR` | `/mnt/user/appdata/moviemuse/data` | 是 | 保存设置、任务状态和 SQLite 数据；不要放进媒体目录。 |

Windows 算力端地址、回调地址、路径映射、翻译 API、后处理目录等都在 WebUI 的“字幕任务 / 设置”里维护，不建议写进正式 yml。


### Windows 算力端

1. 从 [v3.2.10 正式版](https://github.com/jeron-lgy/Moviemuse/releases/tag/v3.2.10) 下载 `Moviemuse-Windows-Worker-v3.2.10-win64.zip`，按 `SHA256SUMS.txt` 校验后完整解压到新目录。
2. 在 Windows x64 上启动 `MovieMuseWorker.exe`。桌面窗口需要 WebView2。转码还需要支持 NVENC 的 FFmpeg 和 ffprobe，安装后将其 bin 目录加入 PATH 并重启 Worker。
3. 根据 Worker 的环境检查提示安装 GPU 运行库、下载并验证 Whisper 模型。轻量包不含这些依赖和模型。
4. 在控制台扫描算力端，或手动填写 `http://WINDOWS-IP:18181`，输入 Worker 窗口显示的配对码。只在可信局域网内开放端口。模型选择、翻译和路径映射由控制台管理。

开发者可参考[Windows 算力端说明](deploy/windows-backend/README.md)与[正式版构建流程](docs/releases/README.md)。

## 路径映射

算力端必须能够通过 Windows 可访问路径读取 Unraid 视频。例如：

```text
控制台路径：/media/moviemuse/library/example/movie.mp4
Windows 路径：\\NAS\media\moviemuse\library\example\movie.mp4
```

算力端只允许访问路径映射目标下的文件。需要在 Windows 本机进一步锁定范围时，可在启动前设置 `COMPUTE_ALLOWED_MEDIA_DIRS=\\NAS\media`；多个根目录使用分号分隔。直接上传的视频默认限制为 8 GiB。

在控制台的路径映射设置中填写：

```text
/media=\\NAS\media
```

## Whisper 模型

Windows 算力端的模型目录：

```text
%LOCALAPPDATA%\MovieMuse Worker\whisper-models
```

推荐先使用：

```text
large-v3-turbo / cuda / float16 / 并发 1
```

追求最高识别质量时可改用：

```text
large-v3 / cuda / float16 / 并发 1
```

低显存或需要兜底时可改用：

```text
medium / cuda / int8_float16 / 并发 1
```

### 新电脑下载模型

优先在 Worker 的模型页直接下载。需要提前准备离线模型时，可在另一台电脑上使用 Python 和 Hugging Face CLI。

```powershell
winget install Python.Python.3.12
python -m pip install -U huggingface_hub
```

新版 `huggingface_hub` 使用 `hf download`。旧命令 `huggingface-cli download` 已废弃，可能只显示提示但不会下载。

只下载推荐的 turbo 模型：

```powershell
mkdir C:\MoviemuseModels -Force
cd C:\MoviemuseModels

$root = "whisper-models"
mkdir $root -Force

hf download dropbox-dash/faster-whisper-large-v3-turbo `
  --local-dir "$root\large-v3-turbo"
```

一次下载常用三个模型：

```powershell
mkdir C:\MoviemuseModels -Force
cd C:\MoviemuseModels

$root = "whisper-models"
mkdir $root -Force

hf download dropbox-dash/faster-whisper-large-v3-turbo `
  --local-dir "$root\large-v3-turbo"

hf download Systran/faster-whisper-large-v3 `
  --local-dir "$root\large-v3"

hf download Systran/faster-whisper-medium `
  --local-dir "$root\medium"
```
下载完成后，模型目录应包含 `model.bin`、`config.json`、`tokenizer.json`、词表文件等。例如：



```text
whisper-models\
  large-v3-turbo\
    config.json
    model.bin
    tokenizer.json
    vocabulary.json
  large-v3\
    config.json
    model.bin
    tokenizer.json
    vocabulary.json
  medium\
    config.json
    model.bin
    tokenizer.json
    vocabulary.txt
```

把整个 `whisper-models` 文件夹复制到 Windows 算力端的：

```text
%LOCALAPPDATA%\MovieMuse Worker\whisper-models
```

然后重启 Worker。在 Worker 模型页完成验证，再在 MovieMuse 控制端选择已经安装的模型；控制端不再填写 Windows 模型目录、设备或计算精度。

模型链接参考：

- [faster-whisper 项目](https://github.com/SYSTRAN/faster-whisper)
- [faster-whisper-large-v3 模型](https://huggingface.co/Systran/faster-whisper-large-v3)
- [faster-whisper-large-v3-turbo 模型](https://huggingface.co/dropbox-dash/faster-whisper-large-v3-turbo)
- [faster-whisper-medium 模型](https://huggingface.co/Systran/faster-whisper-medium)
