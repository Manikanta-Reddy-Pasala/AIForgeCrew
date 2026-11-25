"""Helpers every run_script gets as ``lib``: code lookups in a few lines.

Scripts written from scratch failed on the same chores again and again:
grepping for a definition, cutting a method body out of a file, finding a
file's tests. These helpers do them once, per language, and are tested.

This file is NOT imported by AIForge: its source is sent to the script's
sandboxed child and run there with the script's own names (``t``, ``text``,
``re``, ``posixpath``, ``Result``), so every read still goes through the
read tools and their path rules. Keep it to plain Python on those names.
Public names (no leading ``_``) become ``lib.<name>``.
"""
# ruff: noqa: F821, E501  (t, text, re, os, posixpath, open: the script's names;
# the regex table reads better unwrapped)

LANGS = {
    ".java": "java", ".kt": "kotlin", ".kts": "kotlin", ".scala": "scala",
    ".py": "python", ".rs": "rust", ".go": "go", ".cs": "csharp",
    ".ts": "ts", ".tsx": "ts", ".js": "js", ".jsx": "js", ".mjs": "js",
    ".c": "c", ".h": "c", ".cc": "cpp", ".cpp": "cpp", ".hpp": "cpp", ".hh": "cpp",
    ".swift": "swift", ".php": "php", ".rb": "ruby",
}

#: How a definition of NAME starts, per language (Python re syntax; the
#: same text is sent to ripgrep, whose syntax agrees for these).
_DEF = {
    "java": r"\b(class|interface|enum|record)\s+{n}\b|\b{n}\s*\([^;=]*$|\b{n}\s*\([^;=]*\)\s*(throws\s+[\w.,\s]+)?\{{|[\w>\]?]\s+{n}\s*\([^=]*\)\s*(throws\s+[\w.,\s]+)?;",
    "kotlin": r"\b(class|interface|object|enum class|data class)\s+{n}\b|\bfun\s+(<[^>]*>\s*)?([\w.]+\.)?{n}\s*\(|\b(val|var)\s+{n}\b",
    "scala": r"\b(class|trait|object)\s+{n}\b|\bdef\s+{n}\b",
    "python": r"^\s*(async\s+)?def\s+{n}\s*\(|^\s*class\s+{n}\b",
    "rust": r"\bfn\s+{n}\b|\b(struct|enum|trait|type|mod)\s+{n}\b|\bimpl(<[^>]*>)?\s+([\w:]+\s+for\s+)?{n}\b",
    "go": r"\bfunc\s+(\([^)]*\)\s*)?{n}\s*\(|\btype\s+{n}\b",
    "csharp": r"\b(class|interface|struct|enum|record)\s+{n}\b|\b{n}\s*\([^;=]*\)\s*\{{|\b{n}\s*\([^;=]*$|[\w>\]?]\s+{n}\s*\([^=]*\)\s*;",
    "ts": r"\b(class|interface|enum|type)\s+{n}\b|\bfunction\s*\*?\s*{n}\s*[(<]|\b(const|let|var)\s+{n}\s*=|^\s*(public|private|protected|static|async|\s)*{n}\s*\([^;]*\)\s*[:{{]",
    "js": r"\bclass\s+{n}\b|\bfunction\s*\*?\s*{n}\s*\(|\b(const|let|var)\s+{n}\s*=|^\s*(static\s+|async\s+)*{n}\s*\([^;]*\)\s*\{{",
    "c": r"^[\w\s\*]+\b{n}\s*\([^;]*$|^[\w\s\*]+\b{n}\s*\([^;]*\)\s*\{{|\b(struct|enum|union)\s+{n}\b|#define\s+{n}\b",
    "cpp": r"^[\w\s\*&:<>,]+\b{n}\s*\([^;]*$|^[\w\s\*&:<>,]+\b{n}\s*\([^;]*\)\s*(const)?\s*\{{|\b(class|struct|enum|union|namespace)\s+{n}\b",
    "swift": r"\b(class|struct|enum|protocol|extension)\s+{n}\b|\bfunc\s+{n}\b",
    "php": r"\b(class|interface|trait)\s+{n}\b|\bfunction\s+{n}\s*\(",
    "ruby": r"^\s*def\s+(self\.)?{n}\b|^\s*(class|module)\s+{n}\b",
}
_ANY_DEF = r"\b(class|interface|enum|record|struct|trait|object|fun|fn|def|func|function)\s+{n}\b"
_KEYWORDS = {"if", "for", "while", "switch", "catch", "return", "new", "else", "do",
             "try", "synchronized", "when", "match", "throw", "sizeof", "foreach"}


def lang_of(path):
    """The language of a file, from its extension ("java", "python", ...), or ""."""
    return LANGS.get(posixpath.splitext(str(path))[1].lower(), "")


