"""在后端主机上，将一个工位的检测数据导出为 UTF-8 JSON 快照。

在项目根目录执行 python -m backend.export_oss --station ST-03 即可保存到
INSPECT_DATA/exports。明确追加 --upload 才会把这份 JSON 送到已配置的 OSS。
命令面向有数据库读取权限的运维人员，直接使用后端配置，不经过浏览器会话。
工位参数用于限制查询范围，不能代替控制服务器账号和数据库权限。

快照保留素材的对象键，不下载图片、模型或报告。它适合查阅和分析业务数据，
不能单独用于恢复整个系统。数据库内的自由文本会原样导出，应妥善保管文件。
"""

import argparse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import sys
import tempfile

from dotenv import load_dotenv
import sqlalchemy as sa

from .app.models import tables
from .app.models.contracts import ID


# 使用显式字段清单。即使将来给业务表增加私密列，也不会自动进入版本 1 的快照。
# 预览图在查询阶段就被排除，避免把每台相机的 JPEG 读到进程里再丢弃。
_FIELDS = {
    "parts": "id station pid name state test_data defect_info defects create_time result_at updated",
    "readings": "id station device_id measures captured received",
    "last_values": "id station metric device_id value captured received",
    "cameras": "id station camera_id pid side captured received",
    "camera_minutes": "id station camera_id minute frames updates archives image_bytes",
    "assets": "id station pid side object_key mime size captured camera_id",
}
_EXT = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "application/pdf": "pdf",
    "model/gltf-binary": "glb",
    "model/gltf+json": "gltf",
}
_ROOT = Path(__file__).resolve().parent
_BEIJING = timezone(timedelta(hours=8))
# 仅限制显式上传。超限时完整的本地文件仍可使用，命令不尝试分片上传。
_UPLOAD_LIMIT = 5 * 1024**3


@contextmanager
def _snapshot(data):
    """用只读事务把五次查询固定在同一数据库快照，不执行建表或账号初始化。"""
    # 这里沿用 settings.py 的连接配置和 reports._snapshot 的事务语义。
    # 延迟加载服务端配置，避免单独导出时创建设备令牌，或因缺少 OSS 凭据而无法读取本地库。
    source = os.getenv("DATABASE_URL") or "sqlite:///" + (data / "inspection.sqlite").as_posix()
    if source.startswith(("postgresql://", "postgres://")):
        source = "postgresql+psycopg://" + source.split("://", 1)[1]
    url = sa.engine.make_url(source)
    options = {"poolclass": sa.pool.NullPool, "hide_parameters": True}
    if url.drivername == "postgresql+psycopg":
        engine = sa.create_engine(url, **options)
        begin = "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
    elif url.drivername in ("sqlite", "sqlite+pysqlite") and os.getenv("INSPECT_MODE") != "cloud":
        # SQLite 默认会在地址写错时新建数据库。mode=ro 从驱动层阻止创建和修改数据。
        # as_uri 兼容 Windows 盘符和中文路径，也能正确转义文件名中的特殊字符。
        path = Path(url.database or "").resolve()
        if not path.is_file():
            raise FileNotFoundError()
        uri = path.as_uri() + "?mode=ro"
        engine = sa.create_engine("sqlite://", creator=lambda: sqlite3.connect(uri, uri=True), **options)
        begin = "BEGIN"
    else:
        raise ValueError("不支持的数据库配置")
    try:
        with engine.connect() as db:
            db.exec_driver_sql(begin)
            yield db
    finally:
        # 离开连接上下文时结束只读事务。这样上传耗时再长也不会占着数据库连接。
        engine.dispose()


def _valid_prefix(prefix):
    """检查对象键前缀，可有多层目录，拒绝空段、相对路径、URL 和控制字符。"""
    return all(
        part not in ("", ".", "..") and part.isprintable() and not re.search(r"[\\:?#]", part)
        for part in prefix.split("/")
    )


def _check_asset(station, row):
    """按归档服务的命名规则核验工位、摘要目录、完整 SHA-256 和素材扩展名。"""
    # reports._asset_name 所在模块导入时会初始化存储客户端。这里独立核验键，
    # 让离线导出可以在没有 OSS 配置时运行，也不要求历史素材和新快照的前缀相同。
    pieces = row["object_key"].rsplit("/", 3)
    if len(pieces) != 4:
        raise ValueError("素材键不完整")
    prefix, owner, folder, filename = pieces
    if (
        row["station"] != station
        or owner != station
        or not _valid_prefix(prefix)
        or not re.fullmatch(r"[0-9a-f]{64}\.[a-z]+", filename)
        or folder != filename[:2]
        or filename[65:] != _EXT.get(row["mime"])
    ):
        raise ValueError("素材键与工位或文件类型不符")


