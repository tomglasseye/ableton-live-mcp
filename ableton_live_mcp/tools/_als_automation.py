"""Read and write Arrangement automation in saved ``.als`` sets (no MCP tools here).

Live's API cannot write Arrangement automation, so this edits the saved file. The
edit is a splice: only the bytes of the changed lanes differ, and everything else,
including plugin state, is copied through untouched. The result always goes to a new
file, because Live neither notices a set changing on disk nor keeps that change when
it next saves.

Layout rules below were checked against sets saved by Live 11.0 to 12.4:

- A parameter is any element with a ``Manual`` value and an ``AutomationTarget``.
  Lanes refer to that target's Id through ``EnvelopeTarget/PointeeId``.
- Continuous parameters also have a ``ModulationTarget`` and use ``FloatEvent``.
  On/off parameters use ``BoolEvent`` and lists of choices use ``EnumEvent``.
- Each lane opens with an event at ``DEFAULT_TIME`` holding its value from the start.
- Two events at one time make a jump.
- Faders and sends store linear gain (1.0 = 0 dB), and pan runs from -1 to 1.
- Ramps are straight in the control's on-screen position, not in the stored value, so
  a fade halfway from 0 to -12 dB is at -6 dB (checked by readback in Live 12.4.17).
"""

import bisect
import gzip
import math
import os
import zlib
from pathlib import Path
from xml.etree import ElementPath
from xml.parsers import expat

from . import _als_xml
from ._als_parse import _RACK_TAGS, _TRACK_KIND, _device_name, _fingerprint
from ._als_xml import _flag, _fnum, _val

DEFAULT_TIME = -63072000.0
MIN_DB = -70.0
_CURVE = ("CurveControl1X", "CurveControl1Y", "CurveControl2X", "CurveControl2Y")
# Live marks a control mapped to a rack macro with this otherwise impossible channel.
_MACRO_CHANNEL = 16
# Transport and clip storage. Their targets are not user-facing track parameters.
_SKIP = {"MainSequencer", "FreezeSequencer", "ClipSlotList", "AutomationLanes"}
# (dB, position) read back from Live 12.4.17 below the point where the fader becomes a
# straight 40 dB per unit. Other readings from the same set fall within 0.1 dB of these.
# fmt: off
_FADER_CURVE = [
    (-70, 0.00000), (-69.5, 0.00115), (-68.754, 0.00300), (-67.261, 0.00722),
    (-66.514, 0.00962), (-65.022, 0.01412), (-64.275, 0.01665), (-62.783, 0.02215),
    (-62.036, 0.02510), (-60.543, 0.03184), (-59.797, 0.03571), (-58.304, 0.04375),
    (-57.558, 0.04788), (-56.065, 0.05606), (-55.319, 0.06042), (-53.826, 0.06884),
    (-53.08, 0.07304), (-51.587, 0.08183), (-50.841, 0.08620), (-49.348, 0.09520),
    (-48.601, 0.09999), (-47.109, 0.10926), (-46.362, 0.11387), (-44.87, 0.12355),
    (-44.123, 0.12856), (-42.63, 0.13862), (-41.884, 0.14367), (-40.391, 0.15415),
    (-39.645, 0.15965), (-38.152, 0.17062), (-37.406, 0.17614), (-35.913, 0.18774),
    (-35.167, 0.19365), (-33.674, 0.20588), (-32.928, 0.21223), (-31.435, 0.22524),
    (-30.688, 0.23204), (-29.196, 0.24605), (-28.449, 0.25338), (-26.957, 0.26872),
    (-26.21, 0.27673), (-24.717, 0.29373), (-23.971, 0.30277), (-22.478, 0.32218),
    (-21.732, 0.33269), (-20.239, 0.35593), (-19.493, 0.36903), (-18, 0.40000),
]
_SEND_CURVE = [
    (-70, 0.00000), (-69.5, 0.00828), (-68.812, 0.01558), (-67.435, 0.02626),
    (-66.746, 0.03084), (-65.37, 0.03808), (-64.681, 0.04179), (-63.304, 0.04938),
    (-62.616, 0.05302), (-61.239, 0.06083), (-60.551, 0.06457), (-59.174, 0.07252),
    (-58.486, 0.07649), (-57.109, 0.08459), (-56.42, 0.08883), (-55.043, 0.09711),
    (-54.355, 0.10141), (-52.978, 0.11013), (-52.29, 0.11433), (-50.913, 0.12327),
    (-50.225, 0.12785), (-48.848, 0.13707), (-48.159, 0.14182), (-46.783, 0.15145),
    (-46.094, 0.15629), (-44.717, 0.16631), (-44.029, 0.17150), (-42.652, 0.18197),
    (-41.964, 0.18733), (-40.587, 0.19840), (-39.899, 0.20401), (-38.522, 0.21568),
    (-37.833, 0.22175), (-36.457, 0.23414), (-35.768, 0.24065), (-34.391, 0.25395),
    (-33.703, 0.26096), (-32.326, 0.27546), (-31.638, 0.28309), (-30.261, 0.29924),
    (-29.572, 0.30777), (-28.196, 0.32607), (-27.507, 0.33598), (-26.13, 0.35777),
    (-25.442, 0.36996), (-24.065, 0.39849), (-23.377, 0.41552), (-22, 0.45000),
]
# fmt: on
_EVENT_TAG = {"float": "FloatEvent", "bool": "BoolEvent", "enum": "EnumEvent"}


