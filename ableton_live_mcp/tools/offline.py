"""Offline analysis of saved ``.als`` files, no running Live required.

An ``.als`` file is gzip-compressed XML whose element layout shifts between Live
versions and is not officially documented, so parsing is best-effort and
tolerant: missing fields become ``None`` rather than raising.
"""

from typing import Annotated, Literal

from mcp.types import ToolAnnotations
from pydantic import Field
from typing_extensions import NotRequired, TypedDict  # the typing versions need 3.12

from ..app import mcp
from . import _als_automation
from ._als_parse import _load
from ._util import keyed_by_name as _keyed_by_name


def _track_brief(t):
    return {
        "index": t["index"],
        "kind": t["kind"],
        "name": t["name"],
        "muted": t["muted"],
        "soloed": t["soloed"],
        "devices": [d["name"] for d in t["devices"]],
        "clips": len(t["clips"]),
        "notes": t["note_count"],
    }


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
def inspect_als(
    path: str,
    view: Literal["summary", "tracks", "details", "midi", "automation", "unfinished"] = "summary",
    track_index: int | None = None,
    refresh: bool = False,
    query: str | None = None,
) -> dict:
    """Inspect a saved .als project file WITHOUT Ableton Live running.

    - view='summary' (default): Live version, tempo, meter, track/scene counts, track briefs.
    - view='tracks': track briefs with clip metadata (optional `track_index` filters to one track).
    - view='details': locators plus track volume, pan, and automation lane count (optional `track_index`).
    - view='midi' (requires `track_index`): extract MIDI note dicts for one track (<=32,000 notes).
    - view='automation': Arrangement automation lanes and their points. With `track_index`
      (-1 = main track) also every other parameter that write_als_automation can target,
      with its key, current value and range; narrow that list with `query`.
    - view='unfinished': heuristic observations (unrecognized master dynamics, empty tracks/clips, muted)."""
    if query is not None and view != "automation":
        raise ValueError("`query` only applies to view='automation'")
    if view == "automation":
        return _als_automation.read_automation(path, track_index, query)

    need_notes = view == "midi"
    data, err = _load(path, include_notes=need_notes, refresh=refresh)
    if err:
        raise ValueError(err)

    def _select_tracks():
        all_tracks = data["tracks"]
        if track_index is None:
            return all_tracks
        match = next((t for t in all_tracks if t["index"] == track_index), None)
        if match is None:
            raise ValueError(
                f"No track at index {track_index}; the set has {len(all_tracks)} tracks."
            )
        return [match]

    if view == "summary":
        return {
            "path": data["path"],
            "creator": data["creator"],
            "live_version": data["minor_version"],
            "tempo": data["tempo"],
            "time_signature": data["time_signature"],
            "track_count": len(data["tracks"]),
            "scene_count": len(data["scenes"]),
            "tracks": [_track_brief(t) for t in data["tracks"]],
        }

    if view == "tracks":
        tracks = []
        for t in _select_tracks():
            entry = _track_brief(t)
            entry["clips"] = [
                {
                    k: c[k]
                    for k in (
                        "name",
                        "is_midi",
                        "start",
                        "length",
                        "looping",
                        "sample_path",
                        "note_count",
                    )
                }
                for c in t["clips"]
            ]
            tracks.append(entry)
        return {"path": data["path"], "tracks": tracks}

    if view == "details":
        tracks = [
            {
                "index": t["index"],
                "name": t["name"],
                "volume": t["volume"],
                "pan": t["pan"],
                "automation_lanes": t["automation_lanes"],
            }
            for t in _select_tracks()
        ]
        return {"path": data["path"], "locators": data["locators"], "tracks": tracks}

    if view == "midi":
        if track_index is None:
            raise ValueError("view='midi' requires `track_index`")
        match = _select_tracks()[0]
        if match["note_count"] > 32000:
            raise ValueError("Track exceeds the 32000-note export limit; use a smaller saved track")
        clips = [
            {"name": c["name"], "start": c["start"], "length": c["length"], "notes": c["notes"]}
            for c in match["clips"]
            if c["is_midi"]
        ]
        return {"track": match["name"], "clips": clips}

    # view == "unfinished"
    issues = []
    master_devs = " ".join(
        d["name"].lower() + " " + d["kind"].lower()
        for d in (data["master"] or {}).get("devices", [])
    )
    if not any(w in master_devs for w in ("limiter", "compressor", "maximizer")):
        issues.append(
            {
                "code": "no_master_dynamics",
                "severity": "info",
                "message": "No master dynamics recognized by device name; dynamics may be "
                "unneeded or provided by a plugin with a different name.",
            }
        )
    for t in data["tracks"]:
        if t["kind"] == "midi" and not t["devices"]:
            issues.append(
                {
                    "code": "midi_no_instrument",
                    "severity": "info",
                    "track": t["name"],
                    "message": f"MIDI track '{t['name']}' has no devices; "
                    "it may intentionally route MIDI elsewhere.",
                }
            )
        if t["kind"] == "midi":
            for c in t["clips"]:
                if c["is_midi"] and c["note_count"] == 0:
                    issues.append(
                        {
                            "code": "empty_midi_clip",
                            "severity": "info",
                            "track": t["name"],
                            "message": f"MIDI clip '{c['name']}' on '{t['name']}' has no notes.",
                        }
                    )
        if t["kind"] == "audio" and not t["clips"]:
            issues.append(
                {
                    "code": "empty_audio_track",
                    "severity": "info",
                    "track": t["name"],
                    "message": f"Audio track '{t['name']}' has no clips.",
                }
            )
        if t["muted"]:
            issues.append(
                {
                    "code": "muted_track",
                    "severity": "info",
                    "track": t["name"],
                    "message": f"Track '{t['name']}' is muted.",
                }
            )
    return {"path": data["path"], "issue_count": len(issues), "issues": issues}


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
def als_diff(path_a: str, path_b: str) -> dict:
    """Diff two saved .als files (e.g. song_v4.als vs song_v5.als) offline:
    tempo/time-signature changes, tracks added/removed, and per-track deltas."""
    a, err_a = _load(path_a, include_notes=False)
    if err_a:
        raise ValueError(err_a)
    b, err_b = _load(path_b, include_notes=False)
    if err_b:
        raise ValueError(err_b)

    changes: dict = {}
    if a["tempo"] != b["tempo"]:
        changes["tempo"] = {"from": a["tempo"], "to": b["tempo"]}
    if a["time_signature"] != b["time_signature"]:
        changes["time_signature"] = {"from": a["time_signature"], "to": b["time_signature"]}

    by_name_a = _keyed_by_name(a["tracks"])
    by_name_b = _keyed_by_name(b["tracks"])
    labels = {key: key[0] for key in by_name_a | by_name_b if key[1] == 1}
    used = set(labels.values())
    for key in by_name_a | by_name_b:
        if key not in labels:
            suffix = key[1]
            label = f"{key[0]} #{suffix}"
            while label in used:
                suffix += 1
                label = f"{key[0]} #{suffix}"
            labels[key] = label
            used.add(label)
    changes["tracks_added"] = [labels[n] for n in by_name_b if n not in by_name_a]
    changes["tracks_removed"] = [labels[n] for n in by_name_a if n not in by_name_b]

    modified = []
    for name in by_name_a:
        if name not in by_name_b:
            continue
        ta, tb = by_name_a[name], by_name_b[name]
        delta = {}
        da = [d["name"] for d in ta["devices"]]
        db = [d["name"] for d in tb["devices"]]
        if da != db:
            delta["devices"] = {"from": da, "to": db}
        if len(ta["clips"]) != len(tb["clips"]):
            delta["clip_count"] = {"from": len(ta["clips"]), "to": len(tb["clips"])}
        if ta["note_count"] != tb["note_count"]:
            delta["note_count"] = {"from": ta["note_count"], "to": tb["note_count"]}
        if ta["muted"] != tb["muted"]:
            delta["muted"] = {"from": ta["muted"], "to": tb["muted"]}
        for field in ("volume", "pan", "automation_lanes"):
            va, vb = ta.get(field), tb.get(field)
            if va != vb and not (va is None and vb is None):
                delta[field] = {"from": va, "to": vb}
        if delta:
            modified.append(
                {
                    "track": labels[name],
                    "name": name[0],
                    "occurrence": name[1],
                    "index_a": ta["index"],
                    "index_b": tb["index"],
                    **delta,
                }
            )
    changes["tracks_modified"] = modified
    if a.get("locators") != b.get("locators"):
        changes["locators"] = {"from": a.get("locators"), "to": b.get("locators")}
    return {"a": path_a, "b": path_b, "changes": changes}


