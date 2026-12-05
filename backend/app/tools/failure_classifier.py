"""Classify a sandbox test execution — the heart of the zero-false-positive filter.

Only two verdicts can ever become a bug:

* ``assertion`` — the test's oracle failed (``AssertionError``, ``pytest.fail``, ``DID NOT RAISE``).
* ``crash``     — an uncaught exception was raised *inside product code* (the innermost repository frame
  is not the test file).

Everything else is discarded:

* ``passed``        — exit 0: the hypothesis was disproven.
* ``harness_error`` — the generated test is broken: syntax/import/collection errors, missing fixtures,
  wrong call signatures (exception raised in the test's own frame), command not found, ...
* ``timeout``       — inconclusive; never a bug.

The classifier is pure (no I/O) so every rule is unit-tested against real pytest / Node output.
"""

from __future__ import annotations

import posixpath
import re
from dataclasses import dataclass, field

from app.schemas.pr_schema import FailureKind

# Exceptions that mean "the environment or the generated test is broken", wherever they are raised.
_HARNESS_EXCEPTIONS = frozenset(
    {"ImportError", "ModuleNotFoundError", "SyntaxError", "IndentationError", "TabError",
     "ERR_MODULE_NOT_FOUND", "ERR_UNKNOWN_FILE_EXTENSION", "ERR_REQUIRE_ESM", "ERR_IMPORT_ATTRIBUTE_MISSING"}
)
# Oracle failures.
_ASSERTION_EXCEPTIONS = frozenset({"AssertionError", "Failed", "ERR_ASSERTION"})
# Tests run with networking disabled; these mean "the code tried to reach the network", not "the code is wrong".
_NETWORK_EXCEPTIONS = frozenset(
    {"gaierror", "ConnectionError", "ConnectionRefusedError", "NewConnectionError", "MaxRetryError", "ConnectError",
     "ConnectTimeout", "URLError", "ENOTFOUND", "EAI_AGAIN", "ENETUNREACH", "ECONNREFUSED"}
)
_NETWORK_MESSAGES = (
    "Network is unreachable", "Temporary failure in name resolution", "Name or service not known",
    "nodename nor servname", "getaddrinfo", "fetch failed", "ENOTFOUND", "EAI_AGAIN", "ENETUNREACH",
)

_PY_TRACEBACK = "Traceback (most recent call last):"
_PY_FRAME_RE = re.compile(r'^\s*File "(?P<file>.+?)", line (?P<line>\d+), in (?P<func>.+)$')
_PY_EXC_RE = re.compile(r"^(?P<type>[A-Za-z_][\w.]*)(?::\s?(?P<msg>.*))?$")
_PYTEST_HARNESS_MARKERS = (
    "ERROR collecting", "ImportError while importing test module", "fixture '", "ERROR at setup",
    "no tests ran", "file or directory not found",
)

_NODE_EXC_RE = re.compile(r"^(?P<type>[A-Z][\w]*)(?: \[(?P<code>[A-Z_]+)\])?: (?P<msg>.*)$", re.MULTILINE)
_NODE_FRAME_RE = re.compile(r"^\s*at (?:(?P<func>.+?) \()?(?:file://)?(?P<file>/[^\s):]+):(?P<line>\d+):\d+\)?\s*$",
                            re.MULTILINE)
_NODE_CODE_RE = re.compile(r"code: '(?P<code>[A-Z_]+)'")

_NOT_PRODUCT_MARKERS = ("site-packages", "dist-packages", "node_modules", "/lib/python", "node:internal")


@dataclass(frozen=True)
class Frame:
    file: str
    line: int
    func: str = ""


@dataclass(frozen=True)
class Classification:
    kind: FailureKind
    detail: str
    exception_type: str | None = None
    message: str | None = None
    signature: str | None = None  # stable within one workspace: exception + innermost product/test frame
    test_line: int | None = None  # line in the test file where the failure surfaced (workspace-independent)
    frames: tuple[Frame, ...] = field(default=())

    @property
    def is_bug_candidate(self) -> bool:
        return self.kind in ("assertion", "crash")

    def comparison_key(self) -> tuple[str, str | None, int | None]:
        """Workspace-independent identity used to compare a HEAD failure with a BASE failure."""
        return (self.kind, self.exception_type, self.test_line)


def _rel(path: str, roots: tuple[str, ...]) -> str:
    for root in roots:
        prefix = root.rstrip("/") + "/"
        if path.startswith(prefix):
            return path[len(prefix):]
    return path


def _is_test_file(path: str, test_filename: str) -> bool:
    return posixpath.basename(path) == test_filename


def _in_repo(path: str, roots: tuple[str, ...]) -> bool:
    return any(path.startswith(r.rstrip("/") + "/") for r in roots) and not any(
        m in path for m in _NOT_PRODUCT_MARKERS
    )


