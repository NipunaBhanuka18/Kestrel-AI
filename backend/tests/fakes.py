"""Offline fakes: a GitHub REST API served via httpx.MockTransport, and a Supabase query builder."""

from __future__ import annotations

import base64
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import unquote

import httpx

OWNER, REPO, NUMBER = "acme", "api", 42
HEAD_SHA = "3f2a9c1d8e7b6a5f4e3d2c1b0a9f8e7d6c5b4a3f"
BASE_SHA = "1111111111111111111111111111111111111111"

DISCOUNTS_PY = '''from decimal import Decimal

from billing.models import Order

DISCOUNTS: dict[str, Decimal] = {"SPRING10": Decimal("0.10"), "VIP": Decimal("1.20")}


class DiscountEngine:
    def __init__(self, table: dict[str, Decimal]) -> None:
        self.table = table

    def rate_for(self, code: str) -> Decimal:
        return self.table[code.upper()]


def apply_discount(order: Order, code: str | None) -> Decimal:
    rate = DISCOUNTS[code.upper()]
    return order.total * (1 - rate)
'''

DISCOUNTS_PATCH = """@@ -10,7 +10,7 @@ class DiscountEngine:
         self.table = table

     def rate_for(self, code: str) -> Decimal:
-        return self.table[code]
+        return self.table[code.upper()]


 def apply_discount(order: Order, code: str | None) -> Decimal:
@@ -17,2 +17,2 @@ def apply_discount(order: Order, code: str | None) -> Decimal:
-    rate = DISCOUNTS[code]
+    rate = DISCOUNTS[code.upper()]
     return order.total * (1 - rate)"""

CART_TS = """import { formatMoney } from "./money";

// a comment with { braces } that must be ignored
export class Cart {
  private items: number[] = [];

  total(): number {
    return this.items.reduce((a, b) => a + b, 0);
  }

  applyCode(code: string): number {
    const label = `code: ${code} {`;
    if (code === "VIP") {
      return this.total() * 0.8;
    }
    return this.total();
  }
}

export const formatPrice = (n: number): string => formatMoney(n);

export function describe(cart: Cart): string {
  return "cart";
}
"""

CART_PATCH = """@@ -10,6 +10,9 @@ export class Cart {

   applyCode(code: string): number {
     const label = `code: ${code} {`;
+    if (code === "VIP") {
+      return this.total() * 0.8;
+    }
     return this.total();
   }
 }
@@ -17,3 +20,3 @@
-export const formatPrice = (n: number): string => String(n);
+export const formatPrice = (n: number): string => formatMoney(n);
"""

HEAD_FILES: dict[str, str | bytes] = {
    "billing/discounts.py": DISCOUNTS_PY,
    "billing/models.py": "from dataclasses import dataclass\n\n\n@dataclass\nclass Order:\n    total: float\n",
    "billing/checkout.py": (
        "from billing.discounts import apply_discount\n\n\ndef checkout(order, code):\n"
        "    return apply_discount(order, code)\n"
    ),
    "billing/invoice.py": 'def render_invoice(order):\n    return f"Invoice {order.id}"\n',
    "billing/__init__.py": "",
    "tests/test_discounts.py": "from billing.discounts import apply_discount\n\n\ndef test_ok():\n    assert apply_discount\n",
    "web/src/cart.ts": CART_TS,
    "web/src/money.ts": "export function formatMoney(n: number): string {\n  return n.toFixed(2);\n}\n",
    "web/src/cart.test.ts": 'import { Cart } from "./cart";\ntest("total", () => expect(new Cart().total()).toBe(0));\n',
    "web/src/checkout.ts": (
        'import { Cart } from "./cart";\nexport function checkout(cart: Cart) {\n  return cart.applyCode("VIP");\n}\n'
    ),
    "node_modules/lib/index.js": "module.exports = {};\n",
    "assets/logo.png": b"\x89PNG\r\n\x1a\n\x00\x00binary",
}
BASE_FILES: dict[str, str | bytes] = {
    "billing/discounts.py": DISCOUNTS_PY.replace("code.upper()", "code"),
    "web/src/cart.ts": CART_TS,
}
TREE_SIZES = {path: len(c if isinstance(c, bytes) else c.encode()) for path, c in HEAD_FILES.items()}
TREE_SIZES["billing/huge.py"] = 999_999  # over the 250 KB limit: never a candidate