class Node:
    """An XML element that knows where it sits in the source bytes.

    Offers the part of ElementTree's interface the offline readers use. Unlike an
    ElementTree element it is always truthy, even without children.
    """

    __slots__ = ("tag", "attrib", "children", "start", "close")
    text = None

    def __init__(self, tag, attrib, start):
        self.tag, self.attrib, self.start = tag, attrib, start
        self.children, self.close = [], start

    def __iter__(self):
        return iter(self.children)

    def get(self, name, default=None):
        return self.attrib.get(name, default)

    def iter(self, tag=None):
        stack = [self]
        while stack:
            node = stack.pop()
            if tag in (None, "*", node.tag):
                yield node
            stack.extend(reversed(node.children))

    def find(self, path):
        return ElementPath.find(self, path)

    def findall(self, path):
        return ElementPath.findall(self, path)

    def end(self, data):
        """Offset just past the element."""
        # For <a/> expat reports the close position as the end of the tag itself.
        if (
            self.close > self.start
            and not self.children
            and data[self.close - 2 : self.close] == b"/>"
        ):
            return self.close
        return data.index(b">", self.close) + 1


def _parse(data):
    parser = expat.ParserCreate()
    top = Node("", {}, 0)
    stack = [top]

    def opened(tag, attrib):
        node = Node(tag, attrib, parser.CurrentByteIndex)
        stack[-1].children.append(node)
        stack.append(node)

    def closed(_tag):
        stack.pop().close = parser.CurrentByteIndex

    parser.StartElementHandler = opened
    parser.EndElementHandler = closed
    parser.Parse(data, True)
    return top.children[0]


def _read(path):
    """Return (bytes, root) of a set, or raise ValueError with a usable message."""
    limit = _als_xml.MAX_XML_BYTES
    if not path.is_file():
        raise ValueError(f"No file at {path}. Pass the full path to a .als file.")
    try:
        with gzip.open(path, "rb") as f:
            data = f.read(limit + 1)
    except (gzip.BadGzipFile, EOFError, zlib.error):
        raise ValueError(f"{path} is not a valid gzip-compressed .als file.") from None
    except OSError as e:
        raise ValueError(f"Could not read {path}: {e}") from None
    if len(data) > limit:
        raise ValueError(f"{path} decompresses past {limit // (1024 * 1024)} MB; refusing it.")
    try:
        root = _parse(data)
    except expat.ExpatError as e:
        raise ValueError(f"Could not parse the XML in {path}: {e}") from None
    if root.tag != "Ableton":
        raise ValueError(f"{path} is not an Ableton set (its root element is <{root.tag}>).")
    return data, root


