"""
HemaFrag Diagnostics — Rust Engine Bridge.

Provides a hybrid mode where the fast Rust engine is used to detect
and fit the size standard peaks, while Python maintains the rest of
the pipeline for full compatibility with existing Plotly HTML reports
and QC log tracking.
"""


from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from functools import lru_cache
import json
import os
import select
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from core.engine_flags import rust_owned_ladder_enabled
from core.log import log
from core.rust_bridge._constants import (
    _CLI_BIN_CACHE,
    _RUST_WORKER,
    _RUST_WORKER_LOCK,
    _RUST_WORKER_OWNER_PID,
    _RUST_PREWARM_WORKERS,
    _RUST_PREWARM_WORKERS_LOCK,
    _RUST_PREWARM_WORKERS_OWNER_PID,
    _RUST_RESULT_CACHE,
    _RUST_RESULT_CACHE_LOCK,
    _RUST_RESULT_CACHE_MAX,
    _RUST_ENGINE_STATS,
    _RUST_ENGINE_STATS_LOCK,
    _windows_subprocess_kwargs,
    GS500ROX_PREFERRED_TIME_MIN,
    GS500ROX_PREFERRED_TIME_MAX,
    GS500ROX_ABSOLUTE_TIME_MIN,
    GS500ROX_HARD_TIME_MIN,
    GS500ROX_HARD_TIME_MAX,
    GS500ROX_ABSOLUTE_TIME_MAX,
    GS500ROX_MAX_FIRST_ANCHOR,
    GS500ROX_MIN_SPAN,
    GS500ROX_MIN_MEDIAN_GAP,
    GS500ROX_MIN_HARD_WINDOW_FRACTION,
    LIZ_HARD_TIME_MIN,
    LIZ_HARD_TIME_MAX,
    LIZ_MAX_FIRST_ANCHOR,
    LIZ_MIN_SPAN,
    LIZ_MIN_MEDIAN_GAP,
    LIZ_MIN_HARD_WINDOW_FRACTION,
    ROX_PREFERRED_TIME_MIN,
    ROX_PREFERRED_TIME_MAX,
    ROX_HARD_TIME_MIN,
    ROX_HARD_TIME_MAX,
    ROX_MAX_FIRST_ANCHOR,
    ROX_MIN_SPAN,
    ROX_MIN_MEDIAN_GAP,
    ROX_MIN_HARD_WINDOW_FRACTION,
)
from fraggler.fraggler import FsaFile, fit_size_standard_to_ladder
from core.rust_bridge._constants import _persistent_rust_worker_supported

__all__ = ['_RustPrimitiveWorker', '_RustSizingModel', '_allow_guardrail_review_hydration', '_anchor_intensity', '_apply_rust_result_to_fsa', '_apply_rust_sizing_model_to_fsa', '_baseline_correct_for_validation', '_cache_key', '_cpu_topology', '_eval_monotone_cubic_spline', '_eval_polynomial', '_flt3_liz_override_enabled', '_get_cached_rust_result', '_get_rust_worker', '_get_rust_worker_pool', '_increment_rust_engine_stat', '_invalidate_rust_worker', '_invalidate_rust_worker_pool', '_is_gs500rox_ladder', '_is_rox_ladder', '_normalized_size_standard_trace_for_fsa', '_resolve_cli_bin', '_run_cli_once', '_rust_prewarm_worker_count', '_rust_timeout_seconds', '_store_cached_rust_result', '_validate_rust_anchor_selection', '_validation_trace_for_fsa', 'format_rust_engine_stats', 'merge_rust_engine_stats', 'prime_rust_worker_results', 'reset_rust_engine_stats', 'run_ladder_fit_hybrid', 'rust_engine_stats_snapshot', '_log_rust_cli_missing_once', '_in_process_native_wheel_is_available', '_run_in_process_wheel_once', '_RUST_CLI_MISSING_LOGGED', '_RUST_CLI_MISSING_FALLBACK_COUNT', '_RUST_CLI_MISSING_FIRST_SAMPLE']

class _RustSizingModel:
    def __init__(
        self,
        *,
        strategy: str,
        coefficients: list[float],
        scan_indices: np.ndarray,
        ladder_steps: np.ndarray,
    ) -> None:
        self.strategy = str(strategy or "")
        self.coefficients = np.asarray(coefficients, dtype=float)
        self.scan_indices = np.asarray(scan_indices, dtype=float)
        self.ladder_steps = np.asarray(ladder_steps, dtype=float)

    def predict(self, x_values: np.ndarray) -> np.ndarray:
        x_array = np.asarray(x_values, dtype=float).reshape(-1)
        if self.strategy == "willros_monotone_spline":
            return np.asarray(
                [
                    _eval_monotone_cubic_spline(
                        self.scan_indices,
                        self.ladder_steps,
                        self.coefficients,
                        float(xq),
                    )
                    for xq in x_array
                ],
                dtype=float,
            )
        if self.strategy == "polynomial_fallback":
            return np.asarray(
                [_eval_polynomial(self.coefficients, float(xq)) for xq in x_array],
                dtype=float,
            )
        raise ValueError(f"Unsupported Rust sizing strategy: {self.strategy}")


def _eval_polynomial(coefficients: np.ndarray, x_value: float) -> float:
    return float(
        sum(float(coefficient) * (x_value ** power) for power, coefficient in enumerate(coefficients))
    )


def _eval_monotone_cubic_spline(
    x: np.ndarray,
    y: np.ndarray,
    tangents: np.ndarray,
    x_query: float,
) -> float:
    if x.size == 1:
        return float(y[0])
    if x_query <= float(x[0]):
        return float(y[0] + tangents[0] * (x_query - x[0]))
    if x_query >= float(x[-1]):
        return float(y[-1] + tangents[-1] * (x_query - x[-1]))

    upper = int(np.searchsorted(x, x_query, side="right"))
    index = min(max(upper - 1, 0), x.size - 2)
    step = float(x[index + 1] - x[index])
    if step <= 0.0:
        return float(y[index])
    t = (x_query - float(x[index])) / step
    t2 = t * t
    t3 = t2 * t

    h00 = 2.0 * t3 - 3.0 * t2 + 1.0
    h10 = t3 - 2.0 * t2 + t
    h01 = -2.0 * t3 + 3.0 * t2
    h11 = t3 - t2

    return float(
        h00 * y[index]
        + h10 * step * tangents[index]
        + h01 * y[index + 1]
        + h11 * step * tangents[index + 1]
    )


def _apply_rust_sizing_model_to_fsa(
    fsa: FsaFile,
    scan_indices: list[int],
    expected_bps: list[float],
    model_preview: dict[str, Any],
) -> FsaFile | None:
    strategy = str(model_preview.get("strategy") or "")
    coefficients = model_preview.get("coefficients")
    if strategy not in {"willros_monotone_spline", "polynomial_fallback"} or not isinstance(coefficients, list):
        return None

    scan_array = np.asarray(scan_indices, dtype=float)
    ladder_array = np.asarray(expected_bps, dtype=float)
    model = _RustSizingModel(
        strategy=strategy,
        coefficients=[float(value) for value in coefficients],
        scan_indices=scan_array,
        ladder_steps=ladder_array,
    )

    sample_trace = np.asarray(getattr(fsa, "sample_data", []), dtype=float)
    if sample_trace.size == 0:
        return None

    time_values = np.arange(sample_trace.size, dtype=float)
    basepairs = model.predict(time_values).round(2)
    sample_df = (
        pd.DataFrame({"time": time_values.astype(int), "peaks": sample_trace, "basepairs": basepairs})
        .loc[lambda df: df["basepairs"] >= 0]
        .reset_index(drop=True)
    )
    if sample_df.empty:
        return None

    fsa.ladder_model = model
    fsa.sample_data_with_basepairs = sample_df
    fsa.fitted_to_model = True
    rust_qc = model_preview.get("qc_metrics")
    if isinstance(rust_qc, dict):
        fsa.rust_ladder_qc_metrics = rust_qc
    return fsa


def _is_rox_ladder(fsa: FsaFile, expected_bps: list[float]) -> bool:
    ladder_name = str(
        getattr(fsa, "rust_detected_ladder", None) or getattr(fsa, "ladder", "") or ""
    ).upper()
    if "LIZ" in ladder_name:
        return False
    if "ROX" in ladder_name:
        return True
    return len(expected_bps) >= 20


