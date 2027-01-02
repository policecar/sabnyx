"""SSRF guard + fetch hardening for sources.fetch_url.

DNS is stubbed so these never touch the network: _fake_getaddrinfo maps a host
to a fixed IP, exercising _guard_url's accept/reject logic deterministically.
"""

from __future__ import annotations

import socket

import pytest

from sabnyx import sources


def _stub_dns(monkeypatch, ip: str) -> None:
    def _fake_getaddrinfo(host, port, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, port))]

    monkeypatch.setattr(sources.socket, "getaddrinfo", _fake_getaddrinfo)


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "ftp://example.com/x",
        "gopher://example.com/",
        "data:text/plain,hi",
        "//example.com/x",  # scheme-relative -> no scheme
    ],
)
def test_guard_rejects_non_http_schemes(url: str) -> None:
    with pytest.raises(ValueError, match="scheme|host"):
        sources._guard_url(url)


@pytest.mark.parametrize(
    "ip",
    [
        "127.0.0.1",  # loopback
        "10.0.0.5",  # RFC-1918 private
        "192.168.1.10",  # RFC-1918 private
        "172.16.0.1",  # RFC-1918 private
        "169.254.169.254",  # link-local / cloud metadata (IMDS)
        "0.0.0.0",  # unspecified
        "224.0.0.1",  # multicast
        "100.64.0.1",  # CGNAT (RFC 6598) — not is_private, blocked explicitly
        "100.127.255.254",  # CGNAT upper edge
        "::ffff:100.64.1.1",  # IPv4-mapped IPv6 CGNAT — must unwrap, not skip
        "::ffff:127.0.0.1",  # IPv4-mapped IPv6 loopback (stdlib unwraps this one)
        "::ffff:169.254.169.254",  # IPv4-mapped IPv6 IMDS
    ],
)
def test_guard_rejects_internal_addresses(monkeypatch, ip: str) -> None:
    _stub_dns(monkeypatch, ip)
    with pytest.raises(ValueError, match="internal/reserved"):
        sources._guard_url(f"http://attacker.example/{ip}")


@pytest.mark.parametrize(
    "ip",
    [
        "100.64.1.1",
        "::ffff:100.64.1.1",
    ],
)
def test_is_blocked_ip_cgnat_v4_and_mapped_v6(ip: str) -> None:
    # Regression: the CGNAT branch used to check `addr.version == 4` directly,
    # so an IPv4-mapped IPv6 CGNAT address (::ffff:100.64.x.x) sailed through
    # even though the stdlib is_private/is_loopback/is_link_local predicates
    # already unwrap ipv4_mapped for the other blocked ranges.
    assert sources._is_blocked_ip(ip) is True


def test_is_blocked_ip_allows_genuine_public_v6() -> None:
    # A real public IPv6 address (not IPv4-mapped) must not be swept up by
    # the CGNAT unwrap logic.
    assert sources._is_blocked_ip("2001:4860:4860::8888") is False


def test_guard_allows_public_address(monkeypatch) -> None:
    _stub_dns(monkeypatch, "93.184.216.34")  # example.com, public
    # Must not raise.
    sources._guard_url("https://example.com/page")


def test_fetch_url_wraps_guard_failure_as_runtimeerror(monkeypatch) -> None:
    # A blocked URL surfaces as RuntimeError (callers like `ingest --url` don't
    # wrap it), never an uncaught ValueError or a real connection.
    _stub_dns(monkeypatch, "127.0.0.1")
    with pytest.raises(RuntimeError, match="could not fetch"):
        sources.fetch_url("http://localhost/secret")


def test_fetch_url_rejects_file_scheme_without_network(monkeypatch) -> None:
    # No DNS stub needed: scheme is rejected before resolution. If this ever
    # tried to open the file we'd know the guard regressed.
    def _boom(*a, **k):
        raise AssertionError("file:// must be rejected before any open()")

    monkeypatch.setattr(sources.urllib.request, "build_opener", _boom)
    with pytest.raises(RuntimeError, match="could not fetch"):
        sources.fetch_url("file:///etc/passwd")


# -- embedded base64 data ---------------------------------------------------------------


_PNG = "iVBORw0KGgo" + "A" * 50_000  # one embedded image, as a page inlines it


def test_strip_data_uris_removes_an_embedded_image_and_says_so() -> None:
    page = f'<p>before</p><img src="data:image/png;base64,{_PNG}" alt="chart"><p>after</p>'

    out = sources.strip_data_uris(page)

    assert out == (
        '<p>before</p><img src="data:image/png;base64,'
        f'[sabnyx: {len(_PNG)} base64 chars removed]" alt="chart"><p>after</p>'
    )


