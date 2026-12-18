"""Pure-Python YAML frontmatter parser/serializer and legacy header extractor."""

from datetime import date
import re

PREFERRED_KEY_ORDER = [
    "title",
    "type",
    "profile",
    "source_type",
    "source_slug",
    "source_id",
    "source",
    "show",
    "channel",
    "event",
    "venue",
    "session",
    "talk_number",
    "book",
    "authors",
    "author",
    "speaker",
    "speakers",
    "hosts",
    "guests",
    "edition",
    "isbn",
    "chapter",
    "pages",
    "page",
    "date",
    "duration",
    "cuisine",
    "course",
    "servings",
    "prep_time",
    "cook_time",
    "total_time",
    "diarized",
    "tags",
]


def _unquote(val: str) -> str:
    val = val.strip()
    if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
        inner = val[1:-1]
        return inner.replace('\\"', '"').replace("\\n", "\n").replace("\\\\", "\\")
    if len(val) >= 2 and val[0] == "'" and val[-1] == "'":
        return val[1:-1].replace("''", "'")
    return val


def _parse_scalar(raw: str) -> object:
    text = raw.strip()
    if not text or text in ("null", "~"):
        return None
    if text == "true":
        return True
    if text == "false":
        return False
    if (text.startswith('"') and text.endswith('"')) or (text.startswith("'") and text.endswith("'")):
        return _unquote(text)
    if text.startswith("[") and text.endswith("]"):
        inner = text[1:-1].strip()
        if not inner:
            return []
        return [_parse_scalar(part) for part in _split_inline_list(inner)]
    if re.fullmatch(r"-?\d+", text):
        return int(text)
    if re.fullmatch(r"-?\d+\.\d+", text):
        return float(text)
    return text


def _split_inline_list(inner: str) -> list[str]:
    items, buf, quote = [], [], None
    escape = False
    for ch in inner:
        if escape:
            buf.append(ch)
            escape = False
        elif ch == "\\" and quote == '"':
            buf.append(ch)
            escape = True
        elif ch in ('"', "'") and quote in (None, ch):
            quote = None if quote == ch else ch
            buf.append(ch)
        elif ch == "," and quote is None:
            items.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    if buf:
        items.append("".join(buf).strip())
    return items


def parse_yaml_block(block: str) -> dict:
    """Parse a clean YAML frontmatter mapping into a Python dictionary."""
    result: dict = {}
    lines = block.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue
        match = re.match(r"^([A-Za-z0-9_-]+):\s*(.*)$", line)
        if not match:
            i += 1
            continue
        key, rest = match.group(1), match.group(2).strip()
        if rest:
            result[key] = _parse_scalar(rest)
            i += 1
            continue
        # Block sequence or nested mapping on subsequent indented lines.
        i += 1
        items: list[object] = []
        nested: dict = {}
        while i < len(lines):
            sub = lines[i]
            if sub.strip() == "":
                i += 1
                continue
            if not sub.startswith((" ", "\t", "-")):
                break
            sub_strip = sub.strip()
            if sub_strip.startswith("- "):
                items.append(_parse_scalar(sub_strip[2:]))
                i += 1
            elif ":" in sub_strip and not items:
                k2, _, v2 = sub_strip.partition(":")
                nested[k2.strip()] = _parse_scalar(v2.strip())
                i += 1
            else:
                break
        if items:
            result[key] = items
        elif nested:
            result[key] = nested
        else:
            result[key] = None
    return result


