import base64
import curses
import json
import os
import platform
import secrets
import shutil
import sys
import threading
import time
import uuid

try:
    import paho.mqtt.client as mqtt
except ImportError as exc:
    raise SystemExit("Missing dependency: install with `pip install paho-mqtt`") from exc

DEFAULT_BROKERS = [
    ("broker.emqx.io", 1883),
    ("broker.hivemq.com", 1883),
]
TOPIC_PREFIX = "pysnek/v1"
CODE_MAX_LEN = 20
MAX_FILE_BYTES = 8 * 1024 * 1024  # 8 MB safety cap over public MQTT

BASE_DIR = os.getcwd()
INBOX_DIR = os.path.join(BASE_DIR, "pysnek_inbox")
AUTO_LOG_FILE = os.path.join(BASE_DIR, "pysnek_session_log.txt")
GROUPS_FILE = os.path.join(BASE_DIR, "pysnek_groups.json")
STATE_FILE = os.path.join(BASE_DIR, "pysnek_state.json")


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


def generate_20char_code():
    """Generate an exact 20-character code: 'pys-' (4) + 16 hex chars (16) = 20 chars."""
    return f"pys-{secrets.token_hex(8)}"[:CODE_MAX_LEN]


def normalize_code(raw_code):
    cleaned = "".join(ch for ch in raw_code.strip().lower() if ch.isalnum() or ch in ("-", "_"))
    return cleaned[:CODE_MAX_LEN]


def normalize_username(raw_name):
    cleaned = "".join(ch if (ch.isalnum() or ch in ("_", "-")) else "_" for ch in raw_name.strip().lower())
    return cleaned.strip("_-")[:20]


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