def test_strip_data_uris_keeps_the_text_of_an_image_heavy_page() -> None:
    """A long article with inlined images was cut at MAX_SOURCE_CHARS in the
    middle of its image bytes: the model got a prompt that was almost all
    base64 and a fraction of the words (or the provider refused the prompt)."""
    images = "".join(f'<img src="data:image/jpeg;base64,{_PNG}">' for _ in range(20))
    page = f"<h1>title</h1>{images}<p>the last paragraph</p>"
    assert len(page) > sources.MAX_SOURCE_CHARS

    out = sources.strip_data_uris(page)

    assert len(out) < 2_000
    assert out.endswith("<p>the last paragraph</p>")


@pytest.mark.parametrize(
    "text",
    [
        "a short one is left alone: data:text/plain;base64,SGVsbG8gd29ybGQ=",
        '<img src="data:image/svg+xml;utf8,<svg xmlns=...>' + "x" * 1000 + '</svg>">',
        "prose that merely says base64, " + "A" * 1000,
        "no data here at all",
    ],
    ids=["short-payload", "not-base64", "no-data-scheme", "plain"],
)
def test_strip_data_uris_leaves_everything_else(text: str) -> None:
    assert sources.strip_data_uris(text) == text


def test_fetch_url_strips_embedded_data(monkeypatch) -> None:
    """Both channels fetch through fetch_url, so what is captured, capped and
    sent to the model is the page without its embedded binaries or HTML bloat."""
    body = f'<p>words</p><img src="data:image/png;base64,{_PNG}"><p>more words</p>'

    class _Resp:
        headers = type(
            "H",
            (),
            {
                "get_content_charset": staticmethod(lambda: "utf-8"),
                "get_content_type": staticmethod(lambda: "text/html"),
            },
        )()

        def read(self, n: int) -> bytes:
            return body.encode()[:n]

        def __enter__(self):
            return self

        def __exit__(self, *exc) -> None:
            return None

    class _Opener:
        def open(self, req, timeout):
            return _Resp()

    monkeypatch.setattr(sources, "_guard_url", lambda url: None)
    monkeypatch.setattr(sources.urllib.request, "build_opener", lambda *handlers: _Opener())

    text = sources.fetch_url("https://example.net/article")

    assert _PNG not in text
    assert text == "words\n\nmore words"


def test_fetch_url_strips_embedded_data_on_non_html(monkeypatch) -> None:
    """Non-HTML responses skip strip_html, so fetch_url must still run
    strip_data_uris directly (ADR 0005)."""
    body = f"before data:image/png;base64,{_PNG} after"
    _stub_fetch(monkeypatch, _HttpResp(body.encode(), "text/plain; charset=utf-8"))

    text = sources.fetch_url("https://example.net/notes.txt")

    assert _PNG not in text
    assert f"[sabnyx: {len(_PNG)} base64 chars removed]" in text
    assert text.startswith("before ")
    assert text.endswith(" after")


# -- binary responses and read failures (audit S4) -------------------------------

PDF_BYTES = (
    b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n1 0 obj\n<< /Length 9 >>\nstream\n\x00\x01\x9c\xff\xfe\x00\x8a\n"
)


class _HttpResp:
    """Stands in for the urllib response at the network boundary."""

    def __init__(self, body: bytes, content_type: str, exc: Exception | None = None) -> None:
        import email.message

        self.headers = email.message.Message()
        self.headers["Content-Type"] = content_type
        self._body, self._exc = body, exc

    def read(self, n: int = -1) -> bytes:
        if self._exc is not None:
            raise self._exc
        return self._body[:n]

    def __enter__(self) -> _HttpResp:
        return self

    def __exit__(self, *a: object) -> None:
        return None


def _stub_fetch(monkeypatch, resp: _HttpResp) -> None:
    class _Opener:
        def open(self, req, timeout=None):
            return resp

    monkeypatch.setattr(sources, "_guard_url", lambda url: None)
    monkeypatch.setattr(sources.urllib.request, "build_opener", lambda *h: _Opener())


def test_s4_fetch_url_refuses_a_pdf_response(monkeypatch):
    _stub_fetch(monkeypatch, _HttpResp(PDF_BYTES, "application/pdf"))
    with pytest.raises(RuntimeError, match="could not fetch"):
        sources.fetch_url("https://arxiv.org/pdf/0000.00000")


def _incomplete_read() -> Exception:
    import http.client

    return http.client.IncompleteRead(b"partial")


