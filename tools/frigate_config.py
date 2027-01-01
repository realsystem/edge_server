#!/usr/bin/env python3
"""Set the Frigate settings the deploy script owns, in a config.yml that already holds cameras.

The deploy script decides a handful of things for the whole server: the object detector, whether
video decoding uses the GPU, whether detection is on, which objects are tracked and how long
recordings are kept. On a fresh deploy they go into the new config.yml; on a redeploy the file
already exists and holds the cameras (and whatever was changed in Frigate's web UI), so the
file cannot simply be rewritten. This tool edits just those settings in place:

    detectors:, model:          replaced as blocks (they belong together)
    ffmpeg: hwaccel_args        only that line
    detect: enabled             only that line
    objects: track              only that list
    record: enabled, continuous.days, motion.days, alerts.retain.days, detections.retain.days
    mqtt: user, password        only for the deploy's own broker (EDGE_MQTT_USER and
                                EDGE_MQTT_PASS in the environment), see mqtt_login()

Everything else, `cameras:` above all, its comments, quoting and passwords, is copied through
unchanged: the file is edited as text by indentation, never loaded and dumped again. When PyYAML
is available the result is parsed and the `cameras:` subtree compared with the original before
anything is written; a mismatch writes nothing and exits 1.

    frigate_config.py --config config.yml --hwaccel true --detector openvino-gpu \\
        --objects common --record-mode motion --record-days 14 --alert-days 10 [--labelmap FILE]

Output lines: `changed: <settings>` or `unchanged`, and `WARN: ...` lines for the caller to log.
Exit codes: 0 done, 1 refused (verification failed), 2 bad arguments or unreadable file.
"""

from __future__ import annotations

import argparse
import difflib
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

DETECTORS = ("cpu", "openvino-gpu", "openvino-cpu")
RECORD_MODES = ("motion", "continuous")

# Frigate's own model files inside its image (the pinned FRIGATE_IMAGE, 0.18.x)
OPENVINO_MODEL = "/openvino-model/ssdlite_mobilenet_v2.xml"
OPENVINO_LABELMAP = "/openvino-model/coco_91cl_bkgr.txt"
CPU_LABELMAP = "/labelmap.txt"

PRESETS: dict[str, list[str]] = {
    "people": ["person"],
    "common": [
        "person",
        "car",
        "motorcycle",
        "bicycle",
        "bus",
        "dog",
        "cat",
        "horse",
        "cow",
        "sheep",
        "bird",
        "bear",
    ],
}
PRESET_ALIASES = {
    "person": "people",
    "people-only": "people",
    "people+vehicles+animals": "common",
    "people-vehicles-animals": "common",
}

# The COCO-91 label map has 91 slots; these 11 (and the background slot) were never trained
PLACEHOLDER_LABELS = {
    "background",
    "???",
    "street sign",
    "hat",
    "shoe",
    "eyeglasses",
    "plate",
    "mirror",
    "window",
    "desk",
    "door",
    "blender",
    "hair brush",
}

_LABEL_OK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _-]{0,40}$")
_OFF_COMMENT = re.compile(r"^# hardware acceleration \(preset-vaapi\) off")


@dataclass
class Settings:
    hwaccel: bool
    detector: str
    objects: list[str]
    record_mode: str
    record_days: int
    alert_days: int
    mqtt_user: str = ""
    mqtt_pass: str = ""
    mqtt_others: tuple[str, ...] = ()  # accounts the deploy does not manage


# ---------------------------------------------------------------------------
# Object labels
# ---------------------------------------------------------------------------


def parse_labelmap(text: str) -> list[str]:
    """Labels of a Frigate label map, placeholders and the background slot left out.

    Lines are ``<index> <name>`` (the usual layout) or just ``<name>``.
    """
    labels: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        match = re.match(r"^\d+\s+(.*)$", line)
        name = (match.group(1) if match else line).strip()
        if name and name.lower() not in PLACEHOLDER_LABELS and name not in labels:
            labels.append(name)
    return labels