def _tracks(root):
    """Yield (index, element) using inspect_als numbering; the main track is -1."""
    live_set = root.find("LiveSet") or root
    parent = live_set.find("Tracks")
    for i, track in enumerate(parent or ()):
        if track.tag in _TRACK_KIND:
            yield i, track
    main = live_set.find("MainTrack") or live_set.find("MasterTrack")
    if main is not None:
        yield -1, main


def _track_name(track):
    return _val(track.find("Name/EffectiveName")) or _val(track.find("Name/UserName")) or ""


# ── control scales ──


def _interpolate(x, pairs):
    """Straight-line lookup in pairs sorted by their first item."""
    i = min(max(bisect.bisect_right(pairs, (x, math.inf)), 1), len(pairs) - 1)
    (x0, y0), (x1, y1) = pairs[i - 1], pairs[i]
    return y0 + (y1 - y0) * (x - x0) / (x1 - x0)


def _gain_to_position(gain, curve, unity):
    db = 20 * math.log10(gain) if gain > 0 else MIN_DB
    if db >= curve[-1][0]:
        return unity + db / 40
    return _interpolate(max(db, MIN_DB), curve)


def _position_to_gain(position, curve, unity):
    if position >= curve[-1][1]:
        db = (position - unity) * 40
    else:
        db = _interpolate(position, [(y, x) for x, y in curve])
    return 10 ** (db / 20)


# name -> (stored value to on-screen position, and back)
_SCALES = {
    "linear": (float, float),
    "fader": (
        lambda v: _gain_to_position(v, _FADER_CURVE, 0.85),
        lambda x: _position_to_gain(x, _FADER_CURVE, 0.85),
    ),
    "send": (
        lambda v: _gain_to_position(v, _SEND_CURVE, 1.0),
        lambda x: _position_to_gain(x, _SEND_CURVE, 1.0),
    ),
}


def _scale(key, elem_tag, limits):
    """Name of the scale ramps follow, or None where it has not been established."""
    if key == "volume":
        return "fader"
    if key.startswith("send:"):
        return "send"
    if key.startswith("pan") or limits is not None:
        return "linear"
    # Live hands plugins and macros over in the same units it stores.
    if elem_tag == "ParameterValue" or elem_tag.startswith("MacroControls."):
        return "linear"
    return None


# ── parameters ──


def _slack(low, high):
    """Stored limits are 32-bit, so a value meant to be the limit can miss by a hair."""
    return 1e-5 * max(abs(low), abs(high), high - low)


def _describe(elem, key, label, limits=None):
    """Describe one automatable parameter, or return None if elem is not one.

    limits is the element holding MinValue/MaxValue for Max for Live parameters, whose
    MidiControllerRange is a 0-1 placeholder rather than the parameter's range.
    """
    target, manual = elem.find("AutomationTarget"), elem.find("Manual")
    if target is None or manual is None:
        return None
    raw = _val(manual)
    if raw in ("true", "false"):
        kind = "bool"
    else:
        kind = "float" if elem.find("ModulationTarget") is not None else "enum"
    value = float(raw == "true") if kind == "bool" else _fnum(manual)
    low, high = (0.0, 1.0) if kind == "bool" else (None, None)
    span = elem.find("MidiControllerRange")
    if limits is not None:
        low, high = _fnum(limits.find("MinValue")), _fnum(limits.find("MaxValue"))
    elif kind != "bool" and span is not None:
        low, high = _fnum(span.find("Min")), _fnum(span.find("Max"))
    blocked = None
    if _fnum(elem.find("KeyMidi/Channel")) == _MACRO_CHANNEL:
        blocked = "it is mapped to a rack macro; automate the macro instead"
    elif value is None or low is None or high is None or low >= high:
        blocked = "the set does not store its range"
    elif not low - _slack(low, high) <= value <= high + _slack(low, high):
        blocked = "its current value is outside the range the set stores"
    return {
        "key": key,
        "label": label,
        "type": kind,
        "value": value,
        "min": low,
        "max": high,
        "target": target.get("Id"),
        "blocked": blocked,
        "scale": _scale(key, elem.tag, limits),
    }


