"""Persistent verification-only subprocess with a whole-job deadline.

The qualified Linux server kills the worker's process group (including Node)
on timeout/crash. No signing identity, media bytes or expected ID crosses IPC.
"""
import math
import os
from pathlib import Path
import queue
import re
import signal
import subprocess
import sys
import threading
import time

from ariadne_mark.errors import AriadneError, UnsupportedMedia, VerificationTimeout, WorkerFailure, C2paRuntimeMismatch
from ariadne_mark.verifier_worker import MAX_MESSAGE, read_message, send_message


STDERR_TAIL = 8192


def _class_name(value):
    """A bare exception class name, or 'unknown'; never other worker text."""
    return value if isinstance(value, str) and re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,63}', value) else 'unknown'


def _crash_class(tail):
    """Class name from the last Python traceback in the worker's stderr.

    The first unindented line after the header starts with the class; the
    message that follows it can contain file names and is dropped.
    """
    _, header, trace = tail.decode(errors='replace').rpartition('Traceback (most recent call last):')
    line = next((l for l in trace.splitlines() if l and not l[0].isspace()), '') if header else ''
    return _class_name(line.split(':')[0].strip().rpartition('.')[2])


class IsolatedVerifier:
    identity = None

    def __init__(self, *, registry=None, trust_anchors=None, threads=2, timeout=180, tsa_trust_anchors=None, verification_scope="all", _command=None):
        if type(threads) is not int or not 1 <= threads <= 64:
            raise ValueError('threads must be1–64')
        if type(timeout) not in (float, int) or not math.isfinite(timeout) or not 0 < timeout <= 3600:
            raise ValueError('verification timeout must be finite and between0 and3600seconds')
        from ariadne_mark.registry import Registry
        self.registry = Registry(Path(registry), read_only=True) if registry else None
        self.trust_anchors = Path(trust_anchors) if trust_anchors else None
        self.tsa_trust_anchors = Path(tsa_trust_anchors) if tsa_trust_anchors else None
        self.timeout = timeout
        from ariadne_mark.verification.scope import normalize_scope
        schemes = normalize_scope(verification_scope)
        self.verification_scope = schemes
        self._config = {'verification_schemes': list(schemes), 'threads': threads, 'registry': str(Path(registry).resolve()) if registry else None,
                        'trust_anchors': str(self.trust_anchors.absolute()) if self.trust_anchors else None,
                        'tsa_trust_anchors': str(self.tsa_trust_anchors.absolute()) if self.tsa_trust_anchors else None}
        self._builtin_worker = _command is None
        self._command = _command or [sys.executable, '-m', 'ariadne_mark.verifier_worker']
        self._lock = threading.RLock()
        self._process = None
        self._events = None
        self._reader = None
        self._request_id = 0
        self._closed = False
        self._owner = os.getpid()

    def check_runtime(self):
        if os.getpid() != self._owner:
            raise AriadneError('Create a verification service in each process after forking')
        with self._lock:
            if self._closed:
                raise AriadneError('Verification service is closed')
            if self._builtin_worker:
                from ariadne_mark.c2pa_runtime import require_runtime
                require_runtime()
            was_running = self._process is not None
            try:
                self._start(time.monotonic() + self.timeout)
            except (VerificationTimeout, C2paRuntimeMismatch):
                raise
            except Exception as exc:
                raise self._failure('Verification worker did not initialize', 'worker_start', exc) from None
            finally:
                # A preflight probe must not leak a child if later HTTP config
                # or binding fails. Normal requests retain their resident child.
                if not was_running:
                    self._stop()

    def _receive(self, deadline):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise VerificationTimeout('Verification exceeded its whole-job deadline')
        try:
            value = self._events.get(timeout=remaining)
        except queue.Empty:
            raise VerificationTimeout('Verification exceeded its whole-job deadline') from None
        if isinstance(value, Exception):
            raise AriadneError('Verification worker channel failed') from None
        return value

    def _start(self, deadline):
        if self._process is not None:
            return
        events = queue.Queue()
        self._tail = tail = bytearray()
        process = subprocess.Popen(self._command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, start_new_session=os.name == 'posix')
        self._process, self._events = process, events
        def drain():
            # Kept in memory only, to name the exception class of a crash.
            try:
                while data := process.stderr.read1(STDERR_TAIL):
                    tail.extend(data)
                    del tail[:-STDERR_TAIL]
            except (OSError, ValueError):
                pass
        self._drain = threading.Thread(target=drain, daemon=True)
        self._drain.start()
        def reader():
            try:
                while True:
                    events.put(read_message(process.stdout, limit=MAX_MESSAGE))
            except Exception as error:
                events.put(error)
        self._reader = threading.Thread(target=reader, daemon=True)
        self._reader.start()
        send_message(process.stdin, self._config)
        ready = self._receive(deadline)
        if ready.get('error') == 'c2pa_runtime_unqualified':
            raise C2paRuntimeMismatch(ready['runtime'])
        if ready != {'ready': True}:
            raise AriadneError('Verification worker did not initialize')

    def verify(self, path):
        if os.getpid() != self._owner:
            raise AriadneError('Create a verification service in each process after forking')
        with self._lock:
            if self._closed:
                raise AriadneError('Verification service is closed')
            deadline = time.monotonic() + self.timeout
            stage = 'worker_start'
            try:
                self._start(deadline)
                stage = 'worker_channel'
                self._request_id += 1
                send_message(self._process.stdin, {'id': self._request_id, 'path': str(Path(path).resolve())})
                result = self._receive(deadline)
                if result.get('id') != self._request_id or ('report' in result) == ('error' in result):
                    raise AriadneError('Verification worker answered out of protocol')
            # Timeout, broken channel or an answer to another request: the
            # worker's state is unknown, so it is killed.
            except (VerificationTimeout, C2paRuntimeMismatch):
                self._stop()
                raise
            except Exception as exc:
                raise self._failure('Verification worker failed', stage, exc) from None
            except BaseException:
                self._stop()
                raise
            # The worker handled a reported failure and is ready for the next
            # request; a restart would only reload the models.
            if result.get('error') == 'unsupported_media':
                raise UnsupportedMedia('Verification worker rejected the file')
            if 'error' in result:
                raise WorkerFailure('Verification worker could not complete the check', stage='worker',
                                    error=_class_name(result.get('error_class')))
            return result['report']

    def _failure(self, message, stage, exc):
        """Stop the worker and describe its end without any of its output."""
        started, code = self._process is not None, self._own_exit()
        self._stop()
        error = _crash_class(bytes(self._tail)) if started else type(exc).__name__
        return WorkerFailure(message, stage=stage, error=error, worker_exit=code)

    def _own_exit(self):
        """Exit status of a worker that ended by itself, else None.

        WNOWAIT leaves the process unreaped: its PID must stay reserved until
        _stop has signalled the group.
        """
        if self._process is None or not hasattr(os, 'waitid'):
            return None
        for _ in range(20):  # the channel closes slightly before the process ends
            try:
                state = os.waitid(os.P_PID, self._process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            except OSError:
                return None
            if state is not None:
                return state.si_status if state.si_code == os.CLD_EXITED else -state.si_status
            time.sleep(.05)
        return None

    def _stop(self):
        # Keep ownership until the group is killed, then reap; no poll/reap
        # before killpg, so an exited leader's PID is not released for reuse.
        process, self._process = self._process, None
        if process is None:
            return
        try:
            if os.name == 'posix':
                os.killpg(process.pid, signal.SIGKILL)
            else:
                process.kill()
        except ProcessLookupError:
            pass
        except PermissionError:
            # macOS may report EPERM for an already-exited empty group. Do
            # not suppress a denied signal to a still-live owned worker.
            if process.poll() is None:
                raise
        process.wait(timeout=5)
        if self._reader is not None:
            self._reader.join(timeout=2)
            self._drain.join(timeout=2)
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None:
                stream.close()

    def close(self):
        if os.getpid() != self._owner:
            return  # Never terminate another process's worker after a fork.
        self._closed = True
        self._stop()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
