#!/usr/bin/env python3
import argparse
import os
import posixpath
import re
import shlex
import shutil
import socket
import stat
import sys
import tarfile
import tempfile
import time
from pathlib import Path

import paramiko


EXCLUDED_NAMES = {
    ".git",
    ".idea",
    ".vscode",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    "build",
    "build_arm",
    "build_lyx",
    "CMakeFiles",
}

REMOTE_QMAKE_PRO = "teach_pandant_remote_gui_arm.pro"
REMOTE_BUILD_DIR = "build_arm"
REMOTE_BINARY = "teach_pandant_remote_gui"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Cross-build teach_pandant on lyx and deploy it to the armv7 board."
    )
    parser.add_argument(
        "--project-dir",
        default=os.getenv("TEACH_PANDANT_PROJECT_DIR", os.getcwd()),
        help="Local teach_pandant project root. Defaults to the current working directory.",
    )
    parser.add_argument(
        "--jxb-dir",
        default=os.getenv("TEACH_PANDANT_JXB_DIR"),
        help="Local jxb asset directory. Defaults to ../jxb relative to the project dir.",
    )
    parser.add_argument("--lyx-host", default=os.getenv("TEACH_PANDANT_LYX_HOST", "192.168.10.125"))
    parser.add_argument("--lyx-user", default=os.getenv("TEACH_PANDANT_LYX_USER", "lyx"))
    parser.add_argument("--lyx-password", default=os.getenv("TEACH_PANDANT_LYX_PASSWORD", "123456"))
    parser.add_argument("--lyx-port", type=int, default=int(os.getenv("TEACH_PANDANT_LYX_PORT", "22")))
    parser.add_argument(
        "--lyx-base",
        default=os.getenv("TEACH_PANDANT_LYX_BASE", "/home/lyx/teach_pandant_arm_deploy"),
        help="Remote working directory on lyx.",
    )
    parser.add_argument("--board-host", default=os.getenv("TEACH_PANDANT_BOARD_HOST", "192.168.10.245"))
    parser.add_argument("--board-user", default=os.getenv("TEACH_PANDANT_BOARD_USER", "root"))
    parser.add_argument("--board-password", default=os.getenv("TEACH_PANDANT_BOARD_PASSWORD", "1234"))
    parser.add_argument("--board-port", type=int, default=int(os.getenv("TEACH_PANDANT_BOARD_PORT", "22")))
    parser.add_argument(
        "--remote-host",
        default=os.getenv("TEACH_PANDANT_REMOTE_HOST"),
        help="Host/IP that the board GUI should connect to. Defaults to the local IP that reaches the board.",
    )
    parser.add_argument(
        "--remote-port",
        type=int,
        default=int(os.getenv("TEACH_PANDANT_REMOTE_PORT")) if os.getenv("TEACH_PANDANT_REMOTE_PORT") else None,
        help="TCP port that the board GUI should connect to. Defaults to the sibling arm_control launch config or 44000.",
    )
    parser.add_argument(
        "--board-app-dir",
        default=os.getenv("TEACH_PANDANT_BOARD_APP_DIR", "/userfs/app"),
        help="Application directory on the armv7 board.",
    )
    parser.add_argument(
        "--skip-restart",
        action="store_true",
        help="Deploy files without restarting the board process.",
    )
    return parser.parse_args()


def ensure_project_layout(project_dir: Path, jxb_dir: Path) -> None:
    required = [
        project_dir / "CMakeLists.txt",
        project_dir / "qml" / "main.qml",
        project_dir / "scripts" / "build_remote_gui.sh",
        jxb_dir / "urdf",
        jxb_dir / "meshes",
    ]
    missing = [str(path) for path in required if not path.exists()]
    if missing:
        raise RuntimeError("missing required project paths:\n" + "\n".join(missing))


def parse_cmake_list(cmake_text: str, variable: str) -> list[str]:
    pattern = re.compile(r"set\(\s*" + re.escape(variable) + r"\s*(.*?)\n\)", re.DOTALL)
    match = pattern.search(cmake_text)
    if not match:
        raise RuntimeError(f"failed to find {variable} in CMakeLists.txt")
    items: list[str] = []
    for raw_line in match.group(1).splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        items.extend(token for token in line.split() if token)
    if not items:
        raise RuntimeError(f"{variable} is empty in CMakeLists.txt")
    return items


