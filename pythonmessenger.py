import array
import io
import json
import math
import os
import platform
import queue
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import wave

BEACON_PORT = 50006
MSG_PORT = 50007
AUDIO_PORT = 50008
VIDEO_PORT = 50009
BEACON_INTERVAL = 3.0
PEER_TIMEOUT = 10.0

AUDIO_RATE = 16000
AUDIO_CHANNELS = 1
AUDIO_BLOCKSIZE = 640  # 40ms frames at 16kHz int16

VIDEO_WIDTH = 320
VIDEO_HEIGHT = 240
VIDEO_FPS = 12
VIDEO_JPEG_QUALITY = 55
MAX_UDP_DATAGRAM = 60000

BASE_DIR = os.getcwd()
INBOX_DIR = os.path.join(BASE_DIR, "p2p_inbox")
AUTO_LOG_FILE = os.path.join(BASE_DIR, "p2p_session_log.txt")
NICKNAMES_FILE = os.path.join(BASE_DIR, "p2p_nicknames.json")
GROUPS_FILE = os.path.join(BASE_DIR, "p2p_groups.json")
STATE_FILE = os.path.join(BASE_DIR, "p2p_state.json")


def is_phone_device():
    env = os.environ
    if any(k in env for k in ("ANDROID_ROOT", "ANDROID_DATA", "TERMUX_VERSION")):
        return True
    prefix = env.get("PREFIX", "").lower()
    if "com.termux" in prefix:
        return True
    plat = platform.platform().lower()
    if "android" in plat or "iphone" in plat or "ios" in plat:
        return True
    return False


IS_TERMUX = is_phone_device()
HAS_DISPLAY = bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")) or (
    platform.system().lower() == "windows"
)
HAS_FFMPEG = shutil.which("ffmpeg") is not None

# Desktop-preferred modules (kept optional so Termux skips heavy source builds)
try:
    import numpy as np
    HAS_NUMPY = True
except ImportError:
    np = None
    HAS_NUMPY = False

try:
    import sounddevice as sd
    HAS_SOUNDDEVICE = HAS_NUMPY and not IS_TERMUX
except ImportError:
    sd = None
    HAS_SOUNDDEVICE = False

try:
    import cv2
    HAS_CV2 = not IS_TERMUX
except ImportError:
    cv2 = None
    HAS_CV2 = False

try:
    from PIL import Image, ImageTk
    HAS_PIL = True
except ImportError:
    Image = None
    ImageTk = None
    HAS_PIL = False

try:
    import tkinter as tk
    HAS_TK = HAS_DISPLAY and not IS_TERMUX
except ImportError:
    tk = None
    HAS_TK = False


def load_json_dict(path):
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_json_dict(path, data):
    try:
        tmp_path = f"{path}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        os.replace(tmp_path, path)
    except OSError:
        pass


