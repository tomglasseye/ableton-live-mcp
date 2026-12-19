"""Arrangement automation in saved sets: what changes, and above all what does not.

The set below copies the element shapes Live 12.4 writes, including its tab
indentation. Expected curves come from `sample`, a separate reading of the saved
lane, so the tests do not trust the writer's own idea of a lane.
"""

import asyncio
import difflib
import gzip
import math
import random
from xml.etree import ElementTree as ET

import pytest

from ableton_live_mcp.app import mcp
from ableton_live_mcp.tools import offline

START = "-63072000"


def param(tag, target, value, low=0, high=1, kind="float", extra=""):
    if kind == "bool":
        body = f'<AutomationTarget Id="{target}" /><MidiCCOnOffThresholds />'
    else:
        body = (
            f'<MidiControllerRange><Min Value="{low}" /><Max Value="{high}" />'
            f'</MidiControllerRange><AutomationTarget Id="{target}" />'
        )
        if kind == "float":
            body += f'<ModulationTarget Id="{target}9" />'
    return f'<{tag}><LomId Value="0" />{extra}<Manual Value="{value}" />{body}</{tag}>'


def lane(target, events, tag="FloatEvent"):
    rows = "".join(
        f'\n\t\t\t\t\t\t<{tag} Id="{i + 5}" Time="{t}" Value="{v}"{rest} />'
        for i, (t, v, rest) in enumerate(events)
    )
    return (
        f'<AutomationEnvelope Id="3">\n\t\t\t\t<EnvelopeTarget><PointeeId Value="{target}" />'
        f"</EnvelopeTarget>\n\t\t\t\t<Automation>\n\t\t\t\t\t<Events>{rows}\n\t\t\t\t\t</Events>"
        "\n\t\t\t\t</Automation>\n\t\t\t</AutomationEnvelope>"
    )


def track(tag, name, base, lanes="", devices="", freeze="false"):
    envelopes = f"<Envelopes>\n\t\t\t{lanes}\n\t\t</Envelopes>" if lanes else "<Envelopes />"
    mixer = (
        param("Speaker", base + 1, "true", kind="bool")
        + '<PanMode Value="0" />'
        + param("Volume", base + 2, 1, 0.0003162277571, 1.99526238)
        + param("Pan", base + 3, 0, -1, 1)
        + param("CrossFadeState", base + 4, 1, 0, 2, kind="enum")
        + "<Sends><TrackSendHolder>"
        + param("Send", base + 5, 0.0003162277571, 0.0003162277571, 1)
        + "</TrackSendHolder></Sends>"
    )
    return f"""
	<{tag} Id="{base}">
		<Name><EffectiveName Value="{name}" /></Name>
		<AutomationEnvelopes>
		{envelopes}
		</AutomationEnvelopes>
		<Freeze Value="{freeze}" />
		<DeviceChain><Mixer>{mixer}</Mixer>
		<MainSequencer>{param("On", base + 6, "true", kind="bool")}</MainSequencer>
		<DeviceChain><Devices>{devices}</Devices></DeviceChain></DeviceChain>
	</{tag}>"""


def plugin_param(name, number, target, value, low, high):
    return (
        f'<PluginFloatParameter Id="0"><ParameterName Value="{name}" />'
        f'<ParameterId Value="{number}" />'
        + param("ParameterValue", target, value, low, high)
        + "</PluginFloatParameter>"
    )


