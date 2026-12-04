"""Lightweight readiness and provenance inspection for `.research/design_brief.md`."""

from __future__ import annotations

from functools import lru_cache
import hashlib
import html
import json
import re
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker
import yaml


APPROVED_BRIEF_STATUSES = frozenset({"reviewed", "confirmed", "locked"})
_FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---(?:\r?\n|\Z)", re.S)
_TODO_TOKEN_RE = re.compile(r"^_?TODO(?:\s*:[^_|\n]*)?_?$", re.I)


def format_yaml_error(exc: Exception) -> str:
    """Return a sanitized YAML error summary without source line snippets or tags."""
    mark = getattr(exc, "problem_mark", None)
    if mark is not None:
        return (
            f"YAML parse error ({type(exc).__name__} at "
            f"line {mark.line + 1}, column {mark.column + 1})"
        )
    return f"YAML parse error ({type(exc).__name__})"


def _extract_frontmatter_and_body(text: str) -> tuple[dict[str, Any], str, str | None]:
    match = _FRONTMATTER_RE.match(text)
    if not match:
        return {}, text, "missing YAML frontmatter"
    raw_yaml = match.group(1)
    body = text[match.end():]
    try:
        loaded = yaml.safe_load(raw_yaml)
    except yaml.YAMLError as exc:
        return {}, body, f"malformed YAML frontmatter: {format_yaml_error(exc)}"
    if not isinstance(loaded, dict):
        return {}, body, "YAML frontmatter must be a mapping"
    return loaded, body, None


_ASCII_PUNCTUATION = frozenset("!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~")
_CM_WS = frozenset(" \t\n\r\x0b\x0c")
_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u2028-\u202f\u2060\ufeff]")
_HTML_ENTITY_RE = re.compile(r"&(?:#[0-9]{1,7}|#[xX][0-9A-Fa-f]{1,6}|[A-Za-z][A-Za-z0-9]{1,31});")
_AUTOLINK_RE = re.compile(
    r"<(?:[A-Za-z][A-Za-z0-9+.-]{1,31}:[^\x00-\x20<>]*|[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*)>"
)


def _scan_link_destination(text: str, pos: int) -> int | None:
    """Scan a CommonMark section 6.3/4.7 link destination starting at ``pos``."""
    n = len(text)
    if pos >= n:
        return None
    i = pos
    if text[i] == "<":
        i += 1
        while i < n:
            ch = text[i]
            if ch == "\\":
                if i + 1 < n and text[i + 1] in _ASCII_PUNCTUATION:
                    i += 2
                elif i + 1 >= n or text[i + 1] == "\n":
                    return None
                else:
                    i += 1
            elif ch in ("<", "\n"):
                return None
            elif ch == ">":
                return i + 1
            else:
                i += 1
        return None
    paren_depth = 0
    while i < n:
        ch = text[i]
        if ch == "\\":
            if i + 1 < n and text[i + 1] in _ASCII_PUNCTUATION:
                i += 2
            else:
                i += 1
        elif ch == "(":
            paren_depth += 1
            if paren_depth > 32:
                return None
            i += 1
        elif ch == ")":
            if paren_depth == 0:
                break
            paren_depth -= 1
            i += 1
        elif ch in _CM_WS or ord(ch) < 0x20 or ord(ch) == 0x7F:
            break
        else:
            i += 1
    if i == pos or paren_depth != 0:
        return None
    return i


def _match_inline_link_tail(text: str, paren_pos: int) -> int | None:
    """Match a CommonMark ``(destination [title])`` inline link tail starting at ``(``."""
    n = len(text)
    if paren_pos >= n or text[paren_pos] != "(":
        return None
    i = paren_pos + 1
    while i < n and text[i] in _CM_WS:
        i += 1
    if i < n and text[i] == ")":
        return i + 1
    dest_end = _scan_link_destination(text, i)
    if dest_end is None:
        return None
    i = dest_end
    ws_start = i
    while i < n and text[i] in _CM_WS:
        i += 1
    if i < n and i > ws_start and text[i] in ('"', "'", "("):
        opener = text[i]
        closer = ")" if opener == "(" else opener
        i += 1
        while i < n:
            ch = text[i]
            if ch == "\\":
                if i + 1 >= n:
                    return None
                i += 2
                continue
            if opener == "(" and ch == "(":
                return None
            if ch == closer:
                i += 1
                break
            i += 1
        else:
            return None
        while i < n and text[i] in _CM_WS:
            i += 1
    if i < n and text[i] == ")":
        return i + 1
    return None


def _match_ref_label_tail(text: str, bracket_pos: int) -> int | None:
    """Match a CommonMark ``[]`` collapsed or ``[label]`` full reference-link suffix."""
    n = len(text)
    if bracket_pos >= n or text[bracket_pos] != "[":
        return None
    if bracket_pos + 1 < n and text[bracket_pos + 1] == "]":
        return bracket_pos + 2
    i = bracket_pos + 1
    has_non_ws = False
    chars = 0
    while i < n:
        ch = text[i]
        if ch == "\\":
            if i + 1 >= n:
                return None
            if text[i + 1] not in _CM_WS:
                has_non_ws = True
            chars += 2
            i += 2
        elif ch == "[":
            return None
        elif ch == "]":
            return (i + 1) if has_non_ws else None
        else:
            if ch not in _CM_WS:
                has_non_ws = True
            chars += 1
            i += 1
        if chars > 999:
            return None
    return None


def _match_html_tag_or_autolink(text: str, pos: int) -> int | None:
    """Match a CommonMark autolink or HTML open/close tag starting at ``<`` (excluding comments)."""
    n = len(text)
    if pos >= n or text[pos] != "<" or text.startswith("<!--", pos):
        return None
    auto = re.match(
        r"<(?:[A-Za-z][A-Za-z0-9+.-]{1,31}:[^\x00-\x20<>]*|[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*)>",
        text[pos:],
    )
    if auto:
        return pos + len(auto.group(0))
    if pos + 1 >= n:
        return None
    if text[pos + 1] == "?":
        pm = re.match(r"<\?[\s\S]*?\?>", text[pos:])
        return (pos + len(pm.group(0))) if pm else None
    if text[pos + 1] == "!":
        cm_or_dm = re.match(r"<!\[CDATA\[[\s\S]*?\]\]>|<!(?:[A-Za-z][A-Za-z0-9-]*(?:[ \t\n\r]+[\s\S]*?)?|--)?>", text[pos:])
        if cm_or_dm:
            return pos + len(cm_or_dm.group(0))
        dm = re.match(r"<![A-Za-z][\s\S]*?>", text[pos:])
        return (pos + len(dm.group(0))) if dm else None
    if text[pos + 1] == "/":
        cm = re.match(r"</[A-Za-z][A-Za-z0-9-]*[ \t\n\r]*>", text[pos:])
        return (pos + len(cm.group(0))) if cm else None
    nm = re.match(r"<[A-Za-z][A-Za-z0-9-]*", text[pos:])
    if not nm:
        return None
    i = pos + len(nm.group(0))
    while i < n:
        ws = i
        while i < n and text[i] in (" ", "\t", "\n", "\r"):
            i += 1
        if i < n and text[i] == ">":
            return i + 1
        if i + 1 < n and text[i : i + 2] == "/>":
            return i + 2
        if i == ws or i >= n:
            return None
        # Attribute name: [A-Za-z_:][A-Za-z0-9_.:-]*
        if not (text[i].isalpha() or text[i] in "_:"):
            return None
        i += 1
        while i < n and (text[i].isalnum() or text[i] in "_.:-"):
            i += 1
        j = i
        while j < n and text[j] in (" ", "\t", "\n", "\r"):
            j += 1
        if j < n and text[j] == "=":
            j += 1
            while j < n and text[j] in (" ", "\t", "\n", "\r"):
                j += 1
            if j >= n:
                return None
            if text[j] in ('"', "'"):
                q = text[j]
                j += 1
                while j < n and text[j] != q:
                    j += 1
                if j >= n:
                    return None
                i = j + 1
            else:
                v_start = j
                while j < n and text[j] not in (" ", "\t", "\n", "\r", '"', "'", "=", "<", ">", "`"):
                    j += 1
                if j == v_start:
                    return None
                i = j
    return None


def _normalize_ref_label(raw: str) -> str:
    return " ".join(raw.split()).casefold()


