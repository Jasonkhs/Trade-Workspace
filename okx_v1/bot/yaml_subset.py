"""Strict YAML subset used when PyYAML is unavailable."""

def _parse_scalar(text):
    value = text.strip()
    if value == "":
        return None
    if (value.startswith('"') and value.endswith('"')) or (
        value.startswith("'") and value.endswith("'")
    ):
        return value[1:-1]
    lowered = value.lower()
    if lowered in ("true", "yes", "on"):
        return True
    if lowered in ("false", "no", "off"):
        return False
    if lowered in ("null", "~", "none"):
        return None
    try:
        return int(value)
    except ValueError:
        pass
    try:
        return float(value)
    except ValueError:
        pass
    return value


def _strip_comment(line):
    stripped = line.lstrip()
    if stripped.startswith("#"):
        return ""
    in_single = False
    in_double = False
    for index, char in enumerate(line):
        if char == "'" and not in_double:
            in_single = not in_single
        elif char == '"' and not in_single:
            in_double = not in_double
        elif char == "#" and not in_single and not in_double and index > 0 and line[index - 1] in " \t":
            return line[:index].rstrip()
    return line.rstrip()


def _indent(line):
    return len(line) - len(line.lstrip(" "))


def _tokenize(text):
    tokens = []
    for raw in text.splitlines():
        clean = _strip_comment(raw)
        if clean.strip() == "":
            continue
        tokens.append((_indent(clean), clean.strip()))
    return tokens


def _split_top_level(text, delimiter=","):
    parts = []
    depth = 0
    current = ""
    in_single = False
    in_double = False
    for char in text:
        if char == "'" and not in_double:
            in_single = not in_single
        elif char == '"' and not in_single:
            in_double = not in_double
        if char == delimiter and depth == 0 and not in_single and not in_double:
            parts.append(current.strip())
            current = ""
        else:
            if char in "[{":
                depth += 1
            elif char in "]}":
                depth -= 1
            current += char
    if current.strip():
        parts.append(current.strip())
    return parts


def _parse_inline_list(text):
    text = text.strip()
    if not (text.startswith("[") and text.endswith("]")):
        raise ValueError(f"expected an inline list, got: {text!r}")
    inner = text[1:-1].strip()
    if not inner:
        return []
    return [_parse_scalar(item) for item in _split_top_level(inner)]


def _parse_block(tokens, index, indent):
    if index >= len(tokens):
        return {}, index
    line_indent, line = tokens[index]
    if line_indent < indent:
        raise ValueError("unexpected dedent in YAML")
    if line.startswith("- ") or line == "-":
        return _parse_sequence(tokens, index, line_indent)
    return _parse_mapping(tokens, index, line_indent)


def _parse_mapping(tokens, index, indent):
    result = {}
    while index < len(tokens):
        line_indent, line = tokens[index]
        if line_indent < indent:
            break
        if line_indent > indent:
            raise ValueError(f"unexpected indentation at {line!r}")
        if line.startswith("- ") or line == "-":
            break
        if ":" not in line:
            raise ValueError(f"expected 'key: value', got {line!r}")
        key, _, rest = line.partition(":")
        key = _parse_scalar(key.strip())
        rest = rest.strip()
        if rest == "":
            if index + 1 < len(tokens) and tokens[index + 1][0] > indent:
                value, index = _parse_block(tokens, index + 1, tokens[index + 1][0])
            else:
                value, index = None, index + 1
            result[key] = value
        elif rest.startswith("[") and rest.endswith("]"):
            result[key] = _parse_inline_list(rest)
            index += 1
        elif rest.startswith("{") and rest.endswith("}"):
            raise ValueError(f"inline maps are unsupported by the fallback loader: {line!r}")
        else:
            result[key] = _parse_scalar(rest)
            index += 1
    return result, index


def _parse_sequence(tokens, index, indent):
    result = []
    while index < len(tokens):
        line_indent, line = tokens[index]
        if line_indent < indent:
            break
        if line_indent > indent:
            raise ValueError(f"unexpected indentation at {line!r}")
        if not (line.startswith("- ") or line == "-"):
            break
        rest = line[2:].strip() if line.startswith("- ") else ""
        if rest == "":
            if index + 1 < len(tokens) and tokens[index + 1][0] > indent:
                value, index = _parse_block(tokens, index + 1, tokens[index + 1][0])
            else:
                value, index = None, index + 1
            result.append(value)
        else:
            result.append(_parse_scalar(rest))
            index += 1
    return result, index


def _load_yaml_text(text):
    tokens = _tokenize(text)
    if not tokens:
        return {}
    value, _ = _parse_block(tokens, 0, tokens[0][0])
    return value if value is not None else {}
