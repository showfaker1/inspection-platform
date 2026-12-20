# 多台电脑各接一台相机，共用一个看板

## 海康工业相机的接入步骤

1. 在每台连接海康相机的电脑安装 Windows 64 位 Python 3.13 和厂商的 [MVS](https://www.hikrobotics.com/en/machinevision/service/download/)，勾选 USB3 Vision 驱动、64 位运行库和 Python 开发示例。用 MVS 试拍后关闭取流。驱动和 MVS 不随工程包一起分发。
2. 总电脑双击 `start_receiver.cmd`，选择采集电脑能到达的局域网 IPv4。若总电脑也连接相机，改用 `start_hik.cmd --receiver`。只在同机试用时双击 `start_hik.cmd`，此时上传端口只绑定本机。
3. 在每台远端采集电脑把 `client/hik.ini.example` 复制成 `client/camera.ini`，填写总电脑显示的地址和工位。把总电脑的 `backend/instance/device-token.txt` 私下复制为采集电脑的 `client/device-token.txt`。若总电脑改用自定义工位令牌，请配置对应值。切勿公开令牌、数据库或登录 Cookie。
4. 例如总电脑地址为 192.168.1.20，三台电脑可按下表分配。各机用 `source = hikrobot`，修改 `[hikrobot]` 中的型号。相机编号按采集位置分配，同工位不能重复。只有当前电脑接了多台同型号相机时才必须填 `serial`。

| 采集端 | server | station | camera_id | side |
|---|---|---|---|---|
| A | http://192.168.1.20:8090 | ST-03 | PC-01 | top |
| B | http://192.168.1.20:8090 | ST-03 | PC-02 | front |
| C | http://192.168.1.20:8090 | ST-03 | PC-03 | left |

5. 双击各自的 `client/start_camera.cmd`。在总电脑本机打开 `http://127.0.0.1:8080/`，登录对应工位，点击「多视图」或切换相机。仅在可信隔离网络使用明文 HTTP，远端采集电脑不要填回环地址。网络排查可从采集电脑打开总电脑的 `http://192.168.1.20:8090/health`，按实际 IP 替换。

### 相机设置和存储

- 单机联动配置使用 `client/hik.local.ini`，不存在时读取 `hik.ini.example`。联动启动时由总电脑提供地址、工位和令牌。独立采集电脑使用 `camera.ini`。换机后找不到 SDK 时配置 `sdk_dir` 或环境变量 `INSPECT_HIK_SDK`，该目录下需包含 `runtime/Win64_x64/MvCameraControl.dll` 和 `Development/Samples/Python/MvImport`。也支持已安装的 MVS 环境变量。仅供本机的运行库可放到 `client/hik_sdk`。
- 海康配置默认临时曝光 14 ms，留空则保留相机曝光。使用连续模式，程序不改触发方式。采集线程仅保留最新图，默认约 0.5 秒一次预览，按比例缩至 960×600 以内，以 JPEG 和采集时间上传。断线重连时等待新图，不补传中间预览。关闭程序前用 Ctrl+C 或同机的 `stop_hik.cmd` 正常退出。
- 海康配置默认 `archive_seconds = 0`。SQLite 的 `iv_cameras` 保留各路最新图，`iv_camera_minutes` 按工位、编号和分钟记录上传、更新、归档次数及总字节数。改为 60 会把首张及后续约每分钟一张按原尺寸压缩归档，单图不超过 8 MiB。每次定时归档生成独立待判编号，翻面拍摄请保持 0。
- **单机逐面拍摄**　同一件只建一个编号，翻到选中面，等画面稳定后按空格。窗口提示拍摄中时保持实物不动。收到已保存提示后再翻面。缩略图表示已存，点选后可以确认重拍。如果编辑了零件编号，请先移开输入焦点。下一件点击「新编号」。
- 本版海康端在上传间隔不大于 3 秒时声明原图能力。选「原尺寸拍摄」时，看板通过 `POST /camera/snapshot` 请求抓拍。接收端在下一次预览回执中下发一次性编号，采集端收到后另取新帧，上传原尺寸 JPEG。每次请求最多等待 10 秒，超时请先核实已存照片再重拍。默认使用单个 API 进程，抓拍请求不跨进程共享。只有显示「保存预览图」的旧版或其他采集端才从最新缩略图抓拍。
- 六面属于同一零件时，在「采集」里选同一编号、切换相机或翻面再保存。自动产线应使用条码或 PLC 给出的同一 `pid`，各端用 `InspectClient.frame(..., pid=同一编号, side=各自视角)`；不要依赖各机独立的定时照片编号合并零件。
- 上传入口为 `POST /api/v1/frames`，用 Bearer 设备令牌和 multipart 表单。接收电脑校验工位、图像和时间，防止迟到画面覆盖新帧。模型、判定和传感器分别走 `/api/v1/models`、`/api/v1/results`、`/api/v1/telemetry`。看板使用登录会话、SSE 和相机元数据，不持有上传令牌。

## 通用 USB 和 RTSP 配置

指定一台电脑做**接收端**，只在这台电脑启动 `start_receiver.cmd`、登录看板和保存资料。其他电脑做**采集端**，每台接一只 USB 相机或一路 RTSP 流，分别启动 `client\start_camera.cmd`。

要让画面出现在同一个看板，所有采集端都要填**相同的接收地址和工位**，使用该工位的设备令牌，**每台的相机编号必须不同**。两台电脑各自的第一只 USB 相机都可以是 `source = 0`。

| 电脑 | 在这台电脑运行 | 工位 | 相机编号 | 视角 |
|---|---|---|---|---|
| 接收电脑 | `start_receiver.cmd` | `ST-03` | 不需要 | 查看所有已上报的相机 |
| 采集电脑 A | `client\start_camera.cmd` | `ST-03` | `PC-01` | `front` 正面 |
| 采集电脑 B | `client\start_camera.cmd` | `ST-03` | `PC-02` | `top` 顶面 |
| 采集电脑 C | `client\start_camera.cmd` | `ST-03` | `PC-03` | `left` 左面 |

下文示例假设接收电脑的私网 IPv4 为 `192.168.1.20`。请换成接收窗口实际打印的地址。Windows 命令示例默认在解压后的项目根目录用 PowerShell 执行。

## 第一步　在接收电脑启动看板

1. 把干净的项目包解压到可写目录，推荐 Windows x64 与 Python 3.13 x64。若已经开着本机服务或模拟模式，先在原窗口按 Ctrl+C 停止。
2. 双击根目录的 `start_receiver.cmd`。按提示选择与采集电脑互通的网卡地址。若有多个网卡，可用 `ipconfig` 核对。也可以运行下方命令固定地址与端口。

   ```powershell
   .\start_receiver.cmd --lan-ip 192.168.1.20 --lan-port 8090
   ```

3. 保留接收窗口。在接收电脑打开 [本机登录页](http://127.0.0.1:8080/login)，使用绑定到目标工位的账号。初始账号以启动窗口提示为准，首次正式使用后请修改初始密码。新注册的账号会分配独立工位，可能看不到原工位的相机。
4. 记下窗口显示的上传地址和工位。默认设备令牌文件为 `backend\instance\device-token.txt`。若接收端用环境变量指定了令牌或工位单独分配了令牌，请使用实际生效的那一份。只把采集所需的工位令牌安全交给相应电脑，勿分发管理员密码、数据库、OSS 密钥或整个已运行的服务目录。

默认端口用途如下。

| 地址 | 用途 | 可访问范围 |
|---|---|---|
| `http://192.168.1.20:8090` | 设备上传和 `GET /health` 连通性检查 | 指定网卡上的接收入口 |
| `http://127.0.0.1:8080` | 浏览器看板和管理页面 | 接收电脑本机 |
| `http://127.0.0.1:8765` | 后端 API | 接收电脑本机 |

**8090 端口不提供看板页面。** 从采集电脑访问根路径收到 404 属于预期行为。该入口仅开放图片、模型、传感器、检测结果四类设备写入和健康检查。HTTP 明文会传输图片和令牌，只适合可信隔离网络。若需要防火墙放行，请将范围限制在接收电脑的指定端口和采集电脑地址。不要把这些端口直接映射到公网。

## 第二步　在每台采集电脑填写配置

从干净的项目包复制 `client` 和 `wheels` 两个同级目录，保留目录结构。首次使用时，将 [camera.ini.example](camera.ini.example) 复制为 `client\camera.ini`，按 UTF-8 保存。将设备令牌单独放到 `client\device-token.txt`，文件里只写令牌本身。若已有 `INSPECT_TOKEN` 环境变量，它会优先于文件。

```ini
[camera]
server = http://192.168.1.20:8090
station = ST-03
camera_id = PC-01
source = 0
side = front
interval = 1
archive_seconds = 0
```

- `server` 只填服务地址，末尾不加 `/api/v1/frames`。采集电脑填 `127.0.0.1` 会连接它自己。
- `camera_id` 在同一工位内唯一，必须以英文字母或数字开头，最多 48 位，可包含点、下划线和连字符。编号冲突会让不同相机交替覆盖同一路预览。
- `source` 为本机摄像头索引。网络相机可用 `source = @CAMERA_RTSP`，由同一个 PowerShell 窗口中的 `CAMERA_RTSP` 环境变量提供完整 RTSP 地址。带账号的地址必须用这种方式传入。
- `side` 填 `front`、`back`、`left`、`right`、`top` 或 `bottom`。这里指定的是这张照片代表的视角。
- `interval` 是目标上传间隔，单位为秒。首次建议设为 1。网络、取帧和编码耗时都会影响频率。超过 30 秒没有更新时，看板可能显示离线。
- 上面为便于首次联调将 `archive_seconds` 设为 **0**，仅更新预览。随包的配置示例默认 **60**，会从第一张起创建归档记录。保存配置后重启采集脚本才会生效。

## 第三步　先用模拟图片验证连接

在每台采集电脑执行下方命令。请先选用测试接收端和独立测试编号，例如 `TEST-PC-01`，并将 `archive_seconds` 改成 0。

```powershell
Invoke-RestMethod -Uri "http://192.168.1.20:8090/health"
.\client\start_camera.cmd --simulate --cycles 3
```

健康检查应返回 `ok = true` 和 `service = inspection-receiver`。第二条命令通过正常上传接口发送三张带 SIMULATED 标记的示意图，随后退出。要让两台采集电脑持续上传，可在每台运行 `.\client\start_camera.cmd --simulate`，按 Ctrl+C 退出。

在接收电脑的看板上打开相机列表。同工位有两路及以上时，选择 **多路总览** 查看拼图，或切换到单个相机编号核对视角。总览按相机编号排序，每组最多六台，超过六台时可选择“多路总览-2”等后续分组。拼图只供查看，不会作为零件照片归档。

单台停止上传约 30 秒后，其画面会变灰并标为 OFFLINE。组内仍有其他相机在线时，总览仍可显示在线。接收模式默认启用总览，若接收端显式设置了 `INSPECT_MULTI_VIEW=0`，则只显示单路选项。

**`--simulate` 只替换图像来源，仍会写入配置中的接收端。** 即使关闭归档，预览仍会更新。开启归档时会创建待判定记录。若只想在本机看完整演示，可单独使用根目录的 `start_simulation.cmd`，它有独立数据库和模拟进程，不开放 8090 端口。

## 第四步　切换到真实相机

请先确认允许采集和传输该区域的画面。检查取景范围、人员隐私、驱动、相机占用和磁盘可用空间，校准各台电脑的时钟。恢复实际相机编号和视角，双击 `client\start_camera.cmd` 或执行下方命令。**省略 `--simulate` 后会打开设备并上传真实画面。**

```powershell
.\client\start_camera.cmd
```

使用 RTSP 且在配置中写了 `source = @CAMERA_RTSP` 时，在同一个 PowerShell 窗口执行以下两行。请确认网络相机与本机 OpenCV 支持对应的编码和协议。

```powershell
$env:CAMERA_RTSP = [System.Net.NetworkCredential]::new("", (Read-Host "输入完整 RTSP 地址" -AsSecureString)).Password
.\client\start_camera.cmd
```

启动脚本先使用项目根目录的 `.venv`，其次使用 `client\.venv`，必要时在采集电脑创建后者。模拟输入需要 requests 和 Pillow，真实相机需要 requests、OpenCV 和 NumPy。脚本仅从相邻的 `wheels` 目录离线安装缺失依赖。若提示没有可用版本，请核对 Python 3.13 x64 及安装包是否齐全，或在采集端选用的虚拟环境中提前安装对应依赖。

## 定时归档、断线和多面照片

| 设置或情况 | 实际行为 |
|---|---|
| `archive_seconds = 0` | 每个相机编号保留最新预览，不新增零件档案 |
| `archive_seconds = 60` | 首帧即归档，之后在到期的下一次采样归档。重启后第一张也会归档 |
| 相机或网络断开 | 持续模式逐步延长重试间隔，最长 30 秒。取流和上报分别重试，恢复后继续取新帧 |
| `--cycles 3` | 仅做有限次验收，上传未确认或取帧失败时结束并提示错误 |

每次定时归档都使用独立 PID，包含相机编号前缀、UTC 收帧时间和随机后缀。每分钟一张时，连续一天每台约 1,440 条记录。若平均每张为 500 KB，3 台每天约占 2.16 GB，另有数据库及备份开销。按需调整周期，定期检查剩余空间。

采集端只在内存保留最新帧，不连续录像，也没有离线补传队列。掉线期间的画面可能丢失。网络响应丢失时，服务器可能已经保存前一张照片，请检查归档记录。按 Ctrl+C 停止采集。退出后可执行 `$env:CAMERA_RTSP = $null` 清除当前窗口中的 RTSP 地址。

**同工位的多路预览不会自动合并成同一件零件的六面图。** 定时照片各自处于待判定状态，不会自动产生合格结论。要把多台电脑拍摄的照片归到同一件，请由扫码枪、产线控制程序或操作员统一分配同一个 PID，各台按不同 `side` 调用下文的单图接口。六面图齐全后再由检测程序或操作员提交判定。时间同步只便于对照画面，严格同步曝光需要设备支持。

## 出现问题时先查这些项

| 现象 | 检查办法 |
|---|---|
| `/health` 连不上 | 核对接收窗口是否在运行、实际网卡 IP、端口、内网隔离和防火墙 |
| HTTP 401 或 403 | 核对工位、设备令牌、来源地址，以及旧的 `INSPECT_TOKEN` 是否覆盖了文件 |
| 上传成功但看板为空 | 确认登录账号所属工位、相机编号以及最近 30 秒是否持续上报 |
| 预览提示已有较新画面 | 排查编号冲突和系统时钟偏差。后端按采集时间避免旧帧覆盖新帧 |
| 模拟正常、真机无画面 | 核对 USB 索引、相机权限、其他占用相机的应用，或检查 RTSP 地址、解码支持与设备网络 |

## 其他接入方式与 Python SDK

下面保留单图、同一台电脑多相机和检测程序的调用方法。这些示例使用 `INSPECT_URL`、`INSPECT_TOKEN` 或 Python 参数，不会自动读取 `camera.ini` 和旁边的令牌文件。

在项目根目录打开 PowerShell。以下命令使用 Python 3.10 或更新版本，默认工位为 `ST-03`。本机调试可直接连 API 的 8765 端口，或使用网页网关的 8080 端口。云端请将地址换成已部署且证书有效的 HTTPS 域名。

### 配置 SDK 连接

```powershell
python -m pip install requests Pillow
$env:INSPECT_URL = "http://127.0.0.1:8765"
$env:INSPECT_TOKEN = [System.Net.NetworkCredential]::new("", (Read-Host "输入设备令牌" -AsSecureString)).Password
```

使用服务端给对应工位签发的设备令牌。脚本从当前进程环境读取令牌，请勿粘贴到源代码、截图或命令参数。客户端校验 HTTPS 证书，拒绝跨站跳转，明文 HTTP 仅允许回环和私网 IP。每项命令都可用 `--url` 指定地址。

### 先在独立演示环境验证

请将演示环境的地址、令牌和数据库与生产环境隔离。以下命令会写入模拟零件和传感数据。

```powershell
python -m client.demo --station ST-03
python -m client.feed --station ST-03 --cycles 6
```

第一条命令写入三个固定编号、十八张带有 SIMULATED 标记的图、三件 GLB 模型和两路传感读数。再次执行更新同一工位的相同编号。空工位上应有 3 件零件，其中 2 件合格、1 件不合格。第二件的红圈标注漏钻位置。图片和模型均由程序生成，结果由模拟器预设。

![三件模拟零件的六个视角](demo-views.png)

第二条命令先更新这三条记录，再每 2 秒发送两路随机遥测和一路相机预览。六次覆盖六个视角。删除 `--cycles 6` 可持续运行，按 Ctrl+C 结束。持续运行时网络故障会自动重试，最长等待 60 秒。调整 `--interval` 可改变每次发送的间隔。

### 手动上传单张图片

```powershell
python -m client.inspect_client --station ST-03 frame .\front.jpg --camera-id CAM-front
python -m client.inspect_client --station ST-03 frame .\front.jpg --camera-id CAM-front --pid P-0001 --side front --name 法兰
python -m client.inspect_client --station ST-03 frame .\top.png --camera-id CAM-top --pid P-0001 --side top --name 法兰
```

第一条仅刷新预览。单张图片不超过 8 MiB 和 2400 万像素。归档时同时指定 `--pid` 和 `--side`，同一件零件各面共用同一个 PID。可选 `--captured-at "2026-01-01T09:00:00.250Z"` 传入实际拍摄时间。ID 必须以英文字母或数字开头，最多 48 位，可含点、下划线和连字符。支持的视角为 `front`、`back`、`left`、`right`、`top`、`bottom`。

### 在同一台电脑接入 USB 或 RTSP 相机

仅相机模式依赖 OpenCV。以下命令会访问你指定的设备，请先核对设备索引与安装视角。

```powershell
python -m pip install opencv-python
python -m client.inspect_client --station ST-03 live --camera front=0 --interval 2
python -m client.inspect_client --station ST-03 live --camera front=0 --camera top=1 --once P-0002 --name 法兰
```

单路和多路都可持续预览。输入零件编号后回车，或直接回车生成编号，即可触发一次多面归档。输入 `q` 后回车退出。指定 `--once` 时采集一组并退出。每个视角只能指定一次，每个设备应只对应一个视角。

RTSP 流可通过环境变量传入。含账号或密码的地址必须通过环境变量传递，留意设备驱动自身的日志设置。

```powershell
$env:TOP_RTSP = [System.Net.NetworkCredential]::new("", (Read-Host "输入顶部相机的 RTSP 地址" -AsSecureString)).Password
python -m client.inspect_client --station ST-03 live --camera front=0 --camera top=@TOP_RTSP --interval 2
```

相机线程连续读流。每次触发先取齐新帧，再依次上传并显示主机收帧时间差。该时间差包含网络和解码延时。需要严格同步曝光时，应使用设备硬件触发和相机时间戳。某路中途上传失败时，核对已保存视角，并复用同一 PID 补传。请保持零件位置不变。

### 接入已有检测程序

在检测程序拿到实际传感值和判定后调用下列接口。示例中的变量由现场程序提供。状态 `1` 表示合格，`0` 表示不合格。

```python
from client.inspect_client import InspectClient

with InspectClient(station="ST-03") as api:
    api.frame("CAM-front", jpeg_bytes, pid=part_id, side="front",
              name=part_name, captured_at=capture_time_iso)
    api.telemetry("ENV-01", temperature_c=temperature, humidity_pct=humidity)
    api.telemetry("LINE-01", line_speed_mps=speed, pressure_mpa=pressure)
    api.result(part_id, passed, part_name, test_data=measurement_text, defect_info=defect_text)
```

相机脚本仅采图和上传。检测程序应在各面图片齐全后按同一个工位、PID 提交最终结论。传感字段可按需提供，还支持 `illuminance_lux` 和 `takt_s`。

退出前可在当前 PowerShell 中执行 `$env:INSPECT_TOKEN = $null` 和 `$env:TOP_RTSP = $null` 清除环境变量。
