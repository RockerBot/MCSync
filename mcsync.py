#!/usr/bin/env python3
"""
mcsync - take turns hosting one Minecraft server among friends.

    python mcsync.py                   play: join whoever is hosting, or become the host
    python mcsync.py status            show who is hosting, the world revision and pack version
    python mcsync.py seed              first-time setup: publish the pack and upload the world
    python mcsync.py publish-pack -m "added Create"   push mod/config changes to GitHub
    python mcsync.py force-release     clear a stuck lock (only if you are sure nobody is hosting)
    python mcsync.py invite B          make an invite code for a friend called B
    python mcsync.py order A C B       set who takes over first when the host leaves (shared by everyone)
    python mcsync.py setup [code]      new player: install/check everything (setup.bat runs this)

In Minecraft, always connect to "flexbois" (server_name; setup adds it to this PC's hosts file).
"localhost" is the same thing and always works. Add :<listen_port> if it isn't 25565.
A small forwarder in this script passes the connection on to whoever is hosting.

The server folder is split in two:
  - the "pack" (mods, config, libraries, start script): a git clone of a private GitHub repo.
    It rarely changes, and git only downloads what changed.
  - the "world" (world_paths: the world folder plus a few runtime files): synced to
    Backblaze B2 with rclone every time the host changes.

Needs Python 3.8+ (no extra packages), git, rclone and Tailscale.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import queue
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

RENEW_EVERY_S = 20      # how often the host renews its lease
POLL_EVERY_S = 15       # how often a waiting player checks the lock
FAILOVER_STEP_S = 10    # extra wait per priority step before taking over
STATE_CACHE_S = 3       # forwarder reuses a lock lookup for this long
MAX_GIT_FILE_MB = 95    # GitHub rejects files over 100 MB

DEFAULTS = {
    "priority": 0,
    "can_host": True,
    "server_port": 25566,
    "listen_port": 25565,
    "pack_branch": "main",
    "pack_object_format": "sha1",   # must match the GitHub repo: "sha1" or "sha256"
    "git_path": "git",
    # Optional GitHub token (fine-grained, Contents read/write on the pack repo only).
    # When set, every player uses it, so nobody needs their own GitHub account.
    "pack_token": "",
    "rclone_path": "rclone",
    "rclone_args": [],
    # Everything the running server changes. These go to B2; everything else goes to git.
    "world_paths": ["world", "server.properties", "ops.json", "whitelist.json",
                    "banned-players.json", "banned-ips.json", "usercache.json"],
    "exclude": [],
    "tailscale_ip": "",
    # A nicer name for "localhost" to type in Minecraft. Setup adds it to the hosts file. "" = off.
    "server_name": "flexbois",
    "backup_minutes": 10,
}
REQUIRED = ["name", "lock_url", "secret", "server_dir", "server_command", "pack_repo", "rclone_remote"]
# Never put these in git: they are logs, caches or written by the server at runtime.
GIT_ALWAYS_IGNORED = ["logs/", "crash-reports/", "debug/", "*.log", "*.tmp", "session.lock"]


def log(msg: str) -> None:
    print(f"[mcsync {time.strftime('%H:%M:%S')}] {msg}", flush=True)


# --------------------------------------------------------------------------- config

class Config:
    def __init__(self, path: str):
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            sys.exit(f"Config file not found: {path} (copy mcsync.example.json to mcsync.json)")
        missing = [k for k in REQUIRED if not data.get(k)]
        if missing:
            sys.exit(f"{path} is missing: {', '.join(missing)}")
        for key, value in {**DEFAULTS, **data}.items():
            setattr(self, key, value)
        base = os.path.dirname(os.path.abspath(path))
        self.base_dir = base
        self.server_dir = os.path.abspath(os.path.join(base, self.server_dir))
        self.local_state_path = os.path.join(base, "mcsync-local.json")
        self.lock_url = self.lock_url.rstrip("/")
        self.rclone_remote = self.rclone_remote.rstrip("/")


class LocalState:
    """What this PC knows about its own copy of the server folder.

    rev   - the world revision this copy matches
    dirty - True while hosting; stays True if we crashed before the final upload
    """

    def __init__(self, path: str):
        self.path = path
        self.rev = -1
        self.dirty = False
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            self.rev = data.get("rev", -1)
            self.dirty = data.get("dirty", False)

    def save(self) -> None:
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"rev": self.rev, "dirty": self.dirty}, f)
        os.replace(tmp, self.path)


# --------------------------------------------------------------------------- lock service

class LockError(Exception):
    pass


class LockClient:
    def __init__(self, cfg: Config):
        self.url = cfg.lock_url
        self.secret = cfg.secret

    def _call(self, path: str, body: dict | None = None) -> tuple[int, dict]:
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(
            self.url + path,
            data=data,
            method="GET" if body is None else "POST",
            headers={
                "Authorization": f"Bearer {self.secret}",
                "Content-Type": "application/json",
                "User-Agent": "mcsync/1.0",
            },
        )
        last_error = None
        for attempt in range(3):  # retry network hiccups; every call is safe to repeat
            if attempt:
                time.sleep(2)
            try:
                with urllib.request.urlopen(req, timeout=15) as resp:
                    return resp.status, json.loads(resp.read() or b"{}")
            except urllib.error.HTTPError as e:
                try:
                    payload = json.loads(e.read() or b"{}")
                except ValueError:
                    payload = {}
                if e.code == 409:
                    return e.code, payload
                if e.code < 500:
                    raise LockError(f"lock service said HTTP {e.code} {payload.get('error', '')}".strip())
                last_error = f"HTTP {e.code}"
            except (urllib.error.URLError, OSError, ValueError) as e:
                last_error = e
        raise LockError(f"cannot reach lock service: {last_error}")

    def state(self) -> dict:
        return self._call("/state")[1]

    def acquire(self, name, ip, port, modpack) -> tuple[bool, dict]:
        code, data = self._call("/acquire", {"name": name, "ip": ip, "port": port, "modpack": modpack})
        return code == 200, data

    def renew(self, token, ready=None) -> tuple[bool, dict]:
        body = {"token": token}
        if ready is not None:
            body["ready"] = ready
        code, data = self._call("/renew", body)
        return code == 200, data

    def commit(self, token) -> tuple[bool, dict]:
        code, data = self._call("/commit", {"token": token})
        return code == 200, data

    def release(self, token) -> None:
        self._call("/release", {"token": token})

    def set_order(self, names: list[str]) -> list[str]:
        code, data = self._call("/order", {"order": names})
        return data["order"]

    def force_release(self) -> None:
        self._call("/force-release", {})


class Heartbeat(threading.Thread):
    """Keeps our lease alive while we host (or upload)."""

    def __init__(self, lc: LockClient, grant: dict):
        super().__init__(daemon=True)
        self.lc = lc
        self.token = grant["token"]
        self.lease_s = max(30.0, (grant["lock"]["expires"] - grant["now"]) / 1000)
        self.ready = False
        self.lost = threading.Event()
        self._halt = threading.Event()

    def run(self) -> None:
        last_ok = time.monotonic()
        while not self._halt.wait(RENEW_EVERY_S):
            try:
                ok, _ = self.lc.renew(self.token, self.ready)
            except LockError as e:
                log(f"Could not renew the host lock: {e}")
                if time.monotonic() - last_ok > self.lease_s - 15:
                    log("The host lock is about to run out.")
                    self.lost.set()
                    return
                continue
            if not ok:
                log("Someone else holds the host lock now.")
                self.lost.set()
                return
            last_ok = time.monotonic()

    def stop(self) -> None:
        self._halt.set()


# --------------------------------------------------------------------------- helpers

def tailscale_ip(cfg: Config) -> str:
    if cfg.tailscale_ip:
        return cfg.tailscale_ip
    exes = ["tailscale"]
    if os.name == "nt":
        exes.append(r"C:\Program Files\Tailscale\tailscale.exe")
    for exe in exes:
        try:
            out = subprocess.run([exe, "ip", "-4"], capture_output=True, text=True, timeout=10,
                                 stdin=subprocess.DEVNULL)
        except (FileNotFoundError, subprocess.TimeoutExpired):
            continue
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.split()[0]
    sys.exit("Could not get your Tailscale IP. Is Tailscale installed and connected?")


def world_filters(cfg: Config) -> list[str]:
    """rclone filter rules: only world_paths are synced; the pack is never touched."""
    rules = ["- **/session.lock"] + [f"- {p}" for p in cfg.exclude]
    for path in cfg.world_paths:
        path = path.strip("/")
        rules += [f"+ /{path}", f"+ /{path}/**"]
    rules.append("- **")
    args = []
    for rule in rules:
        args += ["--filter", rule]
    return args


def rclone(cfg: Config, verb: str, src: str, dst: str, extra: list[str] | None = None) -> None:
    args = [cfg.rclone_path, verb, src, dst,
            "--checksum", "--fast-list", "--transfers", "8", "--checkers", "16",
            "--stats", "15s", "--stats-one-line", "--stats-log-level", "NOTICE"]
    args += world_filters(cfg) + list(cfg.rclone_args) + list(extra or [])
    log(f"rclone {verb}: {src} -> {dst}")
    started = time.monotonic()
    try:
        # stdin=DEVNULL: on Windows, a child inheriting stdin can hang while our reader thread waits on it.
        code = subprocess.call(args, stdin=subprocess.DEVNULL)
    except FileNotFoundError:
        raise RuntimeError(f"rclone not found ({cfg.rclone_path}). Install it or set rclone_path.")
    if code != 0:
        raise RuntimeError(f"rclone {verb} failed (exit code {code})")
    log(f"rclone {verb} finished in {time.monotonic() - started:.0f}s")


def set_server_port(cfg: Config) -> None:
    """The real server listens on server_port; the forwarder owns listen_port."""
    path = os.path.join(cfg.server_dir, "server.properties")
    lines = []
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    wanted = f"server-port={cfg.server_port}"
    out, found = [], False
    for line in lines:
        if line.startswith("server-port="):
            out.append(wanted)
            found = True
        else:
            out.append(line)
    if not found:
        out.append(wanted)
    if out != lines:
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(out) + "\n")


# --------------------------------------------------------------------------- pack (git)

def git(cfg: Config, *args: str, capture: bool = False, check: bool = True,
        interactive: bool = True, cwd: str | None = None) -> subprocess.CompletedProcess:
    """Run git in the server folder.

    interactive=False: no stdin and no password prompts. Used once the console reader
    thread is running, because on Windows a child sharing stdin with it can hang.
    """
    env = None
    kwargs = {}
    if not interactive:
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
        kwargs["stdin"] = subprocess.DEVNULL
    if cfg.pack_token:
        # Send the token as a header for the pack repo only. It goes through the environment,
        # so it never lands in .git/config, in the remote URL or on the command line.
        import base64
        auth = base64.b64encode(f"x-access-token:{cfg.pack_token}".encode()).decode()
        env = dict(env or os.environ)
        n = int(env.get("GIT_CONFIG_COUNT", "0") or 0)
        for key, value in ((f"http.{cfg.pack_repo}.extraHeader", f"Authorization: Basic {auth}"),
                           ("credential.helper", "")):
            env[f"GIT_CONFIG_KEY_{n}"], env[f"GIT_CONFIG_VALUE_{n}"] = key, value
            n += 1
        env["GIT_CONFIG_COUNT"] = str(n)
        env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        result = subprocess.run([cfg.git_path, *args], cwd=cwd or cfg.server_dir, env=env,
                                capture_output=capture, text=True, **kwargs)
    except FileNotFoundError:
        raise RuntimeError(f"git not found ({cfg.git_path}). Install Git or set git_path.")
    if check and result.returncode != 0:
        detail = (result.stderr or "").strip() if capture else ""
        raise RuntimeError(f"git {args[0]} failed (exit code {result.returncode}) {detail}".strip())
    return result


def git_out(cfg: Config, *args: str, **kwargs) -> str:
    return git(cfg, *args, capture=True, **kwargs).stdout.strip()


def is_pack_repo(cfg: Config) -> bool:
    return os.path.isdir(os.path.join(cfg.server_dir, ".git"))


def pack_version(cfg: Config) -> str:
    if not is_pack_repo(cfg):
        return ""
    result = git(cfg, "rev-parse", "--short", "HEAD", capture=True, check=False, interactive=False)
    return result.stdout.strip() if result.returncode == 0 else ""


def write_pack_ignore_files(cfg: Config) -> None:
    """Keep world_paths and logs out of git. Lines outside the mcsync block are kept."""
    start, end = "# --- managed by mcsync: world data lives in B2, not git ---", "# --- end mcsync ---"
    block = [start] + [f"/{p.strip('/')}" for p in cfg.world_paths] + GIT_ALWAYS_IGNORED + [end]
    path = os.path.join(cfg.server_dir, ".gitignore")
    kept, inside = [], False
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            for line in f.read().splitlines():
                if line == start:
                    inside = True
                elif line == end:
                    inside = False
                elif not inside:
                    kept.append(line)
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(block + kept) + "\n")
    # Store every file byte-for-byte: no line-ending conversion of configs or scripts.
    with open(os.path.join(cfg.server_dir, ".gitattributes"), "w", encoding="utf-8") as f:
        f.write("* -text\n")


def update_pack(cfg: Config, interactive: bool = True) -> str:
    """Bring mods/config/libraries up to date from GitHub. Returns the pack version."""
    branch = cfg.pack_branch
    if not is_pack_repo(cfg):
        if os.path.isdir(cfg.server_dir) and os.listdir(cfg.server_dir):
            raise RuntimeError(
                f"{cfg.server_dir} has files but is not a clone of the pack repo. "
                "If you are setting up the pack for the first time, run 'python mcsync.py seed'. "
                "Otherwise move that folder away and run mcsync again.")
        log("Downloading the modpack from GitHub (first time only)...")
        git(cfg, "clone", "--branch", branch, "-c", "core.autocrlf=false",
            cfg.pack_repo, cfg.server_dir, cwd=cfg.base_dir, interactive=interactive)
        log(f"Modpack downloaded (version {pack_version(cfg)}).")
        return pack_version(cfg)

    try:
        git(cfg, "fetch", "--quiet", "origin", branch, capture=True, interactive=interactive)
    except RuntimeError as e:
        log(f"Could not check GitHub for modpack updates ({e}). Using your current copy.")
        return pack_version(cfg)

    head = git_out(cfg, "rev-parse", "HEAD", interactive=False)
    latest = git_out(cfg, "rev-parse", f"origin/{branch}", interactive=False)
    if head == latest:
        return pack_version(cfg)
    behind = git(cfg, "merge-base", "--is-ancestor", "HEAD", f"origin/{branch}",
                 check=False, interactive=False).returncode == 0
    if not behind:
        log("WARNING: you have modpack commits that are not on GitHub. "
            "Run 'python mcsync.py publish-pack' to share them. Not updating your pack.")
        return pack_version(cfg)

    local_edits = git_out(cfg, "diff", "HEAD", "--binary", interactive=False)
    if local_edits:
        patch = os.path.join(cfg.base_dir, f"pack-local-changes-{time.strftime('%Y%m%d-%H%M%S')}.patch")
        with open(patch, "w", encoding="utf-8") as f:
            f.write(local_edits + "\n")
        log(f"Your unpublished edits to pack files were saved to {patch}")
    git(cfg, "reset", "--quiet", "--hard", f"origin/{branch}", interactive=False)
    subject = git_out(cfg, "log", "-1", "--format=%s", interactive=False)
    log(f"Modpack updated to {pack_version(cfg)}: {subject}")
    return pack_version(cfg)


def publish_pack(cfg: Config, message: str) -> None:
    """Commit and push changes to mods/config/libraries. Asks git for a login if needed."""
    branch = cfg.pack_branch
    if not is_pack_repo(cfg):
        git(cfg, "init", "--quiet", f"--object-format={cfg.pack_object_format}")
        git(cfg, "checkout", "--quiet", "-b", branch)
        git(cfg, "config", "core.autocrlf", "false")
        git(cfg, "remote", "add", "origin", cfg.pack_repo)
        log(f"Created a git repo for the pack in {cfg.server_dir}")
    # Big pushes over HTTPS fail on older git without a large buffer
    # (often with a misleading "hash algorithm" error).
    git(cfg, "config", "http.postBuffer", "1048576000")
    write_pack_ignore_files(cfg)

    files = git_out(cfg, "ls-files", "--cached", "--others", "--exclude-standard", "-z").split("\0")
    too_big = []
    for rel in filter(None, files):
        full = os.path.join(cfg.server_dir, rel)
        if os.path.isfile(full) and os.path.getsize(full) > MAX_GIT_FILE_MB * 1024 * 1024:
            too_big.append(f"{rel} ({os.path.getsize(full) // (1024 * 1024)} MB)")
    if too_big:
        raise RuntimeError("GitHub rejects files over 100 MB. Add these to world_paths or to the "
                           ".gitignore outside the mcsync block: " + ", ".join(too_big))

    has_remote_branch = git(cfg, "ls-remote", "--exit-code", "--heads", "origin", branch,
                            capture=True, check=False).returncode == 0
    if has_remote_branch:
        git(cfg, "fetch", "--quiet", "origin", branch)
        up_to_date = git(cfg, "merge-base", "--is-ancestor", f"origin/{branch}", "HEAD",
                         check=False).returncode == 0
        if not up_to_date:
            raise RuntimeError("Someone published a newer pack. Start mcsync once to update "
                               "(your edits are saved to a .patch file), then redo your change.")

    git(cfg, "add", "--all")
    if git(cfg, "diff", "--cached", "--quiet", check=False).returncode != 0:
        identity = []
        if not git_out(cfg, "config", "user.email", check=False):
            identity = ["-c", f"user.name={cfg.name}", "-c", f"user.email={cfg.name}@mcsync.invalid"]
        git(cfg, *identity, "commit", "--quiet", "-m", message)
    else:
        log("No pack file changes to commit.")
    log("Pushing the pack to GitHub...")
    git(cfg, "push", "--quiet", "-u", "origin", branch)
    log(f"Pack published (version {pack_version(cfg)}). Others get it the next time they start mcsync.")


def start_stdin_reader() -> "queue.Queue[str]":
    q: "queue.Queue[str]" = queue.Queue()

    def read():
        for line in sys.stdin:
            q.put(line.rstrip("\r\n"))

    threading.Thread(target=read, daemon=True).start()
    return q


def hosts_path() -> str:
    if os.name == "nt":
        return os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "drivers", "etc", "hosts")
    return "/etc/hosts"


def hosts_lookup(name: str) -> str:
    """The address the hosts file gives for a name, or ""."""
    try:
        with open(hosts_path(), encoding="utf-8-sig", errors="replace") as f:
            for line in f:
                fields = line.split("#", 1)[0].split()
                if name.lower() in (n.lower() for n in fields[1:]):
                    return fields[0]
    except OSError:
        pass
    return ""


def connect_hint(cfg: Config) -> str:
    name = cfg.server_name if cfg.server_name and hosts_lookup(cfg.server_name) == "127.0.0.1" else "localhost"
    return name if cfg.listen_port == 25565 else f"{name}:{cfg.listen_port}"


# --------------------------------------------------------------------------- forwarder

class Forwarder:
    """Listens on localhost:listen_port and passes each connection to the current host."""

    def __init__(self, cfg: Config, lc: LockClient):
        self.cfg = cfg
        self.lc = lc
        self._cache: tuple[float, dict | None] = (0.0, None)
        self._cache_lock = threading.Lock()
        self._started = threading.Event()
        self._error: str | None = None

    def start(self) -> None:
        threading.Thread(target=lambda: asyncio.run(self._main()), daemon=True).start()
        self._started.wait(10)
        if self._error:
            sys.exit(self._error)

    async def _main(self) -> None:
        try:
            server = await asyncio.start_server(self._handle, "127.0.0.1", self.cfg.listen_port)
        except OSError as e:
            self._error = (f"Cannot listen on localhost:{self.cfg.listen_port} ({e}). "
                           "Is another mcsync or Minecraft server already running here?")
            self._started.set()
            return
        self._started.set()
        async with server:
            await server.serve_forever()

    def _target(self) -> tuple[str, int] | None:
        with self._cache_lock:
            fetched_at, lock = self._cache
            if time.monotonic() - fetched_at > STATE_CACHE_S:
                try:
                    lock = self.lc.state().get("lock")
                except LockError as e:
                    log(f"Forwarder: {e}")
                    lock = None
                self._cache = (time.monotonic(), lock)
        if not lock or not lock.get("ready"):
            return None
        if lock["host"] == self.cfg.name:
            return "127.0.0.1", self.cfg.server_port
        return lock["ip"], lock["port"]

    async def _handle(self, client_r, client_w) -> None:
        target = await asyncio.get_running_loop().run_in_executor(None, self._target)
        if target is None:
            client_w.close()  # nobody is hosting yet: Minecraft shows "connection refused"
            return
        try:
            server_r, server_w = await asyncio.wait_for(asyncio.open_connection(*target), 10)
        except (OSError, asyncio.TimeoutError) as e:
            log(f"Forwarder: cannot reach host at {target[0]}:{target[1]} ({e!r})")
            client_w.close()
            return
        await asyncio.gather(self._pipe(client_r, server_w), self._pipe(server_r, client_w))

    @staticmethod
    async def _pipe(reader, writer) -> None:
        try:
            while True:
                data = await reader.read(65536)
                if not data:
                    break
                writer.write(data)
                await writer.drain()
        except (ConnectionError, OSError):
            pass
        finally:
            try:
                writer.close()
            except Exception:
                pass


# --------------------------------------------------------------------------- server process

_KILL_JOB = None   # Windows job object: every process in it dies when mcsync exits
_RUNNING_SERVER: "Server | None" = None


def _windows_kill_job():
    """A job object with KILL_ON_JOB_CLOSE. Windows closes our handle when mcsync ends in any way
    (closed window, Task Manager, crash), and then kills the server with it, so it can't run on
    without anyone holding the lock."""
    global _KILL_JOB
    if _KILL_JOB is None:
        import ctypes
        from ctypes import wintypes

        class IoCounters(ctypes.Structure):
            _fields_ = [(n, ctypes.c_ulonglong) for n in
                        ("ReadOps", "WriteOps", "OtherOps", "ReadBytes", "WriteBytes", "OtherBytes")]

        class BasicLimits(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong), ("PerJobUserTimeLimit", ctypes.c_longlong),
                        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                        ("SchedulingClass", wintypes.DWORD)]

        class ExtendedLimits(ctypes.Structure):
            _fields_ = [("Basic", BasicLimits), ("Io", IoCounters), ("ProcessMemoryLimit", ctypes.c_size_t),
                        ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                        ("PeakJobMemoryUsed", ctypes.c_size_t)]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        job = kernel32.CreateJobObjectW(None, None)
        info = ExtendedLimits()
        info.Basic.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not job or not kernel32.SetInformationJobObject(
                job, 9, ctypes.byref(info), ctypes.sizeof(info)):  # 9 = ExtendedLimitInformation
            return None
        _KILL_JOB = (kernel32, job)
    return _KILL_JOB


def _on_console_close(event: int) -> bool:
    """Window closed / logoff / shutdown: Windows gives us about 5 s. Save the world to disk;
    the next start notices the un-uploaded changes and uploads them first."""
    if event in (2, 5, 6) and _RUNNING_SERVER is not None and _RUNNING_SERVER.alive():
        log("Window is closing: saving the world. Start mcsync again soon to upload it.")
        _RUNNING_SERVER.send("stop")
        try:
            _RUNNING_SERVER.proc.wait(4)
        except subprocess.TimeoutExpired:
            pass
    return False


_CONSOLE_HANDLER = None


def watch_console_close() -> None:
    global _CONSOLE_HANDLER
    if os.name != "nt" or _CONSOLE_HANDLER is not None:
        return
    import ctypes
    from ctypes import wintypes
    _CONSOLE_HANDLER = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)(_on_console_close)
    ctypes.windll.kernel32.SetConsoleCtrlHandler(_CONSOLE_HANDLER, True)


class Server:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.proc: subprocess.Popen | None = None
        self.ready = threading.Event()   # saw "Done (" in the log
        self.saved = threading.Event()   # saw "Saved the game"

    def start(self) -> None:
        kwargs = dict(cwd=self.cfg.server_dir, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                      stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
                      bufsize=1)
        # Keep Ctrl+C away from the server, so we can stop it cleanly with "stop".
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
        else:
            kwargs["start_new_session"] = True
        cmd = self.cfg.server_command
        self.proc = subprocess.Popen(cmd, shell=isinstance(cmd, str), **kwargs)
        if os.name == "nt":
            job = _windows_kill_job()
            # Child processes (java under cmd.exe) join the job too.
            if not job or not job[0].AssignProcessToJobObject(job[1], int(self.proc._handle)):
                log("WARNING: could not tie the server to this window. "
                    "If you close the window, end java.exe in Task Manager.")
        global _RUNNING_SERVER
        _RUNNING_SERVER = self
        watch_console_close()
        threading.Thread(target=self._read_output, daemon=True).start()

    def _read_output(self) -> None:
        for line in self.proc.stdout:
            sys.stdout.write(line)
            sys.stdout.flush()
            if "Done (" in line:
                self.ready.set()
            if "Saved the game" in line:
                self.saved.set()

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def send(self, command: str) -> None:
        if self.alive():
            try:
                self.proc.stdin.write(command + "\n")
                self.proc.stdin.flush()
            except OSError:
                pass

    def stop(self, timeout: float = 180) -> None:
        if not self.alive():
            return
        log("Stopping the server...")
        self.send("stop")
        try:
            # Closing stdin right away also ends a trailing "pause" in a .bat start script.
            self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout)
        except subprocess.TimeoutExpired:
            log("Server did not stop in time; killing it.")
            self.proc.kill()
            self.proc.wait()


# --------------------------------------------------------------------------- hosting

class Host:
    def __init__(self, cfg, lc, st, grant, inputs, quit_evt):
        self.cfg, self.lc, self.st = cfg, lc, st
        self.grant = grant
        self.token = grant["token"]
        self.inputs = inputs
        self.quit_evt = quit_evt
        self.hb = Heartbeat(lc, grant)
        self.server = Server(cfg)

    def upload(self) -> None:
        """Push our server folder to storage and bump the world revision."""
        ok, _ = self.lc.renew(self.token, self.hb.ready)
        if not ok:
            self.hb.lost.set()
            raise RuntimeError("we no longer hold the host lock; not uploading")
        rclone(self.cfg, "sync", self.cfg.server_dir, self.cfg.rclone_remote)
        ok, data = self.lc.commit(self.token)
        if not ok:
            self.hb.lost.set()
            raise RuntimeError("lost the host lock during upload")
        self.st.rev = data["rev"]
        self.st.save()
        log(f"World uploaded (revision {self.st.rev}).")

    def autosave(self) -> None:
        log("Auto-save: uploading the world...")
        self.server.saved.clear()
        self.server.send("save-off")
        self.server.send("save-all flush")
        if not self.server.saved.wait(120):
            log("Server did not confirm the save; uploading anyway.")
        try:
            self.upload()
        except (RuntimeError, LockError) as e:
            log(f"Auto-save upload failed: {e}")
        finally:
            self.server.send("save-on")

    def bring_local_copy_up_to_date(self) -> None:
        cfg, st = self.cfg, self.st
        remote_rev = self.grant["rev"]
        if st.rev == remote_rev:
            if st.dirty:
                log("Your last hosting session ended before its final upload. Uploading it now.")
                self.upload()
            else:
                log("Your copy of the world is already up to date. Nothing to download.")
            return
        extra = []
        if st.dirty and os.path.isdir(cfg.server_dir):
            backup = f"{cfg.server_dir}-backup-{time.strftime('%Y%m%d-%H%M%S')}"
            log(f"Your copy has changes that were never uploaded, and someone else hosted since. "
                f"Files that get replaced are kept in {backup}")
            extra = ["--backup-dir", backup]
        os.makedirs(cfg.server_dir, exist_ok=True)
        rclone(cfg, "sync", cfg.rclone_remote, cfg.server_dir, extra)
        st.rev = remote_rev
        st.dirty = False
        st.save()

    def run(self) -> int:
        cfg, st = self.cfg, self.st
        if self.grant["rev"] == 0:
            log("Nothing has been uploaded yet. Run 'python mcsync.py seed' first.")
            self.lc.release(self.token)
            return 1

        self.hb.start()
        try:
            self.bring_local_copy_up_to_date()
        except (RuntimeError, LockError) as e:
            log(f"Could not get the world: {e}")
            self.hb.stop()
            self.lc.release(self.token)
            return 1

        set_server_port(cfg)
        st.dirty = True
        st.save()
        log("Starting the server...")
        self.server.start()

        next_backup = time.monotonic() + cfg.backup_minutes * 60
        announced = False
        reason = "stop"
        while True:
            if self.quit_evt.is_set():
                break
            if self.hb.lost.is_set():
                reason = "lost"
                break
            if not self.server.alive():
                reason = "exited"
                log("The server process exited.")
                break
            if self.server.ready.is_set() and not announced:
                self.hb.ready = True
                try:
                    self.lc.renew(self.token, True)
                except LockError:
                    pass  # the heartbeat will publish ready on its next renewal
                announced = True
                log(f"Server is up. Everyone can join at {connect_hint(cfg)}. "
                    "Type 'stop' here (not just close the window) to shut down and upload.")
            if announced and cfg.backup_minutes and time.monotonic() >= next_backup:
                self.autosave()
                next_backup = time.monotonic() + cfg.backup_minutes * 60
            try:
                line = self.inputs.get(timeout=1)
            except queue.Empty:
                continue
            if line.strip().lower() in ("stop", "quit", "exit"):
                break
            self.server.send(line)  # anything else is a server console command

        self.hb.ready = False
        self.server.stop()

        if reason == "lost":
            self.hb.stop()
            dest = f"{cfg.rclone_remote}-orphans/{cfg.name}-{time.strftime('%Y%m%d-%H%M%S')}"
            log(f"Another player took over while you were hosting. Saving your copy to {dest} "
                "so nothing is lost; the main world was NOT overwritten.")
            try:
                rclone(cfg, "copy", cfg.server_dir, dest)
            except RuntimeError as e:
                log(f"Could not save the orphan copy: {e}. Your local folder still has it.")
            return 1

        for attempt in range(1, 4):
            try:
                self.upload()
                st.dirty = False
                st.save()
                break
            except (RuntimeError, LockError) as e:
                log(f"Final upload failed (attempt {attempt}/3): {e}")
                if self.hb.lost.is_set():
                    break
                time.sleep(10)
        else:
            log("Could not upload the world. It is still on this PC; the next time you host, "
                "mcsync will upload it first if nobody else hosted in between.")

        self.hb.stop()
        try:
            self.lc.release(self.token)
            log("Released the host lock. Bye!")
        except LockError as e:
            log(f"Could not release the lock ({e}); it will expire on its own in about 90 seconds.")
        return 0 if not st.dirty else 1


# --------------------------------------------------------------------------- commands

def wait_or_quit(seconds: float, quit_evt: threading.Event, inputs: "queue.Queue[str]") -> bool:
    """Wait, but return True early if the player asked to quit."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if quit_evt.is_set():
            return True
        try:
            line = inputs.get(timeout=1)
        except queue.Empty:
            continue
        if line.strip().lower() in ("stop", "quit", "exit"):
            quit_evt.set()
            return True
        if line.strip():
            log("You are not hosting. Type 'quit' to close mcsync.")
    return quit_evt.is_set()