def _device_parameters(device, prefix, label):
    """Walk one device, including rack chains, yielding its parameters."""
    macros = {
        c.tag.rsplit(".", 1)[1]: _val(c)
        for c in device
        if c.tag.startswith("MacroDisplayNames.") and _val(c)
    }

    def walk(elem, key, names):
        counts = {}
        for child in elem:
            tag, limits = child.tag, None
            if tag in _SKIP:
                continue
            if tag in ("Branches", "ReturnBranches") and device.tag in _RACK_TAGS:
                noun = "chain" if tag == "Branches" else "return chain"
                for i, chain in enumerate(child):
                    yield from walk(chain, f"{key}/{noun}:{i}", [*names, f"{noun} {i}"])
                continue
            if tag == "Devices":
                for i, nested in enumerate(child):
                    yield from _device_parameters(
                        nested,
                        f"{key}/device:{i}",
                        " > ".join([*names, _device_name(nested)]),
                    )
                continue
            if tag.startswith("Plugin") and tag.endswith("Parameter"):
                # Plugin parameters Live knows about but the user never exposed.
                if _val(child.find("ParameterId")) == "-1":
                    continue
                name = _val(child.find("ParameterName")) or tag
                child = child.find("ParameterValue") or child
            elif tag.startswith("MxD") and tag.endswith("Parameter"):  # Max for Live
                name, limits = _val(child.find("Name")) or tag, child
                child = child.find("Timeable") or child
            elif tag.endswith("DeviceChain"):
                yield from walk(child, key, names)  # wrapper only; adds nothing to the key
                continue
            else:
                name = tag
            counts[name] = counts.get(name, 0) + 1
            step = name if counts[name] == 1 else f"{name} #{counts[name]}"
            shown = step
            if tag.startswith("MacroControls."):
                shown = macros.get(tag.rsplit(".", 1)[1], step)
            found = _describe(child, f"{key}/{step}", " > ".join([*names, shown]), limits)
            if found:
                yield found
            elif child.children:
                yield from walk(child, f"{key}/{step}", [*names, shown])

    yield from walk(device, prefix, [label])


def _parameters(track, return_names):
    """Yield every automatable parameter of a track, mixer first."""
    mixer = track.find("DeviceChain/Mixer")
    main = _TRACK_KIND[track.tag] == "master"
    if mixer is not None:
        split = _val(mixer.find("PanMode")) == "1"
        strip = [("volume", "Volume", "Volume")]
        if split:
            strip += [
                ("pan left", "SplitStereoPanL", "Pan left"),
                ("pan right", "SplitStereoPanR", "Pan right"),
            ]
        else:
            strip.append(("pan", "Pan", "Pan"))
        if not main:
            strip += [
                ("active", "Speaker", "Track on/off"),
                ("crossfade", "CrossFadeState", "Crossfade assign (0 A, 1 none, 2 B)"),
            ]
        for key, tag, label in strip:
            elem = mixer.find(tag)
            found = _describe(elem, key, label) if elem is not None else None
            if found:
                yield found
        for i, holder in enumerate(mixer.find("Sends") or ()):
            send = holder.find("Send")
            name = return_names[i] if i < len(return_names) else str(i)
            found = _describe(send, f"send:{i}", f"Send to {name}") if send is not None else None
            if found:
                yield found
    chain = track.find("DeviceChain/DeviceChain/Devices") or track.find("DeviceChain/Devices")
    for i, device in enumerate(chain or ()):
        yield from _device_parameters(device, f"device:{i}", _device_name(device))