def ring_phone(caller_label):
    """Ring/vibrate/beep when running on a phone and receiving a call."""
    print(f"\n*** RING RING! Incoming call from {caller_label} ***\a")

    if shutil.which("termux-vibrate"):
        subprocess.Popen(
            ["termux-vibrate", "-d", "1200", "-f"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    if shutil.which("termux-tts-speak"):
        subprocess.Popen(
            ["termux-tts-speak", f"Incoming call from {caller_label}"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    def beep_loop():
        for _ in range(3):
            try:
                sys.stdout.write("\a")
                sys.stdout.flush()
            except Exception:
                pass
            time.sleep(0.45)

    threading.Thread(target=beep_loop, daemon=True).start()


def recv_exact(conn, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = conn.recv(n - len(buf))
        if not chunk:
            return None
        buf.extend(chunk)
    return bytes(buf)


def send_frame(ip, port, header_dict, body_bytes=b"", timeout=4.0):
    header_bytes = json.dumps(header_dict).encode("utf-8")
    frame = struct.pack("!I", len(header_bytes)) + header_bytes + body_bytes
    with socket.create_connection((ip, port), timeout=timeout) as s:
        s.sendall(frame)


def open_path(path):
    system = platform.system().lower()
    try:
        if shutil.which("termux-open"):
            subprocess.Popen(["termux-open", path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif system == "windows":
            os.startfile(path)  # type: ignore[attr-defined]
        elif system == "darwin" and shutil.which("open"):
            subprocess.Popen(["open", path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif shutil.which("xdg-open"):
            subprocess.Popen(["xdg-open", path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:
        print(f"[Open Error] {e}")


def encode_wav_to_mp3(wav_path):
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        return None, "ffmpeg not found on PATH. Install ffmpeg to encode .mp3 voice notes."

    mp3_path = os.path.splitext(wav_path)[0] + ".mp3"
    proc = subprocess.run(
        [ffmpeg_bin, "-y", "-i", wav_path, "-codec:a", "libmp3lame", "-q:a", "4", mp3_path],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    if proc.returncode != 0 or not os.path.exists(mp3_path):
        return None, "ffmpeg failed while encoding MP3."

    with open(mp3_path, "rb") as f:
        data = f.read()
    try:
        os.remove(mp3_path)
    except OSError:
        pass
    return data, None


class P2PCliSuite:
    def __init__(self):
        os.makedirs(INBOX_DIR, exist_ok=True)
        if not os.path.exists(NICKNAMES_FILE):
            save_json_dict(NICKNAMES_FILE, {})
        if not os.path.exists(GROUPS_FILE):
            save_json_dict(GROUPS_FILE, {})

        default_host = socket.gethostname() or "peer"
        state = load_json_dict(STATE_FILE)

        saved_id = str(state.get("my_id", "")).strip().lower().replace(" ", "_")
        saved_name = str(state.get("my_display_name", "")).strip()
        saved_target = str(state.get("current_target", "all")).strip().lower()
        saved_entries = state.get("entries", [])

        self.my_id = saved_id or default_host.lower() or "peer"
        self.my_display_name = saved_name or (self.my_id if saved_id else default_host)
        self.is_phone = is_phone_device()

        self.data_lock = threading.Lock()
        self.nicknames = {str(k).lower(): str(v) for k, v in load_json_dict(NICKNAMES_FILE).items()}
        self.groups = {
            str(g).lower(): [str(m).strip().lower() for m in members if str(m).strip()]
            for g, members in load_json_dict(GROUPS_FILE).items()
            if isinstance(members, list)
        }

        if not self.nicknames and isinstance(state.get("nicknames"), dict):
            self.nicknames = {str(k).lower(): str(v) for k, v in state["nicknames"].items()}
        if not self.groups and isinstance(state.get("groups"), dict):
            self.groups = {
                str(g).lower(): [str(m).strip().lower() for m in members if str(m).strip()]
                for g, members in state["groups"].items()
                if isinstance(members, list)
            }

        self.peers = {}  # peer_id -> (ip, port, last_seen, display_name)
        self.peers_lock = threading.Lock()
        self.entries = [str(x) for x in saved_entries] if isinstance(saved_entries, list) else []
        self.entries_lock = threading.Lock()
        self.current_target = saved_target or "all"
        self.closing = False

        # Group / 1-on-1 call & video state (GUI opens only during calls)
        self.in_call = False
        self.call_participants = {}  # peer_id -> ip
        self.call_lock = threading.Lock()
        self.call_stop_event = threading.Event()
        self.call_tx_sock = None
        self.call_in_stream = None
        self.call_out_stream = None
        self.call_peer_queues = {}  # ip -> queue.Queue of int16 bytes
        self.call_queues_lock = threading.Lock()

        self.camera_enabled = False
        self.video_tx_sock = None
        self.latest_video_frames = {}  # peer_id -> (sender_name, jpeg_bytes)
        self.video_lock = threading.Lock()
        self.call_gui_stop = threading.Event()
        self.call_gui_thread = None

        self._write_auto_log()
        self.save_all_state()

    def save_all_state(self):
        with self.data_lock:
            nick_snap = dict(self.nicknames)
            group_snap = {k: list(v) for k, v in self.groups.items()}
            my_id_snap = self.my_id
            my_name_snap = self.my_display_name
            target_snap = self.current_target
        with self.entries_lock:
            entries_snap = list(self.entries)

        save_json_dict(NICKNAMES_FILE, nick_snap)
        save_json_dict(GROUPS_FILE, group_snap)
        save_json_dict(
            STATE_FILE,
            {
                "my_id": my_id_snap,
                "my_display_name": my_name_snap,
                "current_target": target_snap,
                "nicknames": nick_snap,
                "groups": group_snap,
                "entries": entries_snap,
                "updated_at": int(time.time()),
            },
        )

    def peer_label(self, peer_id, display_name=None):
        pid = str(peer_id).lower()
        with self.peers_lock:
            if display_name is None and pid in self.peers:
                display_name = self.peers[pid][3]
        with self.data_lock:
            nick = self.nicknames.get(pid, "").strip()
        dname = (display_name or pid).strip()
        if nick and dname.lower() != nick.lower():
            return f"{nick} ({dname}) [{pid}]"
        if nick:
            return f"{nick} [{pid}]"
        if dname.lower() != pid:
            return f"{dname} [{pid}]"
        return pid

    def _write_auto_log(self):
        with self.entries_lock:
            lines = list(self.entries)
        try:
            with open(AUTO_LOG_FILE, "w", encoding="utf-8") as f:
                f.write(f"Session start ({self.my_id}): {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
                for line in lines:
                    f.write(f"{line}\n")
        except OSError:
            pass
