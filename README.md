# 流水线零件检测平台

**现场接入先看 [多机接入、数据库与阿里云 OSS 配置](docs/数据库与阿里云OSS配置.md)**。一台接收电脑保存数据库并显示原看板，其他电脑各接一台相机，自动上传。无需购买云服务器。

| 要做的事 | 启动文件 | 数据去向 |
|---|---|---|
| 没有相机，先看三台电脑同时上传 | `start_multicam_demo.cmd` | 本机开三个独立模拟采集进程，使用 `simulation/multi/data.sqlite`。登录 demo / DemoPreview2026! |
| 现场接收并展示 | `start_receiver.cmd` | 接收端默认本地 SQLite，首次建号 admin / 12345678。请在首次登录后改密 |
| 现场每台采集电脑 | `client\start_camera.cmd` | 配置见 [采集说明](client/README.md)。使用同一工位和不同相机编号 |

![原看板的三路模拟采集实测](docs/多机联调.png)

接收模式下，原来的相机下拉框会列出“多路总览”和各路编号。若打开看板时只有一路，其他设备上线后可以从下拉框选择总览。总览每组六路，最新预览默认约一秒更新一次。双击查看大图。定时归档的照片在数据库中为待判定，取得算法结果或人工判定后才参与良率统计。

**第一次读代码**，请用浏览器打开 [离线架构与源码导读](docs/架构与源码导读.html)。可按接口名、函数名、表名或文件名搜索，点击源码定位到相应行，无需启动后台。导读中的源码是本次交付快照，修改时请编辑实际源码。

也可以依次阅读 [架构与调用流程](docs/架构与调用流程.md)、[逐文件说明](docs/逐文件说明.md) 和 [HTTP 接口索引](docs/接口索引.md)。关于本机正式库、模拟库、验收库的区别，请看架构文档第三节。

本项目沿用《流水线零件检测看板 v2.0》提供的页面。登录页和实时大屏可预构建为静态 HTML。Web 服务负责提供静态文件和渲染其余管理页面，Python API 服务负责登录、工位授权、数据接入、存储和推送。两者可独立部署。浏览器只需访问一个站点。

![原看板接入六路模拟相机、模型和遥测后的实测界面](docs/看板实测.png)

## 第一次使用

将整个工程解压到本机可写目录，例如 `C:\inspection-platform`。推荐使用 Windows x64 和 Python 3.13，确保命令行中的 `python --version` 能显示版本。工程自带对应的离线安装包。其他 Python 版本可能需要联网安装。不要在压缩软件里直接运行脚本。

| 目的 | 在工程目录双击 | 账号与数据 |
|---|---|---|
| 看原版页面完整联调 | **start_simulation.cmd** | `demo` / `DemoPreview2026!`。数据落在独立的 `simulation/`，启动时忽略正式库、OSS 和设备令牌配置 |
| 正式接收本机数据 | **start.cmd** | 默认账号 `admin`，初始密码 `12345678`。初始库为空，不会自动写入模拟记录 |

