"""tools/frigate_config.py: the settings the deploy script owns, edited into a config.yml."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

import frigate_config as fc

REPO = Path(__file__).resolve().parent.parent

CAMERAS = """\
cameras:
  reolink_20:  # REOLINK RLC-510A 10.0.0.4 (added by camera discovery)
    enabled: true
    ffmpeg:
      inputs:
        - path: "rtsp://admin:p#ss;{{x}}@10.0.0.4:554/Preview_01_main"
          roles:
            - record
        - path: "rtsp://admin:p#ss;{{x}}@10.0.0.4:554/Preview_01_sub"
          roles: [detect]
    detect:
      width: 640
      height: 480
      fps: 5
"""


def settings(**kw):
    base = {
        "hwaccel": True,
        "detector": "openvino-gpu",
        "objects": ["person"],
        "record_mode": "motion",
        "record_days": 14,
        "alert_days": 10,
    }
    base.update(kw)
    return fc.Settings(**base)


def apply(text, **kw):
    return fc.apply_settings(text, settings(**kw))


class TestEditing:
    def test_adds_every_block_before_cameras(self):
        out, changed = apply("mqtt:\n  enabled: false\n\n" + CAMERAS)
        data = yaml.safe_load(out)
        assert changed == ["detectors", "model", "ffmpeg", "detect", "objects", "record"]
        assert data["detectors"] == {"ov": {"type": "openvino", "device": "GPU"}}
        assert data["model"]["path"] == fc.OPENVINO_MODEL
        assert data["ffmpeg"] == {"hwaccel_args": "preset-vaapi"}
        assert data["detect"] == {"enabled": True}
        assert out.index("detectors:") < out.index("cameras:")

    def test_cameras_are_byte_for_byte_unchanged(self):
        out, _ = apply("mqtt:\n  enabled: false\n\n" + CAMERAS)
        assert out.endswith(CAMERAS)

    def test_a_second_run_changes_nothing(self):
        once, _ = apply(CAMERAS)
        twice, changed = apply(once)
        assert twice == once and changed == []

    def test_replaces_an_old_detector_and_its_model(self):
        old = "detectors:\n  cpu1:\n    type: cpu\n    num_threads: 2\n\n" + CAMERAS
        out, changed = apply(old)
        assert "cpu1" not in out and "detectors" in changed
        assert yaml.safe_load(out)["detectors"]["ov"]["device"] == "GPU"

    def test_cpu_detector_drops_only_our_openvino_model(self):
        ours, _ = apply(CAMERAS)
        out, changed = apply(ours, detector="cpu")
        data = yaml.safe_load(out)
        assert "model" not in data and "model" in changed
        assert list(data["detectors"]) == ["cpu1"]
        # a model block somebody else set up stays
        custom = "model:\n  path: /my/model.tflite\n" + CAMERAS
        kept, _ = apply(custom, detector="cpu")
        assert "/my/model.tflite" in kept

    def test_openvino_on_the_cpu(self):
        out, _ = apply(CAMERAS, detector="openvino-cpu")
        assert yaml.safe_load(out)["detectors"]["ov"]["device"] == "CPU"

    def test_hwaccel_off_writes_an_explicit_empty_list(self):
        out, _ = apply(CAMERAS, hwaccel=False)
        assert yaml.safe_load(out)["ffmpeg"] == {"hwaccel_args": []}

    def test_hwaccel_on_replaces_the_off_marker_and_the_old_comment(self):
        off = "# hardware acceleration (preset-vaapi) off: set ENABLE_HWACCEL=true\n" + CAMERAS
        out, _ = apply(off)
        assert "hardware acceleration (preset-vaapi) off" not in out
        assert yaml.safe_load(out)["ffmpeg"]["hwaccel_args"] == "preset-vaapi"
        explicit_off, _ = apply(CAMERAS, hwaccel=False)
        turned_on, _ = apply(explicit_off)
        assert yaml.safe_load(turned_on)["ffmpeg"]["hwaccel_args"] == "preset-vaapi"

    def test_a_hand_chosen_decoder_is_kept(self):
        text = "ffmpeg:\n  hwaccel_args: preset-intel-qsv-h264\n" + CAMERAS
        out, _ = apply(text)
        assert "preset-intel-qsv-h264" in out
        assert "preset-intel-qsv-h264" in apply(text, hwaccel=False)[0]

    def test_other_ffmpeg_settings_survive(self):
        text = "ffmpeg:\n  hwaccel_args: preset-vaapi\n  retry_interval: 30\n" + CAMERAS
        out, _ = apply(text, hwaccel=False)
        assert yaml.safe_load(out)["ffmpeg"] == {"hwaccel_args": [], "retry_interval": 30}

    def test_detect_keeps_its_other_keys(self):
        text = "detect:\n  enabled: false\n  fps: 7\n" + CAMERAS
        out, _ = apply(text)
        assert yaml.safe_load(out)["detect"] == {"enabled": True, "fps": 7}

    def test_objects_keep_filters_and_replace_the_list(self):
        text = (
            "objects:\n  track:\n  - person\n  - car\n  filters:\n    person:\n      min_area: 5\n"
            + CAMERAS
        )
        out, _ = apply(text, objects=["person", "dog"])
        assert yaml.safe_load(out)["objects"] == {
            "track": ["person", "dog"],
            "filters": {"person": {"min_area": 5}},
        }

    def test_flow_style_values_are_replaced(self):
        text = "objects: {track: [person]}\nrecord: {enabled: false}\n" + CAMERAS
        data = yaml.safe_load(apply(text, objects=["person", "bus"])[0])
        assert data["objects"]["track"] == ["person", "bus"] and data["record"]["enabled"] is True

    def test_retention_motion_only(self):
        data = yaml.safe_load(apply(CAMERAS, record_days=21, alert_days=30)[0])
        assert data["record"] == {
            "enabled": True,
            "continuous": {"days": 0},
            "motion": {"days": 21},
            "alerts": {"retain": {"days": 30}},
            "detections": {"retain": {"days": 30}},
        }

    def test_retention_twenty_four_seven_keeps_other_record_keys(self):
        text = "record:\n  enabled: true\n  alerts:\n    pre_capture: 8\n" + CAMERAS
        data = yaml.safe_load(apply(text, record_mode="continuous", record_days=3)[0])
        assert data["record"]["continuous"] == {"days": 3}
        assert data["record"]["alerts"] == {"pre_capture": 8, "retain": {"days": 10}}

    def test_a_config_without_cameras_gets_the_blocks_at_the_end(self):
        out, _ = apply("mqtt:\n  enabled: false\n")
        assert list(yaml.safe_load(out))[:2] == ["mqtt", "detectors"]

    def test_text_without_a_final_newline_still_works(self):
        out, _ = apply("mqtt: {enabled: false}")
        assert list(yaml.safe_load(out))[:2] == ["mqtt", "detectors"]

    def test_comments_and_blank_lines_between_blocks_are_kept(self):
        text = "# top\nmqtt:\n  enabled: false\n\n# my zones\ncameras:\n  a:\n    enabled: true\n"
        out, _ = apply(text)
        assert out.startswith("# top\nmqtt:\n  enabled: false\n\n")
        assert "# my zones\ncameras:" in out


class TestPathHelpers:
    TEXT = "a:\n  b:\n    c: 1\n  d: 2\ne:\n- x\n- y\nf: {g: 1}\n"

    def test_get_path(self):
        assert fc.get_path(self.TEXT.split("\n"), ["a", "b", "c"]) == ["    c: 1"]
        assert fc.get_path(self.TEXT.split("\n"), ["a", "z"]) is None
        assert fc.get_path(self.TEXT.split("\n"), ["z", "q"]) is None
        assert fc.get_path(self.TEXT.split("\n"), ["e"]) == ["e:", "- x", "- y"]

    def test_delete_path(self):
        lines = fc.delete_path(self.TEXT.split("\n"), ["a", "b"])
        assert yaml.safe_load("\n".join(lines))["a"] == {"d": 2}
        assert fc.delete_path(self.TEXT.split("\n"), ["z", "y"]) == self.TEXT.split("\n")
        assert fc.delete_path(self.TEXT.split("\n"), ["a", "zz"]) == self.TEXT.split("\n")

    def test_set_path_through_an_inline_value(self):
        lines = fc.set_path(self.TEXT.split("\n"), ["f", "g", "h"], ["h: 3"])
        assert yaml.safe_load("\n".join(lines))["f"] == {"g": {"h": 3}}

    def test_scalar_value(self):
        assert fc._scalar(["  hwaccel_args: preset-vaapi  # why"]) == "preset-vaapi"
        assert fc._scalar(None) == ""


class TestObjects:
    LABELS = "0 background\n1 person\n2 bicycle\n5 airplan\n12 street sign\n26 hat\n3 car\n"

    def test_parse_labelmap_skips_placeholders_and_background(self):
        assert fc.parse_labelmap(self.LABELS) == ["person", "bicycle", "airplan", "car"]

    def test_parse_labelmap_without_indexes_and_with_question_marks(self):
        assert fc.parse_labelmap("person\n???\n\ncar\nperson\n") == ["person", "car"]

    @pytest.mark.parametrize(
        "spec,expected",
        [
            ("people", ["person"]),
            ("person", ["person"]),
            ("PEOPLE-ONLY", ["person"]),
            ("person,dog, Cat", ["person", "dog", "cat"]),
            ("person\ndog", ["person", "dog"]),
        ],
    )
    def test_specs(self, spec, expected):
        assert fc.resolve_objects(spec, None)[0] == expected

    def test_common_preset_has_the_twelve_labels(self):
        names, warnings = fc.resolve_objects("people+vehicles+animals", None)
        assert len(names) == 12 and warnings == []
        assert {"person", "car", "bear", "bird", "bus"} <= set(names)

    def test_all_needs_the_labelmap(self):
        names, warnings = fc.resolve_objects("all", None)
        assert names == fc.PRESETS["common"] and "label map" in warnings[0]
        names, warnings = fc.resolve_objects("all", fc.parse_labelmap(self.LABELS))
        assert names == ["person", "bicycle", "airplan", "car"] and warnings == []

    def test_unknown_label_is_dropped_with_a_suggestion(self):
        labels = fc.parse_labelmap(self.LABELS)
        names, warnings = fc.resolve_objects("person,airplane", labels)
        assert names == ["person"]
        assert "'airplane' is not in the model's label map (the model calls it 'airplan')" in (
            warnings[0]
        )

    def test_unchecked_custom_names_say_so(self):
        names, warnings = fc.resolve_objects("person,truck", None)
        assert names == ["person", "truck"] and "were not checked" in warnings[-1]

    def test_empty_and_invalid_lists_fall_back_to_people(self):
        assert fc.resolve_objects(" , ", None)[0] == ["person"]
        names, warnings = fc.resolve_objects("a: b,{x}", ["person"])
        assert names == ["person"] and any("not a label name" in w for w in warnings)


class TestVerify:
    def test_cameras_must_not_change(self):
        assert fc.verify(CAMERAS, CAMERAS + "extra: 1\n") is None
        assert "cameras" in (fc.verify(CAMERAS, CAMERAS.replace("640", "641")) or "")

    def test_broken_yaml_is_refused(self):
        assert "not valid YAML" in (fc.verify(CAMERAS, "a: [\n") or "")


class TestCommandLine:
    @pytest.fixture(autouse=True)
    def _capture(self, capsys):
        self.capsys = capsys

    def run(self, tmp_path, *args, text=CAMERAS):
        cfg = tmp_path / "config.yml"
        cfg.write_text(text)
        code = fc.main(["--config", str(cfg), *args])
        out = self.capsys.readouterr()
        return cfg, SimpleNamespace(returncode=code, stdout=out.out, stderr=out.err)

    def test_runs_as_a_script(self, tmp_path):
        cfg = tmp_path / "config.yml"
        cfg.write_text(CAMERAS)
        result = subprocess.run(
            [sys.executable, str(REPO / "tools" / "frigate_config.py"), "--config", str(cfg)]
            + ["--hwaccel", "false", "--detector", "cpu"],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr
        assert yaml.safe_load(cfg.read_text())["ffmpeg"] == {"hwaccel_args": []}

    ARGS = ("--hwaccel", "true", "--detector", "openvino-gpu")

    def test_edits_in_place(self, tmp_path):
        cfg, result = self.run(tmp_path, *self.ARGS, "--objects", "common")
        assert result.returncode == 0, result.stderr
        assert result.stdout.startswith("changed: detectors")
        assert len(yaml.safe_load(cfg.read_text())["objects"]["track"]) == 12

    def test_output_file_leaves_the_input_alone(self, tmp_path):
        out = tmp_path / "out.yml"
        cfg, result = self.run(tmp_path, *self.ARGS, "--output", str(out))
        assert result.returncode == 0 and cfg.read_text() == CAMERAS
        assert "detectors" in out.read_text()

    def test_check_writes_nothing(self, tmp_path):
        cfg, result = self.run(tmp_path, *self.ARGS, "--check")
        assert result.returncode == 0 and "changed:" in result.stdout
        assert cfg.read_text() == CAMERAS

    def test_unchanged_run_does_not_touch_the_file(self, tmp_path):
        cfg, _ = self.run(tmp_path, *self.ARGS)
        before = cfg.stat().st_mtime_ns
        _, result = self.run(tmp_path, *self.ARGS, text=cfg.read_text())
        assert result.stdout.strip() == "unchanged"
        assert cfg.stat().st_mtime_ns >= before

    def test_warnings_are_printed_for_the_caller(self, tmp_path):
        _, result = self.run(tmp_path, *self.ARGS, "--objects", "person,truck")
        assert "WARN: " in result.stdout

    def test_labelmap_file_is_used(self, tmp_path):
        labels = tmp_path / "labels.txt"
        labels.write_text("1 person\n2 bicycle\n")
        cfg, result = self.run(
            tmp_path, *self.ARGS, "--objects", "person,tank", "--labelmap", str(labels)
        )
        assert yaml.safe_load(cfg.read_text())["objects"]["track"] == ["person"]
        assert "'tank' is not in the model's label map" in result.stdout

    def test_missing_labelmap_file_is_not_fatal(self, tmp_path):
        _, result = self.run(tmp_path, *self.ARGS, "--labelmap", str(tmp_path / "none"))
        assert result.returncode == 0

    def test_bad_numbers_and_missing_file(self, tmp_path):
        _, result = self.run(tmp_path, *self.ARGS, "--record-days", "-1")
        assert result.returncode == 2 and "between 0 and 3650" in result.stderr
        _, result = self.run(tmp_path, *self.ARGS, "--alert-days", "x")
        assert result.returncode == 2 and "whole number" in result.stderr
        result = subprocess.run(
            [
                sys.executable,
                str(REPO / "tools" / "frigate_config.py"),
                "--config",
                "/nope",
                *self.ARGS,
            ],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 2 and "cannot read" in result.stderr

    def test_refuses_when_the_result_would_not_parse(self, tmp_path, monkeypatch):
        monkeypatch.setattr(fc, "verify", lambda before, after: "boom")
        cfg = tmp_path / "config.yml"
        cfg.write_text(CAMERAS)
        assert fc.main(["--config", str(cfg), *self.ARGS]) == 1
        assert cfg.read_text() == CAMERAS


class TestMqttLogin:
    OWN = "mqtt:\n  enabled: true\n  host: mosquitto  # ours\n  user: old\n  password: old\n\n"

    def login(self, mqtt, **kw):
        kw = {"mqtt_user": "lab", "mqtt_pass": "n{w'1", **kw}
        before, _ = apply(mqtt + CAMERAS)
        after, changed = apply(before, **kw)
        return yaml.safe_load(after), after, changed

    def test_the_deploys_own_broker(self):
        data, text, changed = self.login(self.OWN)
        assert changed == ["mqtt login"] and "# ours" in text
        assert data["mqtt"]["user"] == "lab" and data["mqtt"]["password"] == "n{{w'1"
        assert data["cameras"] == yaml.safe_load(CAMERAS)["cameras"]
        assert apply(text, mqtt_user="lab", mqtt_pass="n{w'1")[1] == []

    def test_switched_off_by_the_deploy_comes_back(self):
        data, _, changed = self.login(f"mqtt:\n  enabled: false  {fc.MQTT_OFF_MARK}\n\n")
        assert changed == ["mqtt login"]
        assert data["mqtt"] == {
            "enabled": True,
            "host": "mosquitto",
            "user": "lab",
            "password": "n{{w'1",
        }

    @pytest.mark.parametrize(
        "mqtt,kw",
        [
            ("mqtt:\n  enabled: false\n\n", {}),
            ("mqtt:\n  host: 192.0.2.9\n  user: a\n  password: b\n\n", {}),
            ("mqtt: {host: mosquitto, user: a, password: b}\n\n", {}),
            ("mqtt:\n  host: mosquitto\n  user: a\n  password: '{FRIGATE_MQTT_PASSWORD}'\n\n", {}),
            (OWN, {"mqtt_others": ("old",)}),
            (OWN, {"mqtt_pass": ""}),
            ("", {}),
        ],
    )
    def test_everything_else_is_left_alone(self, mqtt, kw):
        assert self.login(mqtt, **kw)[2] == []
