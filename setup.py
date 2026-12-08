import os
import platform
import shutil
import subprocess
import sys

DESKTOP_PIP_DEPS = [
    "sounddevice>=0.4.6",
    "numpy>=1.24.0",
    "opencv-python>=4.8.0",
    "pillow>=10.0.0",
    "ffmpeg-python>=0.2.0",
]

# Keep Termux lightweight so pip doesn't stall compiling C/C++ packages
TERMUX_PIP_DEPS = [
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


def get_os_home_dir(os_kind):
    env = os.environ
    if os_kind == "windows":
        userprofile = env.get("USERPROFILE", "").strip()
        if userprofile:
            return os.path.abspath(userprofile)
        homedrive = env.get("HOMEDRIVE", "").strip()
        homepath = env.get("HOMEPATH", "").strip()
        if homedrive and homepath:
            return os.path.abspath(f"{homedrive}{homepath}")
        username = env.get("USERNAME", "").strip()
        if username:
            return os.path.abspath(f"C:\\Users\\{username}")
    elif os_kind == "termux":
        termux_home = env.get("HOME", "").strip()
        if termux_home:
            return os.path.abspath(termux_home)
        return "/data/data/com.termux/files/home"
    elif os_kind in ("linux", "macos"):
        home_env = env.get("HOME", "").strip()
        if home_env:
            return os.path.abspath(home_env)
    return os.path.abspath(os.path.expanduser("~"))


def run_cmd(cmd):
    if os.name != "nt" and hasattr(os, "geteuid") and os.geteuid() == 0 and cmd[0] == "sudo":
        cmd = cmd[1:]
    print("[setup] Running:", " ".join(cmd))
    res = subprocess.run(cmd, check=False)
    return res.returncode


def install_os_tools(os_kind):
    print(f"[setup] Detected OS: {os_kind}")

    if os_kind == "windows":
        if not shutil.which("ffmpeg") and shutil.which("winget"):
            run_cmd([
                "winget", "install", "--id", "Gyan.FFmpeg", "-e",
                "--accept-source-agreements", "--accept-package-agreements",
            ])

    elif os_kind == "termux":
        if shutil.which("pkg"):
            run_cmd(["pkg", "install", "-y", "ffmpeg"])
            run_cmd(["pkg", "install", "-y", "termux-api"])

    elif os_kind == "linux":
        if shutil.which("apt-get"):
            run_cmd(["sudo", "apt-get", "update"])
            run_cmd(["sudo", "apt-get", "install", "-y", "python3-tk", "ffmpeg"])
        elif shutil.which("pacman"):
            run_cmd(["sudo", "pacman", "-Sy", "--noconfirm", "tk", "ffmpeg"])
        elif shutil.which("dnf"):
            run_cmd(["sudo", "dnf", "install", "-y", "python3-tkinter", "ffmpeg"])
        elif shutil.which("apk"):
            run_cmd(["sudo", "apk", "add", "--no-cache", "ffmpeg"])

    elif os_kind == "macos":
        if shutil.which("brew"):
            run_cmd(["brew", "install", "python-tk", "ffmpeg"])


def pip_available():
    chk = subprocess.run(
        [sys.executable, "-m", "pip", "--version"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    return chk.returncode == 0


def get_pip_deps_for_os(os_kind):
    if os_kind == "termux":
        return TERMUX_PIP_DEPS
    return DESKTOP_PIP_DEPS


def install_pip_deps(os_kind):
    if not pip_available():
        print("[setup] pip is not available in this Python environment.")
        if os_kind == "termux" and shutil.which("pkg"):
            print("[setup] Try: pkg install -y python-pip")
        elif os_kind == "linux" and shutil.which("apt-get"):
            print("[setup] Try: sudo apt-get install -y python3-pip")
        return

    deps = get_pip_deps_for_os(os_kind)
    cmd = [sys.executable, "-m", "pip", "install"] + deps
    print("[setup] Installing pip packages:", " ".join(deps))
    rc = run_cmd(cmd)
    if rc != 0 and os_kind in ("linux", "termux", "macos"):
        run_cmd([sys.executable, "-m", "pip", "install", "--break-system-packages"] + deps)


def move_messenger_to_os_home(os_kind, script_name="pythonmessenger.py"):
    cwd_dir = os.path.abspath(os.getcwd())
    home_dir = get_os_home_dir(os_kind)
    os.makedirs(home_dir, exist_ok=True)
    dest_path = os.path.join(home_dir, script_name)

    print(f"[setup] Current working directory (os.getcwd()): {cwd_dir}")
    print(f"[setup] Target OS home directory ({os_kind}): {home_dir}")

    script_dir = os.path.dirname(os.path.abspath(__file__))

    candidate_paths = [
        os.path.join(cwd_dir, script_name),
        os.path.join(cwd_dir, "PYTHON-MESSENGER", script_name),
        os.path.join(home_dir, "PYTHON-MESSENGER", script_name),
        os.path.join(script_dir, script_name),
        os.path.join(script_dir, "PYTHON-MESSENGER", script_name),
    ]

    src_path = None
    for cand in candidate_paths:
        if os.path.isfile(cand):
            src_path = os.path.abspath(cand)
            break

    if not src_path:
        if os.path.isfile(dest_path):
            print(f"[setup] '{script_name}' is already in {os_kind} home directory: {dest_path}")
        else:
            print(f"[setup] Could not find '{script_name}' yet. Target path for {os_kind}: {dest_path}")
        return dest_path

    if os.path.abspath(src_path) == os.path.abspath(dest_path):
        print(f"[setup] '{script_name}' is already at {dest_path}")
        return dest_path

    shutil.move(src_path, dest_path)
    print(f"[setup] Moved '{src_path}' -> '{dest_path}'")
    return dest_path


def main():
    os_kind = detect_os()
    install_os_tools(os_kind)
    install_pip_deps(os_kind)
    dest = move_messenger_to_os_home(os_kind, "pythonmessenger.py")
    print(f"[setup] Done ({os_kind}). Run with: python \"{dest}\"")


if __name__ == "__main__":
    main()
