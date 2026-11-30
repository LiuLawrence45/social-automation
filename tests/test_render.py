from __future__ import annotations

import argparse
import hashlib
import json
import struct
from pathlib import Path

import pytest

from pipeline import posture, render, studio


def bmp(width, height, pixel, bits=24, top_down=False):
    step = bits // 8
    row_size = ((bits * width + 31) // 32) * 4
    rows = []
    for y in (range(height) if top_down else range(height - 1, -1, -1)):
        row = bytearray()
        for x in range(width):
            red, green, blue = pixel(x, y)
            row += bytes([blue, green, red] + ([255] if step == 4 else []))
        row += bytes(row_size - len(row))
        rows.append(bytes(row))
    header = b"BM" + struct.pack("<IHHI", 54 + row_size * height, 0, 0, 54)
    info = struct.pack("<IiiHHIIiiII", 40, width, -height if top_down else height, 1, bits, 0, row_size * height, 2835, 2835, 0, 0)
    return render.Bitmap(header + info + b"".join(rows))


def gradient(x, y):
    return (x * 10, y * 20, 7)


@pytest.mark.parametrize("bits,top_down", [(24, False), (32, True)])
def test_bitmap_reads_pixels_and_crops(bits, top_down):
    image = bmp(7, 5, gradient, bits, top_down)
    assert (image.width, image.height) == (7, 5)
    assert image.pixel(3, 2) == (30, 40, 7)
    assert image.pixel(6, 4) == (60, 80, 7)
    step = bits // 8
    crop = image.crop(2, 1, 3, 2)
    assert len(crop) == 3 * 2 * step
    assert crop[0:3] == bytes([7, 20, 20])
    assert image.pix_fmt == ("bgra" if bits == 32 else "bgr24")


def stage_with_marker(number, left=3, top=124, cell=6, bits=16, margin=2, damage=None):
    stage = render.Stage(None)
    stage.viewport = (left, top, 400, 300)
    stage.marker = {"cell": cell, "bits": bits, "margin": margin}
    stage.scale = 1.0
    pattern = [1, 0] + [(number >> bit) & 1 for bit in range(bits - 1, -1, -1)] + [0, 1]
    if damage is not None:
        pattern[damage] = 1 - pattern[damage]

    def pixel(x, y):
        inside_x, inside_y = x - left - margin, y - top - margin
        if 0 <= inside_y < cell and 0 <= inside_x < cell * len(pattern):
            value = 255 if pattern[inside_x // cell] else 0
            return (value, value, value)
        return (90, 140, 200)

    return stage, bmp(left + 200, top + 40, pixel)


def test_frame_marker_round_trip():
    for number in (0, 1, 1835, 42435, 65535):
        stage, image = stage_with_marker(number)
        assert stage.read_marker(image) == number


def test_frame_marker_rejects_a_broken_guard_cell_or_scene_colour():
    stage, image = stage_with_marker(77, damage=0)
    assert stage.read_marker(image) is None
    stage, _ = stage_with_marker(77)
    assert stage.read_marker(bmp(260, 200, lambda x, y: (90, 140, 200))) is None


def test_crop_uses_the_long_side_when_the_camera_is_rolled():
    stage = render.Stage(None, roll=90.0)
    stage.viewport = (3, 124, 1914, 882)
    assert stage.crop_size() == (1568, 882)
    assert stage.video_filter().startswith("transpose=2,scale=1080:1920")
    upright = render.Stage(None, roll=0.0)
    upright.viewport = (3, 124, 1914, 882)
    assert upright.crop_size() == (496, 882)
    assert upright.video_filter().startswith("scale=1080:1920")


def test_shots_render_grouped_by_set_and_can_be_picked():
    timeline = {"shots": [{"id": "a", "set": "hall"}, {"id": "b", "set": "street"}, {"id": "c", "set": "hall"}, {"id": "d", "set": "street"}]}
    assert render.by_set(timeline["shots"]) == [0, 2, 1, 3]
    assert [shot["id"] for shot in render.pick_shots(timeline, "c, a")] == ["a", "c"]
    assert render.pick_shots(timeline, None) == timeline["shots"]
    with pytest.raises(render.RenderError, match="unknown shot"):
        render.pick_shots(timeline, "zz")



def test_load_timeline_applies_the_judge_choice(tmp_path):
    import json

    (tmp_path / "timeline.json").write_text(json.dumps({"fps": 30, "shots": [{"id": "a", "camera": {"on": "me"}}, {"id": "b", "camera": {"from": "wide"}}]}))
    assert render.load_timeline(tmp_path)["shots"][0]["camera"] == {"on": "me"}
    (tmp_path / "judge.json").write_text(json.dumps({"shots": [{"id": "a", "chosen": {"camera": {"on": "me", "yaw": 40}}}]}))
    assert [s["camera"] for s in render.load_timeline(tmp_path)["shots"]] == [{"on": "me", "yaw": 40}, {"from": "wide"}]
    assert render.load_timeline(tmp_path, judged=False)["shots"][0]["camera"] == {"on": "me"}


def test_a_timeline_built_from_an_older_shot_list_is_refused(tmp_path):
    import hashlib
    import json

    (tmp_path / "shotlist.json").write_text('{"shots": []}')
    built = hashlib.sha1((tmp_path / "shotlist.json").read_bytes()).hexdigest()
    (tmp_path / "timeline.json").write_text(json.dumps({"fps": 30, "shots": [], "built_from": {"shotlist_sha1": built}}))
    assert render.load_timeline(tmp_path)["shots"] == []
    (tmp_path / "shotlist.json").write_text('{"shots": [{"id": "a"}]}')
    with pytest.raises(render.RenderError, match="pipeline.story timeline"):
        render.load_timeline(tmp_path)


class KeptStage:
    """Stands in for Studio: a shot that is captured gets a clip, and nothing is drawn."""
    roll, captures, retries = 90.0, 0, 0

    def __init__(self, job, timeline):
        self.job, self.timeline = job, timeline
        self.director = argparse.Namespace(load=lambda timeline: None, installs=0)

    def crop_size(self):
        return (1496, 842)

    def calibrate(self):
        return {"crop": [1496, 842]}

    def capture(self, frames, encode):
        shot = [shot for shot in self.timeline["shots"] if shot["frame_start"] == frames[0]][0]
        (self.job / "render" / (shot["id"] + ".h264")).write_bytes(shot["id"].encode("utf-8"))
        return {"frames": len(frames)}


@pytest.fixture
def kept_job(tmp_path, monkeypatch):
    director = tmp_path / "director"
    (director / "sets").mkdir(parents=True)
    (director / "util.luau").write_text("return {}")
    for name in ("hall", "room"):
        (director / "sets" / (name + ".luau")).write_text("-- " + name)
    job = tmp_path / "job"
    job.mkdir()
    (job / "poses.json").write_text(json.dumps({"lean": {"joints": {"Head": [0, 10, 0]}}, "wave": {"joints": {"Head": [0, 20, 0]}}}))
    shots = [{"id": "a", "set": "hall", "cast": [{"who": "me", "pose": "lean"}]},
             {"id": "b", "set": "hall", "cast": [{"who": "you", "pose": "wave"}]},
             {"id": "c", "set": "room"},
             {"id": "d", "set": "room", "cast": [{"who": "me", "pose": [{"t": 0, "pose": "stand+wave"}]}]}]
    for index, shot in enumerate(shots):
        shot.update(frame_start=index * 30, frame_end=index * 30 + 30, start=float(index), end=float(index + 1))
    timeline = {"fps": 30, "width": 1080, "height": 1920, "duration": 4.0, "frames": 120, "shots": shots,
                "cast": {"me": {"rig": "avatar", "bundle": 1}, "you": {"rig": "avatar", "bundle": 2}}}
    (job / "timeline.json").write_text(json.dumps(timeline))
    monkeypatch.setattr(studio, "DIRECTOR_DIR", director)
    monkeypatch.setattr(studio, "_JOB", job)
    monkeypatch.setattr(render, "ffmpeg_bin", lambda: "ffmpeg")
    monkeypatch.setattr(render.subprocess, "run", lambda command, **kwargs: Path(command[-1]).write_bytes(b"video"))
    return job


def render_again(job, **options):
    timeline = json.loads((job / "timeline.json").read_text())
    args = argparse.Namespace(**dict({"job": str(job), "shots": None, "force": False, "reuse": False, "crf": 14, "skip_posture": False}, **options))
    return render.command_video(KeptStage(job, timeline), args)


def keys(job, capsys, *extra):
    capsys.readouterr()
    assert render.main(["keys", "--job", str(job)] + list(extra)) == 0
    return json.loads(capsys.readouterr().out)


def rewrite(path, change):
    data = json.loads(path.read_text())
    change(data)
    path.write_text(json.dumps(data))


def test_a_shot_is_rendered_again_only_when_something_it_is_built_from_changed(kept_job):
    job = kept_job
    assert render_again(job)["shots_rendered"] == ["a", "b", "c", "d"]
    report = render_again(job)
    assert report["shots_rendered"] == [] and report["shots_kept"] == 4 and report["shots_kept_from_older_director"] == []
    rewrite(job / "poses.json", lambda poses: poses["wave"]["joints"].update(Head=[0, 25, 0]))
    assert render_again(job)["shots_rendered"] == ["b", "d"]
    rewrite(job / "poses.json", lambda poses: poses.update(bow={"joints": {"Head": [30, 0, 0]}}))
    assert render_again(job)["shots_rendered"] == []
    (studio.DIRECTOR_DIR / "sets" / "room.luau").write_text("-- room, with a lamp")
    assert render_again(job)["shots_rendered"] == ["c", "d"]
    rewrite(job / "timeline.json", lambda timeline: timeline["cast"]["you"].update(hair_fit={"scale": [1.1, 1, 1.2]}))
    assert render_again(job)["shots_rendered"] == ["b"]
    rewrite(job / "timeline.json", lambda timeline: timeline["shots"][0]["cast"][0].update(face="scared"))
    assert render_again(job)["shots_rendered"] == ["a"]
    rewrite(job / "timeline.json", lambda timeline: timeline.update(defaults={"lights": {"hall": {"sky": {"level": 0.2}}}}))
    assert render_again(job)["shots_rendered"] == ["a", "b", "c", "d"]


def test_a_director_fix_renders_every_shot_again_unless_shots_are_reused(kept_job, capsys):
    job = kept_job
    render_again(job)
    (studio.DIRECTOR_DIR / "util.luau").write_text("return { fixed = true }")
    listed = keys(job, capsys)
    assert listed["current"] == 0 and listed["stale"] == [] and listed["older_director"] == ["a", "b", "c", "d"]
    report = render_again(job, reuse=True)
    assert report["shots_rendered"] == [] and report["shots_kept_from_older_director"] == ["a", "b", "c", "d"]
    rewrite(job / "timeline.json", lambda timeline: timeline["shots"][2].update(lights={"lamp": {"level": 2}}))
    report = render_again(job, reuse=True)
    assert report["shots_rendered"] == ["c"] and report["shots_kept_from_older_director"] == ["a", "b", "d"]
    report = render_again(job)
    assert report["shots_rendered"] == ["a", "b", "d"] and report["shots_kept_from_older_director"] == []
    assert render_again(job)["shots_rendered"] == []
    assert render_again(job, force=True)["shots_rendered"] == ["a", "b", "c", "d"]


def test_a_key_in_the_earlier_form_keeps_its_shot_while_it_still_matches(kept_job, capsys):
    job = kept_job
    render_again(job)
    timeline = render.load_timeline(job)

    def earlier(shot, director=None):
        basis = {"shot": shot, "cast": timeline["cast"], "fps": 30, "roll": 90.0, "crop": (1496, 842),
                 "director": studio.director_hash() if director is None else director}
        return hashlib.sha1(json.dumps(basis, sort_keys=True).encode("utf-8")).hexdigest()[:16]

    for shot in timeline["shots"]:
        (job / "render" / (shot["id"] + ".key")).write_text(earlier(shot))
    assert keys(job, capsys) == {"shots": 4, "current": 4, "stale": [], "older_director": [], "earlier_form": 4}
    (job / "judge.json").write_text(json.dumps({"posture": {"key": posture.key_for(render.load_timeline(job, judged=False), {}, earlier=True), "shots": [{"id": "a"}]}}))
    assert posture.record_current(job, render.load_timeline(job, judged=False))
    assert keys(job, capsys, "--upgrade")["posture_key_upgraded"] is True
    assert (job / "render" / "a.key").read_text().split()[0] == "2" and render_again(job)["shots_rendered"] == []
    record = json.loads((job / "judge.json").read_text())["posture"]
    assert record["key"] == posture.key_for(render.load_timeline(job, judged=False), {}) and record["source"] == studio.source_hash()
    rewrite(job / "poses.json", lambda poses: poses.update(bow={"joints": {"Head": [30, 0, 0]}}))
    assert posture.record_current(job, render.load_timeline(job, judged=False))
    # A key made under --reuse left the director out: it keeps its shot only under --reuse.
    (job / "render" / "c.key").write_text(earlier(timeline["shots"][2], director=""))
    assert keys(job, capsys)["older_director"] == ["c"] and render_again(job, reuse=True)["shots_rendered"] == []
    assert (job / "render" / "c.key").read_text().split()[2] == "unknown" and render_again(job)["shots_rendered"] == ["c"]
    # Once the director has changed, a key in the earlier form no longer matches and its shot is rendered again.
    for shot in timeline["shots"][:2]:
        (job / "render" / (shot["id"] + ".key")).write_text(earlier(shot))
    (studio.DIRECTOR_DIR / "util.luau").write_text("return { fixed = true }")
    assert render_again(job, reuse=True)["shots_rendered"] == ["a", "b"]
    assert not posture.record_current(job, render.load_timeline(job, judged=False))
