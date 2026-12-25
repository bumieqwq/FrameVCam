"""Debug file logging, native crash faulthandler, and 1Hz structured JSONL performance telemetry."""

from __future__ import annotations

import ctypes
import datetime as dt
import faulthandler
import json
import logging
import os
from pathlib import Path
import sys
import time
from typing import Any

logger = logging.getLogger(__name__)

_FAULT_LOG_HANDLE: Any = None


def env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


def get_process_rss_mb() -> float:
    """Return current process resident memory (WorkingSet / RSS) in MiB with zero extra dependencies."""
    if sys.platform == "win32":
        class _ProcessMemoryCounters(ctypes.Structure):
            _fields_ = [
                ("cb", ctypes.c_ulong),
                ("PageFaultCount", ctypes.c_ulong),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        counters = _ProcessMemoryCounters()
        counters.cb = ctypes.sizeof(counters)
        k32 = ctypes.windll.kernel32
        psapi = ctypes.windll.psapi
        k32.GetCurrentProcess.restype = ctypes.c_void_p
        psapi.GetProcessMemoryInfo.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(_ProcessMemoryCounters),
            ctypes.c_ulong,
        ]
        psapi.GetProcessMemoryInfo.restype = ctypes.c_int
        hproc = k32.GetCurrentProcess()
        if psapi.GetProcessMemoryInfo(hproc, ctypes.byref(counters), counters.cb):
            return round(counters.WorkingSetSize / (1024 * 1024), 2)
        return 0.0

    try:
        import resource

        usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        divisor = (1024 * 1024) if sys.platform == "darwin" else 1024
        return round(usage / divisor, 2)
    except Exception:
        return 0.0


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    idx = min(len(s) - 1, max(0, int(round((pct / 100.0) * (len(s) - 1)))))
    return s[idx]


def default_log_dir() -> Path:
    env_dir = os.environ.get("VCAM_LOG_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    if sys.platform.startswith("linux"):
        xdg_state = os.environ.get("XDG_STATE_HOME", "").strip()
        base = Path(xdg_state) if xdg_state else (Path.home() / ".local" / "state")
        return base / "FrameVCam" / "logs"
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent / "logs"
    return Path.cwd() / "logs"


def setup_debug_logging(
    *,
    debug: bool = False,
    log_dir: Path | None = None,
) -> tuple[Path | None, Path | None]:
    """Configure root logger (console + optional file log) and native crash faulthandler.

    Returns `(log_file_path, crash_file_path)` when file logging is active, else `(None, None)`.
    """
    global _FAULT_LOG_HANDLE
    level = logging.DEBUG if debug else logging.INFO
    fmt = "%(asctime)s.%(msecs)03d [%(levelname)s] [%(threadName)s] %(name)s: %(message)s"
    datefmt = "%Y-%m-%d %H:%M:%S"

    root = logging.getLogger()
    root.setLevel(level)
    for h in list(root.handlers):
        root.removeHandler(h)

    stream_handler = logging.StreamHandler(sys.stderr)
    stream_handler.setLevel(level)
    stream_handler.setFormatter(logging.Formatter(fmt=fmt, datefmt=datefmt))
    root.addHandler(stream_handler)

    if not debug and log_dir is None:
        return None, None

    target_dir = (log_dir or default_log_dir()).resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    log_path = target_dir / f"vcam-desktop-{stamp}.log"
    crash_path = target_dir / f"crash-{stamp}.log"

    file_handler = logging.FileHandler(log_path, encoding="utf-8")
    file_handler.setLevel(level)
    file_handler.setFormatter(logging.Formatter(fmt=fmt, datefmt=datefmt))
    root.addHandler(file_handler)

    try:
        if _FAULT_LOG_HANDLE is not None:
            try:
                faulthandler.disable()
                _FAULT_LOG_HANDLE.close()
            except Exception:
                pass
        _FAULT_LOG_HANDLE = crash_path.open("w", encoding="utf-8")
        faulthandler.enable(file=_FAULT_LOG_HANDLE, all_threads=True)
    except OSError as exc:
        logger.warning("Could not enable faulthandler crash log at %s: %s", crash_path, exc)
        crash_path = None

    logger.info("Debug logging active: log=%s crash=%s", log_path, crash_path)
    return log_path, crash_path


class TelemetryRecorder:
    """Appends 1Hz structured JSONL performance records during field/debug testing."""

    def __init__(self, log_dir: Path | None = None, file_path: Path | None = None) -> None:
        if file_path is not None:
            self._path = file_path.resolve()
            self._path.parent.mkdir(parents=True, exist_ok=True)
        else:
            target_dir = (log_dir or default_log_dir()).resolve()
            target_dir.mkdir(parents=True, exist_ok=True)
            stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
            self._path = target_dir / f"telemetry-{stamp}.jsonl"

        self._fp = self._path.open("a", encoding="utf-8", buffering=1)
        self._last_wall = time.perf_counter()
        self._last_cpu = time.process_time()
        self._records = 0

    @property
    def path(self) -> Path:
        return self._path

    @property
    def record_count(self) -> int:
        return self._records

    def sample_cpu_pct(self) -> float:
        now_wall = time.perf_counter()
        now_cpu = time.process_time()
        dt_wall = max(1e-6, now_wall - self._last_wall)
        dt_cpu = max(0.0, now_cpu - self._last_cpu)
        self._last_wall = now_wall
        self._last_cpu = now_cpu
        return round(100.0 * dt_cpu / dt_wall, 1)

    def record(self, payload: dict[str, Any]) -> None:
        if self._fp.closed:
            return
        entry = {
            "ts": dt.datetime.now().isoformat(timespec="milliseconds"),
            "cpu_pct_1core": self.sample_cpu_pct(),
            "rss_mb": get_process_rss_mb(),
            **payload,
        }
        self._fp.write(json.dumps(entry, ensure_ascii=False) + "\n")
        self._fp.flush()
        self._records += 1

    def close(self) -> None:
        if not self._fp.closed:
            self._fp.flush()
            self._fp.close()
