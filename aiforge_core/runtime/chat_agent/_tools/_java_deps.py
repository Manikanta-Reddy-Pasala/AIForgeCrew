"""Java dependency classes for scripts: what is in a jar, without a shell.

Across the benchmark runs the model ran ``unzip -l`` 61 times, ``javap`` 26
times and ``jar tf`` 8 times to learn what a class from a dependency looks
like (a model class of a shared library, say). These two functions answer
that in one call each, by reading the jars directly (no program is run):

* :func:`dep_find` — classes whose name matches, across the project's own
  jars and the local Maven repository, with group:artifact:version, and
  which version the project's pom.xml asks for;
* :func:`dep_class` — one class in the version the project uses (else the
  newest): package, superclass, interfaces, fields and method signatures,
  with generic types when the class file records them.

The jar index is built once per process and kept per jar by mtime.
"""
from __future__ import annotations

import contextlib
import os
import re
import struct
import threading
import zipfile

_INDEX: dict[str, tuple[float, list[str]]] = {}
_LOCK = threading.Lock()
#: Most matches one dep_find returns.
_MAX_HITS = 40


def _m2() -> str:
    return os.path.join(os.path.expanduser("~"), ".m2", "repository")


def _project_root(cwd: str, path: str) -> str:
    from .._shell import _resolve
    try:
        return str(_resolve(cwd, path or "."))
    except PermissionError:
        return cwd or "."


def _jars(root: str) -> list[str]:
    """The project's own jars first (target/dependency, lib, libs), then the
    local Maven repository."""
    out = []
    for sub in ("target/dependency", "lib", "libs", "target/lib"):
        d = os.path.join(root, sub)
        if os.path.isdir(d):
            out += [os.path.join(d, f) for f in sorted(os.listdir(d)) if f.endswith(".jar")]
    m2 = _m2()
    if os.path.isdir(m2):
        for dirpath, dirs, files in os.walk(m2):
            dirs.sort()
            out += [os.path.join(dirpath, f) for f in files
                    if f.endswith(".jar") and not f.endswith(("-sources.jar", "-javadoc.jar"))]
    return out


def _classes(jar: str) -> list[str]:
    try:
        mtime = os.path.getmtime(jar)
    except OSError:
        return []
    with _LOCK:
        hit = _INDEX.get(jar)
        if hit and hit[0] == mtime:
            return hit[1]
    try:
        with zipfile.ZipFile(jar) as z:
            names = [n[:-6].replace("/", ".") for n in z.namelist()
                     if n.endswith(".class") and not n.endswith(("module-info.class",
                                                                  "package-info.class"))]
    except (OSError, zipfile.BadZipFile):
        names = []
    with _LOCK:
        _INDEX[jar] = (mtime, names)
    return names


def _coords(jar: str) -> tuple[str, str, str]:
    """group, artifact, version from a Maven repository path ("" outside it)."""
    m2 = _m2().rstrip("/") + "/"
    if not jar.startswith(m2):
        return "", os.path.basename(jar)[:-4], ""
    parts = jar[len(m2):].split("/")
    if len(parts) < 4:
        return "", parts[-1][:-4], ""
    return ".".join(parts[:-3]), parts[-3], parts[-2]