def _is_valid_ref_label_inner(raw: str) -> bool:
    if not raw or len(raw) > 999:
        return False
    has_non_ws = False
    j = 0
    while j < len(raw):
        c = raw[j]
        if c == "\\":
            if j + 1 >= len(raw):
                return False
            if raw[j + 1] not in _CM_WS:
                has_non_ws = True
            j += 2
        elif c in ("[", "]"):
            return False
        else:
            if c not in _CM_WS:
                has_non_ws = True
            j += 1
    return has_non_ws


def _render_markdown_inline_visible(
    text: str,
    *,
    defined_refs: frozenset[str] = frozenset(),
) -> str:
    """Strip inline HTML comments/tags, defined link targets, and unescape entities while preserving code spans."""
    out: list[str] = []
    bracket_stack: list[tuple[int, int]] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n and text[i + 1] in _ASCII_PUNCTUATION:
            out.append(text[i + 1])
            i += 2
            continue
        if ch == "`":
            j = i
            while j < n and text[j] == "`":
                j += 1
            tick_len = j - i
            k = j
            found_close = -1
            while k < n:
                if text[k] == "`":
                    m = k
                    while m < n and text[m] == "`":
                        m += 1
                    if (m - k) == tick_len:
                        found_close = m
                        break
                    k = m
                else:
                    k += 1
            if found_close != -1:
                out.append(text[i:found_close])
                i = found_close
            else:
                out.append(text[i:j])
                i = j
            continue
        if ch == "[":
            bracket_stack.append((len(out), i + 1))
            out.append(ch)
            i += 1
            continue
        if ch == "]":
            if bracket_stack:
                open_idx, raw_inner_start = bracket_stack.pop()
                if i + 1 < n and text[i + 1] == "(":
                    link_end = _match_inline_link_tail(text, i + 1)
                    if link_end is not None:
                        out[open_idx] = ""
                        if open_idx > 0 and out[open_idx - 1] == "!":
                            out[open_idx - 1] = ""
                        i = link_end
                        continue
                elif i + 1 < n and text[i + 1] == "[":
                    r_end = _match_ref_label_tail(text, i + 1)
                    if r_end is not None:
                        raw_ref = text[i + 2 : r_end - 1]
                        lookup = raw_ref if raw_ref.strip() else text[raw_inner_start:i]
                        if _normalize_ref_label(lookup) in defined_refs:
                            out[open_idx] = ""
                            if open_idx > 0 and out[open_idx - 1] == "!":
                                out[open_idx - 1] = ""
                            i = r_end
                            continue
                else:
                    shortcut_raw = text[raw_inner_start:i]
                    if (
                        _is_valid_ref_label_inner(shortcut_raw)
                        and _normalize_ref_label(shortcut_raw) in defined_refs
                    ):
                        out[open_idx] = ""
                        if open_idx > 0 and out[open_idx - 1] == "!":
                            out[open_idx - 1] = ""
                        i += 1
                        continue
            out.append(ch)
            i += 1
            continue
        if text.startswith("<!--", i):
            cm = re.match(r"<!--(?:-?>|[\s\S]*?-->)", text[i:])
            if cm:
                i += len(cm.group(0))
                continue
        if ch == "<":
            m_raw = re.match(r"<(style|script)(?=[ \t\r\n>/]|$)", text[i:], re.I)
            if m_raw:
                tag_name = m_raw.group(1)
                close_m = re.search(rf"</{tag_name}\s*>", text[i + len(m_raw.group(0)) :], re.I)
                if close_m:
                    i += len(m_raw.group(0)) + close_m.end()
                    continue
                tag_end = _match_html_tag_or_autolink(text, i)
                if tag_end is not None:
                    i = tag_end
                    continue
            m_auto = _AUTOLINK_RE.match(text[i:])
            if m_auto:
                out.append(m_auto.group(0))
                i += len(m_auto.group(0))
                continue
            tag_end = _match_html_tag_or_autolink(text, i)
            if tag_end is not None:
                i = tag_end
                continue
        if ch == "&":
            em = _HTML_ENTITY_RE.match(text[i:])
            if em:
                out.append(html.unescape(em.group(0)))
                i += len(em.group(0))
                continue
        out.append(ch)
        i += 1
    return _ZERO_WIDTH_RE.sub("", "".join(out))


def _strip_inline_comments_preserving_code(text: str) -> str:
    """Strip inline HTML comments while honoring escapes, code spans, inline links, autolinks, and tags."""
    out: list[str] = []
    i = 0
    n = len(text)
    open_brackets = 0
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n and text[i + 1] in _ASCII_PUNCTUATION:
            out.append(text[i : i + 2])
            i += 2
            continue
        if ch == "`":
            j = i
            while j < n and text[j] == "`":
                j += 1
            tick_len = j - i
            k = j
            found_close = -1
            while k < n:
                if text[k] == "`":
                    m = k
                    while m < n and text[m] == "`":
                        m += 1
                    if (m - k) == tick_len:
                        found_close = m
                        break
                    k = m
                else:
                    k += 1
            if found_close != -1:
                out.append(text[i:found_close])
                i = found_close
            else:
                out.append(text[i:j])
                i = j
            continue
        if ch == "[":
            open_brackets += 1
            out.append(ch)
            i += 1
            continue
        if ch == "]":
            if open_brackets > 0:
                open_brackets -= 1
                if i + 1 < n and text[i + 1] == "(":
                    link_end = _match_inline_link_tail(text, i + 1)
                    if link_end is not None:
                        out.append(text[i:link_end])
                        i = link_end
                        continue
            out.append(ch)
            i += 1
            continue
        if text.startswith("<!--", i):
            cm = re.match(r"<!--(?:-?>|[\s\S]*?-->)", text[i:])
            if cm:
                i += len(cm.group(0))
                continue
        if ch == "<":
            tag_end = _match_html_tag_or_autolink(text, i)
            if tag_end is not None:
                out.append(text[i:tag_end])
                i = tag_end
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def _match_link_def_at(text: str, pos: int) -> int | None:
    """Match one CommonMark section 4.7 link reference definition at ``pos``."""
    n = len(text)
    i = pos
    spaces = 0
    while i < n and text[i] == " " and spaces < 3:
        i += 1
        spaces += 1
    if i >= n or text[i] != "[":
        return None
    i += 1
    has_non_ws = False
    label_chars = 0
    while i < n:
        ch = text[i]
        if ch == "\\":
            if i + 1 >= n:
                return None
            if text[i + 1] not in _CM_WS:
                has_non_ws = True
            label_chars += 2
            i += 2
        elif ch == "[":
            return None
        elif ch == "]":
            break
        else:
            if ch not in _CM_WS:
                has_non_ws = True
            label_chars += 1
            i += 1
        if label_chars > 999:
            return None
    if i >= n or text[i] != "]" or not has_non_ws:
        return None
    i += 1
    if i >= n or text[i] != ":":
        return None
    i += 1
    newlines = 0
    while i < n and text[i] in (" ", "\t", "\n"):
        if text[i] == "\n":
            newlines += 1
            if newlines > 1:
                return None
        i += 1
    dest_end = _scan_link_destination(text, i)
    if dest_end is None:
        return None
    i = dest_end

    def _scan_line_end(p: int) -> tuple[bool, int]:
        q = p
        while q < n and text[q] in (" ", "\t"):
            q += 1
        if q == n:
            return True, q
        if text[q] == "\n":
            return True, q + 1
        return False, p

    dest_end_ok, dest_commit = _scan_line_end(i)
    ws_start = i
    nl_sep = 0
    while i < n and text[i] in (" ", "\t", "\n"):
        if text[i] == "\n":
            nl_sep += 1
            if nl_sep > 1:
                break
        i += 1
    has_ws_before_title = i > ws_start and nl_sep <= 1
    if has_ws_before_title and i < n and text[i] in ('"', "'", "("):
        opener = text[i]
        closer = ")" if opener == "(" else opener
        j = i + 1
        blank_check = False
        title_ok = False
        while j < n:
            ch = text[j]
            if ch == "\\":
                j += 2 if j + 1 < n else 1
                continue
            if ch == "\n":
                k = j + 1
                while k < n and text[k] in (" ", "\t"):
                    k += 1
                if k == n or text[k] == "\n":
                    blank_check = True
                    break
                j += 1
                continue
            if opener == "(" and ch == "(":
                break
            if ch == closer:
                j += 1
                title_ok = True
                break
            j += 1
        if title_ok and not blank_check:
            t_end_ok, t_commit = _scan_line_end(j)
            if t_end_ok:
                return t_commit
    return dest_commit if dest_end_ok else None


