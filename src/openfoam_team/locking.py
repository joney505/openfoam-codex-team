"""One cooperative lock for workflow and runtime configuration writers."""

from contextlib import contextmanager
from functools import wraps
from pathlib import Path
import fcntl


@contextmanager
def case_lock(case_dir: Path):
    path = case_dir / "task" / ".runtime" / "case-operation.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError(
                "算例已有工作流或配置修改正在执行，请稍后重试。"
            ) from exc
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def serialized_case(function):
    @wraps(function)
    def wrapped(case_dir, *args, **kwargs):
        with case_lock(Path(case_dir)):
            return function(case_dir, *args, **kwargs)

    return wrapped
