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
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
    except OSError:
        pass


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

        self.my_id = socket.gethostname().lower() or "peer"
        self.my_display_name = socket.gethostname() or self.my_id
        self.is_phone = is_phone_device()

        self.nicknames = {str(k).lower(): str(v) for k, v in load_json_dict(NICKNAMES_FILE).items()}
        self.groups = {
            str(g).lower(): [str(m).strip().lower() for m in members if str(m).strip()]
            for g, members in load_json_dict(GROUPS_FILE).items()
            if isinstance(members, list)
        }

        self.peers = {}  # peer_id -> (ip, port, last_seen, display_name)
        self.peers_lock = threading.Lock()
        self.entries = []
        self.entries_lock = threading.Lock()
        self.current_target = "all"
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

    def peer_label(self, peer_id, display_name=None):
        pid = str(peer_id).lower()
        with self.peers_lock:
            if display_name is None and pid in self.peers:
                display_name = self.peers[pid][3]
        dname = (display_name or pid).strip()
        nick = self.nicknames.get(pid, "").strip()
        if nick and dname.lower() != nick.lower():
            return f"{nick} ({dname}) [{pid}]"
        if nick:
            return f"{nick} [{pid}]"
        if dname.lower() != pid:
            return f"{dname} [{pid}]"
        return pid

    def _write_auto_log(self):
        with self.entries_lock:
            snap = list(self.entries)
        try:
            with open(AUTO_LOG_FILE, "w", encoding="utf-8") as f:
                for idx, line in enumerate(snap, start=1):
                    f.write(f"[{idx}] {line}\n")
        except OSError:
            pass

    def add_entry(self, text, print_it=True):
        with self.entries_lock:
            self.entries.append(text)
            idx = len(self.entries)
        self._write_auto_log()
        if print_it:
            print(f"\n[{idx}] {text}")

    def delete_entry_at(self, index_1based):
        with self.entries_lock:
            pos = index_1based - 1
            if not (0 <= pos < len(self.entries)):
                return None
            removed = self.entries.pop(pos)
            self.entries.append(f"[System] Deleted entry #{index_1based}: {removed}")
        self._write_auto_log()
        return removed

    def clear_entries(self):
        with self.entries_lock:
            self.entries.clear()
        self._write_auto_log()
        print("[System] Log cleared.")

    def save_entries_to_file(self, custom_path=None):
        with self.entries_lock:
            snap = list(self.entries)
        if not snap:
            print("[Save Log] No entries to save yet.")
            return
        path = custom_path or os.path.join(BASE_DIR, f"p2p_log_{int(time.time())}.txt")
        with open(path, "w", encoding="utf-8") as f:
            for idx, line in enumerate(snap, start=1):
                f.write(f"[{idx}] {line}\n")
        print(f"[System] Saved {len(snap)} entries to '{path}'")

    def _send_beacon_once(self):
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            pkt = json.dumps(
                {"type": "hello", "id": self.my_id, "name": self.my_display_name, "port": MSG_PORT}
            ).encode("utf-8")
            sock.sendto(pkt, ("255.255.255.255", BEACON_PORT))
            sock.close()
        except OSError:
            pass

    def search_peers_animated(self):
        print("Searching for peers", end="", flush=True)
        for _ in range(6):
            self._send_beacon_once()
            print(".", end="", flush=True)
            time.sleep(0.35)
        print()
        self.print_peers_and_groups()

    def print_peers_and_groups(self):
        active = self._get_active_peers()
        print("Groups:")
        if not self.groups:
            print("  (none)")
        else:
            for gname, members in sorted(self.groups.items()):
                print(f"  #{gname} -> {', '.join(members)}")

        print("Online Peers:")
        if not active:
            print("  (none discovered yet)")
        else:
            for pid, (ip, port, _seen, dname) in sorted(active.items()):
                print(f"  {self.peer_label(pid, dname)} @ {ip}:{port}")

    def _get_active_peers(self):
        now = time.time()
        with self.peers_lock:
            stale = [k for k, v in self.peers.items() if now - v[2] > PEER_TIMEOUT]
            for k in stale:
                del self.peers[k]
            return dict(self.peers)

    def _expand_targets(self, raw_target):
        tokens = [t.strip().lower() for t in (raw_target or self.current_target or "all").split(",") if t.strip()]
        expanded = []
        for tok in tokens:
            gname = tok[1:] if tok.startswith("#") else tok
            if gname in self.groups:
                expanded.extend(self.groups[gname])
            else:
                expanded.append(tok)
        return expanded, tokens

    def _resolve_recipients(self, expanded_targets):
        active = self._get_active_peers()
        if "*" in expanded_targets or "all" in expanded_targets:
            return list(active.items()), []

        found = []
        missing = []
        seen = set()
        for tid in expanded_targets:
            if tid == self.my_id or tid in seen:
                continue
            seen.add(tid)
            if tid in active:
                found.append((tid, active[tid]))
            else:
                missing.append(tid)
        return found, missing

    def _deliver_sync(self, header_base, body_bytes=b"", explicit_target_str=None):
        raw_target = explicit_target_str if explicit_target_str is not None else self.current_target
        expanded_targets, raw_tokens = self._expand_targets(raw_target)
        recipients, missing = self._resolve_recipients(expanded_targets)

        for m in missing:
            print(f"[Warn] Peer '{self.peer_label(m)}' is not currently online.")

        if not recipients:
            if "*" in expanded_targets or "all" in expanded_targets:
                print("[Warn] No online peers discovered yet. Type '/search' to scan.")
            return

        for pid, (ip, port, _seen, _dname) in recipients:
            header = dict(
                header_base,
                **{
                    "from": self.my_id,
                    "from_name": self.my_display_name,
                    "to": expanded_targets,
                },
            )
            try:
                send_frame(ip, port, header, body_bytes)
                self.add_entry(f"[Sent -> {self.peer_label(pid)}] {header.get('type')} ({','.join(raw_tokens)})")
            except OSError as e:
                print(f"[Error -> {self.peer_label(pid)} ({ip})] {e}")

    def _deliver(self, header_base, body_bytes=b"", explicit_target_str=None):
        threading.Thread(
            target=self._deliver_sync, args=(header_base, body_bytes, explicit_target_str), daemon=True
        ).start()

    # --- Group & 1-on-1 Call-Only GUI ---
    def _open_call_gui(self):
        if self.call_gui_thread and self.call_gui_thread.is_alive():
            return
        self.call_gui_stop.clear()

        def gui_worker():
            try:
                import tkinter as tk
            except Exception:
                return

            win = tk.Tk()
            win.title("P2P Group / Voice & Video Call")
            win.configure(bg="#0d1014")
            win.geometry("700x520")
            win.attributes("-topmost", True)

            header_lbl = tk.Label(
                win, text="Call Active", bg="#0d1014", fg="#e6edf3", font=("Segoe UI", 10, "bold")
            )
            header_lbl.pack(fill="x", padx=12, pady=(10, 4))

            grid_frame = tk.Frame(win, bg="#0d1014")
            grid_frame.pack(fill="both", expand=True, padx=12, pady=6)

            btn_row = tk.Frame(win, bg="#0d1014")
            btn_row.pack(pady=(4, 12))

            photo_refs = {}
            tile_widgets = {}

            def on_cam_toggle():
                if self.camera_enabled:
                    self._stop_camera()
                    cam_btn.config(text="Camera: OFF", bg="#252b34")
                else:
                    if self._start_camera():
                        cam_btn.config(text="Camera: ON", bg="#2ea043")

            def on_hangup():
                self.hangup_call(notify_peer=True)
                try:
                    win.destroy()
                except Exception:
                    pass

            cam_btn = tk.Button(
                btn_row, text="Camera: OFF", command=on_cam_toggle,
                bg="#252b34", fg="#ffffff", relief="flat", padx=10, pady=4, font=("Segoe UI", 9)
            )
            cam_btn.pack(side="left", padx=(0, 8))

            tk.Button(
                btn_row, text="Hang Up", command=on_hangup,
                bg="#da3633", fg="#ffffff", relief="flat", padx=12, pady=4, font=("Segoe UI", 9, "bold")
            ).pack(side="left")

            win.protocol("WM_DELETE_WINDOW", on_hangup)

            def rebuild_tiles(peer_ids):
                for w in grid_frame.winfo_children():
                    w.destroy()
                tile_widgets.clear()
                photo_refs.clear()

                ids = peer_ids or ["waiting"]
                cols = max(1, math.ceil(math.sqrt(len(ids))))
                for idx, pid in enumerate(ids):
                    r, c = divmod(idx, cols)
                    card = tk.Frame(grid_frame, bg="#1a1e24", padx=6, pady=6)
                    card.grid(row=r, column=c, padx=6, pady=6, sticky="nsew")
                    grid_frame.rowconfigure(r, weight=1)
                    grid_frame.columnconfigure(c, weight=1)

                    title_txt = "Waiting for participants..." if pid == "waiting" else self.peer_label(pid)
                    cap = tk.Label(card, text=title_txt, bg="#1a1e24", fg="#9aa4b2", font=("Segoe UI", 9, "bold"))
                    cap.pack(anchor="w")

                    vid = tk.Label(card, text="Audio Only", bg="#0d1014", fg="#79c0ff", font=("Segoe UI", 9))
                    vid.pack(fill="both", expand=True, pady=(4, 0))
                    tile_widgets[pid] = (cap, vid)

            def tick():
                if self.call_gui_stop.is_set() or not self.in_call or self.closing:
                    try:
                        win.destroy()
                    except Exception:
                        pass
                    return

                with self.call_lock:
                    active_ids = sorted(self.call_participants.keys())
                with self.video_lock:
                    v_snap = dict(self.latest_video_frames)

                all_ids = sorted(set(active_ids) | set(v_snap.keys()))
                names_str = ", ".join(self.peer_label(x) for x in all_ids) if all_ids else "No peers yet"
                header_lbl.config(text=f"In Call ({len(all_ids)}): {names_str}")

                if set(tile_widgets.keys()) != set(all_ids or ["waiting"]):
                    rebuild_tiles(all_ids)

                for pid, (_cap, vid) in tile_widgets.items():
                    if pid in v_snap:
                        _sname, jpg = v_snap[pid]
                        try:
                            from PIL import Image, ImageTk
                            img = Image.open(io.BytesIO(jpg)).resize((280, 210))
                            photo = ImageTk.PhotoImage(img)
                            photo_refs[pid] = photo
                            vid.config(image=photo, text="")
                        except Exception:
                            pass

                win.after(50, tick)

            win.after(50, tick)
            try:
                win.mainloop()
            except Exception:
                pass

        self.call_gui_thread = threading.Thread(target=gui_worker, daemon=True)
        self.call_gui_thread.start()

    def _start_camera(self):
        if not self.in_call:
            print("[Video] Start a call first.")
            return False
        try:
            import cv2  # noqa: F401
            from PIL import Image, ImageTk  # noqa: F401
        except ImportError:
            print("[Video] Requires 'opencv-python' and 'pillow' (pip install opencv-python pillow).")
            return False

        self.camera_enabled = True
        threading.Thread(target=self._video_tx_loop, daemon=True).start()
        print("[Video] Camera ON for call.")
        return True

    def _stop_camera(self):
        self.camera_enabled = False
        if self.video_tx_sock:
            try:
                self.video_tx_sock.close()
            except OSError:
                pass
            self.video_tx_sock = None

    def _video_tx_loop(self):
        import cv2

        cap = cv2.VideoCapture(0)
        if not cap.isOpened():
            print("[Video Error] Could not open webcam.")
            self.camera_enabled = False
            return

        cap.set(cv2.CAP_PROP_FRAME_WIDTH, VIDEO_WIDTH)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, VIDEO_HEIGHT)

        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.video_tx_sock = sock
        interval = 1.0 / VIDEO_FPS
        meta = json.dumps({"from": self.my_id, "name": self.my_display_name}).encode("utf-8") + b"\n"

        try:
            while self.camera_enabled and self.in_call and not self.closing:
                ok, frame = cap.read()
                if ok and frame is not None:
                    resized = cv2.resize(frame, (VIDEO_WIDTH, VIDEO_HEIGHT))
                    enc_ok, buf = cv2.imencode(
                        ".jpg", resized, [int(cv2.IMWRITE_JPEG_QUALITY), VIDEO_JPEG_QUALITY]
                    )
                    if enc_ok:
                        pkt = meta + buf.tobytes()
                        if len(pkt) <= MAX_UDP_DATAGRAM:
                            with self.call_lock:
                                targets = list(self.call_participants.values())
                            for peer_ip in targets:
                                try:
                                    sock.sendto(pkt, (peer_ip, VIDEO_PORT))
                                except OSError:
                                    pass
                time.sleep(interval)
        finally:
            cap.release()
            try:
                sock.close()
            except OSError:
                pass
            self.video_tx_sock = None
            self.camera_enabled = False

    def _add_call_participant(self, peer_id, peer_ip):
        pid = peer_id.lower()
        with self.call_lock:
            self.call_participants[pid] = peer_ip
        with self.call_queues_lock:
            if peer_ip not in self.call_peer_queues:
                self.call_peer_queues[peer_ip] = queue.Queue(maxsize=100)

    def _remove_call_participant(self, peer_id):
        pid = peer_id.lower()
        with self.call_lock:
            removed_ip = self.call_participants.pop(pid, None)
        if removed_ip:
            with self.call_queues_lock:
                self.call_peer_queues.pop(removed_ip, None)
        with self.video_lock:
            self.latest_video_frames.pop(pid, None)
        with self.call_lock:
            empty = len(self.call_participants) == 0
        if empty and self.in_call:
            self.hangup_call(notify_peer=False)

    def start_call(self, target_str=None):
        raw_target = target_str or self.current_target
        expanded, _ = self._expand_targets(raw_target)
        recipients, missing = self._resolve_recipients(expanded)

        for m in missing:
            print(f"[Call] Peer '{self.peer_label(m)}' is not online.")

        if not recipients:
            print("[Call] No online peers found for that call target.")
            return

        for pid, (ip, _port, _seen, _dname) in recipients:
            self._add_call_participant(pid, ip)

        self._deliver(
            {"type": "call_invite", "audio_port": AUDIO_PORT, "video_port": VIDEO_PORT},
            b"",
            explicit_target_str=raw_target,
        )
        names = ", ".join(self.peer_label(pid, dname) for pid, (_ip, _p, _s, dname) in recipients)
        self.add_entry(f"[Call] Inviting to call: {names}")
        self.start_audio_session()

    def start_audio_session(self):
        if self.in_call:
            self._open_call_gui()
            return
        try:
            import sounddevice as sd
            import numpy as np
        except ImportError:
            print("[Call] Requires 'sounddevice' and 'numpy' (pip install sounddevice numpy).")
            return

        self.in_call = True
        self.call_stop_event.clear()

        try:
            tx_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self.call_tx_sock = tx_sock

            def out_cb(outdata, frames, time_info, status):
                with self.call_queues_lock:
                    qs = list(self.call_peer_queues.values())

                mixed = None
                expected_samples = outdata.size
                for q in qs:
                    try:
                        raw_pcm = q.get_nowait()
                        arr = np.frombuffer(raw_pcm, dtype="int16")
                        if arr.size == expected_samples:
                            f_arr = arr.astype("float32")
                            mixed = f_arr if mixed is None else (mixed + f_arr)
                    except queue.Empty:
                        continue

                if mixed is None:
                    outdata.fill(0)
                else:
                    clipped = np.clip(mixed, -32768.0, 32767.0).astype("int16")
                    outdata[:] = clipped.reshape(outdata.shape)

            def in_cb(indata, frames, time_info, status):
                if self.in_call and not self.call_stop_event.is_set() and self.call_tx_sock:
                    with self.call_lock:
                        ips = list(self.call_participants.values())
                    pcm = indata.tobytes()
                    for ip in ips:
                        try:
                            self.call_tx_sock.sendto(pcm, (ip, AUDIO_PORT))
                        except OSError:
                            pass

            self.call_out_stream = sd.OutputStream(
                samplerate=AUDIO_RATE, channels=AUDIO_CHANNELS, dtype="int16", blocksize=AUDIO_BLOCKSIZE, callback=out_cb
            )
            self.call_in_stream = sd.InputStream(
                samplerate=AUDIO_RATE, channels=AUDIO_CHANNELS, dtype="int16", blocksize=AUDIO_BLOCKSIZE, callback=in_cb
            )
            self.call_out_stream.start()
            self.call_in_stream.start()
            self.add_entry("[Call] Audio session active.")
            self._open_call_gui()
        except Exception as e:
            print(f"[Call Error] {e}")
            self.hangup_call(notify_peer=False)

    def hangup_call(self, notify_peer=True):
        if not self.in_call:
            return
        with self.call_lock:
            peers_snap = dict(self.call_participants)
            self.call_participants.clear()

        self.in_call = False
        self.call_stop_event.set()
        self.call_gui_stop.set()
        self._stop_camera()

        for stream in (self.call_in_stream, self.call_out_stream):
            if stream:
                try:
                    stream.stop()
                    stream.close()
                except Exception:
                    pass
        self.call_in_stream = None
        self.call_out_stream = None

        if self.call_tx_sock:
            try:
                self.call_tx_sock.close()
            except OSError:
                pass
            self.call_tx_sock = None

        with self.call_queues_lock:
            self.call_peer_queues.clear()
        with self.video_lock:
            self.latest_video_frames.clear()

        if notify_peer and peers_snap:
            active = self._get_active_peers()
            for pid, ip in peers_snap.items():
                port = active[pid][1] if pid in active else MSG_PORT
                threading.Thread(
                    target=lambda p_ip=ip, p_port=port, p_id=pid: send_frame(
                        p_ip, p_port, {"type": "call_end", "from": self.my_id, "from_name": self.my_display_name, "to": [p_id]}
                    ),
                    daemon=True,
                ).start()
            self.add_entry("[Call] Call ended.")

    def record_and_send_voice(self, duration=None, explicit_target=None):
        try:
            import sounddevice as sd
            import numpy as np
        except ImportError:
            print("[Mic] Requires 'sounddevice' and 'numpy' (pip install sounddevice numpy).")
            return

        sample_rate = 44100
        channels = 1
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp_wav:
            wav_path = tmp_wav.name

        try:
            if duration is not None:
                print(f"[Mic] Recording for {duration}s...")
                audio = sd.rec(int(duration * sample_rate), samplerate=sample_rate, channels=channels, dtype="int16")
                sd.wait()
            else:
                print("[Mic] Recording... press ENTER to stop.")
                chunks = []
                stop_flag = threading.Event()

                def cb(indata, frames, time_info, status):
                    if not stop_flag.is_set():
                        chunks.append(indata.copy())

                with sd.InputStream(samplerate=sample_rate, channels=channels, dtype="int16", callback=cb):
                    input()
                    stop_flag.set()

                if not chunks:
                    print("[Mic] Nothing recorded.")
                    return
                audio = np.concatenate(chunks, axis=0)

            with wave.open(wav_path, "wb") as wf:
                wf.setnchannels(channels)
                wf.setsampwidth(2)
                wf.setframerate(sample_rate)
                wf.writeframes(audio.tobytes())

            mp3_bytes, err = encode_wav_to_mp3(wav_path)
            if err:
                print(f"[Mic Error] {err}")
                return

            filename = f"voice_{int(time.time())}.mp3"
            self._deliver(
                {"type": "voice", "filename": filename, "size": len(mp3_bytes)},
                body_bytes=mp3_bytes,
                explicit_target_str=explicit_target,
            )
        finally:
            if os.path.exists(wav_path):
                try:
                    os.remove(wav_path)
                except OSError:
                    pass

    def send_file_path(self, file_path, explicit_target=None):
        clean_path = file_path.strip().strip('"').strip("'")
        if not clean_path or not os.path.isfile(clean_path):
            print(f"[File] Not found: {clean_path}")
            return
        with open(clean_path, "rb") as f:
            data = f.read()
        filename = os.path.basename(clean_path)
        self._deliver(
            {"type": "file", "filename": filename, "size": len(data)},
            body_bytes=data,
            explicit_target_str=explicit_target,
        )

    def exit_with_bye(self):
        if self.closing:
            return
        self.closing = True
        self.hangup_call(notify_peer=False)
        self._deliver_sync({"type": "bye", "text": "Bye"}, b"")
        time.sleep(0.15)
        self._write_auto_log()
        print("Bye!")

    # --- Network Listeners ---
    def start_threads(self):
        threading.Thread(target=self._beacon_sender, daemon=True).start()
        threading.Thread(target=self._beacon_listener, daemon=True).start()
        threading.Thread(target=self._tcp_server, daemon=True).start()
        threading.Thread(target=self._udp_audio_listener, daemon=True).start()
        threading.Thread(target=self._udp_video_listener, daemon=True).start()

    def _beacon_sender(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        while not self.closing:
            self._send_beacon_once()
            time.sleep(BEACON_INTERVAL)

    def _beacon_listener(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("", BEACON_PORT))
        while not self.closing:
            try:
                data, addr = sock.recvfrom(2048)
                raw = data.decode("utf-8", errors="replace").strip()
                if raw.startswith("{"):
                    obj = json.loads(raw)
                    pid = str(obj.get("id", "")).strip().lower()
                    dname = str(obj.get("name", pid)).strip() or pid
                    pport = int(obj.get("port", MSG_PORT))
                else:
                    parts = raw.split("|")
                    if len(parts) < 3 or parts[0] != "HELLO":
                        continue
                    pid = parts[1].strip().lower()
                    pport = int(parts[2])
                    dname = parts[3].strip() if len(parts) >= 4 and parts[3].strip() else pid

                if pid and pid != self.my_id:
                    with self.peers_lock:
                        self.peers[pid] = (addr[0], pport, time.time(), dname)
            except Exception:
                pass

    def _udp_audio_listener(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("", AUDIO_PORT))
        sock.settimeout(0.5)
        while not self.closing:
            try:
                data, addr = sock.recvfrom(8192)
                if self.in_call and data:
                    with self.call_queues_lock:
                        q = self.call_peer_queues.get(addr[0])
                        if q is None:
                            q = queue.Queue(maxsize=100)
                            self.call_peer_queues[addr[0]] = q
                    try:
                        q.put_nowait(data)
                    except queue.Full:
                        pass
            except socket.timeout:
                continue
            except Exception:
                pass

    def _udp_video_listener(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("", VIDEO_PORT))
        sock.settimeout(0.5)
        while not self.closing:
            try:
                data, addr = sock.recvfrom(65535)
                if not self.in_call or not data:
                    continue
                if data.startswith(b"{") and b"\n" in data:
                    nl = data.index(b"\n")
                    meta = json.loads(data[:nl].decode("utf-8", errors="replace"))
                    pid = str(meta.get("from", addr[0])).lower()
                    sname = str(meta.get("name", pid))
                    jpg = data[nl + 1 :]
                else:
                    pid = addr[0]
                    sname = addr[0]
                    jpg = data
                if jpg:
                    with self.video_lock:
                        self.latest_video_frames[pid] = (sname, jpg)
            except socket.timeout:
                continue
            except Exception:
                pass

    def _tcp_server(self):
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("", MSG_PORT))
        srv.listen(16)

        while not self.closing:
            try:
                conn, addr = srv.accept()
                with conn:
                    raw_len = recv_exact(conn, 4)
                    if not raw_len:
                        continue
                    h_len = struct.unpack("!I", raw_len)[0]
                    if h_len <= 0 or h_len > 65536:
                        continue
                    h_raw = recv_exact(conn, h_len)
                    if not h_raw:
                        continue

                    header = json.loads(h_raw.decode("utf-8", errors="replace"))
                    sender_id = str(header.get("from", "unknown")).lower()
                    sender_name = str(header.get("from_name", sender_id)).strip() or sender_id
                    targets = [t.strip().lower() for t in header.get("to", []) if t.strip()]
                    kind = header.get("type", "text")

                    with self.peers_lock:
                        if sender_id in self.peers:
                            ip, port, _seen, _old = self.peers[sender_id]
                            self.peers[sender_id] = (ip, port, time.time(), sender_name)

                    if not ({"*", "all"} & set(targets) or self.my_id in targets):
                        continue

                    who = self.peer_label(sender_id, sender_name)
                    if kind == "text":
                        text = str(header.get("text", "")).strip()
                        if text:
                            self.add_entry(f"[Msg from {who} ({addr[0]})] {text}")
                    elif kind == "bye":
                        bye_text = str(header.get("text", "Bye")).strip() or "Bye"
                        with self.peers_lock:
                            self.peers.pop(sender_id, None)
                        self._remove_call_participant(sender_id)
                        self.add_entry(f"[{who} ({addr[0]})]: {bye_text}")
                    elif kind == "call_invite":
                        self.add_entry(f"[Call] Incoming call from {who} ({addr[0]})")
                        if self.is_phone:
                            ring_phone(who)
                        self._add_call_participant(sender_id, addr[0])
                        self.start_audio_session()
                    elif kind == "call_end":
                        self._remove_call_participant(sender_id)
                        self.add_entry(f"[Call] {who} ({addr[0]}) left/ended the call.")
                    elif kind in ("voice", "file"):
                        size = int(header.get("size", 0))
                        fname = os.path.basename(str(header.get("filename", "attachment.bin")))
                        body = recv_exact(conn, size) if size > 0 else b""
                        if body is None:
                            continue
                        save_path = os.path.join(INBOX_DIR, f"{int(time.time())}_{sender_id}_{fname}")
                        with open(save_path, "wb") as f:
                            f.write(body)
                        tag = "Voice MP3" if kind == "voice" else "File"
                        self.add_entry(f"[{tag} from {who} ({addr[0]})] {fname} -> {save_path}")
                        if kind == "voice":
                            open_path(save_path)
            except Exception:
                pass

    # --- CLI Loop ---
    def run_cli(self):
        id_in = input(f"Your ID [{self.my_id}]: ").strip().lower().replace(" ", "_")
        if id_in:
            self.my_id = id_in
        name_in = input(f"Display Name [{self.my_display_name}]: ").strip()
        if name_in:
            self.my_display_name = name_in
        elif id_in:
            self.my_display_name = self.my_id

        self.start_threads()
        self._send_beacon_once()

        device_kind = "PHONE (ring enabled)" if self.is_phone else "DESKTOP/LAPTOP"
        print(f"\nReady as '{self.my_display_name}' ({self.my_id}) on {device_kind}.")
        print("Commands:")
        print("  <msg> or @target <msg>       -> send message (target = id, #group, id1,id2, or all)")
        print("  /to <target>                 -> switch default target (e.g. /to #trio)")
        print("  /search                      -> search peers with '...' animation")
        print("  /peers                       -> list peers & groups")
        print("  /nick <id> <nickname>        -> set local nickname for peer")
        print("  /group <name> <id1,id2,...>  -> create/update a group")
        print("  /file <path>                 -> send file to current target")
        print("  /voice [sec]                 -> record mic & send .mp3 to current target")
        print("  /call [#group|id1,id2|id]    -> start 1-on-1 or group voice/video call (opens GUI)")
        print("  /hangup                      -> leave/end active call")
        print("  /save [file] / del <#|last>  -> save log or delete specific log line")
        print("  exit                         -> send 'Bye' and quit\n")

        while not self.closing:
            try:
                raw = input(f"[{self.my_id} -> {self.current_target}]> ").strip()
            except (EOFError, KeyboardInterrupt):
                self.exit_with_bye()
                break

            if not raw:
                continue

            low = raw.lower()
            if low in ("exit", "/exit"):
                self.exit_with_bye()
                break
            if low == "/search":
                self.search_peers_animated()
                continue
            if low == "/peers":
                self.print_peers_and_groups()
                continue
            if low.startswith("/to "):
                tgt = raw[4:].strip().lower()
                if tgt:
                    self.current_target = tgt
                    print(f"Default target -> '{self.current_target}'")
                continue
            if low.startswith("/nick "):
                parts = raw[6:].strip().split(" ", 1)
                if len(parts) == 2 and parts[0].strip():
                    pid = parts[0].strip().lower()
                    nick = parts[1].strip()
                    self.nicknames[pid] = nick
                    save_json_dict(NICKNAMES_FILE, self.nicknames)
                    print(f"Nickname for '{pid}' -> '{nick}'")
                else:
                    print("Usage: /nick <peer_id> <nickname>")
                continue
            if low.startswith("/group "):
                parts = raw[7:].strip().split(" ", 1)
                if len(parts) == 2 and parts[0].strip():
                    gname = parts[0].strip().lower().lstrip("#").replace(" ", "_")
                    members = [m.strip().lower() for m in parts[1].split(",") if m.strip()]
                    if members:
                        self.groups[gname] = members
                        save_json_dict(GROUPS_FILE, self.groups)
                        print(f"Group '#{gname}' -> {', '.join(members)}")
                else:
                    print("Usage: /group <name> <id1,id2,...>")
                continue
            if low == "/call" or low.startswith("/call "):
                arg = raw[5:].strip().lower() or None
                self.start_call(arg)
                continue
            if low == "/hangup":
                self.hangup_call(notify_peer=True)
                continue
            if low == "/save" or low.startswith("/save "):
                fname = raw[5:].strip().strip('"').strip("'")
                self.save_entries_to_file(fname or None)
                continue
            if low == "clear":
                self.clear_entries()
                continue
            if low.startswith("del "):
                arg = raw[4:].strip().lower()
                with self.entries_lock:
                    count = len(self.entries)
                if arg == "last":
                    if count:
                        removed = self.delete_entry_at(count)
                        print(f"Deleted last entry: {removed}")
                    else:
                        print("No entries to delete.")
                elif arg.isdigit():
                    removed = self.delete_entry_at(int(arg))
                    if removed is not None:
                        print(f"Deleted #{arg}: {removed}")
                    else:
                        print(f"Entry #{arg} does not exist.")
                else:
                    print("Usage: del <number> or del last")
                continue

            explicit_target = None
            body = raw
            if raw.startswith("@") and " " in raw[1:].strip():
                at_parts = raw[1:].strip().split(" ", 1)
                explicit_target = at_parts[0].strip().lower()
                body = at_parts[1].strip()

            if body.lower() == "/voice" or body.lower().startswith("/voice "):
                sec_str = body[6:].strip()
                dur = float(sec_str) if sec_str else None
                self.record_and_send_voice(duration=dur, explicit_target=explicit_target)
            elif body.lower().startswith("/file "):
                self.send_file_path(body[6:], explicit_target=explicit_target)
            elif body:
                self._deliver({"type": "text", "text": body}, b"", explicit_target_str=explicit_target)


def main():
    suite = P2PCliSuite()
    suite.run_cli()


if __name__ == "__main__":
    main()