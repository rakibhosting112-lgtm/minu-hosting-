import hashlib
import os
import sys
import shutil
import subprocess
import threading
import time
import re
import logging
import urllib.request
import urllib.error
import json
import psutil
import platform
import datetime
from typing import Dict, Optional

try:
    import resource
except ImportError:  # Windows has no POSIX resource limits
    resource = None
from json_db import db
import plans
from data_sandbox import resolve_python_entrypoint

# Set up logging for the manager
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("BotManager")

CGROUP_ROOT = "/sys/fs/cgroup"


def _read_sysfs(path: str) -> Optional[str]:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return handle.read().strip()
    except OSError:
        return None


def _cgroup_cpu_limit() -> Optional[float]:
    """CPU cores granted to this container, or None when there is no cgroup quota."""
    raw = _read_sysfs(os.path.join(CGROUP_ROOT, "cpu.max"))
    if raw:
        parts = raw.split()
        if len(parts) == 2 and parts[0] != "max":
            try:
                quota, period = float(parts[0]), float(parts[1])
                if quota > 0 and period > 0:
                    return quota / period
            except ValueError:
                pass

    quota_raw = _read_sysfs(os.path.join(CGROUP_ROOT, "cpu", "cpu.cfs_quota_us"))
    period_raw = _read_sysfs(os.path.join(CGROUP_ROOT, "cpu", "cpu.cfs_period_us"))
    if quota_raw and period_raw:
        try:
            quota, period = float(quota_raw), float(period_raw)
            if quota > 0 and period > 0:
                return quota / period
        except ValueError:
            pass
    return None


def _cgroup_memory_limit() -> Optional[int]:
    """Memory bytes granted to this container, or None when unlimited."""
    for path in (
        os.path.join(CGROUP_ROOT, "memory.max"),
        os.path.join(CGROUP_ROOT, "memory", "memory.limit_in_bytes"),
    ):
        raw = _read_sysfs(path)
        if not raw or raw == "max":
            continue
        try:
            value = int(raw)
        except ValueError:
            continue
        if 0 < value < (1 << 60):
            return value
    return None


def _cgroup_memory_used() -> Optional[int]:
    for path in (
        os.path.join(CGROUP_ROOT, "memory.current"),
        os.path.join(CGROUP_ROOT, "memory", "memory.usage_in_bytes"),
    ):
        raw = _read_sysfs(path)
        if raw:
            try:
                return int(raw)
            except ValueError:
                pass
    return None


