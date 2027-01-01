"""Raw sources layer — vault/sources/, the immutable artifacts.

Karpathy's three layers put raw sources (immutable) under the wiki
(LLM-owned). Stage 0 sabnyx skipped this; ADR 0005 adds it. Files in
vault/sources/ are write-once, carry no frontmatter schema, and are
excluded from lint. Knowledge files reference them via the reserved
HTML-comment syntax:  <!-- source-id:sabnyx-sources:<filename> -->
"""

from __future__ import annotations

import codecs
import contextlib
import hashlib
import html.parser
import http.client
import ipaddress
import os
import re
import secrets
import socket
import urllib.parse
import urllib.request
from collections.abc import Iterator
from pathlib import Path

from . import ledger
from .paths import DATA_ROOT, SOURCES, ensure_tree
from .schemas import ExtractionDepth
from .util import slugify

# Cap pathological inputs so extracted text + system prompt + vault indexes +
# the 64K output budget stay safely inside 200K-256K model context windows
# (override with SABNYX_MAX_SOURCE_CHARS).
MAX_SOURCE_CHARS = 300_000


def max_source_chars() -> int:
    """Active source character cap: SABNYX_MAX_SOURCE_CHARS or MAX_SOURCE_CHARS."""
    raw = os.environ.get("SABNYX_MAX_SOURCE_CHARS", "").strip()
    if not raw:
        return MAX_SOURCE_CHARS
    try:
        value = int(raw)
    except ValueError:
        return MAX_SOURCE_CHARS
    return value if value > 0 else MAX_SOURCE_CHARS


# Hard byte cap on a fetched body: bound memory before we ever decode/truncate
# (a server that lies about Content-Length, or simply serves something huge,
# can't exhaust the single-threaded server).
MAX_FETCH_BYTES = 8 * 1024 * 1024

# Only these schemes are fetchable. No file://, ftp://, gopher://, data:, etc.
_ALLOWED_SCHEMES = frozenset({"http", "https"})

_ARXIV_HINTS = ("arxiv.org", "doi.org", ".pdf")

# A NUL byte this early, or the PDF magic, means the bytes are not text: git
# uses the same NUL test. Sources are text only (ADR 0005).
_SNIFF_BYTES = 8000


def looks_binary(data: bytes) -> bool:
    """True for bytes that are not text: a PDF, or a NUL in the first 8000."""
    return data.startswith(b"%PDF-") or b"\x00" in data[:_SNIFF_BYTES]


def _is_text_type(media_type: str) -> bool:
    """text/*, and the markup and data formats served as application/*."""
    main, _, sub = media_type.partition("/")
    return (
        main == "text"
        or (main == "application" and sub in ("xml", "json", "javascript"))
        or sub.endswith(("+xml", "+json"))
    )


def classify_depth(text: str, source_url: str | None = None) -> ExtractionDepth:
    """jibot's type-specific extraction depth: classify by word count and
    URL pattern so thin sources get shallow extraction and dense ones deep."""
    if source_url and any(h in source_url.lower() for h in _ARXIV_HINTS):
        return "deep"
    words = len(text.split())
    if words < 500:
        return "shallow"
    if words < 2500:
        return "standard"
    if words < 5000:
        return "standard-plus"
    return "deep"


# Carrier-grade NAT (RFC 6598). Not flagged by ipaddress.is_private, but it is
# never a legitimate public destination — treat it like RFC-1918.
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")


def _is_blocked_ip(ip: str) -> bool:
    """True for any address we refuse to connect to: loopback, RFC-1918
    private, link-local (incl. cloud metadata 169.254.169.254), CGNAT,
    reserved, multicast, or unspecified."""
    addr = ipaddress.ip_address(ip)
    # is_private/is_loopback/is_link_local already unwrap IPv4-mapped IPv6
    # (::ffff:a.b.c.d) internally, but CGNAT has no stdlib predicate — unwrap
    # it ourselves so an IPv4-mapped CGNAT address isn't missed.
    v4 = addr.ipv4_mapped if isinstance(addr, ipaddress.IPv6Address) else addr
    return (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_reserved
        or addr.is_multicast
        or addr.is_unspecified
        or (v4 is not None and v4.version == 4 and v4 in _CGNAT_NET)
    )


