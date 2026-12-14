"""状态目录单实例文件锁、孤儿隧道进程定向回收与休眠唤醒 2s 自愈看门狗模块。"""

from __future__ import annotations
import sys
from typing import Any

import atexit
import fcntl
import json
import logging
import os
import re
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable

from .network_provisioner import detect_sleep_wake_clock_jump, probe_http_health_no_proxy

logger = logging.getLogger("mac_hybrid_mcp.network")

class StateDirInstanceLock:
    """Exclusive non-blocking flock per `state_dir` so two HTTP instances never fight over the same tunnel/state."""

    def __init__(self, state_dir: Path) -> None:
        self.state_dir = state_dir.expanduser().resolve()
        self.lock_path = self.state_dir / ".http_server.lock"
        self._fp: Any = None

    def acquire(self) -> None:
        if self._fp is not None:
            return
        self.state_dir.mkdir(parents=True, exist_ok=True)
        fp = self.lock_path.open("a+", encoding="utf-8")
        try:
            fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            fp.close()
            raise RuntimeError(
                f"状态目录 {self.state_dir} 已有正在运行的 mac-hybrid-mcp HTTP 服务实例（锁文件：{self.lock_path}）"
            ) from exc
        fp.seek(0)
        fp.truncate()
        fp.write(json.dumps({"pid": os.getpid(), "started_at": time.time()}) + "\n")
        fp.flush()
        self._fp = fp

    def close(self) -> None:
        fp = self._fp
        self._fp = None
        if fp is not None:
            try:
                fcntl.flock(fp.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                fp.close()
            except OSError:
                pass


def reap_stale_owned_tunnels(state_dir: Path | None) -> list[int]:
    """Reap orphaned tunnel child processes strictly verified to belong to `state_dir` with dead parent (`PPID == 1`)."""
    if state_dir is None:
        return []
    st_dir = state_dir.expanduser().resolve()
    meta_file = st_dir / ".tunnel_instance.json"
    iso_cfg_str = str((st_dir / "isolated-cloudflared.yml").resolve())
    recorded_child = 0
    recorded_owner = 0
    if meta_file.is_file():
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
            recorded_child = int(meta.get("child_pid") or 0)
            recorded_owner = int(meta.get("owner_pid") or 0)
        except Exception:
            pass

    owner_alive = False
    if recorded_owner > 1 and recorded_owner != os.getpid():
        try:
            os.kill(recorded_owner, 0)
            owner_alive = True
        except OSError:
            owner_alive = False
    if owner_alive:
        return []

    reaped: list[int] = []
    try:
        ps_out = subprocess.check_output(["ps", "-axo", "pid=,ppid=,command="], text=True, timeout=3.0)
    except Exception:
        ps_out = ""

    for ln in ps_out.splitlines():
        parts = ln.strip().split(None, 2)
        if len(parts) < 3:
            continue
        try:
            pid_i, ppid_i = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        cmd_s = parts[2].strip()
        exe_name = Path(cmd_s.split(None, 1)[0]).name.lower() if cmd_s else ""
        if exe_name not in ("cloudflared", "ngrok", "tailscale"):
            continue
        is_our_orphan = (ppid_i == 1) and (
            (iso_cfg_str in cmd_s)
            or (recorded_child > 1 and pid_i == recorded_child)
        )
        if is_our_orphan:
            try:
                os.kill(pid_i, signal.SIGTERM)
                reaped.append(pid_i)
            except OSError:
                pass

    if reaped:
        time.sleep(0.35)
        for pid_i in reaped:
            try:
                os.kill(pid_i, 0)
                os.kill(pid_i, signal.SIGKILL)
            except OSError:
                pass
    try:
        meta_file.unlink(missing_ok=True)
    except OSError:
        pass
    return reaped


class ManagedTunnelProcess:
    """托管运行中的隧道子进程（Watchdog v1.7.1）：
    - 进程崩溃检测与指数退避重连；
    - 半开假死黑洞端到端 `/health` 探活自愈；
    - Mac 开盖唤醒 2 秒极速探活自愈（`notify_system_wake` + 墙钟跳变自动识别，单次失败即刻热重连，消灭 90s 真空窗）；
    - `quick` 临时隧道重连后动态捕获新 `trycloudflare.com` 域名并回调刷新菜单栏与配置。
    """

    def __init__(
        self,
        provider: str,
        public_url: str,
        process: subprocess.Popen | None,
        restart_cmd: list[str] | None = None,
        restart_env: dict[str, str] | None = None,
        check_interval_sec: float = 8.0,
        local_health_url: str = "",
        probe_interval_sec: float = 45.0,
        max_blackhole_failures: int = 2,
        probe_fn: Callable[[str, float], bool] | None = None,
        on_public_url_changed: Callable[[str], None] | None = None,
        capture_dynamic_url_pattern: re.Pattern[str] | None = None,
        rebuild_cmd_fn: Callable[[], tuple[list[str], dict[str, str]]] | None = None,
        state_dir: Path | None = None,
    ):
        self.provider = provider
        self.public_url = public_url.rstrip("/")
        self.process = process
        self.state_dir = state_dir.expanduser().resolve() if state_dir is not None else None
        self.restart_cmd = restart_cmd
        self.restart_env = restart_env
        self.check_interval_sec = max(0.02, float(check_interval_sec))
        self.local_health_url = str(local_health_url or "").strip()
        self.probe_interval_sec = max(0.05, float(probe_interval_sec))
        self.max_blackhole_failures = max(1, int(max_blackhole_failures))
        self._probe_fn: Callable[[str, float], bool] = probe_fn or probe_http_health_no_proxy
        self.on_public_url_changed = on_public_url_changed
        self._dynamic_url_re = capture_dynamic_url_pattern
        self.rebuild_cmd_fn = rebuild_cmd_fn

        self.restart_count = 0
        self.blackhole_heal_count = 0
        self.wake_heal_count = 0
        self.consecutive_probe_failures = 0
        self._last_probe_mono = time.monotonic()
        self._last_loop_wall = time.time()
        self._lock = threading.Lock()
        self._stopped = threading.Event()
        self._wake_signal = threading.Event()
        self._write_instance_record(self.process)
        atexit.register(self.stop)
        if self.restart_cmd:
            threading.Thread(target=self._watchdog_loop, name=f"mcp-tunnel-watchdog-{self.provider}", daemon=True).start()

    def _write_instance_record(self, proc: subprocess.Popen | None) -> None:
        if self.state_dir is None or proc is None or proc.poll() is not None:
            return
        try:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            rec_p = self.state_dir / ".tunnel_instance.json"
            rec_p.write_text(
                json.dumps(
                    {
                        "owner_pid": os.getpid(),
                        "child_pid": int(proc.pid),
                        "provider": self.provider,
                        "started_at": time.time(),
                    }
                ),
                encoding="utf-8",
            )
            rec_p.chmod(0o600)
        except OSError:
            pass

    def _clear_instance_record(self, proc: subprocess.Popen | None) -> None:
        if self.state_dir is None:
            return
        rec_p = self.state_dir / ".tunnel_instance.json"
        if not rec_p.is_file():
            return
        try:
            data = json.loads(rec_p.read_text(encoding="utf-8"))
            if data.get("owner_pid") == os.getpid() or (proc is not None and data.get("child_pid") == proc.pid):
                rec_p.unlink(missing_ok=True)
        except Exception:
            try:
                rec_p.unlink(missing_ok=True)
            except OSError:
                pass


    @staticmethod
    def _terminate_proc_quietly(proc: subprocess.Popen | None) -> None:
        if proc is None or proc.poll() is not None:
            return
        try:
            proc.terminate()
            proc.wait(timeout=2.5)
        except Exception:
            try:
                proc.kill()
                proc.wait(timeout=1.0)
            except Exception:
                pass

    def _spawn_replacement_locked(self) -> bool:
        if not self.restart_cmd or self._stopped.is_set():
            return False
        self._terminate_proc_quietly(self.process)
        if self.rebuild_cmd_fn is not None:
            try:
                rebuilt_cmd, rebuilt_env = self.rebuild_cmd_fn()
                if rebuilt_cmd:
                    self.restart_cmd = rebuilt_cmd
                    self.restart_env = rebuilt_env
            except Exception as e:
                logger.debug("动态刷新隧道启动参数失败，继续沿用上次配置：%s", e)
        if self._dynamic_url_re is not None:
            proc = subprocess.Popen(
                self.restart_cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                env=self.restart_env,
            )
            self.process = proc
            pat = self._dynamic_url_re

            def _watch_new_url() -> None:
                if proc.stdout is None:
                    return
                for line in proc.stdout:
                    m = pat.search(line)
                    if m:
                        new_u = m.group(0).rstrip("/")
                        if new_u and new_u != self.public_url:
                            self.public_url = new_u
                            cb = self.on_public_url_changed
                            if cb is not None:
                                try:
                                    cb(new_u)
                                except Exception:
                                    pass

            threading.Thread(target=_watch_new_url, name="mcp-dynamic-url-sync", daemon=True).start()
        else:
            self.process = subprocess.Popen(
                self.restart_cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=self.restart_env,
            )
        self._write_instance_record(self.process)
        self.restart_count += 1
        self.consecutive_probe_failures = 0
        self._last_probe_mono = time.monotonic()
        return True

    def trigger_immediate_reconnect(self) -> bool:
        """供菜单栏『重连公网隧道』或系统唤醒强制自愈调用的线程安全热重连入口。"""
        with self._lock:
            return self._spawn_replacement_locked()

    def notify_system_wake(self, immediate_probe: bool = True) -> str:
        """系统从合盖睡眠唤醒时立即执行一次快速公网回环探活，若僵尸隧道已断流则单次立判热重连（<2s 恢复）。"""
        if self._stopped.is_set() or not self.restart_cmd:
            return "disabled"
        if not immediate_probe:
            self._wake_signal.set()
            return "scheduled"
        outcome = self.evaluate_end_to_end_health(single_failure_heal=True, probe_timeout_sec=2.0)
        if outcome == "healed_blackhole":
            self.wake_heal_count += 1
            return "healed_on_wake"
        return outcome

    def evaluate_end_to_end_health(self, single_failure_heal: bool = False, probe_timeout_sec: float = 3.8) -> str:
        if self._stopped.is_set() or not self.restart_cmd or not self.local_health_url:
            return "disabled"
        if not self.public_url.startswith(("https://", "http://")):
            return "disabled"

        if not self._probe_fn(self.local_health_url, 1.5):
            with self._lock:
                self.consecutive_probe_failures = 0
            return "local_not_ready"

        pub_health = f"{self.public_url}/health"
        if self._probe_fn(pub_health, probe_timeout_sec):
            with self._lock:
                self.consecutive_probe_failures = 0
            return "healthy"

        needed_failures = 1 if single_failure_heal else self.max_blackhole_failures
        with self._lock:
            self.consecutive_probe_failures += 1
            if self.consecutive_probe_failures < needed_failures:
                return "probe_failed"
            logger.warning(
                "检测到公网隧道 (%s) 半开假死黑洞（本地正常，公网 %s 连续 %d 次无响应），正在热重启自愈...",
                self.provider,
                pub_health,
                self.consecutive_probe_failures,
            )
            try:
                if self._spawn_replacement_locked():
                    self.blackhole_heal_count += 1
                    logger.info(
                        "公网隧道 (%s) 假死黑洞热重启完成 (累计黑洞自愈 %d 次)",
                        self.provider,
                        self.blackhole_heal_count,
                    )
                    return "healed_blackhole"
            except Exception as e:
                logger.error("公网隧道假死自愈重启失败：%s", e)
            return "probe_failed"

    def _watchdog_loop(self) -> None:
        backoff = 2.0
        self._last_loop_wall = time.time()
        while not self._stopped.is_set():
            woke_by_signal = self._wake_signal.wait(timeout=self.check_interval_sec)
            if self._stopped.is_set():
                break
            if woke_by_signal:
                self._wake_signal.clear()

            now_wall = time.time()
            wall_delta = now_wall - self._last_loop_wall
            self._last_loop_wall = now_wall
            just_woke_from_sleep = woke_by_signal or detect_sleep_wake_clock_jump(wall_delta, self.check_interval_sec)

            proc = self.process
            if proc is not None and proc.poll() is not None and not self._stopped.is_set():
                rc = proc.returncode
                print(f"隧道子进程 ({self.provider}) 异常退出 (code={rc})，将在 {backoff:.1f}s 后自动重连...", file=sys.stderr)
                logger.warning("隧道子进程 (%s) 异常退出 (code=%s)，将在 %.1fs 后自动重连...", self.provider, rc, backoff)
                if self._stopped.wait(timeout=backoff):
                    break
                self._last_loop_wall = time.time()
                try:
                    with self._lock:
                        if self._spawn_replacement_locked():
                            backoff = min(15.0, backoff * 1.5)
                            logger.info("隧道子进程 (%s) 已自动恢复重连 (第 %d 次)", self.provider, self.restart_count)
                except Exception as e:
                    logger.error("隧道重连失败：%s", e)
                continue

            if just_woke_from_sleep and self.local_health_url:
                if self._stopped.wait(timeout=1.2):
                    break
                self._last_loop_wall = time.time()
                outcome = self.notify_system_wake(immediate_probe=True)
                if outcome == "healthy":
                    backoff = 2.0
                continue

            now = time.monotonic()
            if self.local_health_url and (now - self._last_probe_mono) >= self.probe_interval_sec:
                self._last_probe_mono = now
                outcome = self.evaluate_end_to_end_health()
                if outcome == "healthy":
                    backoff = 2.0

    def stop(self) -> None:
        self._stopped.set()
        self._wake_signal.set()
        with self._lock:
            proc = self.process
            self.process = None
        self._terminate_proc_quietly(proc)
        self._clear_instance_record(proc)
