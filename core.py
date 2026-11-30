#!/usr/bin/env python3
"""
Core storage, IPC, and safe process supervisor for Quick Launcher (v2.3).
Backward-compatible with existing items.tsv (3 to 9 columns).
"""
import csv
import hashlib
import json
import os
import re
import signal
import subprocess
import time
from datetime import datetime

CONFIG_DIR = os.path.expanduser("~/.config/quicklauncher")
CACHE_DIR = os.path.expanduser("~/.cache/quicklauncher")
PID_DIR = os.path.join(CACHE_DIR, "pids")
LOG_DIR = os.path.join(CACHE_DIR, "logs")
ITEMS_FILE = os.path.join(CONFIG_DIR, "items.tsv")
SETTINGS_FILE = os.path.join(CONFIG_DIR, "settings.json")
SOCK_PATH = os.path.join(CACHE_DIR, f"ql-{os.getuid()}.sock")

MAX_LOG_BYTES = 256 * 1024  # Keep logs compact (~256 KB per server)

PROTECTED_PROC_NAMES = {
    "systemd", "init", "gnome-shell", "gdm", "gdm3", "gdm-wayland-session",
    "gdm-x-session", "xorg", "xwayland", "dbus-daemon", "pipewire",
    "wireplumber", "pulseaudio", "gnome-session-binary", "launcher_gui.py",
}

DEFAULT_SETTINGS = {
    "theme": "light",
    "language": "vi",
    "single_click": False,
    "keep_alive": True,
    "auto_open_web": False,
}


def load_json(path, fallback):
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(fallback, dict) and isinstance(data, dict):
                merged = dict(fallback)
                merged.update(data)
                return merged
            return data
        except Exception:
            pass
    return dict(fallback) if isinstance(fallback, dict) else fallback


def save_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


def load_settings():
    return load_json(SETTINGS_FILE, DEFAULT_SETTINGS)


def save_settings(settings):
    save_json(SETTINGS_FILE, settings)


def ensure_items_file():
    os.makedirs(CONFIG_DIR, exist_ok=True)
    if not os.path.exists(ITEMS_FILE):
        open(ITEMS_FILE, "a", encoding="utf-8").close()


def _clean_field(val):
    return str(val or "").replace("\t", " ").replace("\n", " ").strip()


def load_items():
    """Read items.tsv via csv module while supporting legacy 3..9 column rows."""
    ensure_items_file()
    items = []
    with open(ITEMS_FILE, "r", encoding="utf-8", newline="") as f:
        reader = csv.reader(f, delimiter="\t")
        for p in reader:
            if not p or (len(p) == 1 and not p[0].strip()):
                continue
            added_at, last_used, pinned, cwd, srv_cmd = "", "", False, "", ""
            if len(p) >= 9:
                name, r_flag, kind, target, added_at, last_used, p_flag, cwd, srv_cmd = p[:9]
                pinned = p_flag == "1"
            elif len(p) == 8:
                name, r_flag, kind, target, added_at, last_used, p_flag, cwd = p
                pinned = p_flag == "1"
            elif len(p) == 7:
                name, r_flag, kind, target, added_at, last_used, p_flag = p
                pinned = p_flag == "1"
            elif len(p) == 6:
                name, r_flag, kind, target, added_at, last_used = p
            elif len(p) == 5:
                name, r_flag, kind, target, added_at = p
            elif len(p) == 4:
                name, r_flag, kind, target = p
            elif len(p) == 3:
                name, r_flag, cmd = p
                if cmd.startswith("xdg-open"):
                    kind = "web"
                    target = cmd.split("'", 1)[-1].rstrip("'")
                else:
                    kind = "app"
                    target = cmd
            else:
                continue

            if kind not in ("web", "app", "service"):
                kind = "app"
            if kind == "service" and not srv_cmd and target and not re.match(r"^https?://", target, re.I):
                srv_cmd = target
                target = ""

            items.append({
                "name": name,
                "root": r_flag == "1",
                "kind": kind,
                "target": target,
                "added_at": added_at,
                "last_used": last_used,
                "pinned": pinned,
                "cwd": cwd,
                "srv_cmd": srv_cmd,
            })
    return items