def _def_rx(name, lang):
    return (_DEF.get(lang) or _ANY_DEF).replace("{n}", re.escape(name))


def _rel(path):
    """A path from grep, relative to the working folder when it is inside."""
    p = posixpath.normpath(str(path))
    here = os.getcwd()
    if posixpath.isabs(p) and (p == here or p.startswith(here.rstrip("/") + "/")):
        return posixpath.relpath(p, here)
    return p


def _hits(pattern, path="."):
    """``[(file, line_no, text), ...]`` from the grep tool (case-insensitive)."""
    out = []
    for row in text(t.grep(pattern, path, limit=500)).splitlines():
        parts = row.split(":", 2)
        if len(parts) == 3 and parts[1].isdigit():
            out.append((_rel(parts[0]), int(parts[1]), parts[2]))
    return out


def _source(path):
    return open(path).read()


def show(path, start=1, end=None):
    """Lines ``start``..``end`` of a file, numbered."""
    lines = _source(path).splitlines()
    end = len(lines) if end is None else min(end, len(lines))
    start = max(1, start)
    return "\n".join(f"{i:5d}  {lines[i - 1]}" for i in range(start, end + 1))


def symbol(name, path="."):
    """Where ``name`` is defined (class, function, method, type) under
    ``path``: a list of ``(file, line, text)``, exact-case matches only."""
    found = []
    for f, n, line in _hits(_ANY_DEF.replace("{n}", re.escape(name)) + "|" + re.escape(name) + r"\s*\(", path):
        lang = lang_of(f)
        if re.search(_def_rx(name, lang), line) and not _is_call_only(line, name, lang):
            found.append((f, n, line.strip()))
    return found


_BRACES = {"java", "kotlin", "scala", "rust", "go", "csharp", "ts", "js", "c", "cpp",
           "swift", "php"}


def _is_call_only(line, name, lang=""):
    """A line that only calls ``name`` (``x = name(...);``, ``return name(``,
    or a bare ``name(a,`` statement split over lines in a brace language)."""
    before = line.split(name, 1)[0]
    if lang in _BRACES and not before.strip() and "{" not in line.split(name, 1)[1]:
        return True
    return bool(re.search(r"(=|\breturn\b|\(|,|\.|!|&&|\|\|)\s*$", before.rstrip())) or \
        before.strip().split()[-1:] in (["new"], ["return"], ["await"])


def callers(name, path="."):
    """Lines under ``path`` that use ``name`` (calls and references), with
    its definitions left out: ``(file, line, text)``."""
    defs = {(f, n) for f, n, _ in symbol(name, path)}
    out = []
    for f, n, line in _hits(r"\b" + re.escape(name) + r"\b", path):
        if (f, n) in defs or not re.search(r"\b" + re.escape(name) + r"\b", line):
            continue
        out.append((f, n, line.strip()))
    return out


def _block_end_braces(lines, start):
    """Index of the line closing the ``{`` block that opens at or after
    ``start`` (strings, chars and comments skipped)."""
    depth, opened, in_block = 0, False, False
    for i in range(start, len(lines)):
        line, j, quote = lines[i], 0, ""
        while j < len(line):
            ch = line[j]
            two = line[j:j + 2]
            if in_block:
                if two == "*/":
                    in_block = False
                    j += 1
            elif quote:
                if ch == "\\":
                    j += 1
                elif ch == quote:
                    quote = ""
            elif two == "//":
                break
            elif two == "/*":
                in_block = True
                j += 1
            elif ch in "\"'`":
                quote = ch
            elif ch == "{":
                depth += 1
                opened = True
            elif ch == "}":
                depth -= 1
                if opened and depth == 0:
                    return i
            elif ch == ";" and not opened and depth == 0:
                return i          # a declaration with no body (abstract, interface)
            j += 1
    return len(lines) - 1


def _block_end_indent(lines, start):
    """Index of the last line of the indented block that starts at ``start``
    (a Python def/class, its decorators already above it)."""
    head = lines[start]
    indent = len(head) - len(head.lstrip())
    i = start
    while i + 1 < len(lines) and not lines[i].rstrip().endswith(":"):
        i += 1                     # a signature over several lines
    last = i
    for k in range(i + 1, len(lines)):
        line = lines[k]
        if not line.strip():
            continue
        if len(line) - len(line.lstrip()) <= indent:
            break
        last = k
    return last


def _block_end_ruby(lines, start):
    indent = len(lines[start]) - len(lines[start].lstrip())
    for k in range(start + 1, len(lines)):
        line = lines[k]
        if line.strip() == "end" and len(line) - len(line.lstrip()) == indent:
            return k
    return len(lines) - 1


