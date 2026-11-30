import hashlib
import json
import shutil
from pathlib import Path

import pytest

from pipeline import bed, checks, judge, make, posture, story as story_mod, studio

SAMPLE = Path(__file__).resolve().parent.parent / "examples" / "found-box"
STAGE_ORDER = ["pipeline.sound", "pipeline.judge shots", "pipeline.judge posture", "pipeline.render video", "pipeline.edit", "pipeline.quality"]


class Fake:
    """Stands in for every stage command: writes what the real stage would, with no Studio, key or network."""

    def __init__(self, job, failing=None, head=0.3, posture_failed=None, older=()):
        self.job = Path(job)
        self.calls = []
        self.failing = failing or {}
        self.head = head
        self.posture_failed = posture_failed or []
        self.older = list(older)
        self.envs = []

    def __call__(self, command, cwd, env, log):
        module, args = command[2], command[3:]
        self.calls.append([module] + list(args))
        self.envs.append({"cwd": str(cwd), "WRITER_LEDGER": env.get("WRITER_LEDGER"), "STUDIO_HOLDER": env.get("STUDIO_HOLDER")})
        job = self.job
        if module == "pipeline.writer":
            story = {"version": 1, "slug": job.name, "title": "T", "source": {"kind": "original"}, "music": "A thin drone.",
                     "lines": [{"speaker": "narrator", "text": "The till beeped at night."}, {"speaker": "kiosk", "text": "Unexpected item."}],
                     "cast": [{"speaker": "narrator", "name": "Narrator", "kind": "role"},
                              {"speaker": "kiosk", "name": "Kiosk", "kind": "voice", "role": "the machine", "voice": {"gender": "female", "processing": "none"}}],
                     "sound_cues": [{"line": 1, "at": "start", "kind": "sfx", "prompt": "A beep.", "seconds": 1.0}]}
            (job / "story.json").write_text(json.dumps(story), encoding="utf-8")
            (job / "script_judge.json").write_text(json.dumps({"version": 1, "stopped": "passed", "spent_usd": 0.06}), encoding="utf-8")
            with open(env["WRITER_LEDGER"], "a", encoding="utf-8") as handle:
                handle.write(json.dumps({"cost_usd": 0.06}) + "\n")
        elif module == "pipeline.voice":
            story = story_mod.validate_story(json.loads((job / "story.json").read_text(encoding="utf-8")))
            speakers = [line["speaker"] for line in story_mod.story_lines(story) for _ in story_mod.tokenize(line["text"])]
            tokens = story_mod.tokenize(story["script"])
            words = [{"i": i, "token": token, "display": token, "start": round(i * 0.3, 3), "end": round(i * 0.3 + 0.25, 3), "sentence": 0, "speaker": speakers[i]}
                     for i, token in enumerate(tokens)]
            (job / "words.json").write_text(json.dumps({"version": 1, "audio": "narration.wav", "duration": round(len(tokens) * 0.3, 3), "words": words}), encoding="utf-8")
            (job / "narration.wav").write_bytes(b"RIFF")
            provider = "say" if "--provider" in args or (story.get("voice") or {}).get("provider") == "say" else "elevenlabs"
            (job / "voice_report.json").write_text(json.dumps({"provider": provider, "final_wpm": 200, "speakers": {"narrator": {"characters_billed": 1000}}}), encoding="utf-8")
        elif module == "pipeline.story":
            return story_mod.main(list(args))
        elif module == "pipeline.sound":
            (job / "bed.wav").write_bytes(b"RIFF")
            provider = "synthetic" if "synthetic" in args else "elevenlabs"
            (job / "sound_report.json").write_text(json.dumps({"provider": provider, "duration": 5.0, "generated": 1, "reused": 0, "items": [{"cost": "500"}], "music": {"cost": None}}), encoding="utf-8")
        elif module == "pipeline.judge" and args[0] == "shots":
            timeline = json.loads((job / "timeline.json").read_text(encoding="utf-8"))
            old = json.loads((job / "judge.json").read_text(encoding="utf-8")) if (job / "judge.json").is_file() else {"usage": {"cost_usd": 0.0}}
            shots = [{"id": shot["id"], "chosen": {"camera": dict(shot["camera"]), "metrics": {"head": [0.5, self.head]}}} for shot in timeline["shots"]]
            cost = 0.0 if "none" in args else 0.05
            (job / "judge.json").write_text(json.dumps(dict(old, shots=shots, usage={"cost_usd": old["usage"]["cost_usd"] + cost}, config={"model": "m"}, variety={"problems": []})), encoding="utf-8")
        elif module == "pipeline.judge" and args[0] == "posture":
            doc = json.loads((job / "judge.json").read_text(encoding="utf-8"))
            studio.use_job(job)
            doc["posture"] = {"key": posture.key_for(json.loads((job / "timeline.json").read_text(encoding="utf-8")), judge.chosen_cameras(job)), "source": studio.source_hash(),
                              "shots": [{"id": shot_id, "reasons": ["floating: a prop touches nothing"]} for shot_id in self.posture_failed],
                              "summary": {"shots": len(doc["shots"]), "failed": len(self.posture_failed), "failed_ids": list(self.posture_failed)}}
            (job / "judge.json").write_text(json.dumps(doc), encoding="utf-8")
            (job / "posture.json").write_text(json.dumps({"version": 1, "shots": {}}), encoding="utf-8")
            return 1 if self.posture_failed else 0
        elif module == "pipeline.render":
            timeline = json.loads((job / "timeline.json").read_text(encoding="utf-8"))
            (job / "video.mp4").write_bytes(json.dumps(timeline["shots"], sort_keys=True).encode("utf-8"))
            (job / "shots.json").write_text(json.dumps(story_mod.shots_handoff(timeline)), encoding="utf-8")
            (job / "render_report.json").write_text(json.dumps({"frames_total": 10, "frames_rendered": 10, "frames_per_second": 6, "shots_kept": len(self.older), "shots_kept_from_older_director": self.older}), encoding="utf-8")
        elif module == "pipeline.edit":
            (job / "final.mp4").write_bytes(b"final" + (job / "video.mp4").read_bytes())
            (job / "edit_report.json").write_text(json.dumps({"output_duration": 5.0, "caption_events": 9}), encoding="utf-8")
        elif module == "pipeline.quality":
            timeline = json.loads((job / "timeline.json").read_text(encoding="utf-8"))
            judges = {"posture": {"failing": [shot_id for shot_id, keys in self.failing.items() if "posture" in keys]},
                      "story": {"failing": [shot_id for shot_id, keys in self.failing.items() if "story" in keys]}}
            shots = [{"id": shot["id"], "set": shot["set"], "line": shot.get("text"), "judges": {key: {"reason": "it failed"} for key in self.failing.get(shot["id"], [])}}
                     for shot in timeline["shots"]]
            summary = {"shots": len(shots), "pass": len(shots) - len(self.failing), "fail": len(self.failing), "incomplete": 0, "judges": judges}
            (job / "quality.json").write_text(json.dumps({"summary": summary, "shots": shots}), encoding="utf-8")
            (job / "QUALITY.md").write_text("# Quality\n", encoding="utf-8")
            ledger = job / "quality" / "ledger.json"
            ledger.parent.mkdir(exist_ok=True)
            runs = json.loads(ledger.read_text(encoding="utf-8")) if ledger.is_file() else {"runs": []}
            runs["runs"].append({"cost_usd": 0.1})
            ledger.write_text(json.dumps(runs), encoding="utf-8")
        return 0

    def modules(self):
        return [" ".join(call[:2]) if call[0] in ("pipeline.judge", "pipeline.story", "pipeline.render", "pipeline.writer") else call[0] for call in self.calls]