def _verdict(
    exc_type: str,
    message: str | None,
    frames: list[Frame],  # outermost -> innermost
    test_filename: str,
    roots: tuple[str, ...],
) -> Classification:
    short = exc_type.rsplit(".", 1)[-1]
    repo_frames = [f for f in frames if _in_repo(f.file, roots)]
    test_frames = [f for f in repo_frames if _is_test_file(f.file, test_filename)]
    test_line = test_frames[-1].line if test_frames else None
    innermost_repo = repo_frames[-1] if repo_frames else None

    def make(kind: FailureKind, detail: str, signature: str | None = None) -> Classification:
        return Classification(kind, detail, exception_type=exc_type, message=message, signature=signature,
                              test_line=test_line, frames=tuple(frames))

    if short in _HARNESS_EXCEPTIONS:
        return make("harness_error", f"{exc_type}: the test or environment is broken")

    if short in _NETWORK_EXCEPTIONS or any(m in (message or "") for m in _NETWORK_MESSAGES):
        return make("harness_error", f"{exc_type}: network access is blocked in the sandbox (environmental, not a bug)")

    if short in _ASSERTION_EXCEPTIONS:
        where = innermost_repo or (test_frames[-1] if test_frames else None)
        sig = f"{exc_type}@{_rel(where.file, roots)}:{where.line}" if where else exc_type
        return make("assertion", "the test's oracle failed", sig)

    if innermost_repo is None:
        return make("harness_error", f"{exc_type} raised outside the repository")
    if _is_test_file(innermost_repo.file, test_filename):
        # e.g. TypeError from a wrong call signature, NameError, AttributeError on the test's own objects.
        return make("harness_error", f"{exc_type} raised in the generated test itself, not in product code")
    sig = f"{exc_type}@{_rel(innermost_repo.file, roots)}:{innermost_repo.line}"
    return make("crash", f"uncaught {exc_type} in {_rel(innermost_repo.file, roots)}", sig)


def classify_pytest(
    exit_code: int, output: str, test_filename: str, roots: tuple[str, ...], *, timed_out: bool = False
) -> Classification:
    """Classify ``pytest -q --tb=native`` output (stdout + stderr combined)."""
    if timed_out:
        return Classification("timeout", "test exceeded the time limit (inconclusive)")
    if exit_code == 0:
        return Classification("passed", "test passed: the hypothesis was disproven")
    if exit_code != 1:
        reasons = {2: "collection error or interrupted", 3: "pytest internal error", 4: "pytest usage error",
                   5: "no tests collected", 127: "command not found"}
        return Classification("harness_error", f"exit {exit_code}: {reasons.get(exit_code, 'abnormal exit')}")
    if any(marker in output for marker in _PYTEST_HARNESS_MARKERS):
        return Classification("harness_error", "pytest reported a collection/setup error")

    idx = output.rfind(_PY_TRACEBACK)
    if idx == -1:
        if "DID NOT RAISE" in output:
            return Classification("assertion", "expected exception was not raised", exception_type="Failed",
                                  signature="Failed@DID NOT RAISE")
        return Classification("harness_error", "test failed without a parseable traceback")

    frames: list[Frame] = []
    exc_type: str | None = None
    message: str | None = None
    for line in output[idx + len(_PY_TRACEBACK):].splitlines():
        fm = _PY_FRAME_RE.match(line)
        if fm:
            frames.append(Frame(fm["file"], int(fm["line"]), fm["func"].strip()))
            continue
        if frames and line and not line.startswith((" ", "\t")):
            em = _PY_EXC_RE.match(line.strip())
            if em:
                exc_type, message = em["type"], (em["msg"] or None)
            break
    if exc_type is None:
        return Classification("harness_error", "could not determine the exception type", frames=tuple(frames))
    return _verdict(exc_type, message, frames, test_filename, roots)


def classify_node(
    exit_code: int, output: str, test_filename: str, roots: tuple[str, ...], *, timed_out: bool = False
) -> Classification:
    """Classify an uncaught error from ``node`` / ``tsx`` running a plain assert script."""
    if timed_out:
        return Classification("timeout", "test exceeded the time limit (inconclusive)")
    if exit_code == 0:
        return Classification("passed", "test passed: the hypothesis was disproven")
    if exit_code == 127 or "command not found" in output:
        return Classification("harness_error", "runtime not found in the sandbox")

    em = _NODE_EXC_RE.search(output)
    code_m = _NODE_CODE_RE.search(output)
    if em is None:
        if code_m and code_m["code"] == "ERR_ASSERTION":
            return Classification("assertion", "the test's oracle failed", exception_type="AssertionError",
                                  signature="AssertionError@node:test")
        return Classification("harness_error", f"exit {exit_code} without a parseable error")
    code = em["code"] or (code_m["code"] if code_m else None)
    exc_type = code if code in _HARNESS_EXCEPTIONS else em["type"]  # "Error [ERR_MODULE_NOT_FOUND]" -> harness
    # Node prints innermost frame first; normalize to outermost -> innermost.
    frames = [Frame(m["file"], int(m["line"]), (m["func"] or "").strip())
              for m in _NODE_FRAME_RE.finditer(output[em.start():])]
    frames.reverse()
    return _verdict(exc_type, em["msg"], frames, test_filename, roots)


def classify(
    language: str, exit_code: int, output: str, test_filename: str, roots: tuple[str, ...], *, timed_out: bool = False
) -> Classification:
    fn = classify_pytest if language == "python" else classify_node
    return fn(exit_code, output, test_filename, roots, timed_out=timed_out)
