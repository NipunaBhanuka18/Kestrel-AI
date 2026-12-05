"""Static impact analysis for a PR.

Three stages, all deterministic (no LLM):

1. **Hunk parsing:** unified diff → exact HEAD-side changed line ranges per file.
2. **Symbol resolution:** changed lines → the innermost function / method / class containing them.
   Python uses the stdlib ``ast`` module. JavaScript/TypeScript uses a structural scanner that masks
   strings/comments and matches braces (heuristic; a tree-sitter upgrade is on the roadmap).
3. **Related-file discovery:** the repository tree at ``head_sha`` is searched for tests of the changed
   modules, modules the changed files import, and callers that reference the modified symbols. Up to
   ``context_max_related_files`` are fetched within a character budget.

Stages 1–2 and candidate ranking are pure functions; only :func:`discover_related_files` performs I/O.
"""

from __future__ import annotations

import ast
import asyncio
import posixpath
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from app.core.config import Settings, get_settings
from app.schemas.pr_schema import (
    ChangedFile,
    Language,
    LineRange,
    ModifiedSymbol,
    RelatedFile,
    RelatedReason,
    SymbolKind,
)

if TYPE_CHECKING:
    from app.schemas.github import RepoTree
    from app.tools.github_mcp import GitHubMCPClient

# ---------------------------------------------------------------------------
# Languages
# ---------------------------------------------------------------------------

_LANG_BY_EXT: dict[str, Language] = {
    ".py": "python",
    ".pyi": "python",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
}
_JS_EXTS = (".ts", ".tsx", ".js", ".jsx", ".mts", ".cts", ".mjs", ".cjs")

_EXCLUDED_DIRS = frozenset(
    {"node_modules", "dist", "build", ".next", ".venv", "venv", "vendor", "__pycache__",
     "site-packages", "coverage", ".git", "out", ".tox"}
)


def detect_language(path: str) -> Language:
    if path.endswith((".min.js", ".d.ts")):
        return "other"
    return _LANG_BY_EXT.get(posixpath.splitext(path)[1].lower(), "other")


def _is_code(lang: Language) -> bool:
    return lang != "other"


def _same_family(a: Language, b: Language) -> bool:
    js = {"javascript", "typescript"}
    return a == b or (a in js and b in js)


def is_test_path(path: str) -> bool:
    base = posixpath.basename(path)
    return (
        base.startswith("test_")
        or base.endswith(("_test.py",))
        or bool(re.search(r"\.(test|spec)\.[cm]?[jt]sx?$", base))
        or "/__tests__/" in f"/{path}"
    )


# ---------------------------------------------------------------------------
# 1. Hunk parsing
# ---------------------------------------------------------------------------

_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


@dataclass(frozen=True)
class Hunk:
    old_start: int
    old_count: int
    new_start: int
    new_count: int
    added: tuple[int, ...]  # HEAD line numbers of '+' lines
    deletion_anchors: tuple[int, ...]  # HEAD line adjacent to each run of '-' lines


def parse_hunks(patch: str | None) -> list[Hunk]:
    """Parse a unified diff (as returned by GitHub's PR files API) into hunks with HEAD-side lines."""
    if not patch:
        return []
    hunks: list[Hunk] = []
    cur: dict[str, int] | None = None
    added: list[int] = []
    anchors: list[int] = []
    new_line = 0
    prev_was_deletion = False

    def flush() -> None:
        if cur is not None:
            hunks.append(Hunk(cur["os"], cur["oc"], cur["ns"], cur["nc"], tuple(added), tuple(anchors)))

    for line in patch.splitlines():
        m = _HUNK_RE.match(line)
        if m:
            flush()
            cur = {
                "os": int(m[1]), "oc": int(m[2]) if m[2] is not None else 1,
                "ns": int(m[3]), "nc": int(m[4]) if m[4] is not None else 1,
            }
            added, anchors = [], []
            new_line = cur["ns"]
            prev_was_deletion = False
            continue
        if cur is None or line.startswith("\\"):  # preamble or "\ No newline at end of file"
            continue
        if line.startswith("+"):
            added.append(new_line)
            new_line += 1
            prev_was_deletion = False
        elif line.startswith("-"):
            if not prev_was_deletion:
                # Removed code sat between HEAD lines (new_line - 1) and new_line. Anchor on the line
                # above so deletions at the end of a body are attributed to that body.
                anchors.append(max(new_line - 1, 1))
            prev_was_deletion = True
        else:
            new_line += 1
            prev_was_deletion = False
    flush()
    return hunks