def _is_gain(key):
    """Whether a parameter is a fader or send, which store linear gain."""
    return key == "volume" or key.startswith("send:") or key.endswith("/MixerDevice/Volume")


# ── lanes ──


def _events(envelope):
    """[(time, value, curved, node)] for a lane, in file order."""
    holder = envelope.find("Automation/Events")
    out = []
    for node in holder or ():
        raw = node.get("Value")
        try:
            value = float(raw == "true") if raw in ("true", "false") else float(raw)
            out.append(
                (float(node.get("Time")), value, any(c in node.attrib for c in _CURVE), node)
            )
        except (TypeError, ValueError):
            raise ValueError(f"Unrecognized automation event <{node.tag}>") from None
    return out


def _lanes(track):
    """Map of automation target Id to its envelope element."""
    holder = track.find("AutomationEnvelopes/Envelopes")
    return {
        target: envelope
        for envelope in holder or ()
        if (target := _val(envelope.find("EnvelopeTarget/PointeeId"))) is not None
    }


def read_automation(path, track_index=None, query=None):
    """Lanes of the set, or of one track along with everything else it could automate."""
    source = Path(path).expanduser().resolve()
    _, root = _read(source)
    tracks = list(_tracks(root))
    returns = [_track_name(t) for _, t in tracks if t.tag == "ReturnTrack"]
    if track_index is not None and track_index not in [i for i, _ in tracks]:
        raise ValueError(f"No track at index {track_index}; use inspect_als(view='summary').")
    out = []
    for index, track in tracks:
        if track_index is not None and index != track_index:
            continue
        lanes, rows = _lanes(track), []
        for p in _parameters(track, returns):
            envelope = lanes.get(p["target"])
            if envelope is None and track_index is None:
                continue
            if query and query.lower() not in f"{p['key']} {p['label']}".lower():
                continue
            row = {k: p[k] for k in ("key", "label", "type", "value", "min", "max")}
            if p["blocked"]:
                row["not_writable"] = p["blocked"]
            if envelope is not None:
                events = [e for e in _events(envelope) if e[0] > DEFAULT_TIME]
                row["points"] = [
                    {"time": t, "value": v, **({"curved": True} if c else {})}
                    for t, v, c, _ in events
                ]
            rows.append(row)
        if rows or track_index is not None:
            out.append({"index": index, "name": _track_name(track), "parameters": rows})
    return {"path": str(source), "tracks": out}


# ── writing ──


def _close(a, b):
    return math.isclose(a, b, rel_tol=1e-7, abs_tol=1e-9)


def _native(value, unit, p, where):
    """Convert one requested value to what Live stores, refusing anything out of range."""
    if not math.isfinite(value):
        raise ValueError(f"{where}: values must be finite numbers")
    given = value
    if unit == "db":
        if not _is_gain(p["key"]):
            raise ValueError(f"{where}: unit 'db' only applies to volume and sends")
        if value < MIN_DB:
            raise ValueError(
                f"{where}: {given} dB is below Live's floor; use {MIN_DB:g} for silence"
            )
        value = 10 ** (value / 20)
    elif unit == "log2":
        if value <= 0:
            raise ValueError(f"{where}: unit 'log2' needs values above 0")
        value = math.log2(value)
    if p["type"] != "float" and value != int(value):
        raise ValueError(f"{where}: this parameter only takes whole numbers")
    low, high = p["min"], p["max"]
    slack = _slack(low, high)
    if not low - slack <= value <= high + slack:
        raise ValueError(
            f"{where}: {given} is outside this parameter's range ({low:g} to {high:g} native)"
        )
    return min(max(value, low), high)