CURVED = ' CurveControl1X="0.6" CurveControl1Y="0.1" CurveControl2X="0.9" CurveControl2Y="0.4"'
MACRO = '<KeyMidi><Channel Value="16" /></KeyMidi>'
PLUGIN = (
    "<PluginDevice>"
    + param("On", 201, "true", kind="bool")
    + '<PluginDesc><Vst3PluginInfo><Name Value="EQ &lt;A&gt; > B" /></Vst3PluginInfo></PluginDesc>'
    + "<ParameterList>"
    + plugin_param("Freq", 7, 202, 5, 3.321928, 14.872675)
    + plugin_param("Freq", 8, 203, 6, 3.321928, 14.872675)
    + plugin_param("", -1, 204, 0, 0, 1)
    + "</ParameterList></PluginDevice>"
)
RACK = (
    '<AudioEffectGroupDevice><MacroDisplayNames.0 Value="Wash" />'
    + param("MacroControls.0", 210, 64, 0, 127)
    + "<Branches><AudioEffectBranch><DeviceChain><AudioToAudioDeviceChain><Devices><Compressor2>"
    + param("Threshold", 211, 0.5, 0.0003, 1.99)
    + param("Ratio", 212, 4, 1, 20, extra=MACRO)
    + "</Compressor2></Devices></AudioToAudioDeviceChain></DeviceChain>"
    + f"<MixerDevice>{param('Volume', 213, 1, 0.0003162277571, 1.99526238)}</MixerDevice>"
    + "</AudioEffectBranch></Branches></AudioEffectGroupDevice>"
)
MAX = (
    '<MxDeviceAudioEffect><PatchRef><Value><FileRef><Name Value="Wobbler.amxd" /></FileRef>'
    "</Value></PatchRef>"
    + param("On", 220, "true", kind="bool")
    + '<MxDFloatParameter Id="0"><Name Value="Dry/Wet" /><MinValue Value="0" />'
    + f'<MaxValue Value="100" />{param("Timeable", 221, 100)}</MxDFloatParameter>'
    + "</MxDeviceAudioEffect>"
)
SET = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<Ableton MajorVersion="5" MinorVersion="12.0_12402" Creator="Ableton Live 12.4.17">\n'
    "<LiveSet>\n\t<Tracks>"
    + track("AudioTrack", "Drums é", 100, devices=PLUGIN + RACK + MAX)
    + track(
        "GroupTrack",
        "Pads",
        300,
        lane(
            302,
            [(START, 0.5, ""), (64, 0.5, ""), (128, 1, ""), (256, 1, CURVED), (320, 0.2, "")],
        )
        + lane(
            303,
            [(START, 0.5, ""), (64, 0.5, ""), (128, 1, ""), (256, 1, CURVED), (320, 0.2, "")],
        ),
    )
    + track(
        "MidiTrack",
        "Lead",
        400,
        lane(401, [(START, "true", ""), (32, "false", ""), (96, "true", "")], "BoolEvent"),
    )
    + track("AudioTrack", "Ice", 500, freeze="true")
    + track("ReturnTrack", "A-Reverb", 600)
    + "\n\t</Tracks>"
    + track("MainTrack", "Main", 700)
    + "\n</LiveSet>\n</Ableton>\n"
)


@pytest.fixture
def als(tmp_path):
    path = tmp_path / "Song.als"
    path.write_bytes(gzip.compress(SET.encode()))
    return path


def write(als, *lanes, out="Song auto.als"):
    return offline.write_als_automation(str(als), out, list(lanes))


def text(path):
    return gzip.decompress(path.read_bytes()).decode()


def events(path, target):
    found = [
        e
        for e in ET.fromstring(text(path)).iter("AutomationEnvelope")
        if e.find("EnvelopeTarget/PointeeId").get("Value") == str(target)
    ]
    assert len(found) == 1
    return [(float(e.get("Time")), e.get("Value")) for e in found[0].find("Automation/Events")]


def sample(points, time):
    """Straight-line value at a time that is not exactly on a point."""
    points = [(t, float(v)) for t, v in points]
    if time > points[-1][0]:
        return points[-1][1]
    i = next(i for i, (t, _) in enumerate(points) if t > time)
    (t0, v0), (t1, v1) = points[i - 1], points[i]
    return v0 + (v1 - v0) * (time - t0) / (t1 - t0)


def test_new_volume_lane_in_db_returns_to_the_fader_level(als):
    original = als.read_bytes()
    result = write(
        als,
        {
            "track_index": 0,
            "parameter": "volume",
            "unit": "db",
            "points": [{"time": 16, "value": 0}, {"time": 32, "value": -70}],
        },
    )
    out = als.with_name("Song auto.als")
    assert result["output"] == str(out) and "warning" not in result
    assert result["lanes"][0]["lane"] == "created"
    got = events(out, 102)
    assert got[0] == (-63072000.0, "1")  # Live's opening event holds the fader value
    assert sample(got, 5) == 1
    assert sample(got, 31.999) == pytest.approx(0.000316, abs=1e-3)
    assert sample(got, 33) == 1
    assert als.read_bytes() == original
    # Every original line survives; only the empty container was opened up.
    diff = difflib.ndiff(SET.splitlines(), text(out).splitlines())
    assert [d for d in diff if d.startswith("- ")] == ["- \t\t<Envelopes />"]


