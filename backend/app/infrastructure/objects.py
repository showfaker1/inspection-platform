"""归档文件的存储适配器，供采集和报告服务调用。

Local 和 OSS 都提供 write、read 两个方法，作用类似 Java 中同一接口的两种实现。
服务层只需保管对象键。文件字节存放在本地目录或 OSS，数据库另存工位、对象键、
大小和类型。云端账号只需对指定前缀授予 GetObject、PutObject 所需的权限。
"""

import hashlib, os, secrets
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit
from .. import settings as cfg


class StorageError(Exception):
    """封装 OSS 操作错误。main 中的异常处理器统一返回 502，避免向客户端暴露 SDK 请求详情。"""


def storage_path(path):
    """让 Windows 可在较深目录存取原图和备份，不改变对象键或系统长路径策略。"""
    if os.name != "nt":
        return path
    absolute = str(path.absolute())
    if absolute.startswith("\\\\?\\"):
        return Path(absolute)
    if absolute.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + absolute[2:])
    return Path("\\\\?\\" + absolute)


class Local:
    """将归档内容放入当前实例的数据目录，以对象键作为相对路径。"""

    def __init__(self):
        """初始化本地存储根目录，已有的归档文件会保留。"""
        self.root = storage_path(cfg.DATA / "objects")
        self.root.mkdir(exist_ok=True, parents=True)

    def path(self, key):
        """解析最终路径并检查目录边界。工位访问权限由调用方另行校验。"""
        if not key or "\\" in key or ":" in key or any(part in ("", ".", "..") for part in key.split("/")):
            raise ValueError("invalid object path")
        # resolve 会展开上级目录和已有的符号链接，随后按路径组成部分检查归属。
        root = self.root.resolve()
        candidate = self.root / key
        p = candidate.resolve()
        if os.name == "nt" and not p.is_relative_to(root):
            # 两次抓拍同时首次创建同一分片目录时，Windows 的路径查询可能先报目录缺失，
            # 再变成文件缺失。此时 Python 可能只给目标保留扩展路径前缀。重新解析原始
            # 路径，仍然完整检查目录归属，不能裁掉前缀或直接使用未经解析的文件名。
            p = candidate.resolve()
        if not p.is_relative_to(root):
            raise ValueError("invalid object path")
        return p

    def write(self, key, body, mime):
        """把整份文件写入同目录临时文件，再用一次替换操作发布。mime 用于统一调用形式。"""
        p = self.path(key)
        p.parent.mkdir(exist_ok=True, parents=True)
        # 同名对象可能已损坏，比较实际摘要后再决定是否跳过写入。
        if p.exists() and hashlib.sha256(p.read_bytes()).digest() == hashlib.sha256(body).digest():
            return
        tmp = p.with_name("." + secrets.token_hex(12) + ".tmp")
        try:
            # xb 表示独占创建。flush 清空 Python 缓冲区，fsync 请求系统将文件数据写入磁盘。
            with tmp.open("xb") as f:
                f.write(body)
                f.flush()
                os.fsync(f.fileno())
            # 临时文件与目标位于同一目录。替换成功前，已有读者仍可读取原文件。
            try:
                os.replace(tmp, p)
            except PermissionError:
                # Windows 下并发抓拍同一帧，另一请求可能刚发布了相同的对象并仍占用目标。
                # 只接受逐字节相同的结果，写权限错误或已有损坏内容仍须报告失败。
                if not p.is_file() or p.read_bytes() != body:
                    raise
        finally:
            # 发布成功后临时路径已消失，写入中途失败时清理残留。
            tmp.unlink(missing_ok=True)

    def read(self, key):
        """完整读出文件字节。路径不存在时保留 FileNotFoundError，交给服务层处理。"""
        return self.path(key).read_bytes()