def _extract_leading_link_def_labels(text: str) -> tuple[str, list[str]]:
    labels: list[str] = []
    pos = 0
    while pos < len(text):
        nxt = _match_link_def_at(text, pos)
        if nxt is None or nxt <= pos:
            break
        slice_def = text[pos:nxt]
        l_start = slice_def.find("[")
        if l_start != -1:
            j = l_start + 1
            while j < len(slice_def):
                if slice_def[j] == "\\":
                    j += 2
                    continue
                if slice_def[j] == "]":
                    labels.append(_normalize_ref_label(slice_def[l_start + 1 : j]))
                    break
                j += 1
        pos = nxt
    return text[pos:], labels


def _strip_leading_link_defs(text: str) -> str:
    return _extract_leading_link_def_labels(text)[0]


def _strip_html_comments(text: str) -> str:
    return _strip_inline_comments_preserving_code(text)


def _leading_indent_cols_with_rest(line: str, start_col: int = 0) -> tuple[int, str]:
    col = start_col
    pos = 0
    while pos < len(line):
        ch = line[pos]
        if ch == " ":
            col += 1
        elif ch == "\t":
            col += 4 - (col % 4)
        else:
            break
        pos += 1
    return col, line[pos:]


def _leading_indent_cols(line: str) -> int:
    return _leading_indent_cols_with_rest(line, 0)[0]


def _is_setext_underline(stripped: str) -> bool:
    return bool(re.fullmatch(r"(?:=+|-+)[ \t]*", stripped))


def _match_list_prefix(
    rest: str, marker_col: int, *, can_interrupt_paragraph: bool
) -> tuple[int, bool, int, str] | None:
    """Match a CommonMark bullet or ordered list marker -> (content_col, is_empty, next_col, payload)."""
    bm = re.match(r"^([-+*])(?=[ \t]|$)(.*)$", rest)
    om = None if bm else re.match(r"^(\d{1,9})([.)])(?=[ \t]|$)(.*)$", rest)
    if bm:
        marker, tail, is_ord, ord_num = bm.group(1), bm.group(2), False, 1
    elif om:
        marker, tail, is_ord, ord_num = om.group(1) + om.group(2), om.group(3), True, int(om.group(1))
    else:
        return None
    if not can_interrupt_paragraph:
        if not tail.strip():
            return None
        if is_ord and ord_num != 1:
            return None
    marker_end = marker_col + len(marker)
    if not tail.strip():
        return (marker_end + 1, True, marker_end + 1, "")
    next_col, payload = _leading_indent_cols_with_rest(tail, marker_end)
    spaces_after = next_col - marker_end
    content_col = (marker_end + 1) if spaces_after >= 5 else next_col
    return (content_col, False, next_col, payload)


def _consume_bq_marker(after_ws: str, marker_col: int) -> tuple[int, str]:
    col = marker_col + 1
    rest = after_ws[1:]
    if rest.startswith(" "):
        return col + 1, rest[1:]
    if rest.startswith("\t"):
        rem = (4 - (col % 4)) - 1
        return col + 1, (" " * rem) + rest[1:]
    return col, rest


def _match_containers(
    line: str, containers: list[tuple[str, int, bool]]
) -> tuple[int, int, str]:
    col = 0
    rest = line
    matched = 0
    for kind, c_col, _emp in containers:
        ncol, nrest = _leading_indent_cols_with_rest(rest, col)
        if kind == "bq":
            if ncol - col <= 3 and nrest.startswith(">"):
                col, rest = _consume_bq_marker(nrest, ncol)
                matched += 1
            else:
                break
        else:
            if nrest == "":
                matched += 1
                col = c_col
                rest = ""
                continue
            if ncol >= c_col:
                col = c_col
                rest = (" " * (ncol - c_col)) + nrest
                matched += 1
            else:
                break
    return matched, col, rest


