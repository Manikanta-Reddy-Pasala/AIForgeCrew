"""lib.* inside run_script: definitions, bodies, callers, outlines, tests,
per language. Each case runs the real sandboxed child on a small repo."""
from __future__ import annotations

import subprocess
import textwrap

import pytest

from aiforge_core.runtime.chat_agent._tools._script import _t_run_script

JAVA = textwrap.dedent("""\
    package com.acme;

    public class MisService {
        private final Repo repo;

        /** "{" in a comment must not count */
        @Override
        public double incomeAmount(List<Row> rows,
                                   String coa) {
            String brace = "}{";
            double total = 0;
            for (Row r : rows) {
                if (r.coa().equals(coa)) { total += r.amount(); }
            }
            return total;
        }

        public double incomeAmount(Row row) {
            return incomeAmount(List.of(row), row.coa());
        }

        double report() {
            double x = incomeAmount(rows, "a");
            helper(x,
                   1);
            return x;
        }
    }
    """)
JAVA_IFACE = "public interface Ledger {\n    double incomeAmount(Row r);\n}\n"
PY = textwrap.dedent("""\
    import functools


    class Parser:
        @functools.cache
        def parse_x(self, text):
            if not text:
                return None

            return text.strip()

        def other(self):
            return self.parse_x("a")


    def top():
        return Parser().parse_x("b")
    """)
RUST = textwrap.dedent("""\
    pub struct Version { major: u64 }

    impl Version {
        pub fn matches_less(&self, other: &Version) -> bool {
            let s = "}";
            self.major < other.major
        }
    }

    #[cfg(test)]
    mod tests {
        #[test]
        fn less() { assert!(true); }
    }
    """)
KOTLIN = "class Rule {\n    fun check(x: Int): Boolean {\n        return x > 0\n    }\n}\n"
GO = "package m\n\nfunc (s *Svc) Total(a int) int {\n\treturn a + 1\n}\n"
TS = textwrap.dedent("""\
    export class Cart {
      total(items: Item[]): number {
        return items.reduce((a, b) => a + b.price, 0);
      }
    }
    export function addItem(c: Cart, i: Item) {
      return c.total([i]);
    }
    """)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("AIFORGE_CHAT_CODE_MODE", "on")
    monkeypatch.delenv("AIFORGE_CHAT_SCRIPT_SANDBOX", raising=False)
    files = {
        "src/main/java/com/acme/MisService.java": JAVA,
        "src/main/java/com/acme/Ledger.java": JAVA_IFACE,
        "src/test/java/com/acme/MisServiceTest.java": "class MisServiceTest {}\n",
        "pkg/parser.py": PY,
        "tests/test_parser.py": "def test_parse(): pass\n",
        "rs/src/version.rs": RUST,
        "kt/Rule.kt": KOTLIN,
        "go/svc.go": GO,
        "go/svc_test.go": "package m\n",
        "web/cart.ts": TS,
        "web/cart.test.ts": "test('x', () => {})\n",
    }
    for rel, body in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body)
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    return tmp_path


def run(repo, code):
    res = _t_run_script({"code": code}, str(repo))
    if not res["ok"] and "OS sandbox" in str(res.get("error")):
        pytest.skip("no OS sandbox here")
    assert res["ok"], res
    return res["output"]


J = "src/main/java/com/acme/MisService.java"


def test_java_method_body_spans_a_multiline_signature_and_braces_in_strings(repo):
    out = run(repo, f"print(lib.method('{J}', 'incomeAmount'))")
    assert "@Override" in out and "String coa) {" in out
    assert "return total;" in out
    assert "public double incomeAmount(Row row)" not in out   # stops at its own }


def test_java_overloads_by_nth(repo):
    out = run(repo, f"print(lib.method('{J}', 'incomeAmount', nth=2))")
    assert "public double incomeAmount(Row row)" in out and "List.of(row)" in out


def test_java_interface_method_without_body(repo):
    out = run(repo, "print(lib.method('src/main/java/com/acme/Ledger.java', 'incomeAmount'))")
    assert out.strip().endswith("double incomeAmount(Row r);")


def test_calls_are_not_definitions(repo):
    out = run(repo, "for f, n, line in lib.symbol('incomeAmount'):\n"
                    "    print(f, n)\n"
                    "print('helper', lib.symbol('helper'))\n")
    assert "MisService.java 8" in out and "MisService.java 18" in out
    assert "Ledger.java 2" in out
    assert "MisService.java 23" not in out          # x = incomeAmount(...)
    assert "MisService.java 19" not in out          # return incomeAmount(...)
    assert "helper []" in out                        # helper(x,  split call


def test_callers_leave_out_the_definitions(repo):
    out = run(repo, "for f, n, line in lib.callers('incomeAmount'):\n    print(f, n)\n")
    assert "MisService.java 19" in out and "MisService.java 23" in out
    assert "MisService.java 8\n" not in out and "MisService.java 18\n" not in out


def test_python_decorated_method_with_blank_lines(repo):
    out = run(repo, "print(lib.method('pkg/parser.py', 'parse_x'))")
    assert "@functools.cache" in out and "return text.strip()" in out
    assert "def other" not in out


def test_rust_fn_in_impl_and_its_inline_tests(repo):
    out = run(repo, "print(lib.method('rs/src/version.rs', 'matches_less'))\n"
                    "print(lib.tests_for('rs/src/version.rs'))")
    assert "self.major < other.major" in out and "mod tests" not in out.split("]")[0]
    assert "has #[cfg(test)] tests inside" in out


def test_kotlin_go_and_ts(repo):
    out = run(repo, "print(lib.method('kt/Rule.kt', 'check'))\n"
                    "print(lib.method('go/svc.go', 'Total'))\n"
                    "print(lib.method('web/cart.ts', 'total'))\n"
                    "print(lib.method('web/cart.ts', 'addItem'))")
    assert "return x > 0" in out and "return a + 1" in out
    assert "items.reduce" in out and "c.total([i])" in out


def test_tests_for_by_language(repo):
    out = run(repo, f"print(lib.tests_for('{J}'))\n"
                    "print(lib.tests_for('pkg/parser.py'))\n"
                    "print(lib.tests_for('go/svc.go'))\n"
                    "print(lib.tests_for('web/cart.ts'))")
    assert "MisServiceTest.java" in out and "test_parser.py" in out
    assert "svc_test.go" in out and "cart.test.ts" in out


def test_outline_and_show(repo):
    out = run(repo, "print(lib.outline('pkg/parser.py'))\n"
                    "print(lib.show('kt/Rule.kt', 2, 3))\n"
                    f"print(lib.lang_of('{J}'), lib.lang_of('x.rs'), lib.lang_of('x.txt'))")
    assert "(4, 'class Parser:')" in out and "(6, 'def parse_x(self, text):')" in out
    assert "    2      fun check" in out and "    3          return x > 0" in out
    assert "java rust" in out


def test_a_missing_definition_is_empty(repo):
    assert run(repo, f"print(repr(lib.method('{J}', 'nope')))").strip() == "''"


def test_lib_reads_go_through_the_tools(repo):
    res = _t_run_script({"code": f"lib.method('{J}', 'report')"}, str(repo))
    if not res["ok"] and "OS sandbox" in str(res.get("error")):
        pytest.skip("no OS sandbox here")
    assert res["ok"] and res["n_reads"] >= 1
    assert res["calls"][0]["tool"] == "file_read"