def cmd_play(cfg: Config) -> int:
    lc = LockClient(cfg)
    st = LocalState(cfg.local_state_path)
    quit_evt = threading.Event()

    def on_signal(*_):
        if quit_evt.is_set():
            log("Already shutting down. Please wait for the upload to finish.")
        else:
            log("Shutting down...")
            quit_evt.set()

    signal.signal(signal.SIGINT, on_signal)
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, on_signal)

    # Update the pack now, while git may still ask for a GitHub login on the console.
    can_host = cfg.can_host
    my_pack = ""
    if can_host:
        try:
            my_pack = update_pack(cfg)
        except RuntimeError as e:
            log(f"Modpack problem: {e}")
        if not is_pack_repo(cfg):
            log("Without the modpack you can join, but you can't host this session.")
            can_host = False

    inputs = start_stdin_reader()
    Forwarder(cfg, lc).start()
    log(f"In Minecraft, connect to {connect_hint(cfg)}. Type 'quit' to close.")

    seen_host = None
    first_look = True
    while not quit_evt.is_set():
        try:
            data = lc.state()
        except LockError as e:
            log(str(e))
            if wait_or_quit(POLL_EVERY_S, quit_evt, inputs):
                break
            continue
        lock = data.get("lock")

        if lock and lock["host"] != cfg.name:
            if seen_host != lock["host"]:
                status = "online" if lock.get("ready") else "starting up"
                log(f"{lock['host']} is hosting ({status}). Join at {connect_hint(cfg)}.")
                if my_pack and lock.get("modpack") and lock["modpack"] != my_pack:
                    log(f"NOTE: the host runs modpack version {lock['modpack']}, the latest you have is "
                        f"{my_pack}. If joining fails, check that your client mods match.")
                seen_host = lock["host"]
            first_look = False
            if wait_or_quit(POLL_EVERY_S, quit_evt, inputs):
                break
            continue

        if not can_host:
            if seen_host != "":
                log("Nobody is hosting. Waiting for someone who can host...")
                seen_host = ""
            if wait_or_quit(POLL_EVERY_S, quit_evt, inputs):
                break
            continue

        # The host went away. Let higher-priority players try first.
        place = hosting_order(cfg, data)
        if lock is None and not first_look and place > 0:
            delay = place * FAILOVER_STEP_S
            log(f"The host is gone. Waiting {delay}s so higher-priority players can take over first...")
            if wait_or_quit(delay, quit_evt, inputs):
                break
            first_look = True  # look again right away, then take over if still free
            continue

        ip = tailscale_ip(cfg)
        try:
            my_pack = update_pack(cfg, interactive=False)  # pick up a pack published meanwhile
        except RuntimeError as e:
            log(f"Could not update the modpack ({e}); hosting with your current copy.")
        try:
            ok, grant = lc.acquire(cfg.name, ip, cfg.server_port, my_pack)
        except LockError as e:
            log(str(e))
            continue
        if not ok:
            continue  # someone beat us to it; the next loop shows who
        log(f"You are the host now (Tailscale IP {ip}).")
        return Host(cfg, lc, st, grant, inputs, quit_evt).run()
    return 0


