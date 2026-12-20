"""API 配置入口。模块第一次被加载时即读取环境变量并创建运行目录。

local 供本机使用，simulation 由启动器指定独立数据源，cloud 要求显式提供 PostgreSQL 连接和凭据。
Web 进程使用自己的环境与配置。这里的数据库口令和设备令牌不应出现在 Web 构建产物中。
"""

import os, secrets, re
from pathlib import Path
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
# 模拟进程由 run.py 传入独立变量，跳过可能指向正式资源的 backend/.env。
if os.environ.get("INSPECT_MODE") != "simulation":
    load_dotenv(ROOT / ".env")
# 运行目录存放本地数据库、对象、手动备份及自动生成的设备令牌。可用 INSPECT_DATA 修改。
DATA = Path(os.getenv("INSPECT_DATA", ROOT / "instance")).resolve()
DATA.mkdir(parents=True, exist_ok=True)
MODE = os.getenv("INSPECT_MODE", "local")
if MODE not in ("local", "cloud", "simulation"):
    raise RuntimeError("INSPECT_MODE must be local, cloud or simulation")
CLOUD = MODE == "cloud"
DEMO = MODE == "simulation"
MULTI_VIEW = os.getenv("INSPECT_MULTI_VIEW", "0") == "1"
STATION = os.getenv("INSPECT_STATION", "ST-03")
if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,47}", STATION):
    raise RuntimeError("Invalid INSPECT_STATION")
# SQLite 的默认文件在运行目录内。显式给出 PostgreSQL 地址时统一使用 psycopg 驱动。
DB = os.getenv("DATABASE_URL") or ("sqlite:///" + (DATA / "inspection.sqlite").as_posix())
if DB.startswith(("postgresql://", "postgres://")):
    DB = "postgresql+psycopg://" + DB.split("://", 1)[1]
if CLOUD and not DB.startswith("postgresql+psycopg://"):
    raise RuntimeError("Cloud mode requires DATABASE_URL for PostgreSQL")
# 关系库连接和文件存储可以分别选择。云模式默认 oss，本机默认 local。
STORAGE = os.getenv("INSPECT_STORAGE", "oss" if CLOUD else "local")
if STORAGE not in ("oss", "local"):
    raise RuntimeError("INSPECT_STORAGE must be local or oss")
# 登录后按秒计算固定有效期，默认 43200 秒即 12 小时。是否开放自助注册也按环境区分。
SESSION_TTL = int(os.getenv("INSPECT_SESSION_SECONDS", "43200"))
ALLOW_REGISTER = os.getenv("INSPECT_ALLOW_REGISTER", "0" if CLOUD else "1") == "1"
# 浏览器在同一主机的不同端口共享 Cookie。双站联调不能挤掉正式看板的会话。
COOKIE = "inspect_dual_demo_sid" if DEMO and os.getenv("INSPECT_DUAL_DEMO") == "1" else "inspect_sid"
INITIAL_USER = os.getenv("INSPECT_ADMIN", "admin")
if not 2 <= len(INITIAL_USER) <= 20 or INITIAL_USER.strip() != INITIAL_USER:
    raise RuntimeError("INSPECT_ADMIN must be 2-20 characters with no surrounding whitespace")


def secret(key, filename, length=24):
    """读取指定的环境变量。非云端缺少值时在数据目录持久化随机凭据，后续启动复用。
    length 既是生成随机值时输入的字节数，也是检查配置字符串时要求的最少字符数。
    云端缺少或过短会中止启动，防止误用本机随机值导致设备无法接入。
    """
    value = os.getenv(key)
    if not value and not CLOUD:
        path = DATA / filename
        if not path.exists():
            try:
                # 独占创建避免已有文件被写穿。其他进程已创建时沿用该文件。
                with path.open("x", encoding="utf8") as f:
                    f.write(secrets.token_urlsafe(length))
                path.chmod(0o600)
            except FileExistsError:
                pass
        value = path.read_text(encoding="utf8").strip()
    if not value or len(value) < length:
        raise RuntimeError(key + " is missing or too short")
    return value


if MODE == "local":
    # 只用于新建管理员。已有账号的密码由数据库管理。
    INITIAL_PASS = os.getenv("INSPECT_ADMIN_PASSWORD") or "12345678"
    if len(INITIAL_PASS) < 8:
        raise RuntimeError("Local INSPECT_ADMIN_PASSWORD must be at least 8 characters")
else:
    INITIAL_PASS = secret("INSPECT_ADMIN_PASSWORD", "admin-password.txt", 12)
# 设备令牌用于 HTTP Authorization 头，独立于管理员密码和浏览器会话。
TOKEN = secret("INSPECT_TOKEN", "device-token.txt", 24)
if not TOKEN.isascii() or not TOKEN.isprintable() or " " in TOKEN:
    raise RuntimeError("INSPECT_TOKEN must use printable ASCII without spaces")
if len(INITIAL_PASS) > 64:
    raise RuntimeError("INSPECT_ADMIN_PASSWORD must be at most 64 characters")
# 默认令牌只对应一个工位。附加工位令牌由 controllers/api.py 读取并检查是否重复。
DEVICE_STATION = os.getenv("INSPECT_DEVICE_STATION", STATION)
# 可选的权限激活密钥只用于个人中心，留空表示该入口关闭。
ADMIN_KEY = os.getenv("INSPECT_ADMIN_KEY", "")
if ADMIN_KEY and len(ADMIN_KEY) < 24:
    raise RuntimeError("INSPECT_ADMIN_KEY requires 24+ characters")
if CLOUD and DEVICE_STATION == "*":
    raise RuntimeError("Wildcard device tokens are not allowed in cloud mode")

# 双站由两个独立凭据启用，未配置时继续使用原有看板。设备不能自报工序或者任意工位。
DUAL_TOKENS = {k: os.getenv("INSPECT_DUAL_TOKEN_" + k, "") for k in ("A", "B")}
DUAL = all(DUAL_TOKENS.values())
DUAL_STATION = DEVICE_STATION if DEVICE_STATION and DEVICE_STATION != "*" else STATION
if any(DUAL_TOKENS.values()) and (
    not DUAL or len(set(DUAL_TOKENS.values())) != 2 or
    not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,47}", DUAL_STATION) or
    any(len(t) < 24 or not t.isascii() or not t.isprintable() or " " in t or t == TOKEN
        for t in DUAL_TOKENS.values())
):
    raise RuntimeError("请配置两枚不同的双站设备令牌，至少 24 位可打印 ASCII 字符，不含空格，不复用旧令牌。")