def collapse_ranges(lines: Iterable[int]) -> list[LineRange]:
    out: list[LineRange] = []
    for n in sorted(set(lines)):
        if out and n == out[-1].end + 1:
            out[-1] = LineRange(start=out[-1].start, end=n)
        else:
            out.append(LineRange(start=n, end=n))
    return out


def changed_line_ranges(patch: str | None) -> list[LineRange]:
    lines: set[int] = set()
    for h in parse_hunks(patch):
        lines.update(h.added)
        lines.update(h.deletion_anchors)
    return collapse_ranges(lines)


def _expand(ranges: Iterable[LineRange]) -> set[int]:
    return {n for r in ranges for n in range(r.start, r.end + 1)}


# ---------------------------------------------------------------------------
# 2. Symbol extraction
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SymbolDef:
    name: str
    qualified_name: str
    kind: SymbolKind
    start: int
    end: int


def extract_python_symbols(source: str) -> list[SymbolDef]:
    """All function/method/class definitions with decorator-inclusive line spans. [] on syntax errors."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError, MemoryError):  # pathological nesting must not crash a run
        return []
    out: list[SymbolDef] = []

    def visit(node: ast.AST, prefix: str, in_class: bool) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                start = min([child.lineno, *(d.lineno for d in child.decorator_list)])
                end = child.end_lineno or child.lineno
                is_class = isinstance(child, ast.ClassDef)
                kind: SymbolKind = "class" if is_class else ("method" if in_class else "function")
                qualified = f"{prefix}.{child.name}" if prefix else child.name
                out.append(SymbolDef(child.name, qualified, kind, start, end))
                visit(child, qualified, is_class)
            else:
                visit(child, prefix, in_class)  # defs nested in if/try/with blocks

    try:
        visit(tree, "", False)
    except RecursionError:
        return out  # keep what was collected before the depth limit
    return out


def mask_js_source(source: str) -> str:
    """Blank out string, template, and comment contents (keeping newlines) so structure can be scanned."""
    out = list(source)
    i, n = 0, len(source)
    while i < n:
        c = source[i]
        nxt = source[i + 1] if i + 1 < n else ""
        if c == "/" and nxt == "/":
            j = source.find("\n", i)
            j = n if j == -1 else j
            for k in range(i, j):
                out[k] = " "
            i = j
        elif c == "/" and nxt == "*":
            j = source.find("*/", i + 2)
            j = n if j == -1 else j + 2
            for k in range(i, j):
                if source[k] != "\n":
                    out[k] = " "
            i = j
        elif c in "'\"`":
            j = i + 1
            while j < n and source[j] != c:
                if source[j] == "\\":
                    j += 1
                elif source[j] == "\n" and c != "`":
                    break  # unterminated single-line string
                j += 1
            for k in range(i + 1, min(j, n)):
                if source[k] != "\n":
                    out[k] = " "
            i = j + 1
        else:
            i += 1
    return "".join(out)


_IDENT = r"[A-Za-z_$][\w$]*"
_JS_FUNC_RE = re.compile(rf"\b(?:async\s+)?function\s*\*?\s*({_IDENT})\s*(?:<[^>]*>)?\s*\(")
_JS_CLASS_RE = re.compile(rf"\bclass\s+({_IDENT})")
_JS_ARROW_RE = re.compile(
    rf"\b(?:const|let|var)\s+({_IDENT})\s*(?::[^=;]+)?=\s*(?:async\s+)?"
    rf"(?:function\b|(?:<[^>]*>\s*)?\([^)]*\)\s*(?::\s*[^=;{{]+)?=>|{_IDENT}\s*=>)"
)
_JS_METHOD_RE = re.compile(
    rf"^[ \t]*(?:(?:public|private|protected|static|async|readonly|override|abstract|get|set)\s+)*"
    rf"#?({_IDENT})\s*(?:<[^>]*>)?\s*\([^)]*\)\s*(?::\s*[^{{;]+)?\{{",
    re.MULTILINE,
)
_JS_NOT_METHODS = frozenset({"if", "for", "while", "switch", "catch", "function", "return", "with", "else", "do"})


def _line_of(offsets: list[int], pos: int) -> int:
    lo, hi = 0, len(offsets) - 1
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if offsets[mid] <= pos:
            lo = mid
        else:
            hi = mid - 1
    return lo + 1


def _match_brace(masked: str, open_pos: int) -> int:
    depth = 0
    for i in range(open_pos, len(masked)):
        if masked[i] == "{":
            depth += 1
        elif masked[i] == "}":
            depth -= 1
            if depth == 0:
                return i
    return len(masked) - 1


def _body_end(masked: str, pos: int, *, arrow: bool) -> int:
    """Offset where the declaration starting at ``pos`` ends (closing brace or statement end)."""
    if arrow:
        arrow_at = masked.find("=>", pos)
        k = arrow_at + 2
        while k < len(masked) and masked[k] in " \t\r\n":
            k += 1
        if k < len(masked) and masked[k] == "{":
            return _match_brace(masked, k)
        depth = 0  # expression body: runs to ';' or newline at depth 0
        for i in range(k, len(masked)):
            ch = masked[i]
            if ch in "([{":
                depth += 1
            elif ch in ")]}":
                depth -= 1
                if depth < 0:
                    return i
            elif ch in ";\n" and depth == 0:
                return i
        return len(masked) - 1
    depth = 0
    for i in range(pos, len(masked)):
        ch = masked[i]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "{" and depth == 0:
            return _match_brace(masked, i)
        elif ch == ";" and depth == 0:
            return i  # overload / abstract declaration without body
    return len(masked) - 1


def extract_js_symbols(source: str) -> list[SymbolDef]:
    """Heuristic structural extraction of JS/TS functions, arrow-function constants, classes, and methods."""
    masked = mask_js_source(source)
    offsets = [0] + [m.end() for m in re.finditer(r"\n", masked)]
    raw: list[tuple[str, SymbolKind, int, int]] = []

    for m in _JS_CLASS_RE.finditer(masked):
        brace = masked.find("{", m.end())
        if brace == -1:
            continue
        raw.append((m[1], "class", m.start(), _match_brace(masked, brace)))
    for m in _JS_FUNC_RE.finditer(masked):
        raw.append((m[1], "function", m.start(), _body_end(masked, m.end() - 1, arrow=False)))
    for m in _JS_ARROW_RE.finditer(masked):
        is_arrow = "=>" in m[0]  # otherwise `const f = function (...) {...}`
        end = _body_end(masked, m.start() if is_arrow else m.end(), arrow=is_arrow)
        raw.append((m[1], "function", m.start(), end))

    classes = [(s, e) for _, k, s, e in raw if k == "class"]
    for m in _JS_METHOD_RE.finditer(masked):
        name = m[1]
        start = m.start(1)
        if name in _JS_NOT_METHODS or not any(s < start < e for s, e in classes):
            continue
        raw.append((name, "method", start, _match_brace(masked, m.end() - 1)))

    # Deduplicate (a method regex can re-match a nested function decl line) and build spans.
    spans: dict[tuple[int, int], tuple[str, SymbolKind, int, int]] = {}
    for name, kind, s, e in raw:
        key = (_line_of(offsets, s), _line_of(offsets, e))
        if key not in spans or kind == "class":
            spans[key] = (name, kind, *key)

    items = sorted(spans.values(), key=lambda t: (t[2], -t[3]))
    out: list[SymbolDef] = []
    for name, kind, start, end in items:
        parents = [p for p in out if p.start <= start and end <= p.end and (p.start, p.end) != (start, end)]
        parent = max(parents, key=lambda p: p.start, default=None)
        qualified = f"{parent.qualified_name}.{name}" if parent else name
        out.append(SymbolDef(name, qualified, kind, start, end))
    return out


def extract_symbols(source: str, language: Language) -> list[SymbolDef]:
    if language == "python":
        return extract_python_symbols(source)
    if language in ("javascript", "typescript"):
        return extract_js_symbols(source)
    return []


def resolve_modified_symbols(files: Iterable[ChangedFile]) -> list[ModifiedSymbol]:
    """Map each file's changed lines to the innermost enclosing symbol."""
    result: list[ModifiedSymbol] = []
    for f in files:
        if not f.full_content or not f.changed_lines or not _is_code(f.language):
            continue
        symbols = extract_symbols(f.full_content, f.language)
        hits: dict[SymbolDef, set[int]] = {}
        for line in _expand(f.changed_lines):
            containing = [s for s in symbols if s.start <= line <= s.end]
            if containing:
                innermost = min(containing, key=lambda s: s.end - s.start)
                hits.setdefault(innermost, set()).add(line)
        for sym, lines in sorted(hits.items(), key=lambda kv: kv[0].start):
            result.append(
                ModifiedSymbol(
                    file_path=f.path,
                    name=sym.name,
                    qualified_name=sym.qualified_name,
                    kind=sym.kind,
                    start_line=sym.start,
                    end_line=sym.end,
                    changed_lines=collapse_ranges(lines),
                )
            )
    return result