class AutomationLane(TypedDict):
    """One parameter's new points."""

    __pydantic_config__ = {"extra": "forbid"}

    track_index: Annotated[
        int, Field(ge=-1, description="Track index from inspect_als; -1 is the main track.")
    ]
    parameter: Annotated[
        str,
        Field(
            description="Key from inspect_als(view='automation'), e.g. 'volume', 'pan', "
            "'send:0', 'device:1/Threshold'."
        ),
    ]
    points: Annotated[
        list[dict[str, float]],
        Field(
            min_length=1,
            max_length=4096,
            description="Ordered {time, value} points, time in beats from the song start. "
            "Continuous values ramp in straight lines on screen; two points at one time jump.",
        ),
    ]
    unit: NotRequired[
        Annotated[
            Literal["native", "db", "log2"],
            Field(
                description="How values are given: 'native' (default, as inspect_als reports), "
                "'db' (volume and sends, -70 for silence), or 'log2' (the value is stored as its "
                "base-2 log, e.g. Hz for FabFilter frequencies)."
            ),
        ]
    ]
    after: NotRequired[
        Annotated[
            Literal["restore", "hold"],
            Field(
                description="After the last point: 'restore' (default) returns to what the "
                "parameter did before this edit; 'hold' keeps the last value until the next "
                "existing point. On/off and choice parameters always hold."
            ),
        ]
    ]
    expected_track_name: NotRequired[
        Annotated[str, Field(description="Refuse the edit unless the track has this name.")]
    ]