def hosting_order(cfg: Config, data: dict) -> int:
    """Your place in the hosting order: from the lock service if it has one, else your config."""
    order = data.get("order") or []
    if not order:
        return cfg.priority
    return order.index(cfg.name) if cfg.name in order else len(order)


def cmd_order(cfg: Config, names: list[str]) -> int:
    lc = LockClient(cfg)
    if names:
        order = lc.set_order(names)
        print("Hosting order saved. Running mcsync windows pick it up within 15 seconds:")
    else:
        order = lc.state().get("order") or []
        if not order:
            print("No shared hosting order yet: each PC uses the \"priority\" in its own mcsync.json.")
            print("Set one with: python mcsync.py order A B C")
            return 0
        print("Hosting order (first takes over first):")
    for i, name in enumerate(order, 1):
        print(f"  {i}. {name}{'  (you)' if name == cfg.name else ''}")
    print("Anyone not on the list comes after these.")
    return 0


def cmd_status(cfg: Config) -> int:
    data = LockClient(cfg).state()
    st = LocalState(cfg.local_state_path)
    lock = data.get("lock")
    if lock:
        left = (lock["expires"] - data["now"]) / 1000
        print(f"Host:        {lock['host']} at {lock['ip']}:{lock['port']} "
              f"({'online' if lock.get('ready') else 'starting up'}, lease {left:.0f}s left)")
        if lock.get("modpack"):
            print(f"Host's pack: {lock['modpack']}")
    else:
        print("Host:        nobody")
    if data.get("order"):
        print(f"Order:       {' > '.join(data['order'])}")
    print(f"World rev:   {data['rev']} (your copy: {st.rev}{', has un-uploaded changes' if st.dirty else ''})")
    if is_pack_repo(cfg):
        git(cfg, "fetch", "--quiet", "origin", cfg.pack_branch, capture=True, check=False)
        latest = git(cfg, "rev-parse", "--short", f"origin/{cfg.pack_branch}", capture=True, check=False)
        print(f"Pack:        yours {pack_version(cfg)}, latest on GitHub {latest.stdout.strip() or 'unknown'}")
    else:
        print("Pack:        not downloaded yet (start mcsync to download it)")
    return 0


