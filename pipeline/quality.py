"""Quality stage: judge the finished video shot by shot, from rendered frames and the story's words only.

Usage:
  python -m pipeline.quality --job <folder> [--video FILE] [--final FILE] [--shots a,b,c] [--judges x,y]
      [--provider P] [--model M] [--ceiling USD] [--workers N] [--set judge.key=value] [--out FILE]
      [--posture FILE] [--human FILE] [--baseline FILE] [--compare FILE] [--report-only] [--changed] [--confirm]
      [--second-provider P] [--second-model M] [--second-only]
  python -m pipeline.quality second-opinion --job <folder> [--invalidate-stale [--rows-only] [--also shot/judge,...]]

One judge per concern (posture, expression, clipping, framing, lighting, story, continuity, motion) scores every shot on
labelled sheets of frames cut from the rendered video, and one more judges the video as a whole. Rubrics,
thresholds and frames per shot live in pipeline/quality_rubric.json; story.json "quality" and --set override
them, and "accepted" there lists what this one video has ruled acceptable and "sets" describes a set to the judges. Model calls go through pipeline.vision and run in a thread pool under one spend ceiling that also counts
earlier runs against the same job (quality/ledger.json). Geometric results in <job>/posture.json (or --posture) are merged
for the shots judged in the run:
a geometric fail fails the shot even when the picture passes, and the reverse. A shot fails when any judge
fails it; a judge that could not answer leaves the shot incomplete, never passed. A fail that a reader has read from
the frames and overruled in writing (<job>/quality/overrules.json, with frame numbers) no longer fails the shot, and
the report prints every overrule beside the judge's reason. Every verdict keeps a
fingerprint of the frames it was given on: when a shot is rendered again its verdicts are set aside as stale,
and --changed judges exactly those again. A fail that is close to the threshold, or the only fail on its shot, is asked
again and settled by the majority of three votes; a fail backed by geometry or by measurement is not. A fail that is
still disputed after the votes is put once to a second opinion: another model, on more frames of the shot, which either
upholds it or overrules it in writing with frame numbers; the stage writes that overrule into overrules.json itself. The stage writes
<job>/quality.json, <job>/QUALITY.md and the sheets every judge saw under <job>/quality/sheets/.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import vision
from .edit import EditError, ffmpeg_bin, run

RUBRIC_PATH = Path(__file__).resolve().parent / "quality_rubric.json"
SHOT_JUDGES = ("posture", "expression", "clipping", "framing", "lighting", "story", "continuity", "motion")
VIDEO_JUDGE = "video"
GEOMETRY_JUDGES = {"joint_limit": "posture", "stiff_arms": "posture", "idle": "posture", "reach_miss": "posture",
                   "arm_out": "posture", "arms_out": "posture", "arms_splayed": "posture", "stance_wide": "posture",
                   "no_action": "posture", "hand_off_target": "posture",
                   "intersect": "clipping", "floating": "clipping", "sunk": "clipping", "prop_missing": "clipping",
                   "floating_piece": "clipping", "duplicate_piece": "clipping", "frozen_face": "expression"}
SET_PIECES = {"floating_piece": "floating set piece", "duplicate_piece": "set piece built twice"}
MEASURE_SIZE = (36, 64)
LIT_LEVEL = 40
STILL_CHANGE = 0.05
RENDER_FRAMES = 5
RENDER_TOLERANCE = 2
SECOND_MARK = "second opinion"
GLYPHS = {"A": "EHHVHHH", "B": "UHHUHHU", "C": "EHGGGHE", "D": "UHHHHHU", "E": "VGGUGGV", "F": "VGGUGGG", "G": "EHGNHHF",
          "H": "HHHVHHH", "I": "E44444E", "J": "72222IC", "K": "HIKOKIH", "L": "GGGGGGV", "M": "HRLLHHH", "N": "HPLJHHH",
          "O": "EHHHHHE", "P": "UHHUGGG", "Q": "EHHHLID", "R": "UHHUKIH", "S": "FGGE11U", "T": "V444444", "U": "HHHHHHE",
          "V": "HHHHHA4", "W": "HHHLLRH", "X": "HHA4AHH", "Y": "HHA4444", "Z": "V1248GV", "0": "EHJLPHE", "1": "4C4444E",
          "2": "EH1248V", "3": "U11E11U", "4": "26AIV22", "5": "VGU11HE", "6": "68GUHHE", "7": "V124888", "8": "EHHEHHE",
          "9": "EHHF12C", ".": "00000CC", ":": "0CC0CC0", "-": "000V000", "_": "000000V", "/": "11248GG", " ": "0000000"}


class QualityError(RuntimeError):
    """Raised for failures the operator can act on."""


class SharedBudget(vision.Budget):
    """vision.Budget for a thread pool: take() reserves room for one call so the ceiling holds across threads."""

    def __init__(self, ceiling_usd: float, reserve_usd: float, prior_usd: float = 0.0) -> None:
        super().__init__(ceiling_usd)
        self.reserve_usd = float(reserve_usd)
        self.prior_usd = float(prior_usd)
        self._held = 0.0
        self._lock = threading.Lock()

    def take(self) -> None:
        with self._lock:
            if self.prior_usd + self.cost_usd + self._held + self.reserve_usd > self.ceiling_usd:
                self.stopped_by_ceiling = True
                raise vision.BudgetExceeded("spent $%.4f of the $%.2f ceiling" % (self.prior_usd + self.cost_usd, self.ceiling_usd))
            self._held += self.reserve_usd

    def settle(self, result: Optional[Dict[str, Any]] = None) -> None:
        with self._lock:
            self._held -= self.reserve_usd
            if result is not None:
                self.add(result)


def read_json(path: Path, required: bool = True) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except FileNotFoundError:
        if required:
            raise QualityError("%s not found" % path)
        return None
    except ValueError as exc:
        raise QualityError("%s is not valid JSON: %s" % (path, exc))


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def merge(base: Dict[str, Any], extra: Dict[str, Any]) -> Dict[str, Any]:
    """Deep merge of dictionaries; lists and scalars in extra replace those in base."""
    merged = copy.deepcopy(base)
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = merge(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def parse_sets(items: Sequence[str]) -> Dict[str, Any]:
    """Turn --set posture.frames=4 style items into an override tree; values are read as JSON when they parse."""
    overrides: Dict[str, Any] = {}
    for item in items:
        path, sep, raw = item.partition("=")
        if not sep or not path:
            raise QualityError("--set needs key=value, got %r" % item)
        try:
            value = json.loads(raw)
        except ValueError:
            value = raw
        parts = path.split(".")
        if parts[0] in SHOT_JUDGES:
            parts = ["judges"] + parts
        node = overrides
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        node[parts[-1]] = value
    return overrides


def load_settings(story: Dict[str, Any], overrides: Optional[Dict[str, Any]] = None, rubric_path: Path = RUBRIC_PATH) -> Dict[str, Any]:
    """The rubric file, then story.json "quality", then explicit overrides; prices start from story.json "judge"."""
    settings = merge(read_json(rubric_path), story.get("quality") or {})
    settings = merge(settings, overrides or {})
    settings["prices"] = merge((story.get("judge") or {}).get("prices") or {}, settings.get("prices") or {})
    return settings


def accepted_lines(settings: Dict[str, Any]) -> List[str]:
    """What this job has ruled acceptable (story.json "quality" "accepted"), as lines every judge is told."""
    notes = settings.get("accepted") or []
    return ["Accepted for this video and not a defect: %s" % note for note in ([notes] if isinstance(notes, str) else notes)]


def spoken(raw: Dict[str, Any], words: Sequence[Dict[str, Any]]) -> str:
    """The words a shot covers with their speakers, as SPEAKER: words / SPEAKER: words."""
    if "word_start" not in raw or "word_end" not in raw:
        return str(raw.get("text") or "")
    parts: List[List[str]] = []
    for word in words[int(raw["word_start"]):int(raw["word_end"]) + 1]:
        speaker = str(word.get("speaker") or "narrator").upper()
        if not parts or parts[-1][0] != speaker:
            parts.append([speaker])
        parts[-1].append(str(word.get("token", word.get("display", ""))))
    return " / ".join("%s: %s" % (p[0], " ".join(p[1:])) for p in parts)


def load_shots(job: Path) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """shots.json with each shot's set (from the timeline or shot list when missing) and spoken line."""
    meta = read_json(job / "shots.json")
    words = (read_json(job / "words.json", required=False) or {}).get("words", [])
    sets: Dict[str, str] = {}
    for name in ("timeline.json", "shotlist.json"):
        for shot in (read_json(job / name, required=False) or {}).get("shots", []):
            if isinstance(shot, dict) and shot.get("id") and shot.get("set"):
                sets.setdefault(str(shot["id"]), str(shot["set"]))
    shots = []
    for raw in meta.get("shots") or []:
        shot_id = str(raw["id"])
        shots.append({"id": shot_id, "start": float(raw["start"]), "end": float(raw["end"]),
                      "set": str(raw.get("set") or sets.get(shot_id) or "unknown"), "line": spoken(raw, words)})
    if not shots:
        raise QualityError("%s lists no shots" % (job / "shots.json"))
    return meta, shots


def script_text(story: Dict[str, Any], shots: Sequence[Dict[str, Any]]) -> str:
    lines = story.get("lines")
    if isinstance(lines, list) and lines:
        return "\n".join("%s: %s" % (str(l.get("speaker", "narrator")).upper(), l.get("text", "")) for l in lines if isinstance(l, dict))
    return "\n".join(s["line"] for s in shots if s["line"])


def frame_range(shot: Dict[str, Any], fps: float) -> Tuple[int, int]:
    first = int(round(shot["start"] * fps))
    return first, max(first, int(round(shot["end"] * fps)) - 1)


def frame_numbers(shot: Dict[str, Any], fps: float, count: int) -> List[int]:
    """Frame numbers spread evenly across a shot, each in the middle of its slice."""
    first, last = frame_range(shot, fps)
    span = last - first + 1
    return sorted({min(last, first + int((i + 0.5) * span / max(1, count))) for i in range(max(1, count))})


def label_png(text: str, path: Path, scale: int = 3) -> Path:
    """Write white-on-black label text as a greyscale PNG using the built-in 5x7 font."""
    glyphs = [GLYPHS.get(ch, GLYPHS["-"]) for ch in text.upper()]
    width, height = (len(glyphs) * 6 + 1) * scale, 9 * scale
    rows = []
    for y in range(9):
        row = bytearray(len(glyphs) * 6 + 1)
        if 1 <= y <= 7:
            for index, glyph in enumerate(glyphs):
                bits = int(glyph[y - 1], 32)
                for x in range(5):
                    if bits & (16 >> x):
                        row[index * 6 + 1 + x] = 255
        line = b"".join(bytes([value]) * scale for value in row)
        rows += [b"\x00" + line] * scale

    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    header = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(b"".join(rows))) + chunk(b"IEND", b""))
    return path