def _points(lane, p, where):
    stepped = p["type"] != "float"
    out = []
    for point in lane["points"]:
        extra = set(point) - {"time", "value"}
        if extra or len(point) != 2:
            raise ValueError(f"{where}: each point needs exactly 'time' and 'value'")
        time = float(point["time"])
        if not math.isfinite(time) or time < 0:
            raise ValueError(f"{where}: point times are beats from 0, the start of the song")
        out.append((time, _native(float(point["value"]), lane.get("unit", "native"), p, where)))
    if not out:
        raise ValueError(f"{where}: needs at least one point")
    times = [t for t, _ in out]
    if times != sorted(times):
        raise ValueError(f"{where}: points must be in time order")
    allowed = 1 if stepped else 2
    if any(times.count(t) > allowed for t in set(times)):
        raise ValueError(
            f"{where}: at most {allowed} point{'s' * (allowed > 1)} can share one time"
        )
    return out


def _value_at(old, time, side, scale):
    """Value of a continuous lane just before or after a time."""
    here = [e for e in old if e[0] == time]
    if here:
        return here[0 if side == "before" else -1][1]
    left = [e for e in old if e[0] < time]
    right = [e for e in old if e[0] > time]
    if not left:
        return right[0][1]
    if not right or _close(left[-1][1], right[0][1]) and not left[-1][2]:
        return left[-1][1]
    (t0, v0, curved, _), (t1, v1, *_rest) = left[-1], right[0]
    if curved:
        raise ValueError(
            f"beat {time:g} falls inside a curved segment; start and end the edit on "
            f"existing points (this curve runs from beat {t0:g} to {t1:g})"
        )
    if scale is None:
        raise ValueError(
            f"beat {time:g} falls partway along a ramp, and how Live shapes ramps for this "
            f"parameter is not known; start and end the edit on existing points (this ramp "
            f"runs from beat {t0:g} to {t1:g})"
        )
    to_position, to_value = _SCALES[scale]
    x0, x1 = to_position(v0), to_position(v1)
    return to_value(x0 + (x1 - x0) * (time - t0) / (t1 - t0))


def _merge(old, new, stepped, after, scale):
    """Combine a lane with new points, leaving time outside them sounding the same.

    Returns [(time, value, source node or None)]. A source node is copied verbatim.
    """
    first, last = new[0][0], new[-1][0]
    head = [(t, v, node) for t, v, _, node in old if t < first]
    tail = [(t, v, node) for t, v, _, node in old if t > last]
    body = [(t, v, None) for t, v in new]
    if stepped:
        return head + body + tail
    before = _value_at(old, first, "before", scale)
    if not _close(before, body[0][1]):
        body.insert(0, (first, before, None))
    if after == "restore":
        resume = _value_at(old, last, "after", scale)
        at_last = [e for e in old if e[0] == last]
        if at_last and at_last[-1][2]:  # keep the curve that starts here
            body.append((last, resume, at_last[-1][3]))
        elif not _close(resume, body[-1][1]):
            body.append((last, resume, None))
    elif tail and not _close(tail[0][1], body[-1][1]):
        body.append((tail[0][0], body[-1][1], None))
    merged = head + body + tail
    # Live shows a jump as two events; anything between them has no duration.
    return [
        e
        for i, e in enumerate(merged)
        if not (0 < i < len(merged) - 1 and merged[i - 1][0] == e[0] == merged[i + 1][0])
    ]


def _number(value):
    return f"{value:.10g}"


def _render_events(events, kind, indent, newline, data):
    used = [int(n.get("Id")) for *_, n in events if n is not None and (n.get("Id") or "").isdigit()]
    next_id = max(used, default=-1) + 1
    lines = []
    for time, value, node in events:
        if node is not None:
            lines.append(indent + data[node.start : node.end(data)].decode("utf-8"))
            continue
        shown = ("true" if value else "false") if kind == "bool" else _number(value)
        if kind == "enum":
            shown = str(int(value))
        lines.append(
            f'{indent}<{_EVENT_TAG[kind]} Id="{next_id}" Time="{_number(time)}" Value="{shown}" />'
        )
        next_id += 1
    return newline.join(lines)


def _indent(data, offset):
    """Whitespace before an element on its line, or None when it shares the line."""
    line = data[data.rfind(b"\n", 0, offset) + 1 : offset].decode("utf-8")
    return line if not line.strip() else None