def good_sample(tmp_path):
    """The sample story with a shot list that passes the defaults."""
    source = tmp_path / "source"
    shutil.copytree(str(SAMPLE), str(source))
    story = json.loads((source / "story.json").read_text(encoding="utf-8"))
    story["judge"] = {"provider": "anthropic", "posture": True, "variety": {"cap": 1.0, "slack": 0.0, "min_moving": 0.0}}
    (source / "story.json").write_text(json.dumps(story), encoding="utf-8")
    shotlist = json.loads((source / "shotlist.json").read_text(encoding="utf-8"))
    for shot in shotlist["shots"]:
        tag(shot)
        for actor in shot.get("cast", []):
            actor.setdefault("action", "nod")
    (source / "shotlist.json").write_text(json.dumps(shotlist), encoding="utf-8")
    return source


def tag(shot):
    if not judge.is_locked(shot):
        shot["camera"].setdefault("type", judge.camera_type(shot["camera"]))


def run(job, fake, *args):
    return make.main(["--out", str(job)] + list(args), runner=fake)


def state_of(job):
    return json.loads((job / "make.json").read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def keys(monkeypatch):
    for name in ("ELEVENLABS_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.setenv(name, "x")
    monkeypatch.delenv("MAKE_WRITER", raising=False)
    monkeypatch.delenv("MAKE_RUN", raising=False)


def test_dry_run_runs_and_writes_nothing(tmp_path, capsys):
    job = tmp_path / "job"
    fake = Fake(job)
    assert run(job, fake, "--story", str(SAMPLE / "story.json"), "--dry-run") == 0
    assert not job.exists() and fake.calls == []
    printed = capsys.readouterr().out
    assert all(stage in printed for stage in make.STAGES)


def test_sample_stops_on_the_defaults_then_finishes(tmp_path):
    job = tmp_path / "job"
    fake = Fake(job)
    assert run(job, fake, "--story", str(SAMPLE / "story.json")) == 3
    assert state_of(job)["stages"]["checks"]["status"] == "needs_agent"
    request = (job / "REQUEST-checks.md").read_text(encoding="utf-8")
    assert "no_idle" in request and "s04" in request and "camera_tag" in request and "pipeline.make --out" in request and "{run}" not in request
    assert "pipeline.judge shots" not in fake.modules()
    story = json.loads((job / "story.json").read_text(encoding="utf-8"))
    story["judge"]["variety"] = {"cap": 1.0, "slack": 0.0, "min_moving": 0.0}
    (job / "story.json").write_text(json.dumps(story), encoding="utf-8")
    shotlist = json.loads((job / "shotlist.json").read_text(encoding="utf-8"))
    shotlist["shots"][3]["cast"][1]["action"] = "nod"
    for shot in shotlist["shots"]:
        tag(shot)
    (job / "shotlist.json").write_text(json.dumps(shotlist), encoding="utf-8")
    assert checks.check_job(job)["errors"] == []
    assert run(job, fake) == 0
    state = state_of(job)
    assert [state["stages"][stage]["status"] for stage in make.STAGES] == ["done"] * len(make.STAGES)
    assert not (job / "REQUEST-checks.md").exists() and (job / "requests_done").is_dir()
    table = (job / "MAKE.md").read_text(encoding="utf-8")
    assert (job / "final.mp4").is_file() and "| render | done |" in table and "| final | done | 1 |" in table
    assert state["stages"]["camera"]["spend_usd"] == pytest.approx(0.05) and state["stages"]["quality"]["spend_usd"] == pytest.approx(0.1)
    assert make.ledger_total(job) == pytest.approx(0.30)
    assert state["stages"]["voice"]["inputs"] and state["stages"]["render"]["outputs"] == ["video.mp4", "shots.json"]
    assert [name for name in fake.modules() if name != "pipeline.story timeline"][-6:] == STAGE_ORDER


def test_checks_read_the_shot_list_not_a_stale_timeline(tmp_path):
    job = tmp_path / "job"
    assert run(job, Fake(job), "--story", str(SAMPLE / "story.json"), "--to", "shots") == 0
    assert "camera_variety" in checks.check_job(job)["counts"]
    shotlist = json.loads((job / "shotlist.json").read_text(encoding="utf-8"))
    by = {shot["id"]: shot for shot in shotlist["shots"]}
    by["s01"]["camera"]["type"] = by["s04"]["camera"]["type"] = "wide"
    by["s04"]["cast"][1]["action"] = "nod"
    by["s06"]["camera"]["pitch"], by["s09"]["camera"]["pitch"], by["s10"]["camera"]["dutch"] = 24, -15, 8
    for shot in shotlist["shots"]:
        tag(shot)
    (job / "shotlist.json").write_text(json.dumps(shotlist), encoding="utf-8")
    assert checks.check_job(job)["errors"] == []


def test_rerun_skips_finished_stages_and_from_reruns(tmp_path):
    job = tmp_path / "job"
    fake = Fake(job)
    assert run(job, fake, "--story", str(good_sample(tmp_path) / "story.json")) == 0
    done = len(fake.calls)
    assert run(job, fake) == 0
    assert len(fake.calls) == done
    assert run(job, fake, "--from", "edit") == 0
    assert [call[0] for call in fake.calls[done:]] == ["pipeline.edit", "pipeline.quality"]
    assert "--changed" in fake.calls[-1]


def test_a_pose_or_set_edit_reaches_only_the_shots_that_use_it(tmp_path):
    job = tmp_path / "job"
    fake = Fake(job)
    assert run(job, fake, "--story", str(good_sample(tmp_path) / "story.json")) == 0

    def again(*args):
        before = len(fake.calls)
        assert run(job, fake, *args) == 0
        calls = fake.calls[before:]
        shots = [call[call.index("--shots") + 1] if "--shots" in call else "every shot" for call in calls if call[0] == "pipeline.judge"]
        return shots, [call for call in calls if call[0] == "pipeline.render"]

    (job / "poses.json").write_text(json.dumps({"lean": {"joints": {}}}), encoding="utf-8")
    shots, renders = again()
    assert shots == [] and len(renders) == 1 and "--force" not in renders[0] and "--reuse" in renders[0]
    (job / "poses.json").write_text(json.dumps({"lean": {"joints": {}}, "shrug": {"joints": {}}}), encoding="utf-8")
    assert again()[0] == ["s03,s05", "s03,s05"]
    (job / "sets").mkdir()
    (job / "sets" / "lobby.luau").write_text((SAMPLE.parent.parent / "studio" / "director" / "sets" / "lobby.luau").read_text(encoding="utf-8") + "\n-- a lamp\n", encoding="utf-8")
    assert again()[0] == ["s04,s05", "s04,s05"]
    # A record written before each shot carried what it uses still picks the changed shot while its one shared hash matches.
    timeline, state = json.loads((job / "timeline.json").read_text(encoding="utf-8")), state_of(job)
    shared = hashlib.sha1(json.dumps([timeline.get("cast"), timeline.get("defaults"), make.digest(job, "sets/"), make.digest(job, "poses.json")], sort_keys=True).encode("utf-8")).hexdigest()
    marks = {shot["id"]: hashlib.sha1(json.dumps({key: value for key, value in shot.items() if key != "index"}, sort_keys=True).encode("utf-8")).hexdigest()[:16]
             for shot in timeline["shots"]}
    state["staged"] = {stage: {"shared": shared, "shots": marks} for stage in ("camera", "posture")}
    (job / "make.json").write_text(json.dumps(state), encoding="utf-8")
    shotlist = json.loads((job / "shotlist.json").read_text(encoding="utf-8"))
    shotlist["shots"][5]["cast"][0]["action"] = "hesitate"
    (job / "shotlist.json").write_text(json.dumps(shotlist), encoding="utf-8")
    assert again()[0] == ["s06", "s06"] and "uses" in state_of(job)["staged"]["camera"]
    state = state_of(job)
    state["staged"] = {stage: {"shared": shared, "shots": marks} for stage in ("camera", "posture")}
    (job / "make.json").write_text(json.dumps(state), encoding="utf-8")
    (job / "poses.json").write_text(json.dumps({"lean": {"joints": {}}}), encoding="utf-8")
    fake.older = ["s01", "s02"]
    assert again()[0] == ["every shot", "every shot"]
    assert "2 of them were rendered before the director's source last changed (--from render" in state_of(job)["stages"]["render"]["note"]
    fake.older = []
    render = again("--from", "render")[1][0]
    assert "--force" in render and "--reuse" not in render and "director" not in state_of(job)["stages"]["render"]["note"]


def test_to_stops_after_a_stage(tmp_path):
    job = tmp_path / "job"
    fake = Fake(job)
    assert run(job, fake, "--story", str(good_sample(tmp_path) / "story.json"), "--to", "voice") == 0
    assert fake.modules() == ["pipeline.voice"] and not (job / "timeline.json").exists()


def test_story_without_a_shot_list_stops_for_an_agent(tmp_path):
    job = tmp_path / "job"
    source = tmp_path / "story.json"
    shutil.copyfile(str(SAMPLE / "story.json"), str(source))
    fake = Fake(job)
    assert run(job, fake, "--story", str(source)) == 3
    request = (job / "REQUEST-shots.md").read_text(encoding="utf-8")
    for heading in ("## What is needed", "## Inputs", "## Commands", "## Done when"):
        assert heading in request
    draft = json.loads((job / "shotlist.draft.json").read_text(encoding="utf-8"))
    story = story_mod.validate_story(json.loads((job / "story.json").read_text(encoding="utf-8")))
    assert " ".join(shot["text"] for shot in draft["shots"]) == story["script"]
    shotlist = json.loads((SAMPLE / "shotlist.json").read_text(encoding="utf-8"))
    shotlist["shots"][0]["set"] = "moon_base"
    (job / "shotlist.json").write_text(json.dumps(shotlist), encoding="utf-8")
    assert run(job, fake) == 3
    assert "moon_base" in (job / "REQUEST-set-moon_base.md").read_text(encoding="utf-8")
    (job / "sets").mkdir()
    shutil.copyfile(str(SAMPLE.parent.parent / "studio" / "director" / "sets" / "hallway.luau"), str(job / "sets" / "moon_base.luau"))
    assert run(job, fake, "--to", "shots") == 0
    assert not (job / "REQUEST-set-moon_base.md").exists() and (job / "timeline.json").is_file()


def test_a_shot_list_without_a_cast_gets_it_from_the_cast_record(tmp_path):
    job = tmp_path / "job"
    source = tmp_path / "story.json"
    shutil.copyfile(str(SAMPLE / "story.json"), str(source))
    fake = Fake(job)
    assert run(job, fake, "--story", str(source), "--narrator", "allan") == 3
    avatars = json.loads((job / "cast.json").read_text(encoding="utf-8"))["avatars"]
    assert list(avatars) == ["allan"] and json.loads((job / "shotlist.draft.json").read_text(encoding="utf-8"))["cast"] == avatars
    assert "gets it from cast.json" in (job / "REQUEST-shots.md").read_text(encoding="utf-8")
    written = json.loads((good_sample(tmp_path) / "shotlist.json").read_text(encoding="utf-8"))
    for shot in written["shots"]:
        for actor in shot.get("cast", []):
            actor["who"] = "allan" if actor["who"] == "me" else actor["who"]
    alone = [dict(shot, cast=[actor for actor in shot.get("cast", []) if actor["who"] == "allan"]) for shot in written["shots"]]
    for shotlist in ({"version": 1, "cast": {}, "shots": alone}, {"version": 1, "shots": alone}, dict(written, cast={"manager": "manager"})):
        (job / "shotlist.json").write_text(json.dumps(shotlist), encoding="utf-8")
        assert run(job, fake, "--from", "shots", "--to", "shots") == 0, shotlist.get("cast")
        filled = json.loads((job / "shotlist.json").read_text(encoding="utf-8"))["cast"]
        assert filled == dict(shotlist.get("cast") or {}, **avatars)
        assert story_mod.main(["check", "--job", str(job)]) == 0 and (job / "timeline.json").is_file()
    (job / "shotlist.json").write_text(json.dumps(dict(written, cast=["allan"])), encoding="utf-8")
    assert run(job, fake, "--from", "shots", "--to", "shots") == 3
    assert "cast must be a non-empty object" in (job / "REQUEST-shots.md").read_text(encoding="utf-8")


def test_fix_loop_rejudges_only_the_changed_shot(tmp_path):
    job = tmp_path / "job"
    fake = Fake(job, failing={"s05": ["posture"]})
    assert run(job, fake, "--story", str(good_sample(tmp_path) / "story.json")) == 3
    request = (job / "REQUEST-fix-1.md").read_text(encoding="utf-8")
    assert "s05" in request and "posture: it failed" in request and "--accept s05" in request
    assert run(job, fake) == 3
    assert state_of(job)["fix"]["round"] == 1
    shotlist = json.loads((job / "shotlist.json").read_text(encoding="utf-8"))
    shotlist["shots"][4]["cast"][0]["action"] = "hesitate"
    (job / "shotlist.json").write_text(json.dumps(shotlist), encoding="utf-8")
    fake.failing = {}
    before = len(fake.calls)
    assert run(job, fake) == 0
    later = fake.calls[before:]
    camera = [call for call in later if call[:2] == ["pipeline.judge", "shots"]][0]
    assert camera[camera.index("--shots") + 1] == "s05"
    assert "--changed" in [call for call in later if call[0] == "pipeline.quality"][0]
    assert not list(job.glob("REQUEST-fix-*.md"))


def test_fix_rounds_run_out_and_accept_closes(tmp_path):
    job = tmp_path / "job"
    fake = Fake(job, failing={"s05": ["story"]})
    source = good_sample(tmp_path)
    assert run(job, fake, "--story", str(source / "story.json"), "--fix-rounds", "0") == 0
    assert "still fail" in state_of(job)["stages"]["fix"]["note"] and (job / "MAKE.md").is_file()
    other = tmp_path / "job2"
    fake2 = Fake(other, failing={"s05": ["story"]})
    assert run(other, fake2, "--story", str(source / "story.json")) == 3
    assert run(other, fake2, "--accept", "s05") == 1
    assert run(other, fake2, "--accept", "s05", "--reason", "the judge misreads the note") == 0
    assert "accepted" in state_of(other)["stages"]["fix"]["note"]


def test_spend_ceiling_stops_paid_stages(tmp_path):
    job = tmp_path / "job"
    fake = Fake(job)
    source = good_sample(tmp_path)
    story = json.loads((source / "story.json").read_text(encoding="utf-8"))
    story["voice"] = {"provider": "elevenlabs", "voice_id": "v"}
    (source / "story.json").write_text(json.dumps(story), encoding="utf-8")
    assert run(job, fake, "--story", str(source / "story.json"), "--budget", "0.2") == 1
    state = state_of(job)
    assert state["stages"]["voice"]["spend_usd"] == pytest.approx(0.3)
    assert state["stages"]["sound"]["status"] == "failed" and "ceiling" in state["stages"]["sound"]["note"]
    assert run(job, fake, "--budget", "0.5") == 0
    state = state_of(job)
    assert state["stages"]["quality"]["status"] == "skipped" and state["stages"]["final"]["status"] == "done"
    assert "pipeline.quality" not in fake.modules()


def scratch(job, clips=("s01", "s02")):
    """What a real run leaves behind: scratch that cleanup may delete, and work it must keep."""
    gone = ["preview/s01/s01_050.png", "preview_v2/sheet.jpg", "pv/r1/a.png", "pv_k3/b.png", "tmp/x.bmp", "judge/s01_r0/c.jpg", "judge/s01_r0.jpg", "judge/posture/s01/a.jpg",
            "judge/video/sheet_01.jpg", "video.part.mp4", "posture.json.part", "render/all.h264"] + ["render/%s.%s" % (shot, kind) for shot in clips for kind in ("h264", "key")]
    kept = ["voice_work/segments/0.wav", "voice_work/raw.wav", "sfx/abc.wav", "quality/sheets/s01.jpg", "logs/extra.log", "tools/patch.py", "sets/room.luau", "preview_notes.md", "judge/manual/s01_0.response.json",
            "NOTES.md", "review/cmp.jpg"]
    for name in gone + kept:
        (job / name).parent.mkdir(parents=True, exist_ok=True)
        (job / name).write_bytes(b"x" * 1000)
    return gone, kept


def test_final_cleans_the_scratch_of_a_finished_job_and_keeps_what_a_rerun_needs(tmp_path):
    job = tmp_path / "job"
    fake = Fake(job)
    assert run(job, fake, "--story", str(good_sample(tmp_path) / "story.json"), "--to", "quality") == 0
    gone, kept = scratch(job)
    before = {path.name for path in job.iterdir()}
    assert run(job, fake) == 0
    assert [name for name in gone if (job / name).exists()] == [] and [name for name in kept if not (job / name).exists()] == []
    assert before - {path.name for path in job.iterdir()} == {"preview", "preview_v2", "pv", "pv_k3", "tmp", "video.part.mp4", "posture.json.part"}
    assert sorted(path.name for path in (job / "judge").iterdir()) == ["manual"]
    assert (job / "render").is_dir() and list((job / "render").iterdir()) == []
    state = state_of(job)
    assert state["cleaned"]["freed_bytes"] == 16000 and not state["cleaned"]["render_clips_kept"] and "render/ (4 clips and keys)" in state["cleaned"]["removed"]
    assert "cleaned 0.0 MB of scratch" in state["stages"]["final"]["note"] and "Cleaned at" in (job / "MAKE.md").read_text(encoding="utf-8")
    for name in ("final.mp4", "video.mp4", "narration.wav", "bed.wav", "QUALITY.md", "MAKE.md", "quality.json", "judge.json", "posture.json", "shots.json", "timeline.json", "quality/ledger.json"):
        assert (job / name).is_file(), name
    done = len(fake.calls)
    assert run(job, fake) == 0 and len(fake.calls) == done
    assert run(job, fake, "--clean") == 0 and state_of(job)["cleaned"]["freed_bytes"] == 16000


def test_cleanup_keeps_the_render_clips_while_a_shot_still_fails(tmp_path):
    job = tmp_path / "job"
    fake = Fake(job, failing={"s05": ["story"]})
    assert run(job, fake, "--story", str(good_sample(tmp_path) / "story.json"), "--to", "quality") == 0
    scratch(job)
    assert run(job, fake, "--fix-rounds", "0") == 0
    assert not (job / "preview").exists() and not (job / "render" / "all.h264").exists()
    assert sorted(path.name for path in (job / "render").iterdir()) == ["s01.h264", "s01.key", "s02.h264", "s02.key"]
    assert state_of(job)["cleaned"]["render_clips_kept"] and "kept for the next fix round" in (job / "MAKE.md").read_text(encoding="utf-8")


def test_cleanup_never_runs_in_the_middle_of_a_job(tmp_path, capsys):
    job = tmp_path / "job"
    fake = Fake(job, failing={"s05": ["posture"]})
    source = good_sample(tmp_path)
    assert run(job, fake, "--story", str(source / "story.json"), "--to", "render") == 0
    gone, _ = scratch(job)
    assert all((job / name).exists() for name in gone)
    assert run(job, fake) == 3 and state_of(job)["stages"]["fix"]["status"] == "needs_agent"
    assert all((job / name).exists() for name in gone) and "cleaned" not in state_of(job)
    assert run(job, fake, "--clean") == 1 and "stage fix is needs agent" in capsys.readouterr().out
    assert all((job / name).exists() for name in gone)
    fake.failing = {}
    shotlist = json.loads((job / "shotlist.json").read_text(encoding="utf-8"))
    shotlist["shots"][4]["cast"][0]["action"] = "hesitate"
    (job / "shotlist.json").write_text(json.dumps(shotlist), encoding="utf-8")
    assert run(job, fake) == 0 and not any((job / name).exists() for name in gone)
    scratch(job)
    state = state_of(job)
    state["stages"]["render"]["status"] = "running"
    (job / "make.json").write_text(json.dumps(state), encoding="utf-8")
    assert run(job, fake, "--clean") == 1 and "stage render is running" in capsys.readouterr().out
    state["stages"]["render"]["status"] = "done"
    (job / "make.json").write_text(json.dumps(state), encoding="utf-8")
    shotlist["shots"][2]["cast"][0]["action"] = "hesitate"
    (job / "shotlist.json").write_text(json.dumps(shotlist), encoding="utf-8")
    assert run(job, fake, "--clean") == 1 and "has changed since its last run" in capsys.readouterr().out
    assert all((job / name).exists() for name in gone)


def test_a_stage_is_recorded_as_running_while_it_runs(tmp_path):
    job = tmp_path / "job"
    seen = []

    class Watching(Fake):
        def __call__(self, command, cwd, env, log):
            if command[2] == "pipeline.render":
                seen.append(state_of(job)["stages"]["render"]["status"])
            return Fake.__call__(self, command, cwd, env, log)

    assert run(job, Watching(job), "--story", str(good_sample(tmp_path) / "story.json")) == 0
    assert seen == ["running"] and state_of(job)["stages"]["render"]["status"] == "done"


def test_cleanup_never_leaves_the_job_folder(tmp_path, capsys):
    job, other = tmp_path / "job", tmp_path / "other"
    fake = Fake(job)
    assert run(job, fake, "--story", str(good_sample(tmp_path) / "story.json"), "--to", "quality") == 0
    for name in ("preview/a.png", "tmp/b.png", "render/s01.h264", "video.part.mp4"):
        (other / name).parent.mkdir(parents=True, exist_ok=True)
        (other / name).write_bytes(b"theirs")
    (tmp_path / "preview").mkdir()
    (tmp_path / "preview" / "outside.png").write_bytes(b"outside")
    (job / "preview_theirs").symlink_to(other / "preview", target_is_directory=True)
    (job / "tmp").symlink_to(other / "tmp", target_is_directory=True)
    (job / "pv").mkdir()
    (job / "pv" / "link").symlink_to(other / "render", target_is_directory=True)
    (job / "render").symlink_to(other / "render", target_is_directory=True)
    assert run(job, fake) == 0
    assert not (job / "pv").exists() and (job / "preview_theirs").is_symlink() and (job / "tmp").is_symlink()
    assert sorted(str(path.relative_to(other)) for path in other.rglob("*") if path.is_file()) == ["preview/a.png", "render/s01.h264", "tmp/b.png", "video.part.mp4"]
    assert (tmp_path / "preview" / "outside.png").is_file()
    assert run(tmp_path, fake, "--clean") == 1 and run(other, fake, "--clean") == 1
    assert "is not run" in capsys.readouterr().out and (other / "preview" / "a.png").is_file() and (tmp_path / "preview" / "outside.png").is_file()


def test_cleanup_waits_for_a_copy_that_reads_back_identical(tmp_path, capsys):
    job, drive = tmp_path / "job", tmp_path / "drive" / "renders"
    fake = Fake(job)
    assert run(job, fake, "--story", str(good_sample(tmp_path) / "story.json"), "--to", "quality") == 0
    gone, _ = scratch(job)
    (tmp_path / "blocked").write_text("a file where the folder should be", encoding="utf-8")
    assert run(job, fake, "--copy-to", str(tmp_path / "blocked" / "renders")) == 1
    assert state_of(job)["stages"]["final"]["status"] == "failed" and "nothing was cleaned" in state_of(job)["stages"]["final"]["note"]
    assert all((job / name).exists() for name in gone)
    assert run(job, fake, "--copy-to", str(drive)) == 0
    assert not any((job / name).exists() for name in gone)
    for name in ("final.mp4", "QUALITY.md", "MAKE.md"):
        assert (drive / name).read_bytes() == (job / name).read_bytes(), name
    table = (job / "MAKE.md").read_text(encoding="utf-8")
    assert "| final | done |" in table and "read back identical" in table and state_of(job)["delivered"]["to"] == str(drive)
    scratch(job)
    (drive / "final.mp4").write_bytes(b"cut short")
    assert run(job, fake, "--clean", "--copy-to", str(drive)) == 1 and "is missing or differs" in capsys.readouterr().out
    assert all((job / name).exists() for name in gone)
    shutil.copyfile(str(job / "final.mp4"), str(drive / "final.mp4"))
    assert run(job, fake, "--clean", "--dry-run", "--copy-to", str(drive)) == 0 and "would free" in capsys.readouterr().out
    assert all((job / name).exists() for name in gone)
    assert run(job, fake, "--clean", "--copy-to", str(drive)) == 0 and not any((job / name).exists() for name in gone)


def test_cleanup_can_be_turned_off_and_skips_a_job_without_a_quality_report(tmp_path):
    source = good_sample(tmp_path)
    job = tmp_path / "offline"
    fake = Fake(job)
    assert run(job, fake, "--story", str(source / "story.json"), "--offline", "--to", "edit") == 0
    gone, _ = scratch(job)
    assert run(job, fake, "--offline") == 0
    assert all((job / name).exists() for name in gone) and "nothing cleaned: QUALITY.md is not in the job" in state_of(job)["stages"]["final"]["note"]
    story = json.loads((source / "story.json").read_text(encoding="utf-8"))
    story["make"] = {"clean": False}
    (source / "story.json").write_text(json.dumps(story), encoding="utf-8")
    kept = tmp_path / "kept"
    fake2 = Fake(kept)
    assert run(kept, fake2, "--story", str(source / "story.json"), "--to", "quality") == 0
    gone, _ = scratch(kept)
    assert run(kept, fake2) == 0 and all((kept / name).exists() for name in gone) and "cleaned" not in state_of(kept)


def test_quality_asks_a_second_opinion_by_default(tmp_path, monkeypatch):
    source = good_sample(tmp_path)
    job = tmp_path / "job"
    fake = Fake(job)
    assert run(job, fake, "--story", str(source / "story.json"), "--to", "quality") == 0
    call = [call for call in fake.calls if call[0] == "pipeline.quality"][0]
    assert call[call.index("--second-provider") + 1] == "anthropic" and call[call.index("--second-model") + 1] == "claude-haiku-5-5"
    assert "second opinion (claude-haiku-5-5): 0 upheld, 0 overruled" in state_of(job)["stages"]["quality"]["note"]
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    assert run(job, fake, "--from", "quality", "--to", "quality") == 0
    assert "--second-model" not in fake.calls[-1] and "second opinion: none, ANTHROPIC_API_KEY is not set" in state_of(job)["stages"]["quality"]["note"]
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    story = json.loads((job / "story.json").read_text(encoding="utf-8"))
    for block, where, said in (({"second_opinion": False}, "make", ""), ({"second_opinion": {"model": "gemini-3.8-flash"}}, "make", ""),
                               ({"second_opinion": {"provider": "anthropic", "model": "another"}}, "quality", "second opinion (the story's own)")):
        changed = dict(story)
        changed[where] = dict(story.get(where) or {}, **block)
        (job / "story.json").write_text(json.dumps(changed), encoding="utf-8")
        assert run(job, fake, "--from", "quality", "--to", "quality") == 0
        note = state_of(job)["stages"]["quality"]["note"]
        assert "--second-model" not in fake.calls[-1] and "--second-provider" not in fake.calls[-1]
        assert (said in note) if said else ("second opinion" not in note)


def test_a_generated_score_is_priced_by_its_length_once(tmp_path):
    job = tmp_path / "job"

    class Scored(Fake):
        music = {"cached": False, "source": "ElevenLabs music generation", "cost": None, "billed_seconds": 60.0, "start": 0.0, "end": 60.0}

        def __call__(self, command, cwd, env, log):
            code = Fake.__call__(self, command, cwd, env, log)
            if command[2] == "pipeline.sound":
                report = json.loads((job / "sound_report.json").read_text(encoding="utf-8"))
                (job / "sound_report.json").write_text(json.dumps(dict(report, items=[], music=self.music)), encoding="utf-8")
            return code

    fake = Scored(job)
    assert run(job, fake, "--story", str(good_sample(tmp_path) / "story.json"), "--to", "sound") == 0
    sound_runs = lambda: [entry for entry in json.loads((job / "quality" / "ledger.json").read_text(encoding="utf-8"))["runs"] if "score_usd" in json.dumps(entry)]
    assert len(sound_runs()) == 1 and abs(sound_runs()[0]["cost_usd"] - 0.15) < 1e-9
    assert "score $0.1500 by its length" in state_of(job)["stages"]["sound"]["note"]
    for music, total in ((dict(Scored.music, cached=True), 0.15), (dict(Scored.music, cost="1000"), 0.45),
                         ({"cached": False, "source": "synthetic pad from pipeline.bed (sad)", "file": None}, 0.45)):
        fake.music = music
        assert run(job, fake, "--from", "sound", "--to", "sound") == 0
        assert abs(sum(entry["cost_usd"] for entry in sound_runs()) - total) < 1e-9, music


def test_missing_key_is_named_and_offline_needs_none(tmp_path, monkeypatch):
    job = tmp_path / "job"
    fake = Fake(job)
    for name in ("ANTHROPIC_API_KEY", "GEMINI_API_KEY", "ELEVENLABS_API_KEY"):
        monkeypatch.delenv(name)
    source = good_sample(tmp_path)
    assert run(job, fake, "--story", str(source / "story.json")) == 1
    note = state_of(job)["stages"]["sound"]["note"]
    assert "ELEVENLABS_API_KEY is not set" in note
    assert run(job, fake, "--offline") == 0
    state = state_of(job)
    assert state["stages"]["quality"]["status"] == "skipped" and make.ledger_total(job) == 0
    assert ["pipeline.sound", "--job", str(job.resolve()), "--provider", "synthetic"] in fake.calls


def test_caption_band_and_posture_stop_before_the_render(tmp_path):
    job = tmp_path / "job"
    fake = Fake(job, head=0.7)
    source = good_sample(tmp_path)
    assert run(job, fake, "--story", str(source / "story.json")) == 3
    assert "caption band" in (job / "REQUEST-camera.md").read_text(encoding="utf-8")
    assert "pipeline.render video" not in fake.modules()
    fake.head = 0.3
    fake.posture_failed = ["s02"]
    assert run(job, fake, "--from", "camera") == 3
    assert "s02: floating" in (job / "REQUEST-posture.md").read_text(encoding="utf-8")
    assert "pipeline.render video" not in fake.modules()
    fake.posture_failed = []
    assert run(job, fake, "--from", "posture") == 0


def test_writer_is_called_from_its_own_checkout_with_its_own_ledger(tmp_path):
    job = tmp_path / "job"
    writer = tmp_path / "writer"
    (writer / "pipeline" / "writer").mkdir(parents=True)
    text = tmp_path / "story.txt"
    text.write_text("Once, a till beeped.", encoding="utf-8")
    fake = Fake(job)
    assert run(job, fake, "--story", str(text)) == 1
    assert "MAKE_WRITER" in state_of(job)["stages"]["script"]["note"]
    assert run(job, fake, "--story", str(text), "--writer", str(writer), "--narrator", "allan", "--to", "cast") == 0
    assert fake.calls[0][:2] == ["pipeline.writer", "write"] and fake.envs[0]["cwd"] == str(writer)
    assert fake.envs[0]["WRITER_LEDGER"] == str(job.resolve() / "writer_ledger.jsonl")
    assert state_of(job)["stages"]["script"]["spend_usd"] == pytest.approx(0.06) and "script judge passed" in state_of(job)["stages"]["script"]["note"]
    story = json.loads((job / "story.json").read_text(encoding="utf-8"))
    assert story["voice"]["voice_name"] == "Adam" and story["casting"]["narrator"] == "allan" and "judge" in story
    assert json.loads((job / "cast.json").read_text(encoding="utf-8"))["members"]["kiosk"]["auto"] is True


def test_sound_json_from_the_writers_cues():
    story = story_mod.validate_story({"version": 1, "slug": "t", "title": "T", "source": {"kind": "original"}, "music": "A thin drone.", "writer": {"genre": "scary"},
                                      "lines": [{"speaker": "narrator", "text": "One two three."}, {"speaker": "narrator", "text": "Four five."}],
                                      "sound_cues": [{"line": 0, "at": "start", "kind": "ambience", "prompt": "Hum.", "seconds": 3},
                                                     {"line": 1, "at": "start", "kind": "sfx", "prompt": "Beep.", "seconds": 1},
                                                     {"line": 1, "at": "end", "kind": "silence", "prompt": "Quiet.", "seconds": 1}]})
    sound = make.sound_from_story(story)
    plain = make.sound_from_story(story_mod.validate_story(json.loads((SAMPLE / "story.json").read_text(encoding="utf-8"))))
    assert sound["music"]["fallback"] in bed.MOODS and plain["music"]["fallback"] in bed.MOODS
    assert sound["music"]["prompt"].startswith("A thin drone.") and sound["music"]["cuts"] == [{"at": {"word": 4, "offset": 0.3}, "seconds": 1.0}]
    assert sound["ambience"][0]["from"] == {"word": 0, "offset": 0} and sound["cues"][0]["at"] == {"word": 3, "offset": 0.0}


def avatar_job(tmp_path, shots, lines=None, **story_extra):
    job = tmp_path / "avatars"
    job.mkdir()
    text = " ".join(shot["text"] for shot in shots)
    story = {"version": 1, "slug": "avatars", "title": "T", "source": {"kind": "original"}, "checks": {"off": ["camera_variety"]}}
    story.update({"lines": lines} if lines else {"script": text})
    story.update(story_extra)
    (job / "story.json").write_text(json.dumps(story), encoding="utf-8")
    full = [dict({"set": "house_hall", "camera": {"from": "door_wide", "move": "push"}}, **shot) for shot in shots]
    (job / "shotlist.json").write_text(json.dumps({"version": 1, "cast": {"me": {"rig": "avatar", "bundle": 722}}, "shots": full}), encoding="utf-8")
    return job


def rules(result, kind="errors"):
    return sorted({(entry["rule"], entry["shot"]) for entry in result[kind]})


def test_checks_idle_face_fear_and_motion(tmp_path):
    me = {"who": "me", "at": "hall_mid"}
    job = avatar_job(tmp_path, [
        {"id": "a", "text": "I stood there.", "cast": [dict(me, face="uneasy")]},
        {"id": "b", "text": "It was quiet.", "cast": [dict(me, pose="still", face="uneasy")]},
        {"id": "c", "text": "Then I screamed.", "cast": [dict(me, pose="recoil", face="smile")]},
        {"id": "d", "text": "I screamed again.", "cast": [dict(me, pose="gasp_back", face="neutral")]},
        {"id": "e", "text": "I grabbed the handle.", "cast": [dict(me, pose="listen", face="scared")]},
        {"id": "f", "text": "Nothing.", "cast": [dict(me, pose="hug_self")]},
        {"id": "g", "text": "I backed away.", "cast": [dict(me, pose="back_away", face="terrified", to="hall_far")]},
    ])
    found = rules(checks.check_job(job))
    assert ("no_idle", "a") in found and ("no_idle", "b") in found
    assert ("fear_face", "c") in found and ("fear_face", "d") in found
    assert ("motion", "e") in found and ("face", "f") in found
    assert not [entry for entry in found if entry[1] == "g"]


def test_checks_unknown_face_sun_patch_and_reach(tmp_path):
    me = {"who": "me", "at": "hall_mid", "pose": "listen"}
    job = avatar_job(tmp_path, [
        {"id": "a", "text": "One.", "cast": [dict(me, face="calm")]},
        {"id": "b", "text": "Two.", "cast": [dict(me, pose="hug_self", face="uneasy", reach={"L": {"to": "thigh"}})], "props": [{"prop": "sun_patch", "at": "hall_mid"}]},
        {"id": "c", "text": "Three.", "cast": [dict(me, pose="clutch_chest", face=[[0, "uneasy"], [0.5, "scared"]], reach={"L": "ribs"}, holds={"prop": "phone", "hand": "R"})]},
    ])
    result = checks.check_job(job)
    assert rules(result) == [("names", "a"), ("sun_patch", "b")]
    assert "face 'calm' does not exist" in result["errors"][0]["message"]
    assert rules(result, "warnings") == [("reach", "b"), ("reach", "c")]


def test_time_of_day_words_that_say_the_time_has_not_come():
    def said(text):
        return checks.said_daypart([checks._norm(token) for token in text.split()])
    for text in ("Just before dawn,", "hours before sunrise.", "I did not sleep until morning.", "We hid till the morning.", "'til dawn",
                 "I sat waiting for daylight.", "before midnight", "I had never seen it before tonight."):
        assert said(text) == "night", text
    for text in ("The next morning", "At dawn it stopped.", "By sunrise", "I never believed it until that morning.", "before noon",
                 "Morning came. Before, I had slept."):
        assert said(text) == "day", text
    for text in ("We had to be home before nightfall.", "Nothing moved until the evening.", "Nobody spoke."):
        assert said(text) is None, text
    assert said("I never believed in it until that night.") == "night"
    assert said("All night I waited, and at dawn it left.") == "day"
    assert said("At dawn I slept, and woke before the next night.") == "night"


def test_checks_before_dawn_is_still_night(tmp_path):
    me = {"who": "me", "at": "hall_mid", "face": "uneasy", "pose": "listen"}
    job = avatar_job(tmp_path, [
        {"id": "a", "text": "That night it came.", "time": "night_hall", "cast": [me]},
        {"id": "b", "text": "Just before dawn", "time": "night_hall", "cast": [dict(me, pose="hug_self")]},
        {"id": "c", "text": "it was still there.", "time": "night_hall", "cast": [dict(me, pose="clutch_chest")]},
        {"id": "d", "text": "I stayed awake until morning.", "time": "night_dread", "cast": [dict(me, pose="rub_eye")]},
        {"id": "e", "text": "Then the sun rose.", "time": "grey_morning", "daypart": "day", "cast": [dict(me, pose="explain")]},
        {"id": "f", "text": "It was gone.", "time": "night_hall", "cast": [dict(me, pose="recoil")]},
    ])
    result = checks.check_job(job)
    assert rules(result) == [("time_of_day", "f")]
    assert "\"daypart\": \"night\"" in result["errors"][0]["message"]


def test_checks_time_of_day_and_allow(tmp_path):
    me = {"who": "me", "at": "hall_mid", "face": "uneasy", "pose": "listen"}
    job = avatar_job(tmp_path, [
        {"id": "a", "text": "That night it came.", "time": "night_hall", "cast": [me]},
        {"id": "b", "text": "The next morning", "time": "night_hall", "cast": [dict(me, pose="hug_self")]},
        {"id": "c", "text": "it was gone.", "time": "interior", "cast": [dict(me, pose="clutch_chest")]},
        {"id": "d", "text": "Truly gone.", "time": "grey_morning", "cast": [dict(me, pose="rub_eye")]},
        {"id": "e", "text": "Every night since,", "time": "day", "daypart": "any", "cast": [dict(me, pose="explain")]},
        {"id": "f", "text": "I wait.", "time": "night_dread", "cast": [me], "allow": ["no_idle"], "allow_reason": "a held beat"},
    ])
    result = checks.check_job(job)
    assert rules(result) == [("time_of_day", "b")]
    assert ("time_of_day", "c") in rules(result, "warnings")


def test_checks_pose_variety_and_names(tmp_path):
    me = {"who": "me", "at": "hall_mid", "face": "scared"}
    shots = [{"id": "s%d" % index, "text": "Word%d." % index, "cast": [dict(me, pose="hand_over_mouth" if index < 4 else "recoil")]} for index in range(6)]
    shots.append({"id": "bad", "text": "End.", "set": "nowhere", "cast": [dict(me, at="no_anchor", pose="made_up")]})
    result = checks.check_job(avatar_job(tmp_path, shots))
    messages = " | ".join(entry["message"] for entry in result["errors"])
    assert "hand_over_mouth in 4 of" in messages and "more than 2 shots running" in messages
    assert "set 'nowhere' does not exist" in messages and "pose 'made_up' does not exist" in messages
    assert ("names", "bad") in rules(result)