def build_qmake_pro(cmake_text: str) -> str:
    sources = parse_cmake_list(cmake_text, "TEACH_PANDANT_SOURCES")
    headers = parse_cmake_list(cmake_text, "TEACH_PANDANT_HEADERS")

    def format_list(label: str, items: list[str]) -> list[str]:
        lines = [f"{label} += \\"]
        for index, item in enumerate(items):
            suffix = " \\" if index < len(items) - 1 else ""
            lines.append(f"    {item}{suffix}")
        return lines

    lines = [
        "QT += core gui qml quick network opengl xml",
        "CONFIG += c++14 release",
        "TEMPLATE = app",
        f"TARGET = {REMOTE_BINARY}",
        "",
        "INCLUDEPATH += $$PWD/include",
        "DEPENDPATH += $$PWD/include",
        "",
        "DESTDIR = $$OUT_PWD/bin",
        "OBJECTS_DIR = $$OUT_PWD/obj",
        "MOC_DIR = $$OUT_PWD/moc",
        "RCC_DIR = $$OUT_PWD/rcc",
        "UI_DIR = $$OUT_PWD/ui",
        "",
    ]
    lines.extend(format_list("SOURCES", sources))
    lines.append("")
    lines.extend(format_list("HEADERS", headers))
    lines.extend(
        [
            "",
            "DISTFILES += \\",
            "    qml/main.qml",
            "",
            "QMAKE_POST_LINK += mkdir -p $$OUT_PWD/qml $$OUT_PWD/robot_assets/jxb/urdf $$OUT_PWD/robot_assets/jxb/meshes && \\",
            "    cp -r $$PWD/qml/* $$OUT_PWD/qml/ && \\",
            "    cp -r $$PWD/../jxb/urdf/* $$OUT_PWD/robot_assets/jxb/urdf/ && \\",
            "    cp -r $$PWD/../jxb/meshes/* $$OUT_PWD/robot_assets/jxb/meshes/",
            "",
        ]
    )
    return "\n".join(lines)


def discover_remote_port(project_dir: Path) -> int:
    candidates = [
        (
            project_dir.parent / "arm_control" / "launch" / "arm_control_demo.launch.py",
            re.compile(r"""tcp_gateway_port["']?\s*:\s*(\d+)"""),
        ),
        (
            project_dir.parent / "arm_control" / "src" / "ros_nodes" / "teach_pandant_bridge_server.cpp",
            re.compile(r"""declare_parameter<int>\("tcp_gateway_port",\s*(\d+)\)"""),
        ),
        (
            project_dir / "src" / "remote_main.cpp",
            re.compile(r"""envPortOrDefault\("TEACH_PANDANT_REMOTE_PORT",\s*(\d+)\)"""),
        ),
    ]
    for path, pattern in candidates:
        if not path.exists():
            continue
        match = pattern.search(path.read_text(encoding="utf-8"))
        if match:
            return int(match.group(1))
    return 44000


def discover_local_ip_for_target(target_host: str) -> str:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect((target_host, 9))
        local_ip = sock.getsockname()[0]
    finally:
        sock.close()
    if not local_ip or local_ip.startswith("127."):
        raise RuntimeError(f"failed to determine local IP for board host {target_host}")
    return local_ip


class RemoteHost:
    def __init__(self, host: str, port: int, user: str, password: str) -> None:
        self.host = host
        self.port = port
        self.user = user
        self.password = password
        self.ssh = paramiko.SSHClient()
        self.ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        self.sftp: paramiko.SFTPClient | None = None

    def connect(self) -> None:
        self.ssh.connect(
            hostname=self.host,
            port=self.port,
            username=self.user,
            password=self.password,
            timeout=10,
        )
        self.sftp = self.ssh.open_sftp()

    def close(self) -> None:
        try:
            if self.sftp is not None:
                self.sftp.close()
        finally:
            self.ssh.close()

    def run(self, command: str) -> str:
        quoted = f"bash -lc {shlex.quote(command)}"
        stdin, stdout, stderr = self.ssh.exec_command(quoted)
        exit_code = stdout.channel.recv_exit_status()
        out = stdout.read().decode(errors="ignore")
        err = stderr.read().decode(errors="ignore")
        if out:
            print(out, end="")
        if err:
            print(err, end="", file=sys.stderr)
        if exit_code != 0:
            raise RuntimeError(f"{self.host}: command failed with exit code {exit_code}: {command}")
        return out

    def read_text(self, path: str) -> str:
        assert self.sftp is not None
        with self.sftp.open(path, "r") as handle:
            return handle.read().decode("utf-8")

    def write_text(self, path: str, content: str, mode: int | None = None) -> None:
        assert self.sftp is not None
        with self.sftp.open(path, "w") as handle:
            handle.write(content.encode("utf-8"))
        if mode is not None:
            self.sftp.chmod(path, mode)

    def upload_file(self, local_path: Path, remote_path: str) -> None:
        assert self.sftp is not None
        ensure_remote_dir(self.sftp, posixpath.dirname(remote_path))
        self.sftp.put(str(local_path), remote_path)

    def download_file(self, remote_path: str, local_path: Path) -> None:
        assert self.sftp is not None
        local_path.parent.mkdir(parents=True, exist_ok=True)
        self.sftp.get(remote_path, str(local_path))