def _pom_versions(root: str) -> dict[str, str]:
    """artifactId -> version the project's pom.xml asks for (properties resolved)."""
    pom = os.path.join(root, "pom.xml")
    try:
        with open(pom, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError:
        return {}
    block = re.search(r"<properties>(.*?)</properties>", text, re.S)
    props = dict(re.findall(r"<([\w.\-]+)>([^<${}]+)</\1>", block.group(1))) if block else {}
    out = {}
    for dep in re.findall(r"<dependency>(.*?)</dependency>", text, re.S):
        a = re.search(r"<artifactId>([^<]+)</artifactId>", dep)
        v = re.search(r"<version>([^<]+)</version>", dep)
        if a and v:
            ver = v.group(1).strip()
            m = re.fullmatch(r"\$\{([^}]+)\}", ver)
            out[a.group(1).strip()] = props.get(m.group(1), ver) if m else ver
    return out


def _version_key(v: str):
    return [int(x) if x.isdigit() else x for x in re.split(r"[.\-]", v)]


def dep_find(args: dict, cwd: str) -> dict:
    name = str(args.get("name") or "").strip()
    if len(name) < 2:
        return {"ok": False,
                "error": "dep_find needs a class name (Foo, com.x.Foo, or part of one)"}
    root = _project_root(cwd, str(args.get("path") or "."))
    wanted = _pom_versions(root)
    simple = "." not in name
    hits = []
    for jar in _jars(root):
        for cls in _classes(jar):
            short = cls.rsplit(".", 1)[-1]
            if (simple and (short == name or short.split("$")[0] == name)) or \
                    (not simple and (cls == name or cls.endswith("." + name))):
                g, a, v = _coords(jar)
                hits.append({"class": cls, "jar": jar, "artifact": f"{g}:{a}" if g else a,
                             "version": v, "project_uses": wanted.get(a) == v if v else True})
    if not hits and simple:     # nothing exact: a substring, capped
        low = name.lower()
        for jar in _jars(root):
            for cls in _classes(jar):
                if low in cls.rsplit(".", 1)[-1].lower():
                    g, a, v = _coords(jar)
                    hits.append({"class": cls, "jar": jar, "artifact": f"{g}:{a}" if g else a,
                                 "version": v, "project_uses": wanted.get(a) == v if v else True})
                    if len(hits) >= _MAX_HITS:
                        break
            if len(hits) >= _MAX_HITS:
                break
    hits.sort(key=lambda h: (not h["project_uses"], h["artifact"],
                             _version_key(h["version"] or "0")))
    return {"ok": True, "matches": hits[:_MAX_HITS], "truncated": len(hits) > _MAX_HITS}


# ── class files ─────────────────────────────────────────────────────────────

_ACC = [(0x0001, "public"), (0x0002, "private"), (0x0004, "protected"), (0x0008, "static"),
        (0x0010, "final"), (0x0400, "abstract")]
_BASE = {"B": "byte", "C": "char", "D": "double", "F": "float", "I": "int", "J": "long",
         "S": "short", "Z": "boolean", "V": "void"}


def _type(desc: str, i: int = 0) -> tuple[str, int]:
    """One Java type from a descriptor or signature, from position ``i``."""
    dims = 0
    while desc[i] == "[":
        dims += 1
        i += 1
    ch = desc[i]
    if ch in _BASE:
        t, i = _BASE[ch], i + 1
    elif ch == "T":                         # a type variable: TT;
        end = desc.index(";", i)
        t, i = desc[i + 1:end], end + 1
    elif ch == "L":
        i += 1
        name, args = "", []
        while desc[i] not in ";<":
            name += desc[i]
            i += 1
        if desc[i] == "<":
            i += 1
            while desc[i] != ">":
                if desc[i] == "*":
                    args.append("?")
                    i += 1
                    continue
                prefix = ""
                if desc[i] in "+-":
                    prefix = "? extends " if desc[i] == "+" else "? super "
                    i += 1
                a, i = _type(desc, i)
                args.append(prefix + a)
            i += 1
            while desc[i] == ".":            # inner class of a generic outer
                i += 1
                inner = ""
                while desc[i] not in ";<":
                    inner += desc[i]
                    i += 1
                name += "$" + inner
                if desc[i] == "<":
                    depth = 0
                    while True:
                        depth += desc[i] == "<"
                        depth -= desc[i] == ">"
                        i += 1
                        if depth == 0:
                            break
        i += 1                              # the ';'
        t = name.replace("/", ".").replace("$", ".")
        if t.startswith("java.lang.") and t.count(".") == 2:
            t = t[len("java.lang."):]
        if args:
            t += "<" + ", ".join(args) + ">"
    else:
        raise ValueError(f"bad descriptor {desc!r} at {i}")
    return t + "[]" * dims, i


def _method_sig(desc: str) -> tuple[list[str], str]:
    i = desc.index("(")
    if desc.startswith("<"):                 # generic method: <T:...>(...)
        depth = 0
        for j, ch in enumerate(desc):
            depth += ch == "<"
            depth -= ch == ">"
            if depth == 0:
                i = desc.index("(", j)
                break
    i += 1
    params = []
    while desc[i] != ")":
        t, i = _type(desc, i)
        params.append(t)
    ret, i = _type(desc, i + 1)
    return params, ret


def parse_class(data: bytes) -> dict:
    """Fields and methods of a class file: names, access, types."""
    if data[:4] != b"\xca\xfe\xba\xbe":
        raise ValueError("not a class file")
    pos = 8
    count = struct.unpack(">H", data[pos:pos + 2])[0]
    pos += 2
    pool: list = [None] * count
    i = 1
    while i < count:
        tag = data[pos]
        pos += 1
        if tag == 1:
            n = struct.unpack(">H", data[pos:pos + 2])[0]
            pool[i] = data[pos + 2:pos + 2 + n].decode("utf-8", "replace")
            pos += 2 + n
        elif tag in (3, 4):
            pos += 4
        elif tag in (5, 6):
            pos += 8
            i += 1
        elif tag in (7, 8, 16, 19, 20):
            pool[i] = ("ref", struct.unpack(">H", data[pos:pos + 2])[0])
            pos += 2
        elif tag in (9, 10, 11, 12, 17, 18):
            pos += 4
        elif tag == 15:
            pos += 3
        else:
            raise ValueError(f"unknown constant tag {tag}")
        i += 1

    def utf(idx):
        return pool[idx] if isinstance(pool[idx], str) else ""

    def cls_name(idx):
        ref = pool[idx]
        return utf(ref[1]).replace("/", ".") if isinstance(ref, tuple) else ""

    access, this, sup = struct.unpack(">HHH", data[pos:pos + 6])
    pos += 6
    n_if = struct.unpack(">H", data[pos:pos + 2])[0]
    pos += 2
    interfaces = [cls_name(struct.unpack(">H", data[pos + 2 * k:pos + 2 * k + 2])[0])
                  for k in range(n_if)]
    pos += 2 * n_if

    def members():
        nonlocal pos
        n = struct.unpack(">H", data[pos:pos + 2])[0]
        pos += 2
        out = []
        for _ in range(n):
            acc, name_i, desc_i, n_attr = struct.unpack(">HHHH", data[pos:pos + 8])
            pos += 8
            sig = None
            for _ in range(n_attr):
                a_name, a_len = struct.unpack(">HI", data[pos:pos + 6])
                if utf(a_name) == "Signature":
                    sig = utf(struct.unpack(">H", data[pos + 6:pos + 8])[0])
                pos += 6 + a_len
            out.append((acc, utf(name_i), utf(desc_i), sig))
        return out

    fields = members()
    methods = members()
    signature = None
    n_attr = struct.unpack(">H", data[pos:pos + 2])[0] if pos + 2 <= len(data) else 0
    pos += 2
    for _ in range(n_attr):
        a_name, a_len = struct.unpack(">HI", data[pos:pos + 6])
        if utf(a_name) == "Signature":
            signature = utf(struct.unpack(">H", data[pos + 6:pos + 8])[0])
        pos += 6 + a_len
    out = {"access": access, "name": cls_name(this), "super": cls_name(sup) if sup else "",
           "interfaces": interfaces, "fields": fields, "methods": methods}
    if signature:
        with contextlib.suppress(ValueError, IndexError):   # keep the raw names
            out["super"], out["interfaces"] = _class_sig(signature)
    return out


def _class_sig(sig: str) -> tuple[str, list[str]]:
    """Superclass and interfaces, generics kept, from a class Signature."""
    i = 0
    if sig.startswith("<"):                  # the class's own type parameters
        depth = 0
        for j, ch in enumerate(sig):
            depth += ch == "<"
            depth -= ch == ">"
            if depth == 0:
                i = j + 1
                break
    sup, i = _type(sig, i)
    ifaces = []
    while i < len(sig):
        t, i = _type(sig, i)
        ifaces.append(t)
    return sup, ifaces


def _short(name: str) -> str:
    return name[len("java.lang."):] if name.startswith("java.lang.") and \
        name.count(".", 0, name.find("<") if "<" in name else len(name)) == 2 else name


def _mods(acc: int) -> str:
    return " ".join(w for bit, w in _ACC if acc & bit)


def _line(*words: str) -> str:
    return "  " + " ".join(w for w in words if w)


def render_class(info: dict) -> str:
    name = info["name"]
    kind = "interface" if info["access"] & 0x0200 else (
        "enum" if info["access"] & 0x4000 else "class")
    head = f"{_mods(info['access'])} {kind} {name}".strip()
    sup = _short(info["super"] or "")
    if sup and sup.split("<")[0] not in ("Object", "Enum", "Record"):
        head += f" extends {sup}"
    if info["interfaces"]:
        head += " implements " + ", ".join(_short(i) for i in info["interfaces"])
    lines = [head + " {"]
    for acc, fname, desc, sig in info["fields"]:
        if acc & 0x1000:                     # synthetic
            continue
        try:
            t = _type(sig or desc)[0]
        except (ValueError, IndexError):
            t = desc
        lines.append(_line(_mods(acc), t, fname + ";"))
    simple = name.rsplit(".", 1)[-1].split("$")[-1]
    for acc, mname, desc, sig in info["methods"]:
        if acc & 0x1000 or acc & 0x0040 or mname == "<clinit>":   # synthetic, bridge
            continue
        try:
            params, ret = _method_sig(sig or desc)
        except (ValueError, IndexError):
            params, ret = [desc], ""
        call = f"({', '.join(params)});"
        if mname == "<init>":
            lines.append(_line(_mods(acc), simple + call))
        else:
            lines.append(_line(_mods(acc), ret, mname + call))
    lines.append("}")
    return "\n".join(lines)


def dep_class(args: dict, cwd: str) -> dict:
    found = dep_find(args, cwd)
    if not found.get("ok"):
        return found
    matches = [m for m in found["matches"] if "$" not in m["class"]] or found["matches"]
    if not matches:
        return {"ok": False, "error": f"no class {args.get('name')!r} in the project's jars "
                                      "or the local Maven repository"}
    used = [m for m in matches if m["project_uses"]]
    pick = used[0] if used else max(matches, key=lambda m: _version_key(m["version"] or "0"))
    entry = pick["class"].replace(".", "/") + ".class"
    try:
        with zipfile.ZipFile(pick["jar"]) as z:
            info = parse_class(z.read(entry))
    except (OSError, KeyError, ValueError, zipfile.BadZipFile, struct.error, IndexError) as exc:
        return {"ok": False, "error": f"could not read {pick['class']}: {exc}"}
    others = sorted({m["version"] for m in matches
                     if m["class"] == pick["class"]} - {pick["version"]})
    return {"ok": True, "class": pick["class"], "artifact": pick["artifact"],
            "version": pick["version"], "project_uses": pick["project_uses"],
            "other_versions": others[:10], "content": render_class(info)}