def _strip_fenced_blocks(text: str, *, drop_headings: bool = False) -> str:
    """Strip CommonMark fenced/indented code blocks, Type-1 HTML blocks, comments, and unused link defs."""
    raw_items: list[tuple[bool, str, str]] = []
    defined_refs: set[str] = set()
    para_buf: list[str] = []
    para_prefix = ""

    def flush_para() -> None:
        nonlocal para_buf, para_prefix
        if not para_buf:
            return
        joined, def_labels = _extract_leading_link_def_labels("\n".join(para_buf))
        defined_refs.update(def_labels)
        if joined.strip():
            raw_items.append((True, para_prefix, joined))
        para_buf = []
        para_prefix = ""

    containers: list[tuple[str, int, bool]] = []
    fence_state: tuple[str, int, int] | None = None
    comment_depth: int | None = None
    raw_html_state: tuple[str, int] | None = None
    in_indented_code = False
    indented_code_depth = 0
    paragraph_open = False
    had_blank = False

    for raw_line in re.split(r"\r\n|\r|\n", text):
        matched_depth, rem_col, rem_text = _match_containers(raw_line, containers)
        total_col, after_ws = _leading_indent_cols_with_rest(rem_text, rem_col)
        is_rem_blank = after_ws == ""

        if fence_state is not None:
            f_char, f_len, f_depth = fence_state
            if matched_depth < f_depth:
                fence_state = None
                containers = containers[:matched_depth]
                paragraph_open = False
            else:
                if is_rem_blank:
                    continue
                if total_col - rem_col <= 3 and re.match(
                    rf"^{re.escape(f_char)}{{{f_len},}}[ \t]*$", after_ws
                ):
                    fence_state = None
                    paragraph_open = False
                    had_blank = False
                continue

        if comment_depth is not None:
            if matched_depth < comment_depth:
                comment_depth = None
                containers = containers[:matched_depth]
                paragraph_open = False
            else:
                if "-->" in rem_text:
                    comment_depth = None
                    c_end = rem_text.find("-->") + 3
                    tail_after = rem_text[c_end:].lstrip(" \t")
                    if tail_after.strip():
                        has_list = any(c[0] == "list" for c in containers)
                        has_bq = any(c[0] == "bq" for c in containers)
                        pfx = "- " if has_list else ("> " if has_bq else "")
                        raw_items.append((True, pfx, tail_after))
                paragraph_open = False
                had_blank = False
                continue

        if raw_html_state is not None:
            r_tag, r_depth = raw_html_state
            if matched_depth < r_depth:
                raw_html_state = None
                containers = containers[:matched_depth]
                paragraph_open = False
            else:
                close_m = re.search(rf"</{r_tag}\s*>", rem_text, re.I)
                if close_m:
                    raw_html_state = None
                    tail_after = rem_text[close_m.end() :].lstrip(" \t")
                    if tail_after.strip():
                        has_list = any(c[0] == "list" for c in containers)
                        has_bq = any(c[0] == "bq" for c in containers)
                        pfx = "- " if has_list else ("> " if has_bq else "")
                        raw_items.append((True, pfx, tail_after))
                paragraph_open = False
                had_blank = False
                continue

        if in_indented_code:
            if matched_depth >= indented_code_depth:
                if is_rem_blank:
                    raw_items.append((False, "", ""))
                    continue
                _, ic_col, ic_rest = _match_containers(raw_line, containers[:indented_code_depth])
                ic_total, ic_after = _leading_indent_cols_with_rest(ic_rest, ic_col)
                if ic_after == "" or ic_total - ic_col >= 4:
                    continue
            in_indented_code = False
            containers = containers[:matched_depth]
            paragraph_open = False

        if is_rem_blank:
            flush_para()
            containers = containers[:matched_depth]
            if containers and containers[-1][0] == "list" and containers[-1][2]:
                containers.pop()
            paragraph_open = False
            had_blank = True
            raw_items.append((False, "", ""))
            continue

        if had_blank or not paragraph_open:
            flush_para()
            containers = containers[:matched_depth]
        elif matched_depth < len(containers):
            rel_d = total_col - rem_col
            unmatched_bq_count = sum(1 for c in containers[matched_depth:] if c[0] == "bq")
            interrupts = rel_d >= 4 and unmatched_bq_count >= 2
            if rel_d <= 3:
                fm = re.match(r"^(`{3,}|~{3,})(.*)$", after_ws)
                if fm and not (fm.group(1)[0] == "`" and "`" in fm.group(2)):
                    interrupts = True
                elif (
                    after_ws.startswith(">")
                    or after_ws.startswith("<!--")
                    or bool(re.match(r"^<(?:style|script)(?=[ \t>/]|$)", after_ws, re.I))
                ):
                    interrupts = True
                elif _is_hr_line(after_ws) or re.match(r"^#{1,6}(?:[ \t]|$)", after_ws):
                    interrupts = True
                else:
                    unmatched_kind = containers[matched_depth][0]
                    can_int = unmatched_kind == "list"
                    if _match_list_prefix(after_ws, total_col, can_interrupt_paragraph=can_int) is not None:
                        interrupts = True
            if interrupts:
                flush_para()
                containers = containers[:matched_depth]
                paragraph_open = False
            else:
                para_buf.append(after_ws)
                had_blank = False
                continue

        cur_base = rem_col
        cur_col = total_col
        cur_rest = after_ws
        opened_new_container = False

        while True:
            rel_col = cur_col - cur_base
            if not paragraph_open and rel_col >= 4:
                flush_para()
                in_indented_code = True
                indented_code_depth = len(containers)
                had_blank = False
                break
            if rel_col <= 3:
                if paragraph_open and not opened_new_container and _is_setext_underline(cur_rest):
                    if drop_headings:
                        _joined, def_labels = _extract_leading_link_def_labels("\n".join(para_buf))
                        defined_refs.update(def_labels)
                        para_buf = []
                        para_prefix = ""
                    else:
                        flush_para()
                        raw_items.append((False, "", raw_line))
                    paragraph_open = False
                    had_blank = False
                    break
                if cur_rest.startswith(">"):
                    flush_para()
                    if containers and containers[-1][0] == "list":
                        containers[-1] = ("list", containers[-1][1], False)
                    containers.append(("bq", 0, False))
                    paragraph_open = False
                    had_blank = False
                    opened_new_container = True
                    n_base, n_rest = _consume_bq_marker(cur_rest, cur_col)
                    if not n_rest.strip():
                        raw_items.append((False, "", ""))
                        break
                    cur_base = n_base
                    cur_col, cur_rest = _leading_indent_cols_with_rest(n_rest, cur_base)
                    continue
                if cur_rest.startswith("<!--"):
                    c_idx = cur_rest.find("-->")
                    if c_idx == -1:
                        flush_para()
                        if containers and containers[-1][0] == "list":
                            containers[-1] = ("list", containers[-1][1], False)
                        paragraph_open = False
                        had_blank = False
                        comment_depth = len(containers)
                        break
                    tail_after = cur_rest[c_idx + 3 :]
                    flush_para()
                    if containers and containers[-1][0] == "list":
                        containers[-1] = ("list", containers[-1][1], False)
                    paragraph_open = False
                    had_blank = False
                    if tail_after.strip():
                        has_list = any(c[0] == "list" for c in containers)
                        has_bq = any(c[0] == "bq" for c in containers)
                        pfx = "- " if has_list else ("> " if has_bq else "")
                        raw_items.append((True, pfx, tail_after.lstrip(" \t")))
                    break
                rhm = re.match(r"^<(style|script)(?=[ \t>/]|$)", cur_rest, re.I)
                if rhm:
                    r_tag = rhm.group(1).lower()
                    close_m = re.search(rf"</{r_tag}\s*>", cur_rest[len(rhm.group(0)) :], re.I)
                    if close_m is None:
                        flush_para()
                        if containers and containers[-1][0] == "list":
                            containers[-1] = ("list", containers[-1][1], False)
                        paragraph_open = False
                        had_blank = False
                        raw_html_state = (r_tag, len(containers))
                        break
                    tail_after = cur_rest[len(rhm.group(0)) + close_m.end() :]
                    flush_para()
                    if containers and containers[-1][0] == "list":
                        containers[-1] = ("list", containers[-1][1], False)
                    paragraph_open = False
                    had_blank = False
                    if tail_after.strip():
                        has_list = any(c[0] == "list" for c in containers)
                        has_bq = any(c[0] == "bq" for c in containers)
                        pfx = "- " if has_list else ("> " if has_bq else "")
                        raw_items.append((True, pfx, tail_after.lstrip(" \t")))
                    break
                fm = re.match(r"^(`{3,}|~{3,})(.*)$", cur_rest)
                if fm and not (fm.group(1)[0] == "`" and "`" in fm.group(2)):
                    flush_para()
                    if containers and containers[-1][0] == "list":
                        containers[-1] = ("list", containers[-1][1], False)
                    fence_state = (fm.group(1)[0], len(fm.group(1)), len(containers))
                    paragraph_open = False
                    had_blank = False
                    break
                if _is_hr_line(cur_rest):
                    flush_para()
                    if containers and containers[-1][0] == "list":
                        containers[-1] = ("list", containers[-1][1], False)
                    paragraph_open = False
                    had_blank = False
                    raw_items.append((False, "", "- " + cur_rest if containers else raw_line))
                    break
                if re.match(r"^#{1,6}(?:[ \t]|$)", cur_rest):
                    flush_para()
                    if containers and containers[-1][0] == "list":
                        containers[-1] = ("list", containers[-1][1], False)
                    paragraph_open = False
                    had_blank = False
                    if drop_headings:
                        if not containers and re.match(r"^##[ \t]+\d+\.(?:[ \t]|$)", cur_rest):
                            raw_items.append((True, "", raw_line))
                    else:
                        has_list = any(c[0] == "list" for c in containers)
                        has_bq = any(c[0] == "bq" for c in containers)
                        pfx = "- " if has_list else ("> " if has_bq else "")
                        raw_items.append((True, pfx, cur_rest if pfx else raw_line))
                    break
                lm = _match_list_prefix(cur_rest, cur_col, can_interrupt_paragraph=(not paragraph_open))
                if lm is not None:
                    flush_para()
                    if containers and containers[-1][0] == "list":
                        containers[-1] = ("list", containers[-1][1], False)
                    c_col, is_emp, next_col, payload = lm
                    containers.append(("list", c_col, is_emp))
                    paragraph_open = False
                    had_blank = False
                    opened_new_container = True
                    if is_emp:
                        break
                    cur_base = c_col
                    cur_col = next_col
                    cur_rest = payload
                    continue

            if containers and containers[-1][0] == "list":
                containers[-1] = ("list", containers[-1][1], False)
            has_list = any(c[0] == "list" for c in containers)
            has_bq = any(c[0] == "bq" for c in containers)
            if not paragraph_open:
                para_prefix = "- " if has_list else ("> " if has_bq else "")
            paragraph_open = True
            had_blank = False
            para_buf.append(cur_rest if (has_list or has_bq) else raw_line)
            break

    flush_para()
    frozen_refs = frozenset(defined_refs)
    kept: list[str] = []
    for should_render, pfx, raw_chunk in raw_items:
        if not should_render:
            kept.append(raw_chunk)
            continue
        rendered = _render_markdown_inline_visible(raw_chunk, defined_refs=frozen_refs)
        if not rendered.strip():
            continue
        for idx, pline in enumerate(rendered.split("\n")):
            kept.append((pfx if idx == 0 else "") + pline)
    return "\n".join(kept)


def _is_hr_line(stripped: str) -> bool:
    return bool(re.fullmatch(r"(?:[-*_]\s*){3,}", stripped))


def _extract_sharpened_rq_lines(body: str) -> list[str]:
    cleaned_body = _strip_fenced_blocks(body)
    section_match = re.search(
        r"^ {0,3}##[ \t]+1\.(?:[ \t]|\Z).*?(?=^ {0,3}##[ \t]+\d+\.|\Z)",
        cleaned_body,
        re.M | re.S,
    )
    if not section_match:
        return []
    section_lines = section_match.group(0).splitlines()
    captured: list[str] = []
    collecting = False
    for line in section_lines:
        stripped = line.strip()
        if not collecting:
            header_match = re.match(
                r"^\*\*(?:Sharpened RQ|Research Question|Central Theorem|Central Thesis)\*\*\s*(?:\([^)]*\))?\s*:?(.*)$",
                stripped,
                re.I,
            )
            if header_match:
                inline_val = header_match.group(1).strip()
                if inline_val and not _is_hr_line(inline_val):
                    captured.append(inline_val)
                collecting = True
            continue
        if re.match(r"^ {0,3}#{1,6}[ \t]", line) or re.match(
            r"^\*\*[^*]+\*\*\s*(?:\([^)]*(?:\)\s*:|$)|:)", stripped
        ):
            break
        if _is_hr_line(stripped):
            continue
        if stripped:
            captured.append(stripped)
    return captured


