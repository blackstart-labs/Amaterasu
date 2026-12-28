"""Join same-format text tracks without flattening ASS styling."""

import re
from decimal import Decimal

_ASS_HEADERS = {
    "scripttype": "ScriptType", "playresx": "PlayResX", "playresy": "PlayResY",
    "layoutresx": "LayoutResX", "layoutresy": "LayoutResY", "timer": "Timer",
    "wrapstyle": "WrapStyle", "scaledborderandshadow": "ScaledBorderAndShadow",
    "kerning": "Kerning", "ycbcr matrix": "YCbCr Matrix", "language": "Language",
    "collisions": "Collisions",
}
_SRT_TIMING = re.compile(
    r"^[ \t]*(\d+:\d+:\d+(?:[,. ]\d+)?)[ \t]*-+>[ \t]*(\d+:\d+:\d+(?:[,. ]\d+)?)([^\n]*)$", re.M)


def _seconds(clock):
    hours, minutes, seconds = clock.strip().replace(",", ".").split(":")
    return Decimal(hours) * 3600 + Decimal(minutes) * 60 + Decimal(seconds.replace(" ", "."))


def _clock(value, ass=False):
    scale = 100 if ass else 1000
    ticks = int((value * scale).to_integral_value())
    hours, ticks = divmod(ticks, 3600 * scale)
    minutes, ticks = divmod(ticks, 60 * scale)
    seconds, fraction = divmod(ticks, scale)
    return (f"{hours}:{minutes:02}:{seconds:02}.{fraction:02}" if ass
            else f"{hours:02}:{minutes:02}:{seconds:02},{fraction:03}")


def _srt_events(text):
    """Split on timing lines, so blank lines inside a caption do not end it."""
    text = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    matches = list(_SRT_TIMING.finditer(text))
    if not matches and text.strip():
        raise ValueError("An SRT subtitle contains no readable events.")
    events = []
    for number, match in enumerate(matches, 1):
        last = number == len(matches)
        lines = text[match.end() + 1:None if last else matches[number].start()].split("\n")
        while lines and not lines[-1].strip():
            lines.pop()
        # The number above the next timing line is its index, not caption text.
        if not last and lines and lines[-1].strip().isdigit() and (
            len(lines) == 1 or not lines[-2].strip() or int(lines[-1]) == number + 1
        ):
            lines.pop()
        while lines and not lines[-1].strip():
            lines.pop()
        events.append((_seconds(match[1]), _seconds(match[2]), match[3], "\n".join(lines)))
    return events


def _srt_text(events):
    return "\n\n".join(
        f"{index}\n{_clock(start)} --> {_clock(end)}{suffix}\n{text}"
        for index, (start, end, suffix, text) in enumerate(events, 1)
    ) + "\n"


def repair_srt(text):
    """Rewrite a loose .srt file, leaving out captions no player can show."""
    events = [
        (start, end, suffix, re.sub(r"\n[ \t]*(?=\n)", "", body).strip("\n"))
        for start, end, suffix, body in _srt_events(text) if end > start and body.strip()
    ]
    if not events:
        raise ValueError("it contains no subtitles")
    return _srt_text(events)


def clip_document(document, end):
    """Stop captions from running into the next video. Returns whether any changed."""
    first, last = (0, 1) if document["codec"] == "subrip" else ("Start", "End")
    kept = [event for event in document["events"] if event[first] < end]
    if not kept or (len(kept) == len(document["events"]) and all(event[last] <= end for event in kept)):
        return False
    if document["codec"] == "subrip":
        document["events"] = [(start, min(stop, end), *rest) for start, stop, *rest in kept]
    else:
        document["events"] = [dict(event, End=min(event["End"], end)) for event in kept]
    return True


