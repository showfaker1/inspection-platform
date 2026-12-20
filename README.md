# 流水线零件检测平台

多台电脑各接一台相机，自动上传到同一台接收电脑。操作员在原版看板里查看实时画面、历史照片、传感器读数和零件检测结果。

## 海康实机版 v2.1.0

**一台相机拍六面**　选择同一零件编号，点「采集」，将高亮的一面对准相机。等手离开画面、零件放稳后按一下空格或点「拍摄并上传」。等确认已保存后再翻到下一面。每次保存后自动跳到未拍的面，可自行切换顺序，已拍的面显示缩略图。全部拍完仍为待判定，不用现在选合格或不合格。下一件请点「新编号」。

看到「原尺寸拍摄」时，按键后采集电脑会再取一张新图上传。看到「保存预览图」时，当前采集端只支持从已有缩略图抓拍。请确认正在使用这一版海康采集端再做精细检测。

本机已配好 USB3 Vision 驱动和 MVS SDK 时，双击 `start_hik.cmd` 启动海康采集、上传入口、API 和原版看板。用 `stop_hik.cmd` 停止这组服务。独立调焦预览与平台不能同时独占同一台相机。请先关闭独立预览。

总电脑也接一台相机、还要收其他电脑的图时使用 `start_hik.cmd --receiver`。总电脑只负责接收时，双击 `start_receiver.cmd`。远端海康采集电脑按 [实机配置](client/README.md) 设置接收地址、工位、相机编号和设备令牌。系统不会自动更改防火墙。

监控框内的「多视图」可查看同工位所有相机，也可对一路画面同时显示原图、局部放大、边缘和灰度分布。点完整画面选择放大位置。六面图里的「采集」和空位上的加号可将当前相机的预览保存到指定零件的指定面。每换一个面都要翻转实物或切换相机。零件报告可做人工判定、上传自包含 GLB 模型或查看 PDF。

### 六面照片怎样生成模型

当前算法适合一端有圆孔、另一端有插口的扁长 U 盘。MV-CS200-10UM 输出二维灰度图，模型只表达相对比例。其他形状请上传自包含 GLB。系统会保留手动上传的模型。

1. 固定相机和焦距，使用柔光和有反差的哑光背景。顶、底面拍完整轮廓和圆孔，正、背面拍两条长侧边，左面拍圆弧端，右面拍插口。拍完一面再翻转，六张图都用同一个编号。
2. 打开看板并选中零件。六面集齐后，后台提取顶底面的外形与通孔，估算正背面的厚度和右端开口比例，生成带四面实拍纹理的 GLB。左端仅检查局部高光，圆弧按顶底轮廓近似。插口深度和倒角仅供示意。无法可靠拟合时，看板提示重拍或上传已有模型。
3. 双击「3D 模型视图」放大，拖动旋转、滚轮缩放，也可切换六个方向。反光明显时点「只看形状」，再点「显示实拍纹理」恢复。「下载 GLB」始终保留贴图，文件中包含六张原图的 SHA-256 和拟合依据。对外分享前注意表面标识等信息。
4. 重拍任意一面后，返回该件看板即按新版本重建，生成过程中不显示过期自动模型。后台提交前再次检查六张照片的版本，避免覆盖刚重拍的照片或新上传的模型。

照片不会自动产生合格判定。合格率按合格件数除以已判定件数计算，暂无结论时显示待判件数。

下方两个 Windows 包对应 v2.1.0。现场数据库、照片、实拍模型、令牌和海康 SDK 均不随源码分发。海康采集电脑需要按 [设备接入说明](client/README.md) 另装驱动与 SDK。