def _guard_url(url: str) -> None:
    """Reject a URL that is not http(s) or that resolves to an internal/reserved
    address — the SSRF guard. Raises ValueError on refusal.

    Note: there is a residual TOCTOU/DNS-rebinding window between this check and
    the actual connect (the resolver could return a different address). For a
    single-user tool fetching operator-/sender-supplied URLs this is an
    acceptable risk; closing it fully would require connecting to the validated
    IP with a pinned Host header.
    """
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in _ALLOWED_SCHEMES:
        raise ValueError(f"refusing non-http(s) URL scheme: {parsed.scheme or '(none)'!r}")
    host = parsed.hostname
    if not host:
        raise ValueError(f"URL has no host: {url!r}")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except socket.gaierror as e:
        raise ValueError(f"could not resolve host {host!r}: {e}") from e
    for info in infos:
        # sockaddr[0] is the address; str() pins it for AF_INET/AF_INET6 (the
        # tuple element type is broad). Always a host string here.
        ip = str(info[4][0])
        if _is_blocked_ip(ip):
            raise ValueError(f"refusing to fetch internal/reserved address {ip} (host {host!r})")


class _GuardedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Re-run the SSRF guard on every redirect hop so an allow-listed URL can't
    302 into an internal address."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        _guard_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


# Query parameters that identify a click, not a page.
_TRACKING_PARAMS = frozenset({"fbclid", "gclid", "dclid", "msclkid", "mc_cid", "mc_eid", "igshid"})


def normalize_url(url: str) -> str:
    """One spelling per page, so the same page is captured as the same source.

    Lowercases scheme and host, drops a default port, the fragment and
    click-tracking parameters (`utm_*` and `_TRACKING_PARAMS`), and gives an
    empty path its `/`. Path, trailing slash and every other parameter are
    kept as written, in order and un-re-encoded: servers may tell them apart.
    Raises ValueError for a URL urlsplit cannot parse.

    Two assumptions, both wrong for some site: that a tracking parameter never
    changes what the server returns (the normalized URL is the one fetched),
    and that parameters are separated by `&` only. With `;` as a separator,
    `?utm_source=a;id=7` is one pair here and is dropped whole, `id=7` with it.
    """
    parts = urllib.parse.urlsplit(url.strip())
    scheme = parts.scheme.lower()
    userinfo, at, hostport = parts.netloc.rpartition("@")
    hostport = hostport.lower().removesuffix({"http": ":80", "https": ":443"}.get(scheme, "\0"))
    query = "&".join(
        pair
        for pair in parts.query.split("&")
        if pair
        and not (key := pair.partition("=")[0].lower()).startswith("utm_")
        and key not in _TRACKING_PARAMS
    )
    return urllib.parse.urlunsplit(
        (scheme, f"{userinfo}{at}{hostport}", parts.path or "/", query, "")
    )


# A base64 `data:` URI with a payload long enough to be an embedded file. A
# short one (an example in prose, a 1x1 pixel) is left as it is.
_DATA_URI = re.compile(r"(data:[\w.+/-]{0,80}(?:;[\w.+=-]{1,80})*;base64,)([A-Za-z0-9+/=]{200,})")


def strip_data_uris(text: str) -> str:
    """Replace the payload of every embedded base64 `data:` URI with a marker
    that keeps its length.

    A page that inlines its images is mostly image bytes (one 6,800-word
    article: 3.4M characters, 55k without them). Sources are text only (ADR
    0005), and the MAX_SOURCE_CHARS cap would otherwise fall in the middle of
    the first images: the model would get base64 and a fraction of the words,
    or the provider would refuse the prompt.
    """
    return _DATA_URI.sub(
        lambda m: f"{m.group(1)}[sabnyx: {len(m.group(2))} base64 chars removed]", text
    )


_HTML_TYPES = frozenset({"text/html", "application/xhtml+xml"})
HTML_SUFFIXES = frozenset({".html", ".htm", ".xhtml"})

# Container tags whose subtree is never readable prose (code, stylesheets,
# vector paths, media/embeds, hidden templates). Void tags like <embed> and
# <img> have no children and are dropped implicitly.
_SKIP_TAGS = frozenset(
    {
        "script",
        "style",
        "svg",
        "noscript",
        "template",
        "canvas",
        "iframe",
        "object",
        "audio",
        "video",
    }
)
_HEADING_LEVELS: dict[str, int] = {f"h{i}": i for i in range(1, 7)}
_PARAGRAPH_TAGS = frozenset(
    {
        "article",
        "aside",
        "blockquote",
        "details",
        "dialog",
        "fieldset",
        "figcaption",
        "figure",
        "footer",
        "form",
        "header",
        "main",
        "nav",
        "ol",
        "p",
        "section",
        "table",
        "ul",
    }
)
_LINE_TAGS = frozenset({"address", "dd", "div", "dl", "dt", "summary", "tr"})
_WS_RE = re.compile(r"[ \t\r\n]+")
_MULTI_NL_RE = re.compile(r"\n{3,}")


