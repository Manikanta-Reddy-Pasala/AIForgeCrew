"""lib.dep_find / lib.dep_class: Java dependency classes read from jars."""
from __future__ import annotations

import glob
import os
import shutil
import subprocess
import zipfile

import pytest

from aiforge_core.runtime.chat_agent._tools import _java_deps as jd


@pytest.mark.parametrize("desc,want", [
    ("I", "int"), ("[J", "long[]"), ("Ljava/lang/String;", "String"),
    ("Ljava/util/List<Lcom/x/Row;>;", "java.util.List<com.x.Row>"),
    ("Ljava/util/Map<Ljava/lang/String;+Lcom/x/A;>;",
     "java.util.Map<String, ? extends com.x.A>"),
    ("Lcom/x/Outer$Inner;", "com.x.Outer.Inner"),
    ("[[Ljava/lang/Object;", "Object[][]"),
    ("TT;", "T"),
])
def test_type_descriptors(desc, want):
    assert jd._type(desc)[0] == want


def test_method_descriptors_with_and_without_generics():
    assert jd._method_sig("(ILjava/lang/String;)V") == (["int", "String"], "void")
    assert jd._method_sig("<T:Ljava/lang/Object;>(Ljava/util/List<TT;>;)TT;") == \
        (["java.util.List<T>"], "T")


def _m2_jar(home, group, artifact, version, entries):
    d = home / ".m2" / "repository" / group.replace(".", "/") / artifact / version
    d.mkdir(parents=True, exist_ok=True)
    jar = d / f"{artifact}-{version}.jar"
    with zipfile.ZipFile(jar, "w") as z:
        for name, data in entries.items():
            z.writestr(name, data)
    return jar


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    jd._INDEX.clear()
    return tmp_path


def test_find_marks_the_version_the_pom_asks_for(home):
    for v in ("1.0.0", "1.2.0", "2.0.0"):
        _m2_jar(home, "com.acme", "acme-model", v, {"com/acme/model/Ledger.class": b"x"})
    proj = home / "proj"
    proj.mkdir()
    (proj / "pom.xml").write_text(
        "<project><properties><acme.version>1.2.0</acme.version></properties>"
        "<dependencies><dependency><groupId>com.acme</groupId>"
        "<artifactId>acme-model</artifactId><version>${acme.version}</version>"
        "</dependency></dependencies></project>")
    got = jd.dep_find({"name": "Ledger"}, str(proj))
    assert got["ok"] and len(got["matches"]) == 3
    first = got["matches"][0]
    assert first["version"] == "1.2.0" and first["project_uses"]
    assert first["artifact"] == "com.acme:acme-model"
    assert jd.dep_find({"name": "com.acme.model.Ledger"}, str(proj))["matches"]
    assert jd.dep_find({"name": "Ledg"}, str(proj))["matches"]          # part of a name
    assert not jd.dep_find({"name": "Nothing"}, str(proj))["matches"]


def _javac():
    j = shutil.which("javac")
    if j:
        return j
    for c in glob.glob(os.path.expanduser("~/jdk*/jdk*/bin/javac")) + \
            glob.glob("/home/*/jdk*/jdk*/bin/javac"):
        return c
    return None


JAVAC = _javac()


@pytest.mark.skipif(not JAVAC, reason="no JDK here")
def test_a_compiled_class_reads_like_javap(home, tmp_path_factory):
    src = tmp_path_factory.mktemp("src")
    pkg = src / "com" / "acme"
    pkg.mkdir(parents=True)
    (pkg / "Row.java").write_text(
        "package com.acme;\n"
        "import java.util.*;\n"
        "public class Row extends Base implements Comparable<Row> {\n"
        "  private final String coa;\n"
        "  protected List<Map<String, Double>> amounts = new ArrayList<>();\n"
        "  public static final int LIMIT = 3;\n"
        "  public Row(String coa) { this.coa = coa; }\n"
        "  public String coa() { return coa; }\n"
        "  public <T extends Number> double total(Collection<T> xs) { return 0; }\n"
        "  public int compareTo(Row o) { return 0; }\n"
        "}\n")
    (pkg / "Base.java").write_text("package com.acme;\npublic abstract class Base {}\n")
    subprocess.run([JAVAC, "-d", str(src), str(pkg / "Row.java"), str(pkg / "Base.java")],
                   check=True, capture_output=True)
    data = (pkg / "Row.class").read_bytes()
    _m2_jar(home, "com.acme", "acme-core", "3.1.0", {"com/acme/Row.class": data})
    got = jd.dep_class({"name": "Row"}, str(home))
    assert got["ok"], got
    text = got["content"]
    assert text.startswith("public class com.acme.Row extends com.acme.Base "
                           "implements Comparable<com.acme.Row> {"), text
    assert "private final String coa;" in text
    assert "protected java.util.List<java.util.Map<String, Double>> amounts;" in text
    assert "public static final int LIMIT;" in text
    assert "public Row(String);" in text
    assert "public double total(java.util.Collection<T>);" in text
    assert "compareTo(Row)" in text or "compareTo(com.acme.Row)" in text
    assert got["version"] == "3.1.0"


def test_not_a_class_file_is_an_error(home):
    _m2_jar(home, "com.acme", "broken", "1.0", {"com/acme/Bad.class": b"not a class"})
    got = jd.dep_class({"name": "Bad"}, str(home))
    assert not got["ok"] and "could not read" in got["error"]
