"""Unit tests for `outline()` and `rg(..., context=)`."""

from __future__ import annotations

from pathlib import Path

import pytest

from quartz.kernel.helpers import _rg_python, rg
from quartz.kernel.outline import outline


def test_python_outline(tmp_path: Path) -> None:
    p = tmp_path / "sample.py"
    p.write_text(
        "class Foo:\n"
        "    def bar(self, x: int) -> int:\n"
        "        return x + 1\n\n"
        "async def top(a, b):\n"
        "    return a + b\n",
        encoding="utf-8",
    )
    out = outline(p)
    assert "L1-3: class Foo" in out
    assert "L2-3:   def bar(self, x)" in out
    assert "L5-6: async def top(a, b)" in out


def test_ts_and_md_outline(tmp_path: Path) -> None:
    p = tmp_path / "widget.ts"
    p.write_text(
        "export interface Config {\n  enabled: boolean;\n}\n\n"
        "export function greet(name: string) {\n  return `hi ${name}`;\n}\n",
        encoding="utf-8",
    )
    out = outline(p)
    assert "L1-3: interface Config" in out
    assert "L5-7: function greet" in out

    md = tmp_path / "doc.md"
    md.write_text("# Intro\ntext\n## Details\n", encoding="utf-8")
    md_out = outline(md)
    assert "L1: # Intro" in md_out
    assert "L3: ## Details" in md_out


def test_rg_context_lines(tmp_path: Path) -> None:
    p = tmp_path / "notes.txt"
    p.write_text("line1\nline2\nTARGET_HIT\nline4\nline5\n", encoding="utf-8")
    out = rg("TARGET_HIT", str(p), fixed=True, context=1)
    assert "line2" in out
    assert "TARGET_HIT" in out
    assert "line4" in out
    assert "line1" not in out


def test_outline_edge_cases_and_python_rg_context(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        outline(tmp_path / "missing.py")

    bad_py = tmp_path / "broken.py"
    bad_py.write_text("def broken(:\n", encoding="utf-8")
    assert "SyntaxError" in outline(bad_py)

    plain = tmp_path / "data.txt"
    plain.write_text("LINE_1\nLINE_2\nNEEDLE\nLINE_4\nLINE_5\n", encoding="utf-8")
    assert "no symbols indexed" in outline(plain)

    py_rg = _rg_python("NEEDLE", str(plain), None, 10, True, 1)
    assert "LINE_2" in py_rg and "NEEDLE" in py_rg and "LINE_4" in py_rg
    assert "LINE_1" not in py_rg and "LINE_5" not in py_rg


def test_go_rust_java_outline(tmp_path: Path) -> None:
    go = tmp_path / "server.go"
    go.write_text(
        "package main\n\n"
        "type ID string\n\n"
        "type Server struct {\n    port int\n}\n\n"
        "func (s *Server) Start() error {\n    return nil\n}\n\n"
        "func main() {\n    println(1)\n}\n",
        encoding="utf-8",
    )
    go_out = outline(go)
    assert "L3-3: type ID" in go_out
    assert "L5-7: type Server struct" in go_out
    assert "L9-11: func (s *Server) Start" in go_out
    assert "L13-15: func main" in go_out

    rs = tmp_path / "lib.rs"
    rs.write_text(
        "pub struct Config {\n    pub port: u16,\n}\n\n"
        "impl Config {\n    pub fn new(port: u16) -> Self {\n        Self { port }\n    }\n}\n\n"
        "pub async fn run() {\n    println!(\"ok\");\n}\n",
        encoding="utf-8",
    )
    rs_out = outline(rs)
    assert "L1-3: struct Config" in rs_out
    assert "L5-9: impl Config" in rs_out
    assert "L6-8:   fn new" in rs_out
    assert "L11-13: fn run" in rs_out

    java = tmp_path / "App.java"
    java.write_text(
        "public class App {\n"
        "    private static final int MAX = 10;\n"
        "    public App() {\n    }\n"
        "    public String greet(String name) {\n"
        "        return \"hi \" + name;\n"
        "    }\n"
        "}\n",
        encoding="utf-8",
    )
    java_out = outline(java)
    assert "L1-8: class App" in java_out
    assert "L3-4:   method App()" in java_out
    assert "L5-7:   method greet()" in java_out
    assert "MAX" not in java_out