def cmd_publish(cfg: Config, message: str) -> int:
    if not is_pack_repo(cfg):
        sys.exit("No pack repo here yet. The first time, run 'python mcsync.py seed'.")
    publish_pack(cfg, message)
    return 0


def cmd_seed(cfg: Config, force: bool) -> int:
    lc = LockClient(cfg)
    st = LocalState(cfg.local_state_path)
    data = lc.state()
    if data["rev"] > 0 and not force:
        sys.exit(f"A world is already uploaded (revision {data['rev']}). "
                 "Use 'seed --force' to replace it with your folder.")
    if not os.path.isdir(cfg.server_dir) or not os.listdir(cfg.server_dir):
        sys.exit(f"Server folder is empty or missing: {cfg.server_dir}")
    set_server_port(cfg)
    publish_pack(cfg, "Initial modpack")
    ok, grant = lc.acquire(cfg.name, "", cfg.server_port, pack_version(cfg))
    if not ok:
        sys.exit(f"{grant['lock']['host']} is hosting right now. Try again when they stop.")
    hb = Heartbeat(lc, grant)
    hb.start()
    try:
        rclone(cfg, "sync", cfg.server_dir, cfg.rclone_remote)
        ok, result = lc.commit(grant["token"])
        if not ok:
            sys.exit("Lost the lock during upload; nothing was committed.")
        st.rev, st.dirty = result["rev"], False
        st.save()
        log(f"Seeded the world (revision {st.rev}).")
    finally:
        hb.stop()
        lc.release(grant["token"])
    return 0


