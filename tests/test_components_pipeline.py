"""End-to-end contract tests for the B.3 components and the Part C converter.

No hardware and no AWS: the SO-101 follower/leader are replaced by fakes that
expose the same methods and data shapes as lerobot 0.6.1
(get_action / send_action / get_observation with "<motor>.pos" keys and an RGB
"top" frame). Everything else is the real code:

    record.py --(socket)--> teleop_recorder (service) --(.mcap)--> converter --> LeRobot v3
    teleop_recorder --(.mcap)--> episode_uploader --> S3 key + MQTT metadata

Requires: tests/requirements-components.txt (mcap, numpy, pandas, pyarrow,
opencv-python-headless, boto3). The video assertion also needs ffmpeg on PATH.
"""

import builtins
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
pytest.importorskip("mcap")
pytest.importorskip("pandas")
pytest.importorskip("pyarrow")
pytest.importorskip("cv2")
pytest.importorskip("boto3")

REPO = Path(__file__).resolve().parents[1]
ARTIFACTS = REPO / "components/teleop-recorder/artifacts"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


recorder = _load("teleop_recorder", ARTIFACTS / "teleop_recorder.py")
record_cli = _load("record_cli", ARTIFACTS / "record.py")
uploader = _load("episode_uploader", REPO / "components/episode-uploader/artifacts/episode_uploader.py")
converter = _load("convert_mcap_to_lerobot", REPO / "processing/convert_mcap_to_lerobot.py")


# --- Fakes with the lerobot 0.6.1 SO-101 interface ---------------------------
class FakeLeader:
    def __init__(self):
        self.t = 0

    def get_action(self):
        self.t += 1
        return {f"{m}.pos": float(i * 10 + self.t) for i, m in enumerate(recorder.MOTORS)}


class FakeFollower:
    def __init__(self):
        self.last = None

    def send_action(self, action):
        self.last = action
        return action

    def get_observation(self):
        obs = {k: v - 0.5 for k, v in self.last.items()}  # follower lags slightly
        obs["top"] = np.full((recorder.IMAGE_HEIGHT, recorder.IMAGE_WIDTH, 3), 128, dtype=np.uint8)
        return obs


def _cfg(out_dir: Path, fps: int = 20, **overrides):
    cfg = recorder.Config()
    cfg.output_dir = Path(out_dir)
    cfg.socket_path = Path(out_dir) / ".recorder.sock"
    cfg.fps = fps
    for k, v in overrides.items():
        setattr(cfg, k, v)
    return cfg


class RunningRecorder:
    """The real Recorder control loop running on a background thread."""

    def __init__(self, cfg):
        self.rec = recorder.Recorder(cfg, FakeFollower(), FakeLeader())
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self.rec.run, args=(self.stop_event,), daemon=True)

    def __enter__(self):
        self.thread.start()
        return self.rec

    def __exit__(self, *exc):
        self.stop_event.set()
        self.thread.join(timeout=5)


def _record(out_dir: Path, seconds: float = 0.6, fps: int = 20, task="test task", notes=""):
    with RunningRecorder(_cfg(out_dir, fps)) as rec:
        assert rec.submit({"cmd": "start", "task": task, "notes": notes})["ok"]
        time.sleep(seconds)
        reply = rec.submit({"cmd": "stop"})
    assert reply["ok"], reply
    return Path(reply["episode"]["path"]), reply["episode"]


# --- Recorder -> converter ----------------------------------------------------
def test_recorder_output_matches_converter_contract(tmp_path):
    mcap_path, summary = _record(tmp_path, task="pick the red cube", notes="left side")

    assert mcap_path.suffix == ".mcap" and mcap_path.is_file()
    assert not list(tmp_path.glob("*.part")), "temp file must be renamed when complete"
    assert summary["frames"] > 0 and summary["task"] == "pick the red cube"

    ep = converter.read_mcap_episode(mcap_path)
    n = len(ep["joint_positions"])
    assert n == summary["frames"]
    assert len(ep["actions"]) == n == len(ep["camera_frames"])
    assert all(len(p) == converter.NUM_JOINTS == 6 for p in ep["joint_positions"])
    assert ep["camera_frames"][0][:2] == b"\xff\xd8", "frames must be JPEG"
    meta = ep["metadata"]
    assert meta["task"] == "pick the red cube" and meta["notes"] == "left side"
    assert meta["num_frames"] == n and meta["duration_s"] > 0 and meta["auto_stopped"] is False


