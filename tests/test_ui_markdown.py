"""Issue #7: the chat UI renders message Markdown into DOM nodes, never as HTML.

The renderer is JavaScript inside UI_HTML. These tests cut it out (between the
``// md:begin`` and ``// md:end`` markers), run it in Node against a tiny fake DOM, and
check the tree it builds. They are skipped when Node is not installed.
"""

import json
import re
import shutil
import subprocess

import pytest

from agent_bridge.ui import UI_HTML

NODE = shutil.which("node")

FAKE_DOM = r"""
class Node {
  constructor(tag) { this.tag = tag; this.children = []; this.attrs = {}; this.style = {}; this.className = ""; this._text = null; }
  appendChild(c) { if (c.tag === "#frag") { this.children.push(...c.children); } else { this.children.push(c); } return c; }
  set textContent(v) { this.children = []; this._text = String(v); }
  get textContent() { return this._text !== null ? this._text : this.children.map((c) => c.textContent).join(""); }
  set href(v) { this.attrs.href = v; } get href() { return this.attrs.href; }
  set target(v) { this.attrs.target = v; } set rel(v) { this.attrs.rel = v; }
  set start(v) { this.attrs.start = String(v); }
}
class Text { constructor(t) { this.tag = "#text"; this.text = t; } get textContent() { return this.text; } }
globalThis.document = {
  createElement: (t) => new Node(t),
  createTextNode: (t) => new Text(t),
  createDocumentFragment: () => new Node("#frag"),
};
function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}
function esc(s) { return s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;"); }
function ser(n) {
  if (n.tag === "#text") return esc(n.text);
  const attrs = Object.entries(n.attrs).map(([k, v]) => ` ${k}="${v}"`).join("");
  const inner = n._text !== null ? esc(n._text) : n.children.map(ser).join("");
  return n.tag === "#frag" ? inner : `<${n.tag}${attrs}>${inner}</${n.tag}>`;
}
"""


def _renderer_source() -> str:
    m = re.search(r"// md:begin.*?\n(.*?)// md:end", UI_HTML, re.S)
    assert m, "markdown renderer markers not found in UI_HTML"
    return m.group(1)


def render(*sources: str) -> list[str]:
    script = (
        FAKE_DOM
        + _renderer_source()
        + "\nconst inputs = JSON.parse(require('fs').readFileSync(0, 'utf8'));"
        + "\nprocess.stdout.write(JSON.stringify(inputs.map((s) => ser(md.render(s)))));"
    )
    out = subprocess.run(
        [NODE, "-e", script], input=json.dumps(list(sources)), capture_output=True,
        text=True, encoding="utf-8", timeout=30, check=True,
    )
    return json.loads(out.stdout)


def test_renderer_builds_nodes_without_html_parsing() -> None:
    src = _renderer_source()
    for banned in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "DOMParser"):
        assert banned not in src
    assert "innerHTML" not in UI_HTML


pytestmark_node = pytest.mark.skipif(NODE is None, reason="Node.js not installed")


@pytestmark_node
def test_inline_and_block_markdown() -> None:
    [out] = render(
        "### 修正内容\n"
        "**太字** と *斜体* と ~~取り消し~~ と `code`\n"
        "次の行\n"
        "\n"
        "1. 一つ目\n"
        "   - 入れ子\n"
        "2. 二つ目\n"
        "\n"
        "> 引用\n"
        "\n"
        "---\n"
        "```py\nprint('<b>')\n```"
    )
    assert "<h5>修正内容</h5>" in out
    assert "<strong>太字</strong>" in out and "<em>斜体</em>" in out
    assert "<del>取り消し</del>" in out and "<code>code</code>" in out
    assert "<br></br>次の行" in out  # line break inside a paragraph
    assert "<ol><li>一つ目<ul><li>入れ子</li></ul></li><li>二つ目</li></ol>" in out
    assert "<blockquote><p>引用</p></blockquote>" in out
    assert "<hr></hr>" in out
    assert "<pre><code>print('&lt;b&gt;')</code></pre>" in out


@pytestmark_node
def test_table() -> None:
    [out] = render("| 担当 | 結果 |\n|---|---:|\n| Codex | **31** passed |\n| Gemini | 33 |")
    assert "<th>担当</th><th>結果</th>" in out
    assert "<td>Codex</td><td><strong>31</strong> passed</td>" in out
    assert "<td>Gemini</td><td>33</td>" in out


@pytestmark_node
def test_raw_html_and_unsafe_links_stay_text() -> None:
    html, js_link, data_link, ok_link, bare = render(
        "<img src=x onerror=alert(1)><script>alert(2)</script>",
        "[click](javascript:alert(1))",
        "[x](data:text/html,hi)",
        "[PR](https://github.com/holmesfems/agent-bridge/pull/6)",
        "see https://example.com/a?b=1.",
    )
    # Raw HTML is escaped text, not elements.
    assert html == "<p>&lt;img src=x onerror=alert(1)&gt;&lt;script&gt;alert(2)&lt;/script&gt;</p>"
    assert "<a" not in js_link and "[click](javascript:alert(1))" in js_link
    assert "<a" not in data_link
    assert ok_link == (
        '<p><a href="https://github.com/holmesfems/agent-bridge/pull/6" target="_blank" '
        'rel="noopener noreferrer">PR</a></p>'
    )
    assert '<a href="https://example.com/a?b=1"' in bare and bare.endswith("</a>.</p>")


@pytestmark_node
def test_review_findings_table_fence_and_deep_quotes() -> None:
    # Found by Codex in review.
    not_table, fence, deep = render(
        "A | B は比較\n---\n次",
        "````md\n```js\nx\n```\n````\n後",
        "> " * 3000 + "x",
    )
    assert "<table" not in not_table and "<hr></hr>" in not_table
    assert fence.startswith("<pre><code>```js\nx\n```</code></pre>") and fence.endswith("<p>後</p>")
    # Nesting stops at a fixed depth; the rest is shown as text.
    assert deep.count("<blockquote>") == 8 and deep.endswith("x</p>" + "</blockquote>" * 8)


@pytestmark_node
def test_agent_style_markdown_found_by_gemini() -> None:
    url_ja, dunder, list_code, heading, pipe_cell = render(
        "参照: https://example.com/a。詳細（https://example.com/b）",
        "super().__init__() と __version__ と a__b__c",
        "- item 1\n  ```py\n  x = 1\n  ```\n- item 2",
        "### C# と F#",
        "| code | note |\n|---|---|\n| `a | b` | pipe |",
    )
    # A URL stops at Japanese punctuation and full-width brackets.
    assert '<a href="https://example.com/a" target="_blank" rel="noopener noreferrer">https://example.com/a</a>。詳細（' in url_ja
    assert '>https://example.com/b</a>）</p>' in url_ja
    # Python dunders are not bold.
    assert dunder == "<p>super().__init__() と __version__ と a__b__c</p>"
    # A fenced block inside a list item stays code in that item.
    assert "<li>item 1<pre><code>x = 1</code></pre></li><li>item 2</li>" in list_code
    # A trailing # that is part of the text stays.
    assert heading == "<h5>C# と F#</h5>"
    # A | inside inline code does not split the cell.
    assert "<td><code>a | b</code></td><td>pipe</td>" in pipe_cell


@pytestmark_node
def test_snake_case_and_lone_symbols_are_not_formatting() -> None:
    [out] = render("bridge_send と list_tasks、2 * 3 * 4、file_*.py")
    assert out == "<p>bridge_send と list_tasks、2 * 3 * 4、file_*.py</p>"