def test_hold_keeps_the_last_value_to_the_end(als):
    write(
        als,
        {
            "track_index": 0,
            "parameter": "pan",
            "after": "hold",
            "points": [{"time": 8, "value": -1}, {"time": 16, "value": 1}],
        },
    )
    got = events(als.with_name("Song auto.als"), 103)
    assert sample(got, 4) == 0 and sample(got, 12) == 0 and sample(got, 1000) == 1


def db(value):
    return 20 * math.log10(float(value))


@pytest.mark.parametrize(
    ("key", "top", "readings"),
    [
        # Pairs read from Live 12.4.17: a known level and the control position it showed.
        (
            "volume",
            0.85,
            [(-3, 0.775), (-50.094, 0.090816), (-29.942, 0.239001), (-20.986, 0.343881)],
        ),
        (
            "send:0",
            1.0,
            [(-5.25, 0.86875), (-51.601, 0.118883), (-33.014, 0.268104), (-24.754, 0.383396)],
        ),
    ],
)
def test_joins_to_an_existing_fade_match_the_level_live_plays(tmp_path, key, top, readings):
    target = 802 if key == "volume" else 805
    # A fade over the whole control, so beat / 100 is the position Live shows.
    fade = lane(
        target, [(START, 0.0003162277571, ""), (0, 0.0003162277571, ""), (top * 100, 1, "")]
    )
    source = tmp_path / "fade.als"
    xml = SET.replace("\t<Tracks>", "\t<Tracks>" + track("AudioTrack", "T", 800, fade), 1)
    source.write_bytes(gzip.compress(xml.encode()))
    for n, (level, position) in enumerate(readings):
        beat = position * 100
        points = [{"time": beat, "value": 0.5}, {"time": top * 100, "value": 0.5}]
        write(source, {"track_index": 0, "parameter": key, "points": points}, out=f"{n}.als")
        joined = events(tmp_path / f"{n}.als", target)[2]
        assert joined[0] == pytest.approx(beat)
        assert db(joined[1]) == pytest.approx(level, abs=0.1)


def test_ramps_on_knobs_with_an_unknown_scale_are_only_edited_at_their_points(tmp_path):
    ramp = lane(211, [(START, 0.5, ""), (16, 0.5, ""), (32, 1, "")])
    source = tmp_path / "ramp.als"
    xml = SET.replace("<Envelopes />", f"<Envelopes>{ramp}</Envelopes>", 1)
    source.write_bytes(gzip.compress(xml.encode()))
    edit = {"track_index": 0, "parameter": "device:1/chain:0/device:0/Threshold"}

    def span(a, b):
        return edit | {"points": [{"time": a, "value": 0.7}, {"time": b, "value": 0.7}]}

    with pytest.raises(ValueError, match="partway along a ramp"):
        write(source, span(20, 32), out="a.als")
    write(source, span(8, 16), out="b.als")  # flat, so there is nothing to work out
    write(source, span(16, 32), out="c.als")


def test_edit_inside_a_slope_leaves_the_rest_of_the_slope_alone(als):
    write(
        als,
        {
            "track_index": 1,
            "parameter": "pan",
            "points": [{"time": 80, "value": 0.1}, {"time": 96, "value": 0.1}],
        },
    )
    before = events(als, 303)
    after = events(als.with_name("Song auto.als"), 303)
    for t in (1, 63, 70, 79.9, 96.1, 110, 127, 200):
        assert sample(after, t) == pytest.approx(sample(before, t), abs=1e-6)
    assert sample(after, 88) == pytest.approx(0.1)
    assert CURVED in text(als.with_name("Song auto.als"))


def test_hold_on_an_existing_lane_stops_at_its_next_point(als):
    write(
        als,
        {
            "track_index": 1,
            "parameter": "volume",
            "after": "hold",
            "points": [{"time": 70, "value": 0.3}],
        },
    )
    got = events(als.with_name("Song auto.als"), 302)
    assert sample(got, 127.9) == pytest.approx(0.3) and sample(got, 128.1) == pytest.approx(1)