def test_converter_builds_lerobot_v3_dataset(tmp_path):
    rec_dir, out_dir = tmp_path / "rec", tmp_path / "out"
    rec_dir.mkdir()
    paths = [_record(rec_dir, task=t)[0] for t in ("pick the red cube", "stack the blocks", "pick the red cube")]
    episodes = [converter.read_mcap_episode(p) for p in paths]
    dataset = converter.convert_to_lerobot_v3(episodes, out_dir)
    keep = os.environ.get("KEEP_V3_DATASET")  # copy it out to load it with the real lerobot library
    if keep:
        shutil.rmtree(keep, ignore_errors=True)
        shutil.copytree(dataset, keep)

    import pandas as pd
    # v3 layout: many episodes per file, no v2 files.
    df = pd.read_parquet(dataset / "data/chunk-000/file-000.parquet")
    assert not (dataset / "meta/tasks.jsonl").exists() and not (dataset / "meta/episodes.jsonl").exists()
    assert sorted(df["episode_index"].unique()) == [0, 1, 2]
    assert df["index"].tolist() == list(range(len(df)))
    assert all(len(v) == 6 for v in df["observation.state"])
    assert all(v[-1] != 0 for v in df["action"]), "gripper is the last value, never padded"

    # Tasks typed at record time become LeRobot tasks (meta/tasks.parquet, task text as index).
    tasks = pd.read_parquet(dataset / "meta/tasks.parquet")
    assert tasks.index.tolist() == ["pick the red cube", "stack the blocks"]
    assert tasks["task_index"].tolist() == [0, 1]
    assert df.groupby("episode_index")["task_index"].first().tolist() == [0, 1, 0]

    eps = pd.read_parquet(dataset / "meta/episodes/chunk-000/file-000.parquet")
    assert [list(t) for t in eps["tasks"]] == [["pick the red cube"], ["stack the blocks"], ["pick the red cube"]]
    assert eps["dataset_from_index"].iloc[0] == 0 and eps["dataset_to_index"].iloc[-1] == len(df)
    assert (eps["dataset_to_index"] - eps["dataset_from_index"]).tolist() == eps["length"].tolist()

    # FPS is measured, not assumed; timestamps are relative and match it.
    info = json.loads((dataset / "meta/info.json").read_text())
    assert info["codebase_version"] == "v3.0"
    assert 12 <= info["fps"] <= 21, info["fps"]  # recorded at a 20 fps target
    assert info["total_tasks"] == 2 and info["total_frames"] == len(df) and info["total_episodes"] == 3
    for _, g in df.groupby("episode_index"):
        assert g["timestamp"].iloc[0] == 0.0
        assert np.allclose(np.diff(g["timestamp"]), 1 / info["fps"], atol=1e-6)
    # Each episode's video segment starts where the previous one ends.
    key = "videos/observation.images.top"
    assert eps[f"{key}/from_timestamp"].iloc[0] == 0.0
    assert np.allclose(eps[f"{key}/from_timestamp"].iloc[1:].values, eps[f"{key}/to_timestamp"].iloc[:-1].values)

    stats = json.loads((dataset / "meta/stats.json").read_text())
    assert len(stats["observation.state"]["mean"]) == 6 and len(stats["action"]["std"]) == 6
    if shutil.which("ffmpeg"):
        video = dataset / "videos/observation.images.top/chunk-000/file-000.mp4"
        assert video.is_file() and video.stat().st_size > 0
        assert np.array(stats["observation.images.top"]["mean"]).shape == (3, 1, 1)

def test_discard_leaves_no_file(tmp_path):
    with RunningRecorder(_cfg(tmp_path)) as rec:
        assert rec.submit({"cmd": "start", "task": "oops"})["ok"]
        time.sleep(0.2)
        assert rec.submit({"cmd": "discard"})["ok"]
        assert rec.submit({"cmd": "status"})["state"] == "idle"
    assert not list(tmp_path.glob("*.mcap")) and not list(tmp_path.glob("*.part"))


def test_double_start_and_idle_stop_are_rejected(tmp_path):
    with RunningRecorder(_cfg(tmp_path)) as rec:
        assert not rec.submit({"cmd": "stop"})["ok"]
        assert rec.submit({"cmd": "start"})["ok"]
        second = rec.submit({"cmd": "start"})
        assert not second["ok"] and second["error"] == "already recording"
        assert rec.submit({"cmd": "stop"})["ok"]
        assert not rec.submit({"cmd": "bogus"})["ok"]


def test_auto_stop_at_max_duration(tmp_path):
    with RunningRecorder(_cfg(tmp_path, max_episode_seconds=0.3)) as rec:
        assert rec.submit({"cmd": "start", "task": "forgot to stop"})["ok"]
        time.sleep(0.8)
        status = rec.submit({"cmd": "status"})
        late_stop = rec.submit({"cmd": "stop"})
    assert status["state"] == "idle"
    assert status["last_episode"]["auto_stopped"] is True
    assert not late_stop["ok"] and late_stop["last_episode"]["auto_stopped"] is True
    assert len(list(tmp_path.glob("*.mcap"))) == 1


def test_task_and_notes_are_sanitized(tmp_path):
    with RunningRecorder(_cfg(tmp_path)) as rec:
        reply = rec.submit({"cmd": "start", "task": "  pick\nthe\x00cube  ", "notes": "x" * 2000})
        rec.submit({"cmd": "discard"})
    assert reply["episode"]["task"] == "pick the cube"
    assert len(reply["episode"]["notes"]) == recorder.MAX_TEXT_LEN
    with RunningRecorder(_cfg(tmp_path, default_task="default job")) as rec:
        assert rec.submit({"cmd": "start", "task": "   "})["episode"]["task"] == "default job"
        rec.submit({"cmd": "discard"})


# --- Terminal client over the real control socket ----------------------------
@pytest.fixture
def live_socket():
    # Unix socket paths are limited to ~104 chars on macOS: keep this short.
    out_dir = Path(tempfile.mkdtemp(prefix="tr-", dir="/tmp"))  # nosec B108
    cfg = _cfg(out_dir)
    with RunningRecorder(cfg) as rec:
        server = recorder.start_control_server(cfg.socket_path, rec)
        try:
            yield out_dir, str(cfg.socket_path)
        finally:
            server.shutdown()
            server.server_close()
    shutil.rmtree(out_dir, ignore_errors=True)