def ensure_remote_dir(sftp: paramiko.SFTPClient, remote_dir: str) -> None:
    if not remote_dir:
        return
    current = ""
    for part in remote_dir.strip("/").split("/"):
        current = f"{current}/{part}" if current else f"/{part}"
        try:
            sftp.stat(current)
        except FileNotFoundError:
            sftp.mkdir(current)


def upload_tree(sftp: paramiko.SFTPClient, local_root: Path, remote_root: str) -> None:
    for root, dirs, files in os.walk(local_root):
        dirs[:] = [name for name in dirs if name not in EXCLUDED_NAMES]
        rel_dir = Path(root).relative_to(local_root)
        remote_dir = remote_root if rel_dir == Path(".") else posixpath.join(remote_root, *rel_dir.parts)
        ensure_remote_dir(sftp, remote_dir)
        for name in files:
            if name in EXCLUDED_NAMES:
                continue
            local_path = Path(root) / name
            if not local_path.is_file():
                continue
            remote_path = posixpath.join(remote_dir, name)
            sftp.put(str(local_path), remote_path)


def make_remote_connection_env(remote_host: str, remote_port: int) -> str:
    return (
        "# Autogenerated by teach-pendant-arm-deploy.\n"
        f"export TEACH_PANDANT_REMOTE_HOST={shlex.quote(remote_host)}\n"
        f"export TEACH_PANDANT_REMOTE_PORT={int(remote_port)}\n"
    )


def make_start_wrapper(app_dir: str, remote_host: str, remote_port: int) -> str:
    return f"""#!/bin/sh
APP_ROOT={app_dir}/teach_pandant
if [ -f "$APP_ROOT/remote_connection.env" ]; then
    . "$APP_ROOT/remote_connection.env"
fi
: "${{TEACH_PANDANT_REMOTE_HOST:={remote_host}}}"
: "${{TEACH_PANDANT_REMOTE_PORT:={int(remote_port)}}}"
str=$(devmem2 0x44E10604 2>/dev/null)
val=${{str#*:}}
val=$(printf '%s' "$val" | tr -d '[:space:]')
if [ "$val" = "0x20FC0382" ]; then
    unset QT_QPA_FB_TSLIB
    export QT_QPA_PLATFORM=eglfs
    export QT_QPA_EGLFS_KMS_CONFIG=/etc/qt5/eglfs_kms_cfg.json
    export QT_QPA_EGLFS_TSLIB=1
else
    unset QT_QPA_EGLFS_KMS_CONFIG
    unset QT_QPA_EGLFS_TSLIB
    export QT_QPA_PLATFORM=linuxfb
    export QT_QPA_FB_TSLIB=1
fi
cd "$APP_ROOT" || exit 1
exec "$APP_ROOT/bin/{REMOTE_BINARY}" >>"$APP_ROOT/run.log" 2>&1
"""