def build_sheet(tiles: Sequence[Dict[str, Any]], out: Path, height: int, columns: int) -> None:
    """Cut one frame per tile ({"video", "time", "label"}) and stack them into one labelled JPEG.

    A tile's time is its frame number over the frame rate: FFmpeg rounds the seek to the stream's clock, so
    half a frame either way can land on a neighbour.
    """
    width = int(round(height * 9 / 16 / 2.0)) * 2
    work = Path(tempfile.mkdtemp(prefix="quality-"))
    try:
        cmd = [ffmpeg_bin(), "-y", "-hide_banner", "-loglevel", "error"]
        for tile in tiles:
            cmd += ["-ss", "%.6f" % tile["time"], "-i", str(tile["video"])]
        graph = []
        for index, tile in enumerate(tiles):
            cmd += ["-i", str(label_png(tile["label"], work / ("label%d.png" % index), max(2, height // 240)))]
            graph.append("[%d:v]scale=%d:%d[s%d];[s%d][%d:v]overlay=4:4[t%d]" % (index, width, height, index, index, len(tiles) + index, index))
        if len(tiles) == 1:
            graph.append("[t0]format=yuvj420p[out]")
        else:
            layout = "|".join("%d_%d" % ((i % columns) * width, (i // columns) * height) for i in range(len(tiles)))
            graph.append("%sxstack=inputs=%d:layout=%s:fill=black,format=yuvj420p[out]"
                         % ("".join("[t%d]" % i for i in range(len(tiles))), len(tiles), layout))
        out.parent.mkdir(parents=True, exist_ok=True)
        run(cmd + ["-filter_complex", ";".join(graph), "-map", "[out]", "-frames:v", "1", "-q:v", "3", str(out)])
    finally:
        shutil.rmtree(work, ignore_errors=True)
    if not out.is_file():
        raise QualityError("could not cut frames for %s" % out.name)


def measure(video: Path) -> List[Dict[str, float]]:
    """Per frame of the video: mean brightness (0 to 255), share of lit pixels, change from the frame before, and 4x4 block means."""
    width, height = MEASURE_SIZE
    try:
        proc = subprocess.run([ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-i", str(video), "-vf",
                               "scale=%d:%d,format=gray" % (width, height), "-f", "rawvideo", "-"],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except FileNotFoundError:
        raise QualityError("cannot run FFmpeg (set FFMPEG or add it to PATH)")
    if proc.returncode != 0:
        raise QualityError("could not read %s: %s" % (video, proc.stderr.decode("utf-8", "replace")[-500:]))
    size = width * height
    lit_table = bytes(1 if value >= LIT_LEVEL else 0 for value in range(256))
    frames: List[Dict[str, float]] = []
    previous = b""
    for offset in range(0, len(proc.stdout) - size + 1, size):
        frame = proc.stdout[offset:offset + size]
        change = sum(abs(a - b) for a, b in zip(frame, previous)) / size if previous else 0.0
        cells = bytes(sum(sum(frame[(row + k) * width + col:(row + k) * width + col + 4]) for k in range(4)) // 16
                      for row in range(0, height - 3, 4) for col in range(0, width - 3, 4))
        frames.append({"luma": sum(frame) / size, "lit": sum(frame.translate(lit_table)) / size, "change": change, "cells": cells})
        previous = frame
    return frames


def shot_measures(frames: Sequence[Dict[str, float]], first: int, last: int) -> Optional[Dict[str, Any]]:
    """Brightness and frame-to-frame change inside one shot; the first frame's change is the cut and is left out."""
    inside = list(frames[first:last + 1])
    if not inside:
        return None
    changes = [f["change"] for f in inside[1:]]
    ordered = sorted(changes)
    peak = max(changes) if changes else 0.0
    return {
        "luma": round(sum(f["luma"] for f in inside) / len(inside), 2),
        "lit_fraction": round(sum(f["lit"] for f in inside) / len(inside), 4),
        "change_mean": round(sum(changes) / len(changes), 3) if changes else 0.0,
        "change_median": round(ordered[len(ordered) // 2], 3) if ordered else 0.0,
        "change_peak": round(peak, 3),
        "change_peak_frame": first + 1 + changes.index(peak) if changes else first,
        "still_fraction": round(sum(1 for c in changes if c < STILL_CHANGE) / len(changes), 3) if changes else 1.0,
    }


def render_signature(frames: Sequence[Dict[str, Any]], first: int, last: int) -> bytes:
    """Fingerprint of one shot as rendered: block means of five frames across it and the brightness of every frame."""
    inside = list(frames[max(0, first):last + 1])
    if not inside:
        return b""
    picks = [inside[round(i * (len(inside) - 1) / (RENDER_FRAMES - 1))] for i in range(RENDER_FRAMES)]
    return b"".join(f.get("cells", b"") for f in picks) + bytes(min(255, int(round(f["luma"]))) for f in inside)


def same_render(one: bytes, other: bytes) -> bool:
    """True when two fingerprints differ by no more than encoding the same picture again would cause."""
    return len(one) == len(other) and all(abs(a - b) <= RENDER_TOLERANCE for a, b in zip(one, other))


def current_renders(videos: Dict[str, Path], shots: Sequence[Dict[str, Any]],
                    meta: Dict[str, Any]) -> Tuple[Dict[str, Dict[str, bytes]], Dict[str, List[Dict[str, Any]]]]:
    """Fingerprint of every shot in each video that exists (by kind, then shot id), and the measured frames of each video."""
    fps = float(meta["fps"])
    decoded = {kind: measure(path) for kind, path in videos.items() if path.is_file()}
    renders: Dict[str, Dict[str, bytes]] = {}
    for kind, frames in decoded.items():
        shift = int(round(float(meta.get("content_start", 0.0)) * fps)) if kind == "captioned" else 0
        renders[kind] = {}
        for shot in shots:
            first, last = frame_range(shot, fps)
            renders[kind][shot["id"]] = render_signature(frames, first - shift, last - shift)
    return renders, decoded


def neighbours(index: int, shots: Sequence[Dict[str, Any]]) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """The shot before and the last earlier shot in the same set: what a judge that reads neighbours sees beside the shot."""
    earlier = [s for s in shots[:max(0, index - 1)] if s["set"] == shots[index]["set"]]
    return (shots[index - 1] if index > 0 else None), (earlier[-1] if earlier else None)


def set_aside(doc: Dict[str, Any], current: Dict[str, Dict[str, bytes]], specs: Dict[str, Dict[str, Any]],
              shots: Sequence[Dict[str, Any]]) -> None:
    """Mark as stale every verdict given on frames that have since been rendered again, every verdict whose sheet would
    now show other neighbours (a shot inserted or removed before it), and the whole-video verdict when the shot list
    changed; a stale verdict no longer counts."""
    registry = doc.get("renders") or {}
    place = {shot["id"]: index for index, shot in enumerate(shots)}
    records: List[Tuple[str, Dict[str, Any], Optional[List[str]]]] = []
    for shot in doc.get("shots") or []:
        for key, record in shot["judges"].items():
            spec = specs.get(key) or {}
            sheet = None
            if spec.get("neighbours") and shot["id"] in place:
                sheet = sorted({shot["id"]} | {s["id"] for s in neighbours(place[shot["id"]], shots) if s})
            records.append((str(spec.get("video", "clean")), record, sheet))
    if isinstance(doc.get("video_judge"), dict):
        records.append(("clean", doc["video_judge"], None))
    for kind, record, sheet in records:
        now = current.get(kind) or {}
        marks = record.get("render") or {}
        changed = any(shot_id in now and mark in registry and not same_render(bytes.fromhex(registry[mark]), now[shot_id])
                      for shot_id, mark in marks.items())
        if marks and now and (list(marks) != list(now) if record is doc.get("video_judge") else sheet is not None and sorted(marks) != sheet):
            changed = True
        if changed and record.get("status") != "stale":
            record.update(judged=record.get("status"), status="stale")


def plan_sheet(spec: Dict[str, Any], index: int, shots: Sequence[Dict[str, Any]], meta: Dict[str, Any], videos: Dict[str, Path]) -> Dict[str, Any]:
    """Which frames a judge sees for a shot: the tiles, their layout and the sheet's file name."""
    shot = shots[index]
    fps = float(meta["fps"])
    kind = str(spec.get("video", "clean"))
    shift = float(meta.get("content_start", 0.0)) if kind == "captioned" else 0.0

    def tile(target: Dict[str, Any], frame: int, role: str = "") -> Dict[str, Any]:
        return {"video": videos[kind], "time": max(0.0, frame / fps - shift), "frame": frame, "shot": target["id"], "role": role,
                "label": ("%s %s F%d" % (role, target["id"], frame)).strip()}

    def middle(target: Dict[str, Any]) -> int:
        return frame_numbers(target, fps, 1)[0]

    count = int(spec.get("frames", 3))
    tiles = [tile(shot, frame) for frame in frame_numbers(shot, fps, count)]
    if spec.get("neighbours"):
        before, earlier = neighbours(index, shots)
        if before:
            tiles.insert(0, tile(before, middle(before), "PREV"))
        if earlier:
            tiles.append(tile(earlier, middle(earlier), "EARLIER"))
    height = int(spec.get("tile_height", 640))
    name = "%s_%s%d_%d%s.jpg" % (shot["id"], kind[:3], count, height, "n" if spec.get("neighbours") else "")
    return {"name": name, "tiles": tiles, "height": height, "columns": int(spec.get("columns") or len(tiles))}


def describe_tiles(tiles: Sequence[Dict[str, Any]]) -> str:
    notes = {"PREV": " (the shot before)", "EARLIER": " (the last earlier shot in the same set)"}
    return ", ".join("%s%s" % (t["label"], notes.get(t["role"], "")) for t in tiles)


def shot_lines(settings: Dict[str, Any], story: Dict[str, Any], index: int, shots: Sequence[Dict[str, Any]],
               tiles: Sequence[Dict[str, Any]], script: bool) -> List[str]:
    """What a reviewer is told about a shot before the picture: the story, the script, the set and the words around it."""
    shot = shots[index]
    lines = [settings["format"], "Story: %s%s." % (story.get("title") or "untitled", ", " + str(story["genre"]) if story.get("genre") else "")]
    if script:
        lines += ["Whole script, for context only:", script_text(story, shots), ""]
    lines.append("Shot %s (%d of %d), %.1f seconds, set \"%s\"." % (shot["id"], index + 1, len(shots), shot["end"] - shot["start"], shot["set"]))
    if (settings.get("sets") or {}).get(shot["set"]):
        lines.append("About the set \"%s\": %s" % (shot["set"], settings["sets"][shot["set"]]))
    lines.append("Words spoken during this shot: %s" % (shot["line"] or "none (a silent shot)"))
    if index > 0:
        lines.append("Shot before (%s, set \"%s\"): %s" % (shots[index - 1]["id"], shots[index - 1]["set"], shots[index - 1]["line"] or "silent"))
    if index + 1 < len(shots):
        lines.append("Shot after (%s, set \"%s\"): %s" % (shots[index + 1]["id"], shots[index + 1]["set"], shots[index + 1]["line"] or "silent"))
    earlier = [tile["shot"] for tile in tiles if tile["role"] == "EARLIER"]
    if earlier:
        lines.append("Last earlier shot in the same set (%s): %s" % (earlier[0], {s["id"]: s["line"] for s in shots}[earlier[0]] or "silent"))
    return lines


def build_prompt(key: str, spec: Dict[str, Any], settings: Dict[str, Any], story: Dict[str, Any], index: int,
                 shots: Sequence[Dict[str, Any]], plan: Dict[str, Any], measured: Optional[Dict[str, Any]]) -> str:
    lines = shot_lines(settings, story, index, shots, plan["tiles"], bool(spec.get("script")))
    lines.append("The image is a sheet of %d frames from the rendered video, each labelled in its top-left corner with the shot id and "
                 "frame number, in reading order: %s. The label boxes are added for this review and are not part of the picture."
                 % (len(plan["tiles"]), describe_tiles(plan["tiles"])))
    if plan.get("detail"):
        lines.append("A second image shows %d frames of the same shot larger (%s), for comparing poses at the start, middle and end."
                     % (len(plan["detail"]["tiles"]), describe_tiles(plan["detail"]["tiles"])))
    if spec.get("measures") and measured:
        lines.append("Measured from the video for this shot: mean brightness %.1f of 255, %.1f%% of pixels lit; change between "
                     "neighbouring video frames mean %.2f, median %.2f, peak %.2f at frame %d (0 to 255 scale), %.0f%% of frames unchanged."
                     % (measured["luma"], measured["lit_fraction"] * 100, measured["change_mean"], measured["change_median"],
                        measured["change_peak"], measured["change_peak_frame"], measured["still_fraction"] * 100))
    lines += ["", "Judge: %s." % spec["title"], spec["question"]]
    if spec.get("notes"):
        lines.append(spec["notes"])
    lines += accepted_lines(settings)
    lines.append("Fail conditions; report the key of every one you can see:")
    lines += ["- %s: %s" % (d["key"], d["text"]) for d in spec["fail_if"]]
    if spec.get("not_applicable"):
        lines.append("If %s, reply with \"applicable\": false and no defects." % spec["not_applicable"])
    flags = spec.get("flags") or {}
    lines += ['Set "%s" to true when %s' % (name, flag["text"]) for name, flag in flags.items()]
    lines += [settings["scale"],
              'Reply with JSON only: {"visible": "what the frames show, one sentence", "applicable": true, %s'
              '"defects": [{"key": "a fail key", "where": "who or what, in which frame"}], "score": 0, "reason": "one line"}'
              % "".join('"%s": false, ' % name for name in flags)]
    return "\n".join(lines)


def verdict(spec: Dict[str, Any], reply: Dict[str, Any]) -> Dict[str, Any]:
    """Pass or fail from a model reply.

    A score under the threshold fails. A listed defect fails unless the score is at or above defect_pass_score
    (the model itself calls it a small imperfection). A flag from the rubric answered true always fails.
    """
    known = {d["key"] for d in spec["fail_if"]}
    defects = []
    for item in reply.get("defects") or []:
        found = str(item.get("key", "") if isinstance(item, dict) else item).strip()
        if found in known:
            defects.append({"key": found, "where": str(item.get("where", "")) if isinstance(item, dict) else ""})
    raised = [name for name in (spec.get("flags") or {}) if reply.get(name) is True]
    for name in raised:
        if all(d["key"] != spec["flags"][name]["defect"] for d in defects):
            defects.append({"key": spec["flags"][name]["defect"], "where": name})
    threshold = float(spec.get("threshold", 6))
    try:
        score: Optional[float] = min(10.0, max(0.0, float(reply.get("score"))))
    except (TypeError, ValueError):
        score = None
    entry = {"status": "pass", "score": score, "threshold": threshold, "applicable": reply.get("applicable") is not False,
             "defects": defects, "reason": str(reply.get("reason") or ""), "visible": str(reply.get("visible") or "")}
    if not entry["applicable"]:
        entry.update(score=None, defects=[], reason=entry["reason"] or "nothing to judge in this shot")
    elif raised or score is None or score < threshold or (defects and score < float(spec.get("defect_pass_score", 8))):
        entry["status"] = "fail"
    return entry


def ask(settings: Dict[str, Any], budget: SharedBudget, prompt: str, images: Sequence[Path], max_tokens: int, manual_dir: Path,
        request_id: str, wanted: Sequence[str]) -> Dict[str, Any]:
    """One model question under the shared budget, asked a second time when the reply has none of the wanted keys."""
    for attempt in range(2):
        budget.take()
        try:
            result = vision.ask(settings["provider"], settings["model"], settings["system"], prompt, list(images), max_output_tokens=max_tokens,
                                prices=settings["prices"], manual_dir=manual_dir, manual_id="%s_%d" % (request_id, attempt))
        except BaseException:
            budget.settle()
            raise
        budget.settle(result)
        if isinstance(result["json"], dict) and any(name in result["json"] for name in wanted):
            return result["json"]
    raise QualityError("the model returned no usable reply")


def judge_shot(key: str, settings: Dict[str, Any], story: Dict[str, Any], index: int, shots: Sequence[Dict[str, Any]], plan: Dict[str, Any],
               sheet: Path, sheet_rel: str, measured: Optional[Dict[str, Any]], budget: SharedBudget, manual_dir: Path,
               vote: int = 0) -> Dict[str, Any]:
    """One judge's verdict on one shot; a judge that cannot answer returns status error, never a pass."""
    spec = settings["judges"][key]
    base = {"sheet": sheet_rel, "frames": [t["frame"] for t in plan["tiles"] if not t["role"]], "source": plan["source"]}
    if key == "continuity" and index == 0:
        return dict(base, status="pass", score=None, threshold=float(spec.get("threshold", 6)), applicable=False, defects=[],
                    reason="first shot, nothing to compare with", visible="")
    try:
        images = [sheet] + ([sheet.parent / plan["detail"]["name"]] if plan.get("detail") else [])
        if not all(image.is_file() for image in images):
            raise QualityError(plan.get("error") or "no frame sheet")
        reply = ask(settings, budget, build_prompt(key, spec, settings, story, index, shots, plan, measured), images,
                    int(spec.get("max_output_tokens", settings.get("max_output_tokens", 1500))), manual_dir,
                    "%s_%s" % (shots[index]["id"], key) + ("_v%d" % vote if vote else ""), ("score", "applicable"))
    except (vision.BudgetExceeded, vision.Pending, vision.VisionError, QualityError, EditError) as exc:
        return dict(base, status="error", reason="not judged: %s" % str(exc)[:200])
    entry = dict(base, **verdict(spec, reply))
    floor = spec.get("min_lit_fraction")
    if floor is not None and measured and measured["lit_fraction"] < float(floor):
        entry["status"] = "fail"
        entry["defects"] = entry["defects"] + [{"key": "measured_dark", "where": "%.1f%% of pixels lit" % (measured["lit_fraction"] * 100)}]
        entry["reason"] = ("measured nearly black (%.1f%% of pixels lit); " % (measured["lit_fraction"] * 100)) + entry["reason"]
    return entry


def _rel(job: Path, path: Path) -> str:
    try:
        return str(Path(path).resolve().relative_to(job.resolve()))
    except ValueError:
        return str(path)


def judge_video(settings: Dict[str, Any], story: Dict[str, Any], shots: Sequence[Dict[str, Any]], meta: Dict[str, Any], video: Path,
                sheets_dir: Path, job: Path, budget: SharedBudget) -> Dict[str, Any]:
    """Judge pacing, repetition, the ending and consistency on sheets of one middle frame per shot."""
    spec = settings[VIDEO_JUDGE]
    fps = float(meta["fps"])
    paths: List[Path] = []
    per = int(spec.get("tiles_per_sheet", 18))
    keys = [c["key"] for c in spec["criteria"]]
    try:
        for number, start in enumerate(range(0, len(shots), per), 1):
            tiles = [{"video": video, "time": frame_numbers(s, fps, 1)[0] / fps, "label": s["id"]} for s in shots[start:start + per]]
            path = sheets_dir / ("video_%02d.jpg" % number)
            build_sheet(tiles, path, int(spec.get("tile_height", 400)), int(spec.get("columns", 6)))
            paths.append(path)
        lines = [settings["format"], "Story: %s." % (story.get("title") or "untitled"), "",
                 "Shots in order (id, seconds, set, words spoken):"]
        lines += ["%s  %.1f-%.1f  %s  %s" % (s["id"], s["start"], s["end"], s["set"], s["line"] or "(silent)") for s in shots]
        lines += ["", spec["question"]] + accepted_lines(settings) + ["Score each from 0 to 10:"]
        lines += ["- %s: %s" % (c["key"], c["text"]) for c in spec["criteria"]]
        lines.append("Then name the %d weakest shots, worst first, by the shot id on their label, each with the one thing wrong with it."
                     % int(spec.get("weakest", 8)))
        lines.append('Reply with JSON only: {"scores": {%s}, "weakest": [{"shot": "id", "reason": "one line"}], "reason": "one line on the whole video"}'
                     % ", ".join('"%s": 0' % k for k in keys))
        votes = max(1, int(spec.get("votes", 3)))
        replies = [ask(settings, budget, "\n".join(lines), paths, int(spec.get("max_output_tokens", 3000)), job / "quality" / "manual",
                       "video_%d" % vote, ("scores",)) for vote in range(votes)]
    except (vision.BudgetExceeded, vision.Pending, vision.VisionError, QualityError, EditError) as exc:
        return {"status": "error", "reason": "not judged: %s" % str(exc)[:200], "sheets": [_rel(job, p) for p in paths]}
    scores: Dict[str, Optional[float]] = {}
    spread: Dict[str, List[float]] = {}
    for name in keys:
        values = []
        for reply in replies:
            try:
                values.append(min(10.0, max(0.0, float((reply.get("scores") or {}).get(name)))))
            except (TypeError, ValueError, AttributeError):
                continue
        spread[name] = sorted(values)
        scores[name] = spread[name][len(values) // 2] if values else None
    known = {s["id"] for s in shots}
    named: Dict[str, List[str]] = {}
    for reply in replies:
        for item in reply.get("weakest") or []:
            if isinstance(item, dict):
                shot_id, why = str(item.get("shot", item.get("id", item.get("shot_id", "")))), str(item.get("reason", ""))
            else:
                shot_id, _, why = str(item).partition(":")
            if shot_id.strip() in known:
                named.setdefault(shot_id.strip(), []).append(why.strip())
    weakest = [{"shot": shot_id, "votes": len(reasons), "reason": reasons[0]}
               for shot_id, reasons in sorted(named.items(), key=lambda pair: -len(pair[1]))][:int(spec.get("weakest", 8))]
    threshold = float(spec.get("threshold", 6))
    failed = [name for name in keys if scores[name] is None or scores[name] < threshold]
    return {"status": "fail" if failed else "pass", "scores": scores, "votes": spread, "threshold": threshold, "failed": failed,
            "weakest": weakest, "reason": " / ".join(str(reply.get("reason") or "") for reply in replies),
            "sheets": [_rel(job, p) for p in paths]}


def geometry_results(posture: Optional[Dict[str, Any]]) -> Tuple[Dict[str, Dict[str, Any]], List[str]]:
    """Geometric results per shot, and the shots whose results are marked stale, from either shape the posture stage writes.

    The current shape keys shots by id and lists issues per sampled frame (kind, actor, detail, in_frame). The earlier
    one lists shots under posture.shots with a geometry list (code, who, detail, seen, depth). Both mix a model's
    opinion into status and reasons; those reasons (vision_*) are another judge's view and are not geometry.
    A stray piece of the set (floating or built twice) is named by its detail and counts only where it is in frame:
    out of frame it is left out and counted under hidden, so it cannot fail a picture it is not in.
    """
    posture = posture or {}
    node = posture["posture"] if isinstance(posture.get("posture"), dict) else posture
    shots = node.get("shots") or {}
    pairs = list(shots.items()) if isinstance(shots, dict) else [(s.get("id"), s) for s in shots if isinstance(s, dict)]
    results: Dict[str, Dict[str, Any]] = {}
    stale: List[str] = []
    for shot_id, result in pairs:
        if not isinstance(result, dict):
            continue
        if result.get("current") is False:
            stale.append(str(shot_id))
            continue
        found: List[Tuple[Any, Any, Any, str, bool]] = []
        for frame in result.get("frames") or []:
            for issue in (frame.get("issues") or []) if isinstance(frame, dict) else []:
                found.append((issue.get("kind") or issue.get("code"), issue.get("actor"), issue.get("detail"),
                              "frame %s" % frame.get("frame", "?"), issue.get("in_frame") is not False))
        for issue in result.get("geometry") or []:
            detail = "%s%s" % (issue.get("detail") or "", " by %.2f studs" % issue["depth"] if issue.get("depth") else "")
            found.append((issue.get("code"), issue.get("who"), detail,
                          "at %s of the shot" % ", ".join("%g" % u for u in issue.get("at") or []), issue.get("seen") is not False))
        issues: List[Dict[str, Any]] = []
        hidden = 0
        for kind, who, detail, where, seen in found:
            text = "%s %s%s" % (who or "?", kind or "?", ": " + str(detail) if detail else "")
            if str(kind) in SET_PIECES:
                if not seen:
                    hidden += 1
                    continue
                text = "%s: %s" % (SET_PIECES[str(kind)], detail or "not named")
            if all(text != item["text"] for item in issues):
                issues.append({"judge": GEOMETRY_JUDGES.get(str(kind), "clipping"), "text": text, "where": where, "in_frame": seen})
        status = result.get("status")
        if "geometry" in result or result.get("reasons"):
            status = "fail" if any(not str(r).startswith("vision_") for r in result.get("reasons") or []) else "pass"
        results[str(shot_id)] = {"status": status, "issues": issues, "hidden": hidden}
    return results, stale


def merge_geometry(entries: Dict[str, Dict[str, Any]], posture: Optional[Dict[str, Any]], source: str) -> List[str]:
    """Fold posture.json into the posture, clipping and expression judges of the given shots; returns those skipped as stale.

    A shot the geometry failed fails the judge its issues belong to, whatever the picture says; issues marked
    out of frame count only when no issue is in frame. The picture's own verdict is kept as picture_status, and
    each result names the file it came from, since one report can hold shots from different renders.
    """
    results, stale = geometry_results(posture)
    stale = [shot_id for shot_id in stale if shot_id in entries]
    for shot_id, result in results.items():
        entry = entries.get(shot_id)
        if entry is None:
            continue
        found: Dict[str, List[str]] = {}
        if result["status"] == "fail" or (result["status"] is None and result["issues"]):
            for issue in [i for i in result["issues"] if i["in_frame"]] or result["issues"]:
                found.setdefault(issue["judge"], []).append("%s (%s)" % (issue["text"], issue["where"]))
            if not found and not result["hidden"]:
                found["clipping"] = ["geometric check failed without listed issues"]
        for judge in ("posture", "clipping", "expression"):
            record = entry["judges"].setdefault(judge, {"status": "unjudged", "reason": "", "defects": []})
            picture = record.get("picture_status", record.get("status"))
            issues = found.get(judge, [])
            reason = str(record.get("reason") or "").split("; geometry: ")[0]
            reason = "" if reason.startswith("geometry: ") else reason
            if issues:
                reason = "; ".join(part for part in (reason, "geometry: %s" % "; ".join(issues[:3])) if part)
            record.update(picture_status=picture, geometry={"status": "fail" if issues else "pass", "issues": issues, "source": source},
                          status="fail" if issues else picture, reason=reason)
    return stale


def borderline(entry: Dict[str, Any], key: str, spec: Dict[str, Any], margin: float) -> bool:
    """Whether one judge's fail on a shot is to be put to more votes before it stands.

    It is when the score is within margin of the threshold or no other judge fails the shot. A fail that already
    has votes, one backed by geometry and one backed by measurement are never asked again.
    """
    record = entry["judges"].get(key) or {}
    if record.get("status") != "fail" or record.get("votes") or (record.get("geometry") or {}).get("status") == "fail":
        return False
    if any(defect.get("key") == "measured_dark" for defect in record.get("defects") or []):
        return False
    alone = [k for k in SHOT_JUDGES if (entry["judges"].get(k) or {}).get("status") == "fail"] == [key]
    score = record.get("score")
    return alone or (score is not None and abs(score - float(spec.get("threshold", 6))) <= margin)


def settle_votes(record: Dict[str, Any], more: Sequence[Dict[str, Any]]) -> None:
    """Replace a borderline fail by the majority of its votes: the verdict already given and the ones asked again.

    The record takes the answer of the middle-scoring vote on the winning side and keeps every vote under votes.
    A vote that could not answer leaves the fail as it stands, to be asked again in a later run.
    """
    ballots = [dict(record)] + [dict(item) for item in more]
    if any(ballot.get("status") not in ("pass", "fail") for ballot in ballots):
        return
    fails = [ballot for ballot in ballots if ballot["status"] == "fail"]
    side = fails if len(fails) * 2 > len(ballots) else [ballot for ballot in ballots if ballot["status"] == "pass"]
    side = sorted(side, key=lambda ballot: -1.0 if ballot.get("score") is None else ballot["score"])
    chosen = side[(len(side) - 1) // 2]
    record.update({name: chosen.get(name) for name in ("status", "score", "applicable", "defects", "reason", "visible")})
    record["votes"] = [{"status": ballot["status"], "score": ballot.get("score"), "reason": ballot.get("reason", ""),
                        "defects": [defect["key"] for defect in ballot.get("defects") or []]} for ballot in ballots]
    if "picture_status" in record:
        record["picture_status"] = record["status"]


def second_of(record: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The second opinion on a judge's fail as it stands; none when it was not asked or the judge has spoken since."""
    second = (record or {}).get("second") or {}
    current = bool(record) and record.get("status") == "fail" and second.get("answers") == record.get("reason")
    return second if current and second.get("status") in ("pass", "fail") else None


def disputed(entry: Dict[str, Any], key: str, spec: Dict[str, Any], margin: float, every: bool = False) -> bool:
    """Whether one judge's fail on a shot goes to the second opinion.

    It does when it is still within margin of the threshold after the votes, or is the only fail on its shot that no
    second opinion has overruled; with every, any fail does. A fail backed by geometry or by measurement, one that
    states no reason to answer, and one the second opinion has already answered are never put to it.
    """
    record = entry["judges"].get(key) or {}
    if record.get("status") != "fail" or (record.get("geometry") or {}).get("status") == "fail" or second_of(record):
        return False
    if any(defect.get("key") == "measured_dark" for defect in record.get("defects") or []):
        return False
    if not str(record.get("reason") or "").strip() or not (record.get("render") or {}).get(entry["id"]):
        return False
    others = [k for k in SHOT_JUDGES if k != key and (entry["judges"].get(k) or {}).get("status") == "fail"
              and (second_of(entry["judges"][k]) or {}).get("status") != "pass"]
    score = record.get("score")
    return every or not others or (score is not None and abs(score - float(spec.get("threshold", 6))) <= margin)


def second_tiles(spec: Dict[str, Any], frames: int, index: int, shots: Sequence[Dict[str, Any]], meta: Dict[str, Any],
                 videos: Dict[str, Path]) -> List[Dict[str, Any]]:
    """The frames the second opinion is shown, one image each: the ones the judge saw and, when the judge saw fewer
    than frames of the shot, that many more spread evenly across it."""
    own = plan_sheet(spec, index, shots, meta, videos)["tiles"]
    tiles = {(tile["role"], tile["frame"]): tile for tile in own}
    if sum(1 for tile in own if not tile["role"]) < frames:
        for tile in plan_sheet(dict(spec, frames=frames), index, shots, meta, videos)["tiles"]:
            tiles.setdefault((tile["role"], tile["frame"]), tile)
    return sorted(tiles.values(), key=lambda tile: (("PREV", "", "EARLIER").index(tile["role"]), tile["frame"]))


def second_frame(job: Path, tile: Dict[str, Any], spec: Dict[str, Any], height: int, mark: str = "") -> Path:
    """The file one frame for the second opinion is cut into, named after the render mark of the shot it shows and its
    role beside the shot asked about; with no mark, the name used before the frames were cut for every ask."""
    keyed = "_%s%s" % (mark, "_" + tile["role"].lower() if tile["role"] else "") if mark else ""
    return job / "quality" / "sheets" / ("%s_f%d_%s%d%s.jpg" % (tile["shot"], tile["frame"], str(spec.get("video", "clean"))[:3], height, keyed))


def second_rules(settings: Dict[str, Any]) -> Dict[str, str]:
    """The rules every second opinion answers whatever the judge's concern, by name, in the rubric's own words."""
    rules: Dict[str, str] = {}
    for path in settings["second_opinion"].get("rules") or []:
        judge, _, name = str(path).partition(".")
        spec = (settings["judges"].get(judge) or {})
        flag = (spec.get("flags") or {}).get(name)
        listed = [d["text"] for d in spec.get("fail_if") or [] if d["key"] == name]
        if not flag and not listed:
            raise QualityError("second_opinion.rules names %r, which is no fail condition or flag of a judge" % path)
        rules[name] = flag["text"] if flag else "a character shows this: %s" % listed[0]
    return rules


def second_prompt(spec: Dict[str, Any], settings: Dict[str, Any], story: Dict[str, Any], index: int, shots: Sequence[Dict[str, Any]],
                  tiles: Sequence[Dict[str, Any]], record: Dict[str, Any]) -> str:
    """The question put to the second opinion on one judge's fail: the shot, the rules, what the judge said, and how to answer."""
    opinion = settings["second_opinion"]
    rules = second_rules(settings)
    lines = shot_lines(settings, story, index, shots, tiles, True)
    lines.append("The %d images are single frames from the rendered video, in this order, each labelled in its top-left corner with the "
                 "shot id and frame number: %s. The label boxes are added for this review and are not part of the picture."
                 % (len(tiles), describe_tiles(tiles)))
    lines += ["", "The first reviewer judged: %s." % spec["title"], spec["question"]]
    if spec.get("notes"):
        lines.append(spec["notes"])
    lines += accepted_lines(settings)
    lines.append("The first reviewer's fail conditions:")
    lines += ["- %s: %s" % (d["key"], d["text"]) for d in spec["fail_if"]]
    lines += ["- %s: true when %s" % (name, flag["text"]) for name, flag in (spec.get("flags") or {}).items()]
    score = "no score" if record.get("score") is None else "%g of 10" % record["score"]
    lines += ["", "The first reviewer failed shot %s, with %s (pass mark %g), on frames %s." % (
        shots[index]["id"], score, float(spec.get("threshold", 6)), " ".join("F%d" % frame for frame in record.get("frames") or []) or "not recorded")]
    if record.get("visible"):
        lines.append("What it said the frames show: %s" % record["visible"])
    lines.append("Its reason, word for word: %s" % record["reason"])
    if record.get("defects"):
        lines.append("Fail conditions it reported: %s" % "; ".join("%s (%s)" % (d["key"], d.get("where") or "no place given")
                                                                     for d in record["defects"]))
    if record.get("votes"):
        lines.append("It was asked %d times; each answer: %s" % (len(record["votes"]), " / ".join(
            "%s%s: %s" % (vote["status"], "" if vote.get("score") is None else " %g" % vote["score"], vote.get("reason", "")) for vote in record["votes"])))
    lines += ["", opinion["question"], "Whatever the first reviewer's concern, a shot that shows one of these is never passed. Answer each "
              "under \"rules\", true or false, from the frames:"]
    lines += ["- %s: true when %s" % item for item in rules.items()]
    lines.append('Reply with JSON only: {"visible": "what the frames show, frame by frame", "rules": {%s}, "verdict": "uphold or overrule", '
                 '"frames": [the frame numbers that show it], "reason": "one or two sentences: what those frames show"}'
                 % ", ".join('"%s": false' % name for name in rules))
    return "\n".join(lines)


def second_verdict(reply: Dict[str, Any], shown: Sequence[int], rules: Sequence[str]) -> Dict[str, Any]:
    """Pass (the fail is overruled) or fail (it stands) from the second opinion's reply.

    It passes only when the reply says overrule, answers none of the rules true, gives a reason and names at least
    one frame of the shot it was shown. Anything else leaves the judge's fail standing.
    """
    answers = reply.get("rules") if isinstance(reply.get("rules"), dict) else {}
    raised = [name for name in rules if answers.get(name) is True]
    frames: List[int] = []
    for item in reply.get("frames") if isinstance(reply.get("frames"), list) else []:
        digits = str(item).strip().lstrip("Ff")
        if not isinstance(item, bool) and digits.isdigit() and int(digits) in shown and int(digits) not in frames:
            frames.append(int(digits))
    reason = " ".join(str(reply.get("reason") or "").split())
    wants = str(reply.get("verdict") or "").strip().lower() == "overrule"
    refused = ""
    if wants and raised:
        refused = "said overrule but answered %s true" % ", ".join(raised)
    elif wants and not frames:
        refused = "said overrule but named no frame it was shown"
    elif wants and not reason:
        refused = "said overrule but gave no reason"
    return {"status": "pass" if wants and not refused else "fail", "reason": "%s: %s" % (refused, reason) if refused else reason,
            "frames": sorted(frames), "rules": raised, "visible": str(reply.get("visible") or "")}


def second_opinions(job: Path, settings: Dict[str, Any], story: Dict[str, Any], meta: Dict[str, Any], shots: Sequence[Dict[str, Any]],
                    videos: Dict[str, Path], entries: Dict[str, Dict[str, Any]], budget: SharedBudget,
                    reading: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Put every disputed fail in the report to the second-opinion model, once, and write its overrules.

    Each answer is kept on the judge's record under second. A pass becomes a row in <job>/quality/overrules.json
    marked as written by the second opinion and tied to the render it was read from; a fail, or no answer, leaves the
    judge's fail standing. A fail a reader has already held or overruled for this render is not asked. The calls go
    through the run's budget, so they are on the ledger and under the job's ceiling.

    The frames are cut from the video for every ask, into files named after the render mark of the shot they show, and
    the answer names the video under source: a frame file left by an earlier render is never read.
    """
    opinion = settings["second_opinion"]
    who = "%s (%s %s)" % (SECOND_MARK, opinion["provider"], opinion["model"])
    asking = dict(settings, provider=opinion["provider"], model=opinion["model"], system=opinion["system"])
    rules = list(second_rules(settings))
    height = int(opinion.get("tile_height", 1280))
    path = job / "quality" / "overrules.json"
    listed = read_json(path, required=False) or {}
    held = (reading or {}).get("verdicts") or {}

    def settled(shot_id: str, key: str) -> bool:
        record = entries[shot_id]["judges"][key]
        same = [item for kind in ("holds", "overrules") for item in listed.get(kind) or []
                if str(item.get("shot")) == shot_id and str(item.get("judge")) == key and item.get("render") == record["render"][shot_id]
                and (kind == "holds" or item.get("answers") == record.get("reason"))]
        return bool(same) or (held.get(shot_id) or {}).get(key) == "fail"

    def images_of(item: Tuple[int, str]) -> List[Tuple[Dict[str, Any], Path]]:
        spec = settings["judges"][item[1]]
        marks = entries[shots[item[0]]["id"]]["judges"][item[1]].get("render") or {}
        return [(tile, second_frame(job, tile, spec, height, marks.get(tile["shot"]) or "unmarked"))
                for tile in second_tiles(spec, int(opinion.get("frames", 6)), item[0], shots, meta, videos)]

    def cut(pair: Tuple[Dict[str, Any], Path]) -> None:
        if pair[1].is_file():
            pair[1].unlink()
        try:
            build_sheet([pair[0]], pair[1], height, 1)
        except (QualityError, EditError):
            pass

    def one(item: Tuple[int, str]) -> Dict[str, Any]:
        index, key = item
        record = entries[shots[index]["id"]]["judges"][key]
        pairs = images_of(item)
        shown = [tile["frame"] for tile, _ in pairs if not tile["role"]]
        try:
            if not all(image.is_file() for _, image in pairs):
                raise QualityError("could not cut the frames")
            reply = ask(asking, budget, second_prompt(settings["judges"][key], settings, story, index, shots, [tile for tile, _ in pairs], record),
                        [image for _, image in pairs], int(opinion.get("max_output_tokens", 3000)), job / "quality" / "manual",
                        "%s_%s_second" % (shots[index]["id"], key), ("verdict",))
        except (vision.BudgetExceeded, vision.Pending, vision.VisionError, QualityError, EditError) as exc:
            return {"status": "error", "by": who, "answers": record["reason"], "reason": "not asked: %s" % str(exc)[:200]}
        video = Path(pairs[0][0]["video"])
        return dict(second_verdict(reply, shown, rules), by=who, answers=record["reason"], shown=shown,
                    source="%s@%d" % (video.name, int(video.stat().st_mtime)))

    before = budget.summary()
    asked: List[Tuple[int, str]] = []
    rows: List[Dict[str, Any]] = []
    while True:
        pending = [(index, key) for index, shot in enumerate(shots) for key in SHOT_JUDGES
                   if (index, key) not in asked
                   and disputed(entries[shot["id"]], key, settings["judges"][key], float(opinion.get("margin", 1)), opinion.get("scope") == "all")
                   and not settled(shot["id"], key)]
        if not pending:
            break
        asked += pending
        with ThreadPoolExecutor(max_workers=max(1, int(settings.get("workers", 8)))) as pool:
            fresh = {image: (tile, image) for item in pending for tile, image in images_of(item)}
            list(pool.map(cut, fresh.values()))
            answers = list(pool.map(one, pending))
        for (index, key), answer in zip(pending, answers):
            shot_id = shots[index]["id"]
            record = entries[shot_id]["judges"][key]
            record["second"] = answer
            if answer["status"] == "pass":
                rows.append({"shot": shot_id, "judge": key, "render": record["render"][shot_id], "answers": record["reason"],
                             "frames": answer["frames"], "reason": answer["reason"], "by": who})
    if rows:
        fresh_pairs = {(row["shot"], row["judge"]) for row in rows}
        kept = [item for item in listed.get("overrules") or []
                if not (str(item.get("by") or "").startswith(SECOND_MARK) and (item.get("shot"), item.get("judge")) in fresh_pairs)]
        write_json(path, dict(listed, overrules=kept + rows))
    after = budget.summary()
    names = {status: ["%s/%s" % (shots[index]["id"], key) for index, key in asked
                      if entries[shots[index]["id"]]["judges"][key]["second"]["status"] == status] for status in ("pass", "fail", "error")}
    usage = {name: after[name] - before[name] for name in ("calls", "input_tokens", "output_tokens")}
    return dict(usage, cost_usd=round(after["cost_usd"] - before["cost_usd"], 6), provider=opinion["provider"], model=opinion["model"],
                asked=len(asked), overruled=names["pass"], upheld=names["fail"], unanswered=names["error"])


def second_audit(job: Path, doc: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Every standing second opinion that was read from frame files as they lay, with the files an earlier render left.

    Before the frames were cut for every ask, a frame file an earlier ask had left in quality/sheets was read as it
    was, whatever had been rendered since; an answer without source dates from then. One of its files is stale when it
    was cut before the video the judge's verdict was given on and before the shot it shows was last rendered
    (<job>/render/<shot>.h264; a missing clip counts as rendered since). Each entry is {"shot", "judge", "status",
    "stale", "undated", "rowless"}: stale lists {"file", "cut", "rendered"}; undated is true when a file is gone or the
    shot's frames have moved, so the answer cannot be checked; rowless is true when the answer overruled the fail and
    its row is no longer in overrules.json, so the fail stands and is never asked again.
    """
    rows = (read_json(job / "quality" / "overrules.json", required=False) or {}).get("overrules") or []
    settings = load_settings(read_json(job / "story.json", required=False) or {})
    meta, shots = load_shots(job)
    videos = {"clean": job / "video.mp4", "captioned": job / "final.mp4"}
    opinion = settings["second_opinion"]
    entries = {entry["id"]: entry for entry in doc.get("shots") or []}
    found: List[Dict[str, Any]] = []
    for index, shot in enumerate(shots):
        for key in SHOT_JUDGES:
            record = ((entries.get(shot["id"]) or {}).get("judges") or {}).get(key)
            second = second_of(record)
            if not second or second.get("source"):
                continue
            spec = settings["judges"][key]
            tiles = second_tiles(spec, int(opinion.get("frames", 6)), index, shots, meta, videos)
            stamp = str(record.get("source") or "").rpartition("@")[2]
            judged = int(stamp) if stamp.isdigit() else float("inf")
            stale = []
            missing = [tile["frame"] for tile in tiles if not tile["role"]] != second.get("shown")
            for tile in tiles:
                image = second_frame(job, tile, spec, int(opinion.get("tile_height", 1280)))
                clip = job / "render" / (tile["shot"] + ".h264")
                rendered = clip.stat().st_mtime if clip.is_file() else float("inf")
                if not image.is_file():
                    missing = True
                elif image.stat().st_mtime < min(judged, rendered):
                    stale.append({"file": image.name, "cut": int(image.stat().st_mtime), "rendered": int(rendered) if clip.is_file() else None})
            row = [item for item in rows if (item.get("shot"), item.get("judge"), item.get("render"), item.get("answers"))
                   == (shot["id"], key, (record.get("render") or {}).get(shot["id"]), record.get("reason"))]
            found.append({"shot": shot["id"], "judge": key, "status": second["status"], "stale": stale, "undated": missing and not stale,
                          "rowless": second["status"] == "pass" and not row})
    return found


def invalidate_stale_seconds(job: Path, out: Optional[Path] = None, rows_only: bool = False, also: Sequence[str] = ()) -> Dict[str, Any]:
    """Set aside the second opinions that second_audit finds stale, so the next run asks again on the current render.

    The answer comes off the judge's record, its row comes out of <job>/quality/overrules.json when it overruled the
    fail, and its stale frame files move to <job>/quality/stale/<time>/ beside a copy of overrules.json, the report
    and QUALITY.md as they were. Nothing else in overrules.json is touched: not a reader's row, not a second opinion
    read from current frames. With rows_only, a stale answer that upheld the fail is left as it is. also names more
    answers to set aside, each as shot/judge: one that cannot be checked, or one whose row was taken out by hand.
    """
    job = Path(job)
    out = Path(out) if out else job / "quality.json"
    doc = read_json(out)
    stale = [item for item in second_audit(job, doc) if item["stale"] and (item["status"] == "pass" or not rows_only)]
    pairs = {(item["shot"], item["judge"]) for item in stale} | {tuple(name.split("/", 1)) for name in also}
    answers = {(entry["id"], key) for entry in doc.get("shots") or [] for key, record in entry["judges"].items() if record.get("second")}
    if pairs - answers:
        raise QualityError("no second opinion on the report for %s" % ", ".join("/".join(pair) for pair in sorted(pairs - answers)))
    result: Dict[str, Any] = {"asked_again": ["%s/%s" % pair for pair in sorted(pairs)], "rows_removed": [], "frames_moved": 0, "kept_in": ""}
    if not pairs:
        return result
    stamp = time.strftime("%Y%m%dT%H%M%S")
    keep = next(folder for folder in (job / "quality" / "stale" / (stamp + "-%d" % n if n else stamp) for n in range(1000)) if not folder.exists())
    keep.mkdir(parents=True)
    path = job / "quality" / "overrules.json"
    for file in (path, out, out.parent / ("QUALITY.md" if out.name == "quality.json" else out.stem + ".md")):
        if file.is_file():
            shutil.copy2(str(file), str(keep / file.name))
    answered = {}
    for entry in doc["shots"]:
        for key, record in entry["judges"].items():
            if (entry["id"], key) in pairs:
                answered[(entry["id"], key)] = ((record.get("render") or {}).get(entry["id"]), record.get("reason"))
                del record["second"]
    listed = read_json(path, required=False) or {}
    gone = [row for row in listed.get("overrules") or [] if str(row.get("by") or "").startswith(SECOND_MARK)
            and answered.get((row.get("shot"), row.get("judge"))) == (row.get("render"), row.get("answers"))]
    if gone:
        write_json(path, dict(listed, overrules=[row for row in listed["overrules"] if row not in gone]))
    names = sorted({file["file"] for item in stale for file in item["stale"]})
    for name in names:
        shutil.move(str(job / "quality" / "sheets" / name), str(keep / name))
    finish(job, doc, out, None, None, None)
    result.update(rows_removed=["%s/%s" % (row["shot"], row["judge"]) for row in gone], frames_moved=len(names), kept_in=_rel(job, keep))
    return result


def second_main(argv: List[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m pipeline.quality second-opinion",
                                     description="List the second opinions read from frames of an earlier render; with --invalidate-stale, set them aside.")
    parser.add_argument("--job", required=True, type=Path, help="job folder")
    parser.add_argument("--out", type=Path, help="report file (default <job>/quality.json)")
    parser.add_argument("--invalidate-stale", action="store_true",
                        help="take the stale answers off the report and their rows out of quality/overrules.json, and move their frame files "
                             "to quality/stale/<time>/ with a copy of both files, so the next run asks again")
    parser.add_argument("--rows-only", action="store_true", help="with --invalidate-stale: leave the stale answers that upheld a fail")
    parser.add_argument("--also", default="", metavar="SHOT/JUDGE,...",
                        help="with --invalidate-stale: set these answers aside as well, e.g. one that cannot be checked")
    args = parser.parse_args(argv)
    try:
        found = second_audit(args.job, read_json(args.out or args.job / "quality.json"))
        clock = lambda moment: time.strftime("%m-%d %H:%M", time.localtime(moment)) if moment else "no clip"
        stale = [item for item in found if item["stale"]]
        print("%s: %d second opinions given before the frames were cut for every ask still stand; %d were read from frames of an earlier render"
              % (args.job.name, len(found), len(stale)))
        for item in stale:
            cuts = sorted({(file["cut"], file["rendered"]) for file in item["stale"]})
            print("  %-16s %-9s %d frame files cut %s, shot rendered %s: %s" % (
                "%s/%s" % (item["shot"], item["judge"]), "overruled" if item["status"] == "pass" else "upheld", len(item["stale"]),
                clock(cuts[0][0]), clock(cuts[-1][1]), " ".join(file["file"] for file in item["stale"])))
        undated = ["%s/%s" % (item["shot"], item["judge"]) for item in found if item["undated"]]
        if undated:
            print("  cannot be checked, a frame file is gone or the shot's frames have moved: %s" % " ".join(undated))
        rowless = ["%s/%s" % (item["shot"], item["judge"]) for item in found if item["rowless"]]
        if rowless:
            print("  overruled, but the row is gone from overrules.json, so the fail stands and is not asked again: %s" % " ".join(rowless))
        if args.invalidate_stale:
            done = invalidate_stale_seconds(args.job, args.out, args.rows_only, [name for name in args.also.split(",") if name])
            print("set aside %d (%s); rows removed from overrules.json: %s; %d frame files moved; kept in %s" % (
                len(done["asked_again"]), " ".join(done["asked_again"]) or "none", " ".join(done["rows_removed"]) or "none",
                done["frames_moved"], done["kept_in"] or "nothing to keep"))
    except (QualityError, EditError) as exc:
        print("quality: %s" % exc, file=sys.stderr)
        return 1
    return 0


def standing(record: Optional[Dict[str, Any]]) -> bool:
    """A judge's fail that no written overrule has set aside, or a fail the reader holds whatever the judge said."""
    return bool(record) and bool(record.get("held") or (record.get("status") == "fail" and not record.get("overruled")))


def apply_overrules(job: Path, doc: Dict[str, Any], reading: Optional[Dict[str, Any]]) -> None:
    """Apply the reader's record in <job>/quality/overrules.json: judge fails overruled, and fails held that a judge passed.

    An overrule is {"shot", "judge", "render", "answers", "frames", "reason"}: the frames the reader looked at and what they
    show, the judge's reason it answers word for word, and the mark of the render it was read from. A row with "by" was
    written by someone other than the file's reader: the second opinion writes its own rows that way. A shot rendered
    again, or a judge that has spoken again, is read again. A fail from geometry or measurement and a fail the
    reader holds are never overruled.

    A hold is {"shot", "judge", "render", "frames", "reason"}: a defect the reader saw in those frames under that judge's
    concern. It fails the shot whatever the judge said, until the shot is rendered again; then it has to be read again.
    """
    for shot in doc["shots"]:
        for record in shot["judges"].values():
            record.pop("overruled", None)
            record.pop("held", None)
    doc.pop("overrules", None)
    listed = read_json(job / "quality" / "overrules.json", required=False)
    if not listed:
        return
    fps = float((read_json(job / "shots.json", required=False) or {}).get("fps") or 0)
    shots = {shot["id"]: shot for shot in doc["shots"]}
    held = (reading or {}).get("verdicts") or {}
    reader = listed.get("reader") or "a reader"
    applied: List[Dict[str, Any]] = []
    void: List[Dict[str, Any]] = []
    holds: List[Dict[str, Any]] = []

    def entry_of(item: Dict[str, Any], names: Sequence[str], needs: str) -> Tuple[Dict[str, Any], str, List[int]]:
        shot, key, frames = shots.get(str(item.get("shot"))), str(item.get("judge")), item.get("frames")
        numbered = isinstance(frames, list) and all(isinstance(frame, int) for frame in frames)
        written = all(str(item.get(name) or "").strip() for name in names)
        if shot is None or key not in SHOT_JUDGES or not written or not numbered or not frames:
            raise QualityError("%s: %r" % (needs, item))
        return shot, key, frames

    def inside(what: str, shot: Dict[str, Any], key: str, frames: List[int]) -> None:
        first, last = frame_range(shot, fps) if fps else (min(frames), max(frames))
        if min(frames) < first or max(frames) > last:
            raise QualityError("%s of %s/%s names frames outside the shot (%d to %d): %s" % (what, shot["id"], key, first, last, frames))

    for item in listed.get("holds") or []:
        shot, key, frames = entry_of(item, ("render", "reason"), "a hold needs a shot, a judge, a render mark, frame numbers and a reason")
        record = shot["judges"].get(key) or {}
        if (record.get("render") or {}).get(shot["id"]) != item["render"]:
            void.append({"shot": shot["id"], "judge": key, "why": "held on an earlier render; the shot has to be read again"})
            continue
        inside("hold", shot, key, frames)
        record["held"] = {"by": reader, "frames": frames, "reason": item["reason"]}
        holds.append({"shot": shot["id"], "judge": key, "judge_status": record.get("status"), "score": record.get("score"),
                      "judge_reason": record.get("reason", ""), "frames": frames, "reason": item["reason"]})
    for item in listed.get("overrules") or []:
        shot, key, frames = entry_of(item, ("render", "answers", "reason"),
                                     "an overrule needs a shot, a judge, a render mark, the judge's reason, frame numbers and a reason")
        record = shot["judges"].get(key) or {}
        why = ""
        if record.get("status") != "fail":
            why = "the judge does not fail it now"
        elif (record.get("geometry") or {}).get("status") == "fail" or any(d.get("key") == "measured_dark" for d in record.get("defects") or []):
            why = "a fail from geometry or measurement is not overruled"
        elif (record.get("render") or {}).get(shot["id"]) != item["render"]:
            why = "the shot was rendered again after it was read"
        elif record.get("reason") != item["answers"]:
            why = "the judge has given a new verdict since it was read"
        elif (held.get(shot["id"]) or {}).get(key) == "fail" or record.get("held"):
            why = "the reader holds this fail"
        if why:
            void.append({"shot": shot["id"], "judge": key, "why": why})
            continue
        inside("overrule", shot, key, frames)
        by = str(item.get("by") or reader)
        record["overruled"] = {"by": by, "frames": frames, "reason": item["reason"]}
        applied.append({"shot": shot["id"], "judge": key, "score": record.get("score"), "defects": [d["key"] for d in record.get("defects") or []],
                        "judge_reason": record.get("reason", ""), "frames": frames, "reason": item["reason"], "by": by})
    doc["overrules"] = {"reader": reader, "applied": applied, "void": void, "held": holds}


def shot_status(entry: Dict[str, Any], judges: Sequence[str]) -> None:
    failed = [k for k in SHOT_JUDGES if standing(entry["judges"].get(k))]
    entry["overruled"] = [k for k in SHOT_JUDGES if (entry["judges"].get(k) or {}).get("overruled")]
    entry["held"] = [k for k in SHOT_JUDGES if (entry["judges"].get(k) or {}).get("held")]
    missing = [k for k in judges if k in SHOT_JUDGES and (entry["judges"].get(k) or {}).get("status") not in ("pass", "fail")]
    entry["failed"] = failed
    entry["unjudged"] = missing
    entry["status"] = "fail" if failed else ("incomplete" if missing else "pass")


def summarise(doc: Dict[str, Any]) -> Dict[str, Any]:
    shots = doc["shots"]
    per_judge = {}
    for key in SHOT_JUDGES:
        records = [(s["id"], s["judges"].get(key) or {}) for s in shots]
        scores = [r["score"] for _, r in records if isinstance(r.get("score"), (int, float))]
        per_judge[key] = {"fail": sum(1 for _, r in records if standing(r)),
                          "overruled": [shot_id for shot_id, r in records if r.get("overruled")],
                          "held": [shot_id for shot_id, r in records if r.get("held")],
                          "pass": sum(1 for _, r in records if r.get("status") == "pass" and not r.get("held")),
                          "unjudged": sum(1 for _, r in records if r.get("status") not in ("pass", "fail")),
                          "mean_score": round(sum(scores) / len(scores), 2) if scores else None,
                          "failing": [shot_id for shot_id, r in records if standing(r)],
                          "geometry_only": [shot_id for shot_id, r in records
                                            if r.get("status") == "fail" and r.get("picture_status", "fail") != "fail"]}
    stale = {shot["id"]: [key for key in SHOT_JUDGES if (shot["judges"].get(key) or {}).get("status") == "stale"] for shot in shots}
    sources: Dict[str, int] = {}
    for shot in shots:
        source = ((shot["judges"].get("posture") or {}).get("geometry") or {}).get("source")
        if source:
            sources[source] = sources.get(source, 0) + 1
    by_set: Dict[str, List[str]] = {}
    for shot in shots:
        if shot["status"] == "fail":
            by_set.setdefault(shot["set"], []).append(shot["id"])
    frames = set()
    for shot in shots:
        for record in shot["judges"].values():
            frames.update((str(record.get("source")), frame) for frame in record.get("frames") or [])
    def weakness(shot: Dict[str, Any]) -> Tuple[int, float]:
        scores = [r["score"] for r in shot["judges"].values() if isinstance(r.get("score"), (int, float))]
        return -len(shot.get("failed") or []), sum(scores) / len(scores) if scores else 10.0

    weakest = [{"shot": s["id"], "failed": s["failed"]} for s in sorted(shots, key=weakness)[:8] if s.get("failed")]
    voted = [("%s/%s" % (s["id"], key), s["judges"][key]["status"]) for s in shots for key in SHOT_JUDGES if (s["judges"].get(key) or {}).get("votes")]
    seconds = [("%s/%s" % (s["id"], key), second_of(s["judges"].get(key))) for s in shots for key in SHOT_JUDGES]
    return {"shots": len(shots), "pass": sum(1 for s in shots if s["status"] == "pass"), "weakest": weakest,
            "fail": sum(1 for s in shots if s["status"] == "fail"),
            "incomplete": sum(1 for s in shots if s["status"] == "incomplete"),
            "pass_by_overrule": sum(1 for s in shots if s["status"] == "pass" and s.get("overruled")),
            "fail_by_hold": sum(1 for s in shots if s["status"] == "fail" and s.get("failed") and set(s["failed"]) <= set(s.get("held") or [])),
            "judges": per_judge, "failing_by_set": by_set, "frames_sampled": len(frames), "geometry_sources": sources,
            "stale": {shot_id: keys for shot_id, keys in stale.items() if keys},
            "voted": {"kept": [name for name, status in voted if status == "fail"], "cleared": [name for name, status in voted if status == "pass"]},
            "second_opinion": {"by": sorted({second["by"] for _, second in seconds if second}),
                               "upheld": [name for name, second in seconds if second and second["status"] == "fail"],
                               "overruled": [name for name, second in seconds if second and second["status"] == "pass"]},
            "provider": doc["config"]["provider"], "model": doc["config"]["model"], "spend": doc.get("usage") or {}}


def verdict_pairs(doc: Dict[str, Any]) -> Dict[Tuple[str, str], str]:
    """What each judge said of the picture; a reader of the sheets is compared with that, not with merged geometry."""
    pairs = {(s["id"], k): r.get("picture_status", r.get("status")) for s in doc.get("shots", []) for k, r in s["judges"].items()}
    return {pair: said for pair, said in pairs.items() if said in ("pass", "fail")}


def agreement(doc: Dict[str, Any], human: Dict[str, Any]) -> Dict[str, Any]:
    """How often the judges match a person's verdicts ({"verdicts": {shot: {judge: "pass" or "fail"}}})."""
    machine = verdict_pairs(doc)
    pairs = agree = 0
    false_pass: List[str] = []
    false_fail: List[str] = []
    per_judge: Dict[str, List[int]] = {}
    for shot_id, judges in (human.get("verdicts") or {}).items():
        for key, said in judges.items():
            got = machine.get((shot_id, key))
            if got is None or said not in ("pass", "fail"):
                continue
            pairs += 1
            tally = per_judge.setdefault(key, [0, 0])
            tally[1] += 1
            if got == said:
                agree += 1
                tally[0] += 1
            elif got == "pass":
                false_pass.append("%s/%s" % (shot_id, key))
            else:
                false_fail.append("%s/%s" % (shot_id, key))
    return {"reader": human.get("reader", ""), "shots": len(human.get("verdicts") or {}), "pairs": pairs, "agree": agree,
            "rate": round(agree / pairs, 3) if pairs else None, "false_pass": false_pass, "false_fail": false_fail,
            "per_judge": {k: {"agree": v[0], "pairs": v[1]} for k, v in per_judge.items()}}


def compare(before: Dict[str, Any], after: Dict[str, Any]) -> Dict[str, Any]:
    """Per judge, which shots failed before and after, and which were fixed, newly failing or still failing.

    A shot whose verdict now is missing or stale is not counted as fixed.
    """
    order = [s["id"] for s in after.get("shots", [])] + [s["id"] for s in before.get("shots", [])]
    table = {}
    for key in SHOT_JUDGES + ("any",):
        sides = []
        for doc in (before, after):
            if key == "any":
                sides.append({s["id"] for s in doc.get("shots", []) if s.get("status") == "fail"})
            else:
                sides.append({s["id"] for s in doc.get("shots", []) if standing(s["judges"].get(key))})
        open_now = {s["id"] for s in after.get("shots", []) if (s.get("status") == "incomplete" if key == "any" else
                                                                (s["judges"].get(key) or {}).get("status") not in ("pass", "fail"))}
        table[key] = {"before": len(sides[0]), "after": len(sides[1]), "fixed": sorted(sides[0] - sides[1] - open_now, key=order.index),
                      "new": sorted(sides[1] - sides[0], key=order.index), "still": sorted(sides[0] & sides[1], key=order.index)}
    return table


def markdown(doc: Dict[str, Any]) -> str:
    summary = doc["summary"]
    spend = summary["spend"]
    here = "$%.4f over %d calls (%d input and %d output tokens, measured)" % (spend.get("cost_usd", 0.0), spend.get("calls", 0),
                                                                              spend.get("input_tokens", 0), spend.get("output_tokens", 0))
    if spend.get("job_runs"):
        spent = "Spend on this job $%.4f over %d calls in %d runs, the total of @@quality/ledger.json@@; ceiling $%.2f." % (
            spend.get("job_total_usd", 0.0), spend.get("job_calls", 0), spend["job_runs"], spend.get("ceiling_usd", 0.0))
        if abs(spend.get("job_total_usd", 0.0) - spend.get("cost_usd", 0.0)) >= 0.00005:
            spent += (" Of that, %s went on the runs listed in this report; the rest went on runs written to another report file "
                      "or dropped from this one's list." % here)
    else:
        spent = "Spend %s; ceiling $%.2f." % (here, spend.get("ceiling_usd", 0.0))
    out = ["# Quality report: %s" % doc.get("job", ""), "",
           "Video @@%s@@, captioned @@%s@@. %d shots: %d pass, %d fail, %d incomplete. Model %s (%s). %d frames sampled. %s"
           % (doc.get("video", ""), doc.get("final", ""), summary["shots"], summary["pass"], summary["fail"], summary["incomplete"],
              summary["model"], summary["provider"], summary["frames_sampled"], spent), "",
           "A shot fails when any judge fails it, unless a reader has read that fail from the frames and overruled it in writing "
           "(see Overruled fails), and when the reader holds a fail on it that the judges did not give (see Fails held by the reader). "
           "Sheets the judges saw are under @@quality/sheets/@@.", "",
           "## Fails per judge", "", "| judge | fail | of them held by the reader | overruled | pass | unjudged | mean score | failing shots |",
           "|---|---|---|---|---|---|---|---|"]
    for key in SHOT_JUDGES:
        row = summary["judges"][key]
        out.append("| %s | %d | %d | %d | %d | %d | %s | %s |" % (key, row["fail"], len(row.get("held") or []), len(row["overruled"]), row["pass"],
                                                           row["unjudged"], "-" if row["mean_score"] is None else "%.1f" % row["mean_score"],
                                                           " ".join(row["failing"])))
    alone = ["%s: %s" % (key, " ".join(summary["judges"][key]["geometry_only"])) for key in SHOT_JUDGES
             if summary["judges"][key].get("geometry_only")]
    if summary.get("geometry_sources"):
        out += ["", "Geometry merged from %s. Failing on geometry alone, where the picture judge passed or did not run: %s.%s"
                % (", ".join("@@%s@@ (%d shots)" % item for item in summary["geometry_sources"].items()), "; ".join(alone) or "none",
                   " Not merged, because the file marks them stale: %s." % " ".join(doc["geometry_stale"]) if doc.get("geometry_stale") else "")]
    if summary.get("stale"):
        out += ["", "Set aside, because the shot was rendered again after these verdicts were given (@@--changed@@ judges them again): %s."
                % "; ".join("%s (%s)" % (shot_id, ", ".join(keys)) for shot_id, keys in summary["stale"].items())]
    voted = summary.get("voted") or {}
    if voted.get("kept") or voted.get("cleared"):
        out += ["", "Fails close to the threshold, or alone on their shot, were asked again and settled by the majority of the votes: "
                "%d stayed fails (%s); %d became passes (%s)." % (len(voted["kept"]), " ".join(voted["kept"]) or "none",
                                                                len(voted["cleared"]), " ".join(voted["cleared"]) or "none")]
    asked = summary.get("second_opinion") or {}
    if asked.get("upheld") or asked.get("overruled"):
        out += ["", "Fails still disputed after the votes (close to the threshold, or alone on their shot) were put to a %s on more frames "
                "of the shot: %d upheld, which stand (%s); %d overruled in writing (%s), listed under Overruled fails."
                % (" and a ".join(asked["by"]), len(asked["upheld"]), " ".join(asked["upheld"]) or "none",
                   len(asked["overruled"]), " ".join(asked["overruled"]) or "none")]
    video = doc.get("video_judge")
    if video:
        out += ["", "## Whole video", ""]
        if video.get("scores"):
            out.append("%s. Scores: %s (threshold %s). %s" % (video["status"].upper(), ", ".join("%s %s" % (k, v) for k, v in video["scores"].items()),
                                                          video.get("threshold"), video.get("reason", "")))
            out += ["", "Weakest shots named by the whole-video judge:"] + ["- %s: %s" % (w["shot"], w["reason"]) for w in video.get("weakest", [])]
        else:
            out.append(video.get("reason", ""))
    out += ["", "Weakest shots by number of failed judges, then mean score: %s."
            % ", ".join("%s (%s)" % (w["shot"], ", ".join(w["failed"])) for w in summary.get("weakest", [])),
            "", "## Failing shots by set", ""]
    shots = {s["id"]: s for s in doc["shots"]}
    for name, ids in summary["failing_by_set"].items():
        out += ["### %s (%d)" % (name, len(ids)), ""]
        for shot_id in ids:
            shot = shots[shot_id]
            out.append("- **%s** (%.1f-%.1f s) \"%s\"" % (shot_id, shot["start"], shot["end"], shot["line"] or "silent"))
            for key in shot["failed"]:
                record = shot["judges"][key]
                if record.get("held") and not (record.get("status") == "fail" and not record.get("overruled")):
                    out.append("  - %s, held by the reader (frames %s): %s" % (key, " ".join(str(f) for f in record["held"]["frames"]),
                                                                             record["held"]["reason"]))
                    continue
                score = "" if record.get("score") is None else " %.0f/10" % record["score"]
                keys = ", ".join(d["key"] for d in record.get("defects") or [])
                if record.get("votes"):
                    score += ", %d of %d votes" % (sum(1 for v in record["votes"] if v["status"] == "fail"), len(record["votes"]))
                out.append("  - %s%s%s: %s%s" % (key, score, " [%s]" % keys if keys else "", record.get("reason", ""),
                                                " (@@%s@@)" % record["sheet"] if record.get("sheet") else ""))
                if (second_of(record) or {}).get("status") == "fail":
                    out.append("    - upheld by the %s%s: %s" % (record["second"]["by"], " (frames %s)" % " ".join(
                        str(f) for f in record["second"]["frames"]) if record["second"]["frames"] else "", record["second"]["reason"]))
        out.append("")
    overrules = doc.get("overrules") or {}
    if overrules.get("held"):
        out += ["## Fails held by the reader", "",
                "Read from the frames by %s. Each row fails its shot whatever the judge said, until the shot is rendered again and "
                "read again. Shots that fail on these alone: %d." % (overrules.get("reader") or "a reader", summary.get("fail_by_hold", 0)), "",
                "| shot | judge | what the judge said | what the reader saw | frames read |", "|---|---|---|---|---|"]
        for row in overrules["held"]:
            said = "%s%s: %s" % (row.get("judge_status") or "no verdict", "" if row.get("score") is None else " %.0f/10" % row["score"],
                                 row.get("judge_reason", ""))
            cells = [row["shot"], row["judge"], said, row["reason"], " ".join(str(frame) for frame in row["frames"])]
            out.append("| %s |" % " | ".join(" ".join(str(cell).replace("|", "/").split()) for cell in cells))
        out.append("")
    if overrules.get("applied") or overrules.get("void"):
        readers = sorted({row.get("by") or overrules.get("reader") or "a reader" for row in overrules.get("applied") or []},
                         key=lambda reader: (reader.startswith(SECOND_MARK), reader))
        out += ["## Overruled fails", "",
                "Read from the frames by %s. Each row is a judge's fail that no longer fails its shot, with the judge's reason and the "
                "reader's beside it. Shots that pass because of them: %d. Disagree with a row and that fail stands again.%s"
                % (" and ".join("a " + reader if reader.startswith(SECOND_MARK) else reader for reader in readers)
                   or overrules.get("reader") or "a reader", summary["pass_by_overrule"],
                   " A row read by a second opinion was written by that model from the frames it was shown, not by a person."
                   if any(reader.startswith(SECOND_MARK) for reader in readers) else ""), ""]
        if overrules.get("applied"):
            out += ["| shot | judge | the judge's reason | the reader's reason | frames read | read by |", "|---|---|---|---|---|---|"]
            for row in overrules["applied"]:
                cells = [row["shot"], "%s%s%s" % (row["judge"], "" if row.get("score") is None else " %.0f/10" % row["score"],
                                                  " [%s]" % ", ".join(row["defects"]) if row.get("defects") else ""),
                         row["judge_reason"], row["reason"], " ".join(str(frame) for frame in row["frames"]),
                         row.get("by") or overrules.get("reader") or "a reader"]
                out.append("| %s |" % " | ".join(" ".join(str(cell).replace("|", "/").split()) for cell in cells))
        if overrules.get("void"):
            out += ["", "Not applied: %s." % "; ".join("%s/%s (%s)" % (row["shot"], row["judge"], row["why"]) for row in overrules["void"])]
        out.append("")
    incomplete = [s for s in doc["shots"] if s["status"] == "incomplete"]
    if incomplete:
        out += ["## Not fully judged", ""] + ["- %s: %s" % (s["id"], ", ".join(s["unjudged"])) for s in incomplete] + [""]
    calibration = doc.get("calibration")
    if calibration:
        out += ["## Agreement with a person's reading", ""]
        for label in ("before", "after"):
            part = calibration.get(label)
            if part and part.get("pairs"):
                out.append("- %s: %d of %d verdicts agree (%.0f%%) over %d shots read by %s; judge passed what the reader failed: %s; "
                           "judge failed what the reader passed: %s" % (label, part["agree"], part["pairs"], part["rate"] * 100, part["shots"],
                                                                      part["reader"] or "a person", " ".join(part["false_pass"]) or "none",
                                                                      " ".join(part["false_fail"]) or "none"))
        for note in calibration.get("notes") or []:
            out.append("- %s" % note)
        out.append("")
    table = doc.get("comparison")
    if table:
        out += ["## Before and after (%s against this report)" % doc.get("compared_with", "earlier report"), "",
                "| judge | failed before | fail now | fixed | new fails | still failing |", "|---|---|---|---|---|---|"]
        for key in SHOT_JUDGES + ("any",):
            row = table[key]
            out.append("| %s | %d | %d | %s | %s | %s |" % (key, row["before"], row["after"], " ".join(row["fixed"]) or "-",
                                                         " ".join(row["new"]) or "-", " ".join(row["still"]) or "-"))
        out.append("")
    return "\n".join(out).replace("@@", chr(96)) + "\n"


def finish(job: Path, doc: Dict[str, Any], out: Path, human: Optional[Path], baseline: Optional[Path], against: Optional[Path]) -> None:
    """Recompute statuses and the summary, attach calibration and comparison, and write the JSON and Markdown reports."""
    reading = read_json(human) if human is not None else None
    apply_overrules(job, doc, reading)
    paid = (read_json(job / "quality" / "ledger.json", required=False) or {}).get("runs") or []
    if paid:
        doc["usage"] = dict(doc.get("usage") or {}, job_total_usd=round(sum(float(r.get("cost_usd", 0.0)) for r in paid), 6),
                            job_calls=sum(int(r.get("calls", 0)) for r in paid), job_runs=len(paid))
    for entry in doc["shots"]:
        shot_status(entry, doc["config"]["judges"])
    doc["summary"] = summarise(doc)
    if reading is not None:
        calibration = {"after": agreement(doc, reading), "notes": reading.get("notes") or []}
        if baseline is not None:
            calibration["before"] = agreement(read_json(baseline), reading)
        doc["calibration"] = calibration
    if against is not None:
        doc["comparison"] = compare(read_json(against), doc)
        doc["compared_with"] = against.name
    write_json(out, doc)
    name = "QUALITY.md" if out.name == "quality.json" else out.stem + ".md"
    (out.parent / name).write_text(markdown(doc), encoding="utf-8")


def run_quality(job: Path, video: Optional[Path] = None, final: Optional[Path] = None, shots: Optional[Sequence[str]] = None,
                judges: Optional[Sequence[str]] = None, overrides: Optional[Dict[str, Any]] = None, out: Optional[Path] = None,
                human: Optional[Path] = None, baseline: Optional[Path] = None, against: Optional[Path] = None,
                report_only: bool = False, posture: Optional[Path] = None, changed: bool = False,
                confirm: bool = False, second_only: bool = False) -> Dict[str, Any]:
    """Judge the rendered video of a job (or the listed shots and judges) and write the reports.

    With changed, only the verdicts that are missing, failed to answer or were set aside as stale are judged again.
    Borderline fails among the verdicts judged in the run are put to more votes; confirm does what changed does
    and also puts every borderline fail already in the report to the vote. When a second-opinion model is set, every
    disputed fail in the report that it has not answered is put to it after the votes; second_only does only that,
    on the report as it stands, and runs no judge.
    """
    changed = changed or confirm
    job = Path(job)
    out = Path(out) if out else job / "quality.json"
    existing = read_json(out, required=False) or {}
    geometry_path = Path(posture) if posture else job / "posture.json"
    geometry = read_json(geometry_path, required=posture is not None)
    described = (geometry or {}).get("describes")
    geometry_source = "%s@%d%s" % (geometry_path.name, int(geometry_path.stat().st_mtime),
                                   " (%s)" % described["label"] if isinstance(described, dict) and described.get("label") else "") if geometry else ""
    story = read_json(job / "story.json", required=False) or {}
    settings = load_settings(story, overrides)
    kinds = {key: str(spec.get("video", "clean")) for key, spec in settings["judges"].items()}
    videos = {"clean": Path(video) if video else job / "video.mp4", "captioned": Path(final) if final else job / "final.mp4"}
    if report_only:
        if not existing.get("shots"):
            raise QualityError("%s has no results to report" % out)
        if posture:
            existing["geometry_stale"] = merge_geometry({s["id"]: s for s in existing["shots"] if shots is None or s["id"] in shots},
                                                        geometry, geometry_source)
        if (job / "shots.json").is_file():
            listed_meta, listed = load_shots(job)
            set_aside(existing, current_renders(videos, listed, listed_meta)[0], settings["judges"], listed)
        finish(job, existing, out, human, baseline, against)
        return existing
    if settings["provider"] != "manual" and not settings["model"]:
        raise QualityError("no model set; pass --model (python -m pipeline.judge models --provider %s lists them)" % settings["provider"])
    opinion = settings.get("second_opinion") or {}
    if second_only and not opinion.get("model"):
        raise QualityError("--second-only needs a second-opinion model; pass --second-provider and --second-model")
    if opinion.get("model") and (opinion.get("provider"), opinion["model"]) == (settings["provider"], settings["model"]):
        raise QualityError("the second opinion must come from another model than the judges (%s)" % settings["model"])
    if second_only and not existing.get("shots"):
        raise QualityError("%s has no results to put to a second opinion" % out)
    meta, all_shots = load_shots(job)
    known = [s["id"] for s in all_shots]
    every = SHOT_JUDGES + (VIDEO_JUDGE,)
    wanted_judges = list(judges) if judges else list(SHOT_JUDGES) + ([VIDEO_JUDGE] if shots is None else [])
    if second_only:
        wanted_judges = []
    unknown = [k for k in wanted_judges if k not in every]
    if unknown:
        raise QualityError("unknown judges: %s" % ", ".join(unknown))
    if shots is not None:
        missing = [s for s in shots if s not in known]
        if missing:
            raise QualityError("unknown shot ids: %s" % ", ".join(missing))
    if changed and shots is not None:
        raise QualityError("--changed picks the shots itself; leave --shots out")
    if not videos["clean"].is_file():
        raise QualityError("missing %s" % videos["clean"])
    current, decoded = current_renders(videos, all_shots, meta)
    set_aside(existing, current, settings["judges"], all_shots)
    stamps = {kind: "%s@%d" % (path.name, int(path.stat().st_mtime)) if path.is_file() else "" for kind, path in videos.items()}
    selected = set(shots) if shots is not None else set(known)
    work: List[Tuple[int, str]] = []
    for index, shot in enumerate(all_shots):
        for key in wanted_judges:
            if key not in SHOT_JUDGES:
                continue
            follows = key == "continuity" and index > 0 and all_shots[index - 1]["id"] in selected
            if shot["id"] in selected or follows:
                work.append((index, key))
    if changed:
        old = {s["id"]: s.get("judges") or {} for s in existing.get("shots") or [] if isinstance(s, dict)}
        work = [(index, key) for index, shot in enumerate(all_shots) for key in wanted_judges
                if key in SHOT_JUDGES and (old.get(shot["id"], {}).get(key) or {}).get("status") not in ("pass", "fail")]
        selected = {all_shots[index]["id"] for index, _ in work}
    merged = {all_shots[index]["id"] for index, key in work if key in ("posture", "clipping", "expression")}
    sheets_dir = job / "quality" / "sheets"
    ledger_path = job / "quality" / "ledger.json"
    ledger = read_json(ledger_path, required=False) or {"runs": []}
    prior = sum(float(r.get("cost_usd", 0.0)) for r in ledger["runs"])
    budget = SharedBudget(float(settings["ceiling_usd"]), float(settings["reserve_usd"]), prior)
    workers = max(1, int(settings.get("workers", 8)))
    measures: Dict[str, Optional[Dict[str, Any]]] = {}
    if any(settings["judges"][key].get("measures") for key in wanted_judges if key in SHOT_JUDGES) and (work or confirm):
        frames = decoded["clean"]
        for shot in all_shots:
            measures[shot["id"]] = shot_measures(frames, *frame_range(shot, float(meta["fps"])))
    plans: Dict[Tuple[int, str], Dict[str, Any]] = {}
    unique: Dict[str, Dict[str, Any]] = {}

    def prepare(items: Sequence[Tuple[int, str]]) -> List[Dict[str, Any]]:
        """Plan the sheets of the given verdicts; returns the sheets that still have to be cut."""
        fresh = []
        for index, key in items:
            if (index, key) in plans:
                continue
            plan = plan_sheet(settings["judges"][key], index, all_shots, meta, videos)
            plan["source"] = stamps[str(settings["judges"][key].get("video", "clean"))]
            plans[(index, key)] = plan
            if settings["judges"][key].get("detail"):
                plan["detail"] = plan_sheet(dict(settings["judges"][key], neighbours=False, columns=None, **settings["judges"][key]["detail"]),
                                            index, all_shots, meta, videos)
            for sheet in [plan] + ([plan["detail"]] if plan.get("detail") else []):
                if sheet["name"] not in unique:
                    unique[sheet["name"]] = sheet
                    fresh.append(sheet)
        return fresh

    def cut(plan: Dict[str, Any]) -> None:
        target = sheets_dir / plan["name"]
        try:
            if not Path(plan["tiles"][0]["video"]).is_file():
                raise QualityError("missing %s" % plan["tiles"][0]["video"])
            build_sheet(plan["tiles"], target, plan["height"], plan["columns"])
        except (QualityError, EditError) as exc:
            plan["error"] = str(exc)[:200]
            if target.is_file():
                target.unlink()

    def judge(item: Tuple[int, str], vote: int = 0) -> Tuple[int, str, Dict[str, Any]]:
        index, key = item
        plan = plans[item]
        plan.setdefault("error", unique[plan["name"]].get("error") or unique[plan.get("detail", plan)["name"]].get("error"))
        sheet = sheets_dir / plan["name"]
        entry = judge_shot(key, settings, story, index, all_shots, plan, sheet, _rel(job, sheet), measures.get(all_shots[index]["id"]),
                           budget, job / "quality" / "manual", vote)
        return index, key, entry

    started = time.time()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(cut, prepare(work)))
        results = list(pool.map(judge, work))
    entries: Dict[str, Dict[str, Any]] = {}
    for old in existing.get("shots") or []:
        if isinstance(old, dict) and old.get("id") in known:
            entries[old["id"]] = old
    for shot in all_shots:
        entry = entries.setdefault(shot["id"], {"id": shot["id"], "judges": {}})
        entry.update({"set": shot["set"], "start": shot["start"], "end": shot["end"], "line": shot["line"]})
        if shot["id"] in measures:
            entry["measures"] = measures[shot["id"]]
    registry = dict(existing.get("renders") or {})

    def remember(kind: str, shot_ids: Sequence[str]) -> Dict[str, str]:
        marks = {}
        for shot_id in shot_ids:
            signature = (current.get(kind) or {}).get(shot_id)
            if signature is not None:
                marks[shot_id] = hashlib.sha1(signature).hexdigest()[:12]
                registry[marks[shot_id]] = signature.hex()
        return marks

    for index, key, record in results:
        record["render"] = remember(kinds[key], sorted({tile["shot"] for tile in plans[(index, key)]["tiles"]}))
        entries[all_shots[index]["id"]]["judges"][key] = record
    stale = [shot_id for shot_id in existing.get("geometry_stale", []) if geometry and shot_id not in merged]
    if geometry:
        stale += merge_geometry({shot_id: entry for shot_id, entry in entries.items() if shot_id in merged}, geometry, geometry_source)
    voting = settings.get("confirm") or {}
    ballots = int(voting.get("votes", 3))
    asked: List[Tuple[int, str]] = []

    def again(item: Tuple[int, str]) -> List[Dict[str, Any]]:
        extra: List[Dict[str, Any]] = []
        while len(extra) < ballots - 1 and (not extra or extra[-1].get("status") in ("pass", "fail")):
            extra.append(judge(item, len(extra) + 1)[2])
        return extra

    while ballots > 1:
        pending = [(index, key) for index, shot in enumerate(all_shots) for key in wanted_judges
                   if key in SHOT_JUDGES and (index, key) not in asked and (confirm or (index, key) in work)
                   and borderline(entries[shot["id"]], key, settings["judges"][key], float(voting.get("margin", 1)))]
        if not pending:
            break
        asked += pending
        with ThreadPoolExecutor(max_workers=workers) as pool:
            list(pool.map(cut, prepare(pending)))
            more = list(pool.map(again, pending))
        for (index, key), extra in zip(pending, more):
            settle_votes(entries[all_shots[index]["id"]]["judges"][key], extra)
    second = second_opinions(job, settings, story, meta, all_shots, videos, entries, budget,
                             read_json(human) if human is not None else None) if opinion.get("model") else None
    doc = dict(existing)
    if VIDEO_JUDGE in wanted_judges and not (changed and (existing.get("video_judge") or {}).get("status") in ("pass", "fail")):
        doc["video_judge"] = judge_video(settings, story, all_shots, meta, videos["clean"], sheets_dir, job, budget)
        doc["video_judge"]["render"] = remember("clean", known)
    used = {mark for entry in entries.values() for record in entry["judges"].values() for mark in (record.get("render") or {}).values()}
    used |= set(((doc.get("video_judge") or {}).get("render") or {}).values())
    usage = budget.summary()
    usage["seconds"] = round(time.time() - started, 1)
    record = dict(usage, at=time.strftime("%Y-%m-%dT%H:%M:%S"), out=out.name, provider=settings["provider"], model=settings["model"],
                  shots=0 if second_only else len(selected), judges=wanted_judges, video=stamps["clean"], voted=len(asked))
    if second is not None:
        record["second"] = second
    ledger["runs"].append(record)
    write_json(ledger_path, ledger)
    runs = list(existing.get("runs") or []) + [record]
    total: Dict[str, Any] = {name: sum(r.get(name, 0) for r in runs) for name in ("calls", "input_tokens", "output_tokens")}
    total.update(cost_usd=round(sum(r.get("cost_usd", 0.0) for r in runs), 6), ceiling_usd=budget.ceiling_usd,
                 job_total_usd=round(prior + budget.cost_usd, 6), stopped_by_ceiling=budget.stopped_by_ceiling)
    judged = sorted(set((existing.get("config") or {}).get("judges") or []) | set(wanted_judges), key=every.index)
    doc.update({"version": 1, "job": job.name, "video": stamps["clean"], "final": stamps["captioned"],
                "config": {"provider": settings["provider"], "model": settings["model"], "judges": judged, "workers": workers,
                           "prices": settings["prices"], "rubric": settings["judges"], "video": settings[VIDEO_JUDGE]},
                "shots": [entries[i] for i in known], "runs": runs, "usage": total,
                "renders": {mark: value for mark, value in registry.items() if mark in used},
                "geometry_stale": stale if geometry else existing.get("geometry_stale", [])})
    finish(job, doc, out, human, baseline, against)
    return doc


def main(argv: Optional[List[str]] = None) -> int:
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv[:1] == ["second-opinion"]:
        return second_main(argv[1:])
    parser = argparse.ArgumentParser(prog="python -m pipeline.quality", description=__doc__.splitlines()[0])
    parser.add_argument("--job", required=True, type=Path, help="job folder")
    parser.add_argument("--video", type=Path, help="rendered video without captions (default <job>/video.mp4)")
    parser.add_argument("--final", type=Path, help="captioned video for the framing judge (default <job>/final.mp4)")
    parser.add_argument("--shots", help="comma-separated shot ids; results merge into the existing report")
    parser.add_argument("--judges", help="comma-separated judges: %s, %s" % (", ".join(SHOT_JUDGES), VIDEO_JUDGE))
    parser.add_argument("--provider", choices=["gemini", "anthropic", "manual"])
    parser.add_argument("--model")
    parser.add_argument("--ceiling", type=float, help="spend ceiling in USD across every run on this job")
    parser.add_argument("--workers", type=int)
    parser.add_argument("--set", action="append", default=[], dest="sets", metavar="KEY=VALUE", help="override a setting, e.g. posture.frames=4")
    parser.add_argument("--out", type=Path, help="report file (default <job>/quality.json)")
    parser.add_argument("--posture", type=Path, help="geometric results to merge (default <job>/posture.json when present)")
    parser.add_argument("--human", type=Path, help="a person's verdicts to measure agreement against")
    parser.add_argument("--baseline", type=Path, help="an earlier report to measure the same verdicts against (agreement before)")
    parser.add_argument("--compare", type=Path, help="an earlier report for the before-and-after table")
    parser.add_argument("--report-only", action="store_true", help="rewrite the reports from the existing results without judging")
    parser.add_argument("--changed", action="store_true",
                        help="judge only what is missing or was set aside because its shot was rendered again; "
                             "the whole-video judge runs again (one call) when any shot or the shot list changed")
    parser.add_argument("--confirm", action="store_true",
                        help="as --changed, and also put every borderline fail already in the report to three votes")
    parser.add_argument("--second-provider", choices=["gemini", "anthropic", "manual"], help="provider of the second-opinion model")
    parser.add_argument("--second-model", help="model that gives a second opinion on disputed fails; another one than --model")
    parser.add_argument("--second-only", action="store_true",
                        help="run no judge: put the disputed fails already in the report to the second opinion")
    args = parser.parse_args(argv)
    try:
        overrides = parse_sets(args.sets)
        for name, value in (("provider", args.provider), ("model", args.model), ("ceiling_usd", args.ceiling), ("workers", args.workers)):
            if value is not None:
                overrides[name] = value
        for name, value in (("provider", args.second_provider), ("model", args.second_model)):
            if value is not None:
                overrides.setdefault("second_opinion", {})[name] = value
        doc = run_quality(args.job, args.video, args.final, args.shots.split(",") if args.shots else None,
                          args.judges.split(",") if args.judges else None, overrides, args.out, args.human, args.baseline,
                          args.compare, args.report_only, args.posture, args.changed, args.confirm, args.second_only)
    except (QualityError, EditError, vision.VisionError) as exc:
        print("quality: %s" % exc, file=sys.stderr)
        return 1
    summary = doc["summary"]
    print("%d shots: %d pass, %d fail, %d incomplete" % (summary["shots"], summary["pass"], summary["fail"], summary["incomplete"]))
    for key in SHOT_JUDGES:
        row = summary["judges"][key]
        print("%-11s fail %2d  pass %2d  unjudged %2d  %s" % (key, row["fail"], row["pass"], row["unjudged"], " ".join(row["failing"])))
    voted = summary["voted"]
    if voted["kept"] or voted["cleared"]:
        print("put to the vote: %d stayed fails (%s), %d became passes (%s)" % (len(voted["kept"]), " ".join(voted["kept"]), len(voted["cleared"]),
                                                                           " ".join(voted["cleared"])))
    asked = summary["second_opinion"]
    if asked["upheld"] or asked["overruled"]:
        print("second opinion: %d upheld (%s), %d overruled (%s)" % (len(asked["upheld"]), " ".join(asked["upheld"]), len(asked["overruled"]),
                                                                    " ".join(asked["overruled"])))
    spend = summary["spend"]
    print("spend $%.4f over %d calls (job total $%.4f of $%.2f)" % (spend.get("cost_usd", 0.0), spend.get("calls", 0),
                                                                  spend.get("job_total_usd", 0.0), spend.get("ceiling_usd", 0.0)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
