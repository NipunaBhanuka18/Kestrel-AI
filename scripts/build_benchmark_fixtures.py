"""Build the 20 local git PR fixtures of ``kestrel-local-v1`` and freeze/verify ``benchmarks/manifest.json``.

Usage (from the repository root)::

    uv run --project backend python scripts/build_benchmark_fixtures.py                   # build + verify
    uv run --project backend python scripts/build_benchmark_fixtures.py --write-manifest  # (re)freeze manifest

Each fixture is a tiny self-contained Python repository with one pull request: ``main`` is the BASE commit and
one feature branch is the HEAD commit. Commits use pinned authors, dates, and an isolated git config, so the
``base_sha`` / ``head_sha`` are byte-for-byte reproducible on any machine. The fixture repositories are build
output (git-ignored); this script plus the manifest are the source of truth.

Every label is checked, not assumed. A hidden **oracle** (never committed into the fixture, so the LLM cannot
read it) pins the correct behaviour of the target symbol:

* REGRESSION cases: oracle passes on BASE and fails on HEAD;
* CLEAN cases:      oracle passes on BASE and on HEAD;
* every case:       the fixture's own ``tests/`` pass on BASE and HEAD (the regression slips past them).

The oracles and fixture tests are code authored in this repository (not PR code from GitHub and not
LLM-generated tests), so they run locally in a subprocess. Without ``--write-manifest`` the built SHAs must
equal the frozen manifest, or the script exits non-zero.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import textwrap
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from benchmarks.local_repo import BASE_BRANCH, git, git_text  # noqa: E402
from benchmarks.schema import BenchmarkManifest  # noqa: E402

MANIFEST_NAME = "kestrel-local-v1"
MANIFEST_VERSION = "1.0.0"
FROZEN_AT = "2026-12-08"
FIXTURE_OWNER = "kestrel-fixtures"
MAINTAINER = ("Fixture Maintainer", "maintainer@fixtures.invalid", "2026-01-05T09:00:00+00:00")
CONTRIBUTOR = ("Fixture Contributor", "contributor@fixtures.invalid", "2026-01-06T15:30:00+00:00")
ORACLE_TIMEOUT_SECONDS = 60


def _d(src: str) -> str:
    return textwrap.dedent(src).lstrip("\n")


def _pyproject(name: str) -> str:
    return _d(f"""
        [project]
        name = "{name}"
        version = "0.1.0"
        requires-python = ">=3.10"

        [tool.pytest.ini_options]
        pythonpath = ["."]
        testpaths = ["tests"]
        """)


@dataclass(frozen=True)
class RepoBase:
    """The BASE (``main``) contents of one fixture repository."""

    name: str
    summary: str
    files: dict[str, str]

    def all_files(self) -> dict[str, str]:
        pkg = next(p.split("/")[0] for p in self.files if p.endswith(".py") and not p.startswith("tests/"))
        return {
            "README.md": f"# {self.name}\n\n{self.summary}\n",
            "pyproject.toml": _pyproject(self.name),
            f"{pkg}/__init__.py": "",
            "tests/__init__.py": "",
            **self.files,
        }


@dataclass(frozen=True)
class FixtureSpec:
    case_id: str
    base: RepoBase
    pr_number: int
    branch: str
    title: str
    body: str
    head_files: dict[str, str]
    expected_verdict: str
    defect_category: str
    target_symbol: str
    description: str
    oracle: str
    deleted: tuple[str, ...] = field(default_factory=tuple)

    @property
    def repo_url(self) -> str:
        return f"https://github.com/{FIXTURE_OWNER}/{self.base.name}"


# ---------------------------------------------------------------------------
# BASE repositories
# ---------------------------------------------------------------------------

TEXTKIT = RepoBase("textkit", "Small text helpers.", {
    "textkit/slug.py": _d('''
        import re
        import unicodedata

        _NON_WORD = re.compile(r"[^a-z0-9]+")


        def slugify(text, separator="-"):
            """Return a URL slug for ``text``. ``None`` and empty input yield ``""``."""
            if not text:
                return ""
            normalized = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
            slug = _NON_WORD.sub(separator, normalized.lower())
            return slug.strip(separator)
        '''),
    "tests/test_slug.py": _d('''
        from textkit.slug import slugify


        def test_basic():
            assert slugify("Hello, World!") == "hello-world"


        def test_accents_and_separator():
            assert slugify("Crème Brûlée", separator="_") == "creme_brulee"
        '''),
})

CONFKIT = RepoBase("confkit", "Nested configuration lookups.", {
    "confkit/config.py": _d('''
        class Config:
            """Read-only view over nested configuration dictionaries."""

            def __init__(self, data=None):
                self._data = dict(data or {})

            def get(self, key, default=None):
                """Look up a dotted key such as ``"db.host"``.

                Missing keys, and ``None`` anywhere along the path, return ``default``.
                """
                node = self._data
                for part in key.split("."):
                    if not isinstance(node, dict) or part not in node:
                        return default
                    node = node[part]
                return default if node is None else node

            def section(self, name):
                return Config(self.get(name, {}))
        '''),
    "tests/test_config.py": _d('''
        from confkit.config import Config


        def test_nested_lookup():
            cfg = Config({"db": {"host": "db.local", "port": 5432}})
            assert cfg.get("db.host") == "db.local"
            assert cfg.section("db").get("port") == 5432


        def test_top_level_default():
            assert Config({"debug": None}).get("debug", False) is False
        '''),
})

STATKIT = RepoBase("statkit", "Descriptive statistics without numpy.", {
    "statkit/summary.py": _d('''
        def mean(values):
            """Arithmetic mean of ``values`` (any iterable), or ``None`` if it is empty."""
            values = list(values)
            if not values:
                return None
            return sum(values) / len(values)


        def median(values):
            """Median of ``values``, or ``None`` if it is empty."""
            ordered = sorted(values)
            n = len(ordered)
            if n == 0:
                return None
            mid = n // 2
            if n % 2:
                return ordered[mid]
            return (ordered[mid - 1] + ordered[mid]) / 2
        '''),
    "tests/test_summary.py": _d('''
        from statkit.summary import mean, median


        def test_mean():
            assert mean([1, 2, 3, 4]) == 2.5


        def test_median():
            assert median([3, 1, 2]) == 2
            assert median([4, 1, 3, 2]) == 2.5
        '''),
})

PAGEKIT = RepoBase("pagekit", "List pagination helpers.", {
    "pagekit/paginate.py": _d('''
        def page_count(total, per_page):
            """Number of pages needed for ``total`` items."""
            if per_page <= 0:
                raise ValueError("per_page must be positive")
            return (total + per_page - 1) // per_page


        def paginate(items, per_page, page):
            """Return the 1-indexed ``page`` of ``items``. Pages past the end are empty."""
            if page < 1:
                raise ValueError("page must be >= 1")
            if page > page_count(len(items), per_page):
                return []
            start = (page - 1) * per_page
            return list(items[start:start + per_page])
        '''),
    "tests/test_paginate.py": _d('''
        import pytest

        from pagekit.paginate import page_count, paginate


        def test_full_pages():
            assert paginate(list(range(4)), 2, 1) == [0, 1]
            assert paginate(list(range(4)), 2, 2) == [2, 3]
            assert paginate(list(range(4)), 2, 3) == []


        def test_page_count():
            assert page_count(10, 5) == 2


        def test_invalid_page():
            with pytest.raises(ValueError):
                paginate([1], 1, 0)
        '''),
})

STRWRAP = RepoBase("strwrap", "String shortening for terminal output.", {
    "strwrap/wrap.py": _d('''
        ELLIPSIS = "…"


        def truncate(text, width, placeholder=ELLIPSIS):
            """Shorten ``text`` to at most ``width`` characters, ending with ``placeholder`` when cut."""
            if width < len(placeholder):
                raise ValueError("width is smaller than the placeholder")
            if len(text) <= width:
                return text
            return text[: width - len(placeholder)] + placeholder
        '''),
    "tests/test_wrap.py": _d('''
        from strwrap.wrap import truncate


        def test_short_text_unchanged():
            assert truncate("abc", 10) == "abc"


        def test_long_text_cut():
            assert truncate("abcdefghij", 5) == "abcd…"
        '''),
})

WINDOWKIT = RepoBase("windowkit", "Sequence windowing utilities.", {
    "windowkit/window.py": _d('''
        def sliding_windows(items, size):
            """All contiguous windows of length ``size``, as tuples, in order."""
            if size < 1:
                raise ValueError("size must be >= 1")
            items = list(items)
            return [tuple(items[i:i + size]) for i in range(len(items) - size + 1)]


        def chunked(items, size):
            """Split ``items`` into lists of ``size`` elements; the last chunk may be shorter."""
            if size < 1:
                raise ValueError("size must be >= 1")
            items = list(items)
            return [items[i:i + size] for i in range(0, len(items), size)]
        '''),
    "tests/test_window.py": _d('''
        import pytest

        from windowkit.window import chunked, sliding_windows


        def test_windows_reject_zero_size():
            with pytest.raises(ValueError):
                sliding_windows([1, 2], 0)


        def test_windows_longer_input():
            assert sliding_windows("abcde", 2)[:2] == [("a", "b"), ("b", "c")]


        def test_chunked():
            assert chunked([1, 2, 3, 4], 2) == [[1, 2], [3, 4]]
        '''),
})

ENVPARSE = RepoBase("envparse", "Typed parsing of environment variables.", {
    "envparse/env.py": _d('''
        _TRUE = frozenset({"1", "true", "yes", "on"})
        _FALSE = frozenset({"0", "false", "no", "off", ""})


        def parse_bool(value):
            """Interpret an env-style boolean: bools, ints, or strings such as "yes" / "off"."""
            if isinstance(value, bool):
                return value
            if isinstance(value, int):
                return value != 0
            text = str(value).strip().lower()
            if text in _TRUE:
                return True
            if text in _FALSE:
                return False
            raise ValueError(f"not a boolean: {value!r}")


        def parse_int(value, default=None):
            """Parse a base-10 int from an env value. ``None`` or blank returns ``default``."""
            if value is None:
                return default
            text = str(value).strip()
            if not text:
                return default
            return int(text, 10)
        '''),
    "tests/test_env.py": _d('''
        from envparse.env import parse_bool, parse_int


        def test_truthy():
            assert parse_bool("yes") is True
            assert parse_bool(" ON ") is True
            assert parse_bool(0) is False


        def test_parse_int():
            assert parse_int("12") == 12
        '''),
})

PRICEKIT = RepoBase("pricekit", "Money parsing for invoices.", {
    "pricekit/price.py": _d('''
        from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

        _CENT = Decimal("0.01")


        def parse_price(text):
            """Parse a price such as "$1,299.99" into a ``Decimal`` rounded half-up to cents."""
            cleaned = str(text).strip().replace("$", "").replace(",", "")
            try:
                amount = Decimal(cleaned)
            except InvalidOperation as exc:
                raise ValueError(f"invalid price: {text!r}") from exc
            return amount.quantize(_CENT, rounding=ROUND_HALF_UP)


        def total(prices):
            """Sum of parsed prices."""
            return sum((parse_price(p) for p in prices), Decimal("0.00"))
        '''),
    "tests/test_price.py": _d('''
        import pytest

        from pricekit.price import parse_price


        def test_whole_dollars():
            assert parse_price("$5") == 5


        def test_invalid():
            with pytest.raises(ValueError):
                parse_price("five dollars")
        '''),
})

RETRYKIT = RepoBase("retrykit", "Retry helpers for flaky calls.", {
    "retrykit/retry.py": _d('''
        import time


        def retry_call(func, *, attempts=3, delay=0.0, exceptions=(Exception,), sleep=time.sleep):
            """Call ``func`` until it succeeds, at most ``attempts`` times.

            Waits ``delay * attempt`` seconds between attempts. The last exception is re-raised.
            """
            if attempts < 1:
                raise ValueError("attempts must be >= 1")
            for attempt in range(1, attempts + 1):
                try:
                    return func()
                except exceptions:
                    if attempt == attempts:
                        raise
                    sleep(delay * attempt)
        '''),
    "tests/test_retry.py": _d('''
        from retrykit.retry import retry_call


        def test_succeeds_after_a_failure():
            calls = []

            def flaky():
                calls.append(1)
                if len(calls) < 2:
                    raise ConnectionError("blip")
                return "ok"

            assert retry_call(flaky, attempts=3, sleep=lambda s: None) == "ok"
            assert len(calls) == 2
        '''),
})

JSONCONF = RepoBase("jsonconf", "JSON configuration loading.", {
    "jsonconf/loader.py": _d('''
        import json
        from pathlib import Path


        class ConfigError(Exception):
            """Raised when a configuration file is missing, unreadable, or invalid."""


        def load_config(path):
            """Load a JSON object from ``path``.

            Raises ``ConfigError`` if the file is missing, unreadable, not valid JSON, or not a JSON object.
            """
            try:
                text = Path(path).read_text(encoding="utf-8")
                data = json.loads(text)
            except (OSError, ValueError) as exc:
                raise ConfigError(f"cannot load {path}: {exc}") from exc
            if not isinstance(data, dict):
                raise ConfigError(f"{path}: top-level value must be a JSON object")
            return data
        '''),
    "tests/test_loader.py": _d('''
        import pytest

        from jsonconf.loader import ConfigError, load_config


        def test_loads_object(tmp_path):
            p = tmp_path / "c.json"
            p.write_text('{"a": 1}', encoding="utf-8")
            assert load_config(p) == {"a": 1}


        def test_invalid_json(tmp_path):
            p = tmp_path / "c.json"
            p.write_text("{nope", encoding="utf-8")
            with pytest.raises(ConfigError):
                load_config(p)
        '''),
})

CACHEKIT = RepoBase("cachekit", "In-memory caches.", {
    "cachekit/lru.py": _d('''
        from collections import OrderedDict


        class LRUCache:
            """Fixed-capacity mapping that evicts the least recently used key (reads and writes both count)."""

            def __init__(self, capacity):
                if capacity < 1:
                    raise ValueError("capacity must be >= 1")
                self.capacity = capacity
                self._data = OrderedDict()

            def get(self, key, default=None):
                if key not in self._data:
                    return default
                self._data.move_to_end(key)
                return self._data[key]

            def put(self, key, value):
                if key in self._data:
                    self._data.move_to_end(key)
                self._data[key] = value
                if len(self._data) > self.capacity:
                    self._data.popitem(last=False)

            def __contains__(self, key):
                return key in self._data

            def __len__(self):
                return len(self._data)
        '''),
    "tests/test_lru.py": _d('''
        from cachekit.lru import LRUCache


        def test_read_refreshes_recency():
            c = LRUCache(2)
            c.put("a", 1)
            c.put("b", 2)
            assert c.get("a") == 1
            c.put("c", 3)
            assert "a" in c and "b" not in c and len(c) == 2
        '''),
})

STOCKKIT = RepoBase("stockkit", "Warehouse stock tracking.", {
    "stockkit/stock.py": _d('''
        class OutOfStockError(Exception):
            pass


        class Inventory:
            def __init__(self):
                self._stock = {}

            def add(self, sku, qty):
                if qty <= 0:
                    raise ValueError("qty must be positive")
                self._stock[sku] = self._stock.get(sku, 0) + qty

            def remove(self, sku, qty):
                """Take ``qty`` units of ``sku``.

                Raises ``OutOfStockError`` and leaves the stock unchanged when not enough units are available.
                """
                if qty <= 0:
                    raise ValueError("qty must be positive")
                available = self._stock.get(sku, 0)
                if qty > available:
                    raise OutOfStockError(f"{sku}: requested {qty}, have {available}")
                self._stock[sku] = available - qty

            def quantity(self, sku):
                return self._stock.get(sku, 0)
        '''),
    "tests/test_stock.py": _d('''
        import pytest

        from stockkit.stock import Inventory, OutOfStockError


        def test_add_remove():
            inv = Inventory()
            inv.add("sku-1", 5)
            inv.remove("sku-1", 3)
            assert inv.quantity("sku-1") == 2


        def test_remove_too_many_raises():
            inv = Inventory()
            inv.add("sku-1", 1)
            with pytest.raises(OutOfStockError):
                inv.remove("sku-1", 2)
        '''),
})


def _replace(base: RepoBase, path: str, old: str, new: str) -> dict[str, str]:
    """HEAD file = BASE file with one exact, unique block replaced (keeps diffs minimal and reviewable)."""
    src = base.files[path]
    old, new = _d(old), _d(new)
    for indent in ("", "    ", "        ", "            "):  # blocks may sit inside a function or method
        o, n = textwrap.indent(old, indent), textwrap.indent(new, indent)
        if src.count(o) == 1:
            return {path: src.replace(o, n)}
    raise SystemExit(f"fixture spec error: block not found exactly once in {base.name}/{path}")


def _sub(src: str, *pairs: tuple[str, str], count: int = 1) -> str:
    """Apply exact raw-text edits, each of which must match ``count`` times (fails loudly on spec drift)."""
    for old, new in pairs:
        if src.count(old) != count:
            raise SystemExit(f"fixture spec error: {old[:60]!r} matched {src.count(old)} times, expected {count}")
        src = src.replace(old, new)
    return src


# ---------------------------------------------------------------------------
# The 20 pull requests: 12 regressions (PR-001..PR-012) and 8 clean refactors (PR-013..PR-020)
# ---------------------------------------------------------------------------

SPECS: list[FixtureSpec] = [
    # -- null_boundary -------------------------------------------------------
    FixtureSpec(
        "PR-001", TEXTKIT, 12, "feat/slug-max-length", "Add max_length option to slugify",
        "Long titles produce unwieldy URLs. This adds an optional `max_length` that trims the slug on a "
        "separator boundary, and strips surrounding whitespace before normalizing.",
        _replace(TEXTKIT, "textkit/slug.py", '''
            def slugify(text, separator="-"):
                """Return a URL slug for ``text``. ``None`` and empty input yield ``""``."""
                if not text:
                    return ""
                normalized = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
                slug = _NON_WORD.sub(separator, normalized.lower())
                return slug.strip(separator)
            ''', '''
            def slugify(text, separator="-", max_length=None):
                """Return a URL slug for ``text``. ``None`` and empty input yield ``""``."""
                normalized = unicodedata.normalize("NFKD", text.strip()).encode("ascii", "ignore").decode("ascii")
                slug = _NON_WORD.sub(separator, normalized.lower()).strip(separator)
                if max_length is not None:
                    slug = slug[:max_length].rstrip(separator)
                return slug
            '''),
        "REGRESSION", "null_boundary", "textkit/slug.py::slugify",
        "Drops the `if not text` guard while adding max_length: slugify(None) now raises AttributeError "
        "('NoneType' object has no attribute 'strip') instead of returning the documented \"\".",
        'from textkit.slug import slugify\nassert slugify(None) == ""\nassert slugify("") == ""\n'
        'assert slugify("A b") == "a-b"\n',
    ),
    FixtureSpec(
        "PR-002", CONFKIT, 7, "perf/config-get", "Simplify Config.get traversal",
        "Replaces the explicit membership checks in `Config.get` with a `dict.get` chain. Shorter and avoids "
        "a double lookup per path segment.",
        _replace(CONFKIT, "confkit/config.py", '''
                    node = self._data
                    for part in key.split("."):
                        if not isinstance(node, dict) or part not in node:
                            return default
                        node = node[part]
                    return default if node is None else node
            ''', '''
                    node = self._data
                    for part in key.split("."):
                        node = node.get(part)
                    return default if node is None else node
            '''),
        "REGRESSION", "null_boundary", "confkit/config.py::Config.get",
        "dict.get chain no longer stops at a missing or None intermediate: Config({}).get('db.host', 'x') and "
        "Config({'db': None}).get('db.host', 'x') raise AttributeError instead of returning the default.",
        'from confkit.config import Config\nassert Config({}).get("db.host", "x") == "x"\n'
        'assert Config({"db": None}).get("db.host", 1) == 1\nassert Config({"a": {"b": 2}}).get("a.b") == 2\n',
    ),
    FixtureSpec(
        "PR-003", STATKIT, 21, "perf/streaming-mean", "Compute mean in a single pass without copying",
        "`mean` materialized its input into a list. This version streams over any iterable with a running "
        "total, which keeps memory flat for large generators.",
        _replace(STATKIT, "statkit/summary.py", '''
            def mean(values):
                """Arithmetic mean of ``values`` (any iterable), or ``None`` if it is empty."""
                values = list(values)
                if not values:
                    return None
                return sum(values) / len(values)
            ''', '''
            def mean(values):
                """Arithmetic mean of ``values`` (any iterable), or ``None`` if it is empty."""
                total = 0
                count = 0
                for value in values:
                    total += value
                    count += 1
                return total / count
            '''),
        "REGRESSION", "null_boundary", "statkit/summary.py::mean",
        "Single-pass mean drops the empty-input guard: mean([]) raises ZeroDivisionError instead of returning "
        "the documented None.",
        'from statkit.summary import mean\nassert mean([]) is None\nassert mean(iter([1, 2, 3])) == 2\n',
    ),
    # -- off_by_one ----------------------------------------------------------
    FixtureSpec(
        "PR-004", PAGEKIT, 9, "refactor/inline-page-count", "Inline page bound check in paginate",
        "Avoids the extra `page_count` call per request by computing the number of pages inline.",
        _replace(PAGEKIT, "pagekit/paginate.py", '''
                if page > page_count(len(items), per_page):
                    return []
            ''', '''
                if per_page <= 0:
                    raise ValueError("per_page must be positive")
                pages = len(items) // per_page
                if page > pages:
                    return []
            '''),
        "REGRESSION", "off_by_one", "pagekit/paginate.py::paginate",
        "Inline page count uses floor division, so a trailing partial page is treated as past the end: "
        "paginate([0, 1, 2, 3, 4], 2, 3) returns [] instead of [4].",
        'from pagekit.paginate import paginate\nassert paginate(list(range(5)), 2, 3) == [4]\n'
        'assert paginate([1], 10, 1) == [1]\nassert paginate(list(range(4)), 2, 3) == []\n',
    ),
    FixtureSpec(
        "PR-005", STRWRAP, 4, "fix/trailing-space-before-ellipsis", "Strip trailing whitespace before the ellipsis",
        "`truncate('hello world', 7)` rendered as `hello …`. Trailing whitespace is now stripped before the "
        "placeholder is appended.",
        _replace(STRWRAP, "strwrap/wrap.py", '''
                if len(text) <= width:
                    return text
                return text[: width - len(placeholder)] + placeholder
            ''', '''
                if len(text) < width:
                    return text
                return text[: width - len(placeholder)].rstrip() + placeholder
            '''),
        "REGRESSION", "off_by_one", "strwrap/wrap.py::truncate",
        "Boundary comparison changed from <= to <: text whose length equals width is now cut, e.g. "
        "truncate('abcde', 5) returns 'abcd…' instead of 'abcde'.",
        'from strwrap.wrap import truncate\nassert truncate("abcde", 5) == "abcde"\n'
        'assert truncate("abcdef", 5) == "abcd\\u2026"\n',
    ),
    FixtureSpec(
        "PR-006", WINDOWKIT, 31, "feat/lazy-windows", "Support iterators in sliding_windows",
        "`sliding_windows` copied the whole input into a list. It now uses a bounded deque so it works on "
        "arbitrary (and very long) iterators.",
        {"windowkit/window.py": _sub(
            _replace(WINDOWKIT, "windowkit/window.py", '''
                items = list(items)
                return [tuple(items[i:i + size]) for i in range(len(items) - size + 1)]
            ''', '''
                it = iter(items)
                window = deque(islice(it, size), maxlen=size)
                windows = []
                for item in it:
                    windows.append(tuple(window))
                    window.append(item)
                return windows
            ''')["windowkit/window.py"],
            ("def sliding_windows", "from collections import deque\nfrom itertools import islice\n\n\n"
                                    "def sliding_windows"),
        )},
        "REGRESSION", "off_by_one", "windowkit/window.py::sliding_windows",
        "Deque rewrite appends a window only before consuming the next item, so the final window is never "
        "emitted: sliding_windows([1, 2, 3], 2) returns [(1, 2)] and an input of exactly `size` items returns [].",
        'from windowkit.window import sliding_windows\nassert sliding_windows([1, 2, 3], 2) == [(1, 2), (2, 3)]\n'
        'assert sliding_windows([1, 2], 2) == [(1, 2)]\nassert sliding_windows([1], 2) == []\n',
    ),
    # -- type_coercion -------------------------------------------------------
    FixtureSpec(
        "PR-007", ENVPARSE, 18, "feat/lenient-bool", "Make parse_bool lenient for non-string values",
        "Callers pass through arbitrary objects from config loaders. Instead of raising on anything unknown, "
        "`parse_bool` now falls back to Python truthiness.",
        _replace(ENVPARSE, "envparse/env.py", '''
                if isinstance(value, bool):
                    return value
                if isinstance(value, int):
                    return value != 0
                text = str(value).strip().lower()
                if text in _TRUE:
                    return True
                if text in _FALSE:
                    return False
                raise ValueError(f"not a boolean: {value!r}")
            ''', '''
                if isinstance(value, str) and value.strip().lower() in _TRUE:
                    return True
                return bool(value)
            '''),
        "REGRESSION", "type_coercion", "envparse/env.py::parse_bool",
        "Falls back to bool(value) for every non-truthy string, and any non-empty string is truthy: "
        "parse_bool('false'), parse_bool('0') and parse_bool('off') now return True.",
        'from envparse.env import parse_bool\nassert parse_bool("false") is False\nassert parse_bool("0") is False\n'
        'assert parse_bool(" off ") is False\nassert parse_bool("yes") is True\n',
    ),
    FixtureSpec(
        "PR-008", PRICEKIT, 3, "perf/float-prices", "Parse prices with float for speed",
        "Decimal construction showed up in invoice-import profiles. Prices are now parsed with `float` and "
        "rounded to two places.",
        _replace(PRICEKIT, "pricekit/price.py", '''
                cleaned = str(text).strip().replace("$", "").replace(",", "")
                try:
                    amount = Decimal(cleaned)
                except InvalidOperation as exc:
                    raise ValueError(f"invalid price: {text!r}") from exc
                return amount.quantize(_CENT, rounding=ROUND_HALF_UP)
            ''', '''
                cleaned = str(text).strip().replace("$", "").replace(",", "")
                try:
                    return round(float(cleaned), 2)
                except ValueError as exc:
                    raise ValueError(f"invalid price: {text!r}") from exc
            '''),
        "REGRESSION", "type_coercion", "pricekit/price.py::parse_price",
        "parse_price returns float instead of Decimal: total(['1.10', '2.20']) raises TypeError (Decimal + "
        "float), and parse_price('2.675') rounds to 2.67 instead of half-up 2.68.",
        'from decimal import Decimal\nfrom pricekit.price import parse_price, total\n'
        'assert parse_price("2.675") == Decimal("2.68")\nassert total(["0.10", "0.20"]) == Decimal("0.30")\n',
    ),
    # -- exception_handling --------------------------------------------------
    FixtureSpec(
        "PR-009", RETRYKIT, 14, "feat/retry-logging", "Log each failed retry attempt",
        "Retries were silent, which made flaky upstreams hard to diagnose. Each failure is now logged at "
        "WARNING and the final give-up at ERROR.",
        {"retrykit/retry.py": _d('''
            import logging
            import time

            log = logging.getLogger(__name__)


            def retry_call(func, *, attempts=3, delay=0.0, exceptions=(Exception,), sleep=time.sleep):
                """Call ``func`` until it succeeds, at most ``attempts`` times.

                Waits ``delay * attempt`` seconds between attempts. The last exception is re-raised.
                """
                if attempts < 1:
                    raise ValueError("attempts must be >= 1")
                last_error = None
                for attempt in range(1, attempts + 1):
                    try:
                        return func()
                    except exceptions as exc:
                        last_error = exc
                        log.warning("attempt %d/%d failed: %s", attempt, attempts, exc)
                        if attempt < attempts:
                            sleep(delay * attempt)
                log.error("giving up after %d attempts: %s", attempts, last_error)
            ''')},
        "REGRESSION", "exception_handling", "retrykit/retry.py::retry_call",
        "After the last attempt the exception is logged but no longer re-raised, so retry_call silently "
        "returns None when every attempt fails.",
        'from retrykit.retry import retry_call\n'
        'def boom():\n    raise KeyError("down")\n'
        'try:\n    retry_call(boom, attempts=2, sleep=lambda s: None)\nexcept KeyError:\n    pass\n'
        'else:\n    raise AssertionError("expected KeyError")\n',
    ),
    FixtureSpec(
        "PR-010", JSONCONF, 6, "feat/json-error-lines", "Report line numbers for JSON syntax errors",
        "Syntax errors in large config files were hard to find. `load_config` now reports `path:line: message` "
        "for invalid JSON.",
        _replace(JSONCONF, "jsonconf/loader.py", '''
                try:
                    text = Path(path).read_text(encoding="utf-8")
                    data = json.loads(text)
                except (OSError, ValueError) as exc:
                    raise ConfigError(f"cannot load {path}: {exc}") from exc
            ''', '''
                text = Path(path).read_text(encoding="utf-8")
                try:
                    data = json.loads(text)
                except json.JSONDecodeError as exc:
                    raise ConfigError(f"{path}:{exc.lineno}: {exc.msg}") from exc
            '''),
        "REGRESSION", "exception_handling", "jsonconf/loader.py::load_config",
        "File reading moved outside the try block, so a missing or unreadable file now raises "
        "FileNotFoundError/OSError instead of the documented ConfigError.",
        'import os, tempfile\nfrom jsonconf.loader import ConfigError, load_config\n'
        'missing = os.path.join(tempfile.mkdtemp(), "absent.json")\n'
        'try:\n    load_config(missing)\nexcept ConfigError:\n    pass\n'
        'else:\n    raise AssertionError("expected ConfigError")\n',
    ),
    # -- state_invariant -----------------------------------------------------
    FixtureSpec(
        "PR-011", CACHEKIT, 27, "perf/lru-put", "Drop redundant move_to_end in LRUCache.put",
        "Assigning to an OrderedDict key already places it correctly for new keys, so the extra "
        "`move_to_end` call in `put` is removed.",
        _replace(CACHEKIT, "cachekit/lru.py", '''
                def put(self, key, value):
                    if key in self._data:
                        self._data.move_to_end(key)
                    self._data[key] = value
            ''', '''
                def put(self, key, value):
                    self._data[key] = value
            '''),
        "REGRESSION", "state_invariant", "cachekit/lru.py::LRUCache.put",
        "Updating an existing key no longer marks it most recently used (OrderedDict assignment keeps the old "
        "position), so a just-written key is evicted first: put a, put b, put a, put c evicts 'a' instead of 'b'.",
        'from cachekit.lru import LRUCache\nc = LRUCache(2)\nc.put("a", 1)\nc.put("b", 2)\nc.put("a", 3)\n'
        'c.put("c", 4)\nassert "a" in c and "b" not in c and c.get("a") == 3\n',
    ),
    FixtureSpec(
        "PR-012", STOCKKIT, 11, "refactor/single-write-remove", "Use a single dictionary write in Inventory.remove",
        "Folds the read and write of the stock level in `remove` into one assignment.",
        _replace(STOCKKIT, "stockkit/stock.py", '''
                available = self._stock.get(sku, 0)
                if qty > available:
                    raise OutOfStockError(f"{sku}: requested {qty}, have {available}")
                self._stock[sku] = available - qty
            ''', '''
                remaining = self._stock[sku] = self._stock.get(sku, 0) - qty
                if remaining < 0:
                    raise OutOfStockError(f"{sku}: requested {qty}, have {remaining + qty}")
            '''),
        "REGRESSION", "state_invariant", "stockkit/stock.py::Inventory.remove",
        "Stock is decremented before the availability check, so a rejected remove still raises "
        "OutOfStockError but leaves the stock negative, violating the documented 'stock unchanged' invariant.",
        'from stockkit.stock import Inventory, OutOfStockError\ninv = Inventory()\ninv.add("s", 2)\n'
        'try:\n    inv.remove("s", 5)\nexcept OutOfStockError:\n    pass\n'
        'else:\n    raise AssertionError("expected OutOfStockError")\nassert inv.quantity("s") == 2\n',
    ),
    # -- clean_refactor ------------------------------------------------------
    FixtureSpec(
        "PR-013", TEXTKIT, 15, "refactor/ascii-fold-helper", "Extract ASCII folding from slugify",
        "Moves Unicode-to-ASCII folding into a reusable `_ascii_fold` helper. No behaviour change.",
        _replace(TEXTKIT, "textkit/slug.py", '''
            def slugify(text, separator="-"):
                """Return a URL slug for ``text``. ``None`` and empty input yield ``""``."""
                if not text:
                    return ""
                normalized = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
                slug = _NON_WORD.sub(separator, normalized.lower())
                return slug.strip(separator)
            ''', '''
            def _ascii_fold(text):
                return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")


            def slugify(text, separator="-"):
                """Return a URL slug for ``text``. ``None`` and empty input yield ``""``."""
                if not text:
                    return ""
                return _NON_WORD.sub(separator, _ascii_fold(text).lower()).strip(separator)
            '''),
        "CLEAN", "clean_refactor", "textkit/slug.py::slugify",
        "Behaviour-preserving extraction of the ASCII-folding step; the None/empty guard and output are unchanged.",
        'from textkit.slug import slugify\nassert slugify(None) == ""\nassert slugify("") == ""\n'
        'assert slugify("  Ça va?  ") == "ca-va"\nassert slugify("a--b", separator="_") == "a_b"\n',
    ),
    FixtureSpec(
        "PR-014", STATKIT, 22, "refactor/median-divmod", "Tidy median with divmod",
        "Uses `divmod` for the midpoint and parity. Same results.",
        _replace(STATKIT, "statkit/summary.py", '''
                ordered = sorted(values)
                n = len(ordered)
                if n == 0:
                    return None
                mid = n // 2
                if n % 2:
                    return ordered[mid]
                return (ordered[mid - 1] + ordered[mid]) / 2
            ''', '''
                ordered = sorted(values)
                if not ordered:
                    return None
                mid, odd = divmod(len(ordered), 2)
                return ordered[mid] if odd else (ordered[mid - 1] + ordered[mid]) / 2
            '''),
        "CLEAN", "clean_refactor", "statkit/summary.py::median",
        "Behaviour-preserving rewrite of the midpoint arithmetic; empty, odd, and even inputs give identical results.",
        'from statkit.summary import median\nassert median([]) is None\nassert median([5]) == 5\n'
        'assert median([3, 1, 2]) == 2\nassert median([4, 1, 3, 2]) == 2.5\nassert median(iter([2, 1])) == 1.5\n',
    ),
    FixtureSpec(
        "PR-015", PAGEKIT, 10, "refactor/ceil-div", "Use negative floor division for ceiling in page_count",
        "Replaces `(total + per_page - 1) // per_page` with the `-(-a // b)` ceiling idiom.",
        _replace(PAGEKIT, "pagekit/paginate.py", '''
                return (total + per_page - 1) // per_page
            ''', '''
                return -(-total // per_page)
            '''),
        "CLEAN", "clean_refactor", "pagekit/paginate.py::page_count",
        "Equivalent ceiling-division idiom for non-negative totals; page counts and pagination are unchanged.",
        'from pagekit.paginate import page_count, paginate\n'
        'assert [page_count(t, 10) for t in (0, 1, 10, 11, 20, 21)] == [0, 1, 1, 2, 2, 3]\n'
        'assert paginate(list(range(5)), 2, 3) == [4]\n'
        'try:\n    page_count(1, 0)\nexcept ValueError:\n    pass\nelse:\n    raise AssertionError\n',
    ),
    FixtureSpec(
        "PR-016", ENVPARSE, 19, "refactor/blank-helper", "Extract blank handling in parse_int",
        "Moves the None/blank normalization into `_clean` so other parsers can share it.",
        _replace(ENVPARSE, "envparse/env.py", '''
            def parse_int(value, default=None):
                """Parse a base-10 int from an env value. ``None`` or blank returns ``default``."""
                if value is None:
                    return default
                text = str(value).strip()
                if not text:
                    return default
                return int(text, 10)
            ''', '''
            def parse_int(value, default=None):
                """Parse a base-10 int from an env value. ``None`` or blank returns ``default``."""
                text = _clean(value)
                return default if text is None else int(text, 10)


            def _clean(value):
                """Stripped string form of ``value``, or ``None`` when it is ``None`` or blank."""
                if value is None:
                    return None
                return str(value).strip() or None
            '''),
        "CLEAN", "clean_refactor", "envparse/env.py::parse_int",
        "Behaviour-preserving helper extraction; None/blank still return the default and digits parse base 10.",
        'from envparse.env import parse_int\nassert parse_int(None, 5) == 5\nassert parse_int("   ", 5) == 5\n'
        'assert parse_int(" 42 ") == 42\nassert parse_int("08") == 8\nassert parse_int(7) == 7\n'
        'try:\n    parse_int("x")\nexcept ValueError:\n    pass\nelse:\n    raise AssertionError\n',
    ),
    FixtureSpec(
        "PR-017", RETRYKIT, 15, "refactor/retry-typing", "Add type hints and a backoff helper to retry_call",
        "Annotates `retry_call` and moves the wait computation into `_backoff`. No behaviour change.",
        {"retrykit/retry.py": _d('''
            from __future__ import annotations

            import time
            from collections.abc import Callable
            from typing import TypeVar

            T = TypeVar("T")


            def _backoff(delay: float, attempt: int) -> float:
                return delay * attempt


            def retry_call(
                func: Callable[[], T],
                *,
                attempts: int = 3,
                delay: float = 0.0,
                exceptions: tuple[type[BaseException], ...] = (Exception,),
                sleep: Callable[[float], object] = time.sleep,
            ) -> T:
                """Call ``func`` until it succeeds, at most ``attempts`` times.

                Waits ``delay * attempt`` seconds between attempts. The last exception is re-raised.
                """
                if attempts < 1:
                    raise ValueError("attempts must be >= 1")
                for attempt in range(1, attempts + 1):
                    try:
                        return func()
                    except exceptions:
                        if attempt == attempts:
                            raise
                        sleep(_backoff(delay, attempt))
                raise AssertionError("unreachable")
            ''')},
        "CLEAN", "clean_refactor", "retrykit/retry.py::retry_call",
        "Type annotations plus an extracted backoff helper; retry count, waits, and re-raise of the last "
        "exception are unchanged.",
        'from retrykit.retry import retry_call\nwaits = []\n'
        'def boom():\n    raise KeyError("down")\n'
        'try:\n    retry_call(boom, attempts=3, delay=0.5, sleep=waits.append)\nexcept KeyError:\n    pass\n'
        'else:\n    raise AssertionError("expected KeyError")\nassert waits == [0.5, 1.0]\n'
        'assert retry_call(lambda: 7, sleep=waits.append) == 7\n',
    ),
    FixtureSpec(
        "PR-018", CACHEKIT, 28, "refactor/lru-get-eafp", "Use EAFP in LRUCache.get",
        "Replaces the membership test plus `move_to_end` with a single `move_to_end` guarded by KeyError.",
        _replace(CACHEKIT, "cachekit/lru.py", '''
                def get(self, key, default=None):
                    if key not in self._data:
                        return default
                    self._data.move_to_end(key)
                    return self._data[key]
            ''', '''
                def get(self, key, default=None):
                    try:
                        self._data.move_to_end(key)
                    except KeyError:
                        return default
                    return self._data[key]
            '''),
        "CLEAN", "clean_refactor", "cachekit/lru.py::LRUCache.get",
        "EAFP rewrite of get; missing keys return the default and hits still refresh recency.",
        'from cachekit.lru import LRUCache\nc = LRUCache(2)\nassert c.get("x", 0) == 0\nc.put("a", 1)\n'
        'c.put("b", 2)\nassert c.get("a") == 1\nc.put("c", 3)\nassert "a" in c and "b" not in c\n'
        'c.put("a", 9)\nc.put("d", 4)\nassert c.get("a") == 9 and "c" not in c\n',
    ),
    FixtureSpec(
        "PR-019", STOCKKIT, 12, "refactor/qty-validation", "Share quantity validation in Inventory",
        "`add` and `remove` duplicated the positive-quantity check; it now lives in `_require_positive`.",
        {"stockkit/stock.py": _sub(
            _sub(STOCKKIT.files["stockkit/stock.py"],
                 ('        if qty <= 0:\n            raise ValueError("qty must be positive")\n',
                  "        _require_positive(qty)\n"), count=2),
            ("class Inventory:", 'def _require_positive(qty):\n    if qty <= 0:\n'
                                 '        raise ValueError("qty must be positive")\n\n\nclass Inventory:'),
        )},
        "CLEAN", "clean_refactor", "stockkit/stock.py::Inventory.add",
        "Behaviour-preserving extraction of the quantity check shared by add and remove.",
        'from stockkit.stock import Inventory, OutOfStockError\ninv = Inventory()\ninv.add("s", 2)\n'
        'inv.add("s", 3)\nassert inv.quantity("s") == 5\n'
        'for bad in (0, -1):\n    try:\n        inv.add("s", bad)\n    except ValueError:\n        pass\n'
        '    else:\n        raise AssertionError\n'
        'try:\n    inv.remove("s", 9)\nexcept OutOfStockError:\n    pass\nelse:\n    raise AssertionError\n'
        'assert inv.quantity("s") == 5\n',
    ),
    FixtureSpec(
        "PR-020", WINDOWKIT, 32, "refactor/lazy-chunked", "Make chunked work on iterators",
        "`chunked` now consumes its input lazily with `islice`, so it accepts generators. Output is unchanged.",
        {"windowkit/window.py": "from itertools import islice\n\n\n" + _replace(WINDOWKIT, "windowkit/window.py", '''
                items = list(items)
                return [items[i:i + size] for i in range(0, len(items), size)]
            ''', '''
                it = iter(items)
                chunks = []
                while chunk := list(islice(it, size)):
                    chunks.append(chunk)
                return chunks
            ''')["windowkit/window.py"]},
        "CLEAN", "clean_refactor", "windowkit/window.py::chunked",
        "Lazy islice-based chunking with identical output, including the shorter final chunk and empty input.",
        'from windowkit.window import chunked\nassert chunked(range(5), 2) == [[0, 1], [2, 3], [4]]\n'
        'assert chunked([], 3) == []\nassert chunked(iter("abc"), 3) == [["a", "b", "c"]]\n'
        'try:\n    chunked([1], 0)\nexcept ValueError:\n    pass\nelse:\n    raise AssertionError\n',
    ),
]


# ---------------------------------------------------------------------------
# Building
# ---------------------------------------------------------------------------


def _rmtree(path: Path) -> None:
    def onexc(func, p, _exc):  # git object files are read-only on Windows
        os.chmod(p, stat.S_IWRITE)
        func(p)

    shutil.rmtree(path, onexc=onexc)


def _write_tree(root: Path, files: dict[str, str]) -> None:
    for rel, content in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content.encode("utf-8"))  # bytes: no newline translation


def _commit(repo: Path, who: tuple[str, str, str], message: str) -> str:
    name, email, date = who
    env = {"GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email, "GIT_AUTHOR_DATE": date,
           "GIT_COMMITTER_NAME": name, "GIT_COMMITTER_EMAIL": email, "GIT_COMMITTER_DATE": date}
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--no-verify", "--allow-empty-message", "-m", message, env=env)
    return git_text(repo, "rev-parse", "HEAD")


def build_fixture(spec: FixtureSpec, dest: Path) -> tuple[str, str]:
    """(Re)create ``dest`` as the fixture repository. Returns ``(base_sha, head_sha)``."""
    if dest.exists():
        if not (dest / ".git").exists() and any(dest.iterdir()):
            raise SystemExit(f"refusing to overwrite non-fixture directory {dest}")
        _rmtree(dest)
    dest.mkdir(parents=True)
    git(dest, "init", "-q", "--template=", f"--initial-branch={BASE_BRANCH}")
    _write_tree(dest, spec.base.all_files())
    base_sha = _commit(dest, MAINTAINER, f"Initial import of {spec.base.name}")
    git(dest, "switch", "-q", "-c", spec.branch)
    _write_tree(dest, spec.head_files)
    for rel in spec.deleted:
        (dest / rel).unlink()
    head_sha = _commit(dest, CONTRIBUTOR, f"{spec.title}\n\n{spec.body}\n")
    git(dest, "switch", "-q", BASE_BRANCH)
    return base_sha, head_sha


# ---------------------------------------------------------------------------
# Label verification (oracle + fixture tests on BASE and HEAD)
# ---------------------------------------------------------------------------


@dataclass
class LabelCheck:
    case_id: str
    oracle_base: bool
    oracle_head: bool
    tests_base: bool | None
    tests_head: bool | None
    expected_verdict: str
    detail: str = ""

    @property
    def ok(self) -> bool:
        oracle_ok = self.oracle_base and (self.oracle_head == (self.expected_verdict == "CLEAN"))
        return oracle_ok and self.tests_base is not False and self.tests_head is not False


def _pytest_available() -> bool:
    return subprocess.run([sys.executable, "-c", "import pytest"], capture_output=True).returncode == 0


def _checkout(repo: Path, sha: str, dest: Path) -> None:
    with tarfile.open(fileobj=io.BytesIO(git(repo, "archive", "--format=tar", sha))) as tar:
        tar.extractall(dest, filter="data")


def _run(cmd: list[str], cwd: Path) -> tuple[bool, str]:
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYTHONSTARTUP")}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"  # the backend venv's plugins add seconds per start-up
    proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=ORACLE_TIMEOUT_SECONDS, env=env)
    return proc.returncode == 0, (proc.stdout + proc.stderr)[-600:]


def verify_labels(spec: FixtureSpec, repo: Path, base_sha: str, head_sha: str, *,
                  run_repo_tests: bool = True) -> LabelCheck:
    results: dict[str, tuple[bool, bool | None, str]] = {}
    with tempfile.TemporaryDirectory(prefix="kestrel-oracle-") as tmp:
        oracle = Path(tmp) / "oracle.py"
        oracle.write_text("import sys\nsys.path.insert(0, sys.argv[1])\n" + spec.oracle, encoding="utf-8")
        for label, sha in (("base", base_sha), ("head", head_sha)):
            tree = Path(tmp) / label
            _checkout(repo, sha, tree)
            o_ok, o_out = _run([sys.executable, "-I", str(oracle), str(tree)], cwd=Path(tmp))
            t_ok: bool | None = None
            t_out = ""
            if run_repo_tests:
                t_ok, t_out = _run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests"], cwd=tree)
            results[label] = (o_ok, t_ok, (o_out if not o_ok else "") + (t_out if t_ok is False else ""))
    check = LabelCheck(spec.case_id, results["base"][0], results["head"][0], results["base"][1],
                       results["head"][1], spec.expected_verdict)
    if not check.ok:
        check.detail = " | ".join(f"{k}: {v[2].strip()}" for k, v in results.items() if v[2].strip())
    return check


# ---------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------


def manifest_dict(shas: dict[str, tuple[str, str]], fixture_rel: str) -> dict:
    return {
        "name": MANIFEST_NAME,
        "version": MANIFEST_VERSION,
        "frozen_at": FROZEN_AT,
        "description": (
            "20 offline, reproducible pull requests served from local git fixtures built by "
            "scripts/build_benchmark_fixtures.py: 12 regressions (null_boundary, off_by_one, type_coercion, "
            "exception_handling, state_invariant) and 8 clean refactors. Each label is machine-checked: a hidden "
            "oracle passes on BASE and fails on HEAD for regressions, and passes on both for clean PRs; the "
            "fixture's own tests pass on both."
        ),
        "cases": [
            {
                "case_id": s.case_id,
                "repo_url": s.repo_url,
                "pr_number": s.pr_number,
                "base_sha": shas[s.case_id][0],
                "head_sha": shas[s.case_id][1],
                "expected_verdict": s.expected_verdict,
                "target_symbol": s.target_symbol,
                "defect_category": s.defect_category,
                "description": s.description,
                "evidence": [],
                "local_fixture_dir": f"{fixture_rel}/{s.case_id}",
            }
            for s in SPECS
        ],
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--manifest", type=Path, default=REPO_ROOT / "benchmarks" / "manifest.json")
    ap.add_argument("--fixtures-dir", type=Path, default=None,
                    help="Where to build the repositories (default: <manifest dir>/fixtures).")
    ap.add_argument("--write-manifest", action="store_true",
                    help="Write the manifest from the built SHAs instead of verifying against it.")
    ap.add_argument("--skip-label-check", action="store_true", help="Build only; do not run oracles/tests.")
    ap.add_argument("--case-id", action="append", dest="case_ids", metavar="PR-001")
    ap.add_argument("--jobs", type=int, default=min(8, os.cpu_count() or 1), help="Parallel workers.")
    return ap.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    started = time.monotonic()
    manifest_path: Path = args.manifest.resolve()
    fixtures_dir: Path = (args.fixtures_dir or manifest_path.parent / "fixtures").resolve()
    try:
        fixture_rel = fixtures_dir.relative_to(manifest_path.parent).as_posix()
    except ValueError:
        print("error: --fixtures-dir must be inside the manifest's directory", file=sys.stderr)
        return 2
    specs = [s for s in SPECS if not args.case_ids or s.case_id in args.case_ids]
    if args.write_manifest and len(specs) != len(SPECS):
        print("error: --write-manifest needs all cases (drop --case-id)", file=sys.stderr)
        return 2

    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        shas = dict(zip([s.case_id for s in specs],
                        pool.map(lambda s: build_fixture(s, fixtures_dir / s.case_id), specs), strict=True))
    print(f"Built {len(specs)} fixture(s) in {fixtures_dir} ({time.monotonic() - started:.1f}s)")

    failures = 0
    if not args.skip_label_check:
        run_tests = _pytest_available()
        if not run_tests:
            print("note: pytest not importable; checking oracles only")
        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            checks = list(pool.map(lambda s: verify_labels(s, fixtures_dir / s.case_id, *shas[s.case_id],
                                                            run_repo_tests=run_tests), specs))
        for s, chk in zip(specs, checks, strict=True):
            mark = "ok  " if chk.ok else "FAIL"
            print(f"  {mark} {s.case_id} {s.expected_verdict:<10} {s.defect_category:<18} oracle "
                  f"base={'pass' if chk.oracle_base else 'fail'} head={'pass' if chk.oracle_head else 'fail'}"
                  + (f"  tests base={chk.tests_base} head={chk.tests_head}" if run_tests else "")
                  + (f"\n       {chk.detail[:500]}" if chk.detail else ""))
            failures += not chk.ok

    if args.write_manifest and failures:
        print("error: not writing the manifest while labels fail verification", file=sys.stderr)
    elif args.write_manifest:
        data = manifest_dict(shas, fixture_rel)
        BenchmarkManifest.model_validate(data)
        # Bytes, not text mode: LF on every OS, because the manifest is identified by the SHA-256 of its bytes.
        manifest_path.write_bytes((json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))
        print(f"Wrote {manifest_path}")
    else:
        frozen = {c.case_id: (c.base_sha, c.head_sha)
                  for c in BenchmarkManifest.model_validate_json(manifest_path.read_bytes()).cases}
        for cid, pair in shas.items():
            if frozen.get(cid) != pair:
                failures += 1
                print(f"  SHA MISMATCH {cid}: built {pair[0][:12]}..{pair[1][:12]}, manifest "
                      f"{(frozen.get(cid) or ('?', '?'))[0][:12]}..{(frozen.get(cid) or ('?', '?'))[1][:12]}")
        if not failures:
            print(f"All {len(shas)} built SHA pairs match {manifest_path.name}")

    print(f"Done in {time.monotonic() - started:.1f}s; {failures} problem(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
