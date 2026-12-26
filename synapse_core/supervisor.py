"""Bounded subprocess I/O and lifetime management for an owned process tree."""
from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass
import os
import signal
import subprocess
import sys
import threading
import time


class CancellationToken:
    def __init__(self):
        self._lock = threading.Lock()
        self._event = threading.Event()
        self._killers = set()

    def cancel(self):
        with self._lock:
            if self._event.is_set():
                return
            self._event.set()
            callbacks, self._killers = self._killers, set()
        for fn in callbacks:
            with suppress(Exception):
                fn()

    def is_cancelled(self):
        return self._event.is_set()

    def register_killer(self, fn):
        """Return a detacher so a long-lived token cannot retain finished jobs."""
        with self._lock:
            cancelled = self._event.is_set()
            if not cancelled:
                self._killers.add(fn)
        if cancelled:
            fn()

        def detach():
            with self._lock:
                self._killers.discard(fn)
        return detach


@dataclass
class SupervisedResult:
    exit_code: int
    stdout: str
    stderr: str
    duration_sec: float
    timed_out: bool = False
    cancelled: bool = False


if sys.platform == "win32":
    import ctypes as ct
    from ctypes import wintypes as wt

    class _BasicLimits(ct.Structure):
        _fields_ = [
            ("process_time", ct.c_int64), ("job_time", ct.c_int64), ("flags", wt.DWORD),
            ("min_ws", ct.c_size_t), ("max_ws", ct.c_size_t), ("active", wt.DWORD),
            ("affinity", ct.c_size_t), ("priority", wt.DWORD), ("scheduling", wt.DWORD),
        ]

    class _ExtendedLimits(ct.Structure):
        _fields_ = [("basic", _BasicLimits), ("io", ct.c_uint64 * 6), ("memory", ct.c_size_t * 4)]

    class _ThreadEntry(ct.Structure):
        _fields_ = [(name, wt.DWORD) for name in
                    ("size", "usage", "tid", "pid", "base", "delta", "flags")]

    def _api(name, result, *args):
        fn = getattr(ct.windll.kernel32, name)
        fn.restype, fn.argtypes = result, args
        return fn

    _create = _api("CreateJobObjectW", wt.HANDLE, ct.c_void_p, wt.LPCWSTR)
    _set = _api("SetInformationJobObject", wt.BOOL, wt.HANDLE, ct.c_int, ct.c_void_p, wt.DWORD)
    _assign = _api("AssignProcessToJobObject", wt.BOOL, wt.HANDLE, wt.HANDLE)
    _terminate = _api("TerminateJobObject", wt.BOOL, wt.HANDLE, wt.UINT)
    _close = _api("CloseHandle", wt.BOOL, wt.HANDLE)
    _snapshot = _api("CreateToolhelp32Snapshot", wt.HANDLE, wt.DWORD, wt.DWORD)
    _first = _api("Thread32First", wt.BOOL, wt.HANDLE, ct.POINTER(_ThreadEntry))
    _next = _api("Thread32Next", wt.BOOL, wt.HANDLE, ct.POINTER(_ThreadEntry))
    _open_thread = _api("OpenThread", wt.HANDLE, wt.DWORD, wt.BOOL, wt.DWORD)
    _resume = _api("ResumeThread", wt.DWORD, wt.HANDLE)

    def _attach_job(proc):
        job = _create(None, None)
        if job:
            limits = _ExtendedLimits()
            limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if _set(job, 9, ct.byref(limits), ct.sizeof(limits)) and _assign(job, int(proc._handle)):
                return job
            _close(job)
        return None

    def _resume_child(pid):
        # Popen closes the primary thread handle, so reopen it while suspended.
        snapshot = _snapshot(4, 0)  # TH32CS_SNAPTHREAD
        if snapshot == wt.HANDLE(-1).value:
            raise ct.WinError()
        try:
            entry = _ThreadEntry()
            entry.size = ct.sizeof(entry)
            found = _first(snapshot, ct.byref(entry))
            while found:
                if entry.pid == pid:
                    thread = _open_thread(2, False, entry.tid)  # THREAD_SUSPEND_RESUME
                    if thread:
                        try:
                            if _resume(thread) != 0xFFFFFFFF:
                                return
                        finally:
                            _close(thread)
                entry.size = ct.sizeof(entry)
                found = _next(snapshot, ct.byref(entry))
            raise OSError("Unable to resume supervised child")
        finally:
            _close(snapshot)