class _HTMLTextExtractor(html.parser.HTMLParser):
    """Extract readable text and semantic structure (headings, links, lists,
    paragraphs, preformatted blocks) from HTML while stripping non-text
    elements (<script>, <style>, <svg>, media, comments, presentation tags)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_stack: list[str] = []
        self._parts: list[str] = []
        self._pre_depth = 0
        self._inline_block_stack: list[str] = []
        self._in_title = False
        self._title_parts: list[str] = []
        self._link_stack: list[tuple[str | None, list[str]]] = []
        self._row_has_cell = False

    def _target(self) -> list[str]:
        return self._link_stack[-1][1] if self._link_stack else self._parts

    def _emit(self, text: str) -> None:
        if text:
            self._target().append(text)

    def _emit_newline(self, count: int = 1) -> None:
        buf = self._target()
        existing = 0
        for chunk in reversed(buf):
            for ch in reversed(chunk):
                if ch == "\n":
                    existing += 1
                else:
                    break
            if existing or any(ch != "\n" for ch in chunk):
                break
        if existing < count:
            buf.append("\n" * (count - existing))

    def _emit_inline_sep(self) -> None:
        buf = self._target()
        if buf and not buf[-1].endswith(("\n", " ")):
            buf.append(" ")

    def _pop_inline_block(self, *tags: str) -> None:
        while self._inline_block_stack and self._inline_block_stack[-1] in tags:
            self._inline_block_stack.pop()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag in _SKIP_TAGS:
            self._skip_stack.append(tag)
            return
        if self._skip_stack:
            return
        if tag == "title":
            self._in_title = True
            return
        if tag in _HEADING_LEVELS:
            self._emit_newline(2)
            self._emit("#" * _HEADING_LEVELS[tag] + " ")
            self._inline_block_stack.append(tag)
        elif tag == "pre":
            self._emit_newline(2)
            self._pre_depth += 1
        elif tag == "li":
            self._pop_inline_block("li")
            self._emit_newline(1)
            self._emit("- ")
            self._inline_block_stack.append("li")
        elif tag == "br":
            self._emit("\n")
        elif tag == "hr":
            self._emit_newline(2)
        elif tag == "tr":
            self._pop_inline_block("td", "th")
            self._emit_newline(1)
            self._row_has_cell = False
        elif tag in ("td", "th"):
            self._pop_inline_block("td", "th")
            if self._row_has_cell:
                buf = self._target()
                self._emit("| " if buf and buf[-1].endswith(" ") else " | ")
            self._row_has_cell = True
            self._inline_block_stack.append(tag)
        elif tag in _PARAGRAPH_TAGS:
            if self._inline_block_stack:
                self._emit_inline_sep()
            else:
                self._emit_newline(2)
        elif tag in _LINE_TAGS:
            if self._inline_block_stack:
                self._emit_inline_sep()
            else:
                self._emit_newline(1)
        elif tag == "a":
            href = dict(attrs).get("href")
            clean_href = href.strip() if href else None
            if clean_href and (
                clean_href.startswith("#")
                or clean_href.lower().startswith(("javascript:", "data:"))
            ):
                clean_href = None
            self._link_stack.append((clean_href, []))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if self._skip_stack or tag in _SKIP_TAGS:
            return
        if tag == "br":
            self._emit("\n")
        elif tag == "hr":
            self._emit_newline(2)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in _SKIP_TAGS:
            if tag in self._skip_stack:
                while self._skip_stack.pop() != tag:
                    pass
            return
        if self._skip_stack:
            return
        if tag == "title":
            self._in_title = False
            return
        if tag == "a" and self._link_stack:
            href, buf = self._link_stack.pop()
            label = "".join(buf).strip()
            if not label:
                return
            if href and label != href:
                if "\n" in label:
                    self._emit(f"{label} ({href})")
                else:
                    self._emit(f"[{label}]({href})")
            else:
                self._emit(label)
        elif tag == "pre":
            if self._pre_depth:
                self._pre_depth -= 1
            self._emit_newline(2)
        elif tag in _HEADING_LEVELS:
            self._pop_inline_block(tag)
            buf = self._target()
            prefix = "#" * _HEADING_LEVELS[tag] + " "
            if buf and buf[-1] == prefix:
                buf.pop()
            else:
                self._emit_newline(2)
        elif tag == "li":
            self._pop_inline_block("li")
            buf = self._target()
            if buf and buf[-1] == "- ":
                buf.pop()
            else:
                self._emit_newline(1)
        elif tag in ("td", "th"):
            self._pop_inline_block("td", "th")
        elif tag in ("ul", "ol"):
            self._pop_inline_block("li")
            if self._inline_block_stack:
                self._emit_inline_sep()
            else:
                self._emit_newline(2)
        elif tag in ("tr", "table"):
            self._pop_inline_block("td", "th")
            if self._inline_block_stack:
                self._emit_inline_sep()
            else:
                self._emit_newline(2 if tag == "table" else 1)
        elif tag in _PARAGRAPH_TAGS:
            if self._inline_block_stack:
                self._emit_inline_sep()
            else:
                self._emit_newline(2)
        elif tag in _LINE_TAGS:
            if self._inline_block_stack:
                self._emit_inline_sep()
            else:
                self._emit_newline(1)

    def handle_data(self, data: str) -> None:
        if self._skip_stack:
            return
        if self._in_title:
            self._title_parts.append(data)
            return
        if self._pre_depth > 0:
            self._emit(data)
            return
        cleaned = _WS_RE.sub(" ", data.replace("\xa0", " "))
        # Avoid leading space right at the start of a line.
        buf = self._target()
        if cleaned.startswith(" ") and (not buf or buf[-1].endswith(("\n", " "))):
            cleaned = cleaned.lstrip(" ")
        if cleaned:
            self._emit(cleaned)

    def result(self) -> str:
        # Flush any unclosed <a> tags so no text is silently dropped.
        while self._link_stack:
            _href, buf = self._link_stack.pop()
            self._emit("".join(buf))
        lines = [line.rstrip() for line in "".join(self._parts).splitlines()]
        body = _MULTI_NL_RE.sub("\n\n", "\n".join(lines)).strip("\n")
        title = _WS_RE.sub(" ", "".join(self._title_parts).replace("\xa0", " ")).strip()
        if title:
            first_line = body.splitlines()[0].lstrip("# ").strip() if body else ""
            if first_line.lower() != title.lower():
                body = f"# {title}\n\n{body}" if body else f"# {title}"
        return body


def strip_html(html_text: str) -> str:
    """Strip non-text HTML content (scripts, styles, SVGs, media, comments,
    presentation markup) and return clean readable text with headings and links."""
    extractor = _HTMLTextExtractor()
    extractor.feed(html_text)
    extractor.close()
    return extractor.result()


def fetch_url(url: str, timeout: int = 30) -> str:
    """Fetch a URL's body as text. HTML responses are stripped of non-text
    content (`strip_html`: scripts, styles, SVGs, media, presentation markup);
    all responses run `strip_data_uris` so embedded binaries never consume the
    character cap or prompt budget.

    Hardened against SSRF: http(s) only, internal/reserved addresses refused,
    redirects re-validated per hop, and the body capped at MAX_FETCH_BYTES.

    Text only: a response whose Content-Type is not text-like (a PDF, an
    image) or whose body looks binary is refused. A body declared UTF-16 or
    UTF-32 is exempt from the NUL test (such text is full of NULs) but not
    from the PDF one. Every failure, the read and the decode included,
    raises RuntimeError("could not fetch ...").
    """
    try:
        _guard_url(url)
        opener = urllib.request.build_opener(_GuardedRedirectHandler())
        req = urllib.request.Request(url, headers={"User-Agent": "sabnyx/0.1 (+knowledge vault)"})
        with opener.open(req, timeout=timeout) as resp:  # noqa: S310 — scheme guarded above
            media_type = resp.headers.get_content_type()
            if not _is_text_type(media_type):
                raise ValueError(f"not a text response ({media_type}); sources are text only")
            charset = resp.headers.get_content_charset() or "utf-8"
            # read at most MAX_FETCH_BYTES: bounded memory even if the server
            # lies about (or omits) Content-Length.
            raw = resp.read(MAX_FETCH_BYTES)
        # UTF-16 and UTF-32 text is full of NUL bytes: the NUL test would
        # refuse it. A PDF is refused whatever charset it is labelled with.
        wide = codecs.lookup(charset).name.startswith(("utf-16", "utf-32"))
        binary = raw.startswith(b"%PDF-") if wide else looks_binary(raw)
        if binary:
            raise ValueError(f"the {media_type} response body is binary; sources are text only")
        text = raw.decode(charset, errors="replace")
        if media_type in _HTML_TYPES:
            text = strip_html(text)
        return strip_data_uris(text)
    # OSError covers URLError, timeouts, DNS and a reset connection;
    # HTTPException a short read; LookupError a charset Python does not know.
    except (OSError, http.client.HTTPException, ValueError, LookupError) as e:
        raise RuntimeError(f"could not fetch {url}: {e}") from e


# @decision DEC-SRC-001: publish a raw source by hard-linking a complete
#   private temp file to its final name, retrying the next candidate name on
#   EEXIST.
# @rationale: an exists() check followed by a write is a check/write race, and
#   Path.write_text truncates whatever another process published in between.
#   CLI ingest does not hold the daemon's vault lock, so a lock-based fix would
#   have to add a second, nested lock to every capture path. os.link(2) instead
#   creates the name only if it is absent, atomically, across processes, and
#   the name appears with its bytes already complete — so a contender never
#   sees a partial file and mistakes it for a reusable capture. os.replace or
#   rename would silently overwrite; O_EXCL + write would expose a partial
#   file. Interruption limits: a crash can leave a hidden `.<slug>.*.tmp` in
#   sources/ (never a partial published name); a crash after the link and
#   before the ledger append leaves a complete artifact with no
#   `source.captured` event (no file-plus-ledger transaction is claimed).


def _source_candidates(base: str, digest: str, suffix: str) -> Iterator[Path]:
    """Every name a capture of this content may publish under, in order.

    The plain slug first, then content-hash suffixes widened 8 hex digits at a
    time (a short-hash collision with different content moves to a longer
    one), then, at full width, numeric serials as a defensive fallback (e.g.
    if a file was manually replaced).
    """
    yield SOURCES / f"{base}{suffix}"
    for width in range(8, len(digest) + 1, 8):
        yield SOURCES / f"{base}-{digest[:width]}{suffix}"
    serial = 2
    while True:
        yield SOURCES / f"{base}-{digest}-{serial}{suffix}"
        serial += 1


def _write_private_temp(directory: Path, stem: str, data: bytes) -> Path:
    """Write `data` to a fresh hidden file in `directory` and fsync it.

    The name is unique to this call (pid + random token, created O_EXCL), so
    nothing else ever writes to it and only this capture may delete it. Mode
    0o666 lets the kernel apply the umask, as a plain write would; a
    tempfile.mkstemp file would be 0600 (see fm.write_text_atomic).
    """
    tmp = directory / f".{stem}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view) :]
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise
    os.close(fd)
    return tmp


def _fsync_dir(directory: Path) -> None:
    """Best-effort durability for a new directory entry (as fm does)."""
    with contextlib.suppress(OSError):
        dfd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)


def capture(
    *,
    text: str,
    slug: str,
    actor: str,
    source_url: str | None = None,
    suffix: str = ".md",
    reuse_existing: bool = False,
) -> Path:
    """Write one immutable raw artifact to vault/sources/ and ledger it.

    Write-once per *content*: recapturing identical content raises
    FileExistsError unless ``reuse_existing`` is true, in which case the
    retained artifact is returned for re-extraction. A slug collision with
    DIFFERENT stored content (including provenance headers) gets a content-hash
    suffix instead of a refusal. Returns the path.

    Safe against concurrent captures in other processes (DEC-SRC-001): no
    capture ever truncates or replaces a published source, and every published
    source is complete. The `source.captured` event is appended only after this
    call published a new artifact; reuse appends nothing.
    """
    ensure_tree()
    cap = max_source_chars()
    if len(text) > cap:
        text = text[:cap]

    header = ""
    if source_url:
        header = f"<!-- source-url: {source_url} -->\n<!-- captured-by: {actor} -->\n\n"
    content = header + text
    data = content.encode("utf-8")

    base = slugify(slug)
    # Provenance is part of the stored artifact, so hash the complete bytes,
    # not only the raw text.
    digest = hashlib.sha256(data).hexdigest()
    tmp = _write_private_temp(SOURCES, base, data)
    try:
        for candidate in _source_candidates(base, digest, suffix):
            try:
                os.link(tmp, candidate)
            except FileExistsError:
                # Published names only ever appear complete (via link), so
                # these bytes are a whole artifact, never a half-written one.
                if candidate.read_bytes() != data:
                    continue
                if reuse_existing:
                    return candidate
                raise FileExistsError(
                    f"source already captured: {candidate.relative_to(DATA_ROOT)}"
                ) from None
            path = candidate
            break
    finally:
        # Only ever our own private temp: never a published name, so a failed
        # or interrupted capture cannot delete another writer's artifact.
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
    _fsync_dir(SOURCES)

    ledger.append_event(
        kind="source.captured",
        actor=actor,
        subject=str(path.relative_to(DATA_ROOT)),
        payload={
            "source_url": source_url,
            "chars": len(text),
            "words": len(text.split()),
        },
    )
    return path
