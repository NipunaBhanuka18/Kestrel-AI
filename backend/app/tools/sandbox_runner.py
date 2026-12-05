"""Isolated sandbox execution of adversarial tests on E2B Cloud MicroVMs.

One ephemeral E2B sandbox (a Firecracker microVM) is created per verification run and is **always**
killed in a ``finally`` block. Inside it:

* ``/home/user/repo``      — the PR's HEAD: a full repository snapshot (tarball streamed from GitHub by
  the backend, so no credentials ever enter the VM), or the changed + related files from ``DiffContext``
  when the snapshot is unavailable or too large.
* ``/home/user/repo_base`` — created lazily for the base-branch check: a copy of HEAD with the PR's
  changed files reverted to their base versions.

Network isolation: dependency installation runs with network access, then every test command executes
inside a fresh Linux network namespace (loopback only, no DNS, no egress) as the unprivileged sandbox user
with ``no_new_privs`` set, so PR code cannot use ``sudo``/``nsenter`` to regain the host namespace.
E2B's runtime ``update_network`` egress rules were verified **not** to block egress for this account, so
isolation is enforced inside the VM and **proven by a probe** before any PR code runs (fail closed).

Each test runs with a hard per-command timeout. There is no simulated fallback: without ``E2B_API_KEY``
the runner refuses to start (:class:`SandboxNotConfiguredError`) so results are never faked.
"""

from __future__ import annotations

import posixpath
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager, suppress
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from app.core.config import Settings, get_settings
from app.schemas.pr_schema import AdversarialTestCase, DiffContext

HOME = "/home/user"
REPO_DIR = f"{HOME}/repo"
BASE_DIR = f"{HOME}/repo_base"
TOOLS_DIR = f"{HOME}/.kestrel-tools"
WORKSPACE_ROOTS = (REPO_DIR, BASE_DIR)

Workspace = Literal["head", "base"]


class SandboxNotConfiguredError(Exception):
    """No E2B API key: refuse to run rather than fake results."""


class SandboxError(Exception):
    """The sandbox could not be created or prepared."""


class SandboxIsolationError(SandboxError):
    """Network isolation could not be verified; untrusted code must not run."""


ENV_KEYS = ("PYTHONPATH", "PYTHONDONTWRITEBYTECODE", "PYTHONHASHSEED", "CI", "NO_COLOR", "FORCE_COLOR", "TZ")
ISOLATION_PROBE_PATH = f"{TOOLS_DIR}/isolation_probe.py"
ISOLATION_OK = "KESTREL_ISOLATION_OK"
# Runs INSIDE the isolation wrapper: every escape route must fail for the marker to be printed.
ISOLATION_PROBE = f"""import socket, subprocess
ok = True
try:
    socket.create_connection(("1.1.1.1", 443), timeout=3)
    ok = False
except OSError:
    pass
try:
    socket.gethostbyname("pypi.org")
    ok = False
except OSError:
    pass
try:
    if subprocess.run(["sudo", "-n", "true"], capture_output=True, timeout=5).returncode == 0:
        ok = False
except (OSError, subprocess.SubprocessError):
    pass
print("{ISOLATION_OK}" if ok else "KESTREL_ISOLATION_FAILED")
"""


@dataclass(frozen=True)
class ExecutionResult:
    command: str
    exit_code: int
    stdout: str
    stderr: str
    duration_ms: int
    timed_out: bool = False

    @property
    def output(self) -> str:
        return f"{self.stdout}\n{self.stderr}"


Provider = Literal["e2b", "docker", "simulated"]


class SandboxSession(Protocol):
    @property
    def provider(self) -> Provider: ...
    @property
    def snapshot_mode(self) -> Literal["tarball", "files"]: ...
    @property
    def network_isolated(self) -> bool: ...

    async def isolate_network(self) -> None: ...

    async def run_setup(self, commands: list[str]) -> list[ExecutionResult]: ...
    async def prepare_base(self, files: dict[str, str | None]) -> None: ...
    async def execute(self, test: AdversarialTestCase, workspace: Workspace = "head") -> ExecutionResult: ...


class SandboxRunner(Protocol):
    @property
    def provider(self) -> Provider: ...

    def session(self, ctx: DiffContext, snapshot: bytes | None) -> AbstractAsyncContextManager[SandboxSession]: ...