PR_FILES = [
    {"filename": "billing/discounts.py", "status": "modified", "additions": 2, "deletions": 2,
     "patch": DISCOUNTS_PATCH, "raw_url": f"https://github.com/{OWNER}/{REPO}/raw/{HEAD_SHA}/billing/discounts.py"},
    {"filename": "web/src/cart.ts", "status": "modified", "additions": 4, "deletions": 1, "patch": CART_PATCH},
    {"filename": "assets/logo.png", "status": "added", "additions": 0, "deletions": 0},
    {"filename": "docs/notes.md", "status": "removed", "additions": 0, "deletions": 3, "patch": "@@ -1,3 +0,0 @@\n-a\n-b\n-c"},
]

PR_META = {
    "number": NUMBER,
    "title": "feat(billing): case-insensitive discount codes",
    "body": "Normalizes codes before lookup.",
    "state": "open",
    "merged": False,
    "html_url": f"https://github.com/{OWNER}/{REPO}/pull/{NUMBER}",
    "user": {"login": "octocat"},
    "base": {"ref": "main", "sha": BASE_SHA},
    "head": {"ref": "feat/discount-codes", "sha": HEAD_SHA},
}

Override = Callable[[httpx.Request], httpx.Response | None]


@dataclass
class FakeGitHub:
    """Serves the fixture repository. ``overrides`` can inject errors for specific requests."""

    overrides: list[Override] = field(default_factory=list)
    requests: list[httpx.Request] = field(default_factory=list)
    extra_prs: dict[int, tuple[dict[str, Any], list[dict[str, Any]]]] = field(default_factory=dict)

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def paths(self) -> list[str]:
        return [r.url.path for r in self.requests]

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        for override in self.overrides:
            resp = override(request)
            if resp is not None:
                return resp
        path = unquote(request.url.path)
        prefix = f"/repos/{OWNER}/{REPO}"
        if not path.startswith(prefix):
            return _json(404, {"message": "Not Found"})
        rest = path[len(prefix):]

        if rest.startswith("/pulls/"):
            parts = rest.split("/")
            number = int(parts[2])
            meta, files = (PR_META, PR_FILES) if number == NUMBER else self.extra_prs.get(number, (None, None))
            if meta is None or files is None:
                return _json(404, {"message": "Not Found"})
            if len(parts) == 3:
                return _json(200, meta)
            page = int(request.url.params.get("page", "1"))
            per_page = int(request.url.params.get("per_page", "30"))
            return _json(200, files[(page - 1) * per_page : page * per_page])

        if rest.startswith("/contents/"):
            file_path = rest[len("/contents/"):]
            ref = request.url.params.get("ref")
            store = HEAD_FILES if ref == HEAD_SHA else BASE_FILES if ref == BASE_SHA else {}
            if file_path not in store:
                return _json(404, {"message": "Not Found"})
            raw = store[file_path]
            data = raw if isinstance(raw, bytes) else raw.encode()
            encoded = base64.encodebytes(data).decode()  # GitHub wraps base64 at 60 chars with newlines
            return _json(200, {"type": "file", "path": file_path, "size": len(data),
                               "encoding": "base64", "content": encoded})

        if rest == f"/git/trees/{HEAD_SHA}":
            tree = [{"path": p, "type": "blob", "size": s} for p, s in TREE_SIZES.items()]
            tree.append({"path": "billing", "type": "tree"})
            return _json(200, {"sha": HEAD_SHA, "tree": tree, "truncated": False})

        return _json(404, {"message": "Not Found"})