def _is_gs500rox_ladder(fsa: FsaFile, expected_bps: list[float]) -> bool:
    ladder_name = str(
        getattr(fsa, "rust_detected_ladder", None) or getattr(fsa, "ladder", "") or ""
    ).upper()
    analysis_id = str(getattr(fsa, "analysis_id", "") or "").lower()
    if "LIZ" in ladder_name:
        return False
    if "GS500ROX" in ladder_name:
        return True
    if analysis_id == "flt3":
        return True
    if len(expected_bps) == 16:
        rounded = {int(round(float(value))) for value in expected_bps}
        return 500 in rounded and 490 in rounded and 35 in rounded
    return False


def _flt3_liz_override_enabled() -> bool:
    raw = (
        os.environ.get("HEMAFRAG_FLT3_LADDER")
        or os.environ.get("HEMAFRAG_FLT3_SIZE_STANDARD")
        or ""
    )
    token = raw.strip().upper().replace("-", "_")
    return token in {"LIZ", "LIZ500", "LIZ500_250", "LIZ500250"}


def _resolve_cli_bin() -> Path | None:
    global _CLI_BIN_CACHE
    if _CLI_BIN_CACHE is not None and _CLI_BIN_CACHE.exists():
        return _CLI_BIN_CACHE

    cli_names = ["fraggler-cli.exe", "fraggler-cli"] if sys.platform == "win32" else ["fraggler-cli"]
    repo_root = Path(__file__).resolve().parents[2]
    if getattr(sys, 'frozen', False):
        bundle_dirs = [
            Path(getattr(sys, "_MEIPASS", "")),
            Path(sys.executable).parent,
            Path(sys.executable).parent / "_internal",
        ]
        for base_dir in bundle_dirs:
            if not base_dir:
                continue
            for cli_name in cli_names:
                cli_bin = base_dir / cli_name
                if cli_bin.exists():
                    _CLI_BIN_CACHE = cli_bin
                    return cli_bin
        return None

    preferred_paths = []
    for cli_name in cli_names:
        preferred_paths.extend(
            [
                repo_root / "fraggler-v2" / "target" / "release" / cli_name,
                repo_root / "fraggler-v2" / "target" / "debug" / cli_name,
                repo_root / "bin" / cli_name,
            ]
        )
    cli_bin = next((p for p in preferred_paths if p.exists()), None)
    if cli_bin is not None:
        _CLI_BIN_CACHE = cli_bin
    return cli_bin


_RUST_CLI_MISSING_LOGGED = False
_RUST_CLI_MISSING_FALLBACK_COUNT = 0
_RUST_CLI_MISSING_FIRST_SAMPLE: str | None = None


def _in_process_native_wheel_is_available() -> bool:
    """True iff the `fraggler_kernels` wheel is importable and reports ready."""
    try:
        import fraggler_native as native  # noqa: F401
    except Exception:
        return False
    try:
        return bool(native.is_available())
    except Exception:
        return False


def _run_in_process_wheel_once(
    fsa: FsaFile, analysis_kind: str
) -> dict[str, Any] | None:
    """Call the in-process Rust kernel directly (no subprocess).

    Returns a dict shaped like fraggler-core's Primitive Analysis Result
    (the same shape _apply_rust_result_to_fsa expects) or None on failure.
    """
    try:
        import fraggler_native as native  # noqa: F401
    except Exception:
        return None

    fsa_path = Path(fsa.file)
    try:
        return native.analyze_fsa(str(fsa_path), str(analysis_kind)) or None
    except Exception as exc:
        log(
            "[RUST] in-process kernel failed for "
            f"{fsa.file_name}: {type(exc).__name__}: {exc}"
        )
        return None


def _log_rust_cli_missing_once(*, fsa: Path | None = None) -> None:
    """Log the missing fraggler-cli at most once per process; subsequent
    misses are counted so the user can see whether Rust was attempted
    (without flooding the log with N copies of the same warning)."""
    global _RUST_CLI_MISSING_LOGGED, _RUST_CLI_MISSING_FALLBACK_COUNT
    global _RUST_CLI_MISSING_FIRST_SAMPLE
    _RUST_CLI_MISSING_FALLBACK_COUNT += 1
    if not _RUST_CLI_MISSING_LOGGED:
        _RUST_CLI_MISSING_LOGGED = True
        sample_name = fsa.name if fsa is not None else "(unknown)"
        log(
            "[RUST WARNING] fraggler-cli not found. Rust runtime disabled "
            f"(first missing: {sample_name}). Subsequent runs will continue "
            "to fall back to the Python ladder-fitting path until the binary "
            "is built or HEMAFRAG_DISABLE_RUST_LOG_REPLAY=1 is unset. "
            "Set CMAKE_BUILD_TYPE / build the crate in "
            "fraggler-v2/target/(release|debug)/fraggler-cli(.exe) to enable."
        )


class _RustPrimitiveWorker:
    def __init__(self, cli_bin: Path) -> None:
        self.cli_bin = cli_bin
        self._proc = subprocess.Popen(
            [str(cli_bin), "serve-primitives", "--log-filter", "error"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            **_windows_subprocess_kwargs(),
        )
        self._lock = threading.Lock()

    def close(self) -> None:
        proc = self._proc
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=1)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def request(
        self,
        fsa_path: Path,
        analysis_kind: str,
        timeout_seconds: int,
    ) -> dict[str, Any] | None:
        if self._proc.poll() is not None:
            return None
        if self._proc.stdin is None or self._proc.stdout is None:
            return None

        payload = {
            "input": str(fsa_path),
            "analysis": str(analysis_kind or "").lower() or None,
        }

        with self._lock:
            if self._proc.poll() is not None:
                return None
            try:
                self._proc.stdin.write(json.dumps(payload) + "\n")
                self._proc.stdin.flush()
            except Exception:
                return None

            fd = self._proc.stdout.fileno()
            ready, _, _ = select.select([fd], [], [], max(timeout_seconds, 1))
            if not ready:
                self.close()
                return {"error": f"worker timeout after {timeout_seconds}s"}

            line = self._proc.stdout.readline()
            if not line:
                stderr = ""
                if self._proc.stderr is not None:
                    try:
                        stderr = self._proc.stderr.read()[-1000:]
                    except Exception:
                        stderr = ""
                return {"error": f"worker closed unexpectedly: {stderr.strip()}"}
            try:
                response = json.loads(line)
            except Exception as exc:
                return {"error": f"invalid worker response: {exc}"}
            return response

    def request_many(
        self,
        fsa_paths: list[Path],
        analysis_kind: str,
        timeout_seconds: int,
    ) -> dict[str, Any] | None:
        if self._proc.poll() is not None:
            return None
        if self._proc.stdin is None or self._proc.stdout is None:
            return None

        payload = {
            "inputs": [str(path) for path in fsa_paths],
            "analysis": str(analysis_kind or "").lower() or None,
        }

        with self._lock:
            if self._proc.poll() is not None:
                return None
            try:
                self._proc.stdin.write(json.dumps(payload) + "\n")
                self._proc.stdin.flush()
            except Exception:
                return None

            fd = self._proc.stdout.fileno()
            ready, _, _ = select.select([fd], [], [], max(timeout_seconds, 1))
            if not ready:
                self.close()
                return {"error": f"worker timeout after {timeout_seconds}s"}

            line = self._proc.stdout.readline()
            if not line:
                stderr = ""
                if self._proc.stderr is not None:
                    try:
                        stderr = self._proc.stderr.read()[-1000:]
                    except Exception:
                        stderr = ""
                return {"error": f"worker closed unexpectedly: {stderr.strip()}"}
            try:
                response = json.loads(line)
            except Exception as exc:
                return {"error": f"invalid worker response: {exc}"}
            return response


def _get_rust_worker() -> _RustPrimitiveWorker | None:
    global _RUST_WORKER, _RUST_WORKER_OWNER_PID
    if not _persistent_rust_worker_supported():
        return None
    with _RUST_WORKER_LOCK:
        current_pid = os.getpid()
        if (
            _RUST_WORKER is not None
            and _RUST_WORKER_OWNER_PID == current_pid
            and _RUST_WORKER._proc.poll() is None
        ):
            return _RUST_WORKER
        if _RUST_WORKER is not None and _RUST_WORKER_OWNER_PID == current_pid:
            try:
                _RUST_WORKER.close()
            except Exception:
                pass
        cli_bin = _resolve_cli_bin()
        if cli_bin is None or not cli_bin.exists():
            return None
        _RUST_WORKER = _RustPrimitiveWorker(cli_bin)
        _RUST_WORKER_OWNER_PID = current_pid
        return _RUST_WORKER


