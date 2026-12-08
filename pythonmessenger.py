import base64
import json
import os
import platform
import shutil
import socket
import struct
import sys
import threading
import time

DEFAULT_RELAY_PORT = 50555
MAX_FILE_BYTES = 16 * 1024 * 1024  # 16 MB safety cap per transfer

BASE_DIR = os.getcwd()
INBOX_DIR = os.path.join(BASE_DIR, "p2p_inbox")
AUTO_LOG_FILE = os.path.join(BASE_DIR, "p2p_session_log.txt")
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
HAS_FFMPEG = shutil.which("ffmpeg") is not None


def normalize_username(raw_name):
    cleaned = "".join(ch if (ch.isalnum() or ch in ("_", "-")) else "_" for ch in raw_name.strip().lower())
    return cleaned.strip("_-")


def safe_filename(raw_name):
    base = os.path.basename(raw_name.strip())
    cleaned = "".join(ch if (ch.isalnum() or ch in ("_", "-", ".")) else "_" for ch in base)
    cleaned = cleaned.strip(".")
    return cleaned or f"transfer_{int(time.time())}.bin"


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


def recv_exact(conn, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = conn.recv(n - len(buf))
        if not chunk:
            return None
        buf.extend(chunk)
    return bytes(buf)


def send_packet(conn, payload_dict, lock=None):
    raw = json.dumps(payload_dict, ensure_ascii=False).encode("utf-8")
    frame = struct.pack("!I", len(raw)) + raw
    if lock:
        with lock:
            conn.sendall(frame)
    else:
        conn.sendall(frame)


def recv_packet(conn):
    raw_len = recv_exact(conn, 4)
    if not raw_len:
        return None
    length = struct.unpack("!I", raw_len)[0]
    if length <= 0 or length > (MAX_FILE_BYTES * 2 + 65536):
        return None
    raw_body = recv_exact(conn, length)
    if not raw_body:
        return None
    try:
        data = json.loads(raw_body.decode("utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def clear_screen():
    try:
        if os.name == "nt":
            os.system("cls")
        else:
            sys.stdout.write("\033[2J\033[H")
            sys.stdout.flush()
    except Exception:
        pass


def read_key():
    if os.name == "nt":
        import msvcrt

        ch = msvcrt.getwch()
        if ch in ("\x00", "\xe0"):
            arrow = msvcrt.getwch()
            if arrow == "H":
                return "UP"
            if arrow == "P":
                return "DOWN"
            return "OTHER"
        if ch == "\r":
            return "ENTER"
        if ch == "\x03":
            raise KeyboardInterrupt
        return ch

    import termios
    import tty

    fd = sys.stdin.fileno()
    old_settings = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        ch = sys.stdin.read(1)
        if ch == "\x03":
            raise KeyboardInterrupt
        if ch in ("\r", "\n"):
            return "ENTER"
        if ch == "\x1b":
            seq = sys.stdin.read(2)
            if seq in ("[A", "OA"):
                return "UP"
            if seq in ("[B", "OB"):
                return "DOWN"
            return "OTHER"
        return ch
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)


def arrow_menu(title, options, subtitle="", footer_note=""):
    if not options:
        return None
    idx = 0
    while True:
        clear_screen()
        print(f"=== {title} ===")
        if subtitle:
            print(subtitle)
        if footer_note:
            print(footer_note)
        print("Use ↑ / ↓ (or w / s) and Enter to select:\n")
        for i, label in enumerate(options):
            pointer = "▶ " if i == idx else "  "
            print(f"{pointer}{i + 1}. {label}")
        print()

        try:
            key = read_key()
        except (EOFError, KeyboardInterrupt):
            return None

        if key == "UP" or key.lower() == "w":
            idx = (idx - 1) % len(options)
        elif key == "DOWN" or key.lower() == "s":
            idx = (idx + 1) % len(options)
        elif key == "ENTER":
            return idx
        elif key.isdigit():
            num = int(key) - 1
            if 0 <= num < len(options):
                return num


def run_relay_server(port=DEFAULT_RELAY_PORT):
    """Lightweight TCP internet relay forwarding chat, call signals, and files by @username."""
    clients = {}  # username -> (conn, write_lock, display_name)
    clients_lock = threading.Lock()

    def handle_client(conn, addr):
        user = None
        wlock = threading.Lock()
        try:
            hello = recv_packet(conn)
            if not hello or hello.get("type") != "register":
                return
            user = normalize_username(str(hello.get("username", "")))
            dname = str(hello.get("display_name", user)).strip() or user
            if not user:
                return

            with clients_lock:
                clients[user] = (conn, wlock, dname)
                online_list = [
                    {"username": u, "display_name": info[2]}
                    for u, info in clients.items()
                ]

            send_packet(conn, {"type": "welcome", "username": user, "peers": online_list}, wlock)

            while True:
                pkt = recv_packet(conn)
                if not pkt:
                    break
                ptype = pkt.get("type")
                target = normalize_username(str(pkt.get("to", "")))
                pkt["from"] = user
                pkt["from_display_name"] = dname

                if ptype in ("chat", "call_signal", "file") and target:
                    with clients_lock:
                        dest = clients.get(target)
                    if dest:
                        try:
                            send_packet(dest[0], pkt, dest[1])
                        except OSError:
                            pass
                    else:
                        try:
                            send_packet(
                                conn,
                                {"type": "status", "text": f"@{target} is currently offline on relay."},
                                wlock,
                            )
                        except OSError:
                            pass
        except Exception:
            pass
        finally:
            if user:
                with clients_lock:
                    cur = clients.get(user)
                    if cur and cur[0] is conn:
                        del clients[user]
            try:
                conn.close()
            except OSError:
                pass

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("0.0.0.0", port))
    srv.listen(64)
    print(f"[Relay Server] Listening on 0.0.0.0:{port} for internet peers...")
    try:
        while True:
            conn, addr = srv.accept()
            threading.Thread(target=handle_client, args=(conn, addr), daemon=True).start()
    except KeyboardInterrupt:
        print("\n[Relay Server] Stopped.")
    finally:
        try:
            srv.close()
        except OSError:
            pass


class InternetMessengerApp:
    def __init__(self):
        os.makedirs(INBOX_DIR, exist_ok=True)
        if not os.path.exists(GROUPS_FILE):
            save_json_dict(GROUPS_FILE, {})

        state = load_json_dict(STATE_FILE)
        self.username = normalize_username(str(state.get("username", "")))
        self.display_name = str(state.get("display_name", "")).strip()
        self.relay_url = str(state.get("relay_endpoint", "")).strip()  # "host:port"
        self.is_phone = is_phone_device()

        # peer_id -> {"display_name": str, "address": str, "via": "relay" | "direct"}
        self.peers = {}
        saved_peers = state.get("peers", {})
        if isinstance(saved_peers, dict):
            for pid, info in saved_peers.items():
                npid = normalize_username(str(pid))
                if npid and isinstance(info, dict):
                    self.peers[npid] = {
                        "display_name": str(info.get("display_name", npid)).strip() or npid,
                        "address": str(info.get("address", "")).strip(),
                        "via": str(info.get("via", "relay")).strip() or "relay",
                    }

        self.groups = {
            normalize_username(str(g)): [normalize_username(str(m)) for m in members if normalize_username(str(m))]
            for g, members in load_json_dict(GROUPS_FILE).items()
            if isinstance(members, list) and normalize_username(str(g))
        }
        if not self.groups and isinstance(state.get("groups"), dict):
            for g, members in state["groups"].items():
                ng = normalize_username(str(g))
                if ng and isinstance(members, list):
                    self.groups[ng] = [normalize_username(str(m)) for m in members if normalize_username(str(m))]

        self.entries = [str(x) for x in state.get("entries", [])] if isinstance(state.get("entries"), list) else []
        self.entries_lock = threading.Lock()
        self.relay_conn = None
        self.relay_write_lock = threading.Lock()
        self.relay_connected = False
        self.closing = False
        self.in_call = False
        self.call_info = ""

    def ensure_profile(self):
        if not self.username:
            clear_screen()
            print("=== First-Time Setup ===")
            while not self.username:
                try:
                    raw_user = input("Enter your username (letters, numbers, _, -): ").strip()
                except (EOFError, KeyboardInterrupt):
                    raw_user = "user"
                norm = normalize_username(raw_user)
                if norm:
                    self.username = norm
                else:
                    print("Please enter a valid username with at least one letter or number.")

            try:
                raw_disp = input(f"Enter your display name [{self.username}]: ").strip()
            except (EOFError, KeyboardInterrupt):
                raw_disp = ""
            self.display_name = raw_disp or self.username
            self.log_event(f"Profile created: {self.display_name} (@{self.username})")
            self.save_state()
        elif not self.display_name:
            self.display_name = self.username
            self.save_state()

    def peer_label(self, pid):
        npid = normalize_username(pid)
        if npid == self.username:
            return f"{self.display_name or npid} (@{npid})"
        info = self.peers.get(npid, {})
        dname = info.get("display_name") or npid
        via = info.get("via", "relay")
        addr = info.get("address", "")
        loc = f" · {via}:{addr}" if addr else f" · {via}"
        if dname.lower() != npid:
            return f"{dname} (@{npid}){loc}"
        return f"@{npid}{loc}"

    def _write_log_file(self):
        with self.entries_lock:
            lines = list(self.entries)
        try:
            with open(AUTO_LOG_FILE, "w", encoding="utf-8") as f:
                f.write(f"User: {self.display_name} (@{self.username}) | {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
                for line in lines:
                    f.write(f"{line}\n")
        except OSError:
            pass

    def log_event(self, text):
        stamped = f"[{time.strftime('%H:%M:%S')}] {text}"
        with self.entries_lock:
            self.entries.append(stamped)
            self.entries = self.entries[-300:]
        self._write_log_file()

    def save_state(self):
        save_json_dict(GROUPS_FILE, self.groups)
        save_json_dict(
            STATE_FILE,
            {
                "username": self.username,
                "display_name": self.display_name,
                "relay_endpoint": self.relay_url,
                "peers": self.peers,
                "groups": self.groups,
                "entries": self.entries,
                "updated_at": int(time.time()),
            },
        )

    def _parse_host_port(self, raw_addr, default_port=DEFAULT_RELAY_PORT):
        s = raw_addr.strip()
        if not s:
            return None
        if ":" in s:
            host, p_str = s.rsplit(":", 1)
            try:
                return host.strip(), int(p_str.strip())
            except ValueError:
                return host.strip(), default_port
        return s, default_port

    def _save_incoming_file(self, sender, sender_disp, filename, b64_data, room="direct"):
        if not b64_data:
            return
        try:
            raw_bytes = base64.b64decode(b64_data.encode("ascii"), validate=True)
        except Exception:
            self.log_event(f"[File Error] Invalid file payload from @{sender}")
            return

        if len(raw_bytes) > MAX_FILE_BYTES:
            self.log_event(f"[File Error] File from @{sender} exceeded size limit.")
            return

        fname = safe_filename(filename)
        out_path = os.path.join(INBOX_DIR, fname)
        if os.path.exists(out_path):
            stem, ext = os.path.splitext(fname)
            fname = f"{stem}_{int(time.time())}{ext}"
            out_path = os.path.join(INBOX_DIR, fname)

        try:
            with open(out_path, "wb") as f:
                f.write(raw_bytes)
            room_tag = f"[#{room[6:]}] " if room.startswith("group:") else ""
            self.log_event(
                f"{room_tag}[File received] {sender_disp} (@{sender}) -> {fname} ({len(raw_bytes)} bytes) in {INBOX_DIR}"
            )
            self.save_state()
        except OSError as e:
            self.log_event(f"[File Save Error] {fname}: {e}")

    def connect_relay(self, endpoint_str=None):
        target_ep = (endpoint_str if endpoint_str is not None else self.relay_url).strip()
        parsed = self._parse_host_port(target_ep, DEFAULT_RELAY_PORT)
        if not parsed:
            return False, "No relay host:port configured."

        host, port = parsed
        try:
            conn = socket.create_connection((host, port), timeout=5.0)
            send_packet(
                conn,
                {
                    "type": "register",
                    "username": self.username,
                    "display_name": self.display_name or self.username,
                },
                self.relay_write_lock,
            )
            welcome = recv_packet(conn)
            if not welcome or welcome.get("type") != "welcome":
                conn.close()
                return False, "Relay rejected registration."

            self.relay_url = f"{host}:{port}"
            self.relay_conn = conn
            self.relay_connected = True

            for p in welcome.get("peers", []):
                if isinstance(p, dict):
                    u = normalize_username(str(p.get("username", "")))
                    dn = str(p.get("display_name", u)).strip() or u
                    if u and u != self.username:
                        existing = self.peers.get(u, {})
                        self.peers[u] = {
                            "display_name": dn,
                            "address": existing.get("address", self.relay_url),
                            "via": "relay",
                        }

            self.save_state()
            threading.Thread(target=self._relay_reader_loop, args=(conn,), daemon=True).start()
            self.log_event(f"Connected to internet relay {self.relay_url}")
            return True, f"Connected to {self.relay_url}"
        except Exception as e:
            self.relay_connected = False
            return False, f"Relay connection failed: {e}"

    def _relay_reader_loop(self, conn):
        while not self.closing:
            pkt = recv_packet(conn)
            if not pkt:
                break
            ptype = pkt.get("type")
            sender = normalize_username(str(pkt.get("from", "unknown"))) or "unknown"
            sender_disp = str(pkt.get("from_display_name", sender)).strip() or sender

            if sender != self.username:
                existing = self.peers.get(sender, {})
                self.peers[sender] = {
                    "display_name": sender_disp,
                    "address": existing.get("address", self.relay_url),
                    "via": "relay",
                }

            if ptype == "chat":
                text = str(pkt.get("text", ""))
                room = str(pkt.get("room", "direct"))
                if room.startswith("group:"):
                    gname = room[6:]
                    self.log_event(f"[#{gname}] {sender_disp} (@{sender}): {text}")
                else:
                    self.log_event(f"@{sender} ({sender_disp}): {text}")
            elif ptype == "file":
                self._save_incoming_file(
                    sender=sender,
                    sender_disp=sender_disp,
                    filename=str(pkt.get("filename", "file.bin")),
                    b64_data=str(pkt.get("data_b64", "")),
                    room=str(pkt.get("room", "direct")),
                )
            elif ptype == "call_signal":
                action = str(pkt.get("action", "ring"))
                mode = str(pkt.get("mode", "voice"))
                room = str(pkt.get("room", "direct"))
                self.log_event(f"[Call {action} · {mode}] {sender_disp} (@{sender}) in {room}")
            elif ptype == "status":
                self.log_event(f"[Relay] {pkt.get('text', '')}")

        self.relay_connected = False
        try:
            conn.close()
        except OSError:
            pass

    def _send_direct_packet(self, address, pkt):
        parsed = self._parse_host_port(address, DEFAULT_RELAY_PORT)
        if not parsed:
            return False, "Missing direct host:port."
        host, port = parsed
        try:
            with socket.create_connection((host, port), timeout=10.0) as s:
                send_packet(s, pkt)
            return True, "Sent direct"
        except Exception as e:
            return False, f"Direct send error ({host}:{port}): {e}"

    def _dispatch_packet_to_peer(self, npid, pkt):
        info = self.peers.get(npid, {})
        via = info.get("via", "relay")
        addr = info.get("address", "")
        pkt["to"] = npid
        pkt["from"] = self.username
        pkt["from_display_name"] = self.display_name or self.username

        if via == "direct" and addr:
            return self._send_direct_packet(addr, pkt)

        if self.relay_connected and self.relay_conn:
            try:
                send_packet(self.relay_conn, pkt, self.relay_write_lock)
                return True, "Sent via relay"
            except Exception as e:
                self.relay_connected = False
                return False, f"Relay send error: {e}"

        return False, f"Not connected to relay and no direct address for @{npid}"

    def send_message_to_peer(self, pid, text, room="direct"):
        npid = normalize_username(pid)
        ok, msg = self._dispatch_packet_to_peer(
            npid,
            {"type": "chat", "room": room, "text": text},
        )
        if ok:
            if room == "direct":
                self.log_event(f"You -> @{npid}: {text}")
            return True
        self.log_event(f"[Send failed -> @{npid}] {msg}")
        return False

    def send_group_message(self, gname, text):
        ng = normalize_username(gname)
        members = self.groups.get(ng, [])
        any_ok = False
        for m in members:
            if m != self.username:
                if self.send_message_to_peer(m, text, room=f"group:{ng}"):
                    any_ok = True
        if any_ok or self.relay_connected:
            self.log_event(f"You -> #{ng}: {text}")

    def send_file_to_peer(self, pid, file_path, room="direct"):
        npid = normalize_username(pid)
        clean_path = os.path.abspath(os.path.expanduser(file_path.strip().strip('"').strip("'")))
        if not os.path.isfile(clean_path):
            self.log_event(f"[File Error] File not found: {clean_path}")
            return False

        size = os.path.getsize(clean_path)
        if size > MAX_FILE_BYTES:
            self.log_event(f"[File Error] '{os.path.basename(clean_path)}' exceeds {MAX_FILE_BYTES // (1024 * 1024)} MB limit.")
            return False

        try:
            with open(clean_path, "rb") as f:
                b64_data = base64.b64encode(f.read()).decode("ascii")
        except OSError as e:
            self.log_event(f"[File Read Error] {e}")
            return False

        fname = safe_filename(clean_path)
        ok, msg = self._dispatch_packet_to_peer(
            npid,
            {"type": "file", "room": room, "filename": fname, "data_b64": b64_data},
        )
        if ok:
            if room == "direct":
                self.log_event(f"You -> @{npid} [File sent]: {fname} ({size} bytes)")
            return True
        self.log_event(f"[File send failed -> @{npid}] {msg}")
        return False

    def send_group_file(self, gname, file_path):
        ng = normalize_username(gname)
        clean_path = os.path.abspath(os.path.expanduser(file_path.strip().strip('"').strip("'")))
        if not os.path.isfile(clean_path):
            self.log_event(f"[File Error] File not found: {clean_path}")
            return
        fname = safe_filename(clean_path)
        size = os.path.getsize(clean_path)
        members = self.groups.get(ng, [])
        sent_count = 0
        for m in members:
            if m != self.username:
                if self.send_file_to_peer(m, clean_path, room=f"group:{ng}"):
                    sent_count += 1
        self.log_event(f"You -> #{ng} [Group file]: {fname} ({size} bytes, delivered to {sent_count} peer(s))")

    def send_call_signal(self, target_ids, mode, action, room="direct"):
        for tid in target_ids:
            nt = normalize_username(tid)
            if not nt or nt == self.username:
                continue
            self._dispatch_packet_to_peer(
                nt,
                {"type": "call_signal", "mode": mode, "action": action, "room": room},
            )

    def configure_internet_menu(self):
        while True:
            status = f"Connected ({self.relay_url})" if self.relay_connected else f"Disconnected ({self.relay_url or 'none'})"
            choice = arrow_menu(
                "Internet Connection Settings",
                [
                    "Set & Connect Relay Server (host:port)",
                    "Reconnect Saved Relay",
                    "Back",
                ],
                subtitle=f"Relay status: {status}",
                footer_note="Tip: Run with `--relay-server 50555` on a reachable host/tunnel so internet peers can connect.",
            )
            if choice is None or choice == 2:
                return
            if choice == 0:
                clear_screen()
                print("=== Set Internet Relay ===")
                try:
                    ep = input(f"Relay host:port [{self.relay_url or f'127.0.0.1:{DEFAULT_RELAY_PORT}'}]: ").strip()
                except (EOFError, KeyboardInterrupt):
                    continue
                if ep:
                    ok, msg = self.connect_relay(ep)
                    print(msg)
                    time.sleep(1.1)
            elif choice == 1:
                ok, msg = self.connect_relay()
                clear_screen()
                print(msg)
                time.sleep(1.0)

    def add_peer_menu(self):
        clear_screen()
        print("=== Add Peer (Internet Relay or Direct Host:Port) ===")
        try:
            raw_id = input("Peer username: ").strip()
            raw_disp = input("Peer display name (optional): ").strip()
            raw_via = input("Route ('relay' or 'direct') [relay]: ").strip().lower()
            raw_addr = ""
            if raw_via == "direct":
                raw_addr = input("Direct host:port (e.g. 203.0.113.10:50555): ").strip()
        except (EOFError, KeyboardInterrupt):
            return

        pid = normalize_username(raw_id)
        if not pid or pid == self.username:
            print("Invalid or self username.")
            time.sleep(1)
            return

        via = "direct" if raw_via == "direct" else "relay"
        self.peers[pid] = {
            "display_name": raw_disp or pid,
            "address": raw_addr,
            "via": via,
        }
        self.log_event(f"Added peer {self.peer_label(pid)}")
        self.save_state()
        print("Saved peer.")
        time.sleep(0.8)

    def create_group_menu(self):
        clear_screen()
        print("=== Create Group ===")
        try:
            raw_group = input("Group name: ").strip()
            raw_members = input("Member usernames (space or comma separated): ").strip()
        except (EOFError, KeyboardInterrupt):
            return

        gname = normalize_username(raw_group)
        if not gname:
            print("Invalid group name.")
            time.sleep(1)
            return

        members = []
        for tok in raw_members.replace(",", " ").split():
            nt = normalize_username(tok)
            if nt and nt not in members:
                members.append(nt)
        if self.username and self.username not in members:
            members.insert(0, self.username)

        if len(members) < 2:
            print("Add at least one other member.")
            time.sleep(1)
            return

        for m in members:
            if m != self.username and m not in self.peers:
                self.peers[m] = {"display_name": m, "address": self.relay_url, "via": "relay"}

        self.groups[gname] = members
        self.log_event(f"Created group #{gname} ({', '.join(members)})")
        self.save_state()
        print(f"Created group #{gname}.")
        time.sleep(0.8)

    def set_display_name_menu(self):
        clear_screen()
        print("=== Set Display Name ===")
        print(f"Username: @{self.username} | Current: {self.display_name}\n")
        try:
            new_disp = input("New display name: ").strip()
        except (EOFError, KeyboardInterrupt):
            return
        if new_disp:
            self.display_name = new_disp
            if self.relay_connected and self.relay_conn:
                try:
                    send_packet(
                        self.relay_conn,
                        {"type": "register", "username": self.username, "display_name": self.display_name},
                        self.relay_write_lock,
                    )
                except Exception:
                    pass
            self.log_event(f"Display name updated to '{self.display_name}'")
            self.save_state()
            print("Saved!")
            time.sleep(0.8)

    def search_menu(self):
        while True:
            clear_screen()
            print("=== Search Peers & Groups ===")
            try:
                q = input("Filter (or press Enter for all): ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                return

            matches = []
            for pid in sorted(self.peers):
                lbl = self.peer_label(pid)
                if not q or q in pid or q in lbl.lower():
                    matches.append(("peer", pid, f"Peer: {lbl}"))
            for gname in sorted(self.groups):
                m_str = ", ".join(self.peer_label(m) for m in self.groups[gname])
                if not q or q in gname or q in m_str.lower():
                    matches.append(("group", gname, f"Group #{gname} ({m_str})"))

            if not matches:
                print("\nNo matches found.")
                input("Press Enter to continue...")
                return

            opts = [m[2] for m in matches] + ["Search Again", "Back"]
            choice = arrow_menu("Search Results", opts)
            if choice is None or choice == len(opts) - 1:
                return
            if choice == len(opts) - 2:
                continue
            kind, key, _ = matches[choice]
            if kind == "peer":
                self.peer_room(key)
            else:
                self.group_room(key)

    def run_call_session(self, targets, label, mode, room_tag):
        self.in_call = True
        self.call_info = f"{mode.upper()} CALL · {label}"
        self.log_event(f"Started {self.call_info}")
        self.send_call_signal(targets, mode, "start", room=room_tag)

        while self.in_call:
            idx = arrow_menu(
                f"{mode.title()} Call Active",
                ["Send Ping / Keepalive", "Hang Up"],
                subtitle=f"Room: {label}",
            )
            if idx is None or idx == 1:
                self.send_call_signal(targets, mode, "hangup", room=room_tag)
                self.in_call = False
                self.log_event(f"Ended {self.call_info}")
                self.call_info = ""
                self.save_state()
            elif idx == 0:
                self.send_call_signal(targets, mode, "ping", room=room_tag)
                clear_screen()
                print(f"Sent {mode} call signal to: {', '.join(targets)}")
                time.sleep(0.7)

    def send_text_prompt(self, title, on_send):
        clear_screen()
        print(f"=== {title} ===")
        try:
            text = input("Message: ").strip()
        except (EOFError, KeyboardInterrupt):
            return
        if text:
            on_send(text)
            self.save_state()

    def send_file_prompt(self, title, on_send_file):
        clear_screen()
        print(f"=== Send File ({title}) ===")
        print(f"Inbox folder for received files: {INBOX_DIR}\n")
        try:
            fpath = input("Path to file: ").strip()
        except (EOFError, KeyboardInterrupt):
            return
        if fpath:
            on_send_file(fpath)
            self.save_state()
            print("Transfer processed. Check Status & Log for details.")
            time.sleep(0.9)

    def recent_lines(self, needle):
        with self.entries_lock:
            return [x for x in self.entries if needle in x][-4:]

    def peer_room(self, pid):
        npid = normalize_username(pid)
        if not npid or npid == self.username:
            return
        if npid not in self.peers:
            self.peers[npid] = {"display_name": npid, "address": self.relay_url, "via": "relay"}
            self.save_state()

        while True:
            rec = self.recent_lines(f"@{npid}")
            sub = self.peer_label(npid)
            if rec:
                sub += "\nRecent:\n  " + "\n  ".join(rec)

            choice = arrow_menu(
                f"Peer Room: {self.peer_label(npid)}",
                ["Text", "Send File", "Call", "Video Call", "Back"],
                subtitle=sub,
            )
            if choice is None or choice == 4:
                return
            if choice == 0:
                self.send_text_prompt(self.peer_label(npid), lambda t: self.send_message_to_peer(npid, t, "direct"))
            elif choice == 1:
                self.send_file_prompt(self.peer_label(npid), lambda fp: self.send_file_to_peer(npid, fp, "direct"))
            elif choice == 2:
                self.run_call_session([npid], self.peer_label(npid), "voice", f"dm:{npid}")
            elif choice == 3:
                self.run_call_session([npid], self.peer_label(npid), "video", f"dm:{npid}")

    def group_room(self, gname):
        ng = normalize_username(gname)
        members = self.groups.get(ng, [])
        if not members:
            return

        while True:
            rec = self.recent_lines(f"#{ng}")
            m_disp = ", ".join(self.peer_label(m) for m in members)
            sub = f"Members: {m_disp}"
            if rec:
                sub += "\nRecent:\n  " + "\n  ".join(rec)

            choice = arrow_menu(
                f"Group Room: #{ng}",
                ["Group Text", "Send Group File", "Group Call", "Group Video Call", "Back"],
                subtitle=sub,
            )
            if choice is None or choice == 4:
                return
            if choice == 0:
                self.send_text_prompt(f"Group #{ng}", lambda t: self.send_group_message(ng, t))
            elif choice == 1:
                self.send_file_prompt(f"Group #{ng}", lambda fp: self.send_group_file(ng, fp))
            elif choice == 2:
                self.run_call_session(members, f"Group #{ng}", "voice", f"group:{ng}")
            elif choice == 3:
                self.run_call_session(members, f"Group #{ng}", "video", f"group:{ng}")

    def pick_peer_menu(self):
        if not self.peers:
            c = arrow_menu("Peers", ["Add Peer", "Back"], subtitle="No peers saved yet.")
            if c == 0:
                self.add_peer_menu()
            return
        pids = sorted(self.peers)
        opts = [self.peer_label(p) for p in pids] + ["+ Add Peer", "Back"]
        c = arrow_menu("Select a Peer", opts)
        if c is None or c == len(opts) - 1:
            return
        if c == len(opts) - 2:
            self.add_peer_menu()
            return
        self.peer_room(pids[c])

    def pick_group_menu(self):
        if not self.groups:
            c = arrow_menu("Groups", ["Create Group", "Back"], subtitle="No groups created yet.")
            if c == 0:
                self.create_group_menu()
            return
        gnames = sorted(self.groups)
        opts = [f"#{g} ({len(self.groups[g])} members)" for g in gnames] + ["+ Create Group", "Back"]
        c = arrow_menu("Select a Group", opts)
        if c is None or c == len(opts) - 1:
            return
        if c == len(opts) - 2:
            self.create_group_menu()
            return
        self.group_room(gnames[c])

    def show_log_and_status(self):
        clear_screen()
        print("=== Status & Activity Log ===")
        relay_state = f"Connected ({self.relay_url})" if self.relay_connected else "Offline / Direct-only"
        print(f"User: {self.display_name} (@{self.username}) | Relay: {relay_state} | Inbox: {INBOX_DIR}\n")
        with self.entries_lock:
            recent = self.entries[-12:]
        for line in recent:
            print(" ", line)
        input("\nPress Enter to go back...")

    def run(self):
        self.ensure_profile()
        if self.relay_url:
            self.connect_relay(self.relay_url)

        while not self.closing:
            relay_tag = (
                f"Relay: {self.relay_url} ({'ON' if self.relay_connected else 'OFF'})"
                if self.relay_url
                else "Relay: Not set"
            )
            subtitle = f"{self.display_name} (@{self.username}) · {relay_tag}"
            options = [
                "Search Peers & Groups",
                "Select a Peer (Text / File / Call / Video Call)",
                "Create Group",
                "Select a Group (Text / File / Call / Video Call)",
                "Add Peer",
                "Set Display Name",
                "Internet Relay Settings",
                "Status & Log",
                "Quit",
            ]
            choice = arrow_menu("PythonMessenger", options, subtitle=subtitle)
            if choice is None or choice == len(options) - 1:
                self.closing = True
                self.save_state()
                try:
                    if self.relay_conn:
                        self.relay_conn.close()
                except OSError:
                    pass
                clear_screen()
                print("Saved state. Goodbye!")
                break

            if choice == 0:
                self.search_menu()
            elif choice == 1:
                self.pick_peer_menu()
            elif choice == 2:
                self.create_group_menu()
            elif choice == 3:
                self.pick_group_menu()
            elif choice == 4:
                self.add_peer_menu()
            elif choice == 5:
                self.set_display_name_menu()
            elif choice == 6:
                self.configure_internet_menu()
            elif choice == 7:
                self.show_log_and_status()


def parse_args(argv):
    relay_server_port = None
    relay_client_ep = None
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--relay-server":
            relay_server_port = int(argv[i + 1]) if i + 1 < len(argv) else DEFAULT_RELAY_PORT
            i += 2
        elif arg == "--relay":
            if i + 1 < len(argv):
                relay_client_ep = argv[i + 1]
            i += 2
        else:
            i += 1
    return relay_server_port, relay_client_ep


if __name__ == "__main__":
    srv_port, client_ep = parse_args(sys.argv[1:])
    if srv_port is not None:
        run_relay_server(srv_port)
    else:
        app = InternetMessengerApp()
        if client_ep:
            app.relay_url = client_ep.strip()
        app.run()