def _extract_sharpened_rq(body: str) -> str:
    return " ".join(_extract_sharpened_rq_lines(body)).strip()


def _is_not_applicable(text: str) -> bool:
    cleaned = text.strip()
    match = re.match(r"^not[-_\s]?applicable\s*:\s*(.+)$", cleaned, re.I)
    if not match:
        return False
    raw_reason = re.sub(r"^(?:>\s*)+", "", match.group(1).strip())
    if re.search(r"<[^<>]{1,80}>|\[[^\[\]]{1,80}\]|\{[^\{\}]{1,80}\}|\.{3,}", raw_reason):
        return False
    reason = re.sub(r"^[*_`~\s]+|[*_`~\s]+$", "", raw_reason).strip()
    if len(reason) < 5 or not re.search(r"[^\W_]", reason, re.UNICODE):
        return False
    if re.search(r"(?:^|[^A-Za-z0-9])(?:TODO|TBD|FIXME|XXX|PENDING)(?:$|[^A-Za-z0-9])", reason, re.I):
        return False
    if re.fullmatch(
        r"(?:N/?A|PENDING|NONE|UNKNOWN|REASON|PLACEHOLDER|SUBSTANTIVE\s+REASON|EXPLAIN\s+WHY|FILL\s+IN)",
        reason,
        re.I,
    ):
        return False
    if re.match(r"^(?:N/?A|PENDING)\b", reason, re.I):
        return False
    return not bool(_TODO_TOKEN_RE.match(reason))


def _strip_emphasis_for_tokens(text: str) -> str:
    """Strip inline ``*`` emphasis markers outside escapes and code spans so split tokens like T**OD**O unify."""
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n and text[i + 1] in _ASCII_PUNCTUATION:
            out.append(text[i : i + 2])
            i += 2
            continue
        if ch == "`":
            j = i
            while j < n and text[j] == "`":
                j += 1
            tick_len = j - i
            k = j
            found_close = -1
            while k < n:
                if text[k] == "`":
                    m = k
                    while m < n and text[m] == "`":
                        m += 1
                    if (m - k) == tick_len:
                        found_close = m
                        break
                    k = m
                else:
                    k += 1
            if found_close != -1:
                inner = text[j : found_close - tick_len].replace("\n", " ")
                if len(inner) >= 2 and inner[0] == " " and inner[-1] == " " and inner.strip(" "):
                    inner = inner[1:-1]
                out.append(inner)
                i = found_close
            else:
                out.append(text[i:j])
                i = j
            continue
        if ch == "*":
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _is_unresolved_line(line: str) -> bool:
    cleaned = line.strip()
    if not cleaned or _is_hr_line(cleaned):
        return True
    unquoted = re.sub(r"^(?:>\s*)+", "", cleaned).strip()
    if not unquoted or _is_hr_line(unquoted):
        return True
    stripped_item = re.sub(r"^(?:[-*+]|\d+[.)])\s+(?:\[[ xX]?\]\s+)?", "", unquoted)
    core = _strip_emphasis_for_tokens(re.sub(r"^[>*_`~\s]+|[>*_`~\s]+$", "", stripped_item).strip()).strip()
    if not core or _is_hr_line(core) or not re.search(r"[^\W_]", core, re.UNICODE):
        return True
    if _is_not_applicable(core):
        return False
    if re.match(r"^not[-_\s]?applicable\b", core, re.I):
        return True
    unwrapped = re.sub(r"^[\[<_*\s]+|[\]>_*\s]+$", "", core).strip()
    return (
        bool(_TODO_TOKEN_RE.match(core))
        or bool(_TODO_TOKEN_RE.match(unwrapped))
        or bool(re.match(r"^(?:[\[<]+\s*)?TODO(?:\b|:|\s|[\]>]|$)", core, re.I))
    )


def _is_unresolved_marker(value: str) -> bool:
    lines = _render_markdown_inline_visible(value).splitlines()
    return not lines or all(_is_unresolved_line(line) for line in lines)


def _count_todo_items(body: str) -> int:
    return sum(len(v) for v in _count_todo_items_by_section(body).values())


def _split_unmasked_pipe_cells(row: str) -> tuple[bool, list[str]]:
    """Split a GFM table row on unescaped top-level pipes outside balanced code spans."""
    cells: list[str] = []
    cur: list[str] = []
    i = 0
    n = len(row)
    found_pipe = False
    started_delim = False
    ended_delim = False
    while i < n:
        ch = row[i]
        if ch == "\\":
            ended_delim = False
            if i + 1 < n:
                cur.append(row[i : i + 2])
                i += 2
            else:
                cur.append(ch)
                i += 1
            continue
        if ch == "`":
            ended_delim = False
            j = i
            while j < n and row[j] == "`":
                j += 1
            tlen = j - i
            k = j
            found_close = -1
            while k < n:
                if row[k] == "`":
                    m = k
                    while m < n and row[m] == "`":
                        m += 1
                    if (m - k) == tlen:
                        found_close = m
                        break
                    k = m
                else:
                    k += 1
            if found_close != -1:
                cur.append(row[i:found_close])
                i = found_close
            else:
                cur.append(row[i:j])
                i = j
            continue
        if ch == "|":
            if i == 0:
                started_delim = True
            found_pipe = True
            ended_delim = True
            cells.append("".join(cur))
            cur = []
            i += 1
            continue
        ended_delim = False
        cur.append(ch)
        i += 1
    cells.append("".join(cur))
    if started_delim and cells:
        cells = cells[1:]
    if ended_delim and cells:
        cells = cells[:-1]
    return found_pipe, cells


def _count_todo_items_by_section(body: str) -> dict[int, list[str]]:
    by_section: dict[int, list[str]] = {}
    current_section = 0
    for line in _strip_fenced_blocks(body).splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        sec_match = re.match(r"^ {0,3}##[ \t]+(\d+)\.(?:[ \t]|\Z)", line)
        if sec_match:
            current_section = int(sec_match.group(1))
            continue
        unquoted_row = re.sub(r"^(?:>\s*)+", "", stripped).strip()
        has_pipe, raw_cells = _split_unmasked_pipe_cells(unquoted_row)
        if has_pipe:
            cells = [
                re.sub(r"^[*_`~\s]+|[*_`~\s]+$", "", _strip_emphasis_for_tokens(c.strip())).strip()
                for c in raw_cells
            ]
            for cell in cells:
                if _is_not_applicable(cell):
                    continue
                if (
                    _TODO_TOKEN_RE.match(cell)
                    or cell.startswith("_TODO")
                    or re.match(r"^not[-_\s]?applicable\b", cell, re.I)
                    or re.search(r"(?:^|[^A-Za-z0-9])(?:TODO|TBD|FIXME|XXX|PENDING)(?:$|[^A-Za-z0-9])", cell, re.I)
                ):
                    by_section.setdefault(current_section, []).append(cell)
            continue
        unwrapped = re.sub(r"^(?:>\s*|(?:[-*+]|\d+[.)])\s+(?:\[[ xX]?\]\s+)?|#{1,6}\s+)+", "", stripped)
        candidate = re.sub(r"^[*_`~\s]+|[*_`~\s]+$", "", _strip_emphasis_for_tokens(unwrapped)).strip()
        if _is_not_applicable(candidate):
            continue
        if (
            _TODO_TOKEN_RE.match(candidate)
            or candidate.startswith("_TODO")
            or re.match(r"^not[-_\s]?applicable\b", candidate, re.I)
            or re.search(r"(?:^|[^A-Za-z0-9])(?:TODO|TBD|FIXME|XXX|PENDING)(?:$|[^A-Za-z0-9])", candidate, re.I)
        ):
            by_section.setdefault(current_section, []).append(candidate)
    return by_section