def _envelope_xml(envelope_id, target, events, indent, newline):
    rows = [
        (0, f'<AutomationEnvelope Id="{envelope_id}">'),
        (1, "<EnvelopeTarget>"),
        (2, f'<PointeeId Value="{target}" />'),
        (1, "</EnvelopeTarget>"),
        (1, "<Automation>"),
        (2, "<Events>"),
        (None, events),
        (2, "</Events>"),
        (2, "<AutomationTransformViewState>"),
        (3, '<IsTransformPending Value="false" />'),
        (3, "<TimeAndValueTransforms />"),
        (2, "</AutomationTransformViewState>"),
        (1, "</Automation>"),
        (0, "</AutomationEnvelope>"),
    ]
    return newline.join(x if d is None else indent + "\t" * d + x for d, x in rows)


def _refill(data, node, content, newline):
    """Replacement bytes for a container element whose children become content."""
    indent = _indent(data, node.start) or ""
    return (
        node.start,
        node.end(data),
        f"<{node.tag}>{newline}{content}{newline}{indent}</{node.tag}>".encode(),
    )


def _plan(data, root, lanes):
    """Validate every lane, then return (splices, report, expected). Edits nothing."""
    newline = "\r\n" if b"\r\n" in data[:4096] else "\n"
    tracks = dict(_tracks(root))
    returns = [_track_name(t) for t in tracks.values() if t.tag == "ReturnTrack"]
    params, seen, splices, report, expected, created = {}, set(), [], [], [], {}
    for n, lane in enumerate(lanes):
        index, key = lane["track_index"], lane["parameter"]
        track = tracks.get(index)
        if track is None:
            raise ValueError(f"lanes[{n}]: no track at index {index}; see inspect_als")
        name = _track_name(track)
        where = f"lanes[{n}] ({name!r} {key!r})"
        guard = lane.get("expected_track_name")
        if guard is not None and guard != name:
            raise ValueError(f"lanes[{n}]: track {index} is {name!r}, not {guard!r}")
        if _flag(track.find("Freeze")):
            raise ValueError(f"{where}: the track is frozen; unfreeze it and save first")
        if index not in params:
            params[index] = {p["key"]: p for p in _parameters(track, returns)}
        p = params[index].get(key)
        if p is None:
            raise ValueError(
                f"{where}: no such parameter. Copy a key from "
                f"inspect_als(view='automation', track_index={index})."
            )
        if (index, key) in seen:
            raise ValueError(f"{where}: listed twice; put all its points in one lane")
        seen.add((index, key))
        if p["blocked"]:
            raise ValueError(f"{where}: cannot be automated because {p['blocked']}")

        stepped = p["type"] != "float"
        after = lane.get("after") or ("hold" if stepped else "restore")
        if stepped and after == "restore":
            raise ValueError(f"{where}: on/off and choice parameters only support after='hold'")
        new = _points(lane, p, where)
        if after == "restore" and new[0][0] == new[-1][0]:
            raise ValueError(
                f"{where}: with after='restore' the points must span some time; "
                "add an end point or use after='hold'"
            )
        envelope = _lanes(track).get(p["target"])
        old = _events(envelope) if envelope is not None else []
        tag = _EVENT_TAG[p["type"]]
        if any(node.tag != tag for *_, node in old):
            raise ValueError(f"{where}: its existing lane is not the expected {tag} type")
        if [e[0] for e in old] != sorted(e[0] for e in old):
            raise ValueError(f"{where}: its existing points are out of order")
        base = old or [(DEFAULT_TIME, p["value"], False, None)]
        try:
            merged = _merge(base, new, stepped, after, p["scale"])
        except ValueError as e:
            raise ValueError(f"{where}: {e}") from None

        if envelope is not None:
            events = envelope.find("Automation/Events")
            if events is None:
                raise ValueError(f"{where}: its existing lane has no event list")
            indent = (_indent(data, events.start) or "") + "\t"
            text = _render_events(merged, p["type"], indent, newline, data)
            splices.append(_refill(data, events, text, newline))
        else:
            holder = track.find("AutomationEnvelopes/Envelopes")
            if holder is None:
                raise ValueError(f"{where}: the track has no automation container")
            created.setdefault(index, (holder, []))[1].append((p, merged))
        expected.append((index, key, [(t, v) for t, v, _ in merged]))
        kept = sum(node is not None for *_, node in merged)
        report.append(
            {
                "track_index": index,
                "track": name,
                "parameter": key,
                "label": p["label"],
                "lane": "updated" if envelope is not None else "created",
                "points_added": len(merged) - kept - (not old),
                "points_removed": len(old) - kept,
            }
        )

    for holder, new_lanes in created.values():
        ids = [int(e.get("Id")) for e in holder if (e.get("Id") or "").isdigit()]
        outer = _indent(data, holder.start) or ""
        indent = outer + "\t"
        blocks = [
            _envelope_xml(
                max(ids, default=-1) + 1 + i,
                p["target"],
                _render_events(merged, p["type"], indent + "\t\t\t", newline, data),
                indent,
                newline,
            )
            for i, (p, merged) in enumerate(new_lanes)
        ]
        text = newline.join(blocks)
        if holder.children:
            at = holder.children[-1].end(data)
            splices.append((at, at, (newline + text).encode()))
        else:
            splices.append(_refill(data, holder, text, newline))
    return splices, report, expected