def _invalidate_rust_worker() -> None:
    global _RUST_WORKER, _RUST_WORKER_OWNER_PID
    with _RUST_WORKER_LOCK:
        if _RUST_WORKER is not None:
            _RUST_WORKER.close()
            _RUST_WORKER = None
        _RUST_WORKER_OWNER_PID = None


def _rust_prewarm_worker_count() -> int:
    from config import APP_SETTINGS

    configured = APP_SETTINGS.get("engine", {}).get("rust_worker_pool_size", "auto")
    if isinstance(configured, str) and configured.strip().lower() == "auto":
        physical_cpu, logical_cpu = _cpu_topology()
        if logical_cpu >= physical_cpu * 2 and physical_cpu >= 2:
            return max(1, min(logical_cpu, physical_cpu + 1))
        return max(1, min(logical_cpu, physical_cpu))
    try:
        desired = int(configured)
    except Exception:
        desired = 1
    if desired <= 0:
        physical_cpu, logical_cpu = _cpu_topology()
        if logical_cpu >= physical_cpu * 2 and physical_cpu >= 2:
            return max(1, min(logical_cpu, physical_cpu + 1))
        return max(1, min(logical_cpu, physical_cpu))
    cpu_count = max(int(os.cpu_count() or 1), 1)
    return max(1, min(desired, cpu_count))


@lru_cache(maxsize=1)
def _cpu_topology() -> tuple[int, int]:
    logical_cpu = max(int(os.cpu_count() or 1), 1)
    physical_cpu = logical_cpu

    if sys.platform == "darwin":
        try:
            output = subprocess.check_output(
                ["sysctl", "-n", "hw.physicalcpu", "hw.logicalcpu"],
                text=True,
                timeout=1.0,
            ).strip().splitlines()
            if len(output) >= 2:
                physical_cpu = max(int(output[0]), 1)
                logical_cpu = max(int(output[1]), 1)
                return physical_cpu, logical_cpu
        except Exception:
            return physical_cpu, logical_cpu

    return physical_cpu, logical_cpu


def _invalidate_rust_worker_pool() -> None:
    global _RUST_PREWARM_WORKERS, _RUST_PREWARM_WORKERS_OWNER_PID
    with _RUST_PREWARM_WORKERS_LOCK:
        for worker in _RUST_PREWARM_WORKERS:
            try:
                worker.close()
            except Exception:
                pass
        _RUST_PREWARM_WORKERS = []
        _RUST_PREWARM_WORKERS_OWNER_PID = None


def _get_rust_worker_pool(worker_count: int) -> list[_RustPrimitiveWorker]:
    global _RUST_PREWARM_WORKERS, _RUST_PREWARM_WORKERS_OWNER_PID
    if not _persistent_rust_worker_supported():
        return []
    with _RUST_PREWARM_WORKERS_LOCK:
        current_pid = os.getpid()
        if _RUST_PREWARM_WORKERS and _RUST_PREWARM_WORKERS_OWNER_PID != current_pid:
            _RUST_PREWARM_WORKERS = []
        alive = [worker for worker in _RUST_PREWARM_WORKERS if worker._proc.poll() is None]
        if len(alive) == worker_count:
            _RUST_PREWARM_WORKERS = alive
            return list(_RUST_PREWARM_WORKERS)

        for worker in _RUST_PREWARM_WORKERS:
            if worker not in alive:
                try:
                    worker.close()
                except Exception:
                    pass

        if alive:
            for worker in alive:
                try:
                    worker.close()
                except Exception:
                    pass
            alive = []

        cli_bin = _resolve_cli_bin()
        if cli_bin is None or not cli_bin.exists():
            return []
        _RUST_PREWARM_WORKERS = [_RustPrimitiveWorker(cli_bin) for _ in range(worker_count)]
        _RUST_PREWARM_WORKERS_OWNER_PID = current_pid
        return list(_RUST_PREWARM_WORKERS)


def _cache_key(fsa_path: Path, analysis_kind: str) -> tuple[str, str, int, int]:
    resolved = Path(fsa_path).resolve()
    try:
        stat = resolved.stat()
        size = int(stat.st_size)
        mtime_ns = int(stat.st_mtime_ns)
    except OSError:
        size = -1
        mtime_ns = -1
    return (str(resolved), str(analysis_kind or "").lower(), size, mtime_ns)


def _store_cached_rust_result(fsa_path: Path, analysis_kind: str, result: dict[str, Any]) -> None:
    with _RUST_RESULT_CACHE_LOCK:
        key = _cache_key(fsa_path, analysis_kind)
        _RUST_RESULT_CACHE[key] = result
        _RUST_RESULT_CACHE.move_to_end(key)
        while len(_RUST_RESULT_CACHE) > _RUST_RESULT_CACHE_MAX:
            _RUST_RESULT_CACHE.popitem(last=False)


def _increment_rust_engine_stat(name: str, amount: int = 1) -> None:
    with _RUST_ENGINE_STATS_LOCK:
        _RUST_ENGINE_STATS[name] = int(_RUST_ENGINE_STATS.get(name, 0)) + int(amount)


def reset_rust_engine_stats() -> None:
    with _RUST_ENGINE_STATS_LOCK:
        for key in list(_RUST_ENGINE_STATS):
            _RUST_ENGINE_STATS[key] = 0


def merge_rust_engine_stats(stats: dict[str, int]) -> None:
    with _RUST_ENGINE_STATS_LOCK:
        for key, value in (stats or {}).items():
            _RUST_ENGINE_STATS[key] = int(_RUST_ENGINE_STATS.get(key, 0)) + int(value or 0)


def rust_engine_stats_snapshot() -> dict[str, int]:
    with _RUST_ENGINE_STATS_LOCK:
        return dict(_RUST_ENGINE_STATS)


def format_rust_engine_stats(stats: dict[str, int] | None = None) -> str:
    stats = rust_engine_stats_snapshot() if stats is None else dict(stats)
    return (
        "cache={cache_hits} worker={worker_hits} cli={cli_hits} "
        "failures={failures} prewarm_cached={prewarm_cached}"
    ).format(
        cache_hits=int(stats.get("cache_hits", 0)),
        worker_hits=int(stats.get("worker_hits", 0)),
        cli_hits=int(stats.get("cli_hits", 0)),
        failures=int(stats.get("failures", 0)),
        prewarm_cached=int(stats.get("prewarm_cached", 0)),
    )


def _get_cached_rust_result(fsa_path: Path, analysis_kind: str) -> dict[str, Any] | None:
    with _RUST_RESULT_CACHE_LOCK:
        key = _cache_key(fsa_path, analysis_kind)
        result = _RUST_RESULT_CACHE.get(key)
        if result is not None:
            _RUST_RESULT_CACHE.move_to_end(key)
        return result


