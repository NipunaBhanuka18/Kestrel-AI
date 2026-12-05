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