def cmd_force_release(cfg: Config) -> int:
    answer = input("Only do this if nobody is really hosting. Type 'yes' to clear the lock: ")
    if answer.strip().lower() != "yes":
        print("Cancelled.")
        return 1
    LockClient(cfg).force_release()
    print("Lock cleared.")
    return 0


# --------------------------------------------------------------------------- invite / setup

INVITE_PREFIX = "mcsync1."
# Settings every player shares. They travel inside the invite code.
SHARED_KEYS = ["lock_url", "secret", "server_dir", "server_command", "server_port", "listen_port",
               "pack_repo", "pack_branch", "pack_object_format", "pack_token", "server_name", "rclone_remote", "world_paths",
               "exclude", "backup_minutes"]
WINGET_IDS = {
    "git": "Git.Git",
    "tailscale": "Tailscale.Tailscale",
    "rclone": "Rclone.Rclone",
    "java": "EclipseAdoptium.Temurin.21.JRE",
}
FIREWALL_RULE = "mcsync server"


def encode_invite(data: dict) -> str:
    import base64
    import zlib
    raw = zlib.compress(json.dumps(data, separators=(",", ":")).encode("utf-8"), 9)
    return INVITE_PREFIX + base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_invite(code: str) -> dict:
    import base64
    import zlib
    code = "".join(code.split())
    if not code.startswith(INVITE_PREFIX):
        raise ValueError("that does not look like an mcsync invite code")
    body = code[len(INVITE_PREFIX):]
    body += "=" * (-len(body) % 4)
    try:
        data = json.loads(zlib.decompress(base64.urlsafe_b64decode(body)).decode("utf-8"))
    except Exception:
        raise ValueError("the invite code is damaged (was all of it copied?)")
    if not isinstance(data, dict) or "settings" not in data:
        raise ValueError("the invite code is incomplete")
    return data