def prime_rust_worker_results(
    fsa_paths: list[Path],
    analysis_kind: str,
) -> int:
    if not _persistent_rust_worker_supported():
        return 0

    cli_bin = _resolve_cli_bin()
    if not cli_bin or not cli_bin.exists():
        return 0

    unique_paths: list[Path] = []
    seen: set[str] = set()
    for path in fsa_paths:
        key = str(Path(path).resolve())
        if key in seen:
            continue
        seen.add(key)
        unique_paths.append(Path(path))

    if not unique_paths:
        return 0

    timeout_seconds = max(_rust_timeout_seconds(analysis_kind), 1)
    worker_count = min(_rust_prewarm_worker_count(), len(unique_paths))
    if worker_count <= 1:
        worker = _get_rust_worker()
        if worker is None:
            return 0

        cached = 0
        chunk_size = 16 if analysis_kind.lower() == "clonality" else 8
        for offset in range(0, len(unique_paths), chunk_size):
            chunk = unique_paths[offset: offset + chunk_size]
            response = worker.request_many(chunk, analysis_kind, timeout_seconds)
            if not response or not response.get("ok"):
                if response and response.get("error"):
                    log(f"[RUST ERROR] Worker batch prewarm failed: {response['error']}")
                _invalidate_rust_worker()
                return cached

            results = response.get("results")
            if not isinstance(results, list):
                single = response.get("result")
                results = [single] if isinstance(single, dict) else []

            for path, result in zip(chunk, results):
                if not isinstance(result, dict):
                    continue
                _store_cached_rust_result(path, analysis_kind, result)
                _increment_rust_engine_stat("prewarm_cached")
                cached += 1
        return cached

    workers = _get_rust_worker_pool(worker_count)
    if len(workers) != worker_count:
        return 0

    shards: list[list[Path]] = [[] for _ in range(worker_count)]
    for index, path in enumerate(unique_paths):
        shards[index % worker_count].append(path)

    shard_results: dict[int, tuple[list[Path], list[dict[str, Any]]]] = {}

    def _prime_shard(
        shard_index: int,
        worker: _RustPrimitiveWorker,
        shard_paths: list[Path],
    ) -> tuple[int, list[Path], list[dict[str, Any]]]:
        response = worker.request_many(shard_paths, analysis_kind, timeout_seconds)
        if not response or not response.get("ok"):
            error = response.get("error") if isinstance(response, dict) else "worker batch prewarm failed"
            raise RuntimeError(str(error))
        results = response.get("results")
        if not isinstance(results, list):
            single = response.get("result")
            results = [single] if isinstance(single, dict) else []
        normalized = [result for result in results if isinstance(result, dict)]
        return shard_index, shard_paths, normalized

    try:
        with ThreadPoolExecutor(max_workers=worker_count) as executor:
            futures = [
                executor.submit(_prime_shard, index, workers[index], shards[index])
                for index in range(worker_count)
                if shards[index]
            ]
            for future in as_completed(futures):
                shard_index, shard_paths, results = future.result()
                shard_results[shard_index] = (shard_paths, results)
    except Exception as exc:
        log(f"[RUST ERROR] Worker pool batch prewarm failed: {exc}")
        _invalidate_rust_worker_pool()
        return 0

    cached = 0
    for shard_index in range(worker_count):
        shard_payload = shard_results.get(shard_index)
        if not shard_payload:
            continue
        shard_paths, results = shard_payload
        for path, result in zip(shard_paths, results):
            _store_cached_rust_result(path, analysis_kind, result)
            _increment_rust_engine_stat("prewarm_cached")
            cached += 1
    return cached


def _rust_timeout_seconds(analysis_kind: str) -> int:
    from config import APP_SETTINGS

    engine_settings = APP_SETTINGS.get("engine", {})
    kind = str(analysis_kind or "").lower()
    if kind == "rox":
        return int(engine_settings.get("rust_timeout_seconds_rox", engine_settings.get("rust_timeout_seconds", 60)))
    if kind == "liz":
        return int(engine_settings.get("rust_timeout_seconds_liz", engine_settings.get("rust_timeout_seconds", 60)))
    return int(engine_settings.get("rust_timeout_seconds", 60))


def _anchor_intensity(trace: np.ndarray, scan_idx: int) -> float:
    if trace.size == 0:
        return float("nan")
    idx = int(np.clip(scan_idx, 0, trace.size - 1))
    return float(trace[idx])


def _baseline_correct_for_validation(trace: np.ndarray) -> np.ndarray:
    if trace.size == 0:
        return trace
    try:
        from core.analysis import baseline_correct_ladder_trace

        corrected = np.asarray(baseline_correct_ladder_trace(trace), dtype=float)
        if corrected.shape == trace.shape and np.all(np.isfinite(corrected)):
            return corrected
    except Exception:
        pass
    # Last-resort offset correction cannot remove any peak prominence.
    finite = trace[np.isfinite(trace)]
    offset = float(np.min(finite)) if finite.size else 0.0
    return np.maximum(np.nan_to_num(trace, nan=offset) - min(offset, 0.0), 0.0)


def _validation_trace_for_fsa(fsa: FsaFile) -> np.ndarray:
    channel_name = str(getattr(fsa, "rust_size_standard_channel", "") or "").strip()
    raw_map = getattr(fsa, "fsa", None)
    if channel_name and isinstance(raw_map, dict):
        channel_values = raw_map.get(channel_name)
        if channel_values is not None:
            try:
                return np.asarray(channel_values, dtype=float)
            except Exception:
                pass
    return np.asarray(getattr(fsa, "size_standard", []), dtype=float)


def _normalized_size_standard_trace_for_fsa(fsa: FsaFile) -> np.ndarray:
    raw_trace = _validation_trace_for_fsa(fsa)
    if raw_trace.size == 0:
        return raw_trace

    corrected = _baseline_correct_for_validation(raw_trace)
    if corrected.size == raw_trace.size and np.all(np.isfinite(corrected)):
        return corrected
    return np.maximum(raw_trace, 0.0)


def _liz_core_supports_early_anchor_waiver(
    scans: np.ndarray,
    sizes: np.ndarray,
    trace: np.ndarray,
) -> bool:
    """Let a complete, independently supported 75–500 bp core outweigh start heuristics.

    This only changes acceptance of a native fit: all 16 assignments and the
    native sizing curve remain intact, including the TCRgB window below 75 bp.
    Interpolating residuals alone cannot establish that the chosen peaks fit
    the ladder, so check a separate quadratic trend and actual signal apices.
    """
    from scipy.signal import find_peaks

    from core.analysis._constants import LADDER_FIT_AUTO_ACCEPT_RULES, LADDER_FIT_PROFILE_CLONALITY_LIZ500
    from core.assay_config import MIN_SIZE_STANDARD_HEIGHT_LIZ
    from fraggler.ladders import LADDERS

    expected = np.asarray(LADDERS["LIZ500_250"]["sizes"], dtype=float)
    if sizes.shape != expected.shape or not np.allclose(sizes, expected, atol=1e-6, rtol=0):
        return False
    # Reuse the existing LIZ compatibility ceiling. The former unconditional
    # 95-scan limit is too narrow, but an arbitrarily distant start is unsafe.
    if scans[1] - scans[0] > 160.0:
        return False
    core_scans, core_sizes = scans[2:], sizes[2:]
    if not np.isfinite(core_scans).all() or np.any(np.diff(core_scans) <= 0):
        return False
    peaks, _ = find_peaks(
        trace, height=MIN_SIZE_STANDARD_HEIGHT_LIZ, prominence=MIN_SIZE_STANDARD_HEIGHT_LIZ,
    )
    if not all(np.any(np.abs(peaks - scan) <= 1) for scan in core_scans):
        return False
    # A real early peak may be much smaller than the family, but a baseline
    # shoulder must not be promoted merely because the later core is clean.
    early_peaks, _ = find_peaks(trace, height=55.0, prominence=55.0)
    if not all(np.any(np.abs(early_peaks - scan) <= 1) for scan in scans[:2]):
        return False
    rules = LADDER_FIT_AUTO_ACCEPT_RULES[LADDER_FIT_PROFILE_CLONALITY_LIZ500]
    predicted = np.polyval(np.polyfit(core_scans, core_sizes, 2), core_scans)
    residuals = np.abs(core_sizes - predicted)
    total = float(np.sum((core_sizes - np.mean(core_sizes)) ** 2))
    r2 = 1.0 - float(np.sum(residuals ** 2)) / total
    return bool(
        np.isfinite(residuals).all()
        and np.max(residuals) <= rules["max_abs_error_bp"]
        and np.mean(residuals) <= rules["mean_abs_error_bp"]
        and r2 >= rules["r2_floor"]
    )


_LIZ_RANGE_NOTE = "LIZ start heuristics waived using independently checked 100-400 bp anchors."