def resolve_objects(spec: str, labels: list[str] | None) -> tuple[list[str], list[str]]:
    """The labels to track for a preset name or a comma separated list, and warnings.

    With the label map of the detector's model, names it does not contain are dropped (Frigate
    refuses to start on an unknown label) and ``all`` means every real label in it. Without it
    a custom list is passed through unchecked, and ``all`` falls back to ``common``.
    """
    warnings: list[str] = []
    word = spec.strip().lower()
    word = PRESET_ALIASES.get(word, word)
    if word == "all":
        if labels:
            return list(labels), warnings
        warnings.append(
            "FRIGATE_OBJECTS=all needs the model's label map, which could not be read: "
            "tracking people, vehicles and animals instead"
        )
        word = "common"
    wanted = (
        PRESETS[word] if word in PRESETS else [w for w in re.split(r"[,\n]+", spec) if w.strip()]
    )
    names: list[str] = []
    for item in (w.strip().lower() for w in wanted):
        if item and item not in names:
            names.append(item)
    if not names:
        warnings.append("no objects to track in FRIGATE_OBJECTS: tracking people")
        return ["person"], warnings
    valid: list[str] = []
    for name in names:
        if not _LABEL_OK.match(name):
            warnings.append(f"object '{name}' is not a label name: left out")
        elif labels is not None and name not in labels:
            close = difflib.get_close_matches(name, labels, n=1)
            hint = f" (the model calls it '{close[0]}')" if close else ""
            warnings.append(f"object '{name}' is not in the model's label map{hint}: left out")
        else:
            valid.append(name)
    if labels is None and word not in PRESETS:
        warnings.append("the model's label map was not available: object names were not checked")
    if not valid:
        warnings.append("none of the objects to track is valid: tracking people")
        return ["person"], warnings
    return valid, warnings


# ---------------------------------------------------------------------------
# Editing the file as text, by indentation
# ---------------------------------------------------------------------------


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _is_content(line: str) -> bool:
    stripped = line.strip()
    return bool(stripped) and not stripped.startswith("#")


def _find_key(lines: list[str], key: str, indent: int, lo: int, hi: int) -> int | None:
    pattern = re.compile(rf"^ {{{indent}}}{re.escape(key)}:(\s|$)")
    for i in range(lo, hi):
        if pattern.match(lines[i]):
            return i
    return None


def _subtree_end(lines: list[str], i: int, hi: int) -> int:
    """One past the last content line that belongs to the key on line ``i``."""
    indent = _indent(lines[i])
    end = i + 1
    for j in range(i + 1, hi):
        line = lines[j]
        if not _is_content(line):
            continue
        if _indent(line) > indent or (_indent(line) == indent and line.lstrip().startswith("- ")):
            end = j + 1
        else:
            break
    return end


def _child_indent(lines: list[str], i: int, end: int) -> int:
    for j in range(i + 1, end):
        if _is_content(lines[j]):
            return _indent(lines[j])
    return _indent(lines[i]) + 2


def _has_inline_value(line: str) -> bool:
    body = line.split("#", 1)[0].rstrip() if " #" in line or line.lstrip().startswith("#") else line
    return not body.rstrip().endswith(":")


def _insert_at(lines: list[str], indent: int, lo: int, hi: int) -> int:
    """Where a new key of this level goes: a new top-level key before `cameras:`."""
    if indent == 0:
        cameras = _find_key(lines, "cameras", 0, 0, len(lines))
        if cameras is not None:
            # keep the comment lines right above `cameras:` with it
            while cameras > 0 and lines[cameras - 1].startswith("#"):
                cameras -= 1
            return cameras
        return len(lines)
    return hi


def _nest(path: list[str], leaf: list[str], indent: int) -> list[str]:
    pad = " " * indent
    if len(path) == 1:
        return [pad + line for line in leaf]
    return [f"{pad}{path[0]}:"] + _nest(path[1:], leaf, indent + 2)


def set_path(
    lines: list[str],
    path: list[str],
    leaf: list[str],
    indent: int = 0,
    lo: int = 0,
    hi: int | None = None,
) -> list[str]:
    """Make the node at ``path`` read ``leaf`` (``key: value`` plus any indented lines).

    Missing parents are created; an existing node and everything under it is replaced.
    """
    hi = len(lines) if hi is None else hi
    i = _find_key(lines, path[0], indent, lo, hi)
    if i is None:
        new = _nest(path, leaf, indent)
        if indent == 0:
            new = new + [""]
        at = _insert_at(lines, indent, lo, hi)
        return lines[:at] + new + lines[at:]
    end = _subtree_end(lines, i, hi)
    if len(path) == 1:
        new = _nest(path, leaf, indent)
        return lines[:i] + new + lines[end:]
    if _has_inline_value(lines[i]):
        return lines[:i] + _nest(path, leaf, indent) + lines[end:]
    child = _child_indent(lines, i, end)
    return set_path(lines, path[1:], leaf, child, i + 1, end)


def get_path(lines: list[str], path: list[str]) -> list[str] | None:
    """The lines of the node at ``path`` (key line first), or None."""
    indent, lo, hi = 0, 0, len(lines)
    i: int | None = None
    for n, key in enumerate(path):
        i = _find_key(lines, key, indent, lo, hi)
        if i is None:
            return None
        end = _subtree_end(lines, i, hi)
        if n == len(path) - 1:
            return lines[i:end]
        indent = _child_indent(lines, i, end)
        lo, hi = i + 1, end
    return None