def safe_repo_path(path: str) -> str | None:
    """Normalize a repo-relative path; reject absolute paths and traversal."""
    norm = posixpath.normpath(path.replace("\\", "/"))
    if not norm or norm.startswith(("/", "../")) or norm in (".", "..") or "\x00" in norm:
        return None
    return norm


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    head = limit // 4
    return f"{text[:head]}\n… [{len(text) - limit} chars truncated] …\n{text[-(limit - head):]}"


def _q(path: str) -> str:
    return "'" + path.replace("'", "'\"'\"'") + "'"


def isolate_command(cmd: str, uid: int, gid: int) -> str:
    """Wrap ``cmd`` to run in a new network namespace (loopback only) as an unprivileged, non-escalatable user.

    ``sudo`` is needed only to create the namespace; ``setpriv`` then drops to ``uid``/``gid`` with all
    capabilities removed and ``no_new_privs`` set, which also disables setuid binaries such as ``sudo``.
    """
    inner = (
        f"ip link set lo up && exec setpriv --reuid={uid} --regid={gid} --init-groups "
        '--no-new-privs --inh-caps=-all --bounding-set=-all -- "$@"'
    )
    return (
        f"sudo -n --preserve-env={','.join(ENV_KEYS)} unshare --net -- "
        f"sh -c {_q(inner)} kestrel-isolate sh -c {_q(cmd)}"
    )


class E2BSession:
    provider: Literal["e2b"] = "e2b"

    def __init__(self, sandbox: Any, settings: Settings) -> None:
        self._sbx = sandbox
        self._s = settings
        self.snapshot_mode: Literal["tarball", "files"] = "files"
        self.base_ready = False
        self.network_isolated = False
        self._uid_gid: tuple[int, int] | None = None

    def _envs(self, ws: str) -> dict[str, str]:
        return {  # keys must stay in ENV_KEYS so the isolation wrapper preserves them
            "PYTHONPATH": f"{ws}:{ws}/src",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONHASHSEED": "0",
            "CI": "1",
            "NO_COLOR": "1",
            "FORCE_COLOR": "0",
            "TZ": "UTC",
        }

    async def _run(self, cmd: str, *, cwd: str, timeout: float) -> ExecutionResult:
        from e2b import CommandExitException, TimeoutException

        start = time.perf_counter()
        limit = self._s.sandbox_max_output_chars
        try:
            r = await self._sbx.commands.run(cmd, cwd=cwd, timeout=timeout, envs=self._envs(cwd))
            code, out, err, timed_out = r.exit_code, r.stdout, r.stderr, False
        except CommandExitException as exc:  # non-zero exit
            code, out, err, timed_out = exc.exit_code, exc.stdout, exc.stderr, False
        except TimeoutException:
            code, out, err, timed_out = 124, "", f"Timed out after {timeout:.0f}s", True
        ms = int((time.perf_counter() - start) * 1000)
        return ExecutionResult(cmd, code, _truncate(out or "", limit), _truncate(err or "", limit), ms, timed_out)

    async def prepare_head(self, ctx: DiffContext, snapshot: bytes | None) -> None:
        await self._run(f"mkdir -p {REPO_DIR} {TOOLS_DIR}", cwd=HOME, timeout=30)
        if snapshot:
            await self._sbx.files.write(f"{HOME}/snapshot.tar.gz", snapshot)
            r = await self._run(
                f"tar -xzf {HOME}/snapshot.tar.gz -C {REPO_DIR} --strip-components=1 && rm -f {HOME}/snapshot.tar.gz",
                cwd=HOME,
                timeout=120,
            )
            if r.exit_code == 0:
                self.snapshot_mode = "tarball"
                return
        # Fallback: the files we already have from the context agent.
        files: dict[str, str] = {}
        for rel in ctx.related_files:
            if not rel.truncated:
                files[rel.path] = rel.content
        for f in ctx.files:
            if f.full_content is not None:
                files[f.path] = f.full_content
        for path, content in files.items():
            safe = safe_repo_path(path)
            if safe:
                await self._sbx.files.write(f"{REPO_DIR}/{safe}", content)
        self.snapshot_mode = "files"

    async def run_setup(self, commands: list[str]) -> list[ExecutionResult]:
        return [await self._run(c, cwd=REPO_DIR, timeout=self._s.sandbox_setup_timeout_seconds) for c in commands]

    async def isolate_network(self) -> None:
        """Verify that the isolation wrapper blocks egress, DNS, and privilege escalation. Fail closed."""
        if self.network_isolated:
            return
        ids = await self._run("id -u && id -g", cwd=HOME, timeout=15)
        try:
            uid, gid = (int(x) for x in ids.stdout.split()[:2])
        except ValueError as exc:
            raise SandboxIsolationError(f"could not determine sandbox user ids: {ids.output[:200]}") from exc
        await self._sbx.files.write(ISOLATION_PROBE_PATH, ISOLATION_PROBE)
        probe = await self._run(isolate_command(f"python3 {ISOLATION_PROBE_PATH}", uid, gid), cwd=HOME, timeout=30)
        if probe.exit_code != 0 or ISOLATION_OK not in probe.stdout:
            raise SandboxIsolationError(
                "Network isolation could not be verified, so untrusted PR code was not executed "
                f"(probe exit {probe.exit_code}: {probe.output.strip()[-200:]})"
            )
        self._uid_gid = (uid, gid)
        self.network_isolated = True

    async def prepare_base(self, files: dict[str, str | None]) -> None:
        """Copy HEAD to the base workspace and revert the PR's files (None = file absent at base)."""
        r = await self._run(f"rm -rf {BASE_DIR} && cp -a {REPO_DIR} {BASE_DIR}", cwd=HOME, timeout=120)
        if r.exit_code != 0:
            raise SandboxError(f"could not create base workspace: {r.stderr[:200]}")
        for path, content in files.items():
            safe = safe_repo_path(path)
            if not safe:
                continue
            if content is None:
                await self._run(f"rm -f {_q(f'{BASE_DIR}/{safe}')}", cwd=HOME, timeout=30)
            else:
                await self._sbx.files.write(f"{BASE_DIR}/{safe}", content)
        self.base_ready = True

    async def execute(self, test: AdversarialTestCase, workspace: Workspace = "head") -> ExecutionResult:
        ws = REPO_DIR if workspace == "head" else BASE_DIR
        await self._sbx.files.write(f"{ws}/{test.test_filename}", test.test_code)
        cmd = test.run_command
        if self._s.sandbox_network_isolation:
            await self.isolate_network()  # defense in depth: never run PR code before isolation is proven
            assert self._uid_gid is not None
            cmd = isolate_command(cmd, *self._uid_gid)
        res = await self._run(cmd, cwd=ws, timeout=self._s.sandbox_test_timeout_seconds)
        # Record the test's own command (what a reviewer would run), not the isolation wrapper.
        return ExecutionResult(test.run_command, res.exit_code, res.stdout, res.stderr, res.duration_ms, res.timed_out)