def _clonality_liz_range_supported(
    fsa: FsaFile, scans: np.ndarray, sizes: np.ndarray, trace: np.ndarray,
) -> bool:
    """Additional evidence for a complete native fit rejected only at the start."""
    from scipy.signal import find_peaks

    from core.analysis._constants import (
        LADDER_FIT_AUTO_ACCEPT_RULES, LADDER_FIT_PROFILE_CLONALITY_LIZ500,
        STRICT_LADDER_SIGNAL_RULES,
    )
    from core.assay_config import MIN_SIZE_STANDARD_HEIGHT_LIZ
    from fraggler.ladders import LADDERS

    assessment = getattr(fsa, "rust_ladder_review_assessment", {}) or {}
    if (
        getattr(fsa, "analysis_id", None) != "clonality"
        or getattr(fsa, "ladder", None) != "LIZ500_250"
        or getattr(fsa, "ladder_fit_profile", None) != LADDER_FIT_PROFILE_CLONALITY_LIZ500
        or assessment.get("suggested_review") is not False
        or assessment.get("reason_codes") != []
        or assessment.get("primary_reason")
        or getattr(fsa, "rust_selected_strong_baseline_anchor_count", 0)
        or getattr(fsa, "rust_guardrail_review_required", False)
        or scans[1] - scans[0] > 160.0
    ):
        return False
    expected = np.asarray(LADDERS["LIZ500_250"]["sizes"], dtype=float)
    if sizes.shape != expected.shape or not np.allclose(sizes, expected, atol=1e-6, rtol=0):
        return False

    central = (expected >= 100) & (expected <= 400)
    edge_floor = STRICT_LADDER_SIGNAL_RULES["LIZ500"]["height_floor"]
    floors = np.where(central, MIN_SIZE_STANDARD_HEIGHT_LIZ, edge_floor)
    floors[expected < 100] = 55.0
    peaks, props = find_peaks(trace, height=55.0, prominence=55.0)
    support = np.minimum(props["peak_heights"], props["prominences"])
    strengths = np.array([
        np.max(support[np.abs(peaks - scan) <= 1], initial=0.0) for scan in scans
    ])
    if np.any(strengths < floors):
        return False

    # A spline can interpolate even a wrongly assigned peak perfectly. Predict
    # each central anchor without itself and the edges without any edge data.
    x, y = scans[central], expected[central]
    trend = np.polyfit(x, y, 2)
    errors = np.abs(np.polyval(trend, scans) - expected)
    for i in np.flatnonzero(central):
        keep = central.copy()
        keep[i] = False
        fit = np.polyfit(scans[keep], expected[keep], 2)
        errors[i] = abs(np.polyval(fit, scans[i]) - expected[i])
    rules = LADDER_FIT_AUTO_ACCEPT_RULES[LADDER_FIT_PROFILE_CLONALITY_LIZ500]
    r2 = 1 - np.sum(errors[central] ** 2) / np.sum((y - y.mean()) ** 2)
    limit = rules["max_abs_error_bp"]
    if not (
        np.max(errors[expected <= 400]) <= limit
        and np.mean(errors[central]) <= rules["mean_abs_error_bp"]
        and r2 >= rules["r2_floor"]
    ):
        return False
    if np.max(errors) <= limit:
        return True

    # A quadratic fitted through 400 bp can underestimate sizes at the
    # compressed end of LIZ. Only use the independent gap template when all
    # 16 native assignments are strong and only the relative start test fails.
    if (
        np.min(strengths) < MIN_SIZE_STANDARD_HEIGHT_LIZ
        or scans[1] - scans[0] > 95
        or assessment.get("selected_baseline_like_anchor_count", 0)
        or assessment.get("selected_strong_baseline_anchor_count", 0)
        or np.any(np.polyval(trend, scans[expected > 400]) >= expected[expected > 400])
    ):
        return False
    first, second = int(scans[0]), int(scans[1])
    if trace[first] < 0.20 * np.max(trace[max(0, first - 20):second + 1]):
        return False

    return _liz_compressed_tail_matches(scans, expected, limit)


# Mirror LIZ_APEX_GAP_MEDIAN and P10/P90 in fraggler-core/primitives.rs.
_LIZ_GAPS = np.array([76, 148, 139, 223, 56, 57, 234, 283, 312, 231, 59, 303, 278, 226, 46])


def _liz_compressed_tail_matches(scans: np.ndarray, sizes: np.ndarray, limit: float) -> bool:
    """Check local spacing and cumulative tail drift independently of the spline."""
    median = _LIZ_GAPS
    low = np.array([73, 142, 136, 217, 55, 56, 227, 277, 300, 224, 56, 290.2, 268, 219, 45])
    high = np.array([81, 156, 148, 236, 60, 60, 247.8, 301, 328, 243.8, 62, 318.8, 295.8, 240, 50])
    # Normalize by the independently checked 100–400 span. Allow one scan
    # for rounding. Only the ambiguous 35–50 interval may exceed P90,
    # still subject to the normal 95-scan cap and the predicted 35 bp check.
    scale = (scans[12] - scans[3]) / median[3:12].sum()
    gaps = np.diff(scans) / scale
    if np.any(gaps < low - 1) or np.any(gaps[1:] > high[1:] + 1):
        return False
    # Also bound cumulative drift from 400, even if each gap looks normal.
    offsets = np.cumsum(gaps[-3:] - median[-3:])
    scans_per_bp = median[-3:] / np.diff(sizes[12:])
    return bool(np.all(np.abs(offsets / scans_per_bp) <= limit))


def _liz_peak_conflict(scans: np.ndarray, sizes: list[float], trace: np.ndarray) -> str | None:
    """Flag a tall selected outlier only if another apex fits the LIZ spacing."""
    from scipy.signal import find_peaks

    from core.analysis._constants import LADDER_FIT_AUTO_ACCEPT_RULES, LADDER_FIT_PROFILE_CLONALITY_LIZ500
    from core.assay_config import MIN_SIZE_STANDARD_HEIGHT_LIZ
    from fraggler.ladders import LADDERS

    expected = LADDERS["LIZ500_250"]["sizes"]
    if len(sizes) != len(expected) or not np.allclose(sizes, expected, rtol=0, atol=1e-6):
        return None
    # Ignore the entire start region. One displaced interior assignment can
    # distort two gaps, so use a median over all twelve 100–500 intervals.
    core = scans[3:]
    if core[0] < 0 or core[-1] >= trace.size:
        return None
    heights = trace[core.astype(int)]
    typical = np.median(heights)
    outliers = np.flatnonzero(heights > 2 * typical)
    if not outliers.size or typical < MIN_SIZE_STANDARD_HEIGHT_LIZ:
        return None
    scale = np.median(np.diff(core) / _LIZ_GAPS[3:])
    offsets = np.r_[0, np.cumsum(_LIZ_GAPS[3:])] * scale
    peaks, _ = find_peaks(trace, height=MIN_SIZE_STANDARD_HEIGHT_LIZ, prominence=MIN_SIZE_STANDARD_HEIGHT_LIZ)
    limit = LADDER_FIT_AUTO_ACCEPT_RULES[LADDER_FIT_PROFILE_CLONALITY_LIZ500]["max_abs_error_bp"]
    for i in outliers:
        # Predict from the two nearest other assignments. Both must support
        # the same alternative within half the allowed sizing error.
        neighbors = np.argsort(np.abs(offsets - offsets[i]))[1:3]
        predictions = core[neighbors] + offsets[i] - offsets[neighbors]
        tolerance = limit * np.abs((offsets[i] - offsets[neighbors]) / (sizes[i+3] - expected[neighbors+3]))
        if np.any(np.abs(predictions - core[i]) <= tolerance):
            continue
        alternatives = peaks[np.all(np.abs(peaks[:, None] - predictions) <= tolerance / 2, axis=1)]
        if alternatives.size:
            return f"LIZ competing peak at {sizes[i+3]:g} bp (selected scan {core[i]:.0f}, alternative {alternatives[0]})"
    return None