def _strip_link(value: str) -> tuple[str, str | None]:
    """Extract (label_or_text, url) from '[label](url)' if present."""
    match = re.search(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", value)
    if match:
        return match.group(1).strip(), match.group(2).strip()
    url_match = re.search(r"(https?://\S+)", value)
    if url_match:
        return value.strip(), url_match.group(1).rstrip(").,;")
    return value.strip(), None


def _normalize_date_text(raw: str) -> str:
    """Convert 'Month Day, Year' or ISO string into YYYY-MM-DD when unambiguous."""
    text = raw.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return text
    months = {
        "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6,
        "july": 7, "august": 8, "september": 9, "october": 10, "november": 11, "december": 12,
    }
    match = re.fullmatch(r"([A-Za-z]+)\s+(\d{1,2}),\s*(\d{4})", text)
    if match and match.group(1).lower() in months:
        return date(int(match.group(3)), months[match.group(1).lower()], int(match.group(2))).isoformat()
    return text


def _extract_legacy_metadata(body: str) -> dict:
    """Extract metadata from legacy bold-line headers and bare heading/link styles."""
    props: dict = {}
    lines = body.splitlines()
    for line in lines[:25]:
        stripped = line.strip()
        if not stripped:
            continue
        # Match **Key**: val or - **Key:** val
        bold = re.match(r"^(?:-\s*)?\*\*([^*:]+):?\*\*:?\s*(.+)$", stripped)
        if bold:
            raw_key = bold.group(1).strip().lower()
            raw_val = bold.group(2).strip()
            if raw_key in ("source", "video"):
                label, url = _strip_link(raw_val)
                props["source"] = url or raw_val
                if label and label != url and "source_title" not in props:
                    props["source_title"] = label
            elif raw_key == "speaker":
                props["speaker"] = raw_val
            elif raw_key == "speakers":
                parts = [p.strip() for p in re.split(r"\s*;\s*|\s*,\s*(?![^()]*\))", raw_val) if p.strip()]
                props["speakers"] = parts
            elif raw_key == "channel":
                label, _ = _strip_link(raw_val)
                props["channel"] = label
            elif raw_key in ("event", "venue"):
                props[raw_key] = raw_val
            elif raw_key == "date":
                props["date"] = _normalize_date_text(raw_val)
            elif raw_key in ("duration", "length"):
                props["duration"] = raw_val
            continue
        # Bare [Video](url) or [Video link](url)
        link = re.fullmatch(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", stripped)
        if link and "source" not in props:
            props["source"] = link.group(2).strip()
    return props


def parse_markdown(text: str) -> tuple[dict, str]:
    """Split markdown into (frontmatter_dict, body). Handles YAML frontmatter and legacy headers."""
    normalized = text.replace("\r\n", "\n")
    if normalized.startswith("---\n"):
        end_match = re.search(r"\n---\s*\n", normalized[4:])
        if end_match:
            yaml_block = normalized[4 : 4 + end_match.start()]
            body = normalized[4 + end_match.end() :].lstrip("\n")
            return parse_yaml_block(yaml_block), body
        if normalized[4:].rstrip().endswith("\n---"):
            yaml_block = normalized[4:].rstrip()[:-4]
            return parse_yaml_block(yaml_block), ""
    return _extract_legacy_metadata(normalized), normalized.lstrip("\n")


def extract_title(props: dict, body: str, fallback: str) -> str:
    """Determine best human-readable title from frontmatter or leading heading."""
    title = props.get("title")
    if isinstance(title, str) and title.strip():
        return title.strip()
    for line in body.splitlines():
        match = re.match(r"^#{1,2}\s+(.+?)\s*$", line)
        if match:
            heading = re.sub(r"(?:\s*[-–—]\s*)?Summary(?:\s+for\s+.*)?$", "", match.group(1)).strip()
            return heading or match.group(1).strip()
    return fallback.replace("-", " ").title()


def _needs_quotes(text: str) -> bool:
    if not text or text != text.strip():
        return True
    if text in ("true", "false", "null", "~"):
        return True
    if re.fullmatch(r"-?\d+(?:\.\d+)?", text):
        return True
    if text[0] in ("-", "?", ":", "[", "]", "{", "}", "#", "&", "*", "!", "|", ">", "'", '"', "%", "@", "`"):
        return True
    if ": " in text or text.endswith(":") or " #" in text or "\n" in text:
        return True
    if re.fullmatch(r"\d+:\d+(?::\d+)?", text):
        return True
    return False


def _format_yaml_scalar(value: object) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    text = str(value)
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return text
    if _needs_quotes(text) or '"' in text or "'" in text:
        escaped = text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
        return f'"{escaped}"'
    return text


def dump_frontmatter(props: dict) -> str:
    """Serialize frontmatter mapping as clean Obsidian-compatible YAML."""
    ordered_keys = [k for k in PREFERRED_KEY_ORDER if k in props] + [k for k in props if k not in PREFERRED_KEY_ORDER]
    lines = ["---"]
    for key in ordered_keys:
        val = props[key]
        if val is None:
            continue
        if isinstance(val, list):
            if not val:
                lines.append(f"{key}: []")
            else:
                lines.append(f"{key}:")
                for item in val:
                    lines.append(f"  - {_format_yaml_scalar(item)}")
        elif isinstance(val, dict):
            lines.append(f"{key}:")
            for sub_k, sub_v in val.items():
                lines.append(f"  {sub_k}: {_format_yaml_scalar(sub_v)}")
        else:
            lines.append(f"{key}: {_format_yaml_scalar(val)}")
    lines.append("---")
    return "\n".join(lines) + "\n"