class HostMetricsSampler(threading.Thread):
    """Samples CPU and memory of the machine this app runs on (cgroup aware)."""

    def __init__(self):
        super().__init__(daemon=True, name="host-metrics")
        self._lock = threading.Lock()
        self._snapshot: Dict[str, object] = {}
        psutil.cpu_percent(interval=None)  # prime the first reading

    @staticmethod
    def _cpu_model() -> str:
        try:
            with open("/proc/cpuinfo", "r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    if line.lower().startswith("model name"):
                        return line.split(":", 1)[1].strip()
        except OSError:
            pass
        return platform.processor() or "Unknown CPU"

    def _sample(self, interval: Optional[float] = None) -> Dict[str, object]:
        logical_cores = psutil.cpu_count(logical=True) or 1
        quota = _cgroup_cpu_limit()
        cpu_pct = psutil.cpu_percent(interval=interval)

        cores_available = quota if quota else float(logical_cores)
        if quota and quota < logical_cores:
            # psutil reports all visible cores; rescale to the quota this container may use.
            cpu_pct = cpu_pct * logical_cores / quota
        # A core-count change between two samples can push the delta past 100%.
        cpu_pct = min(100.0, max(0.0, cpu_pct))

        vm = psutil.virtual_memory()
        memory_limit = _cgroup_memory_limit()
        if memory_limit and memory_limit < vm.total:
            used = _cgroup_memory_used() or (vm.total - vm.available)
            total = memory_limit
            scope = "container"
        else:
            used = vm.total - vm.available
            total = vm.total
            scope = "host"

        try:
            disk = psutil.disk_usage(os.path.abspath("."))
            disk_total_gb = round(disk.total / (1024 ** 3), 1)
            disk_used_gb = round(disk.used / (1024 ** 3), 1)
            disk_usage = round(disk.percent, 1)
        except OSError:
            disk_total_gb = disk_used_gb = 0.0
            disk_usage = 0.0

        snapshot = {
            "cpu_usage": round(cpu_pct, 1),
            "cpu_cores": int(cores_available) if float(cores_available).is_integer() else round(cores_available, 2),
            "cpu_model": self._cpu_model(),
            "ram_usage": round(used / total * 100, 1) if total else 0.0,
            "ram_total_mb": round(total / (1024 * 1024)),
            "ram_used_mb": round(used / (1024 * 1024)),
            "disk_usage": disk_usage,
            "disk_total_gb": disk_total_gb,
            "disk_used_gb": disk_used_gb,
            "scope": scope,
        }
        with self._lock:
            self._snapshot = snapshot
        return snapshot

    def run(self):
        while True:
            try:
                self._sample()
            except Exception as exc:
                logger.warning(f"Host metrics sampling failed: {exc}")
            time.sleep(1.5)

    def get(self) -> Dict[str, object]:
        with self._lock:
            snapshot = dict(self._snapshot)
        if not snapshot:
            snapshot = self._sample(interval=0.2)
        return snapshot


_host_sampler: Optional[HostMetricsSampler] = None
_host_sampler_lock = threading.Lock()


def get_host_metrics() -> Dict[str, object]:
    global _host_sampler
    with _host_sampler_lock:
        if _host_sampler is None:
            _host_sampler = HostMetricsSampler()
            _host_sampler.start()
    return _host_sampler.get()

def verify_telegram_token(token: str) -> str:
    """Verifies a Telegram Bot Token against the official Telegram Bot API."""
    url = f"https://api.telegram.org/bot{token}/getMe"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "MinuBotHoster"})
        with urllib.request.urlopen(req, timeout=5) as response:
            res_data = json.loads(response.read().decode())
            if res_data.get("ok"):
                username = res_data["result"].get("username")
                return f"[TOKEN CHECK] SUCCESS: Token is VALID. Bot Username: @{username}"
    except urllib.error.HTTPError as he:
        if he.code == 401:
            return "[TOKEN CHECK] WARNING: Token is INVALID (401 Unauthorized). Please check your BOT_TOKEN."
    except Exception as e:
        return f"[TOKEN CHECK] INFO: Verification skipped/failed due to connection error: {str(e)}"
    return "[TOKEN CHECK] WARNING: Verification failed. The token may be incorrect."

def get_telegram_bot_info(token: str) -> Optional[dict]:
    """Fetches bot info (first_name, username) from Telegram Bot API using token."""
    url = f"https://api.telegram.org/bot{token}/getMe"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "MinuBotHoster"})
        with urllib.request.urlopen(req, timeout=5) as response:
            res_data = json.loads(response.read().decode())
            if res_data.get("ok"):
                return res_data["result"]
    except Exception as e:
        logger.info(f"Failed to fetch Telegram bot info: {e}")
    return None

def find_telegram_token_in_dir(bot_dir: str) -> Optional[str]:
    """Scans standard text/script files in the bot directory for a Telegram token."""
    # Matches typical telegram token format: 123456789:abcdef... (8-10 digit ID, then 35 character string)
    token_pattern = re.compile(r"\b(\d{8,10}:[a-zA-Z0-9_-]{35})\b")
    
    for root, dirs, files in os.walk(bot_dir):
        # Avoid traversing virtual environment or system folders
        dirs[:] = [d for d in dirs if d not in ['.git', '__pycache__', 'venv', '.env', '.idea', '.vscode']]
        for file in files:
            file_path = os.path.join(root, file)
            # Scan files with script extensions and .env configs
            if file.endswith(('.py', '.txt', '.env', '.json', '.cfg', '.ini', '.sh')):
                try:
                    with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
                        content = f.read()
                        match = token_pattern.search(content)
                        if match:
                            return match.group(1)
                except Exception:
                    pass
    return None

def _ram_capper(cap_bytes: int):
    """preexec hook that caps the child process address space at the package allowance."""

    def cap() -> None:
        resource.setrlimit(resource.RLIMIT_AS, (cap_bytes, cap_bytes))

    return cap


