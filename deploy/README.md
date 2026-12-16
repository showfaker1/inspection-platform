# 云端部署

在 Linux 主机安装 Docker Compose v2 和 Nginx。浏览器和采集设备共用一个 HTTPS 域名。Nginx 连接本机 8080 端口的 Web 网关，网关通过容器网络访问 API。API 连接 RDS PostgreSQL 和私有 OSS，主机无需开放 8765 或 8080 端口。

## 1. 准备配置

在项目的 `deploy` 目录执行以下命令，首次创建配置后填写 `cloud.env`。请勿提交此文件或发送包含凭据的配置输出。

```sh
umask 077
cp -n cloud.env.example cloud.env
chmod 600 cloud.env
```

- 预先创建 RDS 数据库，允许应用账号连接、建表和读写业务表。将主机加入访问白名单，开启 TLS。配置 RDS 连接域名、URL 编码后的账号密码和可供容器 UID 10001 读取的 CA 证书链。连接串中的证书路径使用容器路径。
- 为 OSS 准备私有 Bucket 和专用 RAM 凭据，只授予指定前缀下的 `GetObject` 与 `PutObject` 权限。上传后请保持 Bucket 和前缀稳定。
- 将 `INSPECT_PUBLIC_ORIGIN` 设为完整的 HTTPS 站点地址。为管理员密码和工位设备令牌分别执行一次 `openssl rand -hex 24`。默认关闭注册和管理密钥激活。首次初始化后改密请使用个人中心，修改初始密码配置不会重置已有账号。
- 如需增加工位，在 `INSPECT_STATION_TOKENS` 的 JSON 对象中按实际工位号填写各自的独立令牌。默认工位只用 `INSPECT_TOKEN`。

## 2. 启动和配置 HTTPS

```sh
docker compose --env-file cloud.env config --quiet
docker compose --env-file cloud.env up -d --build
docker compose --env-file cloud.env ps
```

将 `nginx.conf.example` 中的域名和证书路径替换为实际值，放入主机 Nginx 已启用的站点配置目录。确认域名已解析、443 端口可达，执行 `sudo nginx -t && sudo systemctl reload nginx`。网关校验 Host，测试时请直接使用配置的 HTTPS 域名。

## 3. 验收与保存数据

访问 `https://你的域名/health`，确认返回 `ok=true`、`mode=cloud`、`database=postgresql`、`storage=oss`。此检查会查询数据库。另需登录并上传一张带零件号和面别的样图，例如 `1003_front.jpg`，重新打开看板确认照片能回读，再用管理员账号下载工位 ZIP 核对素材。

工位手动备份位于 Compose 的 `state` 卷。请将 ZIP 另存，并分别配置 RDS 和 OSS 的备份策略。停机可执行 `docker compose --env-file cloud.env down`，保留数据卷。更新凭据后再次执行 `docker compose --env-file cloud.env up -d`。