def _write_json(out, db, station, now):
    """逐行写出五个 JSON 数组。内存占用取决于查询批次和单行大小，无需装下整个工位。"""
    header = {"version": 1, "station": station, "exported_at": now.isoformat(timespec="seconds")}
    encoder = json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    # 先去掉头部对象最后的右花括号，随后接入五个命名数组。字段名和内容都用 JSON 编码。
    out.write(encoder.encode(header)[:-1])
    for name, columns in _FIELDS.items():
        table = getattr(tables, name)
        query = (
            sa.select(*(table.c[field] for field in columns.split()))
            .where(table.c.station == station)
            .order_by(table.c.id)
            .execution_options(yield_per=256)
        )
        out.write("," + encoder.encode(name) + ":[")
        with db.execute(query) as result:
            for index, row in enumerate(result.mappings()):
                if name == "assets":
                    # 任一索引异常就中止本次导出，避免把缺少记录的文件当成完整快照。
                    _check_asset(station, row)
                if index:
                    out.write(",")
                out.write(encoder.encode(dict(row)))
        out.write("]")
    out.write("}\n")


def _export(data, station):
    """在同目录写临时文件，完整写入后再发布，返回本地路径与 OSS 使用的唯一文件名。"""
    directory = data / "exports"
    if directory.resolve() != directory:
        raise ValueError("导出目录不能指向其他路径")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    now = datetime.now(_BEIJING)
    filename = f"{now:%Y%m%d_%H%M%S}_{secrets.token_hex(8)}.json"
    target = directory / f"{station}_{filename}"
    # 临时文件和目标文件在同一文件系统内。Windows 上应先关闭文件，再重命名。
    temp = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", newline="\n", dir=directory, suffix=".tmp", delete=False
    )
    partial = Path(temp.name)
    try:
        with temp:
            with _snapshot(data) as db:
                _write_json(temp, db, station, now)
            temp.flush()
            os.fsync(temp.fileno())
        partial.rename(target)
    finally:
        partial.unlink(missing_ok=True)
    return target, filename


def _upload(path, station, filename):
    """复用后端 OSS 客户端，向该工位的 exports 目录发送一次 JSON 对象写入。"""
    from .app import settings as cfg

    if cfg.STORAGE != "oss":
        raise ValueError("需要 INSPECT_STORAGE=oss")
    prefix = os.getenv("OSS_PREFIX", "inspection").strip("/")
    if not _valid_prefix(prefix):
        raise ValueError("OSS_PREFIX 无效")
    from .app.infrastructure import objects

    key = f"{prefix}/{station}/exports/{filename}"
    # OSS SDK 接收支持 seek 的二进制文件。传入文件句柄可供签名和重试时重读，
    # 不需要一次性 read_bytes，也不会将素材对象一起上传。
    with path.open("rb") as body:
        objects.store.write(key, body, "application/json")


def main(argv=None):
    """解析运维命令，成功返回 0，本地失败返回 1，参数错误退出 2，上传失败返回 3。"""
    parser = argparse.ArgumentParser(
        description="按工位导出检测数据 JSON，默认只写本地。", allow_abbrev=False
    )
    parser.add_argument("--station", required=True, help="工位号，例如 ST-03")
    parser.add_argument("--upload", action="store_true", help="将本地快照上传至 OSS，单文件上限 5 GiB")
    args = parser.parse_args(argv)
    if not re.fullmatch(ID, args.station):
        parser.error("工位号须由字母或数字开头，仅可含字母、数字、下划线、点和短横线，最多 48 位")
    try:
        if os.getenv("INSPECT_MODE") != "simulation":
            load_dotenv(_ROOT / ".env")
        mode = os.getenv("INSPECT_MODE", "local")
        if mode not in ("local", "cloud", "simulation"):
            raise ValueError("运行模式无效")
        data = Path(os.getenv("INSPECT_DATA", _ROOT / "instance")).resolve()
        path, filename = _export(data, args.station)
    except Exception:
        # 驱动和 SDK 的原始异常可能包含连接地址、请求头或业务数据。只输出固定提示。
        print("本地导出失败，请核对数据库、素材对象键及导出目录的权限与空间。", file=sys.stderr)
        return 1
    print(f"本地快照已保存至 {path}")
    if not args.upload:
        return 0
    if os.getenv("INSPECT_STORAGE", "oss" if mode == "cloud" else "local") != "oss":
        print("上传需要 INSPECT_STORAGE=oss，本地快照已保留。", file=sys.stderr)
        return 3
    try:
        if path.stat().st_size > _UPLOAD_LIMIT:
            print("文件超过 5 GiB，未上传。本地快照已保留。", file=sys.stderr)
            return 3
        _upload(path, args.station, filename)
    except Exception:
        print("OSS 上传失败，请检查配置、写入权限及网络。本地快照已保留。", file=sys.stderr)
        return 3
    print(f"OSS 上传成功，工位目录内的对象为 exports/{filename}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
