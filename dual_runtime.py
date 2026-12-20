"""B 机进程配置。Web 服务和采集端都不继承另一个角色的令牌、OSS 或数据库连接。"""
from pathlib import Path
import secrets

ROOT = Path(__file__).resolve().parent


def prepare_dual(env, args):
    """首次生成每站独立设备凭据。现场重启不换密钥，单机演示只用临时凭据。"""
    folder = Path(env.get("INSPECT_DATA", ROOT / "backend" / "instance")).resolve()
    folder.mkdir(parents=True, exist_ok=True)
    env["INSPECT_ALLOW_REGISTER"] = "0"
    for stage in ("A", "B"):
        name = "INSPECT_DUAL_TOKEN_" + stage
        path = folder / ("dual-" + stage.lower() + "-token.txt")
        if args.dual_pair_demo and stage == "A":
            path = folder / "dual-a-demo-token.txt"
        if args.dual_demo:
            env[name] = secrets.token_urlsafe(32)
        elif not env.get(name):
            if not path.exists():
                with path.open("x", encoding="ascii") as out:
                    out.write(secrets.token_urlsafe(32))
                path.chmod(0o600)
            env[name] = path.read_text(encoding="ascii").strip()
            if stage == "A":
                print("仅将此文件私下交给 A 端，放在 client 目录：", path, flush=True)
        if len(env[name]) < 24:
            raise ValueError("请核对双站设备凭据长度")
    if env["INSPECT_DUAL_TOKEN_A"] == env["INSPECT_DUAL_TOKEN_B"]:
        raise ValueError("两台设备不能使用相同凭据")
    suffix = "-demo" if args.dual_demo else "-pair" if args.dual_pair_demo else ""
    stop_file = ROOT / (".stop-dual" + suffix)
    stop_file.unlink(missing_ok=True)
    return folder, stop_file


def agent_command(stage, env, web_env, receiver_url, data, stop_file):
    """联调不读取本地真机配置。正式 B 机使用维度检测专用配置。"""
    demo = env["INSPECT_MODE"] == "simulation"
    prefix = "defect" if stage == "A" else "dimension"
    config = ROOT / "client" / (prefix + ".local.ini")
    if demo or not config.is_file():
        config = config.with_name(prefix + ".ini.example")
    child = dict(web_env, INSPECT_DUAL_SERVER=receiver_url,
                 INSPECT_DUAL_TOKEN=env["INSPECT_DUAL_TOKEN_" + stage],
                 INSPECT_DUAL_QUEUE=str(data / ("queue-" + stage.lower() + ".sqlite")),
                 INSPECT_STOP_FILE=str(stop_file))
    if not demo and env.get("INSPECT_HIK_SDK"):
        child["INSPECT_HIK_SDK"] = env["INSPECT_HIK_SDK"]
    argv = ["client.dual_agent", "--stage", stage, "--config", str(config)]
    if demo:
        argv.append("--simulate")
    return argv, child