class CursesTUI:
    """Full-screen colorful curses UI with arrow keys, mouse/tap, keypad, and Back/Exit controls."""

    CP_HEADER = 1
    CP_SELECTED = 2
    CP_ACCENT = 3
    CP_SUCCESS = 4
    CP_WARN = 5
    CP_DIM = 6
    CP_BTN_BACK = 7
    CP_BTN_EXIT = 8

    def __init__(self, stdscr):
        self.stdscr = stdscr
        self.has_colors = curses.has_colors()
        if self.has_colors:
            curses.start_color()
            try:
                curses.use_default_colors()
            except Exception:
                pass
            curses.init_pair(self.CP_HEADER, curses.COLOR_BLACK, curses.COLOR_CYAN)
            curses.init_pair(self.CP_SELECTED, curses.COLOR_BLACK, curses.COLOR_GREEN)
            curses.init_pair(self.CP_ACCENT, curses.COLOR_MAGENTA, -1)
            curses.init_pair(self.CP_SUCCESS, curses.COLOR_GREEN, -1)
            curses.init_pair(self.CP_WARN, curses.COLOR_YELLOW, -1)
            curses.init_pair(self.CP_DIM, curses.COLOR_CYAN, -1)
            curses.init_pair(self.CP_BTN_BACK, curses.COLOR_BLACK, curses.COLOR_YELLOW)
            curses.init_pair(self.CP_BTN_EXIT, curses.COLOR_WHITE, curses.COLOR_RED)

        try:
            curses.curs_set(0)
        except Exception:
            pass
        self.stdscr.keypad(True)
        try:
            curses.mousemask(curses.ALL_MOUSE_EVENTS | curses.REPORT_MOUSE_POSITION)
        except Exception:
            pass

    def attr(self, pair_id, extra=0):
        if not self.has_colors:
            return extra
        return curses.color_pair(pair_id) | extra

    def _safe_addstr(self, y, x, text, attr=0):
        h, w = self.stdscr.getmaxyx()
        if y < 0 or y >= h or x >= w:
            return
        if x < 0:
            text = text[-x:]
            x = 0
        if not text:
            return
        avail = w - x - 1
        if avail <= 0:
            return
        try:
            self.stdscr.addstr(y, x, text[:avail], attr)
        except curses.error:
            pass

    def _draw_chrome(self, title, subtitle="", status_text=""):
        h, w = self.stdscr.getmaxyx()
        self.stdscr.erase()
        self._safe_addstr(0, 0, " " * max(0, w - 1), self.attr(self.CP_HEADER, curses.A_BOLD))
        self._safe_addstr(0, 2, f"✦ {title}", self.attr(self.CP_HEADER, curses.A_BOLD))
        if subtitle and w > 30:
            sub_clipped = subtitle[: max(0, w - len(title) - 8)]
            self._safe_addstr(0, max(len(title) + 5, w - len(sub_clipped) - 2), sub_clipped, self.attr(self.CP_HEADER))

        footer_y = h - 1
        if footer_y > 0:
            self._safe_addstr(footer_y, 0, " " * max(0, w - 1), self.attr(self.CP_HEADER))
            hint = status_text or "↑/↓ Move · Enter Select · Click/Tap · [Back] · [Exit]"
            self._safe_addstr(footer_y, 1, hint, self.attr(self.CP_HEADER))

    def prompt_text(self, title, label, initial="", subtitle="", max_len=120):
        curses.echo()
        try:
            curses.curs_set(1)
        except Exception:
            pass
        try:
            while True:
                h, w = self.stdscr.getmaxyx()
                self._draw_chrome(title, subtitle=subtitle, status_text="Type + Enter · Click [Back] or Esc")
                self._safe_addstr(3, 3, label, self.attr(self.CP_ACCENT, curses.A_BOLD))
                box_y = 5
                box_w = min(max(24, min(max_len + 4, w - 8)), 72)
                self._safe_addstr(box_y, 3, "[" + (" " * (box_w - 2)) + "]", self.attr(self.CP_DIM))
                self._safe_addstr(box_y, 4, initial[: box_w - 3], self.attr(self.CP_SUCCESS))

                back_x = 3
                back_y = box_y + 3
                self._safe_addstr(back_y, back_x, " [ ◀ Back ] ", self.attr(self.CP_BTN_BACK, curses.A_BOLD))
                self.stdscr.move(box_y, 4 + min(len(initial), box_w - 4))
                self.stdscr.refresh()

                ch = self.stdscr.getch()
                if ch == 27:
                    return None
                if ch == curses.KEY_MOUSE:
                    try:
                        _, mx, my, _, bstate = curses.getmouse()
                        if my == back_y and back_x <= mx <= back_x + 12 and (
                            bstate
                            & (
                                curses.BUTTON1_CLICKED
                                | curses.BUTTON1_PRESSED
                                | curses.BUTTON1_DOUBLE_CLICKED
                            )
                        ):
                            return None
                    except Exception:
                        pass
                    continue

                curses.ungetch(ch)
                raw = self.stdscr.getstr(box_y, 4, max(1, min(max_len, box_w - 3)))
                return raw.decode("utf-8", errors="ignore").strip()[:max_len]
        finally:
            curses.noecho()
            try:
                curses.curs_set(0)
            except Exception:
                pass

    def prompt_keypad_code(self, title, label="Type 20-char friend code:", max_len=CODE_MAX_LEN, initial="", subtitle=""):
        """Interactive keypad for entering a code up to 20 characters."""
        code = list(initial[:max_len])
        keys = [
            ["1", "2", "3", "4", "5", "6", "7", "8", "9", "0"],
            ["A", "B", "C", "D", "E", "F", "G", "H", "I", "J"],
            ["K", "L", "M", "N", "O", "P", "Q", "R", "S", "T"],
            ["U", "V", "W", "X", "Y", "Z", "-", "_", "⌫", "CLR"],
        ]
        action_btns = ["Done", "◀ Back"]
        cur_row = 0
        cur_col = 0
        focus_actions = False
        action_idx = 0

        try:
            curses.curs_set(0)
        except Exception:
            pass

        while True:
            h, w = self.stdscr.getmaxyx()
            self._draw_chrome(
                title,
                subtitle=subtitle,
                status_text=f"Keypad / Type · Max {max_len} chars · Click/Enter Done or Back",
            )

            self._safe_addstr(2, 3, label, self.attr(self.CP_ACCENT, curses.A_BOLD))
            code_str = "".join(code)
            box_w = min(max(26, max_len + 6), max(26, w - 6))
            box_y = 4
            self._safe_addstr(box_y, 3, "[" + (" " * (box_w - 2)) + "]", self.attr(self.CP_DIM))
            self._safe_addstr(box_y, 4, code_str, self.attr(self.CP_SUCCESS, curses.A_BOLD))
            self._safe_addstr(
                box_y,
                min(w - 14, 4 + box_w),
                f"{len(code_str)}/{max_len}",
                self.attr(self.CP_WARN if len(code_str) >= max_len else self.CP_DIM),
            )

            key_hitboxes = []
            start_y = 6
            for r_i, row_keys in enumerate(keys):
                y = start_y + r_i * 2
                if y >= h - 4:
                    break
                x = 3
                for c_i, tok in enumerate(row_keys):
                    cell = f"[{tok}]"
                    is_sel = (not focus_actions) and (r_i == cur_row) and (c_i == cur_col)
                    attr = (
                        self.attr(self.CP_SELECTED, curses.A_BOLD)
                        if is_sel
                        else self.attr(self.CP_BTN_BACK if tok in ("⌫", "CLR") else self.CP_DIM, curses.A_BOLD)
                    )
                    self._safe_addstr(y, x, cell, attr)
                    key_hitboxes.append((x, x + len(cell) - 1, y, tok))
                    x += len(cell) + 1

            act_y = min(h - 2, start_y + len(keys) * 2 + 1)
            act_x = 3
            act_hitboxes = []
            for a_i, alabel in enumerate(action_btns):
                btxt = f"[ {alabel} ]"
                is_sel = focus_actions and (a_i == action_idx)
                cp = self.CP_BTN_EXIT if "Back" in alabel else self.CP_SUCCESS
                attr = self.attr(self.CP_SELECTED, curses.A_BOLD) if is_sel else self.attr(cp, curses.A_BOLD)
                self._safe_addstr(act_y, act_x, btxt, attr)
                act_hitboxes.append((act_x, act_x + len(btxt) - 1, act_y, alabel))
                act_x += len(btxt) + 3

            def _apply_token(tok):
                if tok == "⌫":
                    if code:
                        code.pop()
                elif tok == "CLR":
                    code.clear()
                elif len(code) < max_len:
                    code.append(tok.lower() if tok.isalpha() else tok)

            self.stdscr.refresh()
            ch = self.stdscr.getch()

            if ch == curses.KEY_RESIZE:
                continue
            if ch == 27:
                return None
            if ch == curses.KEY_UP:
                if focus_actions:
                    focus_actions = False
                    cur_row = len(keys) - 1
                else:
                    cur_row = (cur_row - 1) % len(keys)
            elif ch == curses.KEY_DOWN:
                if not focus_actions:
                    if cur_row < len(keys) - 1:
                        cur_row += 1
                    else:
                        focus_actions = True
                        action_idx = 0
                else:
                    focus_actions = False
                    cur_row = 0
            elif ch == curses.KEY_LEFT:
                if focus_actions:
                    action_idx = (action_idx - 1) % len(action_btns)
                else:
                    cur_col = (cur_col - 1) % len(keys[cur_row])
            elif ch == curses.KEY_RIGHT:
                if focus_actions:
                    action_idx = (action_idx + 1) % len(action_btns)
                else:
                    cur_col = (cur_col + 1) % len(keys[cur_row])
            elif ch in (10, 13, curses.KEY_ENTER):
                if focus_actions:
                    if action_idx == 0:
                        return "".join(code).strip()[:max_len]
                    return None
                _apply_token(keys[cur_row][cur_col])
            elif ch in (curses.KEY_BACKSPACE, 127, 8):
                if code:
                    code.pop()
            elif ch == curses.KEY_MOUSE:
                try:
                    _, mx, my, _, bstate = curses.getmouse()
                    clicked = bool(
                        bstate
                        & (
                            curses.BUTTON1_CLICKED
                            | curses.BUTTON1_PRESSED
                            | curses.BUTTON1_RELEASED
                            | curses.BUTTON1_DOUBLE_CLICKED
                        )
                    )
                    if clicked:
                        for x1, x2, ky, tok in key_hitboxes:
                            if my == ky and x1 <= mx <= x2:
                                _apply_token(tok)
                                break
                        for x1, x2, ay, aname in act_hitboxes:
                            if my == ay and x1 <= mx <= x2:
                                if aname == "Done":
                                    return "".join(code).strip()[:max_len]
                                return None
                except Exception:
                    pass
            elif 32 <= ch <= 126:
                typed = chr(ch)
                if (typed.isalnum() or typed in ("-", "_", "@", ".")) and len(code) < max_len:
                    code.append(typed)

    def notice(self, title, lines, subtitle=""):
        if isinstance(lines, str):
            lines = [lines]
        self.menu(
            title=title,
            options=["OK"],
            subtitle=subtitle,
            info_lines=lines,
            allow_back=True,
            allow_exit=False,
        )

    def menu(
        self,
        title,
        options,
        subtitle="",
        info_lines=None,
        allow_back=True,
        allow_exit=True,
        back_label="◀ Back",
        exit_label="✕ Exit",
    ):
        info_lines = info_lines or []
        nav_items = []
        if allow_back:
            nav_items.append(("BACK", back_label, self.CP_BTN_BACK))
        if allow_exit:
            nav_items.append(("EXIT", exit_label, self.CP_BTN_EXIT))

        total_items = len(options) + len(nav_items)
        if total_items == 0:
            return ("BACK", None)

        idx = 0
        while True:
            h, w = self.stdscr.getmaxyx()
            self._draw_chrome(title, subtitle=subtitle)

            row = 2
            for line in info_lines:
                if row < h - 4:
                    self._safe_addstr(row, 3, line, self.attr(self.CP_DIM))
                    row += 1
            if info_lines and row < h - 4:
                row += 1

            option_coords = {}
            list_start_y = row
            max_opt_rows = max(1, h - list_start_y - 4)

            scroll_offset = 0
            if idx < len(options) and idx >= max_opt_rows:
                scroll_offset = idx - max_opt_rows + 1

            visible_opts = options[scroll_offset : scroll_offset + max_opt_rows]
            for offset_i, opt_text in enumerate(visible_opts):
                opt_i = scroll_offset + offset_i
                y = list_start_y + offset_i
                option_coords[y] = opt_i
                is_sel = idx == opt_i
                prefix = "▶ " if is_sel else "  "
                line_str = f"{prefix}{opt_i + 1}. {opt_text}"
                if is_sel:
                    self._safe_addstr(y, 2, " " * max(1, w - 4), self.attr(self.CP_SELECTED, curses.A_BOLD))
                    self._safe_addstr(y, 2, line_str, self.attr(self.CP_SELECTED, curses.A_BOLD))
                else:
                    self._safe_addstr(y, 2, line_str, self.attr(self.CP_ACCENT if opt_i == 0 else 0))

            btn_y = min(h - 2, list_start_y + len(visible_opts) + 1)
            btn_x = 3
            nav_hitboxes = []
            for nav_offset, (kind, label, cp) in enumerate(nav_items):
                nav_idx = len(options) + nav_offset
                is_sel = idx == nav_idx
                btn_str = f"[ {label} ]"
                btn_attr = self.attr(self.CP_SELECTED, curses.A_BOLD) if is_sel else self.attr(cp, curses.A_BOLD)
                self._safe_addstr(btn_y, btn_x, btn_str, btn_attr)
                nav_hitboxes.append((btn_x, btn_x + len(btn_str) - 1, btn_y, kind))
                btn_x += len(btn_str) + 3

            self.stdscr.refresh()
            ch = self.stdscr.getch()

            if ch == curses.KEY_RESIZE:
                continue
            if ch == curses.KEY_UP or ch in (ord("w"), ord("W")):
                idx = (idx - 1) % total_items
            elif ch == curses.KEY_DOWN or ch in (ord("s"), ord("S")):
                idx = (idx + 1) % total_items
            elif ch in (10, 13, curses.KEY_ENTER):
                if idx < len(options):
                    return idx
                nav_kind = nav_items[idx - len(options)][0]
                return (nav_kind, None)
            elif ch == 27 and allow_back:
                return ("BACK", None)
            elif ord("1") <= ch <= ord("9"):
                num = ch - ord("1")
                if 0 <= num < len(options):
                    return num
            elif ch == curses.KEY_MOUSE:
                try:
                    _, mx, my, _, bstate = curses.getmouse()
                    clicked = bool(
                        bstate
                        & (
                            curses.BUTTON1_CLICKED
                            | curses.BUTTON1_PRESSED
                            | curses.BUTTON1_RELEASED
                            | curses.BUTTON1_DOUBLE_CLICKED
                        )
                    )
                    if my in option_coords:
                        opt_i = option_coords[my]
                        idx = opt_i
                        if clicked:
                            return opt_i
                    for x1, x2, by, kind in nav_hitboxes:
                        if my == by and x1 <= mx <= x2:
                            idx = len(options) + [k for k, _, _ in nav_items].index(kind)
                            if clicked:
                                return (kind, None)
                except Exception:
                    pass