def _stop_tree(proc, job):
    if sys.platform == "win32":
        if job:
            _terminate(job, 1)
            _close(job)
        elif proc.poll() is None:
            with suppress(OSError, subprocess.SubprocessError):
                subprocess.run([os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "taskkill.exe"),
                                "/F", "/T", "/PID", str(proc.pid)], shell=False, timeout=5,
                               capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
    else:
        with suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGTERM)
            time.sleep(0.15)
            os.killpg(proc.pid, signal.SIGKILL)
    if proc.poll() is None:
        with suppress(ProcessLookupError):
            proc.kill()


class ProcessSupervisor:
    @staticmethod
    def run(argv, *, cwd, env=None, stdin_text=None, timeout=240, cancel_token=None,
            on_stdout_line=None, max_capture_bytes=2_000_000) -> SupervisedResult:
        if not argv or isinstance(argv, (str, bytes)) or max_capture_bytes < 0:
            raise ValueError("Expected an argv sequence and nonnegative capture limit")
        if cancel_token and cancel_token.is_cancelled():
            return SupervisedResult(-1, "", "", 0.0, cancelled=True)
        started = time.monotonic()
        stop = threading.Event()
        errors = []
        out, err = bytearray(), bytearray()
        threads = []
        job = detach = None
        timed_out = cancelled = False
        windows = sys.platform == "win32"
        proc = subprocess.Popen(
            argv, cwd=cwd, env=env, shell=False, start_new_session=not windows,
            creationflags=(0x4 | subprocess.CREATE_NO_WINDOW) if windows else 0,  # CREATE_SUSPENDED
            stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )

        def drain(pipe, capture, callback=None):
            pending = bytearray()
            try:
                while chunk := pipe.read1(65536):
                    capture.extend(chunk)
                    if len(capture) > max_capture_bytes:
                        del capture[:len(capture) - max_capture_bytes]
                    if callback is None or stop.is_set():
                        continue
                    parts = chunk.split(b"\n")
                    for idx, part in enumerate(parts):
                        pending.extend(part)
                        if len(pending) > max(65536, max_capture_bytes):
                            raise ValueError("Engine protocol line exceeds capture limit")
                        if idx < len(parts) - 1:
                            callback(pending.decode("utf-8", "replace").rstrip("\r"))
                            pending.clear()
                if pending and not stop.is_set():
                    callback(pending.decode("utf-8", "replace"))
            except BaseException as exc:
                errors.append(exc)
                stop.set()

        def feed():
            try:
                with proc.stdin:
                    proc.stdin.write(stdin_text.encode("utf-8"))
            except BrokenPipeError:
                pass
            except BaseException as exc:
                errors.append(exc)
                stop.set()

        def spawn(fn, *args):
            thread = threading.Thread(target=fn, args=args, daemon=True)
            thread.start()
            threads.append(thread)

        try:
            if windows:
                job = _attach_job(proc)
                _resume_child(proc.pid)
            if cancel_token:
                detach = cancel_token.register_killer(stop.set)
            spawn(drain, proc.stdout, out, on_stdout_line)
            spawn(drain, proc.stderr, err)
            if proc.stdin:
                spawn(feed)
            while proc.poll() is None:
                if stop.is_set():
                    break
                if timeout and timeout > 0 and time.monotonic() - started >= timeout:
                    timed_out = True
                    stop.set()
                    break
                stop.wait(0.025)
        finally:
            if detach:
                detach()
            cancelled = bool(cancel_token and cancel_token.is_cancelled())
            try:
                # Close the tree even on normal exit: a descendant may own a pipe.
                _stop_tree(proc, job)
            finally:
                proc.wait()
                for thread in threads:
                    thread.join(timeout=3)
                for pipe in (proc.stdin, proc.stdout, proc.stderr):
                    if pipe and not pipe.closed:
                        with suppress(OSError):
                            pipe.close()
        if errors and not (cancelled or timed_out):
            raise errors[0]
        return SupervisedResult(proc.returncode, out.decode("utf-8", "replace"),
                                err.decode("utf-8", "replace"), time.monotonic() - started,
                                timed_out, cancelled)