@pytest.mark.parametrize(
    ("resp", "label"),
    [
        (_HttpResp(b"", "text/html", exc=_incomplete_read()), "IncompleteRead"),
        (_HttpResp(b"", "text/html", exc=ConnectionResetError("reset")), "ConnectionResetError"),
        (_HttpResp(b"hello", "text/html; charset=x-no-such-charset"), "unknown charset"),
    ],
    ids=["incomplete-read", "connection-reset", "unknown-charset"],
)
def test_s4_fetch_url_wraps_read_failures(monkeypatch, resp, label):
    _stub_fetch(monkeypatch, resp)
    with pytest.raises(RuntimeError, match="could not fetch"):
        sources.fetch_url("https://example.com/page")


@pytest.mark.parametrize(
    ("content_type", "expected"),
    [
        ("text/plain; charset=utf-8", "<p>words</p>"),
        ("application/xhtml+xml", "words"),
        ("application/rss+xml", "<p>words</p>"),
        ("application/json", "<p>words</p>"),
    ],
)
def test_fetch_url_accepts_text_like_types(monkeypatch, content_type, expected):
    _stub_fetch(monkeypatch, _HttpResp(b"<p>words</p>", content_type))
    assert sources.fetch_url("https://example.com/page") == expected


@pytest.mark.parametrize("content_type", ["image/png", "application/octet-stream"])
def test_fetch_url_refuses_other_types(monkeypatch, content_type):
    _stub_fetch(monkeypatch, _HttpResp(b"words", content_type))
    with pytest.raises(RuntimeError, match=f"not a text response \\({content_type}\\)"):
        sources.fetch_url("https://example.com/page")


@pytest.mark.parametrize("charset", ["utf-16", "UTF-16LE", "utf-32"])
def test_fetch_url_reads_utf16_and_utf32_text(monkeypatch, charset):
    """Wide encodings are NUL-heavy text, not binaries (they decoded before
    the binary check existed)."""
    body = "<p>words</p>".encode(charset)
    _stub_fetch(monkeypatch, _HttpResp(body, f"text/html; charset={charset}"))
    assert sources.fetch_url("https://example.com/page") == "words"


@pytest.mark.parametrize("charset", ["utf-16", "utf-32"])
def test_fetch_url_refuses_a_pdf_labelled_as_wide_text(monkeypatch, charset):
    _stub_fetch(monkeypatch, _HttpResp(PDF_BYTES, f"text/html; charset={charset}"))
    with pytest.raises(RuntimeError, match="body is binary"):
        sources.fetch_url("https://example.com/page")


def test_fetch_url_refuses_a_binary_body_served_as_text(monkeypatch):
    _stub_fetch(monkeypatch, _HttpResp(PDF_BYTES, "text/html"))
    with pytest.raises(RuntimeError, match="body is binary"):
        sources.fetch_url("https://example.com/page")


@pytest.mark.parametrize(
    ("data", "binary"),
    [
        (b"%PDF-1.4\nplain ascii after the magic", True),
        (b"text with a \x00 in it", True),
        (b"x" * 8000 + b"\x00", False),  # past the sniffed prefix
        ("caf\xe9 in UTF-8".encode(), False),
        ("caf\xe9 in Latin-1".encode("latin-1"), False),  # text, decoded with replacement
    ],
)
def test_looks_binary(data, binary):
    assert sources.looks_binary(data) is binary


# -- HTML non-text stripping + source char cap ----------------------------------


def test_strip_html_drops_non_text_elements_and_keeps_structure() -> None:
    page = """<!DOCTYPE html>
    <html>
    <head>
      <title>Frontier Report</title>
      <style>.x { color: red; }</style>
      <script>const secret = "<p>not prose</p>";</script>
    </head>
    <body>
      <!-- hidden comment -->
      <div class="hero" data-astro-cid-abc123>
        <svg viewBox="0 0 640 640"><svg><path d="M10 10 L20 20"/></svg></svg>
        <svg />
        <noscript>Enable JS</noscript>
        <template><p>template noise</p></template>
        <iframe src="https://ads.example/">fallback</iframe>
        <h2>Astronomy</h2>
        <p>Read <a href="https://example.com/paper">the paper</a>&nbsp;now.</p>
        <a href="https://example.com/icon"><svg><path d="M0 0"/></svg></a>
        <a href="javascript:void(0)">click</a>
        <ul><li>First item</li><li>Second item</li></ul>
        <table><tr><th>A</th><th>B</th></tr><tr><td>1</td><td>2</td></tr></table>
        <pre>  def f():\n      return 1</pre>
      </div>
    </body>
    </html>"""

    out = sources.strip_html(page)

    assert "color: red" not in out
    assert "not prose" not in out
    assert "M10 10" not in out
    assert "Enable JS" not in out
    assert "template noise" not in out
    assert "hidden comment" not in out
    assert "data-astro-cid" not in out
    assert "javascript:" not in out
    assert "https://example.com/icon" not in out
    assert out.startswith("# Frontier Report\n\n## Astronomy")
    assert "Read [the paper](https://example.com/paper)\xa0now." in out or (
        "Read [the paper](https://example.com/paper) now." in out
    )
    assert "- First item\n- Second item" in out
    assert "| A | B |\n| --- | --- |\n| 1 | 2 |" in out
    assert "```\n  def f():\n      return 1\n```" in out