def test_cli_session_uses_one_task_for_the_batch(live_socket, monkeypatch, capsys):
    out_dir, sock = live_socket
    answers = iter([
        "2",                    # how many episodes
        "pick the red cube",    # task, asked ONCE for the batch
        "left side",            # notes, asked once for the batch
        "", "",                 # episode 1: Enter to start, Enter to stop
        "", "d",                # episode 2: start, then discard
        "", "",                 # episode 2 redo: start, stop
    ])

    def fake_input(prompt=""):
        answer = next(answers)
        if prompt == "":  # the stop prompt: let a few frames record first
            time.sleep(0.25)
        return answer

    monkeypatch.setattr(builtins, "input", fake_input)
    assert record_cli.run(sock) == 0

    files = sorted(out_dir.glob("*.mcap"))
    assert len(files) == 2, "discarded attempt must not be saved"
    metas = [converter.read_mcap_episode(f)["metadata"] for f in files]
    assert [m["task"] for m in metas] == ["pick the red cube"] * 2
    assert [m["notes"] for m in metas] == ["left side"] * 2
    with pytest.raises(StopIteration):
        next(answers)  # no extra per-episode task/notes prompts were asked
    assert "Done: 2 episode(s) of 'pick the red cube' saved" in capsys.readouterr().out


def test_stale_part_files_are_removed_at_startup(tmp_path):
    (tmp_path / ".episode-old-abc123.mcap.part").write_bytes(b"killed mid-episode")
    (tmp_path / "episode-done.mcap").write_bytes(b"finished episode")

    assert recorder.remove_stale_parts(tmp_path) == 1

    assert not list(tmp_path.glob("*.part"))
    assert (tmp_path / "episode-done.mcap").is_file(), "finished episodes are kept"


def test_cli_reports_missing_recorder(capsys):
    assert record_cli.run("/tmp/does-not-exist.sock")  # nosec B108 == 1
    assert "isn't running" in capsys.readouterr().err


def test_control_socket_rejects_bad_input(live_socket):
    import socket as pysocket

    _, sock = live_socket
    with pysocket.socket(pysocket.AF_UNIX) as s:
        s.connect(sock)
        s.sendall(b"not json\n")
        reply = json.loads(s.makefile().readline())
    assert reply["ok"] is False and "bad request" in reply["error"]


# --- Recorder readiness guards --------------------------------------------------
def test_recorder_waits_for_the_settings_file(monkeypatch, tmp_path):
    """Without ports the service waits (stays RUNNING) instead of exiting, and doesn't touch hardware."""
    monkeypatch.setenv("OUTPUT_DIR", str(tmp_path))
    monkeypatch.delenv("ROBOT_PORT", raising=False)
    monkeypatch.delenv("TELEOP_PORT", raising=False)
    cfg = recorder.Config()
    assert cfg.settings_file == tmp_path / "recorder.json"
    stop = threading.Event()
    threading.Timer(0.3, stop.set).start()
    assert recorder.wait_for_ports(cfg, poll_seconds=0.05, stop_event=stop) is False


def test_recorder_reads_ports_and_camera_from_the_settings_file(monkeypatch, tmp_path):
    monkeypatch.setenv("OUTPUT_DIR", str(tmp_path))
    monkeypatch.delenv("ROBOT_PORT", raising=False)
    monkeypatch.delenv("TELEOP_PORT", raising=False)
    cfg = recorder.Config()
    stop = threading.Event()
    threading.Timer(5, stop.set).start()  # safety net
    writer = threading.Timer(0.2, lambda: (tmp_path / "recorder.json").write_text(
        json.dumps({"RobotPort": "/dev/fakeF", "TeleopPort": "/dev/fakeL", "CameraIndex": 2})))
    writer.start()
    assert recorder.wait_for_ports(cfg, poll_seconds=0.05, stop_event=stop) is True
    stop.set()
    assert (cfg.robot_port, cfg.teleop_port, cfg.camera_index) == ("/dev/fakeF", "/dev/fakeL", 2)


def test_recorder_ignores_a_broken_settings_file(monkeypatch, tmp_path):
    monkeypatch.setenv("OUTPUT_DIR", str(tmp_path))
    monkeypatch.delenv("ROBOT_PORT", raising=False)
    monkeypatch.delenv("TELEOP_PORT", raising=False)
    (tmp_path / "recorder.json").write_text("{not json")
    cfg = recorder.Config()
    assert cfg.load_settings() is False and cfg.robot_port == ""
    (tmp_path / "recorder.json").write_text(json.dumps(["not", "an", "object"]))
    assert cfg.load_settings() is False


def test_stack_has_no_recorder_parameters():
    """The participant no longer updates the stack: the ports live on the device (B.3)."""
    t = _template()
    assert not [p for p in t["Parameters"] if p.startswith("Recorder")]


def test_recorder_refuses_to_connect_uncalibrated(monkeypatch, tmp_path):
    monkeypatch.setenv("OUTPUT_DIR", str(tmp_path))
    monkeypatch.setenv("ROBOT_PORT", "/dev/fake0")
    monkeypatch.setenv("TELEOP_PORT", "/dev/fake1")

    class Uncalibrated:
        calibration_fpath = tmp_path / "missing.json"

        def connect(self, calibrate=True):
            raise AssertionError("must not connect (would prompt for calibration)")

    monkeypatch.setattr(recorder, "make_robot_and_teleop", lambda cfg: (Uncalibrated(), Uncalibrated()))

    recorder.main()  # logs the error and returns cleanly


