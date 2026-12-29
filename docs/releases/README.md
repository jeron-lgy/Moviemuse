# 正式版构建与核对

发布前先在 [Worker 正式版清单](../../deploy/windows-backend/worker-release.json) 更新版本、发布日期和 Release 链接，准备对应的版本说明。以下命令在 Windows 项目根目录运行，示例版本为 [v3.2.10](v3.2.10.md)。

## 测试

准备 Git、Python 3.13、Node.js 24、npm 和运行 Linux 容器的 Docker。使用已按 `requirements.txt` 安装依赖的项目虚拟环境。测试与生产数据和本机联调目录隔离。

```powershell
$env:APP_DATA_DIR = "$PWD\.tmp-release-tests\data"
$env:MEDIA_DIRS = "$PWD\.tmp-release-tests\media"
$env:TRASH_DIR = "$PWD\.tmp-release-tests\trash"
python -m unittest discover tests
npm.cmd ci --prefix frontend
npm.cmd test --prefix frontend
npm.cmd run build --prefix frontend
npm.cmd run build:worker --prefix frontend
docker compose -f deploy/unraid-frontend/docker-compose.release.yml config --quiet
```

检查每条命令的退出码，在 Linux 中补跑平台相关用例。测试只用临时数据和合成媒体。发布测试不需要同步 Unraid，也不要启用联调监听器。

## 从同一提交构建

确认 `git status --porcelain` 输出为空。使用全新的输出目录。两个脚本的 `-RequireClean` 会检查提交和工作区状态。Worker 默认读取正式版清单，脚本通过 `py.exe -3.13` 构建桌面启动器，ZIP 内的 Python 由打包脚本单独准备。

```powershell
.\deploy\windows-backend\build_release.ps1 -BuildFolder v3210 -RequireClean
.\deploy\unraid-frontend\build_image.ps1 -Image ghcr.io/jeron-lgy/moviemuse:v3.2.10 -ArchivePath dist\v3210\moviemuse-v3.2.10-linux-amd64.tar -RequireClean
```

- 在全新目录解压 Worker ZIP，检查 `BUILD-INFO.txt` 的版本、`source_commit` 和 `source_dirty=false`。确认正式渠道、端口、桌面启动器、Worker 页面、配对与受保护接口。
- 在空的临时数据卷中以 `99:100` 启动镜像，检查健康接口、登录页与静态资源。检查镜像标签 `org.opencontainers.image.revision`，不得打入本地配置、模型、日志或测试数据。
- 对最终 ZIP 和正式 Compose 文件生成 `SHA256SUMS.txt`。本地导出 tar 的文件校验值与 GHCR 镜像摘要用途不同，应分开记录。

## GitHub 和 GHCR

先检查远端主线与标签，确认发布提交可从 `origin/main` 快进，且同名版本不存在。`main` 是唯一维护主线，发布分支仅保留与标签一致的快照。只推送选定的分支和版本标签，保留本地开发记录。

1. 推送发布分支及带注释的 `vX.Y.Z` 标签，等待 [Docker 工作流](../../.github/workflows/docker-publish.yml) 生成 `sha-<完整提交号>` 镜像。
2. 在 Release 草稿中上传 Windows ZIP、`docker-compose.release.yml` 和 `SHA256SUMS.txt`，检查服务端摘要。确认默认分支包含发布工作流。
3. 发布正式 Release，确认 `main`、发布分支和标签指向同一提交。发布事件会生成版本镜像与 `latest`。预发布版本用 `-beta.N` 后缀，避免提升为正式版。
4. 从 GHCR 拉取正式版本，核对提交、平台和 `latest` 摘要，复测启动和登录。对照正式版清单检查公开下载链接。部署到实际主机是独立操作。