def make_local_package(
    project_dir: Path,
    jxb_dir: Path,
    binary_path: Path,
    remote_host: str,
    remote_port: int,
) -> Path:
    tmp_dir = Path(tempfile.mkdtemp(prefix="teach_pandant_arm_"))
    app_root = tmp_dir / "teach_pandant"
    (app_root / "bin").mkdir(parents=True)
    shutil.copy2(binary_path, app_root / "bin" / REMOTE_BINARY)
    shutil.copytree(project_dir / "qml", app_root / "qml")
    shutil.copytree(jxb_dir / "urdf", app_root / "robot_assets" / "jxb" / "urdf")
    shutil.copytree(jxb_dir / "meshes", app_root / "robot_assets" / "jxb" / "meshes")
    (app_root / "remote_connection.env").write_text(
        make_remote_connection_env(remote_host, remote_port),
        encoding="utf-8",
    )
    (tmp_dir / "SmartRobot").write_text(
        make_start_wrapper("/userfs/app", remote_host, remote_port),
        encoding="utf-8",
    )
    os.chmod(tmp_dir / "SmartRobot", 0o775)

    archive_path = tmp_dir.parent / f"{tmp_dir.name}.tgz"
    with tarfile.open(archive_path, "w:gz") as archive:
        archive.add(app_root, arcname="teach_pandant")
        archive.add(tmp_dir / "SmartRobot", arcname="SmartRobot")
    return archive_path


def ensure_startup_script(board: RemoteHost) -> None:
    startup_path = "/etc/startup.sh"
    startup_text = board.read_text(startup_path)
    if "/userfs/app/SmartRobot" in startup_text:
        return

    wrapper = """if [ -f /userfs/app/SmartRobot ] ;then
    /userfs/app/SmartRobot &
else
    /userfs/app/robot_teach_panel &
fi
"""
    if "/userfs/app/robot_teach_panel &" in startup_text:
        updated = startup_text.replace("/userfs/app/robot_teach_panel &", wrapper.rstrip("\n"), 1)
    else:
        updated = startup_text.rstrip() + "\n\n" + wrapper

    timestamp = time.strftime("%Y%m%d_%H%M%S")
    temp_path = f"/etc/startup.sh.codex.{timestamp}.new"
    board.write_text(temp_path, updated, 0o755)
    board.run(
        f"cp -p {shlex.quote(startup_path)} {shlex.quote(startup_path)}.bak.{timestamp} && "
        f"mv {shlex.quote(temp_path)} {shlex.quote(startup_path)} && "
        f"chmod +x {shlex.quote(startup_path)}"
    )


def deploy_to_board(board: RemoteHost, package_path: Path, board_app_dir: str, restart: bool) -> None:
    remote_pkg = "/tmp/teach_pandant_arm_pkg.tgz"
    board.upload_file(package_path, remote_pkg)
    ensure_startup_script(board)

    timestamp = time.strftime("%Y%m%d_%H%M%S")
    commands = [
        f"ts={timestamp}",
        f"stage={shlex.quote(board_app_dir)}/.deploy_stage_$ts",
        'mkdir -p "$stage"',
        f"tar xzf {shlex.quote(remote_pkg)} -C \"$stage\"",
        f'if [ -f {shlex.quote(board_app_dir)}/SmartRobot ]; then mv {shlex.quote(board_app_dir)}/SmartRobot {shlex.quote(board_app_dir)}/SmartRobot.bak.$ts; fi',
        f'if [ -d {shlex.quote(board_app_dir)}/teach_pandant ]; then mv {shlex.quote(board_app_dir)}/teach_pandant {shlex.quote(board_app_dir)}/teach_pandant.bak.$ts; fi',
        f'mv "$stage"/teach_pandant {shlex.quote(board_app_dir)}/teach_pandant',
        f'mv "$stage"/SmartRobot {shlex.quote(board_app_dir)}/SmartRobot',
        'rmdir "$stage"',
        f"chmod +x {shlex.quote(board_app_dir)}/SmartRobot {shlex.quote(board_app_dir)}/teach_pandant/bin/{REMOTE_BINARY}",
        f"chown -R root:root {shlex.quote(board_app_dir)}/teach_pandant {shlex.quote(board_app_dir)}/SmartRobot",
        f"rm -f {shlex.quote(remote_pkg)}",
        "sync",
    ]

    if restart:
        commands.extend(
            [
                f"pid=$(pidof {REMOTE_BINARY} || true)",
                'if [ -n "$pid" ]; then kill $pid || true; sleep 2; fi',
                f"pid=$(pidof {REMOTE_BINARY} || true)",
                'if [ -n "$pid" ]; then kill -9 $pid || true; sleep 1; fi',
                f'mv {shlex.quote(board_app_dir)}/teach_pandant/run.log {shlex.quote(board_app_dir)}/teach_pandant/run.log.bak.$ts 2>/dev/null || true',
                f"{shlex.quote(board_app_dir)}/SmartRobot &",
                "sleep 6",
                f"pid=$(pidof {REMOTE_BINARY} || true)",
                'echo "PID=$pid"',
                'if [ -n "$pid" ]; then set -- $pid; tr \'\\0\' \'\\n\' < /proc/$1/environ | grep \'^QT_\' | sort; fi',
                f"tail -n 120 {shlex.quote(board_app_dir)}/teach_pandant/run.log || true",
            ]
        )

    board.run("\n".join(commands))