def _validate_rust_anchor_selection(
    fsa: FsaFile,
    scan_indices: list[int],
    expected_bps: list[float],
) -> tuple[bool, str]:
    if not scan_indices or len(scan_indices) != len(expected_bps):
        return False, "scan/step length mismatch"

    scans = np.asarray(scan_indices, dtype=float)
    if scans.size < 3:
        return False, "too few anchor points"
    if np.any(np.diff(scans) <= 0):
        return False, "anchors are not strictly increasing"

    span = float(scans[-1] - scans[0])
    gaps = np.diff(scans)
    median_gap = float(np.median(gaps)) if gaps.size else 0.0

    size_standard = _validation_trace_for_fsa(fsa)
    validation_trace = _baseline_correct_for_validation(size_standard)
    anchor_signal = np.asarray(
        [_anchor_intensity(validation_trace, int(v)) for v in scan_indices],
        dtype=float,
    )
    median_signal = float(np.nanmedian(anchor_signal)) if anchor_signal.size else float("nan")

    is_gs500rox = _is_gs500rox_ladder(fsa, expected_bps)
    is_rox = _is_rox_ladder(fsa, expected_bps)
    if is_gs500rox:
        if scans[0] < GS500ROX_ABSOLUTE_TIME_MIN:
            return False, f"GS500ROX first anchor before absolute scan limit ({scans[0]:.0f})"
        if scans[-1] > GS500ROX_ABSOLUTE_TIME_MAX:
            return False, f"GS500ROX last anchor beyond absolute scan limit ({scans[-1]:.0f})"
        in_hard = np.logical_and(scans >= GS500ROX_HARD_TIME_MIN, scans <= GS500ROX_HARD_TIME_MAX)
        hard_fraction = float(np.mean(in_hard)) if scans.size else 0.0
        if hard_fraction < GS500ROX_MIN_HARD_WINDOW_FRACTION:
            return False, f"GS500ROX anchors mostly outside expected time window ({hard_fraction:.2f})"
        if scans[0] > GS500ROX_MAX_FIRST_ANCHOR:
            return False, f"GS500ROX first anchor too late ({scans[0]:.0f})"
        if not (GS500ROX_PREFERRED_TIME_MIN <= float(np.median(scans)) <= GS500ROX_PREFERRED_TIME_MAX):
            return False, f"GS500ROX median anchor outside preferred window ({np.median(scans):.0f})"
        if span < GS500ROX_MIN_SPAN:
            return False, f"GS500ROX anchor span too small ({span:.0f})"
        if median_gap < GS500ROX_MIN_MEDIAN_GAP:
            return False, f"GS500ROX anchors too tightly clustered (median gap {median_gap:.1f})"
        if np.isfinite(median_signal) and median_signal < 20.0:
            return False, f"GS500ROX anchor signal too weak (median {median_signal:.1f})"
        return True, "GS500ROX anchor checks passed"

    if is_rox:
        in_hard = np.logical_and(scans >= ROX_HARD_TIME_MIN, scans <= ROX_HARD_TIME_MAX)
        hard_fraction = float(np.mean(in_hard)) if scans.size else 0.0
        if hard_fraction < ROX_MIN_HARD_WINDOW_FRACTION:
            return False, f"ROX anchors mostly outside expected time window ({hard_fraction:.2f})"
        if scans[0] > ROX_MAX_FIRST_ANCHOR:
            return False, f"ROX first anchor too late ({scans[0]:.0f})"
        if not (ROX_PREFERRED_TIME_MIN <= float(np.median(scans)) <= ROX_PREFERRED_TIME_MAX):
            return False, f"ROX median anchor outside preferred window ({np.median(scans):.0f})"
        if span < ROX_MIN_SPAN:
            return False, f"ROX anchor span too small ({span:.0f})"
        if median_gap < ROX_MIN_MEDIAN_GAP:
            return False, f"ROX anchors too tightly clustered (median gap {median_gap:.1f})"
        if np.isfinite(median_signal) and median_signal < 45.0:
            return False, f"ROX anchor signal too weak (median {median_signal:.1f})"
        return True, "ROX anchor checks passed"

    in_hard = np.logical_and(scans >= LIZ_HARD_TIME_MIN, scans <= LIZ_HARD_TIME_MAX)
    hard_fraction = float(np.mean(in_hard)) if scans.size else 0.0
    if hard_fraction < LIZ_MIN_HARD_WINDOW_FRACTION:
        return False, f"LIZ anchors mostly outside expected time window ({hard_fraction:.2f})"
    if scans[0] > LIZ_MAX_FIRST_ANCHOR:
        return False, f"LIZ first anchor too late ({scans[0]:.0f})"
    if span < LIZ_MIN_SPAN:
        return False, f"LIZ anchor span too small ({span:.0f})"
    if median_gap < LIZ_MIN_MEDIAN_GAP:
        return False, f"LIZ anchors too tightly clustered (median gap {median_gap:.1f})"
    if np.isfinite(median_signal) and median_signal < 35.0:
        return False, f"LIZ anchor signal too weak (median {median_signal:.1f})"

    # A missing 50 bp peak can lower the early median enough to bypass
    # every relative start check. Never calibrate against a flat baseline.
    if getattr(fsa, "analysis_id", None) == "clonality" and getattr(fsa, "ladder", None) == "LIZ500_250":
        for bp, scan in zip(expected_bps, scan_indices):
            window = validation_trace[max(0, int(scan) - 1):int(scan) + 2]
            if not np.any(window > 0):
                return False, f"LIZ anchor has no signal at {bp:g} bp"

        conflict = _liz_peak_conflict(scans, expected_bps, validation_trace)
        if conflict:
            return False, conflict

    early_anchor_waiver = _liz_core_supports_early_anchor_waiver(
        scans, np.asarray(expected_bps, dtype=float), validation_trace,
    )

    # LIZ control failures often start by missing the 35/50 bp anchors and
    # replacing them with low baseline shoulders or dye blobs. Tighten the
    # first-anchor checks so these fits are rejected before hydration.
    def check_start_failure(reason: str) -> tuple[bool, str]:
        if _clonality_liz_range_supported(fsa, scans, np.asarray(expected_bps), validation_trace):
            return True, _LIZ_RANGE_NOTE
        return False, reason

    first_signals = anchor_signal[: min(3, anchor_signal.size)]
    relaxed_external_liz_first_anchor = False
    if first_signals.size:
        first_signal = float(first_signals[0])
        median_first_signal = float(np.nanmedian(first_signals))
        relaxed_external_liz_first_anchor = (
            _flt3_liz_override_enabled()
            and np.isfinite(first_signal)
            and np.isfinite(median_first_signal)
            and first_signal >= 100.0
        )
        if first_signal < 55.0:
            return False, f"LIZ first anchor too weak ({first_signal:.1f})"
        if (
            np.isfinite(median_first_signal)
            and first_signal < median_first_signal * 0.55
            and not relaxed_external_liz_first_anchor
            and not early_anchor_waiver
        ):
            return check_start_failure(f"LIZ first anchor too weak relative to early ladder ({first_signal:.1f})")

    first_anchor = int(round(float(scans[0])))
    second_anchor = int(round(float(scans[1])))
    if 0 <= first_anchor < validation_trace.size:
        first_height = float(validation_trace[first_anchor])
        local_window = validation_trace[max(0, first_anchor - 20): min(validation_trace.size, second_anchor + 1)]
        if local_window.size:
            local_max = float(np.max(local_window))
            if (
                first_height < max(35.0, local_max * 0.20)
                and not relaxed_external_liz_first_anchor
                and not early_anchor_waiver
            ):
                return check_start_failure(f"LIZ first anchor looks like baseline ({first_height:.1f} vs local max {local_max:.1f})")

    first_gap = float(scans[1] - scans[0]) if scans.size >= 2 else float("inf")
    if first_gap > 95.0 and not early_anchor_waiver and not (_flt3_liz_override_enabled() and first_gap <= 160.0):
        return check_start_failure(f"LIZ first gap too large ({first_gap:.1f})")

    return True, "LIZ anchor checks passed"