def delete_path(lines: list[str], path: list[str]) -> list[str]:
    indent, lo, hi = 0, 0, len(lines)
    for n, key in enumerate(path):
        i = _find_key(lines, key, indent, lo, hi)
        if i is None:
            return lines
        end = _subtree_end(lines, i, hi)
        if n == len(path) - 1:
            return lines[:i] + lines[end:]
        indent = _child_indent(lines, i, end)
        lo, hi = i + 1, end
    return lines


def _scalar(node: list[str] | None) -> str:
    """The value on a ``key: value`` line, without a trailing comment."""
    if not node:
        return ""
    value = node[0].split(":", 1)[1] if ":" in node[0] else ""
    return value.split(" #", 1)[0].strip().strip("\"'")


# ---------------------------------------------------------------------------
# The settings, one by one
# ---------------------------------------------------------------------------


def _detector_block(detector: str) -> list[str]:
    if detector == "cpu":
        return ["detectors:", "  cpu1:", "    type: cpu", "    num_threads: 2"]
    device = "GPU" if detector == "openvino-gpu" else "CPU"
    return ["detectors:", "  ov:", "    type: openvino", f"    device: {device}"]


def _model_block(detector: str) -> list[str]:
    if detector == "cpu":
        return []
    return [
        "model:",
        f"  path: {OPENVINO_MODEL}",
        "  width: 300",
        "  height: 300",
        "  input_tensor: nhwc",
        "  input_pixel_format: bgr",
        f"  labelmap_path: {OPENVINO_LABELMAP}",
    ]


# What the deploy writes when it switches MQTT off (lib/stack.sh)
MQTT_OFF_MARK = "# no MQTT broker installed (INSTALL_MQTT=false)"


def _quoted(value: str) -> str:
    """For config.yml: YAML quotes, and braces doubled (Frigate reads {NAME} as a variable)."""
    value = value.replace("{", "{{").replace("}", "}}")
    return "'" + value.replace("'", "''") + "'"


def mqtt_login(lines: list[str], s: Settings) -> list[str]:
    """Give Frigate the login of the deploy's own broker, when that is the broker it uses.

    Left alone: another host, MQTT switched off by hand, an account from host/mqtt-user.sh, a
    {FRIGATE_...} variable, and anything this cannot read for certain.
    """
    node = get_path(lines, ["mqtt"])
    if not s.mqtt_user or not s.mqtt_pass or node is None or _has_inline_value(node[0]):
        return lines
    try:
        import yaml

        mqtt = yaml.safe_load("\n".join(node))["mqtt"]
    except Exception:  # noqa: BLE001 - no PyYAML or not readable: do not touch it
        return lines
    if not isinstance(mqtt, dict):
        return lines
    if any(MQTT_OFF_MARK in line for line in node):  # the deploy switched it off: back on
        lines = set_path(lines, ["mqtt", "enabled"], ["enabled: true"])
        lines = set_path(lines, ["mqtt", "host"], ["host: mosquitto"])
    elif mqtt.get("enabled", True) is not True or mqtt.get("host") != "mosquitto":
        return lines
    elif str(mqtt.get("user")) in s.mqtt_others or "{FRIGATE_" in f"{mqtt.get('password')}":
        return lines
    for key, value in (("user", s.mqtt_user), ("password", s.mqtt_pass)):
        if str(mqtt.get(key)).replace("{{", "{").replace("}}", "}") != value:
            lines = set_path(lines, ["mqtt", key], [f"{key}: {_quoted(value)}"])
    return lines