def main() -> int:
    args = parse_args()
    project_dir = Path(args.project_dir).resolve()
    jxb_dir = Path(args.jxb_dir).resolve() if args.jxb_dir else (project_dir.parent / "jxb").resolve()
    ensure_project_layout(project_dir, jxb_dir)
    remote_host = args.remote_host or discover_local_ip_for_target(args.board_host)
    remote_port = args.remote_port or discover_remote_port(project_dir)

    cmake_text = (project_dir / "CMakeLists.txt").read_text(encoding="utf-8")
    qmake_pro = build_qmake_pro(cmake_text)

    lyx = RemoteHost(args.lyx_host, args.lyx_port, args.lyx_user, args.lyx_password)
    board = RemoteHost(args.board_host, args.board_port, args.board_user, args.board_password)

    archive_path: Path | None = None
    try:
        print(f"Board runtime target: {remote_host}:{remote_port}")
        print(f"[1/5] Connecting to lyx {args.lyx_user}@{args.lyx_host}:{args.lyx_port}")
        lyx.connect()
        print(f"[2/5] Syncing sources to lyx: {args.lyx_base}")
        remote_src = posixpath.join(args.lyx_base, "src")
        remote_project = posixpath.join(remote_src, "teach_pandant")
        remote_jxb = posixpath.join(remote_src, "jxb")
        lyx.run(f"rm -rf {shlex.quote(remote_project)} {shlex.quote(remote_jxb)} && mkdir -p {shlex.quote(remote_src)}")
        assert lyx.sftp is not None
        upload_tree(lyx.sftp, project_dir, remote_project)
        upload_tree(lyx.sftp, jxb_dir, remote_jxb)
        lyx.write_text(posixpath.join(remote_project, REMOTE_QMAKE_PRO), qmake_pro)

        print("[3/5] Cross-building armv7 binary on lyx")
        lyx.run(
            "\n".join(
                [
                    "set -e",
                    "source /usr/local/arago-2017.12/environment-setup",
                    f"cd {shlex.quote(remote_project)}",
                    f"rm -rf {shlex.quote(REMOTE_BUILD_DIR)}",
                    f"mkdir -p {shlex.quote(REMOTE_BUILD_DIR)}",
                    f"cd {shlex.quote(REMOTE_BUILD_DIR)}",
                    f"qmake {shlex.quote(posixpath.join(remote_project, REMOTE_QMAKE_PRO))}",
                    'make -j"$(getconf _NPROCESSORS_ONLN 2>/dev/null || echo 4)"',
                    f"file {shlex.quote(posixpath.join(remote_project, REMOTE_BUILD_DIR, 'bin', REMOTE_BINARY))}",
                ]
            )
        )

        with tempfile.TemporaryDirectory(prefix="teach_pandant_remote_bin_") as temp_dir:
            local_binary = Path(temp_dir) / REMOTE_BINARY
            lyx.download_file(
                posixpath.join(remote_project, REMOTE_BUILD_DIR, "bin", REMOTE_BINARY),
                local_binary,
            )

            print("[4/5] Building deploy package locally")
            archive_path = make_local_package(project_dir, jxb_dir, local_binary, remote_host, remote_port)

            print(f"[5/5] Deploying to board {args.board_user}@{args.board_host}:{args.board_port}")
            board.connect()
            deploy_to_board(board, archive_path, args.board_app_dir, restart=not args.skip_restart)

        print("Deployment completed.")
        print(f"Board log: {args.board_app_dir}/teach_pandant/run.log")
        return 0
    except Exception as exc:
        print(f"deploy failed: {exc}", file=sys.stderr)
        return 1
    finally:
        if archive_path is not None and archive_path.exists():
            archive_path.unlink()
        lyx.close()
        board.close()


if __name__ == "__main__":
    raise SystemExit(main())