def _json(status: int, body: Any, headers: dict[str, str] | None = None) -> httpx.Response:
    return httpx.Response(status, content=json.dumps(body), headers={"content-type": "application/json",
                                                                       **(headers or {})})


def json_response(status: int, body: Any, headers: dict[str, str] | None = None) -> httpx.Response:
    return _json(status, body, headers)


# ---------------------------------------------------------------------------
# Supabase
# ---------------------------------------------------------------------------


@dataclass
class _Resp:
    data: list[dict[str, Any]]


class _Query:
    def __init__(self, db: FakeSupabase, table: str) -> None:
        self.db, self.table_name = db, table
        self.filters: list[tuple[str, str, Any]] = []
        self.op = "select"
        self.row: dict[str, Any] | None = None
        self.conflict: list[str] = []
        self.n: int | None = None

    def select(self, _cols: str) -> _Query:
        self.op = "select"
        return self

    def eq(self, col: str, val: Any) -> _Query:
        self.filters.append((col, "eq", val))
        return self

    def gt(self, col: str, val: Any) -> _Query:
        self.filters.append((col, "gt", val))
        return self

    def limit(self, n: int) -> _Query:
        self.n = n
        return self

    def upsert(self, row: dict[str, Any], on_conflict: str) -> _Query:
        self.op, self.row, self.conflict = "upsert", row, on_conflict.split(",")
        return self

    async def execute(self) -> _Resp:
        if self.db.fail:
            raise RuntimeError("supabase unavailable")
        rows = self.db.tables.setdefault(self.table_name, [])
        if self.op == "upsert":
            assert self.row is not None
            rows[:] = [r for r in rows if any(r[c] != self.row[c] for c in self.conflict)]
            rows.append(self.row)
            return _Resp([self.row])
        out = [
            r for r in rows
            if all((r[c] == v) if op == "eq" else (r[c] > v) for c, op, v in self.filters)
        ]
        return _Resp(out[: self.n] if self.n else out)


class FakeSupabase:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.tables: dict[str, list[dict[str, Any]]] = {}

    def table(self, name: str) -> _Query:
        return _Query(self, name)


# ---------------------------------------------------------------------------
# GitHub tarball (added to FakeGitHub via handler below)
# ---------------------------------------------------------------------------


def build_tarball(files: dict[str, str | bytes], top: str = f"{OWNER}-{REPO}-{HEAD_SHA[:7]}") -> bytes:
    import io
    import tarfile

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for path, content in files.items():
            data = content if isinstance(content, bytes) else content.encode()
            info = tarfile.TarInfo(f"{top}/{path}")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def tarball_override(status: int = 200) -> Override:
    def handler(req: httpx.Request) -> httpx.Response | None:
        if req.url.path == f"/repos/{OWNER}/{REPO}/tarball/{HEAD_SHA}":
            if status != 200:
                return _json(status, {"message": "Not Found"})
            return httpx.Response(200, content=build_tarball(HEAD_FILES),
                                  headers={"content-type": "application/x-gzip"})
        return None

    return handler


# ---------------------------------------------------------------------------
# Gemini (LangChain chat model stand-in)
# ---------------------------------------------------------------------------


class _FakeStructured:
    def __init__(self, owner: FakeChatModel) -> None:
        self.owner = owner

    async def ainvoke(self, messages: list[Any], config: Any = None) -> dict[str, Any]:
        from langchain_core.messages import AIMessage

        self.owner.calls.append(messages)
        if self.owner.error is not None:
            raise self.owner.error
        raw = AIMessage(content=self.owner.raw_text,
                        usage_metadata={"input_tokens": 1234, "output_tokens": 567, "total_tokens": 1801})
        return {"raw": raw, "parsed": self.owner.parsed, "parsing_error": None}