def apply_settings(text: str, s: Settings) -> tuple[str, list[str]]:
    """The config text with the owned settings set, and the names of those that changed."""
    lines = text.split("\n")
    trailing_newline = text.endswith("\n")
    if trailing_newline:
        lines = lines[:-1]
    changed: list[str] = []

    def step(name: str, new: list[str]) -> list[str]:
        if new != lines:
            changed.append(name)
        return new

    # detector and its model
    block = _detector_block(s.detector)
    lines = step("detectors", set_path(lines, ["detectors"], block))
    model = _model_block(s.detector)
    if model:
        lines = step("model", set_path(lines, ["model"], model))
    else:
        existing = get_path(lines, ["model"])
        if existing and any(OPENVINO_MODEL in line for line in existing):
            lines = step("model", delete_path(lines, ["model"]))

    # decoding: an explicit [] is software decoding; without it Frigate would pick VA-API
    # itself (its container is privileged, so the GPU is visible without any device mapping)
    current = _scalar(get_path(lines, ["ffmpeg", "hwaccel_args"]))
    if s.hwaccel:
        if not current or current == "[]":
            lines = step(
                "ffmpeg",
                set_path(lines, ["ffmpeg", "hwaccel_args"], ["hwaccel_args: preset-vaapi"]),
            )
        lines = step("ffmpeg", [x for x in lines if not _OFF_COMMENT.match(x)])
    elif not current or current.startswith("preset-vaapi"):
        lines = step("ffmpeg", set_path(lines, ["ffmpeg", "hwaccel_args"], ["hwaccel_args: []"]))

    # detection is off in Frigate 0.18 unless asked for
    lines = step("detect", set_path(lines, ["detect", "enabled"], ["enabled: true"]))

    # objects
    track = ["track:"] + [f"  - {name}" for name in s.objects]
    lines = step("objects", set_path(lines, ["objects", "track"], track))

    # recordings: continuous and motion segments are kept 0 days unless told otherwise
    continuous = s.record_days if s.record_mode == "continuous" else 0
    lines = step("record", set_path(lines, ["record", "enabled"], ["enabled: true"]))
    lines = step(
        "record", set_path(lines, ["record", "continuous", "days"], [f"days: {continuous}"])
    )
    lines = step(
        "record", set_path(lines, ["record", "motion", "days"], [f"days: {s.record_days}"])
    )
    for kind in ("alerts", "detections"):
        lines = step(
            "record", set_path(lines, ["record", kind, "retain", "days"], [f"days: {s.alert_days}"])
        )

    lines = step("mqtt login", mqtt_login(lines, s))

    out = "\n".join(lines) + ("\n" if trailing_newline else "")
    return out, list(dict.fromkeys(changed))


# ---------------------------------------------------------------------------
# Checking the result
# ---------------------------------------------------------------------------


def cameras_of(text: str) -> object:
    import yaml  # PyYAML: optional, only used to check the result

    data = yaml.safe_load(text)
    return data.get("cameras") if isinstance(data, dict) else None


def verify(before: str, after: str) -> str | None:
    """None if the result is fine (or cannot be checked here), else the reason it is not."""
    try:
        import yaml  # noqa: F401
    except ImportError:
        return None
    try:
        if cameras_of(before) != cameras_of(after):
            return "the cameras section would change"
        cameras_of(after)
    except Exception as e:  # noqa: BLE001 - any parse failure means: do not write
        return f"the result is not valid YAML: {e}"
    return None


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _int(value: str, name: str, low: int, high: int) -> int:
    try:
        number = int(value)
    except ValueError:
        raise SystemExit(f"{name} must be a whole number, not '{value}'") from None
    if not low <= number <= high:
        raise SystemExit(f"{name} must be between {low} and {high}, not {number}")
    return number


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0] if __doc__ else None)
    parser.add_argument("--config", required=True, help="Frigate config.yml to read")
    parser.add_argument("--output", help="write here instead of over --config")
    parser.add_argument("--check", action="store_true", help="only report what would change")
    parser.add_argument("--hwaccel", choices=("true", "false"), required=True)
    parser.add_argument("--detector", choices=DETECTORS, required=True)
    parser.add_argument("--objects", default="people", help="people, common, all or a,b,c")
    parser.add_argument("--record-mode", choices=RECORD_MODES, default="motion")
    parser.add_argument("--record-days", default="14")
    parser.add_argument("--alert-days", default="10")
    parser.add_argument("--labelmap", help="the model's label map file (for the object names)")
    args = parser.parse_args(argv)

    try:
        text = Path(args.config).read_text()
    except OSError as e:
        print(f"cannot read {args.config}: {e}", file=sys.stderr)
        return 2
    labels: list[str] | None = None
    if args.labelmap:
        try:
            labels = parse_labelmap(Path(args.labelmap).read_text()) or None
        except OSError:
            labels = None
    try:
        settings = Settings(
            hwaccel=args.hwaccel == "true",
            detector=args.detector,
            objects=[],
            record_mode=args.record_mode,
            record_days=_int(args.record_days, "--record-days", 0, 3650),
            alert_days=_int(args.alert_days, "--alert-days", 0, 3650),
            mqtt_user=os.environ.get("EDGE_MQTT_USER", ""),
            mqtt_pass=os.environ.get("EDGE_MQTT_PASS", ""),
            mqtt_others=tuple(os.environ.get("EDGE_MQTT_OTHERS", "").split()),
        )
    except SystemExit as e:
        print(e, file=sys.stderr)
        return 2
    settings.objects, warnings = resolve_objects(args.objects, labels)
    for warning in warnings:
        print(f"WARN: {warning}")

    new_text, changed = apply_settings(text, settings)
    problem = verify(text, new_text)
    if problem:
        print(f"refused: {problem}; {args.config} left as it was", file=sys.stderr)
        return 1
    print(f"changed: {', '.join(changed)}" if changed else "unchanged")
    if args.check:
        return 0
    target = Path(args.output) if args.output else Path(args.config)
    if args.output or changed:
        target.write_text(new_text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