SandboxFactory = Callable[[], Awaitable[Any]]


class E2BSandboxRunner:
    provider: Literal["e2b"] = "e2b"

    def __init__(self, settings: Settings | None = None, *, sandbox_factory: SandboxFactory | None = None) -> None:
        self._s = settings or get_settings()
        if sandbox_factory is None:
            if self._s.e2b_api_key is None:
                raise SandboxNotConfiguredError(
                    "E2B is not configured: set E2B_API_KEY in backend/.env and restart the backend. "
                    "Kestrel never reports unverified results, so verification cannot run without a sandbox."
                )
            api_key = self._s.e2b_api_key.get_secret_value()

            async def factory() -> Any:
                from e2b_code_interpreter import AsyncSandbox  # type: ignore[import-untyped]

                return await AsyncSandbox.create(
                    template=self._s.e2b_template,
                    timeout=self._s.sandbox_lifetime_seconds,
                    metadata={"app": "kestrel", "purpose": "adversarial-verification"},
                    api_key=api_key,
                )

            sandbox_factory = factory
        self._factory = sandbox_factory

    @asynccontextmanager
    async def session(self, ctx: DiffContext, snapshot: bytes | None) -> AsyncIterator[SandboxSession]:
        try:
            sbx = await self._factory()
        except Exception as exc:  # auth, quota, template, network
            raise SandboxError(f"Could not start an E2B sandbox ({type(exc).__name__}): {str(exc)[:200]}") from exc
        try:
            session = E2BSession(sbx, self._s)
            await session.prepare_head(ctx, snapshot)
            yield session
        finally:
            with suppress(Exception):
                await sbx.kill()


def get_sandbox_runner() -> SandboxRunner:
    """Raises :class:`SandboxNotConfiguredError` when ``E2B_API_KEY`` is missing."""
    return E2BSandboxRunner()