1. 首次启动会创建项目内的 `.venv`、安装依赖并构建前端。保留命令窗口，服务就绪后会自动打开 [登录页](http://127.0.0.1:8080/login)。若相机列表还在加载，等采集端上传完第一批图片即可。
2. 模拟模式用 **demo** 登录。应能切换 6 路相机，查看 3 件零件、18 张六面照片和 3 个可旋转模型。第 2 件为模拟漏钻，3 件中有 2 件合格。底栏显示传感器读数，右下角显示连接状态。新注册账号分配独立工位，数据起初为空。
3. 在“数据库”查零件，打开记录、标注、下载 PDF，或在右上角导出 CSV。个人中心可以更改密码。点击退出会撤销当前会话。
4. 在命令窗口按 Ctrl+C 停止。切换模式前先停止已启动的服务，避免重复占用端口。不同启动方式使用同一个浏览器域名，切换后请重新登录。

登录和看板数据依赖 HTTP 服务。直接双击 HTML 文件无法建立 Session。演示凭据只用于本机模拟库。管理员初始密码仅在建号时生效，首次正式登录后请修改并妥善保管密码及设备令牌。请勿转发运行过的工程目录，分享时使用原始干净压缩包。

## 接入设备

现场采集程序按工位配置设备令牌。默认工位为 `ST-03`，本机默认令牌见 `backend/instance/device-token.txt`。登录密码、设备令牌和 OSS 凭据用途不同。下面的命令会向**当前正式工位**写入一条真实业务记录，请将文件换成实际照片，编号换成流水线本次检测使用的唯一编号。

```powershell
$env:INSPECT_URL = "http://127.0.0.1:8080"
$env:INSPECT_TOKEN = (Get-Content .\backend\instance\device-token.txt -Raw).Trim()
.\.venv\Scripts\python.exe -m client.inspect_client --station ST-03 frame .\front.jpg --camera-id CAM-01 --pid P-0001 --side front --name 法兰盘
```

若要将不同相机的照片合并到同一件零件，采集软件需使用统一的零件编号，分别提供 `front/back/left/right/top/bottom`。只上传图片时保持待判定，外部算法通过 `POST /api/v1/results` 提交结果后，合格率才更新。也可由操作员在数据库页面编辑判定。项目包含数据接入和复核功能，未内置现场缺陷识别算法。

[现场采集说明](client/README.md) 包含 USB、RTSP、传感器和 Python 调用方法。模拟与图片上传不依赖 OpenCV，采集启动脚本会从 wheels 离线安装 OpenCV 和 NumPy。仅接入最新帧、按件归档和 MJPEG 预览，连续录像、相机硬件同步及特定厂商 SDK 需结合现场设备。

## 数据库和云存储

| 部件 | 本机默认值 | 云端配置 |
|---|---|---|
| 账号、会话、零件、传感器、事件与文件索引 | `backend/instance/inspection.sqlite` | PostgreSQL 或阿里云 RDS PostgreSQL |
| 归档图片、模型、上传的 PDF | `backend/instance/objects/` | 阿里云 OSS 私有 Bucket，后端代读写 |
| 相机预览 | 数据库每台相机只保存最新 JPEG | 同样由数据库存最新帧，不逐帧写入 OSS |
| 手动业务备份 | `backend/instance/backups/` | 由 API 数据卷持久化 |

- 使用本机独立 PostgreSQL 时，先创建空数据库。将 `backend/.env.example` 复制为 `backend/.env`，设置 `DATABASE_URL`。应用会在目标数据库创建 10 张 `iv_` 前缀的表。可单独切换关系数据库或 OSS。
- 设置 `INSPECT_STORAGE=oss`，填写 `OSS_REGION`、`OSS_BUCKET`、`OSS_ACCESS_KEY_ID`、`OSS_ACCESS_KEY_SECRET`。如用临时凭据还需 `OSS_SESSION_TOKEN`。程序使用[阿里云 OSS Python SDK V2](https://help.aliyun.com/zh/oss/developer-reference/2-0-manual-preview-version/)。凭据仅放在后端。变更数据库或存储配置前需另行备份和迁移历史数据，切换配置不会自动复制旧数据。
- 若将来改为整套系统上云，可另看 [部署指南](deploy/README.md) 中的 API、Web 和 Nginx 方案。目前的车间部署可完全使用局域网，即使需要 OSS，也可保留本机数据库。禁止将本机开发端口直接暴露到公网。云环境默认关闭注册。
- 业务 ZIP 可用于人工交付和查验，包含本工位业务记录及当前归档素材。账号、会话、实时预览和过往被替换的图片不在包内。需另行管理数据库备份和对象存储的版本、容量、生命周期，尤其是长期运行的传感器历史记录。

## 开发和验收

| 要找的内容 | 入口 |
|---|---|
| 对照原版页面、表单字段和接口 | [原版前端接口清单](docs/原版前端接口清单.md) |
| 分层、数据流、Session 和接口调用 | [后端与设备接口](docs/后端与设备接口.md) |
| 服务入口和配置 | [backend/app/main.py](backend/app/main.py) 和 [settings.py](backend/app/settings.py) |
| 原前端、构建产物与网关 | [web/templates](web/templates)、[web/dist](web/dist)、[web/gateway.py](web/gateway.py) |
| 设备上传与模拟 | [client/inspect_client.py](client/inspect_client.py) 和 [client/feed.py](client/feed.py) |
| 验证范围和局限 | [验收记录](docs/验收记录.md) |

命令行启动后，访问 [本机 API 文档](http://127.0.0.1:8765/docs) 查看请求模型。下列命令在项目目录运行。若端口被占用，可替换为一对空闲端口。独立运行 Web 和 API 时，应使用相同的同源网关路径。

```powershell
.\.venv\Scripts\python.exe -m web.build
.\.venv\Scripts\python.exe run.py --simulate --port 8081 --api-port 8766
```

停止服务后，使用以下命令自行复验。验收脚本启动本机随机端口、使用一次性测试凭据及临时数据库。仅当显式设置了 `INSPECT_TEST_PG_URL` 时才会向指定的回环 PostgreSQL 测试库写数据，库名必须以 `_test` 结尾。

```powershell
.\.venv\Scripts\python.exe tests\acceptance.py
```