def _splice(data, splices):
    out, at = [], 0
    for start, end, content in sorted(splices, key=lambda s: s[:2]):
        if start < at:
            raise RuntimeError("Overlapping automation edits; nothing was written")
        out += [data[at:start], content]
        at = end
    return b"".join([*out, data[at:]])


def _verify(data, expected):
    """Reread the edited set and confirm each lane holds exactly what was planned."""
    tracks = dict(_tracks(_parse(data)))
    returns = [_track_name(t) for t in tracks.values() if t.tag == "ReturnTrack"]
    for index, key, events in expected:
        track = tracks[index]
        target = next(p["target"] for p in _parameters(track, returns) if p["key"] == key)
        got = [(t, v) for t, v, *_ in _events(_lanes(track)[target])]
        if len(got) != len(events) or not all(
            _close(a, c) and _close(b, d) for (a, b), (c, d) in zip(got, events, strict=True)
        ):
            raise RuntimeError(f"Readback of {key!r} did not match; nothing was written")


def write_automation(path, output_path, lanes):
    """Write lanes into a copy of the set. The source file is never modified."""
    source = Path(path).expanduser().resolve()
    output = Path(output_path).expanduser()
    if not output.is_absolute():
        output = source.parent / output
    if output.suffix.lower() != ".als":
        raise ValueError("output_path must end in .als")
    if os.path.lexists(output):
        raise ValueError(f"{output} already exists; choose a new name. Nothing was written.")
    if not output.parent.is_dir():
        raise ValueError(f"No folder at {output.parent}")
    if not lanes:
        raise ValueError("lanes needs at least one entry")
    before = _fingerprint(source)
    data, root = _read(source)
    splices, report, expected = _plan(data, root, lanes)
    edited = _splice(data, splices)
    _verify(edited, expected)
    packed = gzip.compress(edited, mtime=0)
    if _fingerprint(source) != before:
        raise ValueError("The .als file changed while reading it; retry after saving completes")
    try:
        with open(output, "xb") as f:
            f.write(packed)
    except FileExistsError:
        raise ValueError(f"{output} already exists; choose a new name.") from None
    except OSError as e:
        output.unlink(missing_ok=True)
        raise ValueError(f"Could not write {output}: {e}") from None
    result = {"source": str(source), "output": str(output), "lanes": report}
    if output.parent.resolve() != source.parent:
        result["warning"] = (
            "The copy is outside the original project folder, so Live may not find samples "
            "it locates relative to that folder."
        )
    return result
