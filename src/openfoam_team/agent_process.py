"""Bounded Agent subprocesses with cancellation of their whole process group."""

import os
import signal
import subprocess
import threading


def run_agent(command, *, input, text, stdout, stderr, env, check, timeout):
    process = subprocess.Popen(
        command,
        stdin=subprocess.PIPE,
        stdout=stdout,
        stderr=stderr,
        text=text,
        env=env,
        start_new_session=True,
    )
    previous = None

    def cancelled(signum, frame):
        raise SystemExit(128 + signum)

    if threading.current_thread() is threading.main_thread():
        previous = signal.signal(signal.SIGTERM, cancelled)
    try:
        _, errors = process.communicate(input=input, timeout=timeout)
        return subprocess.CompletedProcess(command, process.returncode, stderr=errors)
    finally:
        # A CLI can exit while a tool it spawned is still alive. The session
        # belongs solely to this invocation, so do not leave those tools behind.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None:
                stream.close()
        if previous is not None:
            signal.signal(signal.SIGTERM, previous)