# --- Recorder -> uploader -------------------------------------------------------
class FakeS3:
    def __init__(self):
        self.uploads = []

    def upload_file(self, filename, bucket, key):
        assert Path(filename).is_file()
        self.uploads.append((bucket, key))


class FakeMqtt:
    def __init__(self):
        self.messages = []

    def publish(self, topic, payload):
        self.messages.append((topic, payload))


def test_uploader_ships_finished_episodes_only(monkeypatch, tmp_path):
    episode, _ = _record(tmp_path)
    (tmp_path / ".episode-in-progress.mcap.part").write_bytes(b"partial")
    (tmp_path / "record.py").write_text("# client copied here by the recipe")

    monkeypatch.setenv("WATCH_DIR", str(tmp_path))
    monkeypatch.setenv("BUCKET_NAME", "test-bucket")
    monkeypatch.setenv("STABLE_SECONDS", "0")
    monkeypatch.setenv("AWS_IOT_THING_NAME", "pai-edge-workshop-edge-tesstest")
    cfg = uploader.Config()
    s3, mqtt = FakeS3(), FakeMqtt()

    assert uploader.scan_once(cfg, s3, mqtt) == 1

    assert s3.uploads == [("test-bucket", f"raw-episodes/{episode.name}")]
    topic, payload = mqtt.messages[0]
    # Device-scoped: must match the participant's IoT rule and IoT policy.
    assert topic == f"physical-ai/episodes/pai-edge-workshop-edge-tesstest/{episode.stem}"
    assert payload["thing_name"] == "pai-edge-workshop-edge-tesstest"
    assert payload["s3_uri"] == f"s3://test-bucket/raw-episodes/{episode.name}"
    assert (tmp_path / "uploaded" / episode.name).is_file()
    assert (tmp_path / ".episode-in-progress.mcap.part").is_file(), "partial file untouched"
    assert (tmp_path / "record.py").is_file(), "client script untouched"

    assert uploader.scan_once(cfg, s3, mqtt) == 0, "already-uploaded episode is not re-sent"


class FailingMqtt:
    def __init__(self):
        self.calls = 0

    def publish(self, topic, payload):
        self.calls += 1
        raise RuntimeError("NOT_AUTHORIZED")


def test_failed_metadata_publish_does_not_reupload(monkeypatch, tmp_path):
    """A rejected publish (e.g. stale topic after a policy change) must not loop."""
    episode, _ = _record(tmp_path)
    monkeypatch.setenv("WATCH_DIR", str(tmp_path))
    monkeypatch.setenv("BUCKET_NAME", "test-bucket")
    monkeypatch.setenv("STABLE_SECONDS", "0")
    monkeypatch.setenv("AWS_IOT_THING_NAME", "thing-a")
    cfg = uploader.Config()
    s3, mqtt = FakeS3(), FailingMqtt()

    assert uploader.scan_once(cfg, s3, mqtt) == 1
    assert uploader.scan_once(cfg, s3, mqtt) == 0

    assert len(s3.uploads) == 1, "episode uploaded exactly once"
    assert mqtt.calls == 1
    assert (tmp_path / "uploaded" / episode.name).is_file()


def test_missing_thing_name_skips_publish_but_uploads(monkeypatch, tmp_path):
    _record(tmp_path)
    monkeypatch.setenv("WATCH_DIR", str(tmp_path))
    monkeypatch.setenv("BUCKET_NAME", "test-bucket")
    monkeypatch.setenv("STABLE_SECONDS", "0")
    monkeypatch.delenv("AWS_IOT_THING_NAME", raising=False)
    cfg = uploader.Config()
    s3, mqtt = FakeS3(), FakeMqtt()

    assert uploader.scan_once(cfg, s3, mqtt) == 1
    assert len(s3.uploads) == 1 and mqtt.messages == []


# --- Topic contract: uploader <-> IoT rule <-> IoT policy -------------------------
def _template():
    yaml = pytest.importorskip("yaml")

    class Loader(yaml.SafeLoader):
        pass

    def cfn_tag(loader, suffix, node):
        if isinstance(node, yaml.ScalarNode):
            return {suffix: loader.construct_scalar(node)}
        if isinstance(node, yaml.SequenceNode):
            return {suffix: loader.construct_sequence(node, deep=True)}
        return {suffix: loader.construct_mapping(node, deep=True)}

    Loader.add_multi_constructor("!", cfn_tag)
    return yaml.load((REPO / "template.yaml").read_text(), Loader=Loader)


def _render(sub_value: str, prefix: str, participant: str) -> str:
    return (sub_value.replace("${ProjectPrefix}", prefix)
            .replace("${ParticipantId}", participant)
            .replace("${AWS::Region}", "us-east-1")
            .replace("${AWS::AccountId}", "123456789012"))