def test_strip_html_does_not_duplicate_matching_h1_title() -> None:
    page = "<html><head><title>Same Title</title></head><body><h1>Same Title</h1><p>Body.</p></body></html>"
    assert sources.strip_html(page) == "# Same Title\n\nBody."


def test_strip_html_preserves_nested_blocks_in_lists_headings_tables_and_pre_lines() -> None:
    assert (
        sources.strip_html("<ul><li><p>First</p></li><li><p>Second</p></li></ul>")
        == "- First\n- Second"
    )
    assert sources.strip_html("<h1><div>Hello</div></h1>") == "# Hello"
    assert (
        sources.strip_html("<table><tr><td><p>A</p></td><td><p>B</p></td></tr></table>")
        == "|  |  |\n| --- | --- |\n| A | B |"
    )
    assert sources.strip_html("<pre>  #\n  -\n    code</pre>") == "```\n  #\n  -\n    code\n```"
    assert sources.strip_html('<h2><svg><path d="M0 0"/></svg></h2><p>Body</p>') == "Body"
    # Unclosed HTML5 <li> and stray <li> outside a list keep later paragraph breaks.
    assert (
        sources.strip_html("<ul><li>One<li>Two</ul><p>Para 1</p><p>Para 2</p>")
        == "- One\n- Two\n\nPara 1\n\nPara 2"
    )
    assert sources.strip_html("<div><li>a</div><p>x</p><p>y</p>") == "- a\n\nx\n\ny"


def test_strip_html_preserves_trailing_text_after_nested_list() -> None:
    # Regression for markdownify's convert_list stripping the nested list's
    # trailing newline unconditionally, which glued "b" and "after-b".
    assert (
        sources.strip_html("<ul><li>a<ul><li>b</li></ul>after-b</li></ul>")
        == "- a\n  - b\n  after-b"
    )
    assert (
        sources.strip_html("<ol><li>a<ol><li>b</li></ol>after-b</li></ol>")
        == "1. a\n   1. b\n   after-b"
    )
    assert (
        sources.strip_html(
            "<ul>\n  <li>a\n    <ul>\n      <li>b</li>\n    </ul>\n  </li>\n  <li>c</li>\n</ul>"
        )
        == "- a\n  - b\n- c"
    )


def test_strip_html_handles_html5_optional_end_tags_without_garbling_or_recursion() -> None:
    # Unclosed <th>/<td>/<tr> (e.g. WHATWG spec tables, HTML minifiers) must not
    # nest into one cell.
    assert (
        sources.strip_html("<table><tr><th>A<th>B<tr><td>1<td>2</table>")
        == "| A | B |\n| --- | --- |\n| 1 | 2 |"
    )
    # 600 unclosed <p> tags crashed html.parser + markdownify with RecursionError.
    many_p = "".join(f"<p>para {i}" for i in range(600))
    out = sources.strip_html(many_p)
    assert out.startswith("para 0\n\npara 1")
    assert out.endswith("para 598\n\npara 599")
    # An inline SVG <title> must not become the document heading when <head> has none.
    assert sources.strip_html("<svg><title>Menu icon</title></svg><p>Body</p>") == "Body"


def test_strip_html_falls_back_on_deeply_nested_html_instead_of_recursion_error() -> None:
    deep_div = "<div>" * 600 + "deep text" + "</div>" * 600
    assert sources.strip_html(deep_div) == "deep text"

    unclosed_spans = "".join(f"<span>item {i}" for i in range(600))
    out = sources.strip_html(unclosed_spans)
    assert "item 0" in out
    assert "item 599" in out

    deep_list = "<ul><li>" * 300 + "leaf" + "</li></ul>" * 300
    assert sources.strip_html(deep_list) == "leaf"


def test_max_source_chars_default_and_env_override(monkeypatch) -> None:
    monkeypatch.delenv("SABNYX_MAX_SOURCE_CHARS", raising=False)
    assert sources.max_source_chars() == 300_000
    monkeypatch.setenv("SABNYX_MAX_SOURCE_CHARS", "150000")
    assert sources.max_source_chars() == 150_000
    for bad in ("nope", "0", "-5"):
        monkeypatch.setenv("SABNYX_MAX_SOURCE_CHARS", bad)
        with pytest.raises(ValueError, match="SABNYX_MAX_SOURCE_CHARS"):
            sources.max_source_chars()