[下载完整交付包](https://github.com/showfaker1/inspection-platform/raw/refs/heads/codex/downloads-v2.1.0/inspection-platform-windows-x64.zip) · [下载相机采集端](https://github.com/showfaker1/inspection-platform/raw/refs/heads/codex/downloads-v2.1.0/inspection-camera-windows-x64.zip) · [部署指南](docs/数据库与阿里云OSS配置.md) · [接口索引](docs/接口索引.md)

## 一、现在的系统架构

```text
电脑 A + 相机 1 ──┐
电脑 B + 相机 2 ──┼── 局域网实时上传
电脑 C + 相机 3 ──┘          │
                            ▼
                      接收电脑（后端）
                          ├── 本地数据库
                          ├── 阿里云 OSS（可选）
                          └── 原版前端实时看板
```

- **自动采集**　每台采集电脑启动后持续上传，无需人工填表。通用采集配置约每秒更新一次预览，首帧及之后每分钟归档一张。海康逐面配置默认每 0.5 秒更新一次预览，按下拍摄键才归档原图。
- **实时展示**　接收端可切换多路总览和单路画面，也能查历史记录。看板通过 SSE 接收变更通知，并用周期轮询补充同步。
- **本地数据库**　默认使用 SQLite，也支持 PostgreSQL。共 10 张业务表，其中 `iv_camera_minutes` 按工位、相机和分钟统计接收帧数、预览更新次数、归档次数和图片字节数。
- **后端接口**　Python FastAPI 提供 49 组 HTTP 方法与路径。相机预览通知通过 SSE 送达后，前端只查 `GET /api/v1/cameras/live`，按版本加载需要的图。检测结果、归档或传感器变化才触发全量刷新，并保留定时同步。
- **可选云存储**　局域网部署无需购买云服务器。配置阿里云 OSS 后可以保存归档文件，也可按工位导出并上传业务数据 JSON。数据库仍由接收端管理。

## 二、实际运行效果

下图是三个独立模拟采集进程同时上传时的浏览器实测截图。左上角的原版相机下拉框可选择“多路总览”、`PC-01`、`PC-02` 或 `PC-03`，双击画面可放大。

![原版看板同时显示三路模拟采集画面和本地归档记录](docs/多机联调.png)

定时归档照片默认处于待判定状态。接收算法结果或人工判定后才计算良率。若多台电脑拍摄同一件零件，需由产线程序提供统一的 `pid` 和各自的 `side`。

<details>
<summary>查看六面照片、3D 模型、模拟判定与传感数据</summary>

![六面演示和传感器读数实测](docs/看板实测.png)

</details>

## 三、下载完整项目

| 文件 | 用途 |
|---|---|
| [完整交付包 ZIP](https://github.com/showfaker1/inspection-platform/raw/refs/heads/codex/downloads-v2.1.0/inspection-platform-windows-x64.zip) | 接收端使用。含前后端源码、数据库建表逻辑、采集程序、离线依赖、说明和原版前端参考文件 |
| [相机采集端 ZIP](https://github.com/showfaker1/inspection-platform/raw/refs/heads/codex/downloads-v2.1.0/inspection-camera-windows-x64.zip) | 分发给每台连接相机的电脑。设备令牌单独配置 |
| [数据库与阿里云 OSS 配置](docs/数据库与阿里云OSS配置.md) | 数据库选择、局域网部署、OSS 配置、试用额度和费用估算 |
| [架构与源码导读 HTML](https://github.com/showfaker1/inspection-platform/raw/refs/heads/main/docs/架构与源码导读.html) | 下载后用浏览器打开，可离线搜索接口、函数、表名和源码。完整包中也有该文件 |
| [逐文件说明](docs/逐文件说明.md) | 了解项目目录、每个文件的职责与维护入口 |
| [架构与调用流程](docs/架构与调用流程.md) | 追踪请求从控制器、服务层到仓储和数据库的过程 |
| [接口说明](docs/后端与设备接口.md) · [接口索引](docs/接口索引.md) | 设备上报格式、查询参数、权限和控制器位置 |

[下载 SHA-256 校验清单](https://github.com/showfaker1/inspection-platform/raw/refs/heads/codex/downloads-v2.1.0/SHA256SUMS.txt) · [查看全部发布文件](https://github.com/showfaker1/inspection-platform/tree/codex/downloads-v2.1.0)

两个 ZIP 都包含 `SHA256SUMS.txt`。请使用原始发布包进行分发，避免将运行过的目录、实际数据库、设备令牌或云密钥发给其他人。

## 四、怎么启动

需要 **Windows x64 和 Python 3.13 x64**。安装 Python 时加入 PATH，将 ZIP 完整解压到本机可写目录，双击对应的启动文件。首次启动会自动准备虚拟环境并安装依赖。

| 使用场景 | 双击运行 |
|---|---|
| 暂时没有相机，在一台电脑模拟三台电脑上传 | `start_multicam_demo.cmd` |
| 正式接收端电脑 | `start_receiver.cmd` |
| 同机接海康相机并打开正式看板 | `start_hik.cmd` |
| 总电脑接海康相机并接收局域网上传 | `start_hik.cmd --receiver` |
| 各台相机采集电脑 | `client/start_camera.cmd` |
| 单机正式系统 | `start.cmd` |
| 体验六面照片、3D 模型和传感器数据 | `start_simulation.cmd` |

| 登录环境 | 用户名 | 密码 |
|---|---|---|
| 正式系统，空库首次建号 | `admin` | `12345678` |
| 模拟系统 | `demo` | `DemoPreview2026!` |

> **正式使用前请修改默认密码。** 已有账号的密码不会在重启时重置。接收入口使用 HTTP，仅限可信隔离的局域网。请勿将 8080、8090、8765 端口映射到公网。

### 先在一台电脑试运行

1. 双击 `start_multicam_demo.cmd`，等服务启动后访问 [本机看板](http://127.0.0.1:8080/login)。
2. 用模拟账号登录，等待三路画面上传。在相机下拉框选择“多路总览”，在数据库页面核查待判定照片。
3. 在启动窗口按 Ctrl+C 停止服务，再切换其他模式。三机联调库、六面演示库与正式库相互隔离。

### 再接入现场电脑

1. 接收机运行 `start_receiver.cmd`，选择同一局域网的私网 IPv4。用正式账号在接收机登录看板，记下窗口显示的上传地址和工位。
2. 各台采集机解压相机采集端 ZIP，复制 `client/camera.ini.example` 为 `client/camera.ini`。各机的 `server` 和 `station` 相同，`camera_id` 分别填写 `PC-01`、`PC-02` 等。USB 相机通常从 `source = 0` 开始。
3. 通过可信方式把接收机生成的 `backend/instance/device-token.txt` 单独分发到对应采集机的 `client/device-token.txt`，然后双击 `client/start_camera.cmd`。
4. 接收机在原看板上查看各路预览、归档和统计。断线后采集端会重连，断线期间的画面不会补传。详细设置见 [相机采集说明](client/README.md)。

## 五、验证范围

已使用本机三个独立模拟采集进程进行浏览器联调，并分别通过 SQLite 和独立 PostgreSQL 16 测试库验收。真实相机、现场网络及真实 OSS 账号仍需部署后验证。系统接收外部检测结果，未内置现场缺陷识别算法。详见 [验收记录](docs/验收记录.md)。

## 开发补充

### 单图接口示例


现场采集程序按工位配置设备令牌。默认工位为 `ST-03`，本机默认令牌见 `backend/instance/device-token.txt`。登录密码、设备令牌和 OSS 凭据用途不同。下面的命令会向**当前正式工位**写入一条真实业务记录，请将文件换成实际照片，编号换成流水线本次检测使用的唯一编号。

```powershell
$env:INSPECT_URL = "http://127.0.0.1:8080"
$env:INSPECT_TOKEN = (Get-Content .\backend\instance\device-token.txt -Raw).Trim()
.\.venv\Scripts\python.exe -m client.inspect_client --station ST-03 frame .\front.jpg --camera-id CAM-01 --pid P-0001 --side front --name 法兰盘
```

若要将不同相机的照片合并到同一件零件，采集软件需使用统一的零件编号，分别提供 `front/back/left/right/top/bottom`。只上传图片时保持待判定，外部算法通过 `POST /api/v1/results` 提交结果后，合格率才更新。也可由操作员在数据库页面编辑判定。项目包含数据接入和复核功能，未内置现场缺陷识别算法。

[现场采集说明](client/README.md) 包含 USB、RTSP、传感器和 Python 调用方法。模拟与图片上传不依赖 OpenCV，采集启动脚本会从 wheels 离线安装 OpenCV 和 NumPy。仅接入最新帧、按件归档和 MJPEG 预览，连续录像、相机硬件同步及特定厂商 SDK 需结合现场设备。

### 数据库和云存储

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

### 开发和验收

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