def rclone_remote_name(remote: str) -> str:
    return remote.split(":", 1)[0]


def cmd_invite(cfg: Config, name: str, priority: int | None) -> int:
    """Make an invite code for a friend: all shared settings, the lock secret and the B2 key."""
    remote = rclone_remote_name(cfg.rclone_remote)
    try:
        refresh_path()
        exe = find_tool(cfg.rclone_path) or find_tool("rclone") or cfg.rclone_path
        dump = subprocess.run([exe, "config", "dump"], capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, check=True).stdout
    except (FileNotFoundError, subprocess.CalledProcessError):
        sys.exit("Could not read your rclone config. Is rclone installed?")
    section = json.loads(dump).get(remote)
    if not section:
        sys.exit(f"Your rclone config has no remote called '{remote}'.")
    if priority is None:
        # Next free spot after you and everyone already invited from this PC.
        others = [f for f in os.listdir(cfg.base_dir)
                  if f.startswith("invite-") and f.endswith(".txt") and f != f"invite-{name}.txt"]
        priority = cfg.priority + 1 + len(others)
    data = {
        "name": name,
        "priority": priority,
        "settings": {k: getattr(cfg, k) for k in SHARED_KEYS},
        "rclone": {"name": remote, "config": section},
    }
    # server_dir is stored relative to the config file, as the friend's copy expects.
    data["settings"]["server_dir"] = os.path.relpath(cfg.server_dir, cfg.base_dir)
    code = encode_invite(data)
    path = os.path.join(cfg.base_dir, f"invite-{name}.txt")
    with open(path, "w", encoding="utf-8") as f:
        f.write(code + "\n")
    copied = False
    if os.name == "nt":
        copied = subprocess.run(["clip"], input=code, text=True).returncode == 0
    print(f"Invite for {name} saved to {path}"
          + (" and copied to your clipboard." if copied else "."))
    try:
        lc = LockClient(cfg)
        order = lc.state().get("order") or []
        if order and name not in order:
            order = lc.set_order(order + [name])
            print(f"Added {name} to the end of the hosting order: {' > '.join(order)}")
    except LockError as e:
        print(f"(Could not update the hosting order: {e})")
    print("It contains the lock secret and the B2 key: send it privately (a direct message), "
          "never in a public place.")
    print(f"{name} then clones the MCSync repo, runs setup.bat and pastes the code.")
    return 0


def refresh_path() -> None:
    """Pick up PATH changes from installers that ran after this process started."""
    if os.name != "nt":
        return
    import winreg
    parts = []
    for root, key in ((winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
                      (winreg.HKEY_CURRENT_USER, "Environment")):
        try:
            with winreg.OpenKey(root, key) as k:
                parts.append(os.path.expandvars(winreg.QueryValueEx(k, "Path")[0]))
        except OSError:
            pass
    if parts:
        os.environ["PATH"] = ";".join(parts + [os.environ.get("PATH", "")])


def find_tool(tool: str) -> str | None:
    import shutil
    found = shutil.which(tool)
    if found:
        return found
    if os.name == "nt":
        extra = {"tailscale": [r"C:\Program Files\Tailscale\tailscale.exe"],
                 "git": [r"C:\Program Files\Git\cmd\git.exe"]}.get(tool, [])
        if tool == "rclone":
            # winget puts rclone in a versioned folder that may not be on PATH yet.
            base = os.path.join(os.environ.get("LOCALAPPDATA", ""), "Microsoft", "WinGet", "Packages")
            if os.path.isdir(base):
                for pkg in os.listdir(base):
                    if pkg.startswith("Rclone.Rclone"):
                        for sub in os.listdir(os.path.join(base, pkg)):
                            extra.append(os.path.join(base, pkg, sub, "rclone.exe"))
        for path in extra:
            if os.path.isfile(path):
                return path
    return None


def java_major() -> int:
    try:
        out = subprocess.run(["java", "-version"], capture_output=True, text=True,
                             stdin=subprocess.DEVNULL, timeout=30)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return 0
    import re
    m = re.search(r'version "(\d+)(?:\.(\d+))?', out.stderr + out.stdout)
    if not m:
        return 0
    major = int(m.group(1))
    return int(m.group(2) or 0) if major == 1 else major


def ram_gb() -> float:
    if os.name != "nt":
        try:
            return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 2**30
        except (ValueError, OSError, AttributeError):
            return 0
    import ctypes

    class MemoryStatus(ctypes.Structure):
        _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
    status = MemoryStatus()
    status.dwLength = ctypes.sizeof(MemoryStatus)
    ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))
    return status.ullTotalPhys / 2**30