@mcp.tool(
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)
)
def write_als_automation(
    path: str,
    output_path: str,
    lanes: Annotated[list[AutomationLane], Field(min_length=1, max_length=256)],
) -> dict:
    """Write Arrangement automation into a NEW copy of a saved .als set.

    Live's API cannot write Arrangement automation, so this works on the saved file.
    Ask the user to save in Live first: unsaved changes are not in the copy. The
    source is never modified and an existing output_path is refused. Afterwards the
    user must open the copy in Live and carry on from there.

    Put every lane for the job in one call to get one new file. Lanes are created
    when missing. Points replace only the time from the first point to the last;
    the lane behaves as before outside it unless after='hold'. Covers volume, pan,
    sends, track on/off, and native, plugin and rack devices. Find parameter keys
    and ranges with inspect_als(view='automation', track_index=...).

    Every lane is checked before anything is written; one bad lane means no file.
    Ramps are straight on screen, as if drawn in Live: halfway from 0 to -12 dB is -6 dB.
    Refused: frozen tracks, parameters mapped to a rack macro, tempo, and edits that
    start or end inside a curved segment or, for most knobs on Live's own devices,
    partway along an existing ramp. Plugin parameters must be exposed in Live
    with Configure first. output_path may be a bare file name, which lands beside
    the source so samples still resolve. Checked on sets from Live 11.0 to 12.4.
    """
    return _als_automation.write_automation(path, output_path, lanes)