class OpenSourcePysnekApp:
    """Pysnek messenger using open-source public MQTT brokers, 20-char codes, keypad, and friend requests."""

    def __init__(self, broker_host=None, broker_port=None):
        os.makedirs(INBOX_DIR, exist_ok=True)
        if not os.path.exists(GROUPS_FILE):
            save_json_dict(GROUPS_FILE, {})

        state = load_json_dict(STATE_FILE)
        self.username = normalize_username(str(state.get("username", "")))
        self.display_name = str(state.get("display_name", "")).strip()
        saved_code = normalize_code(str(state.get("friend_code", "")))
        self.friend_code = saved_code if len(saved_code) == CODE_MAX_LEN else generate_20char_code()

        self.broker_host = (broker_host or str(state.get("broker_host", "")).strip() or DEFAULT_BROKERS[0][0])
        self.broker_port = int(broker_port or state.get("broker_port", DEFAULT_BROKERS[0][1]) or 1883)
        self.is_phone = is_phone_device()

        self.peers_lock = threading.Lock()
        self.peers = {}  # username -> {"display_name": str, "code": str, "friend": bool}
        saved_peers = state.get("peers", {})
        if isinstance(saved_peers, dict):
            for pid, info in saved_peers.items():
                npid = normalize_username(str(pid))
                if npid and isinstance(info, dict):
                    self.peers[npid] = {
                        "display_name": str(info.get("display_name", npid)).strip() or npid,
                        "code": normalize_code(str(info.get("code", ""))),
                        "friend": bool(info.get("friend", True)),
                    }

        self.incoming_requests = {}  # req_id -> dict
        saved_reqs = state.get("incoming_requests", {})
        if isinstance(saved_reqs, dict):
            for rk, rinfo in saved_reqs.items():
                if isinstance(rinfo, dict):
                    self.incoming_requests[str(rk)] = {
                        "req_id": str(rk),
                        "username": normalize_username(str(rinfo.get("username", ""))) or "peer",
                        "display_name": str(rinfo.get("display_name", "peer")).strip() or "peer",
                        "code": normalize_code(str(rinfo.get("code", ""))),
                        "note": str(rinfo.get("note", "")).strip(),
                        "ts": int(rinfo.get("ts", time.time())),
                    }

        self.groups = {
            normalize_username(str(g)): [normalize_username(str(m)) for m in members if normalize_username(str(m))]
            for g, members in load_json_dict(GROUPS_FILE).items()
            if isinstance(members, list) and normalize_username(str(g))
        }

        self.entries = [str(x) for x in state.get("entries", [])] if isinstance(state.get("entries"), list) else []
        self.entries_lock = threading.Lock()
        self.seen_msg_ids = set()
        self.seen_lock = threading.Lock()

        self.mqtt_client = None
        self.mqtt_connected = False
        self.closing = False
        self.tui = None

    def _is_duplicate(self, msg_id):
        if not msg_id:
            return False
        with self.seen_lock:
            if msg_id in self.seen_msg_ids:
                return True
            self.seen_msg_ids.add(msg_id)
            if len(self.seen_msg_ids) > 1000:
                self.seen_msg_ids = set(list(self.seen_msg_ids)[-500:])
            return False

    def _write_log_file(self):
        with self.entries_lock:
            lines = list(self.entries)
        try:
            with open(AUTO_LOG_FILE, "w", encoding="utf-8") as f:
                f.write(
                    f"User: {self.display_name} (@{self.username}) | Code: {self.friend_code} | "
                    f"{time.strftime('%Y-%m-%d %H:%M:%S')}\n"
                )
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
        with self.peers_lock:
            peers_copy = {k: dict(v) for k, v in self.peers.items()}
        save_json_dict(
            STATE_FILE,
            {
                "username": self.username,
                "display_name": self.display_name,
                "friend_code": self.friend_code,
                "broker_host": self.broker_host,
                "broker_port": self.broker_port,
                "peers": peers_copy,
                "incoming_requests": self.incoming_requests,
                "groups": self.groups,
                "entries": self.entries,
                "updated_at": int(time.time()),
            },
        )

    def peer_label(self, pid):
        npid = normalize_username(pid)
        if npid == self.username:
            return f"{self.display_name or npid} (@{npid})"
        with self.peers_lock:
            info = dict(self.peers.get(npid, {}))
        dname = info.get("display_name") or npid
        code = info.get("code", "")
        code_tag = f" [{code}]" if code else ""
        if dname.lower() != npid:
            return f"{dname} (@{npid}){code_tag}"
        return f"@{npid}{code_tag}"

    def _on_mqtt_connect(self, client, userdata, flags, reason_code, properties=None):
        err_val = getattr(reason_code, "value", reason_code)
        if err_val == 0:
            self.mqtt_connected = True
            if self.username:
                client.subscribe(f"{TOPIC_PREFIX}/user/{self.username}", qos=1)
            if self.friend_code:
                client.subscribe(f"{TOPIC_PREFIX}/code/{self.friend_code}", qos=1)
            self.log_event(f"Connected to public MQTT broker {self.broker_host}:{self.broker_port}")
        else:
            self.mqtt_connected = False
            self.log_event(f"[MQTT] Connect status {reason_code}")

    def _on_mqtt_disconnect(self, client, userdata, disconnect_flags=None, reason_code=None, properties=None):
        self.mqtt_connected = False

    def _save_incoming_file(self, sender, sender_disp, filename, b64_data, room="direct"):
        if not b64_data:
            return
        try:
            raw_bytes = base64.b64decode(b64_data.encode("ascii"), validate=True)
        except Exception:
            self.log_event(f"[File Error] Bad file payload from @{sender}")
            return
        if len(raw_bytes) > MAX_FILE_BYTES:
            self.log_event(f"[File Error] File from @{sender} exceeds {MAX_FILE_BYTES // (1024 * 1024)} MB.")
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
            self.log_event(f"{room_tag}[File received] {sender_disp} (@{sender}) -> {fname} ({len(raw_bytes)} bytes)")
            self.save_state()
        except OSError as e:
            self.log_event(f"[File Save Error] {fname}: {e}")

    def _on_mqtt_message(self, client, userdata, msg):
        try:
            pkt = json.loads(msg.payload.decode("utf-8"))
        except Exception:
            return
        if not isinstance(pkt, dict):
            return
        if self._is_duplicate(str(pkt.get("msg_id", ""))):
            return

        ptype = pkt.get("type")
        sender = normalize_username(str(pkt.get("from", ""))) or "peer"
        sdisp = str(pkt.get("from_display_name", sender)).strip() or sender
        scode = normalize_code(str(pkt.get("from_code", "")))
        if sender == self.username and pkt.get("origin_client") == self.client_id:
            return

        if sender and sender != self.username:
            with self.peers_lock:
                existing = self.peers.get(sender, {})
                self.peers[sender] = {
                    "display_name": sdisp or existing.get("display_name", sender),
                    "code": scode or existing.get("code", ""),
                    "friend": existing.get("friend", True),
                }

        if ptype == "friend_request":
            req_id = str(pkt.get("req_id") or uuid.uuid4().hex[:8])
            self.incoming_requests[req_id] = {
                "req_id": req_id,
                "username": sender,
                "display_name": sdisp,
                "code": scode,
                "note": str(pkt.get("note", "")).strip(),
                "ts": int(pkt.get("ts", time.time())),
            }
            self.save_state()
            self.log_event(f"[Friend Request] {sdisp} (@{sender}) sent a request.")
        elif ptype == "friend_response":
            accepted = bool(pkt.get("accepted"))
            if accepted:
                with self.peers_lock:
                    existing = self.peers.get(sender, {})
                    self.peers[sender] = {
                        "display_name": sdisp,
                        "code": scode or existing.get("code", ""),
                        "friend": True,
                    }
                self.save_state()
                self.log_event(f"[Friend Accepted] {sdisp} (@{sender}) accepted your request.")
            else:
                self.log_event(f"[Friend Declined] {sdisp} (@{sender}) declined your request.")
        elif ptype == "chat":
            text = str(pkt.get("text", ""))
            room = str(pkt.get("room", "direct"))
            if room.startswith("group:"):
                self.log_event(f"[#{room[6:]}] {sdisp} (@{sender}): {text}")
            else:
                self.log_event(f"@{sender} ({sdisp}): {text}")
        elif ptype == "file":
            self._save_incoming_file(
                sender=sender,
                sender_disp=sdisp,
                filename=str(pkt.get("filename", "file.bin")),
                b64_data=str(pkt.get("data_b64", "")),
                room=str(pkt.get("room", "direct")),
            )

    def connect_broker(self, host=None, port=None):
        target_host = (host or self.broker_host).strip()
        target_port = int(port or self.broker_port or 1883)
        self.client_id = f"pysnek-{self.username or 'anon'}-{uuid.uuid4().hex[:8]}"

        if self.mqtt_client is not None:
            try:
                self.mqtt_client.loop_stop()
                self.mqtt_client.disconnect()
            except Exception:
                pass

        client = mqtt.Client(
            callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
            client_id=self.client_id,
        )
        client.on_connect = self._on_mqtt_connect
        client.on_disconnect = self._on_mqtt_disconnect
        client.on_message = self._on_mqtt_message
        client.reconnect_delay_set(min_delay=1, max_delay=15)

        try:
            client.connect(target_host, target_port, keepalive=60)
            client.loop_start()
            self.broker_host = target_host
            self.broker_port = target_port
            self.mqtt_client = client
            self.save_state()
            return True, f"Connecting to {target_host}:{target_port}"
        except Exception as e:
            self.mqtt_connected = False
            return False, f"Broker error: {e}"

    def _publish_packet(self, topic, pkt):
        if not self.mqtt_client:
            return False, "MQTT client not initialized."
        payload = {
            **pkt,
            "msg_id": pkt.get("msg_id") or uuid.uuid4().hex,
            "from": self.username,
            "from_display_name": self.display_name or self.username,
            "from_code": self.friend_code,
            "origin_client": getattr(self, "client_id", ""),
        }
        try:
            info = self.mqtt_client.publish(topic, json.dumps(payload, ensure_ascii=False), qos=1)
            if info.rc != mqtt.MQTT_ERR_SUCCESS:
                return False, f"Publish failed (rc={info.rc})"
            return True, "Sent"
        except Exception as e:
            return False, f"Publish error: {e}"

    def send_friend_by_20char_code(self, target_code, note=""):
        """Send a friend request to a 20-character code topic and save it locally."""
        clean_code = normalize_code(target_code)
        if not clean_code:
            return False, "Enter a valid code."
        if clean_code == self.friend_code:
            return False, "That is your own code."

        req_id = uuid.uuid4().hex[:8]
        pkt = {
            "type": "friend_request",
            "req_id": req_id,
            "target_code": clean_code,
            "note": note.strip(),
            "ts": int(time.time()),
        }
        ok, msg = self._publish_packet(f"{TOPIC_PREFIX}/code/{clean_code}", pkt)

        placeholder_user = f"code_{clean_code[:10]}"
        with self.peers_lock:
            existing = self.peers.get(placeholder_user, {})
            self.peers[placeholder_user] = {
                "display_name": existing.get("display_name", placeholder_user),
                "code": clean_code,
                "friend": True,
            }
        self.log_event(f"Sent friend request to code [{clean_code}] ({msg})")
        self.save_state()
        return True, f"Request sent to [{clean_code}] via {self.broker_host}."

    def send_message_to_peer(self, pid, text, room="direct"):
        npid = normalize_username(pid)
        with self.peers_lock:
            info = dict(self.peers.get(npid, {}))
        peer_code = normalize_code(info.get("code", ""))
        topic = f"{TOPIC_PREFIX}/code/{peer_code}" if peer_code else f"{TOPIC_PREFIX}/user/{npid}"
        ok, msg = self._publish_packet(topic, {"type": "chat", "room": room, "to": npid, "text": text})
        if ok:
            if room == "direct":
                self.log_event(f"You -> @{npid}: {text}")
            return True
        self.log_event(f"[Send failed -> @{npid}] {msg}")
        return False

    def send_group_message(self, gname, text):
        ng = normalize_username(gname)
        members = self.groups.get(ng, [])
        for m in members:
            if m != self.username:
                self.send_message_to_peer(m, text, room=f"group:{ng}")
        self.log_event(f"You -> #{ng}: {text}")

    def send_file_to_peer(self, pid, file_path, room="direct"):
        npid = normalize_username(pid)
        clean_path = os.path.abspath(os.path.expanduser(file_path.strip().strip('"').strip("'")))
        if not os.path.isfile(clean_path):
            self.log_event(f"[File Error] File not found: {clean_path}")
            return False
        size = os.path.getsize(clean_path)
        if size > MAX_FILE_BYTES:
            self.log_event(f"[File Error] Exceeds {MAX_FILE_BYTES // (1024 * 1024)} MB limit.")
            return False
        try:
            with open(clean_path, "rb") as f:
                b64_data = base64.b64encode(f.read()).decode("ascii")
        except OSError as e:
            self.log_event(f"[File Read Error] {e}")
            return False

        with self.peers_lock:
            peer_code = normalize_code(self.peers.get(npid, {}).get("code", ""))
        topic = f"{TOPIC_PREFIX}/code/{peer_code}" if peer_code else f"{TOPIC_PREFIX}/user/{npid}"
        fname = safe_filename(clean_path)
        ok, msg = self._publish_packet(
            topic,
            {"type": "file", "room": room, "to": npid, "filename": fname, "data_b64": b64_data},
        )
        if ok:
            if room == "direct":
                self.log_event(f"You -> @{npid} [File sent]: {fname} ({size} bytes)")
            return True
        self.log_event(f"[File send failed -> @{npid}] {msg}")
        return False

    def ensure_profile_tui(self):
        if not self.username:
            while not self.username:
                raw_user = self.tui.prompt_text(
                    "First-Time Setup",
                    "Choose your @username:",
                    subtitle=f"Code: {self.friend_code}",
                    max_len=20,
                )
                if raw_user is None:
                    self.username = "pysnek_user"
                    break
                norm = normalize_username(raw_user)
                if norm:
                    self.username = norm
                else:
                    self.tui.notice("Invalid Username", "Use at least one letter or number.")

            raw_disp = self.tui.prompt_text(
                "First-Time Setup",
                f"Display name [{self.username}]:",
                initial=self.username,
                max_len=30,
            )
            self.display_name = (raw_disp or self.username).strip()
            self.log_event(f"Profile created: {self.display_name} (@{self.username}) | Code: {self.friend_code}")
            self.save_state()
        elif not self.display_name:
            self.display_name = self.username
            self.save_state()

    def add_friends_menu(self):
        """Keypad screen for entering a friend's 20-character code."""
        code_entered = self.tui.prompt_keypad_code(
            "Add Friends (20-Char Code)",
            label=f"Type friend code (up to {CODE_MAX_LEN} chars):",
            max_len=CODE_MAX_LEN,
            subtitle=f"Your code: {self.friend_code}",
        )
        if not code_entered:
            return
        note = self.tui.prompt_text("Add Friends", "Optional note:", initial="", max_len=60) or ""
        _, msg = self.send_friend_by_20char_code(code_entered, note=note)
        self.tui.notice("Add Friends", msg)

    def friend_requests_menu(self):
        while True:
            req_ids = sorted(self.incoming_requests.keys())
            info = [
                f"Your 20-Char Code: {self.friend_code}",
                f"Pending Requests: {len(req_ids)}",
            ]
            if not req_ids:
                res = self.tui.menu(
                    "Friend Requests",
                    ["Add Friends via Keypad (20-Char Code)", "Generate New 20-Char Code"],
                    subtitle=f"@{self.username}",
                    info_lines=info + ["No incoming friend requests."],
                )
                if res in (("BACK", None), ("EXIT", None)):
                    return res
                if res == 0:
                    self.add_friends_menu()
                elif res == 1:
                    self.friend_code = generate_20char_code()
                    self.save_state()
                    self.connect_broker()
                    self.log_event(f"Generated new 20-char code: {self.friend_code}")
                continue

            opts = []
            for rk in req_ids:
                r = self.incoming_requests[rk]
                note_part = f" — \"{r['note']}\"" if r.get("note") else ""
                opts.append(f"{r['display_name']} (@{r['username']}) [{r.get('code', '')}]{note_part}")
            opts.append("Add Friends via Keypad (20-Char Code)")

            pick = self.tui.menu(
                f"Friend Requests ({len(req_ids)})",
                opts,
                subtitle=f"Code: {self.friend_code}",
                info_lines=info,
            )
            if pick in (("BACK", None), ("EXIT", None)):
                return pick
            if pick == len(req_ids):
                self.add_friends_menu()
                continue

            req_item = self.incoming_requests[req_ids[pick]]
            action = self.tui.menu(
                f"Request from {req_item['display_name']} (@{req_item['username']})",
                ["Accept", "Deny"],
                info_lines=[
                    f"Username: @{req_item['username']}",
                    f"Code: {req_item.get('code') or '(none)'}",
                    f"Note: {req_item.get('note') or '(none)'}",
                ],
            )
            if action == 0:
                u = req_item["username"]
                with self.peers_lock:
                    self.peers[u] = {
                        "display_name": req_item["display_name"],
                        "code": req_item.get("code", ""),
                        "friend": True,
                    }
                del self.incoming_requests[req_item["req_id"]]
                if req_item.get("code"):
                    self._publish_packet(
                        f"{TOPIC_PREFIX}/code/{req_item['code']}",
                        {"type": "friend_response", "accepted": True},
                    )
                self.log_event(f"Accepted friend request from @{u}")
                self.save_state()
            elif action == 1:
                u = req_item["username"]
                del self.incoming_requests[req_item["req_id"]]
                if req_item.get("code"):
                    self._publish_packet(
                        f"{TOPIC_PREFIX}/code/{req_item['code']}",
                        {"type": "friend_response", "accepted": False},
                    )
                self.log_event(f"Denied friend request from @{u}")
                self.save_state()
            elif action == ("EXIT", None):
                return ("EXIT", None)

    def broker_settings_menu(self):
        while True:
            state_str = "Connected" if self.mqtt_connected else "Connecting / Offline"
            opts = [f"Use {h}:{p}" for h, p in DEFAULT_BROKERS] + ["Custom Broker Host:Port"]
            choice = self.tui.menu(
                "Open-Source MQTT Broker",
                opts,
                info_lines=[
                    f"Current: {self.broker_host}:{self.broker_port} ({state_str})",
                    f"Your 20-Char Code: {self.friend_code}",
                ],
            )
            if choice in (("BACK", None), ("EXIT", None)):
                return choice
            if choice < len(DEFAULT_BROKERS):
                h, p = DEFAULT_BROKERS[choice]
                _, msg = self.connect_broker(h, p)
                self.tui.notice("Broker", msg)
            else:
                raw = self.tui.prompt_text(
                    "Custom Broker",
                    "Enter host:port (e.g. broker.emqx.io:1883):",
                    initial=f"{self.broker_host}:{self.broker_port}",
                )
                if raw:
                    if ":" in raw:
                        h, p_s = raw.rsplit(":", 1)
                        try:
                            p = int(p_s.strip())
                        except ValueError:
                            p = 1883
                    else:
                        h, p = raw.strip(), 1883
                    _, msg = self.connect_broker(h.strip(), p)
                    self.tui.notice("Broker", msg)

    def peer_room(self, pid):
        npid = normalize_username(pid)
        if not npid or npid == self.username:
            return
        while True:
            with self.entries_lock:
                rec = [x for x in self.entries if f"@{npid}" in x][-5:]
            choice = self.tui.menu(
                f"Chat: @{npid}",
                ["Send Text", "Send File"],
                subtitle=self.peer_label(npid),
                info_lines=rec or ["No recent messages."],
            )
            if choice in (("BACK", None), ("EXIT", None)):
                return choice
            if choice == 0:
                txt = self.tui.prompt_text(f"Message @{npid}", "Message:")
                if txt:
                    self.send_message_to_peer(npid, txt, "direct")
                    self.save_state()
            elif choice == 1:
                fp = self.tui.prompt_text(f"Send File to @{npid}", "File path:")
                if fp:
                    self.send_file_to_peer(npid, fp, "direct")
                    self.save_state()

    def pick_peer_menu(self):
        while True:
            with self.peers_lock:
                pids = sorted(self.peers)
            opts = [self.peer_label(p) for p in pids] + ["Add Friends (20-Char Keypad)"]
            pick = self.tui.menu("Friends & Peers", opts, info_lines=[f"Saved peers: {len(pids)}"])
            if pick in (("BACK", None), ("EXIT", None)):
                return pick
            if pick == len(pids):
                self.add_friends_menu()
            else:
                res = self.peer_room(pids[pick])
                if res == ("EXIT", None):
                    return ("EXIT", None)

    def create_group_menu(self):
        raw_group = self.tui.prompt_text("Create Group", "Group name:", max_len=20)
        if not raw_group:
            return
        gname = normalize_username(raw_group)
        if not gname:
            self.tui.notice("Create Group", "Invalid group name.")
            return
        raw_members = self.tui.prompt_text("Create Group", "Member @usernames (comma or space separated):")
        if not raw_members:
            return
        members = []
        for tok in raw_members.replace(",", " ").split():
            nt = normalize_username(tok)
            if nt and nt not in members:
                members.append(nt)
        if self.username and self.username not in members:
            members.insert(0, self.username)
        if len(members) < 2:
            self.tui.notice("Create Group", "Add at least one other member.")
            return
        self.groups[gname] = members
        self.log_event(f"Created group #{gname}")
        self.save_state()
        self.tui.notice("Create Group", f"Created group #{gname}.")

    def pick_group_menu(self):
        while True:
            gnames = sorted(self.groups)
            opts = [f"#{g} ({len(self.groups[g])} members)" for g in gnames] + ["+ Create Group"]
            pick = self.tui.menu("Groups", opts)
            if pick in (("BACK", None), ("EXIT", None)):
                return pick
            if pick == len(gnames):
                self.create_group_menu()
            else:
                gname = gnames[pick]
                txt = self.tui.prompt_text(f"Group #{gname}", "Group message:")
                if txt:
                    self.send_group_message(gname, txt)
                    self.save_state()

    def show_status_log(self):
        with self.entries_lock:
            recent = self.entries[-12:]
        lines = [
            f"User: {self.display_name} (@{self.username})",
            f"20-Char Code: {self.friend_code}",
            f"Broker: {self.broker_host}:{self.broker_port} ({'ON' if self.mqtt_connected else 'OFF'})",
            f"Inbox: {INBOX_DIR}",
            "-" * 42,
        ] + recent
        self.tui.notice("Status & Activity Log", lines)

    def _curses_main(self, stdscr):
        self.tui = CursesTUI(stdscr)
        self.ensure_profile_tui()
        self.connect_broker()

        while not self.closing:
            req_cnt = len(self.incoming_requests)
            b_tag = f"{self.broker_host}:{'ON' if self.mqtt_connected else 'OFF'}"
            options = [
                "Add Friends",
                f"Friend Requests ({req_cnt} pending)",
                "Select a Friend / Peer",
                "Groups",
                "Create Group",
                "Open-Source Broker Settings",
                "Status & Activity Log",
            ]
            choice = self.tui.menu(
                "Pysnek",
                options,
                subtitle=f"@{self.username} · {b_tag}",
                info_lines=[
                    f"Display Name: {self.display_name}",
                    f"Your 20-Char Code: {self.friend_code}",
                ],
                allow_back=False,
                allow_exit=True,
            )
            if choice == ("EXIT", None):
                self.closing = True
                break

            if choice == 0:
                self.add_friends_menu()
            elif choice == 1:
                if self.friend_requests_menu() == ("EXIT", None):
                    self.closing = True
            elif choice == 2:
                if self.pick_peer_menu() == ("EXIT", None):
                    self.closing = True
            elif choice == 3:
                if self.pick_group_menu() == ("EXIT", None):
                    self.closing = True
            elif choice == 4:
                self.create_group_menu()
            elif choice == 5:
                if self.broker_settings_menu() == ("EXIT", None):
                    self.closing = True
            elif choice == 6:
                self.show_status_log()

        self.save_state()
        if self.mqtt_client is not None:
            try:
                self.mqtt_client.loop_stop()
                self.mqtt_client.disconnect()
            except Exception:
                pass

    def run(self):
        curses.wrapper(self._curses_main)
        print("Saved state. Goodbye!")


def parse_args(argv):
    host = None
    port = None
    i = 0
    while i < len(argv):
        if argv[i] == "--broker" and i + 1 < len(argv):
            raw = argv[i + 1].strip()
            if ":" in raw:
                h, p_s = raw.rsplit(":", 1)
                host = h.strip()
                try:
                    port = int(p_s.strip())
                except ValueError:
                    port = 1883
            else:
                host = raw
            i += 2
        else:
            i += 1
    return host, port


if __name__ == "__main__":
    cli_host, cli_port = parse_args(sys.argv[1:])
    app = OpenSourcePysnekApp(broker_host=cli_host, broker_port=cli_port)
    app.run()
