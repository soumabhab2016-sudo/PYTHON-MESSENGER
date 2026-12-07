import os
import platform
import shutil
import subprocess
import sys
from setuptools import setup
from setuptools.command.develop import develop
from setuptools.command.install import install

ALL_DEPS = [
    "sounddevice>=0.4.6",
    "numpy>=1.24.0",
    "opencv-python>=4.8.0",
    "pillow>=10.0.0",
    "ffmpeg-python>=0.2.0",
]


def detect_os():
    sys_name = platform.system().lower()
    env = os.environ
    if sys_name == "windows":
        return "windows"
    if sys_name == "darwin":
        return "macos"
    if sys_name == "linux":
        if "TERMUX_VERSION" in env or "com.termux" in env.get("PREFIX", "").lower():
            return "termux"
        return "linux"
    return "unknown"


def run_priv(cmd):
    if os.name != "nt" and hasattr(os, "geteuid") and os.geteuid() == 0 and cmd[0] == "sudo":
        cmd = cmd[1:]
    print("[setup] Running:", " ".join(cmd))
    subprocess.run(cmd, check=False)


def setup_os_deps():
    # Python is already running this script, so only install missing non-Python OS tools.
    os_kind = detect_os()
    print(f"[setup] Detected OS: {os_kind}")

    if os_kind == "windows":
        if not shutil.which("ffmpeg") and shutil.which("winget"):
            run_priv([
                "winget", "install", "--id", "Gyan.FFmpeg", "-e",
                "--accept-source-agreements", "--accept-package-agreements",
            ])

    elif os_kind == "termux":
        if shutil.which("pkg"):
            run_priv(["pkg", "install", "-y", "ffmpeg", "termux-api"])

    elif os_kind == "linux":
        if shutil.which("apt-get"):
            run_priv(["sudo", "apt-get", "update"])
            run_priv(["sudo", "apt-get", "install", "-y", "python3-tk", "ffmpeg"])
        elif shutil.which("pacman"):
            run_priv(["sudo", "pacman", "-Sy", "--noconfirm", "tk", "ffmpeg"])
        elif shutil.which("dnf"):
            run_priv(["sudo", "dnf", "install", "-y", "python3-tkinter", "ffmpeg"])
        elif shutil.which("apk"):
            run_priv(["sudo", "apk", "add", "--no-cache", "ffmpeg"])

    elif os_kind == "macos":
        if shutil.which("brew"):
            run_priv(["brew", "install", "python-tk", "ffmpeg"])


class CustomInstall(install):
    def run(self):
        setup_os_deps()
        super().run()


class CustomDevelop(develop):
    def run(self):
        setup_os_deps()
        super().run()


setup(
    name="p2p-lan-suite",
    version="1.4.0",
    description="Cross-platform P2P LAN suite with OS & pip setup, CLI, group chat & calls, MP3 voice notes, and files.",
    py_modules=["p2p_cli", "p2p_gui"],
    python_requires=">=3.8",
    install_requires=ALL_DEPS,
    cmdclass={
        "install": CustomInstall,
        "develop": CustomDevelop,
    },
    entry_points={
        "console_scripts": [
            "p2p-lan-suite=p2p_cli:main",
            "p2p-lan-gui=p2p_gui:main",
        ],
    },
)