def test_random_edits_only_change_the_time_they_cover(als, tmp_path):
    rng = random.Random(7)
    for n in range(150):
        old = [(START, rng.random(), "")] + [
            (t, rng.random(), "")
            for t in sorted(rng.choices(range(0, 200, 10), k=rng.randint(0, 9)))
        ]
        # Live never stores more than two events at one time.
        old = [e for i, e in enumerate(old) if i < 2 or old[i - 2][0] != e[0]]
        xml = SET.replace(
            "\t<Tracks>", "\t<Tracks>" + track("AudioTrack", "T", 800, lane(803, old)), 1
        )
        source = tmp_path / f"r{n}.als"
        source.write_bytes(gzip.compress(xml.encode()))
        times = sorted(rng.sample(range(0, 200, 5), rng.randint(2, 6)))
        new = [(t, rng.uniform(-1, 1)) for t in times]
        points = [{"time": t, "value": v} for t, v in new]
        write(source, {"track_index": 0, "parameter": "pan", "points": points}, out=f"o{n}.als")
        before, after = events(source, 803), events(tmp_path / f"o{n}.als", 803)
        assert [t for t, _ in after] == sorted(t for t, _ in after)
        assert all([t for t, _ in after].count(x) <= 2 for x, _ in after)
        for t in (x + 0.5 for x in range(0, 210)):
            want = sample(new, t) if times[0] < t < times[-1] else sample(before, t)
            assert sample(after, t) == pytest.approx(want, abs=1e-6), (n, t)


def test_on_off_lanes_switch_and_hold(als):
    write(
        als,
        {
            "track_index": 2,
            "parameter": "active",
            "points": [{"time": 64, "value": 1}, {"time": 72, "value": 0}],
        },
        {
            "track_index": 0,
            "parameter": "device:0/On",
            "points": [{"time": 4, "value": 0}, {"time": 8, "value": 1}],
        },
        {"track_index": 0, "parameter": "crossfade", "points": [{"time": 4, "value": 2}]},
    )
    out = als.with_name("Song auto.als")
    assert events(out, 401)[1:] == [(32, "false"), (64, "true"), (72, "false"), (96, "true")]
    assert events(out, 201)[1:] == [(4, "false"), (8, "true")]
    assert events(out, 104) == [(-63072000.0, "1"), (4, "2")]
    assert text(out).count("<EnumEvent") == 2


def test_plugin_rack_send_and_main_targets_go_in_one_file(als):
    up = [{"time": 0, "value": 1}, {"time": 4, "value": 1.5}]
    result = write(
        als,
        {
            "track_index": 0,
            "parameter": "device:0/ParameterList/Freq #2",
            "unit": "log2",
            "points": [{"time": 0, "value": 30000}, {"time": 4, "value": 10}],
        },
        {"track_index": 0, "parameter": "device:1/MacroControls.0", "points": up},
        {"track_index": 0, "parameter": "device:1/chain:0/device:0/Threshold", "points": up},
        {
            "track_index": 4,
            "parameter": "pan",
            "points": [{"time": 0, "value": 0.5}, up[1] | {"value": 1}],
        },
        {"track_index": -1, "parameter": "volume", "points": up},
    )
    out = als.with_name("Song auto.als")
    assert len(result["lanes"]) == 5
    assert float(events(out, 203)[2][1]) == pytest.approx(14.8726749)
    for target in (203, 210, 211, 603, 702):
        assert events(out, target)
    ids = [
        e.get("Id")
        for e in ET.fromstring(text(out))
        .find("LiveSet/Tracks/AudioTrack")
        .iter("AutomationEnvelope")
    ]
    assert len(ids) == len(set(ids)) == 3


