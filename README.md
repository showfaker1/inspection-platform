# 流水线零件检测平台 · 双工位质检

一条线用两台电脑。**电脑 A 拍外观，电脑 B 拍尺寸并运行接收服务、数据库和看板。** 操作员在 B 机上同时看两路画面，按工件编号发起拍照、核对移交、查看两站原图和复测历史。旧版六面采集、模型和单站记录保留在「六面看板」。

## 下载双工位版 v2.2.0

| Windows x64 安装包 | 适用电脑 |
|---|---|
| [B 端完整工程 ZIP](https://github.com/showfaker1/inspection-platform/raw/refs/heads/codex/downloads-v2.2.0/inspection-platform-windows-x64.zip) | 总控电脑，含双路看板、后端、建表代码、尺寸采集程序和离线依赖。单机模拟只需这个包 |
| [A 端外观采集 ZIP](https://github.com/showfaker1/inspection-platform/raw/refs/heads/codex/downloads-v2.2.0/inspection-camera-windows-x64.zip) | 连接外观相机的电脑，含采集程序、配置模板和离线依赖。设备令牌由 B 端单独分发 |

[SHA-256 校验清单](https://github.com/showfaker1/inspection-platform/blob/codex/downloads-v2.2.0/SHA256SUMS.txt) · [本版源代码](https://github.com/showfaker1/inspection-platform/tree/v2.2.0) · [查看下载目录](https://github.com/showfaker1/inspection-platform/tree/codex/downloads-v2.2.0)

请先安装 Python 3.13 x64 并完整解压。真实相机的厂商驱动和 SDK 需单独安装。模拟模式可以直接运行，不需要相机。下载包中不含现场数据和设备令牌。

## 快速启动

| 想做什么 | 从哪里开始 |
|---|---|
| 先在一台电脑试用 | 双击 `start_dual_demo.cmd`，打开 [模拟看板](http://127.0.0.1:8180/)，用 `demo` / `DemoPreview2026!` 登录 |
| 两台电脑先测网络和收图 | B 机运行 `start_dual_pair_demo.cmd`，A 机按下方步骤运行 `client\start_defect.cmd --simulate` |
| 接入两台真实相机 | B 机运行 `start_dual.cmd`，A 机运行 `client\start_defect.cmd`。新建正式库默认 `admin` / `12345678`，首次使用请改密。已有账号沿用原密码 |
| 查设备配置、请求参数和数据库 | [采集端配置](client/README.md) · [双工位接口与数据库](docs/双工位接口与数据库.md) · [数据库与阿里云 OSS](docs/数据库与阿里云OSS配置.md) |

## 两台电脑如何配合

```text
电脑 A · 外观站                              电脑 B · 尺寸站和总机
工业相机 1 → A 采集程序 ── 预览 / 领任务 / 交原图 ──┐
            本地待传队列                           ↓
                                           设备接收入口 ← B 采集程序 ← 工业相机 2
                                                   ↓
                                            FastAPI 业务服务 ←→ 本机双路看板
                                                ├─ 关系数据库
                                                └─ 照片归档（本机或 OSS）
```

- A、B 采集程序各用一个独立设备令牌，主动向接收入口发请求。A 不需要安装数据库或开放入站端口，也不持有 B 的管理员密码。
- 两站默认约每秒上传一次小图，预览只保留最新帧。看板约每 1.2 秒查询一次状态。点击拍照后采集程序领取任务，再取一张新图，先在本机排队，再传原分辨率 JPEG。页面显示「已归档」后才能复核。
- 当前由人确认工件到位、触发拍照并判定外观。尺寸站由人录入量具实测值和上下限，服务端按公差复核。**尚未实现从照片自动测量、自动识别缺陷或控制机械臂。** 现场请在工件放稳后再拍，等本次原图回传后再移动工件。
- 两路预览和「最近拍摄」仅供监看。需要确认某件产品时，查看「同件追溯」里的归档原图、拍摄时间和判定记录。

## 先跑通一件工件

用 Windows x64 和 Python 3.13 x64，在本机可写目录解压完整工程，保留 `wheels` 文件夹。启动脚本会准备虚拟环境、安装依赖并构建静态前端。单机模拟无需相机或 SDK。初次启动是空库，拍照才会生成记录。

1. 在 B 机启动 `start_dual_demo.cmd`。两路都显示「模拟 · 实时预览」、在线且接收时间更新后，输入新编号，例如 `LOT-001`，点击「外观拍照」。
2. 在「同件追溯」点击「复核外观」，核对照片，选择「外观通过」或「外观不合格」。不合格会终止流转，可登记已人工剔除或处置失败，系统不会向机械臂发命令。
3. 对通过件，在 B 站核对实物编号，输入或扫描 `LOT-001`，点击「核对移交」并确认收到。未通过、未移交或编号不一致时，不能直接进入尺寸采集。
4. 在 B 站点击「尺寸拍照」，原图回传后点击「录入尺寸」。例如在模拟库中填内径 `32.01 mm`、下限 `31.95`、上限 `32.05`。可添加多项，任意一项超限即为 NG，等于边界仍为 OK。上述数字仅供联调。
5. 选中该编号，查看 A、B 两张照片和流转记录。点击「查看全部采集」核查历史。复拍会保留之前的原图与判定，同一件在汇总中只计一次。外观一旦移交或确认剔除，就不能再改外观。
6. 合格率为已合格件数除以已判定件数。在检包括待移交，超时和拍摄失败单列异常。列表默认显示最近 100 件及待移交、已移交待拍件，旧件按完整编号查询。「导出列表」导出当前筛选结果，完整业务留存请用管理员「备份」。

## 两台电脑分开部署

请使用上方 v2.2.0 的两个包，或用同版本的源码与离线依赖。下方 v2.1.0 下载链接仅用于旧流程。两机时钟应保持同步。下面的 `192.168.1.20` 仅为示例，请替换为 B 机与 A 机互通的私网 IPv4。

| 项目 | 两机模拟 | 两机正式 |
|---|---|---|
| B 端启动 | `start_dual_pair_demo.cmd` | `start_dual.cmd` |
| B 端本地看板 | `http://127.0.0.1:8180/` | `http://127.0.0.1:8080/` |
| A 配置文件，在 `client` 下 | `defect.demo.ini` | `defect.local.ini` |
| A 配置内的 `server` | `http://192.168.1.20:8190` | `http://192.168.1.20:8090` |
| B 默认生成的 A 专用令牌文件 | `simulation\dual-pair\dual-a-demo-token.txt` | `backend\instance\dual-a-token.txt` |
| A 端在 `client` 目录执行 | `.\start_defect.cmd --simulate` | `.\start_defect.cmd` |
| 停止 B 端 | `.\stop_dual.cmd pair` | `.\stop_dual.cmd` |

1. **先启动 B。** 正式接海康时，先在各自电脑上安装 MVS 运行库、USB3 Vision 驱动及 Python 开发示例，关闭占用相机的调焦工具。将 [尺寸站配置](client/dimension.ini.example) 复制为 `client\dimension.local.ini`，核对实际型号与序列号。模拟时跳过这一步。启动后按窗口提示选择 B 的局域网地址。
2. **再启动 A。** 将 [外观站配置](client/defect.ini.example) 复制为表中对应文件，修改 `server`。正式使用时核对相机配置。将 B 端生成的 **A 专用**令牌文件私下复制到 A 的 `client` 目录，保持文件名不变。不要把 B 端令牌、数据库、`.env` 或云密钥发到 A 机。
3. **检查通信。** 在 A 机访问 B 接收地址后加 `/health`，应看到 `inspection-receiver`。再启动 A 程序，从 B 机看两路接收时间和同一编号的两张归档图。健康检查只验证地址和端口，不能证明鉴权和拍照成功。接收端使用明文 HTTP，只用于可信隔离局域网。只允许必要的设备访问接收端口，不要将看板、数据库或 API 映射到公网。
4. **停机或切换模式。** A 端按 Ctrl+C，B 端按表中方式停止。单机模拟另用 `.\stop_dual.cmd demo`。单机与两机模拟使用不同数据目录，默认端口相同，切换前先停原模式。正式入口与旧版 `start_hik.cmd`、`start_receiver.cmd` 共用端口，请勿同时启动。

## 数据、异常和后续开发

正式模式默认使用 `backend/instance/inspection.sqlite` 和本地对象目录，沿用既有账号及旧表，新增 `iv_dual_parts`、`iv_dual_tasks`、`iv_dual_events`、`iv_dual_cameras` 四张表。可切换 PostgreSQL 或用私有 OSS 保存原图，采集端始终只连接 B 机。首次在已有库上启用前，请停服备份数据目录及对象。模拟模式单独使用 `simulation/dual` 或 `simulation/dual-pair`，不会读取正式库或 OSS。

采集任务从发起起 60 秒内有效。网络中断时，已拍原图随原任务号补传。过期、冲突的回执会被隔离，现场应先确认工件编号和位置，再主动复拍。预览掉帧不补传。任务重试以服务端记录为准，重启后可按编号查原图。

| 维护位置 | 职责 |
|---|---|
| [启动器](run.py) · [双站运行配置](dual_runtime.py) | 管理 Web、API、接收端和相机进程，隔离令牌与数据目录 |
| [采集程序](client/dual_agent.py) · [离线队列](client/dual_queue.py) | 主动预览、领单、拍照、重试。`on_capture` 是将来对接本地算法的入口 |
| [控制器](backend/app/controllers/dual.py) · [业务服务](backend/app/services/dual.py) | 会话权限、设备身份、工序约束、判定与移交 |
| [数据模型](backend/app/models/dual.py) · [仓储](backend/app/repositories/dual.py) | 表结构、请求校验、事务、事件追溯与统计 |
| [页面](web/templates/dual.html) · [接口调用](web/static/dual.js) · [样式](web/static/dual.css) | 双路预览、拍照、人工复核、按编号追溯。执行 `python -m web.build` 更新 `web/dist` |

`POST /api/v2/integrations/{agent,algorithm,robot,report}` 分别预留智能体、算法、机械臂和报告接口。登录后调用返回 HTTP 501，未接入 Coze、语音、传送带到位信号或真实执行器。设备上传和人工判定已独立可用。接口示例、会话权限、状态转换与备份范围见 [双工位接口与数据库](docs/双工位接口与数据库.md)。

本版已在 Windows 本机用两个独立模拟采集进程和真实 HTTP 接口联调，覆盖两站通过、不同工序不合格、待移交、编号不符与阈值边界。模拟照片只验证传输、存储和操作流程，现场两台电脑与两台工业相机仍需联机验收。可在 B 端项目根目录执行以下测试。

```powershell
.\.venv\Scripts\python.exe tests\test_dual_client.py
.\.venv\Scripts\python.exe tests\test_dual_flow.py
.\.venv\Scripts\python.exe tests\test_receiver.py
```

---

## 旧版兼容说明 · 海康实机版 v2.1.0

以下为原有多路监控、单站六面采集和模型功能的使用说明，使用 `/api/v1` 和单独的业务表。旧截图、接口数量、验收记录和下载地址只对应旧版本。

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

## 一、旧版多路监控架构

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

[查看旧版三路模拟采集和本地归档截图](https://github.com/showfaker1/inspection-platform/blob/04073d6/docs/多机联调.png)

定时归档照片默认处于待判定状态。接收算法结果或人工判定后才计算良率。若多台电脑拍摄同一件零件，需由产线程序提供统一的 `pid` 和各自的 `side`。

<details>
<summary>查看六面照片、3D 模型、模拟判定与传感数据</summary>

[查看旧版六面演示和传感器读数](https://github.com/showfaker1/inspection-platform/blob/04073d6/docs/看板实测.png)

</details>

## 三、下载旧版 v2.1.0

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

## 四、旧版启动方式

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

## 五、旧版验证范围

已使用本机三个独立模拟采集进程进行浏览器联调，并分别通过 SQLite 和独立 PostgreSQL 16 测试库验收。真实相机、现场网络及真实 OSS 账号仍需部署后验证。系统接收外部检测结果，未内置现场缺陷识别算法。详见 [验收记录](docs/验收记录.md)。

## 单站开发补充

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