class OSS:
    """通过阿里云 OSS SDK 对指定存储桶执行对象读写。"""

    def __init__(self):
        """按部署配置建立客户端，仅在选用 OSS 时导入 SDK 并加载环境凭据。"""
        import alibabacloud_oss_v2 as oss

        self.sdk = oss
        self.bucket = os.environ["OSS_BUCKET"]
        config = oss.config.load_default()
        config.region = os.environ["OSS_REGION"]
        # 未显式指定服务地址时由 SDK 根据地域选择端点。
        if os.getenv("OSS_ENDPOINT"):
            config.endpoint = os.environ["OSS_ENDPOINT"]
        # 个别地域和账号的公网数据请求要求使用已绑定的自定义域名。
        # 只有显式开启时才走 CNAME，避免 SDK 又在自定义域名前拼一遍 Bucket 名。
        if os.getenv("OSS_USE_CNAME", "0") == "1":
            address = urlsplit(os.getenv("OSS_ENDPOINT", ""))
            if (
                address.scheme != "https"
                or not address.hostname
                or address.username is not None
                or address.path not in ("", "/")
                or address.query
                or address.fragment
            ):
                raise RuntimeError("OSS_USE_CNAME=1 时 OSS_ENDPOINT 必须填写已绑定的 HTTPS 域名")
            config.use_cname = True
        # 此凭据代表后端服务，浏览器会话和现场设备令牌只用于访问应用 API。
        config.credentials_provider = oss.credentials.EnvironmentVariableCredentialsProvider()
        self.client = oss.Client(config)

    def write(self, key, body, mime):
        """提交对象和内容类型。重复保存同一内容仍会发起 PUT 请求。"""
        try:
            self.client.put_object(
                self.sdk.PutObjectRequest(bucket=self.bucket, key=key, content_type=mime, body=body)
            )
        except self.sdk.exceptions.OperationError as exc:
            # 保留异常链以便后端排查，同时向上层提供统一的错误类型。
            raise StorageError() from exc

    def read(self, key):
        """取回对象字节，把明确的对象缺失转换为与本地存储相同的异常。"""
        errors = self.sdk.exceptions
        try:
            r = self.client.get_object(self.sdk.GetObjectRequest(bucket=self.bucket, key=key))
        except errors.OperationError as exc:
            # 权限不足、存储桶配置错误等情况保留为存储故障，防止误报文件缺失。
            reason = exc.unwrap()
            if isinstance(reason, errors.ServiceError) and reason.code == "NoSuchKey":
                raise FileNotFoundError(key) from exc
            raise StorageError() from exc
        try:
            return r.body.read()
        finally:
            # 即使流读取中途抛错，也要关闭响应体，释放 HTTP 连接资源。
            r.body.close()


# 加载模块时按配置选择后端，同一进程内复用这个实例。
store = OSS() if cfg.STORAGE == "oss" else Local()


def save(station, body, mime):
    """按内容摘要生成对象键并保存文件，返回可以写入素材表的键。

    同一前缀、工位、扩展名和文件内容会得到相同的键。不同零件可以引用同一对象，
    更新某个视角时也可能留下暂时没有引用的旧对象。此函数只负责写入。
    """
    # 上传服务先识别类型。这里按受支持的 MIME 类型确定扩展名，避免直接拼接原文件名。
    suffix = {
        "model/gltf-binary": "glb",
        "image/png": "png",
        "image/jpeg": "jpg",
        "application/pdf": "pdf",
        "model/gltf+json": "gltf",
    }[mime]
    sha = hashlib.sha256(body).hexdigest()
    prefix = os.getenv("OSS_PREFIX", "inspection").strip("/")
    # prefix 来自部署配置，station 应由入口校验并授权。按工位分目录本身不能授予访问权。
    if not prefix or ".." in PurePosixPath(prefix).parts:
        raise ValueError("invalid OSS_PREFIX")
    # 摘要的前两位把文件分到不同子目录，完整摘要还供 load_asset 复核文件内容。
    key = f"{prefix}/{station}/{sha[:2]}/{sha}.{suffix}"
    store.write(key, body, mime)
    return key