def _definition_lines(lines, name, lang):
    rx = re.compile(_def_rx(name, lang))
    out = []
    for i, line in enumerate(lines):
        if rx.search(line) and not _is_call_only(line, name, lang):
            word = line.split(name, 1)[0].strip().split()
            if word and word[-1] in _KEYWORDS:
                continue
            out.append(i)
    return out


def method(path, name, nth=1):
    """The whole definition of ``name`` in one file (method, function, class),
    with its annotations or decorators, numbered. ``nth`` picks an overload.
    "" when it is not defined there."""
    lines = _source(path).splitlines()
    lang = lang_of(path)
    starts = _definition_lines(lines, name, lang)
    if len(starts) < nth:
        return ""
    start = starts[nth - 1]
    top = start
    while top > 0 and re.match(r"\s*(@|#\[|\[[A-Z])", lines[top - 1]):
        top -= 1                  # annotations, decorators, attributes
    if lang == "python":
        end = _block_end_indent(lines, start)
    elif lang == "ruby":
        end = _block_end_ruby(lines, start)
    else:
        end = _block_end_braces(lines, start)
    return "\n".join(f"{i + 1:5d}  {lines[i]}" for i in range(top, end + 1))


_OUTLINE = {
    "python": r"^\s*(async\s+)?(def|class)\s+(\w+)",
    "java": r"^\s*(public|private|protected|static|final|abstract|synchronized|default|\s)*"
            r"(class|interface|enum|record)\s+(\w+)|^\s*(public|private|protected|static|final|"
            r"abstract|synchronized|default|\s)*[\w<>\[\],.?\s]+\s+(\w+)\s*\([^;]*$",
    "kotlin": r"^\s*[\w\s]*\b(class|interface|object|fun)\s+(<[^>]*>\s*)?([\w.]+)",
    "rust": r"^\s*(pub(\([^)]*\))?\s+)?(fn|struct|enum|trait|impl|mod)\b\s*(<[^>]*>)?\s*([\w:]+)",
    "go": r"^func\s+(\([^)]*\)\s*)?(\w+)|^type\s+(\w+)",
}


def outline(path):
    """Classes, functions and methods of a file with their line numbers:
    ``[(line, text), ...]``."""
    lines = _source(path).splitlines()
    lang = lang_of(path)
    rx = re.compile(_OUTLINE.get(lang) or r"^\s*[\w\s]*\b(class|interface|struct|enum|trait|def|"
                                           r"fun|fn|func|function)\s+\w+")
    out = []
    for i, line in enumerate(lines):
        if rx.search(line) and not line.strip().startswith(("return", "//", "#", "*", "if ", "else")):
            out.append((i + 1, line.strip()[:160]))
    return out


def tests_for(path, root="."):
    """Test files for a source file, by the usual naming conventions of its
    language (FooTest.java, test_foo.py, foo.test.ts, foo_test.go, ...)."""
    base = posixpath.splitext(posixpath.basename(str(path)))[0]
    lang = lang_of(path)
    names = {
        "java": [base + "Test", base + "Tests", base + "IT"],
        "kotlin": [base + "Test", base + "Tests"],
        "scala": [base + "Test", base + "Spec"],
        "python": ["test_" + base, base + "_test"],
        "go": [base + "_test"],
        "ts": [base + ".test", base + ".spec"],
        "js": [base + ".test", base + ".spec"],
        "rust": [base + "_test", base],
        "csharp": [base + "Tests", base + "Test"],
        "ruby": [base + "_spec", base + "_test"],
    }.get(lang, [base + "Test", "test_" + base, base + "_test"])
    found = []
    for want in names:
        for row in text(t.find(want)).splitlines():
            row = row.strip()
            stem = posixpath.splitext(posixpath.basename(row))[0]
            if stem == want and row not in found and row != str(path):
                if lang == "rust" and "test" not in row.lower():
                    continue
                found.append(row)
    if lang == "rust":
        src = _source(path)
        if "#[cfg(test)]" in src:
            found.append(str(path) + " (has #[cfg(test)] tests inside)")
    return found


def dep_find(name, path="."):
    """Java: classes named ``name`` in the project's jars and the local Maven
    repository: ``[(class, artifact, version, project_uses), ...]``."""
    got = t.dep_find(name, path)
    return [(m["class"], m["artifact"], m["version"], m["project_uses"])
            for m in got.get("matches") or []]


def dep_class(name, path="."):
    """Java: a dependency class as the project uses it (fields, methods,
    signatures), read from its jar: javap without a shell."""
    got = t.dep_class(name, path)
    if not got.get("ok"):
        return "not found: " + str(got.get("error"))
    head = f"// {got['class']} from {got['artifact']}:{got['version']}"
    if got.get("other_versions"):
        head += f" (also in the repository: {', '.join(got['other_versions'])})"
    return head + "\n" + got["content"]