def _extract_numbered_section_body(body: str, sec_num: int) -> tuple[bool, list[str]]:
    cleaned_body = _strip_fenced_blocks(body, drop_headings=True)
    sec_match = re.search(
        rf"^ {{0,3}}##[ \t]+{sec_num}\.(?:[ \t]|\Z).*?(?=^ {{0,3}}##[ \t]+\d+\.|\Z)",
        cleaned_body,
        re.M | re.S,
    )
    if not sec_match:
        return False, []
    content_lines: list[str] = []
    sec_lines = sec_match.group(0).splitlines()[1:]
    i = 0
    while i < len(sec_lines):
        stripped = sec_lines[i].strip()
        if (
            i + 1 < len(sec_lines)
            and stripped
            and not re.match(r"^(?:>|[-*+]|\d+[.)])(?:[ \t]|$)", stripped)
            and not _is_hr_line(stripped)
            and _is_setext_underline(sec_lines[i + 1].strip())
        ):
            i += 2
            continue
        i += 1
        unquoted = re.sub(r"^(?:>\s*|[-*+]\s+|\d+[.)]\s+)+", "", stripped).strip()
        if not unquoted or _is_hr_line(unquoted) or _is_setext_underline(unquoted):
            continue
        if re.match(r"^#{1,6}(?:[ \t]|$)", unquoted):
            continue
        if re.match(r"^\*\*[^*]+\*\*\s*(?:\([^)]*(?:\)\s*:|$)|:)\s*$", stripped):
            continue
        content_lines.append(stripped)
    return True, content_lines


def _extract_labeled_field_lines(body: str, field_pattern: str) -> tuple[bool, list[str]]:
    cleaned_body = _strip_fenced_blocks(body)
    lines: list[str] = []
    collecting = False
    found = False
    for raw_line in cleaned_body.splitlines():
        stripped = raw_line.strip()
        if not collecting:
            match = re.match(
                rf"^\*\*(?:{field_pattern})\*\*\s*(?:\([^)]*\))?\s*:?(.*)$",
                stripped,
                re.I,
            )
            if match:
                found = True
                collecting = True
                inline_val = match.group(1).strip()
                if inline_val and not _is_hr_line(inline_val):
                    lines.append(inline_val)
            continue
        if re.match(r"^ {0,3}#{1,6}[ \t]", raw_line) or re.match(
            r"^\*\*[^*]+\*\*\s*(?:\([^)]*(?:\)\s*:|$)|:)", stripped
        ):
            break
        if _is_hr_line(stripped):
            continue
        if stripped:
            lines.append(stripped)
    return found, lines


_SUPPORTED_TARGET_STAGES = frozenset({"orient", "design", "scaffold", "confirmatory"})


def check_design_brief_readiness(
    brief_path: str | Path,
    *,
    dossier_gaps_path: str | Path | None = None,
    target_stage: str = "scaffold",
) -> dict[str, Any]:
    """Inspect `.research/design_brief.md` with stage-specific readiness semantics.

    Decision #1 contract:
    - Default ``target_stage="scaffold"`` preserves pragmatic whole-brief approval:
      frontmatter ``status`` in ``reviewed|confirmed|locked``, ``placeholder_segments: []``,
      and a resolved §1 research question/theorem/thesis; unfilled ``_TODO_`` items in
      §§2–5 produce advisory warnings so bounded Stage 4 scaffolding is never blocked.
    - ``target_stage="confirmatory"`` additionally requires §§3–4 to contain zero
      unresolved ``_TODO_`` items and ``**Falsification condition**`` to be resolved
      (or marked ``not-applicable: <reason>``) before confirmatory Stage 5 execution.
    """

    normalized_stage = str(target_stage or "scaffold").strip().lower()
    if normalized_stage not in _SUPPORTED_TARGET_STAGES:
        raise ValueError(
            f"Unsupported target_stage {target_stage!r}; expected one of {sorted(_SUPPORTED_TARGET_STAGES)}"
        )

    path = Path(brief_path)
    if not path.exists():
        return {
            "exists": False,
            "path": str(path),
            "sha256": None,
            "status": "missing",
            "approved": False,
            "ready_for_downstream": False,
            "ready_for_confirmatory": False,
            "target_stage": normalized_stage,
            "placeholder_segments": [],
            "source": "",
            "sharpened_rq": "",
            "blocking_reasons": [f"design brief not found: {path}"],
            "confirmatory_blocking_reasons": [f"design brief not found: {path}"],
            "advisory_warnings": [],
        }

    raw_bytes = path.read_bytes()
    sha256 = hashlib.sha256(raw_bytes).hexdigest()
    text = raw_bytes.decode("utf-8", errors="replace")
    meta, body, fm_error = _extract_frontmatter_and_body(text)

    blocking: list[str] = []
    warnings: list[str] = []
    if fm_error:
        blocking.append(fm_error)

    status = str(meta.get("status") or "draft").strip().lower()
    approved = status in APPROVED_BRIEF_STATUSES

    if "placeholder_segments" not in meta:
        placeholders: list[Any] = []
        blocking.append("placeholder_segments must be explicitly declared as a YAML list (e.g. [])")
    else:
        raw_placeholders = meta.get("placeholder_segments")
        if isinstance(raw_placeholders, list):
            placeholders = list(raw_placeholders)
        else:
            placeholders = [] if raw_placeholders is None else [raw_placeholders]
            blocking.append("placeholder_segments must be a YAML list (e.g. [])")

    if placeholders:
        blocking.append(f"brief still contains placeholder_segments: {placeholders}")

    rq_lines = _extract_sharpened_rq_lines(body)
    sharpened_rq = " ".join(rq_lines).strip()
    if not rq_lines or all(_is_unresolved_line(line) for line in rq_lines) or _is_unresolved_line(sharpened_rq):
        blocking.append("§1 Sharpened RQ is empty or still marked _TODO_")

    if not approved:
        blocking.append(
            f"brief status is {status!r}; whole-brief approval requires reviewed, confirmed, or locked"
        )

    source = str(meta.get("source") or "").strip()
    if source and dossier_gaps_path is not None:
        if "#" in source:
            raw_file, raw_id = source.split("#", 1)
            gap_file = raw_file.strip()
            gap_id = raw_id.strip()
        else:
            gap_file = source
            gap_id = ""
        if not gap_id:
            warnings.append(
                f"upstream gaps file reference {source!r} is missing '#<gap_id>' fragment"
            )
        brief_dir = path.parent.resolve()

        def _has_linked_component(target: Path, base_dir: Path) -> bool:
            if ".." in target.parts:
                return True
            try:
                if target.is_absolute():
                    rel = target.relative_to(base_dir)
                else:
                    rel = target
            except ValueError:
                return True
            if ".." in rel.parts:
                return True
            cur = base_dir
            for part in rel.parts:
                if part in ("", "."):
                    continue
                cur = cur / part
                try:
                    if cur.is_symlink() or (
                        getattr(cur.lstat(), "st_file_attributes", 0) & 0x400
                    ):
                        return True
                except FileNotFoundError:
                    pass
                except OSError:
                    return True
            try:
                return (base_dir / rel).resolve() != (base_dir.resolve() / rel)
            except OSError:
                return True

        gaps_candidate: Path | None = None
        if gap_file:
            gf_path = Path(gap_file)
            if gf_path.is_absolute() or ".." in gf_path.parts:
                warnings.append(
                    f"upstream gaps file {gap_file!r} escapes design brief directory"
                )
            else:
                raw_selected = brief_dir / gf_path
                selected_linked = _has_linked_component(raw_selected, brief_dir)
                selected_candidate = raw_selected.resolve()
                if selected_linked or not selected_candidate.is_relative_to(brief_dir):
                    warnings.append(
                        f"upstream gaps file {gap_file!r} escapes design brief directory"
                    )
                elif not selected_candidate.is_file():
                    warnings.append(
                        f"upstream gaps file {gap_file!r} referenced by design_brief.md is missing"
                    )
                else:
                    gaps_candidate = selected_candidate
        else:
            raw_gaps_path = Path(dossier_gaps_path)
            if ".." in raw_gaps_path.parts:
                warnings.append(
                    f"upstream gaps file {raw_gaps_path.name} escapes design brief directory"
                )
            else:
                effective_gaps = raw_gaps_path if raw_gaps_path.is_absolute() else (Path.cwd().resolve() / raw_gaps_path)
                gaps_linked = _has_linked_component(effective_gaps, brief_dir)
                resolved_gaps = effective_gaps.resolve()
                if gaps_linked or not resolved_gaps.is_relative_to(brief_dir):
                    warnings.append(
                        f"upstream gaps file {raw_gaps_path.name} escapes design brief directory"
                    )
                else:
                    gaps_candidate = resolved_gaps
                    if not gaps_candidate.is_file():
                        warnings.append(
                            f"upstream gaps file {gaps_candidate.name} referenced by {source!r} is missing"
                        )
        if gaps_candidate is not None and gaps_candidate.is_file():
            try:
                dossier = yaml.safe_load(gaps_candidate.read_text(encoding="utf-8"))
                if not isinstance(dossier, dict):
                    warnings.append(
                        f"upstream gaps file {gaps_candidate.name} must be a YAML mapping"
                    )
                else:
                    raw_gaps = dossier.get("gaps")
                    if raw_gaps is not None and not isinstance(raw_gaps, list):
                        warnings.append(
                            f"upstream gaps file {gaps_candidate.name} `gaps` field must be a YAML list"
                        )
                    else:
                        found_gap = False
                        for entry in raw_gaps or []:
                            if isinstance(entry, dict) and str(entry.get("id") or "") == gap_id:
                                found_gap = True
                                stmt = str(entry.get("statement") or "").strip()
                                if stmt and sharpened_rq == stmt and not approved:
                                    warnings.append(
                                        "Sharpened RQ still matches upstream gap statement verbatim; confirm or refine before locking"
                                    )
                                break
                        if gap_id and not found_gap:
                            warnings.append(
                                f"upstream gaps file {gaps_candidate.name} does not contain referenced gap id {gap_id!r}"
                            )
            except yaml.YAMLError as exc:
                warnings.append(
                    f"could not inspect upstream gaps file {gaps_candidate.name}: {format_yaml_error(exc)}"
                )

    todos_by_section = _count_todo_items_by_section(body)
    todo_count = sum(len(items) for items in todos_by_section.values())
    if todo_count:
        warnings.append(f"brief still contains {todo_count} advisory _TODO_ item(s) across §§1-5")

    confirmatory_blocking: list[str] = list(blocking)
    for sec_num, sec_label in ((3, "§3 Identifiability"), (4, "§4 Validation plan")):
        sec_found, sec_lines = _extract_numbered_section_body(body, sec_num)
        if not sec_found:
            confirmatory_blocking.append(f"{sec_label} section is missing for confirmatory execution")
        elif not sec_lines or all(_is_unresolved_line(line) for line in sec_lines):
            confirmatory_blocking.append(f"{sec_label} section is empty or still marked _TODO_")
    if todos_by_section.get(3):
        confirmatory_blocking.append(
            f"§3 Identifiability check still contains {len(todos_by_section[3])} unresolved _TODO_ item(s)"
        )
    if todos_by_section.get(4):
        confirmatory_blocking.append(
            f"§4 Validation plan still contains {len(todos_by_section[4])} unresolved _TODO_ item(s)"
        )
    if todo_count and not (todos_by_section.get(3) or todos_by_section.get(4)):
        confirmatory_blocking.append(
            f"brief still contains {todo_count} unresolved TODO/TBD/FIXME item(s) across §§1-5"
        )
    fals_found, fals_lines = _extract_labeled_field_lines(body, r"Falsification condition")
    fals_joined = " ".join(fals_lines).strip()
    if fals_found and (
        not fals_lines
        or all(_is_unresolved_line(line) for line in fals_lines)
        or _is_unresolved_line(fals_joined)
        or any(re.search(r"(?:^|[^A-Za-z0-9])(?:TODO|TBD|FIXME)(?:$|[^A-Za-z0-9])", ln, re.I) for ln in fals_lines)
    ):
        confirmatory_blocking.append("**Falsification condition** is empty or still marked _TODO_")
    elif not fals_found:
        confirmatory_blocking.append("**Falsification condition** is missing for confirmatory execution")

    ready_for_confirmatory = not confirmatory_blocking
    effective_blocking = (
        confirmatory_blocking if normalized_stage == "confirmatory" else blocking
    )

    return {
        "exists": True,
        "path": str(path),
        "sha256": sha256,
        "status": status,
        "approved": approved,
        "ready_for_downstream": not effective_blocking,
        "ready_for_confirmatory": ready_for_confirmatory,
        "target_stage": normalized_stage,
        "placeholder_segments": placeholders,
        "source": source,
        "sharpened_rq": sharpened_rq,
        "blocking_reasons": effective_blocking,
        "confirmatory_blocking_reasons": confirmatory_blocking,
        "advisory_warnings": warnings,
    }