class FakeChatModel:
    """Mimics ``ChatGoogleGenerativeAI.with_structured_output(..., include_raw=True)``."""

    def __init__(self, plan: Any = None, *, raw_text: str | None = None, parsed: Any = "auto",
                 error: Exception | None = None) -> None:
        self.calls: list[list[Any]] = []
        self.error = error
        self.raw_text = raw_text if raw_text is not None else (plan.model_dump_json() if plan is not None else "")
        self.parsed = plan if parsed == "auto" else parsed
        self.schema: Any = None

    def with_structured_output(self, schema: Any, **kwargs: Any) -> _FakeStructured:
        self.schema, self.kwargs = schema, kwargs
        return _FakeStructured(self)


def py_spec(name: str, directive: str, *, category: str = "null_state", severity: str = "high",
            base: str = "pass", target: str = "billing/discounts.py", symbol: str = "apply_discount",
            setup: list[str] | None = None) -> dict[str, Any]:
    return {
        "title": f"{symbol}: {name}",
        "target_file": target,
        "target_symbol": symbol,
        "category": category,
        "severity": severity,
        "hypothesis": f"{symbol} misbehaves ({name}).",
        "test_filename": f"test_kestrel_{name}.py",
        "test_code": (
            f"# kestrel-fake: {directive}\n# kestrel-fake-base: {base}\n"
            "from decimal import Decimal\nfrom billing.discounts import apply_discount\n\n\n"
            f"def test_{name}():\n    assert apply_discount(None, None) == Decimal('0')\n"
        ),
        "setup_commands": setup or [],
        "run_command": f"pytest test_kestrel_{name}.py",
    }


def default_plan() -> Any:
    from app.tools.llm import BreakerPlan

    return BreakerPlan.model_validate({
        "analysis": "Codes are now upper-cased before lookup; None and >100% rates are unguarded.",
        "tests": [
            py_spec("none_code", "crash", category="null_state", severity="high"),
            py_spec("negative_total", "assertion", category="logic_flaw", severity="critical"),
            py_spec("lowercase_code", "pass", category="edge_case", severity="medium"),
        ],
    })


# ---------------------------------------------------------------------------
# E2B AsyncSandbox stand-in
# ---------------------------------------------------------------------------


def _pytest_failure(ws: str, test_file: str, kind: str) -> tuple[int, str]:
    test_path = f"{ws}/{test_file}"
    if kind == "assertion":
        return 1, (
            "F\n=================================== FAILURES ===================================\n"
            "_________________________________ test_case __________________________________\n"
            "Traceback (most recent call last):\n"
            f'  File "{test_path}", line 7, in test_case\n'
            "    assert apply_discount(order, 'VIP') >= Decimal('0')\n"
            "AssertionError: assert Decimal('-20.00') >= Decimal('0')\n"
            "=========================== short test summary info ============================\n"
            f"FAILED {test_file}::test_case - AssertionError: assert Decimal('-20.00') >= Decimal('0')\n"
            "1 failed in 0.03s\n"
        )
    if kind in ("crash", "crash_alt"):
        line = 17 if kind == "crash" else 13
        return 1, (
            "F\n=================================== FAILURES ===================================\n"
            "Traceback (most recent call last):\n"
            f'  File "{test_path}", line 7, in test_case\n'
            "    assert apply_discount(None, None) == Decimal('0')\n"
            f'  File "{ws}/billing/discounts.py", line {line}, in apply_discount\n'
            "    rate = DISCOUNTS[code.upper()]\n"
            "AttributeError: 'NoneType' object has no attribute 'upper'\n"
            f"FAILED {test_file}::test_case - AttributeError\n1 failed in 0.02s\n"
        )
    if kind == "harness_import":
        return 2, (
            "==================================== ERRORS ====================================\n"
            f"__________________ ERROR collecting {test_file} __________________\n"
            f"ImportError while importing test module '{test_path}'.\n"
            "E   ModuleNotFoundError: No module named 'billing.nope'\n1 error in 0.05s\n"
        )
    if kind == "harness_typeerror":
        return 1, (
            "Traceback (most recent call last):\n"
            f'  File "{test_path}", line 7, in test_case\n'
            "    apply_discount(1, 2, 3)\n"
            "TypeError: apply_discount() takes 2 positional arguments but 3 were given\n1 failed\n"
        )
    return 0, "1 passed in 0.01s\n"