def _allow_guardrail_review_hydration(
    fsa: FsaFile,
    reason: str,
    review_assessment: dict[str, Any] | None,
    model_preview: dict[str, Any] | None,
    scan_indices: list[int],
    expected_bps: list[float],
) -> bool:
    if not isinstance(review_assessment, dict) or not isinstance(model_preview, dict):
        return False

    qc_metrics = model_preview.get("qc_metrics")
    if not isinstance(qc_metrics, dict):
        return False
    if len(scan_indices) != len(expected_bps):
        return False
    if not bool(qc_metrics.get("monotonic_on_ladder", False)):
        return False

    if _is_gs500rox_ladder(fsa, expected_bps):
        linear_max = float(qc_metrics.get("linear_trend_max_abs_error_bp", float("inf")))
        linear_mean = float(qc_metrics.get("linear_trend_mean_abs_error_bp", float("inf")))
        linear_r2 = float(qc_metrics.get("linear_trend_r2", float("-inf")))
        max_abs_error_bp = float(qc_metrics.get("max_abs_error_bp", float("inf")))

        if not (
            np.isfinite(linear_max)
            and np.isfinite(linear_mean)
            and np.isfinite(linear_r2)
            and np.isfinite(max_abs_error_bp)
        ):
            return False
        if len(scan_indices) != len(expected_bps) or len(scan_indices) < 16:
            return False

        first_anchor = float(scan_indices[0]) if scan_indices else float("inf")
        last_anchor = float(scan_indices[-1]) if scan_indices else float("-inf")
        if last_anchor > GS500ROX_ABSOLUTE_TIME_MAX:
            return False
        span = last_anchor - first_anchor
        lower_reason = reason.lower()
        acceptable_linear = (
            linear_max <= 6.0
            and linear_mean <= 3.0
            and linear_r2 >= 0.9985
            and max_abs_error_bp <= 1.0
        )
        strict_span = span >= GS500ROX_MIN_SPAN and last_anchor >= 4500.0
        compact_3730_span = (
            span >= 2480.0
            and last_anchor >= 3900.0
            and first_anchor <= 1600.0
        )
        acceptable_span = strict_span or compact_3730_span
        acceptable_guardrail_reason = (
            "first anchor too late" in lower_reason
            or "anchor span too small" in lower_reason
            or "blob" in lower_reason
            or "weak_start_region" in lower_reason
        )
        if not (
            acceptable_linear
            and acceptable_span
            and acceptable_guardrail_reason
            and first_anchor <= 2000.0
        ):
            return False

        log(
            f"[RUST REVIEW] Accepting guarded GS500ROX fit for {fsa.file_name} despite anchor warning: {reason}. "
            "The fit remains Rust-owned and avoids Python fallback blob/tail remapping."
        )
        return True

    if _is_rox_ladder(fsa, expected_bps):
        linear_max = float(qc_metrics.get("linear_trend_max_abs_error_bp", float("inf")))
        linear_mean = float(qc_metrics.get("linear_trend_mean_abs_error_bp", float("inf")))
        linear_r2 = float(qc_metrics.get("linear_trend_r2", float("-inf")))
        max_abs_error_bp = float(qc_metrics.get("max_abs_error_bp", float("inf")))

        if not (
            np.isfinite(linear_max)
            and np.isfinite(linear_mean)
            and np.isfinite(linear_r2)
            and np.isfinite(max_abs_error_bp)
        ):
            return False
        if len(scan_indices) < 19:
            return False

        acceptable_linear = (
            linear_max <= 8.0
            and linear_mean <= 3.0
            and linear_r2 >= 0.9985
            and max_abs_error_bp <= 1.5
        )
        if not acceptable_linear:
            return False

        lower_reason = reason.lower()
        if "first anchor too late" not in lower_reason and "anchor signal too weak" not in lower_reason:
            return False

        log(
            f"[RUST REVIEW] Accepting guarded ROX fit for {fsa.file_name} despite anchor warning: {reason}. "
            "The fit remains Rust-owned and may still be marked for review downstream."
        )
        return True

    return False


def run_ladder_fit_hybrid(fsa: FsaFile, analysis_kind: str) -> FsaFile | None:
    """
    Run the Rust engine against the FSA file. Strategy order:
    1. in-process `fraggler_kernels` wheel (no subprocess, no tmp files)
    2. persistent Rust worker via subprocess stdio (POSIX only)
    3. standalone `fraggler-cli` subprocess with JSON request
    Returns the FsaFile annotated with Rust engine output, or None.
    """
    # Fast path: fraggler_kernels wheel (in-process Rust, abi3 stable).
    if _in_process_native_wheel_is_available():
        started = time.monotonic()
        try:
            res = _run_in_process_wheel_once(fsa, analysis_kind)
        except Exception as exc:
            log(f"[RUST] in-process wheel raised: {exc}")
            res = None
        if isinstance(res, dict):
            elapsed = time.monotonic() - started
            _increment_rust_engine_stat("worker_hits")
            log(
                f"[RUST] In-process kernel finished in {elapsed:.2f}s for {fsa.file_name}"
            )
            return _apply_rust_result_to_fsa(fsa, res)
        # otherwise, fall through to the legacy subprocess path

    cli_bin = _resolve_cli_bin()
    if not cli_bin or not cli_bin.exists():
        _log_rust_cli_missing_once(fsa=Path(fsa.file))
        return None

    fsa_path = Path(fsa.file)
    timeout_seconds = max(_rust_timeout_seconds(analysis_kind), 1)
    started = time.monotonic()
    cached = _get_cached_rust_result(fsa_path, analysis_kind)
    if isinstance(cached, dict):
        elapsed = time.monotonic() - started
        _increment_rust_engine_stat("cache_hits")
        log(f"[RUST] Using prewarmed worker result for {fsa.file_name} after {elapsed:.1f}s")
        return _apply_rust_result_to_fsa(fsa, cached)

    worker = _get_rust_worker()
    if worker is not None:
        worker_response = worker.request(fsa_path, analysis_kind, timeout_seconds)
        if worker_response and worker_response.get("ok") and worker_response.get("result"):
            elapsed = time.monotonic() - started
            _increment_rust_engine_stat("worker_hits")
            log(f"[RUST] Worker finished in {elapsed:.1f}s for {fsa.file_name}")
            res = worker_response["result"]
        else:
            if worker_response and worker_response.get("error"):
                elapsed = time.monotonic() - started
                log(f"[RUST ERROR] Worker failed after {elapsed:.1f}s for {fsa.file_name}: {worker_response['error']}")
            _invalidate_rust_worker()
            res = None
    else:
        res = None

    if res is None:
        res = _run_cli_once(cli_bin, fsa_path, analysis_kind, fsa.file_name)
        if res is None:
            _increment_rust_engine_stat("failures")
            return None
        _increment_rust_engine_stat("cli_hits")

    return _apply_rust_result_to_fsa(fsa, res)


def _run_cli_once(cli_bin: Path, fsa_path: Path, analysis_kind: str, file_name: str) -> dict[str, Any] | None:
    with tempfile.TemporaryDirectory(prefix="fraggler_hybrid_") as tdir:
        tdir_path = Path(tdir)
        from config import APP_SETTINGS
        skip_html_reports = APP_SETTINGS.get("engine", {}).get("skip_html_reports", False)

        req = {
            "contract_version": {"major": 1, "minor": 0},
            "run_kind": "analyze",
            "analysis_kind": analysis_kind,
            "correlation_id": "00000000-0000-0000-0000-000000000000",
            "inputs": {
                "paths": [str(fsa_path)],
                "manifest_path": None,
                "report_source_path": None
            },
            "output": {
                "root_dir": str(tdir_path),
                "report_dir": None,
                "artifacts_dir": None
            },
            "options": {
                "max_workers": 1,
                "deterministic": True,
                "emit_compact_json": True,
                "open_reports_in_browser": False,
                "shadow_reference_python": False,
                "skip_html_reports": skip_html_reports,
                "extra": {}
            }
        }
        
        req_path = tdir_path / "req.json"
        with open(req_path, "w") as f:
            json.dump(req, f)

        cmd = [str(cli_bin), "analyze", "--json-request", str(req_path)]
        import time
        start_time = time.monotonic()
        timeout_seconds = max(_rust_timeout_seconds(analysis_kind), 1)
        try:
            subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                check=True,
                timeout=timeout_seconds,
                stdin=subprocess.DEVNULL,
                **_windows_subprocess_kwargs(),
            )
            elapsed = time.monotonic() - start_time
            log(f"[RUST] Engine finished in {elapsed:.1f}s for {file_name}")
        except subprocess.TimeoutExpired as e:
            log(
                f"[RUST ERROR] CLI timed out after {timeout_seconds}s for {file_name}. "
                f"Stderr: {e.stderr}"
            )
            return None
        except subprocess.CalledProcessError as e:
            log(f"[RUST ERROR] CLI failed with code {e.returncode} for {file_name}. Stderr: {e.stderr}")
            return None

        summary_path = tdir_path / "analyze_summary.json"
        if not summary_path.exists():
            log("[RUST ERROR] Missing analyze_summary.json from Rust engine.")
            return None

        try:
            with open(summary_path, "r", encoding="utf-8") as f:
                results = json.load(f)
        except Exception as e:
            log(f"[RUST ERROR] Failed to parse analyze_summary.json: {e}")
            return None
            
        if not results:
            log("[RUST ERROR] results is empty")
            return None
        return results[0]