@lru_cache(maxsize=1)
def _research_plan_validator() -> Draft202012Validator:
    schema_path = Path(__file__).resolve().parent / "schemas" / "stage3-research-plan.v1_1.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema, format_checker=FormatChecker())


def _has_cycle(dependencies: dict[str, list[str]]) -> bool:
    """Detect dependency cycles iteratively so deep milestone chains cannot hit RecursionError."""
    state: dict[str, int] = {}  # 0/absent = unvisited, 1 = visiting, 2 = visited
    for start in dependencies:
        if state.get(start, 0) != 0:
            continue
        stack: list[tuple[str, int]] = [(start, 0)]
        state[start] = 1
        while stack:
            node, idx = stack[-1]
            neighbors = dependencies.get(node, ())
            while idx < len(neighbors) and neighbors[idx] not in dependencies:
                idx += 1
            if idx >= len(neighbors):
                state[node] = 2
                stack.pop()
                continue
            stack[-1] = (node, idx + 1)
            nxt = neighbors[idx]
            nxt_state = state.get(nxt, 0)
            if nxt_state == 1:
                return True
            if nxt_state == 0:
                state[nxt] = 1
                stack.append((nxt, 0))
    return False


def validate_structured_research_plan(plan: object) -> dict[str, Any]:
    """Validate a Stage 3 structured research plan against v1.1 schema and referential contracts."""
    if not isinstance(plan, dict):
        return {
            "exists": True,
            "path": None,
            "sha256": None,
            "valid": False,
            "schema_version": None,
            "plan_id": None,
            "version": None,
            "ready_for_execution_gate": False,
            "blocking_reasons": ["research plan must be a JSON object"],
            "blocking_unknowns": [],
            "blocked_conditions": [],
            "question_blockers": [],
            "counts": {},
            "execution_authorized": False,
        }

    schema_errors = list(_research_plan_validator().iter_errors(plan))
    blocking_reasons: list[str] = []
    for err in schema_errors[:10]:
        loc = "/".join(str(p) for p in err.absolute_path) or "<root>"
        blocking_reasons.append(f"schema:{loc}: {err.message}")

    blocking_unknowns: list[dict[str, Any]] = []
    blocked_conditions: list[dict[str, Any]] = []
    question_blockers: list[dict[str, Any]] = []

    if not schema_errors:
        candidate_keys: set[tuple[str, int]] = set()
        for item in plan["selected_candidates"]:
            key = (item["candidate_id"], item["candidate_version"])
            if key in candidate_keys:
                blocking_reasons.append(f"duplicate selected_candidate: {key[0]}@{key[1]}")
            candidate_keys.add(key)

        question_refs: set[str] = set()
        for q in plan["questions"]:
            qref = q["question_ref"]
            if qref in question_refs:
                blocking_reasons.append(f"duplicate question_ref: {qref}")
            question_refs.add(qref)
            if (q["candidate_id"], q["candidate_version"]) not in candidate_keys:
                blocking_reasons.append(
                    f"question {qref} references unselected candidate {q['candidate_id']}@{q['candidate_version']}"
                )

        design_ids = {item["design_id"] for item in plan["designs"]}
        analysis_ids = {item["analysis_id"] for item in plan["analyses"]}
        result_ids = {item["result_id"] for item in plan["results"]}
        resource_ids = {item["resource_id"] for item in plan["resources"]}
        milestone_ids = {item["milestone_id"] for item in plan["milestones"]}
        unknown_ids = {item["unknown_id"] for item in plan["unknowns"]}

        for label, seq, key_name in (
            ("design_id", plan["designs"], "design_id"),
            ("analysis_id", plan["analyses"], "analysis_id"),
            ("result_id", plan["results"], "result_id"),
            ("resource_id", plan["resources"], "resource_id"),
            ("milestone_id", plan["milestones"], "milestone_id"),
            ("unknown_id", plan["unknowns"], "unknown_id"),
        ):
            if len({item[key_name] for item in seq}) != len(seq):
                blocking_reasons.append(f"duplicate {label} entries")

        qp_refs: set[str] = set()
        for qp in plan["question_plans"]:
            qref = qp["question_ref"]
            if qref in qp_refs:
                blocking_reasons.append(f"duplicate question_plan for {qref}")
            qp_refs.add(qref)
            if qref not in question_refs:
                blocking_reasons.append(f"question_plan references unknown question_ref: {qref}")
            for did in qp["design_ids"]:
                if did not in design_ids:
                    blocking_reasons.append(f"question_plan {qref} references unknown design_id: {did}")
            for aid in qp["analysis_ids"]:
                if aid not in analysis_ids:
                    blocking_reasons.append(f"question_plan {qref} references unknown analysis_id: {aid}")
            for rid in qp["result_ids"]:
                if rid not in result_ids:
                    blocking_reasons.append(f"question_plan {qref} references unknown result_id: {rid}")
            for ruse in qp["resource_uses"]:
                if ruse["resource_id"] not in resource_ids:
                    blocking_reasons.append(f"question_plan {qref} references unknown resource_id: {ruse['resource_id']}")
            for blocker in qp.get("blockers") or []:
                question_blockers.append({"question_ref": qref, "blocker": blocker})

        missing_plans = sorted(question_refs - qp_refs)
        if missing_plans:
            blocking_reasons.append(f"questions missing question_plan: {', '.join(missing_plans)}")

        for d in plan["designs"]:
            for qref in d["question_refs"]:
                if qref not in question_refs:
                    blocking_reasons.append(f"design {d['design_id']} references unknown question_ref: {qref}")

        for a in plan["analyses"]:
            for qref in a["question_refs"]:
                if qref not in question_refs:
                    blocking_reasons.append(f"analysis {a['analysis_id']} references unknown question_ref: {qref}")
            for did in a["design_ids"]:
                if did not in design_ids:
                    blocking_reasons.append(f"analysis {a['analysis_id']} references unknown design_id: {did}")

        for r in plan["results"]:
            for qref in r["question_refs"]:
                if qref not in question_refs:
                    blocking_reasons.append(f"result {r['result_id']} references unknown question_ref: {qref}")
            for aid in r["analysis_ids"]:
                if aid not in analysis_ids:
                    blocking_reasons.append(f"result {r['result_id']} references unknown analysis_id: {aid}")

        milestone_deps: dict[str, list[str]] = {}
        for m in plan["milestones"]:
            mid = m["milestone_id"]
            for dep in m["depends_on"]:
                if dep == mid:
                    blocking_reasons.append(f"milestone {mid} cannot depend on itself")
                elif dep not in milestone_ids:
                    blocking_reasons.append(f"milestone {mid} depends on unknown milestone: {dep}")
            for did in m["design_ids"]:
                if did not in design_ids:
                    blocking_reasons.append(f"milestone {mid} references unknown design_id: {did}")
            milestone_deps[mid] = list(m["depends_on"])
        if _has_cycle(milestone_deps):
            blocking_reasons.append("milestone dependency cycle detected")

        for u in plan["unknowns"]:
            uid = u["unknown_id"]
            for qref in u["question_refs"]:
                if qref not in question_refs:
                    blocking_reasons.append(f"unknown {uid} references unknown question_ref: {qref}")
            for rid in u["resource_ids"]:
                if rid not in resource_ids:
                    blocking_reasons.append(f"unknown {uid} references unknown resource_id: {rid}")
            if u["blocking"] and u["disposition"] == "unresolved":
                blocking_unknowns.append(
                    {
                        "unknown_id": uid,
                        "kind": u["kind"],
                        "resolve_before": u["resolve_before"],
                        "description": u["description"],
                    }
                )

        for cd in plan["condition_dispositions"]:
            cref = cd["condition_ref"]
            for qref in cd["question_refs"]:
                if qref not in question_refs:
                    blocking_reasons.append(f"condition_disposition {cref} references unknown question_ref: {qref}")
            for uid in cd["unknown_ids"]:
                if uid not in unknown_ids:
                    blocking_reasons.append(f"condition_disposition {cref} references unknown unknown_id: {uid}")
            if cd["disposition"] in {"blocked", "requires-scope-decision"}:
                blocked_conditions.append(
                    {
                        "condition_ref": cref,
                        "disposition": cd["disposition"],
                        "response": cd["response"],
                    }
                )

    valid = not blocking_reasons
    ready_for_execution_gate = (
        valid
        and (not blocking_unknowns)
        and (not blocked_conditions)
        and (not question_blockers)
    )
    return {
        "exists": True,
        "path": None,
        "sha256": None,
        "valid": valid,
        "schema_version": plan.get("schema_version"),
        "plan_id": plan.get("plan_id"),
        "version": plan.get("version"),
        "ready_for_execution_gate": ready_for_execution_gate,
        "blocking_reasons": blocking_reasons,
        "blocking_unknowns": blocking_unknowns,
        "blocked_conditions": blocked_conditions,
        "question_blockers": question_blockers,
        "counts": {
            "questions": len(plan.get("questions") or []) if isinstance(plan.get("questions"), list) else 0,
            "designs": len(plan.get("designs") or []) if isinstance(plan.get("designs"), list) else 0,
            "analyses": len(plan.get("analyses") or []) if isinstance(plan.get("analyses"), list) else 0,
            "unknowns": len(plan.get("unknowns") or []) if isinstance(plan.get("unknowns"), list) else 0,
        },
        "execution_authorized": False,
    }