def read_document(text, codec):
    if codec == "subrip":
        return {"codec": codec, "key": (), "events": _srt_events(text)}

    sections = {}
    section = None
    for line in text.lstrip("\ufeff").splitlines():
        if line.strip().startswith("[") and line.strip().endswith("]"):
            section = line.strip().casefold()
            sections.setdefault(section, [])
        elif section and line.strip() and not line.lstrip().startswith(";"):
            sections[section].append(line)
    # Editors add their own sections; only these two change what is drawn.
    if {"[fonts]", "[graphics]"} & set(sections):
        raise ValueError("This ASS script has additional sections that require independent tracks.")
    settings = {}
    for line in sections.get("[script info]", []):
        key, separator, value = line.partition(":")
        if not separator:
            continue
        settings[key.strip().casefold()] = value.strip()
    style_format = []
    styles = []
    for line in sections.get("[v4+ styles]", []):
        key, _, value = line.partition(":")
        if key.strip().casefold() == "format":
            style_format = [field.strip() for field in value.split(",")]
        elif key.strip().casefold() == "style":
            fields = [field.strip() for field in value.split(",")]
            if len(fields) != len(style_format):
                raise ValueError("An ASS subtitle contains an unreadable style.")
            styles.append(dict(zip(style_format, fields, strict=True)))
    event_format = []
    events = []
    for line in sections.get("[events]", []):
        key, _, value = line.partition(":")
        if key.strip().casefold() == "format":
            event_format = [field.strip() for field in value.split(",")]
        elif key.strip().casefold() == "dialogue":
            fields = value.lstrip().split(",", len(event_format) - 1)
            if len(fields) != len(event_format):
                raise ValueError("An ASS subtitle contains an unreadable dialogue.")
            event = dict(zip(event_format, fields, strict=True))
            if not {"Start", "End", "Style", "Text"} <= event.keys():
                raise ValueError("An ASS subtitle has an unsupported event format.")
            event["Start"] = _seconds(event["Start"])
            event["End"] = _seconds(event["End"])
            events.append(event)
    if "Name" not in style_format or not event_format or event_format[-1] != "Text":
        raise ValueError("An ASS subtitle has an unsupported style or event format.")
    # Editor metadata and credits are not rendering settings.
    rendering = {key: value for key, value in settings.items() if key in _ASS_HEADERS}
    rendering.setdefault("wrapstyle", "0")
    rendering.setdefault("kerning", "no")
    rendering.setdefault("collisions", "Normal")
    rendering.setdefault("scaledborderandshadow", "no")
    rendering = {key: value.casefold() for key, value in rendering.items()}
    identity = tuple(sorted(rendering.items()))
    return {"codec": codec, "key": (identity, tuple(sorted(style_format)), tuple(sorted(event_format))),
            "settings": settings, "style_format": style_format, "styles": styles,
            "event_format": event_format, "events": events}


def _play_resolution(rendering):
    """PlayRes with the defaults renderers use when a script leaves it out."""
    width, height = (int(float(rendering.get(key) or 0)) for key in ("playresx", "playresy"))
    if width <= 0 and height <= 0:
        return 384, 288
    if width <= 0:
        width = 1280 if height == 1024 else height * 4 // 3
    if height <= 0:
        height = 1024 if width == 1280 else width * 3 // 4
    return width, height


def _number(value):
    return f"{value:.3f}".rstrip("0").rstrip(".")


def _scale_overrides(block, x, y):
    def coordinates(match):
        values = match[2].split(",")
        if match[1] in {"clip", "iclip"} and len(values) != 4:
            *scale, drawing = values
            axis = iter(range(len(drawing)))
            points = re.sub(r"-?\d+(?:\.\d+)?",
                            lambda point: _number(float(point[0]) * (y if next(axis) % 2 else x)), drawing)
            return f"\\{match[1]}({','.join([*scale, points])})"
        count = 4 if match[1] in {"move", "clip", "iclip"} else 2
        scaled = [_number(float(value) * (y if index % 2 else x)) if index < count else value
                  for index, value in enumerate(values)]
        return f"\\{match[1]}({','.join(scaled)})"

    block = re.sub(r"\\(pos|move|org|i?clip)\s*\(([^)]*)\)", coordinates, block)
    # A signed \fs is relative to the current size and must stay as written.
    block = re.sub(r"\\fs(\d+(?:\.\d+)?)", lambda match: "\\fs" + _number(float(match[1]) * y), block)
    # shortcut: outlines take the vertical scale, so a 4:3 script on a 16:9 one gets a hair thinner sides.
    return re.sub(
        r"\\(fsp|[xy]?bord|[xy]?shad|pbo)(-?\d+(?:\.\d+)?)",
        lambda match: f"\\{match[1]}{_number(float(match[2]) * (x if match[1] in {'fsp', 'xbord', 'xshad'} else y))}", block)