def _apply_rust_result_to_fsa(fsa: FsaFile, res: dict[str, Any]) -> FsaFile | None:
    review_assessment = res.get("ladder_review_assessment")
    if isinstance(review_assessment, dict):
        fsa.rust_ladder_review_assessment = review_assessment
        fsa.rust_review_reason_codes = list(review_assessment.get("reason_codes") or [])
        fsa.rust_review_primary_reason = review_assessment.get("primary_reason")
        fsa.rust_review_summary = str(review_assessment.get("summary") or "")
        fsa.rust_selected_baseline_like_anchor_count = int(
            review_assessment.get("selected_baseline_like_anchor_count") or 0
        )
        fsa.rust_selected_cleaner_neighbor_count = int(
            review_assessment.get("selected_cleaner_neighbor_count") or 0
        )
        fsa.rust_selected_strong_baseline_anchor_count = int(
            review_assessment.get("selected_strong_baseline_anchor_count") or 0
        )
    detected_ladder = res.get("ladder")
    if isinstance(detected_ladder, str) and detected_ladder:
        fsa.rust_detected_ladder = detected_ladder
    size_standard_guess = res.get("size_standard_channel_guess")
    if isinstance(size_standard_guess, str) and size_standard_guess:
        fsa.rust_size_standard_channel = size_standard_guess
    flt3_preview = res.get("flt3_preview")
    if isinstance(flt3_preview, dict):
        fsa.rust_flt3_preview = flt3_preview
    ladder_peak_preview = res.get("ladder_peak_preview")
    if isinstance(ladder_peak_preview, list):
        fsa.rust_ladder_peak_preview = ladder_peak_preview
    clonality_preview = res.get("clonality_preview")
    if isinstance(clonality_preview, dict):
        fsa.rust_clonality_preview = clonality_preview

    requested_ladder = str(getattr(fsa, "ladder", "") or "").strip().upper()
    requested_channel = str(getattr(fsa, "size_standard_channel", "") or "").strip().upper()
    contract_errors = []
    if requested_ladder and str(detected_ladder or "").strip().upper() != requested_ladder:
        contract_errors.append(f"requested ladder {requested_ladder}, native ladder {detected_ladder}")
    if requested_channel and str(size_standard_guess or "").strip().upper() != requested_channel:
        contract_errors.append(
            f"requested size-standard channel {requested_channel}, native channel {size_standard_guess}"
        )
    if contract_errors:
        reason = "; ".join(contract_errors)
        reason_codes = list(getattr(fsa, "rust_review_reason_codes", []) or [])
        if "rust_ladder_contract_mismatch" not in reason_codes:
            reason_codes.append("rust_ladder_contract_mismatch")
        fsa.rust_guardrail_review_required = True
        fsa.ladder_review_required = True
        fsa.rust_review_reason_codes = reason_codes
        fsa.rust_review_primary_reason = "rust_ladder_contract_mismatch"
        fsa.rust_review_summary = reason
        fsa.rust_ladder_review_assessment = {
            **(review_assessment if isinstance(review_assessment, dict) else {}),
            "suggested_review": True,
            "reason_codes": reason_codes,
            "primary_reason": "rust_ladder_contract_mismatch",
            "summary": reason,
        }
        log(f"[RUST GUARDRAIL] Rejected ladder contract for {fsa.file_name}: {reason}")
        return None

    fit_preview = res.get("ladder_fit_preview")
    if not fit_preview:
        log("[RUST ERROR] ladder_fit_preview missing")
        return None
    search_tier = str(fit_preview.get("search_tier") or "").strip()
    if search_tier:
        fsa.rust_ladder_fit_tier = search_tier
    strong_baseline_anchor_count = int(
        getattr(fsa, "rust_selected_strong_baseline_anchor_count", 0) or 0
    )
    if strong_baseline_anchor_count >= 2:
        fsa.rust_guardrail_review_required = True
        fsa.ladder_review_required = True
        log(
            f"[RUST GUARDRAIL] Rejected automatic ladder hydration for {fsa.file_name}: "
            f"{strong_baseline_anchor_count} selected anchors have strong baseline-noise signatures. "
            "A saved manual ladder adjustment may still be applied; otherwise explicit review is required."
        )
        return None

    refinement = fit_preview.get("refinement")
    if refinement and refinement.get("refined_scan_indices"):
        scan_indices = refinement["refined_scan_indices"]
    else:
        scan_indices = fit_preview.get("best_scan_indices", [])

    if not scan_indices:
        log(f"[RUST ERROR] scan_indices empty for {fsa.file_name}")
        if res and isinstance(res, dict) and res.get("stderr"):
            log(f"[RUST DIAG] Stderr: {res.get('stderr').strip()}")
        return None

    model_preview = fit_preview.get("sizing_model")
    if not model_preview or not model_preview.get("predicted_ladder_basepairs"):
        log("[RUST ERROR] model_preview missing predicted_ladder_basepairs")
        return None

    expected_bps = model_preview["predicted_ladder_basepairs"]
    if len(scan_indices) != len(expected_bps):
        log(
            f"[RUST ERROR] Mismatch between selected scan indices ({len(scan_indices)}) "
            f"and predicted basepairs ({len(expected_bps)})."
        )
        return None

    ok, reason = _validate_rust_anchor_selection(fsa, scan_indices, expected_bps)
    fsa.liz_range_validation_note = reason if ok and reason == _LIZ_RANGE_NOTE else ""
    if not ok:
        if not _allow_guardrail_review_hydration(
            fsa,
            reason,
            review_assessment if isinstance(review_assessment, dict) else None,
            model_preview if isinstance(model_preview, dict) else None,
            scan_indices,
            expected_bps,
        ):
            reason_codes = list(getattr(fsa, "rust_review_reason_codes", []) or [])
            if "rust_anchor_validation_failed" not in reason_codes:
                reason_codes.append("rust_anchor_validation_failed")
            existing_summary = str(getattr(fsa, "rust_review_summary", "") or "").strip()
            failure_summary = f"Anchor validation failed: {reason}"
            summary = f"{existing_summary} {failure_summary}".strip()
            fsa.rust_review_reason_codes = reason_codes
            fsa.rust_review_primary_reason = reason
            fsa.rust_review_summary = summary
            fsa.rust_ladder_review_assessment = {
                **(review_assessment if isinstance(review_assessment, dict) else {}),
                "suggested_review": True,
                "reason_codes": reason_codes,
                "primary_reason": reason,
                "summary": summary,
            }
            log(
                f"[RUST GUARDRAIL] Rejected anchor set for {fsa.file_name}: {reason}. "
                "Returning control to the runtime without Python rescue."
            )
            return None
        fsa.rust_guardrail_review_required = True
        fsa.ladder_review_required = True
        fsa.rust_review_primary_reason = reason
        reason_codes = list(getattr(fsa, "rust_review_reason_codes", []) or [])
        if "guarded_gs500rox_anchor_family" not in reason_codes:
            reason_codes.append("guarded_gs500rox_anchor_family")
        fsa.rust_review_reason_codes = reason_codes
        existing_summary = str(getattr(fsa, "rust_review_summary", "") or "")
        fsa.rust_review_summary = (
            f"{existing_summary}; Guardrail accepted for manual review: {reason}"
            if existing_summary
            else f"Guardrail accepted for manual review: {reason}"
        )

    fsa.best_size_standard = np.array(scan_indices, dtype=float)
    fsa.ladder_steps = np.array(expected_bps, dtype=float)
    fsa.expected_ladder_steps = np.array(expected_bps, dtype=float)
    normalized_size_standard = _normalized_size_standard_trace_for_fsa(fsa)
    if normalized_size_standard.size:
        raw_size_standard = _validation_trace_for_fsa(fsa)
        fsa.size_standard_raw = np.asarray(raw_size_standard, dtype=float).copy()
        fsa.size_standard = normalized_size_standard
        fsa.size_standard_baseline_corrected = True
        fsa.size_standard_baseline_method = "rolling_quantile_peak_preserving"

    hydrated = _apply_rust_sizing_model_to_fsa(fsa, scan_indices, expected_bps, model_preview)
    if hydrated is not None:
        return hydrated

    if rust_owned_ladder_enabled():
        log(
            f"[RUST REVIEW] Rust sizing model could not hydrate {fsa.file_name}; "
            "Rust-owned ladder mode will not replace the selected anchors with Python."
        )
        return None

    try:
        fsa = fit_size_standard_to_ladder(fsa)
    except Exception as e:
        log(f"[HYBRID ERROR] fit_size_standard_to_ladder failed: {e}")
        return None

    return fsa