def save_items(items):
    ensure_items_file()
    with open(ITEMS_FILE, "w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f, delimiter="\t", lineterminator="\n")
        for it in items:
            writer.writerow([
                _clean_field(it.get("name")),
                "1" if it.get("root") else "0",
                _clean_field(it.get("kind") or "app"),
                _clean_field(it.get("target")),
                _clean_field(it.get("added_at")),
                _clean_field(it.get("last_used")),
                "1" if it.get("pinned") else "0",
                _clean_field(it.get("cwd")),
                _clean_field(it.get("srv_cmd")),
            ])


def norm_target(target, kind):
    t = (target or "").strip().lower()
    if kind == "web":
        t = re.sub(r"^https?://", "", t).rstrip("/")
    return t


def split_targets(target):
    return [part.strip() for part in re.split(r"[;|]", target or "") if part.strip()]


def detect_project_defaults(folder_path):
    """Inspect a project folder to suggest display name, start command, and local URL."""
    folder = os.path.abspath(os.path.expanduser(folder_path))
    name = os.path.basename(folder.rstrip(os.sep)) or "Project"
    if not os.path.isdir(folder):
        return name, "", ""

    files = set(os.listdir(folder))
    cmd = ""
    local_url = ""

    if "run.sh" in files:
        cmd = "bash run.sh"
    elif "docker-compose.yml" in files or "docker-compose.yaml" in files or "compose.yaml" in files:
        cmd = "docker compose up"
    elif "manage.py" in files:
        cmd = "python3 manage.py runserver"
        local_url = "http://127.0.0.1:8000"
    elif "package.json" in files:
        local_url = "http://localhost:3000"
        try:
            with open(os.path.join(folder, "package.json"), "r", encoding="utf-8") as f:
                pkg = json.load(f)
            scripts = pkg.get("scripts", {})
            if "dev" in scripts:
                cmd = "npm run dev"
            elif "start" in scripts:
                cmd = "npm start"
        except Exception:
            cmd = "npm run dev"
    elif "app.py" in files:
        cmd = "python3 app.py"
        local_url = "http://127.0.0.1:5000"
    elif "main.py" in files:
        cmd = "python3 main.py"
        local_url = "http://127.0.0.1:8000"

    return name, cmd, local_url


# ---------------- Safe Process Supervisor ----------------

def _slug(name):
    return hashlib.sha1(name.encode("utf-8")).hexdigest()[:12]


def pid_file_for(name):
    os.makedirs(PID_DIR, exist_ok=True)
    return os.path.join(PID_DIR, f"{_slug(name)}.pid")


def log_file_for(name):
    os.makedirs(LOG_DIR, exist_ok=True)
    return os.path.join(LOG_DIR, f"{_slug(name)}.log")


def cleanup_service_artifacts(name):
    for fn in (pid_file_for, log_file_for):
        path = fn(name)
        try:
            if os.path.exists(path):
                os.unlink(path)
        except Exception:
            pass


def get_system_boot_time():
    """Return UNIX timestamp of system boot from /proc/stat (0.0 if unavailable)."""
    try:
        with open("/proc/stat", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("btime "):
                    return float(line.split()[1])
    except Exception:
        pass
    return 0.0


def purge_stale_boot_pids():
    """Remove any .pid files created before the current machine boot."""
    if not os.path.isdir(PID_DIR):
        return
    boot_ts = get_system_boot_time()
    if boot_ts <= 0:
        return
    for fname in os.listdir(PID_DIR):
        if not fname.endswith(".pid"):
            continue
        fpath = os.path.join(PID_DIR, fname)
        try:
            if os.path.getmtime(fpath) < boot_ts:
                os.unlink(fpath)
        except Exception:
            pass


def _proc_uid(pid):
    try:
        return os.stat(f"/proc/{pid}").st_uid
    except Exception:
        return -1


def _proc_comm_and_cmdline(pid):
    comm = ""
    cmdline = ""
    try:
        with open(f"/proc/{pid}/comm", "r", encoding="utf-8", errors="replace") as f:
            comm = f.read().strip().lower()
    except Exception:
        pass
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            raw = f.read().replace(b"\x00", b" ").decode("utf-8", errors="replace").strip()
            cmdline = raw
    except Exception:
        pass
    return comm, cmdline


def _is_safe_target_pid(pid):
    """Verify PID belongs to current user and is NOT a desktop/session/GUI process."""
    if not isinstance(pid, int) or pid <= 1:
        return False
    if pid in (os.getpid(), os.getppid()):
        return False
    if _proc_uid(pid) != os.getuid():
        return False
    comm, cmdline = _proc_comm_and_cmdline(pid)
    if not comm and not cmdline:
        return False
    if comm in PROTECTED_PROC_NAMES:
        return False
    low_cmd = cmdline.lower()
    if "launcher_gui.py" in low_cmd or "gnome-shell" in low_cmd or "gnome-session" in low_cmd:
        return False
    return True


def _find_external_project_pid(item):
    """
    Detect a manually started project server by matching /proc/<pid>/cwd and cmdline.
    Returns matching PID or None.
    """
    if not isinstance(item, dict):
        return None
    cwd_raw = item.get("cwd") or ""
    srv_cmd = (item.get("srv_cmd") or "").strip()
    if not cwd_raw or not srv_cmd:
        return None

    target_cwd = os.path.realpath(os.path.expanduser(cwd_raw))
    if not os.path.isdir(target_cwd):
        return None

    # Extract meaningful command tokens (e.g. run.sh, app.py, manage.py, uvicorn, npm)
    tokens = [
        t for t in re.split(r"\s+", srv_cmd)
        if t and t not in ("bash", "sh", "zsh", "fish", "python", "python3", "nohup", "sudo", "-c", "-lc", "&")
    ]
    if not tokens:
        return None

    my_uid = os.getuid()
    my_pid = os.getpid()
    try:
        entries = os.listdir("/proc")
    except Exception:
        return None

    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid <= 1 or pid == my_pid or _proc_uid(pid) != my_uid:
            continue
        try:
            proc_cwd = os.path.realpath(os.readlink(f"/proc/{pid}/cwd"))
        except Exception:
            continue
        if proc_cwd != target_cwd:
            continue
        if not _is_safe_target_pid(pid):
            continue
        _comm, cmdline = _proc_comm_and_cmdline(pid)
        if not cmdline:
            continue
        if any(tok in cmdline for tok in tokens):
            return pid
    return None


def _port_pid(item):
    m = re.search(r":(\d{2,5})", f"{item.get('target','')} {item.get('srv_cmd','')}")
    if not m:
        return None
    hx = f"{int(m.group(1)):04X}"
    inodes = {
        p[9] for nf in ("/proc/net/tcp", "/proc/net/tcp6") if os.path.exists(nf)
        for line in open(nf).read().splitlines()[1:]
        for p in [line.split()] if len(p) >= 10 and p[3] == "0A" and p[1].endswith(":" + hx)
    }
    for pid in os.listdir("/proc"):
        if pid.isdigit() and _is_safe_target_pid(int(pid)):
            try:
                if any(f"socket:[{i}]" == os.readlink(f"/proc/{pid}/fd/{fd}")
                       for fd in os.listdir(f"/proc/{pid}/fd") for i in inodes):
                    return int(pid)
            except Exception:
                pass
    return None

def get_service_pid(name_or_item):
    """
    Resolve active PID for a service from its .pid file, or fallback to /proc scan
    if an item dict is provided.
    """
    item = name_or_item if isinstance(name_or_item, dict) else None
    name = item["name"] if item else str(name_or_item)

    pfile = pid_file_for(name)
    if os.path.exists(pfile):
        try:
            with open(pfile, "r", encoding="utf-8") as f:
                raw = f.read().strip()
            pid = int(raw.splitlines()[0])
            os.kill(pid, 0)
            if _is_safe_target_pid(pid):
                return pid
        except Exception:
            pass
        try:
            os.unlink(pfile)
        except Exception:
            pass

    if item:
        ext_pid = _port_pid(item) or _find_external_project_pid(item)
        if ext_pid:
            return ext_pid
    return None


def _trim_log_if_needed(lpath):
    try:
        if os.path.exists(lpath) and os.path.getsize(lpath) > MAX_LOG_BYTES:
            with open(lpath, "rb") as f:
                f.seek(-MAX_LOG_BYTES // 2, os.SEEK_END)
                tail = f.read()
            with open(lpath, "wb") as f:
                f.write(b"... [truncated older logs] ...\n" + tail)
    except Exception:
        pass


def read_service_log(name, max_lines=160):
    lpath = log_file_for(name)
    if not os.path.exists(lpath):
        return "(Chua co log / No logs yet)"
    try:
        with open(lpath, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
        return "".join(lines[-max_lines:]) if lines else "(Log trong / Empty log)"
    except Exception as e:
        return f"Error reading log: {e}"


def clear_service_log(name):
    lpath = log_file_for(name)
    try:
        open(lpath, "w", encoding="utf-8").close()
    except Exception:
        pass


def start_service(item):
    name = item["name"]
    if get_service_pid(item):
        return True, ""

    cmd_str = (item.get("srv_cmd") or item.get("target") or "").strip()
    if not cmd_str:
        return False, "Empty server command."

    cwd = os.path.expanduser(item.get("cwd") or "")
    if cwd and not os.path.isdir(cwd):
        return False, f"Folder not found: {cwd}"

    lpath = log_file_for(name)
    _trim_log_if_needed(lpath)

    try:
        log_f = open(lpath, "a", encoding="utf-8")
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        log_f.write(f"\n=== [{stamp}] START ({cwd or '~'}): {cmd_str} ===\n")
        log_f.flush()

        proc = subprocess.Popen(
            ["bash", "-lc", cmd_str],
            cwd=cwd or None,
            stdin=subprocess.DEVNULL,
            stdout=log_f,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        log_f.close()

        with open(pid_file_for(name), "w", encoding="utf-8") as pf:
            pf.write(f"{proc.pid}\n{stamp}\n")
        return True, ""
    except Exception as e:
        return False, str(e)


def _signal_pid_safely(pid, sig):
    """
    Only signal a process group if `pid` is genuinely the session/process-group leader
    and its PGID differs from our own GUI/desktop PGID; otherwise signal `pid` alone.
    """
    if not _is_safe_target_pid(pid):
        return
    try:
        pgid = os.getpgid(pid)
        my_pgid = os.getpgid(0)
        if pgid > 1 and pgid == pid and pgid != my_pgid:
            os.killpg(pgid, sig)
        else:
            os.kill(pid, sig)
    except ProcessLookupError:
        pass


def stop_service(item):
    name = item["name"]
    pid = get_service_pid(item)
    if not pid:
        return True, ""
    try:
        _signal_pid_safely(pid, signal.SIGTERM)
        for _ in range(12):
            time.sleep(0.1)
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
        else:
            _signal_pid_safely(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except Exception as e:
        return False, str(e)

    try:
        os.unlink(pid_file_for(name))
    except Exception:
        pass

    try:
        with open(log_file_for(name), "a", encoding="utf-8") as lf:
            lf.write(f"=== [{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] STOPPED ===\n")
    except Exception:
        pass
    return True, ""


def open_url(url):
    u = (url or "").strip()
    if not u:
        return False, "Empty URL"
    if not re.match(r"^https?://", u, re.I):
        u = "https://" + u
    try:
        subprocess.Popen(["xdg-open", u], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        return True, ""
    except Exception as e:
        return False, str(e)


def open_folder(folder_path):
    cwd = os.path.expanduser(folder_path or "")
    if not cwd or not os.path.isdir(cwd):
        return False, f"Folder not found: {cwd}"
    try:
        subprocess.Popen(["xdg-open", cwd], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        return True, ""
    except Exception as e:
        return False, str(e)


def launch_item(item):
    parts = split_targets(item.get("target", ""))
    kind = item.get("kind", "app")
    use_root = bool(item.get("root"))
    cwd = os.path.expanduser(item.get("cwd") or "") or None
    if cwd and not os.path.isdir(cwd):
        cwd = None

    for part in parts:
        try:
            if kind == "web":
                url = part if re.match(r"^https?://", part, re.I) else "https://" + part
                cmd = ["xdg-open", url]
            else:
                cmd = ["bash", "-lc", part]

            if use_root:
                subprocess.Popen(["pkexec"] + cmd, cwd=cwd)
            else:
                subprocess.Popen(
                    cmd,
                    cwd=cwd,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
        except Exception as e:
            return False, f"{part}: {e}"
    return True, ""