def conform_document(document, base):
    """Rescale an ASS script to another script's resolution, or None if it would look different."""
    if document["key"] == base["key"]:
        return document
    if document["codec"] != base["codec"] or document["key"][1:] != base["key"][1:]:
        return None
    own, target = dict(document["key"][0]), dict(base["key"][0])
    if any(own.get(key) != target.get(key) for key in (
        "scaledborderandshadow", "kerning", "collisions", "timer", "layoutresx", "layoutresy",
    )):
        return None
    (own_x, own_y), (new_x, new_y) = _play_resolution(own), _play_resolution(target)
    x, y = new_x / own_x, new_y / own_y
    if abs(x - y) > 0.01 * y and any(re.search(r"\\p[1-9]", event["Text"]) for event in document["events"]):
        return None

    def margins(item):
        return {key: str(max(1, round(int(item[key]) * scale))) if int(item[key] or 0) > 0 else item[key]
                for key, scale in (("MarginL", x), ("MarginR", x), ("MarginV", y)) if key in item}

    try:
        styles = [
            dict(style, **margins(style), **{
                key: _number(float(style[key]) * scale)
                for key, scale in (("Fontsize", y), ("Spacing", x), ("Outline", y), ("Shadow", y)) if key in style
            }) for style in document["styles"]
        ]
        events = []
        for event in document["events"]:
            drawing = 0
            parts = []
            for part in re.split(r"(\{[^}]*\})", event["Text"]):
                if part.startswith("{"):
                    for match in re.finditer(r"\\p(\d+)", part):
                        drawing = int(match[1])
                    part = _scale_overrides(part, x, y)
                elif drawing:
                    part = re.sub(r"-?\d+(?:\.\d+)?", lambda match: _number(float(match[0]) * y), part)
                parts.append(part)
            text = "".join(parts)
            if own["wrapstyle"] != target["wrapstyle"] and "\\q" not in text:
                text = f"{{\\q{own['wrapstyle']}}}{text}"
            events.append(dict(event, **margins(event), Text=text))
    except ValueError:
        return None
    return dict(document, key=base["key"], styles=styles, events=events)


def _style_lookup(names, name):
    """Exact name first, then ignoring case, as subtitle renderers do."""
    return names.get(name) or next(
        (value for key, value in names.items() if key.casefold() == name.casefold()), None)


def join_documents(documents):
    codec = documents[0]["codec"]
    if any((doc["codec"], doc["key"]) != (codec, documents[0]["key"]) for doc in documents):
        raise ValueError("Subtitle formats or ASS rendering settings differ.")
    if codec == "subrip":
        events = sorted((event for doc in documents for event in doc["events"]), key=lambda event: event[0])
        return _srt_text(events)

    styles = []
    events = []
    for index, doc in enumerate(documents, 1):
        # Renderers use the last definition of a repeated style name.
        unique = {style["Name"]: style for style in doc["styles"]}
        if not unique:
            raise ValueError("An ASS subtitle defines no styles.")
        names = {name: f"Part{index}_{name}" for name in unique}
        fallback = names.get("Default") or next(iter(names.values()))
        styles.extend(dict(style, Name=names[name]) for name, style in unique.items())
        for original in doc["events"]:
            event = original.copy()
            event["Style"] = _style_lookup(names, event["Style"].removeprefix("*")) or fallback
            # Named resets inside override blocks must follow the renamed style.
            event["Text"] = re.sub(
                r"\{[^}]*\}",
                lambda block, names=names: _rename_resets(block[0], names),
                event["Text"],
            )
            events.append(event)
    base = documents[0]
    lines = ["[Script Info]"]
    lines.extend(f"{_ASS_HEADERS.get(key, key)}: {value}" for key, value in base["settings"].items())
    lines += ["[V4+ Styles]", "Format: " + ", ".join(base["style_format"])]
    lines.extend("Style: " + ",".join(style[key] for key in base["style_format"]) for style in styles)
    lines += ["[Events]", "Format: " + ", ".join(base["event_format"])]
    for event in sorted(events, key=lambda event: event["Start"]):
        lines.append("Dialogue: " + ",".join(
            _clock(event[key], ass=True) if key in {"Start", "End"} else event[key]
            for key in base["event_format"]
        ))
    return "\n".join(lines) + "\n"


def _rename_resets(block, names):
    def rename(match):
        # An unknown name resets to the line's own style.
        return "\\r" + (_style_lookup(names, match[1].strip()) or "")
    return re.sub(r"\\r([^\\}]+)", rename, block)


def rename_fonts(document, names):
    """Update ASS styles and inline font overrides to their episode font pack."""
    changed = False

    def rename(name):
        nonlocal changed
        vertical = name.startswith("@")
        replacement = names.get(name.removeprefix("@").strip().casefold())
        if replacement:
            changed = True
            return ("@" if vertical else "") + replacement
        return name

    for style in document["styles"]:
        if "Fontname" in style:
            style["Fontname"] = rename(style["Fontname"])
    for event in document["events"]:
        event["Text"] = re.sub(r"\{[^}]*\}", lambda block: re.sub(
            r"\\fn([^\\}]+)", lambda match: "\\fn" + rename(match[1]), block[0],
        ), event["Text"])
    return changed