class _FakeFiles:
    def __init__(self, sbx: FakeE2BSandbox) -> None:
        self.sbx = sbx

    async def write(self, path: str, data: Any, **_: Any) -> None:
        self.sbx.files[path] = data


class _FakeCommands:
    def __init__(self, sbx: FakeE2BSandbox) -> None:
        self.sbx = sbx

    async def run(self, cmd: str, cwd: str | None = None, timeout: float | None = None,
                  envs: dict[str, str] | None = None, **_: Any) -> Any:
        from e2b import CommandExitException, TimeoutException
        from e2b.sandbox.commands.command_handle import CommandResult

        sbx = self.sbx
        sbx.commands_log.append((cmd, cwd or ""))
        code, out = sbx.handle(cmd, cwd or "")
        if code == "timeout":
            raise TimeoutException(f"command timed out after {timeout}s")
        assert isinstance(code, int)
        if code != 0:
            raise CommandExitException(stderr="", stdout=out, exit_code=code, error=None)
        return CommandResult(stderr="", stdout=out, exit_code=0, error=None)


class FakeE2BSandbox:
    def __init__(self, *, isolation_broken: bool = False) -> None:
        self.isolation_broken = isolation_broken
        self.isolated_commands: list[str] = []  # inner commands that ran inside the isolation wrapper
        self.unisolated_test_runs: list[str] = []  # test commands that ran WITHOUT isolation (must stay empty)
        self.files: dict[str, Any] = {}
        self.commands_log: list[tuple[str, str]] = []
        self.runs: dict[str, int] = {}
        self.killed = False
        self.files_api = _FakeFiles(self)
        self.commands = _FakeCommands(self)

    async def kill(self) -> bool:
        self.killed = True
        return True

    def handle(self, cmd: str, cwd: str) -> tuple[int | str, str]:
        import io
        import shlex
        import tarfile

        from app.tools.sandbox_runner import BASE_DIR, HOME, ISOLATION_OK, REPO_DIR

        if "kestrel-isolate" in cmd:
            inner = shlex.split(cmd)[-1]
            self.isolated_commands.append(inner)
            if "isolation_probe" in inner:
                return 0, ("KESTREL_ISOLATION_FAILED" if self.isolation_broken else ISOLATION_OK)
            cmd = inner
        elif ("pytest" in cmd or cmd.startswith("node ") or "/tsx " in cmd) and " install " not in cmd:
            self.unisolated_test_runs.append(cmd)
        if cmd == "id -u && id -g":
            return 0, "1000\n1000\n"
        if cmd.startswith("mkdir -p") or "pip install" in cmd or cmd.startswith("npm "):
            return 0, ""
        if cmd.startswith("tar -xzf"):
            blob = self.files.pop(f"{HOME}/snapshot.tar.gz", None)
            if not isinstance(blob, bytes | bytearray):
                return 2, "tar: cannot open"
            with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tar:
                for m in tar.getmembers():
                    if not m.isfile() or "/" not in m.name:  # like --strip-components=1: skip the top dir entry
                        continue
                    rel = m.name.split("/", 1)[1]
                    f = tar.extractfile(m)
                    if f is not None:
                        self.files[f"{REPO_DIR}/{rel}"] = f.read()
            return 0, ""
        if cmd.startswith(f"rm -rf {BASE_DIR} && cp -a"):
            for k in [k for k in self.files if k.startswith(BASE_DIR + "/")]:
                del self.files[k]
            for k, v in list(self.files.items()):
                if k.startswith(REPO_DIR + "/"):
                    self.files[BASE_DIR + k[len(REPO_DIR):]] = v
            return 0, ""
        if cmd.startswith("rm -f "):
            self.files.pop(shlex.split(cmd)[-1], None)
            return 0, ""
        if "pytest" in cmd or cmd.startswith("node ") or "/tsx " in cmd:
            test_file = cmd.split()[-1]
            code = self.files.get(f"{cwd}/{test_file}", "")
            code = code.decode() if isinstance(code, bytes) else code
            key = "kestrel-fake-base:" if cwd == BASE_DIR else "kestrel-fake:"
            directive = "pass"
            for line in code.splitlines():
                if key in line:
                    directive = line.split(key, 1)[1].strip()
            self.runs[test_file] = self.runs.get(test_file, 0) + 1
            if directive == "timeout":
                return "timeout", ""
            if directive == "flaky":
                directive = "crash" if self.runs[test_file] % 2 == 1 else "crash_alt"
            if directive == "same":
                directive = self._head_directive(code)
            return _pytest_failure(cwd, test_file, directive) if "pytest" in cmd else _node_output(cwd, test_file, directive)
        return 0, ""

    @staticmethod
    def _head_directive(code: str) -> str:
        for line in code.splitlines():
            if "kestrel-fake:" in line:
                return line.split("kestrel-fake:", 1)[1].strip()
        return "pass"