def test_topics_are_scoped_per_participant():
    """Two participants in one account must not receive each other's metadata."""
    import fnmatch
    import re as _re

    res = _template()["Resources"]
    sql_tmpl = res["IoTTopicRule"]["Properties"]["TopicRulePayload"]["Sql"]["Sub"]
    key = res["IoTTopicRule"]["Properties"]["TopicRulePayload"]["Actions"][0]["S3"]["Key"]
    statements = {s["Sid"]: s for s in res["IoTPolicy"]["Properties"]["PolicyDocument"]["Statement"]}

    def rule_filter(participant):
        sql = _render(sql_tmpl, "pai-edge-workshop", participant)
        return _re.search(r"FROM '([^']+)'", sql).group(1)

    def mqtt_match(topic_filter, topic):
        pattern = "^" + _re.escape(topic_filter).replace(r"\+", "[^/]+").replace(r"\#", ".*") + "$"
        return _re.match(pattern, topic) is not None

    def policy_allows_publish(participant, topic):
        arns = [_render(r["Sub"], "pai-edge-workshop", participant)
                for r in statements["PublishReceive"]["Resource"]]
        return any(fnmatch.fnmatchcase(f"arn:aws:iot:us-east-1:123456789012:topic/{topic}", a) for a in arns)

    thing_a, thing_b = "pai-edge-workshop-edge-alice", "pai-edge-workshop-edge-bob"
    topic_a = uploader.episode_topic(thing_a, "episode-1")

    # A's rule picks up A's episodes; B's rule does not.
    assert mqtt_match(rule_filter("alice"), topic_a)
    assert not mqtt_match(rule_filter("bob"), topic_a)
    # A's device may publish its own topic, but not into B's.
    assert policy_allows_publish("alice", topic_a)
    assert not policy_allows_publish("alice", uploader.episode_topic(thing_b, "episode-1"))
    # The S3 key uses the episode id: topic(4) in physical-ai/episodes/<thing>/<id>.
    assert key == "metadata/${topic(4)}/${timestamp()}.json"
    assert topic_a.split("/")[3] == "episode-1"


def test_template_fits_cloudformation_s3_limit():
    """The template is over the 51,200-char inline limit, so the CLI deploys it with
    --s3-bucket (the console uploads it to S3 itself).
    CloudFormation's limit for a template in S3 is 1 MB."""
    size = len((REPO / "template.yaml").read_bytes())
    assert size <= 1_000_000, f"template.yaml is {size} bytes"


def test_stack_builds_its_own_assets():
    """No author pre-steps: the stack publishes the components and builds the image."""
    t = _template()
    params, res = t["Parameters"], t["Resources"]
    for gone in ("ProcessingImageUri", "DeployGreengrassComponents", "GreengrassComponentVersion"):
        assert gone not in params
    assert {"AssetsBucketName", "AssetsBucketPrefix", "WorkshopVersion"} <= set(params)
    assert res["McapToLerobotPipeline"].get("Condition") is None
    assert res["WorkshopComponentDeployment"].get("Condition") is None
    assert "WorkshopAssets" in res["WorkshopComponentDeployment"]["DependsOn"]
    assert res["ProcessingRepository"]["Properties"]["EmptyOnDelete"] is True
    # The component names WorkshopAssets publishes match the recipes the deployment uses.
    code = res["WorkshopAssetsFunction"]["Properties"]["Code"]["ZipFile"]
    for name in res["WorkshopComponentDeployment"]["Properties"]["Components"]:
        assert name in code
        assert any(f"ComponentName: {name}" in r.read_text() or f'ComponentName: "{name}"' in r.read_text()
                   for r in (REPO / "components").glob("*/recipe.yaml"))


def test_assets_bundle_contains_what_the_stack_reads():
    import subprocess  # nosec B404
    import zipfile
    subprocess.run(["bash", str(REPO / "scripts" / "build-assets.sh")], check=True, capture_output=True)  # nosec B603,B607
    names = set(zipfile.ZipFile(REPO / "dist" / "workshop-assets.zip").namelist())
    for d in ("teleop-recorder", "episode-uploader"):
        assert f"components/{d}/recipe.yaml" in names
        assert any(n.startswith(f"components/{d}/artifacts/") and n.endswith(".py") for n in names)
    assert {"processing/Dockerfile", "processing/requirements.txt",
            "processing/convert_mcap_to_lerobot.py"} <= names


def test_inline_lambdas_can_import_cfnresponse():
    """CloudFormation only injects cfnresponse into inline (ZipFile) code that has the
    exact line `import cfnresponse`; `import boto3, cfnresponse` fails at import time
    and the custom resource hangs. Custom resources must also fail fast."""
    res = _template()["Resources"]
    for name, r in res.items():
        code = r.get("Properties", {}).get("Code", {})
        zipfile = code.get("ZipFile") if isinstance(code, dict) else None
        if isinstance(zipfile, str) and "cfnresponse" in zipfile:
            lines = [line.strip() for line in zipfile.splitlines()]
            assert "import cfnresponse" in lines, f"{name}: needs a separate `import cfnresponse` line"
        if str(r.get("Type", "")).startswith("Custom::"):
            assert r["Properties"].get("ServiceTimeout"), f"{name}: set ServiceTimeout"


def test_iot_policy_fits_size_limit():
    """AWS IoT rejects policies over 2,048 characters (checked with the longest ParticipantId)."""
    import json
    doc = _template()["Resources"]["IoTPolicy"]["Properties"]["PolicyDocument"]

    def render(node):
        if isinstance(node, dict):
            if set(node) == {"Sub"}:
                return (_render(node["Sub"], "pai-edge-workshop", "x" * 20)
                        .replace("${AWS::Region}", "ap-southeast-2")
                        .replace("${AWS::AccountId}", "123456789012"))
            return {k: render(v) for k, v in node.items()}
        if isinstance(node, list):
            return [render(v) for v in node]
        return node

    rendered = json.dumps(render(doc), separators=(",", ":"))
    assert "${" not in rendered
    assert len(rendered) <= 2048, len(rendered)