# ---------------------------------------------------------------------------
# 3. Related-file discovery
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RelatedCandidate:
    path: str
    reason: RelatedReason
    score: float
    needs_verification: bool  # callers are only kept if their content references the change


def _excluded(path: str) -> bool:
    return any(part in _EXCLUDED_DIRS for part in path.split("/")[:-1])


def _module_stem(path: str) -> str:
    base, _ = posixpath.splitext(posixpath.basename(path))
    if base in ("__init__", "index"):
        return posixpath.basename(posixpath.dirname(path)) or base
    return base


def _test_names(path: str, lang: Language) -> set[str]:
    stem = _module_stem(path)
    stems = {stem, stem.lstrip("_")} - {""}  # private modules: _compat.py is tested by test_compat.py
    if lang == "python":
        return {name for s in stems for name in (f"test_{s}.py", f"{s}_test.py")}
    return {f"{s}.{kind}{ext}" for s in stems for kind in ("test", "spec") for ext in _JS_EXTS}


def _python_imports(source: str, path: str) -> list[str]:
    """Candidate repo-relative paths for modules imported by a Python file."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError, MemoryError):  # pathological nesting must not crash a run
        return []
    pkg_dir = posixpath.dirname(path)
    out: list[str] = []
    for node in ast.walk(tree):
        modules: list[str] = []
        if isinstance(node, ast.Import):
            modules = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                parts = pkg_dir.split("/") if pkg_dir else []
                parts = parts[: max(len(parts) - (node.level - 1), 0)]
                prefix = "/".join(parts)
                base_path = "/".join(p for p in (prefix, base.replace(".", "/")) if p)
                # `from . import x` imports sibling submodule x, not the package __init__ itself.
                own = [base_path] if node.module else []
                for target in (*own, *(f"{base_path}/{a.name}" for a in node.names)):
                    if target:
                        out += [f"{target}.py", f"{target}/__init__.py"]
                continue
            modules = [base, *(f"{base}.{a.name}" for a in node.names)]
        for mod in modules:
            if mod:
                p = mod.replace(".", "/")
                out += [f"{p}.py", f"{p}/__init__.py"]
    return out


_JS_IMPORT_RE = re.compile(
    r"""(?:\bfrom\s*|\bimport\s*\(?\s*|\brequire\s*\(\s*)['"]((?:\.{1,2}/|@/)[^'"]+)['"]"""
)


def _js_imports(source: str, path: str) -> list[str]:
    out: list[str] = []
    here = posixpath.dirname(path)
    for spec in _JS_IMPORT_RE.findall(source):
        if spec.startswith("@/"):
            bases = [f"src/{spec[2:]}", spec[2:]]  # common tsconfig "@/*" -> "src/*" alias
        else:
            bases = [posixpath.normpath(posixpath.join(here, spec))]
        for b in bases:
            out.append(b)
            out += [f"{b}{ext}" for ext in _JS_EXTS]
            out += [f"{b}/index{ext}" for ext in _JS_EXTS]
    return out


def _resolve(candidates: Iterable[str], tree_paths: set[str]) -> list[str]:
    """Match candidate module paths against the tree, allowing a source-root prefix (e.g. src/)."""
    found: list[str] = []
    for c in candidates:
        if c in tree_paths:
            found.append(c)
            continue
        suffix = f"/{c}"
        matches = [p for p in tree_paths if p.endswith(suffix)]
        if len(matches) == 1:
            found.append(matches[0])
    return list(dict.fromkeys(found))


def find_related_candidates(
    files: list[ChangedFile], tree: RepoTree, max_file_bytes: int
) -> list[RelatedCandidate]:
    """Rank tests, imported modules, and potential callers of the changed code (pure, no I/O)."""
    changed_paths = {f.path for f in files}
    sizes = {e.path: e.size for e in tree.entries}
    eligible = {
        p for p, size in sizes.items()
        if p not in changed_paths and not _excluded(p) and size <= max_file_bytes and _is_code(detect_language(p))
    }
    by_base: dict[str, list[str]] = {}
    for p in eligible:
        by_base.setdefault(posixpath.basename(p), []).append(p)

    best: dict[str, RelatedCandidate] = {}

    def add(path: str, reason: RelatedReason, score: float, verify: bool) -> None:
        if path not in best or best[path].score < score:
            best[path] = RelatedCandidate(path, reason, score, verify)

    code_files = [f for f in files if _is_code(f.language) and f.status != "removed"]
    for f in code_files:
        src_dir = posixpath.dirname(f.path)
        if not is_test_path(f.path):
            for name in _test_names(f.path, f.language):
                for p in by_base.get(name, []):
                    near = posixpath.dirname(p) == src_dir or p.startswith(f"{src_dir.split('/')[0]}/")
                    add(p, "test", 3.5 if near else 3.0, False)
        if f.full_content:
            imports = (
                _python_imports(f.full_content, f.path)
                if f.language == "python"
                else _js_imports(f.full_content, f.path)
            )
            for p in _resolve(imports, eligible):
                add(p, "imported_module", 2.0, False)
        for p in eligible:
            if not _same_family(detect_language(p), f.language) or is_test_path(p):
                continue
            pdir = posixpath.dirname(p)
            if pdir == src_dir:
                add(p, "caller", 1.0, True)
            elif src_dir and pdir == posixpath.dirname(src_dir):
                add(p, "caller", 0.5, True)

    return sorted(best.values(), key=lambda c: (-c.score, c.path))


def _references(content: str, symbol_names: set[str], module_stems: set[str]) -> list[str]:
    hits = sorted(n for n in symbol_names if len(n) >= 3 and re.search(rf"\b{re.escape(n)}\b", content))
    if not hits:
        for stem in module_stems:
            if re.search(rf"^\s*(?:from|import)\b.*\b{re.escape(stem)}\b|require\(.*\b{re.escape(stem)}\b",
                         content, re.MULTILINE):
                hits.append(stem)
    return hits


async def discover_related_files(
    gh: GitHubMCPClient,
    owner: str,
    repo: str,
    head_sha: str,
    files: list[ChangedFile],
    symbols: list[ModifiedSymbol],
    settings: Settings | None = None,
) -> tuple[list[RelatedFile], bool]:
    """Fetch up to N related files for impact context. Returns ``(related, tree_truncated)``."""
    s = settings or get_settings()
    limit = s.context_max_related_files
    if limit == 0 or not any(_is_code(f.language) for f in files):
        return [], False

    tree = await gh.get_repository_tree(owner, repo, head_sha)
    candidates = find_related_candidates(files, tree, s.github_max_file_bytes)
    symbol_names = {sym.name for sym in symbols}
    stems = {_module_stem(f.path) for f in files if _is_code(f.language)}

    confirmed = [c for c in candidates if not c.needs_verification][:limit]
    callers = [c for c in candidates if c.needs_verification][: max(limit - len(confirmed), 0) * 2]

    async def fetch(c: RelatedCandidate) -> tuple[RelatedCandidate, str | None]:
        fc = await gh.get_file_contents(owner, repo, c.path, head_sha)
        return c, fc.content

    fetched = await asyncio.gather(*(fetch(c) for c in [*confirmed, *callers]))

    chosen: list[tuple[RelatedCandidate, str, list[str]]] = []
    for c, content in fetched:
        if content is None:
            continue
        refs = _references(content, symbol_names, stems)
        if c.needs_verification and not refs:
            continue  # a neighbor that never mentions the change is noise, not a caller
        chosen.append((c, content, refs))
    chosen = sorted(chosen, key=lambda t: (-t[0].score, t[0].path))[:limit]

    related: list[RelatedFile] = []
    budget = s.context_related_char_budget
    for c, content, refs in chosen:
        if budget <= 0:
            break
        text = content[:budget]
        budget -= len(text)
        related.append(
            RelatedFile(
                path=c.path,
                reason=c.reason,
                language=detect_language(c.path),
                referenced_symbols=refs,
                content=text,
                truncated=len(text) < len(content),
            )
        )
    return related, tree.truncated