def _node_output(ws: str, test_file: str, kind: str) -> tuple[int, str]:
    if kind == "assertion":
        return 1, (
            f"node:assert:128\n  throw new AssertionError(obj);\n  ^\n\n"
            "AssertionError [ERR_ASSERTION]: Expected values to be strictly equal:\n\n80 !== 100\n\n"
            f"    at file://{ws}/{test_file}:4:8\n    at ModuleJob.run (node:internal/modules/esm/module_job:271:25)\n"
            "  generatedMessage: true,\n  code: 'ERR_ASSERTION'\n}\n\nNode.js v20.18.0\n"
        )
    if kind == "crash":
        return 1, (
            f"file://{ws}/web/src/cart.ts:14\n      return this.total() * 0.8;\n\n"
            "TypeError: Cannot read properties of undefined (reading 'reduce')\n"
            f"    at Cart.total (file://{ws}/web/src/cart.ts:8:23)\n"
            f"    at Cart.applyCode (file://{ws}/web/src/cart.ts:14:19)\n"
            f"    at file://{ws}/{test_file}:5:6\n\nNode.js v20.18.0\n"
        )
    if kind == "harness_import":
        return 1, (
            "node:internal/modules/esm/resolve:265\n    throw new ERR_MODULE_NOT_FOUND(\n\n"
            f"Error [ERR_MODULE_NOT_FOUND]: Cannot find module '{ws}/web/src/nope.js' imported from {ws}/{test_file}\n"
            "    at finalizeResolution (node:internal/modules/esm/resolve:265:11)\n"
            "  code: 'ERR_MODULE_NOT_FOUND'\n}\n\nNode.js v20.18.0\n"
        )
    return 0, ""


class FakeE2B:
    """Factory for ``E2BSandboxRunner(sandbox_factory=...)`` that records every sandbox it creates."""

    def __init__(self, *, fail_create: Exception | None = None, isolation_broken: bool = False) -> None:
        self.created: list[FakeE2BSandbox] = []
        self.fail_create = fail_create
        self.isolation_broken = isolation_broken

    async def __call__(self) -> Any:
        if self.fail_create is not None:
            raise self.fail_create
        sbx = FakeE2BSandbox(isolation_broken=self.isolation_broken)
        self.created.append(sbx)
        return _SandboxView(sbx)

    @property
    def last(self) -> FakeE2BSandbox:
        return self.created[-1]


class _SandboxView:
    """What the code under test sees: ``.files`` (API), ``.commands``, ``.kill()``."""

    def __init__(self, sbx: FakeE2BSandbox) -> None:
        self._sbx = sbx
        self.files = sbx.files_api
        self.commands = sbx.commands

    async def kill(self) -> bool:
        return await self._sbx.kill()