MAX_RESEARCH_PLAN_BYTES = 4 * 1024 * 1024


def check_structured_research_plan(plan_path: str | Path) -> dict[str, Any]:
    """Read and validate a `.research/projects/<id>/research_plan.json` file."""
    path = Path(plan_path)
    if not path.exists():
        return {
            "exists": False,
            "path": str(path),
            "sha256": None,
            "valid": False,
            "schema_version": None,
            "plan_id": None,
            "version": None,
            "ready_for_execution_gate": False,
            "blocking_reasons": [f"research plan not found: {path}"],
            "blocking_unknowns": [],
            "blocked_conditions": [],
            "question_blockers": [],
            "counts": {},
            "execution_authorized": False,
        }
    try:
        if not path.is_file():
            raise OSError("research plan is not a regular file")
        with path.open("rb") as handle:
            raw = handle.read(MAX_RESEARCH_PLAN_BYTES + 1)
    except OSError as exc:
        return {
            "exists": True,
            "path": str(path),
            "sha256": None,
            "valid": False,
            "schema_version": None,
            "plan_id": None,
            "version": None,
            "ready_for_execution_gate": False,
            "blocking_reasons": [f"research plan unreadable ({type(exc).__name__})"],
            "blocking_unknowns": [],
            "blocked_conditions": [],
            "question_blockers": [],
            "counts": {},
            "execution_authorized": False,
        }
    if len(raw) > MAX_RESEARCH_PLAN_BYTES:
        return {
            "exists": True,
            "path": str(path),
            "sha256": hashlib.sha256(raw[:MAX_RESEARCH_PLAN_BYTES]).hexdigest(),
            "valid": False,
            "schema_version": None,
            "plan_id": None,
            "version": None,
            "ready_for_execution_gate": False,
            "blocking_reasons": ["research plan exceeds 4 MiB byte limit"],
            "blocking_unknowns": [],
            "blocked_conditions": [],
            "question_blockers": [],
            "counts": {},
            "execution_authorized": False,
        }
    sha256 = hashlib.sha256(raw).hexdigest()
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeError, ValueError) as exc:
        return {
            "exists": True,
            "path": str(path),
            "sha256": sha256,
            "valid": False,
            "schema_version": None,
            "plan_id": None,
            "version": None,
            "ready_for_execution_gate": False,
            "blocking_reasons": [f"invalid JSON research plan: {type(exc).__name__}"],
            "blocking_unknowns": [],
            "blocked_conditions": [],
            "question_blockers": [],
            "counts": {},
            "execution_authorized": False,
        }
    result = validate_structured_research_plan(payload)
    result["path"] = str(path)
    result["sha256"] = sha256
    return result
