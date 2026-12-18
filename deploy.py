#!/usr/bin/env python3
"""Install and remove the current user's F1 recorder service."""

import argparse
import os
from pathlib import Path
import shutil
from string import Template
import subprocess
import sys
import tempfile
import time
from xml.sax.saxutils import escape


APP = Path(__file__).resolve().parent
LABEL = "local.f1-recorder"
UNIT = "f1-recorder.service"
DEPENDENCIES = ("streamlink", "ffmpeg", "ffprobe")
DEFAULT_CONFIG = Path.home() / ".config/f1-recorder/config.json"


def executable_path():
    folders = []
    for tool in DEPENDENCIES:
        executable = shutil.which(tool)
        if executable:
            folders.append(str(Path(executable).absolute().parent))
    folders.extend(("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin"))
    return os.pathsep.join(dict.fromkeys(folders))


def unit_word(value):
    # systemd parses quoted words and expands % specifiers even inside quotes.
    if any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError("服务文件中的路径不能包含控制字符")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%") + '"'


def service_text(platform, config):
    args = [sys.executable, "-u", str(APP / "f1rec.py"), "--config", str(config), "run"]
    path = executable_path()
    if platform == "macos":
        return Template((APP / "services/macos.plist.in").read_text()).substitute(
            arguments="\n".join("    <string>" + escape(arg) + "</string>" for arg in args),
            path=escape(path), log=escape(str(Path.home() / "Library/Logs/f1-recorder/service.log")),
        )
    # A colon on the executable disables systemd's $ expansion for ExecStart.
    args[0] = ":" + args[0]
    return Template((APP / "services/linux.service.in").read_text()).substitute(
        arguments=" ".join(unit_word(arg) for arg in args), path=unit_word("PATH=" + path),
    )


def install_unit_file(destination, content):
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=destination.parent,
                                     delete=False) as temporary:
        name = Path(temporary.name)
        try:
            temporary.write(content)
            temporary.close()
            os.replace(name, destination)
        finally:
            name.unlink(missing_ok=True)


def check_requirements(config):
    if not (APP / "f1rec.py").is_file():
        raise ValueError("请从完整解压的软件包中运行 deploy.py")
    from f1rec import settings
    settings(config, "run")
    missing = [tool for tool in DEPENDENCIES if not shutil.which(tool)]
    if missing:
        raise ValueError("当前 PATH 缺少 " + "、".join(missing) + "，请按指南安装并重新运行")


def run(*args):
    subprocess.run(list(args), check=True)


def macos(action, config):
    plist = Path.home() / "Library/LaunchAgents" / (LABEL + ".plist")
    domain = f"gui/{os.getuid()}"
    target = domain + "/" + LABEL
    launchctl = "/bin/launchctl"
    loaded = subprocess.run([launchctl, "print", target],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
    if action == "uninstall":
        if loaded:
            run(launchctl, "bootout", target)
        plist.unlink(missing_ok=True)
        return
    content = service_text("macos", config)
    logs = Path.home() / "Library/Logs/f1-recorder"
    logs.mkdir(mode=0o700, parents=True, exist_ok=True)
    install_unit_file(plist, content)
    if loaded:
        run(launchctl, "bootout", target)
        limit = time.monotonic() + 5.0
        while time.monotonic() < limit:
            if subprocess.run([launchctl, "print", target],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode != 0:
                break
            time.sleep(0.1)
    run(launchctl, "enable", target)
    run(launchctl, "bootstrap", domain, str(plist))


def linux(action, config):
    user_config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    unit_file = user_config / "systemd/user" / UNIT
    if action == "uninstall":
        if unit_file.exists():
            run("systemctl", "--user", "disable", "--now", UNIT)
            unit_file.unlink()
            run("systemctl", "--user", "daemon-reload")
        return
    install_unit_file(unit_file, service_text("linux", config))
    run("systemctl", "--user", "daemon-reload")
    run("systemctl", "--user", "enable", UNIT)
    run("systemctl", "--user", "restart", UNIT)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    operations = parser.add_subparsers(dest="action", required=True)
    install = operations.add_parser("install", help="安装并启动当前用户的服务")
    install.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    operations.add_parser("uninstall", help="停止并移除当前用户的服务")
    render = operations.add_parser("render", help="只打印配置以供检查")
    render.add_argument("--platform", required=True, choices=("macos", "linux"))
    render.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    options = parser.parse_args()
    config = getattr(options, "config", DEFAULT_CONFIG).expanduser().absolute()
    if options.action == "render":
        print(service_text(options.platform, config), end="")
        return
    if options.action == "install":
        check_requirements(config)
    if sys.platform == "darwin":
        macos(options.action, config)
    elif sys.platform.startswith("linux"):
        linux(options.action, config)
    else:
        raise ValueError("安装服务需要 macOS 或使用 systemd 的 Linux")
    print("录制服务已启动" if options.action == "install" else "录制服务已移除")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        sys.exit(f"服务部署失败：{exc}")