def test_listing_offers_only_what_can_be_targeted(als):
    view = offline.inspect_als(str(als), view="automation", track_index=0)
    rows = {p["key"]: p for p in view["tracks"][0]["parameters"]}
    assert rows["send:0"]["label"] == "Send to A-Reverb"
    assert rows["device:0/On"]["label"] == "EQ <A> > B > On"
    assert rows["device:2/On"]["label"] == "Wobbler > On"
    wet = rows["device:2/Dry/Wet"]  # its MIDI range is only a 0-1 placeholder
    assert (wet["value"], wet["min"], wet["max"]) == (100, 0, 100) and "not_writable" not in wet
    assert rows["device:1/MacroControls.0"]["label"].endswith("Wash")
    assert "macro" in rows["device:1/chain:0/device:0/Ratio"]["not_writable"]
    assert len([k for k in rows if "PluginFloat" in k or "MainSequencer" in k]) == 0
    assert "points" not in rows["volume"]
    everything = offline.inspect_als(str(als), view="automation")
    assert [t["name"] for t in everything["tracks"]] == ["Pads", "Lead"]
    assert everything["tracks"][0]["parameters"][0]["points"][2]["curved"] is True
    few = offline.inspect_als(str(als), view="automation", track_index=0, query="freq")
    assert len(few["tracks"][0]["parameters"]) == 2


OK = [{"time": 0, "value": 0.5}, {"time": 4, "value": 0.6}]


@pytest.mark.parametrize(
    ("lane_args", "message"),
    [
        ({"track_index": 9}, "no track at index 9"),
        ({"parameter": "loudness"}, "no such parameter"),
        ({"expected_track_name": "Bass"}, "not 'Bass'"),
        ({"track_index": 3}, "frozen"),
        ({"track_index": -1, "parameter": "tempo"}, "no such parameter"),
        ({"parameter": "device:1/chain:0/device:0/Ratio"}, "macro"),
        ({"parameter": "pan", "unit": "db"}, "only applies to volume"),
        ({"unit": "db", "points": [{"time": 0, "value": 7}, OK[1]]}, "outside this parameter"),
        ({"unit": "db", "points": [{"time": 0, "value": -90}, OK[1]]}, "use -70"),
        ({"points": [{"time": 0, "value": 2.5}, OK[1]]}, "outside this parameter"),
        ({"points": OK[::-1]}, "time order"),
        ({"points": [{"time": -1, "value": 1}, OK[1]]}, "beats from 0"),
        ({"points": [{"time": 0, "value": float("nan")}, OK[1]]}, "finite"),
        ({"points": [{"time": 0, "value": 1, "curve": 1}, OK[1]]}, "exactly 'time' and 'value'"),
        ({"points": OK[:1]}, "must span some time"),
        (
            {"track_index": 1, "points": [{"time": 270, "value": 1}, {"time": 400, "value": 1}]},
            "curved",
        ),
        ({"track_index": 2, "parameter": "active", "after": "restore"}, "only support"),
        ({"track_index": 2, "parameter": "active"}, "whole numbers"),
    ],
)
def test_a_bad_lane_writes_nothing(als, lane_args, message):
    good = {"track_index": 4, "parameter": "volume", "points": OK}
    with pytest.raises(ValueError, match=message):
        write(als, good, {"track_index": 0, "parameter": "volume", "points": OK, **lane_args})
    assert [p.name for p in als.parent.iterdir()] == ["Song.als"]


def test_never_overwrites_a_file(als):
    good = {"track_index": 0, "parameter": "volume", "points": OK}
    original = als.read_bytes()
    for name in ("Song.als", str(als)):
        with pytest.raises(ValueError, match="already exists"):
            write(als, good, out=name)
    with pytest.raises(ValueError, match="end in .als"):
        write(als, good, out="Song.txt")
    assert als.read_bytes() == original
    write(als, good)
    with pytest.raises(ValueError, match="already exists"):
        write(als, good)


def test_windows_line_endings_survive(als):
    als.write_bytes(gzip.compress(SET.replace("\n", "\r\n").encode()))
    write(als, {"track_index": 0, "parameter": "volume", "points": OK})
    out = gzip.decompress(als.with_name("Song auto.als").read_bytes())
    assert out.count(b"\n") == out.count(b"\r\n")


def test_tool_rejects_misspelled_lane_fields(als):
    bad = {"track_index": 0, "parameter": "volume", "points": OK, "aftr": "hold"}
    with pytest.raises(Exception, match="aftr"):
        asyncio.run(
            mcp.call_tool(
                "write_als_automation",
                {"path": str(als), "output_path": "x.als", "lanes": [bad]},
            )
        )
    assert not als.with_name("x.als").exists()