def test_bucket_blocks_public_access_and_requires_tls():
    props = _template()["Resources"]["McapDataBucket"]["Properties"]
    assert all(props["PublicAccessBlockConfiguration"].values())
    assert "BucketEncryption" in props
    stmts = _template()["Resources"]["McapDataBucketPolicy"]["Properties"]["PolicyDocument"]["Statement"]
    assert any(s["Effect"] == "Deny" and "aws:SecureTransport" in str(s.get("Condition")) for s in stmts)


def test_template_pins_the_assets_bundle_hash():
    """The stack refuses a zip whose SHA-256 differs from Mappings.Assets.Bundle.Sha256."""
    import hashlib
    import subprocess  # nosec B404
    subprocess.run(["bash", str(REPO / "scripts" / "build-assets.sh")], check=True, capture_output=True)  # nosec B603,B607
    sha = hashlib.sha256((REPO / "dist" / "workshop-assets.zip").read_bytes()).hexdigest()
    assert str(_template()["Mappings"]["Assets"]["Bundle"]["Sha256"]) == sha
    assert "AssetsSha256" not in _template()["Parameters"]  # not a parameter: updates must not keep an old value


def test_participants_keep_default_asset_parameters():
    """Own-account participants change no asset parameter: the link is the default."""
    params = _template()["Parameters"]
    assert params["AssetsBucketName"]["Default"] == ""
    assert params["AssetsBucketPrefix"]["Default"] == ""
    assert params["AssetsUrl"]["Default"].startswith("https://")


def test_assets_bundle_carries_the_simulator_and_the_stack_stages_it():
    """B.2 gets its template and helper files from the participant's bucket (no downloads)."""
    import subprocess
    import zipfile
    subprocess.run(["bash", str(REPO / "scripts" / "build-assets.sh")], check=True, capture_output=True)
    names = set(zipfile.ZipFile(REPO / "dist" / "workshop-assets.zip").namelist())
    assert "simulator/isaac-sim-stack.yaml" in names
    assert {"simulator/sim/teleop.py", "simulator/scripts/bootstrap.sh", "simulator/scripts/upload-episodes.sh",
            "simulator/scripts/desktop.sh", "simulator/scripts/desktop-session.sh"} <= names
    assert not any(n.endswith(("build-assets.sh", "deploy-stack.sh")) for n in names)
    t = _template()
    code = t["Resources"]["WorkshopAssetsFunction"]["Properties"]["Code"]["ZipFile"]
    assert "assets/isaac-sim-assets.zip" in code and "assets/isaac-sim-stack.yaml" in code
    assert "SimulatorTemplateUrl" in t["Outputs"]


def test_simulator_has_no_public_ip_and_no_open_ports():
    """The simulator is private only: VPC Block Public Access blocks internet gateway traffic, and
    the Isaac Sim stream has no login. It's reached through a Session Manager tunnel."""
    from cfnlint.decode import cfn_yaml
    t = cfn_yaml.load(str(REPO / "simulation" / "isaac-sim" / "infra" / "isaac-sim-stack.yaml"))
    res = t["Resources"]
    for gone in ("ViewerCidr", "NetworkMode"):
        assert gone not in t["Parameters"]
    eips = [k for k, v in res.items() if v["Type"] == "AWS::EC2::EIP"]
    assert eips == ["NatAddress"]
    sgs = [v for v in res.values() if v["Type"] == "AWS::EC2::SecurityGroup"]
    assert sgs and all("SecurityGroupIngress" not in v["Properties"] for v in sgs)
    nic = res["SimLaunchTemplate"]["Properties"]["LaunchTemplateData"]["NetworkInterfaces"][0]
    assert nic["AssociatePublicIpAddress"] is False
    subnets = res["SimGroup"]["Properties"]["VPCZoneIdentifier"]
    assert all(str(x).startswith("{'Ref': 'PrivateSubnet") for x in subnets)
    assert {"TunnelCommand", "DesktopUrl", "DesktopPasswordSecret"} <= set(t["Outputs"])
    assert t["Outputs"]["DesktopUrl"]["Value"] == "http://localhost:8080"
    assert '"portNumber":["8080"]' in str(t["Outputs"]["TunnelCommand"]["Value"])
    boot = (REPO / "simulation" / "isaac-sim" / "scripts" / "bootstrap.sh").read_text()
    assert "listen 127.0.0.1:8080;" in boot and "listen [::1]:8080;" in boot
    assert "listen 8080" not in boot and "listen 0.0.0.0" not in boot  # loopback only


def test_simulator_picks_gpu_types_by_attributes():
    """A fixed type list fails in Regions that don't offer every type (g6e.2xlarge isn't in
    eu-west-3), so the group selects NVIDIA g6/g5/g6e types by attributes."""
    from cfnlint.decode import cfn_yaml
    t = cfn_yaml.load(str(REPO / "simulation" / "isaac-sim" / "infra" / "isaac-sim-stack.yaml"))
    mip = t["Resources"]["SimGroup"]["Properties"]["MixedInstancesPolicy"]
    overrides = mip["LaunchTemplate"]["Overrides"]
    assert all("InstanceType" not in o for o in overrides)
    req = overrides[0]["InstanceRequirements"]
    assert set(req["AllowedInstanceTypes"]) == {"g6.*", "g5.*", "g6e.*"}
    assert req["AcceleratorManufacturers"] == ["nvidia"]
    assert mip["InstancesDistribution"]["OnDemandAllocationStrategy"] == "lowest-price"