class BotManager:
    def __init__(self):
        # Maps bot_id -> subprocess.Popen
        self.processes: Dict[str, subprocess.Popen] = {}
        # Startup timestamps and consecutive fast-crash counts, used to stop restart loops
        self._started_at: Dict[str, float] = {}
        self._crash_counts: Dict[str, int] = {}
        # Last (timestamp, cpu_seconds) per bot, used to derive CPU percentages
        self._cpu_samples: Dict[str, tuple] = {}
        # Latest CPU% (of one core) per bot, published by the sampler thread
        self._cpu_usage: Dict[str, float] = {}
        self.lock = threading.Lock()
        
        # Ensure log directory exists
        os.makedirs("data/logs", exist_ok=True)

        threading.Thread(target=self._cpu_sampler_loop, daemon=True).start()
        os.makedirs("data/bots", exist_ok=True)

    def get_python_executable(self, bot_dir: str) -> str:
        """Get the path to the python executable in the bot's venv or fallback to system python."""
        if os.name == "nt": # Windows
            venv_python = os.path.join(bot_dir, "venv", "Scripts", "python.exe")
        else: # Linux/Mac
            venv_python = os.path.join(bot_dir, "venv", "bin", "python")

        if os.path.exists(venv_python):
            return venv_python
        return sys.executable # Fallback to current system python

    def get_pip_executable(self, bot_dir: str) -> str:
        """Get the path to the pip executable in the bot's venv or fallback to system pip."""
        if os.name == "nt": # Windows
            venv_pip = os.path.join(bot_dir, "venv", "Scripts", "pip.exe")
        else: # Linux/Mac
            venv_pip = os.path.join(bot_dir, "venv", "bin", "pip")

        if os.path.exists(venv_pip):
            return venv_pip
        return "pip"

    def start_bot(self, bot_id: str) -> bool:
        with self.lock:
            bot = db.get_bot(bot_id)
            if not bot:
                logger.error(f"Bot {bot_id} not found in database.")
                return False

            if bot.get("status") == "installing":
                log_path = os.path.join("data", "logs", f"{bot_id}.log")
                with open(log_path, "a", encoding="utf-8") as f:
                    f.write("\n[STARTUP ERROR] Dependencies are still installing. Wait for setup to finish, then start again.\n")
                return False

            # If already running
            if bot_id in self.processes:
                proc = self.processes[bot_id]
                if proc.poll() is None:
                    logger.info(f"Bot {bot_id} is already running.")
                    return True
                else:
                    # Clean up defunct process
                    del self.processes[bot_id]

            bot_dir = os.path.abspath(os.path.join("data", "bots", bot_id))
            entrypoint = bot.get("entrypoint", "bot.py")
            try:
                entrypoint, entrypoint_path = resolve_python_entrypoint(bot_dir, entrypoint)
            except ValueError:
                logger.error(f"Invalid/Unsafe entrypoint name: {entrypoint}")
                db.update_bot(bot_id, {"status": "error"})
                log_path = os.path.join("data", "logs", f"{bot_id}.log")
                with open(log_path, "a", encoding="utf-8") as f:
                    f.write(f"\n[STARTUP ERROR] Invalid or unsafe Python startup file: '{entrypoint}'.\n")
                return False

            if not os.path.isfile(entrypoint_path):
                logger.error(f"Entrypoint {entrypoint_path} does not exist.")
                db.update_bot(bot_id, {"status": "error"})
                log_path = os.path.join("data", "logs", f"{bot_id}.log")
                with open(log_path, "a", encoding="utf-8") as f:
                    f.write(f"\n[STARTUP ERROR] Python file '{entrypoint}' was not found in the bot project.\n")
                return False

            # An uploaded or edited requirements.txt is installed before the first run.
            if self.requirements_pending(bot_id):
                logger.info(f"requirements.txt changed for {bot_id}; installing before start.")
                self._install_requirements_then_start(bot_id)
                return True

            # Sandboxing: Change owner recursively to nobody on Linux/Docker
            # This allows the 'nobody' user to read/write files inside the bot's own folder
            is_linux = (os.name != "nt")
            is_root = False
            if is_linux:
                try:
                    is_root = (os.getuid() == 0)
                except Exception:
                    pass

            if is_linux and is_root:
                try:
                    # chown and chmod the bot directory and files to nobody for sandboxed execution
                    shutil.chown(bot_dir, user="nobody", group="nogroup")
                    os.chmod(bot_dir, 0o700)
                    for root, dirs, files in os.walk(bot_dir):
                        for d in dirs:
                            path = os.path.join(root, d)
                            shutil.chown(path, user="nobody", group="nogroup")
                            os.chmod(path, 0o700)
                        for f in files:
                            path = os.path.join(root, f)
                            shutil.chown(path, user="nobody", group="nogroup")
                            # Files in venv bin/Scripts folders or shell scripts need execute permissions (0o700)
                            parts = path.replace("\\", "/").split("/")
                            if "bin" in parts or "Scripts" in parts or f.endswith(".sh"):
                                os.chmod(path, 0o700)
                            else:
                                os.chmod(path, 0o600)
                    logger.info(f"Chowned and secured bot folder {bot_id} to nobody:nogroup (700/600/700-exec).")
                except Exception as ex:
                    logger.warning(f"Sandboxing owner/permission adjustment failed: {str(ex)}. Proceeding anyway.")

            python_exe = self.get_python_executable(bot_dir)
            
            # Setup environment variables
            env = os.environ.copy()
            # Python normally block-buffers stdout when connected to a pipe. Disable
            # that buffering so the dashboard console receives prints and tracebacks
            # as the bot emits them, rather than only when its buffer fills/exits.
            env["PYTHONUNBUFFERED"] = "1"
            # Inject bot specific env vars
            token_to_verify = None
            for k, v in bot.get("env_vars", {}).items():
                env[k] = v
                if "TOKEN" in k.upper():
                    token_to_verify = v
            
            # If not found in env vars, scan the directory files for a token
            if not token_to_verify:
                token_to_verify = find_telegram_token_in_dir(bot_dir)

            log_path = os.path.join("data", "logs", f"{bot_id}.log")
            
            # Start process
            try:
                # Verify token if present
                token_check_msg = ""
                if token_to_verify:
                    bot_info = get_telegram_bot_info(token_to_verify)
                    if bot_info:
                        bot_username = bot_info.get("username")
                        bot_telegram_name = bot_info.get("first_name")
                        token_check_msg = f"[TOKEN CHECK] SUCCESS: Token is VALID. Bot Username: @{bot_username}"
                        db.update_bot(bot_id, {
                            "bot_username": bot_username,
                            "bot_telegram_name": bot_telegram_name
                        })
                    else:
                        token_check_msg = verify_telegram_token(token_to_verify)

                with open(log_path, "a", encoding="utf-8") as f:
                    f.write(f"\n--- Starting Bot: {bot['name']} ({datetime_now_str()}) ---\n")
                    if token_check_msg:
                        f.write(token_check_msg + "\n")
                    f.flush()

                # Cap the bot to the RAM allowance of its owner's package.
                limits = self.plan_limits_for_owner(bot.get("owner", ""))
                ram_allowance = limits.get("ram_mb")
                preexec_fn = None
                if ram_allowance and is_linux and resource is not None:
                    cap_bytes = int(ram_allowance) * 1024 * 1024 + 256 * 1024 * 1024
                    preexec_fn = _ram_capper(cap_bytes)

                    with open(log_path, "a", encoding="utf-8") as f:
                        f.write(f"[MANAGER] Memory limit: {ram_allowance} MB ({limits.get('plan_name') or 'package'}).\n")
                        f.flush()

                # Build popen args
                popen_kwargs = {
                    "cwd": bot_dir,
                    "env": env,
                    "stdout": subprocess.PIPE,
                    "stderr": subprocess.STDOUT,
                    "stdin": subprocess.PIPE,
                    "text": True,
                    "bufsize": 1
                }

                if preexec_fn is not None:
                    popen_kwargs["preexec_fn"] = preexec_fn
                
                # Sandboxing: On Linux running as root, spawn subprocess as unprivileged 'nobody' user
                if is_linux and is_root:
                    popen_kwargs["user"] = "nobody"

                proc = subprocess.Popen(
                    [python_exe, "-u", entrypoint],
                    **popen_kwargs
                )
                self.processes[bot_id] = proc
                self._started_at[bot_id] = time.time()
                db.update_bot(bot_id, {"status": "running", "last_started": datetime.datetime.now().isoformat()})
                
                # Start background log streaming & rotation thread
                threading.Thread(target=self._stream_and_rotate_logs, args=(proc, bot_id, log_path), daemon=True).start()
                
                logger.info(f"Successfully started bot {bot_id}")
                return True
            except Exception as e:
                logger.error(f"Failed to start bot {bot_id}: {str(e)}")
                db.update_bot(bot_id, {"status": "error"})
                with open(log_path, "a", encoding="utf-8") as f:
                    f.write(f"\n[MANAGER ERROR] Failed to spawn bot process: {str(e)}\n")
                return False

    def _stream_and_rotate_logs(self, proc: subprocess.Popen, bot_id: str, log_path: str):
        """Asynchronously streams stdout/stderr from a process to the log file with 5MB rotation."""
        try:
            for line in iter(proc.stdout.readline, ''):
                try:
                    # Keep log files bounded while preserving their most recent output.
                    if os.path.exists(log_path) and os.path.getsize(log_path) > 5 * 1024 * 1024:
                        with open(log_path, "r", encoding="utf-8", errors="ignore") as f:
                            lines = f.readlines()
                        with open(log_path, "w", encoding="utf-8") as f:
                            f.write(f"--- Log file truncated (exceeded 5MB limit) at {datetime_now_str()} ---\n")
                            f.writelines(lines[-1000:])

                    with open(log_path, "a", encoding="utf-8") as f:
                        f.write(line)
                        f.flush()
                except Exception:
                    logger.exception("Failed to write live output for bot %s", bot_id)
        finally:
            if proc.stdout:
                proc.stdout.close()

    def stop_bot(self, bot_id: str) -> bool:
        with self.lock:
            bot = db.get_bot(bot_id)
            if not bot:
                return False

            db.update_bot(bot_id, {"status": "stopped"})

            if bot_id in self.processes:
                proc = self.processes[bot_id]
                try:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
                except Exception as e:
                    logger.error(f"Error terminating bot {bot_id}: {str(e)}")
                finally:
                    del self.processes[bot_id]
                    self._cpu_usage.pop(bot_id, None)

            # Write termination log
            log_path = os.path.join("data", "logs", f"{bot_id}.log")
            try:
                with open(log_path, "a", encoding="utf-8") as f:
                    f.write(f"\n--- Bot Stopped ({datetime_now_str()}) ---\n")
            except Exception:
                pass
                
            logger.info(f"Stopped bot {bot_id}")
            return True

    def send_command(self, bot_id: str, command: str) -> bool:
        """Write a console command to the running bot's stdin and echo it in the log."""
        proc = self.processes.get(bot_id)
        if not proc or proc.poll() is not None or proc.stdin is None:
            return False
        try:
            proc.stdin.write(command + "\n")
            proc.stdin.flush()
            log_path = os.path.join("data", "logs", f"{bot_id}.log")
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(f"> {command}\n")
            return True
        except Exception as e:
            logger.error(f"Failed to send command to {bot_id}: {str(e)}")
            return False

    def restart_bot(self, bot_id: str) -> bool:
        self.stop_bot(bot_id)
        return self.start_bot(bot_id)

    def get_host_metrics(self) -> dict:
        """CPU/memory of the machine this app runs on (container aware)."""
        return get_host_metrics()

    def plan_limits_for_owner(self, owner: str) -> dict:
        """CPU/RAM/disk allowance the owner's packages grant (None means unlimited)."""
        user = db.get_user(owner) or {}
        if user.get("role") == "admin":
            return {"plan_name": "Administrator", "cpu_cores": None, "ram_mb": None, "disk_mb": None}

        totals = plans.totals(user)
        if not totals["is_active"]:
            return {"plan_name": None, "cpu_cores": None, "ram_mb": None, "disk_mb": None}

        return {
            "plan_name": " + ".join(sub["name"] for sub in totals["subscriptions"]),
            "cpu_cores": totals["cpu_cores"] or None,
            "ram_mb": totals["ram_mb"] or None,
            "disk_mb": totals["disk_mb"] or None,
        }

    def _process_tree(self, bot_id: str):
        """Live process tree of a bot, or an empty list when it is not running."""
        proc = self.processes.get(bot_id)
        if not proc or proc.poll() is not None:
            return []
        try:
            root = psutil.Process(proc.pid)
        except psutil.Error:
            return []
        try:
            return [root] + root.children(recursive=True)
        except psutil.Error:
            return [root]

    def _cpu_sampler_loop(self, interval: float = 2.0):
        """Measures every running bot on one fixed window so all callers agree."""
        while True:
            time.sleep(interval)
            try:
                for bot_id in list(self.processes.keys()):
                    processes = self._process_tree(bot_id)
                    if not processes:
                        self._cpu_usage.pop(bot_id, None)
                        self._cpu_samples.pop(bot_id, None)
                        continue
                    self._cpu_usage[bot_id] = self._sample_cpu_percent(bot_id, processes)
            except Exception:
                logger.exception("Bot CPU sampler failed")

    def _sample_cpu_percent(self, bot_id: str, processes) -> float:
        """CPU% of one core for a bot, measured from cpu_times deltas.

        Only the sampler thread calls this: polling cpu_percent() from several
        endpoints would reset each other's measurement window.
        """
        total_seconds = 0.0
        for process in processes:
            try:
                times = process.cpu_times()
                total_seconds += times.user + times.system
            except psutil.Error:
                continue

        now = time.time()
        previous = self._cpu_samples.get(bot_id)
        self._cpu_samples[bot_id] = (now, total_seconds)
        if not previous:
            return 0.0
        elapsed = now - previous[0]
        if elapsed <= 0:
            return 0.0
        return max(0.0, (total_seconds - previous[1]) / elapsed * 100)

    def get_user_usage(self, username: str) -> dict:
        """CPU cores and RAM used by a user's running bots, against their package."""
        limits = self.plan_limits_for_owner(username)
        cpu_cores_used = 0.0
        ram_mb_used = 0.0
        running = 0

        for bot in db.get_user_bots(username):
            processes = self._process_tree(bot["id"])
            if not processes:
                continue
            running += 1
            cpu_cores_used += self._cpu_usage.get(bot["id"], 0.0) / 100
            for process in processes:
                try:
                    ram_mb_used += process.memory_info().rss / (1024 * 1024)
                except psutil.Error:
                    continue

        cpu_limit = limits["cpu_cores"]
        ram_limit = limits["ram_mb"]
        return {
            "running_bots": running,
            "cpu_cores_used": round(cpu_cores_used, 2),
            "ram_used_mb": round(ram_mb_used, 1),
            "cpu_cores_limit": cpu_limit,
            "ram_limit_mb": ram_limit,
            "disk_limit_mb": limits["disk_mb"],
            "plan_name": limits["plan_name"],
            "cpu_usage": round(min(100.0, cpu_cores_used / cpu_limit * 100), 1) if cpu_limit else 0.0,
            "ram_usage": round(min(100.0, ram_mb_used / ram_limit * 100), 1) if ram_limit else 0.0,
        }

    def get_bot_metrics(self, bot_id: str) -> dict:
        """Returns CPU, RAM, and uptime metrics for a running bot process."""
        limits = self.plan_limits_for_owner((db.get_bot(bot_id) or {}).get("owner", ""))
        allowance = {
            "ram_limit_mb": limits["ram_mb"],
            "cpu_limit_cores": limits["cpu_cores"],
            "plan_name": limits["plan_name"],
        }

        processes = self._process_tree(bot_id)
        if not processes:
            return {"running": False, "cpu": 0.0, "ram": 0.0, "uptime": 0, **allowance}

        try:
            create_time = processes[0].create_time()
            uptime_sec = int(datetime.datetime.now().timestamp() - create_time)

            ram_bytes = 0
            for process in processes:
                try:
                    with process.oneshot():
                        ram_bytes += process.memory_info().rss
                except psutil.Error:
                    # A child may exit between enumeration and sampling.
                    continue

            return {
                "running": True,
                "cpu": round(self._cpu_usage.get(bot_id, 0.0), 1),
                "ram": round(ram_bytes / (1024 * 1024), 2),
                "uptime": uptime_sec,
                **allowance,
            }
        except Exception:
            return {"running": False, "cpu": 0.0, "ram": 0.0, "uptime": 0, **allowance}

    def requirements_signature(self, bot_dir: str):
        """sha256 of requirements.txt, or None when the bot has no requirements file."""
        path = os.path.join(bot_dir, "requirements.txt")
        if not os.path.isfile(path):
            return None
        digest = hashlib.sha256()
        with open(path, "rb") as req_file:
            for chunk in iter(lambda: req_file.read(65536), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def requirements_pending(self, bot_id: str) -> bool:
        """True when requirements.txt exists and differs from the last successful install."""
        bot_dir = os.path.abspath(os.path.join("data", "bots", bot_id))
        signature = self.requirements_signature(bot_dir)
        if signature is None:
            return False
        bot = db.get_bot(bot_id) or {}
        return bot.get("requirements_hash") != signature

    def _ensure_venv(self, bot_dir: str, log_file):
        venv_dir = os.path.join(bot_dir, "venv")
        if os.path.exists(venv_dir):
            log_file.write("Virtual environment already exists.\n")
            log_file.flush()
            return

        proc = subprocess.Popen(
            [sys.executable, "-m", "venv", "venv"],
            cwd=bot_dir,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1
        )
        for line in iter(proc.stdout.readline, ''):
            log_file.write(line)
            log_file.flush()
        proc.wait()
        if proc.returncode != 0:
            raise Exception(f"Venv creation failed with code {proc.returncode}")
        log_file.write("Virtual environment created successfully.\n")
        log_file.flush()

    def _pip_install_requirements(self, bot_dir: str, log_file):
        self._ensure_venv(bot_dir, log_file)
        log_file.write("Found requirements.txt, installing packages...\n")
        log_file.flush()

        pip_exe = self.get_pip_executable(bot_dir)
        proc = subprocess.Popen(
            [pip_exe, "install", "-r", "requirements.txt"],
            cwd=bot_dir,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1
        )
        for line in iter(proc.stdout.readline, ''):
            log_file.write(line)
            log_file.flush()
        proc.wait()
        if proc.returncode != 0:
            raise Exception(f"Pip install failed with code {proc.returncode}")
        log_file.write("Dependencies installed successfully.\n")
        log_file.flush()

    def create_venv_and_install_requirements(self, bot_id: str):
        """Runs in background thread to build venv and install packages."""
        bot_dir = os.path.abspath(os.path.join("data", "bots", bot_id))
        log_path = os.path.join("data", "logs", f"{bot_id}.log")

        def task():
            db.update_bot(bot_id, {"status": "installing"})
            try:
                with open(log_path, "a", encoding="utf-8") as log_file:
                    log_file.write(f"\n--- Creating Virtual Environment ({datetime_now_str()}) ---\n")
                    log_file.flush()

                    self._ensure_venv(bot_dir, log_file)
                    signature = self.requirements_signature(bot_dir)
                    if signature is None:
                        log_file.write("No requirements.txt found. Skipping pip install.\n")
                    else:
                        self._pip_install_requirements(bot_dir, log_file)
                        db.update_bot(bot_id, {"requirements_hash": signature})
                    log_file.flush()

                db.update_bot(bot_id, {"status": "stopped"})
                logger.info(f"Venv and installation completed for bot {bot_id}")
            except Exception as e:
                logger.error(f"Failed to setup environment for bot {bot_id}: {str(e)}")
                db.update_bot(bot_id, {"status": "error"})
                try:
                    with open(log_path, "a", encoding="utf-8") as log_file:
                        log_file.write(f"\n[ENV SETUP ERROR] Failed: {str(e)}\n")
                except Exception:
                    pass

        threading.Thread(target=task, daemon=True).start()

    def _install_requirements_then_start(self, bot_id: str):
        """Install a changed requirements.txt in the background, then start the bot."""
        bot_dir = os.path.abspath(os.path.join("data", "bots", bot_id))
        log_path = os.path.join("data", "logs", f"{bot_id}.log")

        def task():
            db.update_bot(bot_id, {"status": "installing"})
            try:
                with open(log_path, "a", encoding="utf-8") as log_file:
                    log_file.write(f"\n--- Installing requirements.txt before start ({datetime_now_str()}) ---\n")
                    log_file.flush()
                    signature = self.requirements_signature(bot_dir)
                    self._pip_install_requirements(bot_dir, log_file)
                    db.update_bot(bot_id, {"requirements_hash": signature})
                    log_file.write("[MANAGER] Dependencies ready. Starting the bot.\n")
                    log_file.flush()
                db.update_bot(bot_id, {"status": "stopped"})
            except Exception as e:
                logger.error(f"Auto-install of requirements failed for {bot_id}: {str(e)}")
                db.update_bot(bot_id, {"status": "error"})
                try:
                    with open(log_path, "a", encoding="utf-8") as log_file:
                        log_file.write(f"\n[REQUIREMENTS ERROR] Auto-install failed: {str(e)}\n")
                except Exception:
                    pass
                return

            if self.requirements_pending(bot_id):
                logger.error(f"requirements.txt still pending for {bot_id}; not auto-starting.")
                db.update_bot(bot_id, {"status": "error"})
                return
            self.start_bot(bot_id)

        threading.Thread(target=task, daemon=True).start()

    def install_single_module(self, bot_id: str, module_name: str):
        """Install a single python module/package in the bot's venv."""
        bot_dir = os.path.abspath(os.path.join("data", "bots", bot_id))
        log_path = os.path.join("data", "logs", f"{bot_id}.log")

        def task():
            db.update_bot(bot_id, {"status": "installing"})
            try:
                with open(log_path, "a", encoding="utf-8") as log_file:
                    log_file.write(f"\n--- Installing module: {module_name} ({datetime_now_str()}) ---\n")
                    log_file.flush()

                    pip_exe = self.get_pip_executable(bot_dir)
                    proc = subprocess.Popen(
                        [pip_exe, "install", module_name],
                        cwd=bot_dir,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        text=True,
                        bufsize=1
                    )
                    for line in iter(proc.stdout.readline, ''):
                        log_file.write(line)
                        log_file.flush()
                    proc.wait()
                    if proc.returncode != 0:
                        raise Exception(f"Pip install failed with code {proc.returncode}")
                    log_file.write(f"Module '{module_name}' installed successfully.\n")
                    log_file.flush()

                db.update_bot(bot_id, {"status": "stopped"})
                logger.info(f"Installed module {module_name} for bot {bot_id}")
            except Exception as e:
                logger.error(f"Failed to install module {module_name} for bot {bot_id}: {str(e)}")
                db.update_bot(bot_id, {"status": "error"})
                try:
                    with open(log_path, "a", encoding="utf-8") as log_file:
                        log_file.write(f"\n[PIP INSTALL ERROR] Failed to install {module_name}: {str(e)}\n")
                except Exception:
                    pass

        threading.Thread(target=task, daemon=True).start()

    def delete_bot_files(self, bot_id: str):
        """Stop bot and delete all associated files and logs."""
        self.stop_bot(bot_id)
        
        bot_dir = os.path.join("data", "bots", bot_id)
        if os.path.exists(bot_dir):
            try:
                shutil.rmtree(bot_dir)
            except Exception as e:
                logger.error(f"Failed to delete bot folder {bot_dir}: {str(e)}")

        log_file = os.path.join("data", "logs", f"{bot_id}.log")
        if os.path.exists(log_file):
            try:
                os.remove(log_file)
            except Exception as e:
                logger.error(f"Failed to delete bot log {log_file}: {str(e)}")

    def read_bot_logs(self, bot_id: str, limit: int = 200) -> str:
        """Read the last N lines of bot logs."""
        log_path = os.path.join("data", "logs", f"{bot_id}.log")
        if not os.path.exists(log_path):
            return "No logs available yet."

        try:
            with open(log_path, "r", encoding="utf-8", errors="ignore") as f:
                lines = f.readlines()
                return "".join(lines[-limit:])
        except Exception as e:
            return f"Error reading logs: {str(e)}"

    def monitor_processes(self):
        """Checks if running processes exited, handles auto-restart, and updates status."""
        with self.lock:
            for bot_id in list(self.processes.keys()):
                proc = self.processes[bot_id]
                exit_code = proc.poll()
                if exit_code is not None:
                    # Process exited!
                    logger.info(f"Bot {bot_id} exited with code {exit_code}")
                    del self.processes[bot_id]
                    self._cpu_usage.pop(bot_id, None)

                    uptime = time.time() - self._started_at.pop(bot_id, time.time())
                    # Dying seconds after start means a crash, not a normal restart.
                    if uptime < 10:
                        self._crash_counts[bot_id] = self._crash_counts.get(bot_id, 0) + 1
                    else:
                        self._crash_counts[bot_id] = 0
                    crash_loop = self._crash_counts.get(bot_id, 0) >= 5

                    bot = db.get_bot(bot_id)
                    if bot:
                        if bot.get("auto_restart") and bot.get("status") == "running" and not crash_loop:
                            # Restart it!
                            logger.info(f"Auto-restarting bot {bot_id}...")
                            threading.Thread(target=self.start_bot, args=(bot_id,), daemon=True).start()
                        else:
                            # Set status to stopped if normal stop, or error if crash
                            status = "stopped" if exit_code == 0 else "error"
                            db.update_bot(bot_id, {"status": status})
                            log_path = os.path.join("data", "logs", f"{bot_id}.log")
                            try:
                                with open(log_path, "a", encoding="utf-8") as f:
                                    f.write(f"\n[MANAGER] Bot process exited with code {exit_code}.\n")
                                    if crash_loop:
                                        f.write("[MANAGER] Auto-restart stopped after 5 quick crashes. "
                                                "Check the log above (missing package or memory limit).\n")
                            except Exception:
                                pass

    def restore_active_bots(self):
        """Restores bots marked as running when the system restarts."""
        bots = db.get_all_bots()
        for bot in bots:
            if bot.get("status") == "running":
                logger.info(f"Restoring active bot on boot: {bot['name']} ({bot['id']})")
                # Check if it has venv, if not build it first, else start it.
                bot_dir = os.path.join("data", "bots", bot["id"])
                venv_dir = os.path.join(bot_dir, "venv")
                if not os.path.exists(venv_dir):
                    self.create_venv_and_install_requirements(bot["id"])
                else:
                    self.start_bot(bot["id"])

def datetime_now_str() -> str:
    import datetime
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

# Global process manager
manager = BotManager()