def ask(question: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    answer = input(f"{question}{suffix}: ").strip()
    return answer or default


def ask_yes(question: str, default: bool) -> bool:
    while True:
        answer = ask(question + (" (Y/n)" if default else " (y/N)")).lower()
        if not answer:
            return default
        if answer in ("y", "yes", "n", "no"):
            return answer.startswith("y")


def winget_install(tool: str) -> bool:
    if not find_tool("winget"):
        print(f"  winget is missing, so {tool} can't be installed automatically. "
              f"Install it yourself (winget id {WINGET_IDS[tool]}) and run setup again.")
        return False
    print(f"  Installing {tool}... (Windows may ask for permission)")
    code = subprocess.call(["winget", "install", "--id", WINGET_IDS[tool], "--exact", "--silent",
                            "--accept-package-agreements", "--accept-source-agreements"])
    refresh_path()
    # winget exits non-zero for "already installed"; what matters is whether it works now.
    if tool == "java":
        return java_major() >= 21
    return find_tool(tool) is not None or code == 0


class SetupReport:
    def __init__(self):
        self.problems: list[str] = []

    def ok(self, msg: str) -> None:
        print(f"  OK   {msg}")

    def fail(self, msg: str, fix: str) -> None:
        print(f"  FIX  {msg}\n       -> {fix}")
        self.problems.append(msg)


def setup_config(path: str, code: str | None) -> dict | None:
    """Create mcsync.json from an invite code, or keep the existing one."""
    existing = None
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            existing = json.load(f)
        if not code:
            print(f"Using your existing settings ({os.path.basename(path)}): "
                  f"you are {existing.get('name')}.")
            print("(To start over with a new invite code: python mcsync.py setup <code>)")
            return None
    while not code:
        print("Paste the invite code you were sent (it starts with 'mcsync1.'), then press Enter:")
        code = input("> ").strip()
    while True:
        try:
            invite = decode_invite(code)
            break
        except ValueError as e:
            print(f"That didn't work: {e}.")
            code = input("Paste the invite code again: ").strip()

    name = ask("Your player name for mcsync (must differ from everyone else's)", invite["name"])
    priority = invite["priority"]  # only used if the group has no shared order (python mcsync.py order)
    gb = ram_gb()
    print(f"\nHosting runs the whole modded server on your PC (needs about 8 GB of RAM; this PC has {gb:.0f} GB).")
    can_host = ask_yes("Should this PC be able to host?", default=gb >= 12)

    cfg = {"name": name, "priority": priority, "can_host": can_host, **invite["settings"]}
    if existing:
        backup = path + f".old-{time.strftime('%Y%m%d-%H%M%S')}"
        os.replace(path, backup)
        print(f"Your previous settings were saved to {backup}")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
        f.write("\n")
    print(f"Saved your settings to {path}\n")
    return invite


def setup_rclone(cfg: Config, invite: dict | None, rep: SetupReport) -> None:
    exe = find_tool(cfg.rclone_path) or find_tool("rclone")
    if not exe and winget_install("rclone"):
        exe = find_tool("rclone")
    if not exe:
        rep.fail("rclone is not installed", "install it with: winget install Rclone.Rclone")
        return
    cfg.rclone_path = exe
    remote = rclone_remote_name(cfg.rclone_remote)
    have = subprocess.run([exe, "listremotes"], capture_output=True, text=True,
                          stdin=subprocess.DEVNULL).stdout.split()
    if invite and invite.get("rclone", {}).get("name") == remote:
        section = dict(invite["rclone"]["config"])
        kind = section.pop("type")
        args = [exe, "config", "create", remote, kind] + [f"{k}={v}" for k, v in section.items()]
        # The values are copied as stored, so they must not be obscured a second time.
        action = "update" if f"{remote}:" in have else "create"
        if action == "update":
            args = [exe, "config", "update", remote] + [f"{k}={v}" for k, v in section.items()]
        subprocess.run(args + ["--no-obscure", "--non-interactive"], capture_output=True,
                       stdin=subprocess.DEVNULL)
    elif f"{remote}:" not in have:
        rep.fail(f"rclone has no remote called '{remote}'", "run setup again with an invite code")
        return
    check = subprocess.run([exe, "lsf", "--max-depth", "1", cfg.rclone_remote], capture_output=True,
                           text=True, stdin=subprocess.DEVNULL, timeout=120)
    if check.returncode == 0:
        rep.ok(f"World storage reachable ({cfg.rclone_remote})")
    else:
        rep.fail("Could not reach the world storage in B2",
                 "ask the group owner for a fresh invite code (the B2 key may have changed)")


def setup_tailscale(rep: SetupReport) -> None:
    exe = find_tool("tailscale")
    if not exe and winget_install("tailscale"):
        exe = find_tool("tailscale")
    if not exe:
        rep.fail("Tailscale is not installed", "install it from tailscale.com/download")
        return

    def ip() -> str:
        out = subprocess.run([exe, "ip", "-4"], capture_output=True, text=True,
                             stdin=subprocess.DEVNULL, timeout=15)
        return out.stdout.split()[0] if out.returncode == 0 and out.stdout.strip() else ""

    if not ip():
        print("  Tailscale needs you to sign in. Open the link it shows below (or click the")
        print("  Tailscale tray icon) and sign in with your group's Tailscale account.")
        subprocess.call([exe, "up"])
    address = ip()
    if address:
        rep.ok(f"Tailscale connected ({address})")
    else:
        rep.fail("Tailscale is not signed in",
                 "open Tailscale from the system tray, sign in, and run setup again")


def setup_lock(cfg: Config, rep: SetupReport) -> None:
    try:
        data = LockClient(cfg).state()
    except LockError as e:
        rep.fail(f"The lock service refused the secret ({e})", "ask the group owner for a fresh invite code")
        return
    host = data.get("lock")
    rep.ok("Lock service reachable" + (f" ({host['host']} is hosting right now)" if host else ""))


def setup_java(rep: SetupReport) -> None:
    major = java_major()
    if major < 21 and winget_install("java"):
        major = java_major()
    if major >= 21:
        rep.ok(f"Java {major}")
    else:
        rep.fail("Java 21 or newer is needed to host",
                 "install it with: winget install EclipseAdoptium.Temurin.21.JRE")


def setup_pack(cfg: Config, rep: SetupReport) -> None:
    exe = find_tool(cfg.git_path) or find_tool("git")
    if not exe and winget_install("git"):
        exe = find_tool("git")
    if not exe:
        rep.fail("Git is not installed", "install it with: winget install Git.Git")
        return
    cfg.git_path = exe
    if not is_pack_repo(cfg):
        if not cfg.pack_token:
            print("  Checking access to the modpack on GitHub. If a GitHub sign-in window opens,")
            print("  sign in with your own GitHub account.")
        probe = git(cfg, "ls-remote", "--heads", cfg.pack_repo, check=False, capture=True, cwd=cfg.base_dir)
        if probe.returncode != 0:
            if cfg.pack_token:
                rep.fail("The group's GitHub token was refused (expired or revoked?)",
                         "ask the group owner for a fresh invite code")
            else:
                rep.fail("No access to the modpack repo on GitHub",
                         "ask the group owner to add your GitHub account as a collaborator, "
                         "accept the invite email, then run setup again")
            return
    try:
        version = update_pack(cfg)
        rep.ok(f"Modpack downloaded (version {version})")
    except RuntimeError as e:
        rep.fail(f"Could not download the modpack: {e}", "fix the problem above and run setup again")


def run_as_admin(command: str) -> str:
    """Run a PowerShell command behind a Windows permission prompt. Returns the error text, or ""."""
    import base64
    import tempfile
    print("  Windows will ask for permission: click Yes (the prompt may be blinking in the taskbar).")
    log_path = os.path.join(tempfile.gettempdir(), "mcsync-admin-error.txt")
    if os.path.exists(log_path):
        os.remove(log_path)
    # The elevated window can't print to ours, so it writes any error to a file.
    quoted_log = log_path.replace("'", "''")
    inner = (f"$ErrorActionPreference = 'Stop'; try {{ {command} | Out-Null }} "
             f"catch {{ $_.Exception.Message | Out-File -Encoding utf8 '{quoted_log}' }}")
    encoded = base64.b64encode(inner.encode("utf-16-le")).decode("ascii")
    outer = subprocess.run(["powershell", "-NoProfile", "-Command",
                            f"Start-Process powershell -Verb RunAs -Wait -WindowStyle Hidden "
                            f"-ArgumentList '-NoProfile','-EncodedCommand','{encoded}'"],
                           capture_output=True, text=True, stdin=subprocess.DEVNULL)
    if os.path.exists(log_path):
        with open(log_path, encoding="utf-8-sig", errors="replace") as f:
            return f.read().strip()
    if outer.returncode != 0:
        return (outer.stderr.strip().splitlines() or ["the permission prompt was declined"])[0]
    return ""


def setup_server_name(cfg: Config, rep: SetupReport) -> None:
    """Point server_name at this PC's forwarder, so Minecraft can use it instead of localhost."""
    import re
    name = cfg.server_name
    if os.name != "nt" or not name:
        return
    if not re.fullmatch(r"[A-Za-z0-9]([A-Za-z0-9.-]{0,61}[A-Za-z0-9])?", name):
        rep.fail(f"server_name '{name}' is not a valid name", "use only letters, digits, dots and dashes")
        return
    current = hosts_lookup(name)
    if current and current != "127.0.0.1":
        rep.fail(f"'{name}' already points to {current} in {hosts_path()}",
                 "remove that line, or join 'localhost' instead")
        return
    error = ""
    manual = f'Add-Content -Encoding ascii -Path "{hosts_path()}" -Value "`r`n127.0.0.1 {name} # added by mcsync"'
    if not current:
        print(f"  Adding the name '{name}' to this PC, so you can type it in Minecraft.")
        error = run_as_admin(manual)
    if hosts_lookup(name) == "127.0.0.1":
        rep.ok(f"Server name '{name}' works on this PC")
    else:
        rep.fail(f"The name '{name}' was not added" + (f" (Windows said: {error})" if error else ""),
                 "join 'localhost' instead (same thing), or run setup again and click Yes. Or open "
                 "PowerShell with 'Run as administrator' and paste:\n          " + manual)


def setup_firewall(cfg: Config, rep: SetupReport) -> None:
    if os.name != "nt":
        return

    def rule_exists() -> bool:
        out = subprocess.run(["powershell", "-NoProfile", "-Command",
                              f"if (Get-NetFirewallRule -DisplayName '{FIREWALL_RULE}' -ErrorAction SilentlyContinue) {{ 'yes' }}"],
                             capture_output=True, text=True, stdin=subprocess.DEVNULL)
        return out.stdout.strip() == "yes"

    manual = (f'New-NetFirewallRule -DisplayName "{FIREWALL_RULE}" -Direction Inbound -Protocol TCP '
              f'-LocalPort {cfg.server_port} -Action Allow')
    error = ""
    if not rule_exists():
        print(f"  Opening port {cfg.server_port} in the Windows firewall so friends can reach your server.")
        error = run_as_admin(manual)
    if rule_exists():
        rep.ok(f"Firewall allows the server port ({cfg.server_port})")
    else:
        rep.fail("The firewall rule was not created" + (f" (Windows said: {error})" if error else ""),
                 "run setup again and click Yes when Windows asks. Or open PowerShell with "
                 "'Run as administrator' and paste:\n          " + manual)


def setup_shortcut(base_dir: str) -> None:
    if os.name != "nt":
        return
    target = os.path.join(base_dir, "play.bat")
    script = ("$s = (New-Object -ComObject WScript.Shell).CreateShortcut("
              "[Environment]::GetFolderPath('Desktop') + '\\MCSync.lnk'); "
              f"$s.TargetPath = '{target}'; $s.WorkingDirectory = '{base_dir}'; $s.Save()")
    subprocess.run(["powershell", "-NoProfile", "-Command", script], capture_output=True,
                   stdin=subprocess.DEVNULL)


def cmd_setup(path: str, code: str | None) -> int:
    print("=== mcsync setup ===\n")
    invite = setup_config(path, code)
    cfg = Config(path)
    rep = SetupReport()
    print("Checking what this PC needs...")
    refresh_path()
    setup_tailscale(rep)
    setup_lock(cfg, rep)
    setup_server_name(cfg, rep)
    if cfg.can_host:
        setup_java(rep)
        setup_rclone(cfg, invite, rep)
        setup_pack(cfg, rep)
        setup_firewall(cfg, rep)
    setup_shortcut(cfg.base_dir)
    print()
    if rep.problems:
        print(f"Almost there: {len(rep.problems)} thing(s) above still need fixing. "
              "Run setup.bat again afterwards.")
        return 1
    print("All set! To play: double-click MCSync on your desktop (or play.bat here),")
    print(f"then in Minecraft join the server '{connect_hint(cfg)}'. Keep the MCSync window open while you play.")
    print("Your Minecraft itself needs the same mods as the server.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Take turns hosting a Minecraft server.")
    parser.add_argument("command", nargs="?", default="play",
                        choices=["play", "status", "seed", "publish-pack", "force-release", "invite", "setup", "order"])
    parser.add_argument("arg", nargs="*", help="with invite: the friend's name; with setup: an invite code; "
                                               "with order: player names, first takes over first")
    parser.add_argument("--config", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "mcsync.json"))
    parser.add_argument("--force", action="store_true", help="with seed: overwrite an existing world")
    parser.add_argument("-m", "--message", default="Update modpack", help="with publish-pack: what changed")
    parser.add_argument("--priority", type=int, help="with invite: the friend's hosting order")
    args = parser.parse_args()
    if args.command == "setup":
        try:
            return cmd_setup(args.config, args.arg[0] if args.arg else None)
        except (KeyboardInterrupt, EOFError):
            print("\nSetup cancelled.")
            return 1
    cfg = Config(args.config)
    if args.command == "invite":
        if len(args.arg) != 1:
            sys.exit("Usage: python mcsync.py invite <friend's name> [--priority N]")
        return cmd_invite(cfg, args.arg[0], args.priority)
    if args.command == "order":
        try:
            return cmd_order(cfg, args.arg)
        except LockError as e:
            sys.exit(str(e))
    try:
        if args.command == "status":
            return cmd_status(cfg)
        if args.command == "seed":
            return cmd_seed(cfg, args.force)
        if args.command == "publish-pack":
            return cmd_publish(cfg, args.message)
        if args.command == "force-release":
            return cmd_force_release(cfg)
        return cmd_play(cfg)
    except (LockError, RuntimeError) as e:
        log(str(e))
        return 1


if __name__ == "__main__":
    sys.exit(main())