# --- Permissions boundary for the simulator instance role (B.2) -------------------------------------
def _load_cfn(path):
    yaml = pytest.importorskip("yaml")

    class Loader(yaml.SafeLoader):
        pass

    def cfn_tag(loader, suffix, node):
        if isinstance(node, yaml.ScalarNode):
            return {suffix: loader.construct_scalar(node)}
        if isinstance(node, yaml.SequenceNode):
            return {suffix: loader.construct_sequence(node, deep=True)}
        return {suffix: loader.construct_mapping(node, deep=True)}
    Loader.add_multi_constructor("!", cfn_tag)
    return yaml.load(Path(path).read_text(), Loader=Loader)


_GONE = object()  # AWS::NoValue


def _resolve(x, ctx):
    """Minimal CloudFormation intrinsic resolver: Ref, GetAtt, Sub, If. Enough for these two templates."""
    import re as _re
    if isinstance(x, list):
        return [v for v in (_resolve(i, ctx) for i in x) if v is not _GONE]
    if isinstance(x, dict) and len(x) == 1:
        (k, v), = x.items()
        if k == "Ref":
            return _GONE if v == "AWS::NoValue" else ctx[v]
        if k == "GetAtt":
            return ctx[v]
        if k == "If":
            return _resolve(v[1] if ctx["__conditions__"][v[0]] else v[2], ctx)
        if k == "Sub":
            text, local = (v, {}) if isinstance(v, str) else (v[0], {a: _resolve(b, ctx) for a, b in v[1].items()})
            return _re.sub(r"\$\{([^}]+)\}", lambda m: str({**ctx, **local}[m.group(1)]), text)
    if isinstance(x, dict):
        return {k: _resolve(v, ctx) for k, v in x.items()}
    return x


def _statements(doc):
    stmts = doc["Statement"]
    stmts = stmts if isinstance(stmts, list) else [stmts]
    return [s for s in stmts if s.get("Effect") == "Allow"]


def _as_list(v):
    return v if isinstance(v, list) else [v]


def _covered(action, resource, boundary):
    import fnmatch
    svc = action.split(":")[0]
    for s in boundary:
        if not any(fnmatch.fnmatchcase(action.lower(), a.lower()) for a in _as_list(s["Action"])):
            continue
        for pat in _as_list(s["Resource"]):
            if pat == "*" or fnmatch.fnmatchcase(resource, pat):
                return True
    return False


_SSM_CORE = [
    "ssm:DescribeAssociation", "ssm:GetDeployablePatchSnapshotForInstance", "ssm:GetDocument", "ssm:DescribeDocument",
    "ssm:GetManifest", "ssm:GetParameter", "ssm:GetParameters", "ssm:ListAssociations", "ssm:ListInstanceAssociations",
    "ssm:PutInventory", "ssm:PutComplianceItems", "ssm:PutConfigurePackageResult", "ssm:UpdateAssociationStatus",
    "ssm:UpdateInstanceAssociationStatus", "ssm:UpdateInstanceInformation",
    "ssmmessages:CreateControlChannel", "ssmmessages:CreateDataChannel", "ssmmessages:OpenControlChannel",
    "ssmmessages:OpenDataChannel", "ec2messages:AcknowledgeMessage", "ec2messages:DeleteMessage",
    "ec2messages:FailMessage", "ec2messages:GetEndpoint", "ec2messages:GetMessages", "ec2messages:SendReply",
]  # AmazonSSMManagedInstanceCore
_SSM_NOT_NEEDED = {"ssm:GetParameter", "ssm:GetParameters"}
_SSM_INSTANCE_SCOPED = {"ssm:UpdateInstanceInformation", "ssm:PutComplianceItems",
                        "ssm:UpdateAssociationStatus", "ssm:UpdateInstanceAssociationStatus"}


def _boundary_and_role(sim_region, workshop_region_param):
    """Resolve the Part A boundary and the simulator's instance role policy with the default parameters."""
    acct = "123456789012"
    part_a_region = "us-east-1"
    bucket = f"pai-edge-workshop-{acct}-{part_a_region}"
    a = _load_cfn(REPO / "template.yaml")
    ctx_a = {"AWS::Partition": "aws", "AWS::AccountId": acct, "AWS::Region": part_a_region, "AWS::StackName": "pai-edge-workshop",
             "ProjectPrefix": a["Parameters"]["ProjectPrefix"]["Default"], "ParticipantId": a["Parameters"]["ParticipantId"]["Default"],
             "McapDataBucket.Arn": f"arn:aws:s3:::{bucket}", "__conditions__": {}}
    boundary = _statements(_resolve(a["Resources"]["SimulatorInstanceBoundary"]["Properties"]["PolicyDocument"], ctx_a))
    s = _load_cfn(REPO / "simulation" / "isaac-sim" / "infra" / "isaac-sim-stack.yaml")
    conds = {"HasWorkshopRegion": bool(workshop_region_param), "BundleInS3": False, "HasHelperUrl": False}
    sp = s["Parameters"]
    ctx_s = {"AWS::Partition": "aws", "AWS::AccountId": acct, "AWS::Region": sim_region, "AWS::StackName": "pai-isaac-sim",
             "AWS::StackId": f"arn:aws:cloudformation:{sim_region}:{acct}:stack/pai-isaac-sim/11111111-2222-3333-4444-555555555555",
             "WorkshopStackName": sp["WorkshopStackName"]["Default"], "ParticipantId": sp["ParticipantId"]["Default"],
             "EpisodeBucketName": bucket, "WorkshopRegion": workshop_region_param, "HelperBundleUrl": "",
             "DesktopLoginSecret": f"arn:aws:secretsmanager:{sim_region}:{acct}:secret:pai-edge-workshop-sim-login-pai-isaac-sim-AbCdEf",
             "__conditions__": conds}
    role = s["Resources"]["SimInstanceRole"]["Properties"]
    docs = [_resolve(p["PolicyDocument"], ctx_s) for p in role["Policies"]]
    return a, s, boundary, [st for d in docs for st in _statements(d)], role, ctx_s


