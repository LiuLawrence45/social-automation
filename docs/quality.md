# Quality stage

`pipeline.quality` judges the finished video on its own: it reads only rendered frames and the story's words, never how a shot was built. The camera judge in `pipeline.judge` picks angles before the render; this stage runs after it and decides whether each shot passes.

```
python -m pipeline.quality --job J --provider gemini --model gemini-3.8-flash
python -m pipeline.quality --job J --shots a2,d2,f1                 # re-judge re-rendered shots, merged into quality.json
python -m pipeline.quality --job J --judges posture,motion           # some judges only
python -m pipeline.quality --job J --report-only --human J/quality/human.json --baseline J/quality/first.json
python -m pipeline.quality --job J --report-only --compare J/quality.pass6.json
python -m pipeline.quality --job J --report-only --posture J/pass6/posture_pass6.json   # merge another geometry file
python -m pipeline.quality --job J --confirm                         # judge what is missing or stale, and vote on borderline fails
python -m pipeline.quality --job J --provider gemini --model gemini-3.8-flash --second-provider anthropic --second-model M   # with a second opinion
python -m pipeline.quality --job J --second-only --second-provider anthropic --second-model M   # second opinion on the report as it stands
```

Reads `video.mp4` (no captions; `--video` overrides), `final.mp4` (captions, for the framing judge; `--final`), `shots.json`, `words.json`, `story.json`, the set of a shot from `timeline.json` or `shotlist.json` when shots.json lacks it, and `posture.json` when present (`--posture` names another file). Writes `quality.json`, `QUALITY.md`, every sheet a judge saw under `quality/sheets/` and a spend ledger `quality/ledger.json`. With `--out other.json` the Markdown goes beside it as `other.md`. Python standard library and FFmpeg only; FFmpeg needs no drawtext, labels are drawn from a built-in 5x7 font.

## Judges

Each judge asks one question per shot about one labelled sheet of frames (motion gets two) and returns a score from 0 to 10, the fail conditions it saw and a one-line reason.

| judge | frames it sees | fails on |
|---|---|---|
| posture | 3 across the shot, no captions | idle or default stance, A-pose or T-pose leftovers, arms held out, splayed or frozen limbs (also legs laid out straight in a wide V like a doll set down), a handle, door or prop worked with no hand on it or with a forearm lying across it, bad joints, a body that does the opposite of the words |
| expression | the same 3, with the script | a face that shows the opposite of the moment (smiling during a scare), a blank default face on fear, crying, pain or urgency, eyes or mouth stuck in one state; not applicable when no face can be read |
| clipping | the same 3 | limbs through the body, hands through props, bodies through the set, floating, sunk feet, props not in the hand |
| framing | 2 from the captioned video | subject cut off, dead space, the caption on a face or on what the shot is about, no subject, blocked subject |
| lighting | 2 at phone size, plus measured brightness | unreadable in one second, subject lost in the dark, blown-out or glare artefacts, a patch of window or lamp light that reads as a flat sheet stuck on a wall or floor; also fails by measurement when under `min_lit_fraction` of the pixels are lit |
| story | 3, with the shot's words and the script | wrong subject, the action in the words not shown, contradiction, wrong place, wrong on-screen text, no visible evidence of the time of day the script has reached (after "the next morning" every shot must show daylight: a window or transom glowing with it, or walls, a door or a floor lit evenly in neutral light with no lamp or torch pool; a dim windowless corridor fails) |
| continuity | 2 of this shot, the middle of the previous shot and of the last earlier shot in the same set, with the script and those shots' words | avatar or outfit changed (a turned head or another angle is not a change), a blocky classic avatar beside detailed ones, position or prop jumps, time-of-day jumps, the same part of a set looking different (another door of the same set is not a change) |
| motion | 8 evenly spaced frames as a 4x2 flip-book, a second sheet with the first, middle and last frame at full size, the script, plus measured frame-to-frame change | sliding, pops, limb snaps, a character frozen like a statue when the words call for action (stillness the words call for passes while a head or hand still moves; a text message needs no moving mouth), a door, handle or prop that moves or is held pressed while a character stands at it with no hand on it, a camera move that starts or ends on nothing |
| video | one middle frame per shot on sheets of 18, asked three times, median score | pacing, repetition, the ending, consistency under the threshold |

