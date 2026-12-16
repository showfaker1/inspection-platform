# 一台接收机、多台相机与阿里云 OSS 配置

**先把局域网跑通。** 一台常开的 Windows 电脑接收数据、保存 SQLite 数据库、显示看板。其他电脑各接一台相机，配置一次后双击启动，持续上传，无需逐张填表。这套方案无需 ECS 或 RDS。只有希望把文件放在云上时才配置 OSS。

| 机器 | 每次启动 | 用途 |
|---|---|---|
| 接收机，示例地址 `192.168.1.20` | `start_receiver.cmd` | 看板、数据库、文件存储和设备接收 |
| 采集电脑 1 | `client\start_camera.cmd` | `ST-03` 工位的 `PC-01`，拍正面 |
| 采集电脑 2 | `client\start_camera.cmd` | 同一工位的 `PC-02`，拍顶面 |

还没有相机时，在接收机单独双击 `start_multicam_demo.cmd`，用 `demo` 和 `DemoPreview2026!` 登录。它用三个进程通过本机接收入口上传，数据保存在 `simulation/multi/data.sqlite`。测试完按 Ctrl+C 再启动现场服务。

## 1. 启动接收机

1. 使用 Windows x64 和 Python 3.13 x64。在可靠的本机硬盘解压完整包，以下称放有 `start_receiver.cmd` 的文件夹为项目根目录。不要直接在压缩包或不稳定的 U 盘内运行。
2. 首次启动可直接用默认配置。双击 `start_receiver.cmd`，按提示选择与采集电脑互通的私网 IPv4。地址不清楚时，在命令提示符运行 `ipconfig` 查看在用网卡。以后地址固定，可将 [backend/.env.example](../backend/.env.example) 复制为 `backend\.env`，写入下方配置。已有文件只修改相应行，勿覆盖原有密钥。
3. 在接收机打开 [本机看板](http://127.0.0.1:8080/login)。未另设初始密码的全新本地库使用 `admin` 和 `12345678`，首次登录后立即在个人中心改密。已有账号沿用当前密码。保留启动窗口，按 `Ctrl+C` 停止。

```dotenv
INSPECT_MODE=local
INSPECT_STATION=ST-03
INSPECT_LAN_IP=192.168.1.20
INSPECT_STORAGE=local
INSPECT_ALLOW_REGISTER=0
```

将示例 IP 换成接收机实际地址，地址可能变动时可删掉 `INSPECT_LAN_IP` 这一行。系统环境变量优先于 `.env`，修改配置后重启对应程序。保持 `DATABASE_URL` 未设置即可用默认 SQLite。

**看板 `8080` 和后端 `8765` 只在接收机本机开放。** 采集电脑使用 `8090`，这个端口仅提供健康检查和设备上传。局域网 HTTP 是明文，只在可信、隔离的网络内使用。防火墙如需放行，仅允许指定采集电脑访问接收机 TCP 8090，勿将端口转发到公网。

## 2. 配置采集电脑

每台采集电脑使用独立的干净副本，保留同级的 `client` 和 `wheels` 文件夹。不要复制接收机的 `backend\.env`、数据库、云密钥或已创建的虚拟环境。

1. 在采集电脑浏览器打开 `http://192.168.1.20:8090/health`。看到 `"ok":true` 和 `inspection-receiver` 说明网络可达，尚未验证令牌或相机。
2. 接收机首次启动默认生成 `backend\instance\device-token.txt`。通过可信方式把这个文件分别复制到两台采集机的 `client\device-token.txt`。如接收机已设置 `INSPECT_TOKEN`，使用该值。采集机同名环境变量优先于文件。只把工位令牌交给获准上传的电脑。
3. 在每台电脑将 [client/camera.ini.example](../client/camera.ini.example) 复制为 `client\camera.ini`，用 UTF-8 保存。第一台按下例填写。第二台只需把 `camera_id` 改为 `PC-02`，按实际安装方向把 `side` 改为 `top`。同一工位的相机编号必须各不相同。

```ini
[camera]
server = http://192.168.1.20:8090
station = ST-03
camera_id = PC-01
source = 0
side = front
interval = 1
archive_seconds = 60
```

4. 双击各自的 `client\start_camera.cmd`，保持窗口打开。看到“已上传”和“照片已归档”后，在接收机切换两路画面。按 `Ctrl+C` 停止采集。关闭窗口或重启电脑后需再次启动。

| 设置 | 含义 |
|---|---|
| `source` | 每台电脑的第一台 USB 相机通常为 `0`。网络相机可用 RTSP，带密码的地址放入该机环境变量 `CAMERA_RTSP`，这里填 `@CAMERA_RTSP` |
| `side` | 现场视角可选 `front`、`back`、`left`、`right`、`top`、`bottom` |
| `interval = 1` | 目标约每秒上报一帧，预览仅保留各相机最新缩略图。超过 30 秒无新帧可能显示离线 |
| `archive_seconds = 60` | 首张立即归档，之后约每分钟存一张原图。改为 `0` 只显示预览，不产生照片记录 |

**自动采集给每张归档照片独立生成 PID，状态为待判定。** 两台电脑拍同一件零件时，脚本仍会生成两条记录。多面合并需要现场触发程序或扫码系统提供共同的 PID，合格与否由检测程序另行提交，参见[设备接口](后端与设备接口.md)。断线时脚本自动重试，只取最新帧，离线期间的画面不会补传。

## 3. 查找数据库与文件

| 数据 | 默认位置和用途 |
|---|---|
| 正式数据 | 接收机 `backend\instance\inspection.sqlite`，启动时自动建表。零件、判定、读数、每路最新预览、文件索引及账号等都在这里 |
| 本地素材 | `backend\instance\objects\`，保存已归档原图、另外上传的模型和 PDF 等附件 |
| 手工导出 | `backend\instance\exports\`，执行第 5 节命令后才有 JSON |
| 模拟演示 | `start_simulation.cmd` 使用独立的 `simulation\data.sqlite` 和模拟素材，不连接正式库或 OSS |

`INSPECT_DATA` 可改运行目录。若设置过它，上表前三项按新目录查找。[开发验收](验收记录.md)用临时 SQLite 文件和独立的本机 PostgreSQL 16 临时实例实际执行了 SQL。测试图像、读数和判定由程序模拟，这两个临时库均与现场业务库分开。

本版数据库共 10 张业务表。新增的 `iv_camera_minutes` 以工位、相机和接收分钟分组。每分钟累计收到的帧数、实际更新预览数、成功归档数及接收到的图片字节数。没有上报的分钟没有记录。即使只预览，仍能查看上传量，但无法回放每一帧。

备份整机数据时，先停止采集与接收服务，等所有进程退出，再把整个运行目录复制到另一块可靠硬盘。SQLite 运行时可能有 `-wal` 和 `-shm` 辅助文件，只复制主文件可能遗漏新数据。备份含敏感信息，应限制访问。使用 OSS 时，云上对象还需另行保护。

## 4. 可选配置阿里云 OSS

开启后，接收机把归档照片、另行上传的模型和报告附件直接写入 OSS。SQLite 继续负责看板查询和实时更新。普通预览不会逐帧写 OSS。**切换存储不会搬运旧文件，也不会同时保存两份原图。** 已有本地素材的现场，先备份，按原有对象键迁移并核对可读性后再切换，否则历史图片可能打不开。云端不可用时不会自动改存本地。

### 先确认公网访问方式

按[阿里云访问策略公告](https://www.alibabacloud.com/en/notice/oss_update_notice_policy_change_in_calling_data_api_operations_via_the_default_public_domain_name_45a?_p_lc=1)，自北京时间 2025 年 3 月 20 日零时起新开通 OSS 的账号，用中国内地地域的 Bucket 时，默认公网域名访问上传、下载等数据接口会受限。判断依据是账号开通 OSS 的时间。若出现 `PublicEndpointForbidden`（HTTP 400，`0048-00000401`），增加读写权限不能解决此问题。

- 账号和地域允许默认公网访问时，`OSS_USE_CNAME=0`，省略 `OSS_ENDPOINT`，SDK 根据地域选择地址。
- 若单位已有绑定到该 Bucket 的自定义域名，确认 DNS、HTTPS 证书及中国内地所需备案已就绪，再设置 `OSS_USE_CNAME=1` 和 `OSS_ENDPOINT=https://files.example.com`。替换为实际域名，不加目录或 Bucket 名。该开关仅让 SDK 直接使用这个域名，不能自动完成域名绑定。详见[自定义域名配置](https://help.aliyun.com/zh/oss/user-guide/access-buckets-via-custom-domain-names)。
- 如果默认公网访问受限又没有合适的域名，保持本地存储，仍可导出本地 JSON。现场电脑不能直接使用阿里云专有网络的 `-internal` 地址。详见[访问域名与网络连接](https://help.aliyun.com/zh/oss/user-guide/access-oss-via-bucket-domain-name)。

### 创建私有空间和授权

1. 在 [OSS 控制台](https://oss.console.aliyun.com/)新建或选用私有存储空间（Bucket），记录名称和地域 ID。需要随时回看时可选标准存储，保持阻止公共访问。
2. 使用专用 RAM 身份，按[官方目录授权说明](https://help.aliyun.com/zh/oss/user-guide/access-control-base-on-ram-policy)添加下方自定义策略。把 `example-bucket` 换成实际名称。这里仅授权应用读写 `inspection/ST-03/`，不授权删除、列举或管理整个 Bucket。控制台核对文件请使用已有查看权限的管理账号。

```json
{
  "Version": "1",
  "Statement": [{
    "Effect": "Allow",
    "Action": ["oss:PutObject", "oss:GetObject"],
    "Resource": ["acs:oss:*:*:example-bucket/inspection/ST-03/*"]
  }]
}
```

3. 只在接收机修改 `backend\.env`，保留 `INSPECT_MODE=local`。把原有的 `INSPECT_STORAGE=local` 改成下方第一行，其余项按实际值填写。示例以杭州地域、允许默认公网访问为前提。

```dotenv
INSPECT_STORAGE=oss
OSS_REGION=cn-hangzhou
OSS_BUCKET=example-bucket
OSS_PREFIX=inspection
OSS_USE_CNAME=0
# 已绑定自定义域名时改成 OSS_USE_CNAME=1，并取消下一行的注释
# OSS_ENDPOINT=https://files.example.com
```

4. 在接收机运行该程序的 Windows 用户环境中设置 `OSS_ACCESS_KEY_ID` 和 `OSS_ACCESS_KEY_SECRET`。使用 STS 临时凭证时还要设置 `OSS_SESSION_TOKEN`，到期前更新三项并重启。无密钥管理工具时也可将这几项写入仅运行账号可读的 `backend\.env`。不要用主账号密钥，不放入相机配置、截图、聊天或发布包。重新启动 `start_receiver.cmd`，用一张允许上云的照片验证归档和回看。参见[阿里云 SDK 凭证说明](https://help.aliyun.com/zh/oss/user-guide/oss-sdk-quick-start)。

## 5. 把结构化记录导出为 JSON

由有权读取接收机数据库的人员操作。完成首次启动后，在接收机项目根目录打开 PowerShell。以下命令二选一。

```powershell
# 只生成本地快照，已启用 OSS 时也不会上传
.\.venv\Scripts\python.exe -m backend.export_oss --station ST-03

# 生成新的本地快照并上传，需要已配置 INSPECT_STORAGE=oss
.\.venv\Scripts\python.exe -m backend.export_oss --station ST-03 --upload
```

本地文件为 `exports\ST-03_日期_时间_随机值.json`，云端对象为 `inspection/ST-03/exports/日期_时间_随机值.json`。每次读取整个工位的当前数据，生成新文件。内容包括版本、工位、导出时间和六组记录。

| 字段 | 可查内容 |
|---|---|
| `parts` | 零件编号、判定、检测文字、缺陷和标注 |
| `readings`、`last_values` | 传感器历史读数及各指标最新值 |
| `cameras` | 相机编号、视角和时间等元数据 |
| `camera_minutes` | 每路相机的分钟统计。`minute` 为该分钟起点的 Unix 秒，`frames`、`updates`、`archives`、`image_bytes` 分别表示接收帧数、预览更新数、归档数和传入图片总字节数 |
| `assets` | 素材所属零件、类型、大小与对象键 `object_key` |

快照不含图片或模型字节、实时预览、人员排班、账号、会话、事件和配置凭据。业务文本会原样导出。快照可供分析，无法独立恢复全部数据。上传用 [PutObject 简单上传](https://help.aliyun.com/zh/oss/developer-reference/putobject/)，官方标注上限 5 GB，命令在超过 5 GiB 时主动停止上传，不支持分片。上传失败保留已生成的本地文件。

### 可选的每日定时上传

在 Windows 任务计划程序创建每日任务，选择能访问接收机数据和凭据的用户。操作选“启动程序”。假设项目解压在 `D:\inspection`，按实际位置替换以下路径。

| 输入框 | 填写内容 |
|---|---|
| 程序或脚本 | `D:\inspection\.venv\Scripts\python.exe` |
| 添加参数 | `-m backend.export_oss --station ST-03 --upload` |
| 起始于 | `D:\inspection` |

该任务需要接收机开机，数据库已初始化，无需打开浏览器。只希望本地定时导出时去掉 `--upload`。手动运行任务一次，核对新文件和上次运行结果。`0` 为成功，`1` 为本地导出失败，`2` 为参数错误，`3` 为上传失败。程序没有自动清理旧快照的功能，定期检查本地和云端占用。

## 6. 估算容量与费用

请先核对 [阿里云 OSS 新用户免费试用](https://help.aliyun.com/zh/oss/free-quota-for-new-users/)。按官方说明，已实名认证且尚未开通 OSS 的符合条件账号可申请三个月试用，含 20 GB 标准本地冗余存储、2 GB 公网下行和 20 万次请求。以账号实际领取结果为准，超过额度、到期或不在抵扣范围内的项目可能产生费用。先看下面的照片数量，再确定归档频率。

只在本地运行不会产生 OSS 费用。以下按两台相机每天 24 小时、每分钟各存一张、每张 256 KiB、照片内容互不相同估算。30 天有 `2 × 1,440 × 30 = 86,400` 张，月底约占 **21.1 GiB**。预览频率不影响这个张数，归档间隔改为 5 分钟，月新增量约为 4.2 GiB。

以杭州标准存储（本地冗余）为例，按[官方计费说明](https://help.aliyun.com/zh/oss/understanding-billing/)和[官方请求与流量示例](https://help.aliyun.com/zh/sls/import-data-from-oss-to-log-service)中的参考单价估算，首月从空库匀速增加，平均约 10.55 GB。

| 项目 | 首月估算 |
|---|---|
| 存储 | 10.55 × 0.12 元/GB/月，约 1.27 元 |
| 上传请求 | 8.64 万次 × 0.01 元/万次，约 0.09 元 |
| 公网回看 | 假设日间共下载 1 GB，按 0.50 元/GB，约 0.50 元 |

三项合计约 **1.85 元**（按未舍入数计算，未扣减可能适用的优惠）。未计下载请求、模型、JSON 快照、重试和优惠。普通公网[流入流量免费，流出流量计费](https://help.aliyun.com/zh/oss/traffic-fees/)。保留旧照片会逐月增加存储费，频繁查看历史原图也会增加下载费。以上为预算示例，实际以所选地域的 [OSS 定价](https://www.aliyun.com/product/oss/pricing)和账单为准。

## 7. 逐项验收

- [ ] 两台电脑的 `/health` 均可达，接收机看到 `PC-01` 和 `PC-02` 分别刷新。若未连接，检查网卡、端口和防火墙。遇到 401 或 403，先核对工位、令牌、来源地址和旧环境变量。
- [ ] 若相机打不开，核对系统相机权限、设备序号、其他程序占用和 OpenCV 依赖。`start_camera.cmd` 使用 `wheels` 离线安装 `requests` 和 `opencv-python`，安装失败时核对 Python 版本及是否包含匹配的 OpenCV 和 NumPy 安装包。
- [ ] 归档开启后，两台相机首帧各产生一条待判定记录。记录 PID，重启接收机后仍能查询并打开原图。只预览时不应新增零件。
- [ ] 启用 OSS 后，核对 `inspection/ST-03/` 下新增的对象与看板回看结果。仅看到实时预览不能证明原图已经上云。
- [ ] 运行本地导出，检查工位号、时间和六组数据。`camera_minutes` 中应有两台相机的统计，`image_bytes` 含预览流量，不能直接当作 OSS 存储量。
- [ ] 显式上传后，在云端 `exports/` 目录核对新文件名及大小。以上为现场验收步骤，交付时的离线测试未连接用户的真实 OSS 或相机。
