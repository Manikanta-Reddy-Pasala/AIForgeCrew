"""Shell lines that only read, pipes and ``cd`` included.

``_native._readonly_command`` accepts one program with no pipe, so a batch
never runs ``cd D && grep -n x f | head``. This check is wider: every stage of
the line must be a program that only reads in the form used, with no redirect
to a file and no writing flag. A script's ``t.sh`` (``_tools/_script``) runs
only lines this accepts, and ``scripts/tool_chain_stats.py`` counts them.
"""
from __future__ import annotations

import re
import shlex

#: Programs that only read in every form a pipeline stage uses them in
#: (``sed -i``, ``sort -o``, ``find -delete`` and the like are refused by flag).
PIPE_READERS = frozenset({
    "cat", "head", "tail", "grep", "egrep", "fgrep", "rg", "wc", "sort", "uniq",
    "cut", "tr", "nl", "ls", "find", "awk", "sed", "javap", "jar", "unzip",
    "file", "stat", "du", "diff", "cmp", "echo", "pwd", "which", "tree", "xargs",
    "basename", "dirname", "readlink", "realpath", "column", "jq", "git",
    "true", "test", "printf", "strings", "od", "hexdump", "md5sum", "sha256sum",
})
_STAGE_SPLIT = re.compile(r"\s*(?:\|\||&&|\||;)\s*")
_HARMLESS_REDIRECT = re.compile(r"\s*\d?>&\d|\s*\d?>\s*/dev/null")
#: Flags that make a reading program write (or never end), per program.
_WRITE_FLAGS = {
    "tail": re.compile(r"^(-[a-zA-Z0-9]*[fF]|--follow|--retry)"),
    "sed": re.compile(r"^(-i|--in-place|-[a-zA-Z]*i)"),
    "sort": re.compile(r"^(-o|--output)"),
    "tree": re.compile(r"^-o$"),
    "find": re.compile(r"^-(exec|execdir|delete|ok|okdir|fprint|fprint0|fprintf|fls)$"),
}
_AWK_WRITES = re.compile(r"\bprintf?\b[^;}]*>|\bsystem\s*\(|\|\s*getline|\bclose\s*\(")
#: sed commands that write a file (w, W) or run one (e).
_SED_WRITES = re.compile(r"(?:^|[;{}/$\d])\s*[wWe](?:\s|$)")
_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_TIMEOUT_ARG = re.compile(r"^-|^\d+(\.\d+)?[smhd]?$")


def _git_reads(argv: list[str]) -> bool:
    from ._native import _readonly_command
    return _readonly_command(shlex.join(argv))


def readonly_pipeline(cmd) -> bool:
    """True for a shell line whose every stage only reads: ``cd DIR && grep
    -n x f | head``, ``git diff --stat 2>&1``, ``jar tf a.jar | grep Foo``."""
    if not isinstance(cmd, str) or not cmd.strip():
        return False
    text = _HARMLESS_REDIRECT.sub(" ", cmd)
    if any(ch in text for ch in "<>`") or "$(" in text or "\n" in text:
        return False
    for stage in _STAGE_SPLIT.split(text.strip()):
        if not stage:
            continue
        try:
            argv = shlex.split(stage)
        except ValueError:
            return False
        while argv and _ASSIGN.match(argv[0]):
            argv = argv[1:]                       # VAR=value prefix
        if argv and argv[0] == "timeout":
            argv = argv[1:]
            while argv and _TIMEOUT_ARG.match(argv[0]):
                argv = argv[1:]
        if not argv:
            continue
        prog = argv[0].rsplit("/", 1)[-1]
        if prog == "cd":
            continue
        if prog not in PIPE_READERS:
            return False
        flags = _WRITE_FLAGS.get(prog)
        if flags and any(flags.match(a) for a in argv[1:]):
            return False
        if prog == "git" and not _git_reads(argv):
            return False
        if prog == "sed" and any(_SED_WRITES.search(a) for a in argv[1:]
                                 if not a.startswith("-")):
            return False
        if prog == "awk" and _AWK_WRITES.search(stage):
            return False
        if prog == "jar" and not (len(argv) > 1 and argv[1].startswith("t")):
            return False
        if prog == "unzip" and "-l" not in argv and "-p" not in argv:
            return False
        if prog == "xargs":
            rest = [a for a in argv[1:] if not a.startswith("-")]
            if not rest or rest[0] not in PIPE_READERS or rest[0] in ("xargs", "find"):
                return False
            flags = _WRITE_FLAGS.get(rest[0])
            if flags and any(flags.match(a) for a in rest[1:]):
                return False
    return True