A judge fails a shot when its score is under the threshold (6), or when it lists a fail condition and scores under `defect_pass_score` (8). A rubric may also name `flags`: yes-or-no questions the model must answer in its reply, each tied to a fail condition; a flag answered true fails the judge whatever the score. Posture has one, `handle_without_grip`: a character reaches for or works a handle, lever, knob or prop and the hand is not what holds it (the forearm lies across it with the hand beyond it, the fingers sit at a lever's pivot with the forearm along its length, or it is turned or pressed with no hand on it); a hand still on its way and a handle with no character within arm's reach do not raise it. Motion has two. `frozen_character`: a visible character whose words or moment call for action, speech or a reaction keeps one pose from the first frame to the last. Breathing, a slight drift of the head, blinks and a moving camera do not count as acting. `moved_by_nothing`: a door, handle, lever, lid or prop changes position or is held turned or pressed down while a character is at it and no hand of theirs is on the part that moves; a door or handle with no character within arm's reach of it (an insert of it alone, or a character standing clear of a door that opens), where the story gives the cause (someone on the other side of the door), does not raise it. A shot fails when any judge fails it. A judge that could not answer (model error, unusable reply, spend ceiling) leaves the shot `incomplete`; it is never counted as a pass. A judge may say a shot is not applicable (no character in an insert); that is a pass with no score.

Motion is judged on a dense frame strip, not on the clip itself: `pipeline.vision` sends images to both providers, a strip can be kept and read by a person as evidence, and the measured change between video frames is passed to the judge so a jump or a still shot does not depend on the eye alone. The measured change is for the whole picture, so it cannot tell a still character from a still shot once the camera moves, which it does in most shots; that is why the frozen-character question is put to the judge on larger frames and not decided by the number. A model that takes video would see timing better; that needs a video path in `pipeline/vision.py`, which this stage does not touch.

## Borderline fails

One answer from a model is noisy near the line, so a fail is not recorded on one answer when it is borderline: the score is within `confirm.margin` (1) of the threshold, or no other judge fails the shot. The judge is asked again until it has `confirm.votes` (3) answers on the same sheet, the majority decides, the entry takes the answer of the middle-scoring vote on the winning side, and every vote is kept under `votes` with its status, score, fail conditions and reason. When the votes clear the only borderline fail beside one other fail, that other fail is now alone on its shot and is put to the vote as well. A clear fail on a shot that another judge also fails is recorded as it is, and so is any fail backed by geometry or by measured darkness: no vote can clear those. A vote that could not answer leaves the fail standing, to be asked again in a later run. A pass is never asked again. A run votes on the verdicts it judged; `--confirm` does what `--changed` does and also votes on every borderline fail already in the report that has no votes. QUALITY.md lists which fails stayed and which became passes, and `--set confirm.votes=1` turns the voting off.

## Geometry

`<job>/posture.json`, or the file given with `--posture`, is merged into the posture, clipping and expression judges for the shots judged in a run: all of them, or the ones named with `--shots`, so a report that mixes re-rendered shots with older ones keeps each shot's geometry from the file that measured it. `--report-only` judges nothing and merges only a file named with `--posture`. Two shapes are read:

- current: `{"version":1,"describes":{"label":...},"shots":{"<id>":{"status":"pass"|"fail","current":true,"frames":[{"frame":123,"issues":[{"kind":...,"actor":...,"detail":...,"in_frame":true}]}]}}}`
- earlier (the posture report of the camera judge): `{"posture":{"shots":[{"id":...,"reasons":[...],"geometry":[{"code":...,"who":...,"detail":...,"seen":true,"at":[0,0.5],"depth":0.3}]}]}}`. Its status and its `vision_*` reasons come partly from a model and are ignored; the shot counts as a geometric fail only when a measured reason is listed.

`joint_limit`, `stiff_arms`, `idle`, `reach_miss`, `arm_out`, `arms_out`, `arms_splayed`, `stance_wide`, `no_action` and `hand_off_target` fail the posture judge; `intersect`, `floating`, `sunk`, `prop_missing`, `floating_piece`, `duplicate_piece` and any unknown kind (the `clip_*` codes among them) fail the clipping judge. `floating_piece` and `duplicate_piece` are stray pieces of the set (a prop that touches nothing, a part built twice), can appear on shots with no characters, and are named in the reason by their detail ("floating set piece: clock touches no surface and no hand"); they count only where the piece is in frame, and a shot whose only finding is a piece out of frame does not fail. `frozen_face` (a face set on a head that has no face controls, so it cannot show) fails the expression judge. In the current shape too, a status that rests only on `vision_*` reasons is a model's view and is not merged as geometry. Issues marked out of frame (`in_frame` or `seen` false) count only when the failed shot has no issue in frame. A shot marked `"current": false` was restaged after it was measured: it is not merged and the report lists it.

A geometric fail fails the judge even when the picture passed, and a picture fail stands when geometry passed. Each judge's entry keeps the geometric result under `geometry` and the picture's own verdict under `picture_status`; the summary lists per judge the shots failing on geometry alone (`geometry_only`), and each `geometry` result names its `source`: the file, its time and its `describes.label`. The file must describe the render being judged: the report of one pass merged with the geometry of another compares unlike things.

## Settings

Rubrics live in `pipeline/quality_rubric.json`: the questions, fail conditions, thresholds, frames per shot, tile heights, layout and the model defaults. `story.json` `"quality"` overrides any of it (`{"model": "...", "judges": {"posture": {"frames": 4, "threshold": 7}}}`), and `--set posture.frames=4`, `--set video.votes=5` or `--set workers=12` override that. `"accepted"` is a list of sentences every judge and the whole-video judge are told as "accepted for this video and not a defect": it is how one job records a ruling (`{"quality": {"accepted": ["The cast mixes detailed avatar styles on purpose; that mix is not a consistency defect. A default blocky classic avatar beside detailed ones still is."]}}`) without loosening the rubric for other videos. Prices come from `story.json` `judge.prices`, the table the camera judge uses.

Model calls go through `pipeline.vision.ask` in a thread pool (`workers`, default 8). Spend is one `vision.Budget` shared across threads: every call first reserves `reserve_usd`, so the ceiling holds even with calls in flight, and the budget starts from the total in `quality/ledger.json`, so the ceiling covers every run against the job. Token counts are measured; the dollar figure is as good as the price table. `quality/ledger.json` has one entry per run that finished, whatever report file it wrote, and its total is what the job cost: QUALITY.md prints that total first, and beside it the cost of the runs listed in the report itself when the two differ (a bake-off written to another file, or a report restored from a copy, makes them differ). A run killed before it finished is in neither.

## Shots, passes and comparison

`--shots` judges the listed shots and merges them into the existing report; the shot after each listed shot gets its continuity judged again, because its neighbour changed. Every judge entry records the video file and modification time it was judged on (`source`). Every verdict also keeps a fingerprint (`render`) of each shot on the sheet it was given on: 4x4 block means of five frames across the shot and the brightness of every frame, measured on the video that judge reads. On every run, `--report-only` included, the fingerprints are measured again; a verdict whose shot now differs by more than encoding the same picture again would cause (two grey levels) is set aside as `stale` with its old answer kept under `judged`, the shot counts as incomplete, and the report lists it. Continuity is set aside when a neighbour on its sheet changed, the whole-video verdict when any shot did. `--changed` judges exactly the missing, unanswered and stale verdicts again, so a report built over several batches holds the latest verdict for every shot as rendered, without judging unchanged shots twice; add `--judges continuity,video` on the final cut to refresh only those. The fingerprint is coarse: a change smaller than a 4x4 block of the 36x64 measuring frame that also leaves each frame's brightness within two levels would not be seen. To compare passes, keep a frozen copy of the earlier report (`cp quality.json quality.pass6.json`) and pass it with `--compare`: QUALITY.md gains a table per judge of shots failing before, failing now, fixed, newly failing and still failing; a shot whose verdict is missing or stale is never counted as fixed.

`"sets"` describes a set in words for every judge of a shot in it, for what the frames of one shot cannot show: `{"quality": {"sets": {"house_hall": "a corridor with a dark front door at one end and a white bedroom door in the side wall"}}}`. Write it from the rendered frames. The continuity judge needs it to tell two doors of one set apart; no judge is told how a shot was staged or what it was meant to show beyond the story's words.

## Overruling a judge

A judge's fail stops failing its shot only when a reader has looked at the frames and written down why the judge is wrong. The record is `<job>/quality/overrules.json`, read on every run and by `--report-only`:

```
{"reader": "who read the frames", "overrules": [
  {"shot": "h4", "judge": "posture", "render": "ee477452aa35", "answers": "the judge's reason, word for word",
   "frames": [99, 116, 143], "reason": "what those frames show instead"}]}
```

`render` is the mark the judge's record carries for that shot (`shots[].judges.<judge>.render.<shot>` in quality.json) and `answers` is that record's `reason`. When the shot is rendered again, or the judge gives a new verdict, the entry stops applying and the fail stands until someone reads the new frames. Frame numbers must lie inside the shot. A fail that came from geometry or from measured darkness is never overruled, and neither is a fail the `--human` reading holds. The judge's verdict stays `fail` in quality.json with `overruled` beside it; the shot's `failed` list, the per-judge fail counts and the before-and-after table leave it out. A row may carry `"by"` when someone other than the file's reader wrote it; the second opinion's rows do. QUALITY.md prints every overrule in one table (shot, judge, the judge's reason, the reader's reason, the frames read, who read it) and names the entries that did not apply and why, so anyone can disagree with a row. An overrule that shows a judge is wrong in general is a reason to fix the rubric, not to keep overruling.

## Second opinion

A fail that is still disputed after the votes goes once to a second model before it goes to a fixer, so no person or agent has to read frames to settle it. It runs as part of the script, on the machine's own key (`ANTHROPIC_API_KEY` for `--second-provider anthropic`), whenever a second model is named: `--second-provider P --second-model M`, or `"second_opinion": {"provider": ..., "model": ...}` under `"quality"` in story.json. It must be another model than the judges; the run refuses the same one. With no model named the pass is off and every fail stands as the judges left it.

Disputed means what borderline means above, judged after the votes: the score is within `second_opinion.margin` (1) of the threshold, or no other fail on the shot is still standing. A clear fail beside another fail is not asked, and neither is a fail from geometry or measured darkness, a fail a reader holds or has already overruled for this render, or a fail the second opinion has already answered. When an overrule leaves one other fail alone on its shot, that one is asked as well. `--set second_opinion.scope=all` asks about every judge fail, for checking the pass against known cases.

The second model gets the frames the judge saw plus enough more to make `second_opinion.frames` (6) spread across the shot, each as its own image at `second_opinion.tile_height` (1280) with the shot id and frame number in the corner, and for continuity the neighbouring shots' frames too. Its prompt carries the script, the shot's words and the lines around it, the description of the set, the accepted lines, the judge's whole rubric (question, notes, fail conditions, flags), and what the judge said: score, frames, fail conditions, its reason word for word and every vote. It is told to describe each frame before weighing the reason, to uphold when the frames show the defect, another of the judge's fail conditions, or not enough to tell, and to overrule only when the frames plainly show the judge misread the picture or failed something the rules allow. Three rules are asked of every shot whatever the judge's concern (`second_opinion.rules`): `splayed` (legs laid out straight in a wide V), `handle_without_grip` and `moved_by_nothing`. One of them answered true upholds the fail whatever else the reply says.

The reply is `{"visible", "rules", "verdict": "uphold" or "overrule", "frames", "reason"}`. It counts as an overrule only with a reason and at least one frame number of this shot from the images it was shown. The script then writes the row into `quality/overrules.json` itself, with the render mark, the judge's reason under `answers` and `"by": "second opinion (provider model)"`; rows a person wrote are left alone. From there it is an overrule like any other: it lapses when the shot is rendered again or the judge speaks again, QUALITY.md prints it in the Overruled fails table with who read it in the last column, and deleting the row makes the fail stand again. Anything else leaves the fail standing; the failing shot's entry in QUALITY.md shows the second opinion's reason under the judge's, and that is what goes to the fixer. Each answer is kept on the judge's record under `second` (status, reason, frames named, frames shown, rules raised), so a fail is asked once per verdict. A call that could not be made (the ceiling, the key, the provider) leaves the fail standing and is asked again on the next run.

The calls go through the same budget as the judges: they count against the job's ceiling, and the run's entry in `quality/ledger.json` carries them under `second` with provider, model, calls, tokens, cost and the fails asked, upheld, overruled and unanswered. `--second-only` runs no judge and puts the report as it stands to the second opinion, which is how to add the pass to a video that was judged without it.

## Holding a fail the judges passed

The same file carries the fails the reader holds: defects seen in the frames that no judge reported.

```
{"reader": "who read the frames", "holds": [
  {"shot": "t1", "judge": "posture", "render": "645ebfb47ac3", "frames": [1677, 1686, 1698],
   "reason": "what those frames show"}]}
```

A hold fails its shot under that judge whatever the judge said: the shot's `failed` list, the per-judge counts and the before-and-after table count it, the judge's own verdict stays as it was with `held` beside it, and QUALITY.md prints every hold in a table (shot, judge, what the judge said, what the reader saw, the frames read). `render` is the mark that judge's record carries for the shot. When the shot is rendered again the hold stops applying and the report says the shot has to be read again; nothing but a new render and a new reading lifts a hold. An overrule of a fail the reader holds is refused. A hold that shows the judges miss a kind of defect is a reason to add it to the rubric.

## Reading a shot

The reader is the last check, and the three defects that got past the judges and the reader on the first video were all in frames the reader had open. The rules that would have caught them:

- Describe before you explain. Write what each frame shows (where each hand is, what each handle and door is doing) before reading the script. If the picture needs the story to excuse it, hold the fail.
- For everything that moves or is held turned, pressed or open (a door, a lever, a lid, a prop), name the hand on it and the frame. No hand in frame and a character standing at it is a fail, whatever the story implies; no character at it is fine when the words give the cause.
- Read the first quarter of the shot at every third frame, then the rest. A hand on its way to a handle, an arm dropping, a body sitting up are where a pose goes wrong; the settled pose at the end is the part most likely to be right.
- Look at the whole body in a wide shot, legs and feet included, and ask whether a person would sit, lie or stand like that.
- When a whole-video vote names a shot, read that shot at full size and answer the claim in writing, held or not.

## Calibration against a person

`--human FILE` takes a person's verdicts, `{"reader": "...", "notes": [...], "verdicts": {"a2": {"posture": "fail", "clipping": "pass"}}}`, and reports how many of them the judges match, which fails the judges passed and which passes they failed. `--baseline OLD.json` measures the same verdicts against an earlier report, which gives agreement before and after a rubric change. The comparison is with what each judge said of the picture (`picture_status`), not with a fail that came from merged geometry, which a reader of frames cannot see. Read the same sheets the judges saw (`quality/sheets/`) and include shots the judges passed.

## Tests

`tests/test_quality.py` fakes the model as `tests/test_vision.py` does and needs no key, network or Studio; one test cuts real sheets and skips without FFmpeg.