@pytest.mark.parametrize("sim_region,workshop_region", [("us-east-1", ""), ("us-west-2", "us-east-1")])
def test_simulator_boundary_covers_everything_the_instance_role_does(sim_region, workshop_region):
    """The boundary must allow every action the simulator's instance role is granted, or the simulator
    fails at run time. Checked for the same Region as Part A, and for another Region (GPU capacity)."""
    _, _, boundary, role_stmts, role, _ = _boundary_and_role(sim_region, workshop_region)
    assert [str(p) for p in role["ManagedPolicyArns"]]  # only the SSM managed policy is attached
    assert all("AmazonSSMManagedInstanceCore" in str(p) for p in role["ManagedPolicyArns"])
    missing = []
    # The SSM Agent (Session Manager, Run Command). Its status updates only need this account's
    # instances and documents, and the instance reads no SSM parameters, so the boundary leaves
    # those out of AmazonSSMManagedInstanceCore on purpose.
    instance = "arn:aws:ec2:us-east-1:123456789012:instance/i-0123456789abcdef0"
    for action in _SSM_CORE:
        if action in _SSM_NOT_NEEDED:
            assert not _covered(action, "*", boundary), f"{action} is allowed on *"
            continue
        res = instance if action in _SSM_INSTANCE_SCOPED else "*"
        if not _covered(action, res, boundary):
            missing.append((action, res))
    for st in role_stmts:
        for action in _as_list(st["Action"]):
            for res in _as_list(st["Resource"]):
                if res != "*":
                    arn_service = res.split(":")[2] if res.startswith("arn:") else ""
                    if arn_service != action.split(":")[0]:
                        continue  # an action only applies to resources of its own service
                if not _covered(action, res, boundary):
                    missing.append((action, res))
    assert not missing, f"boundary does not allow: {missing}"


def test_simulator_boundary_allows_no_management_actions_and_is_small_enough():
    import json
    a, _, boundary, _, _, _ = _boundary_and_role("us-east-1", "")
    actions = [x for st in boundary for x in _as_list(st["Action"])]
    assert not [x for x in actions if x == "*" or x.endswith(":*") or x.split(":")[0] in ("iam", "sts", "ec2", "organizations")]
    assert len(json.dumps(boundary, separators=(",", ":"))) < 6144  # IAM limit for a managed policy / boundary


def test_deploy_role_can_only_create_roles_with_the_boundary():
    a = _load_cfn(REPO / "template.yaml")
    stmts = a["Resources"]["SimulatorDeployRole"]["Properties"]["Policies"][0]["PolicyDocument"]["Statement"]
    all_actions = [x for s in stmts for x in _as_list(s["Action"])]
    assert all_actions.count("iam:CreateRole") == 1  # only in the statement that requires the boundary
    create = [s for s in stmts if "iam:CreateRole" in _as_list(s["Action"])][0]
    assert create["Condition"] == {"StringEquals": {"iam:PermissionsBoundary": {"Ref": "SimulatorInstanceBoundary"}}}
    # nothing lets a template change or remove the boundary afterwards, or write IAM policies elsewhere
    assert "iam:PutRolePermissionsBoundary" not in all_actions and "iam:DeleteRolePermissionsBoundary" not in all_actions
    assert "iam:*" not in all_actions
    attach = [s for s in stmts if "iam:AttachRolePolicy" in _as_list(s["Action"])][0]
    assert "AmazonSSMManagedInstanceCore" in str(attach["Condition"])


def test_simulator_instance_role_uses_the_boundary_the_part_a_stack_creates():
    a, s, _, _, role, ctx_s = _boundary_and_role("us-east-1", "")
    ctx_a = {"AWS::Partition": "aws", "AWS::AccountId": ctx_s["AWS::AccountId"], "ProjectPrefix": a["Parameters"]["ProjectPrefix"]["Default"],
             "ParticipantId": a["Parameters"]["ParticipantId"]["Default"]}
    name = _resolve(a["Resources"]["SimulatorInstanceBoundary"]["Properties"]["ManagedPolicyName"], ctx_a)
    expected = f"arn:aws:iam::{ctx_s['AWS::AccountId']}:policy/{name}"
    assert _resolve(role["PermissionsBoundary"], ctx_s) == expected
