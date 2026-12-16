"""
Cuts each action into its own temp clip, then joins the clips.

FFmpeg seeks straight to each action (-ss before -i), so only the footage that
ends up in the compilation is decoded, and memory no longer grows with the
length of the match.
"""
import json
import os
import random
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor

from database import VIDEO_TRANSITIONS, VIDEO_CONFIG

CPU_COUNT = os.cpu_count() or 4
THREADS_PER_JOB = 2
# Most clips one xfade pass opens at once; memory grows with each open input
XFADE_BATCH = 4
# One pool shared by every player, so FFmpeg processes don't oversubscribe the CPU
CUT_POOL = ThreadPoolExecutor(max_workers=max(1, CPU_COUNT // THREADS_PER_JOB))

FFMPEG = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y"]
VIDEO_CODEC = ["-c:v", "libx264", "-crf", "23", "-pix_fmt", "yuv420p"]


def run_ffmpeg(args: list, label: str) -> None:
    result = subprocess.run([*FFMPEG, *args], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    if result.returncode != 0:
        tail = "\n".join(result.stderr.decode(errors="replace").strip().splitlines()[-15:])
        raise RuntimeError(f"FFmpeg failed for {label} (code {result.returncode}):\n{tail}")


def probe_video(path: str) -> tuple[int, int, float]:
    """Width, height and duration in seconds"""
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json", "-show_streams",
         "-show_format", "-select_streams", "v:0", path],
        capture_output=True, text=True, check=True)
    data = json.loads(result.stdout)
    stream = data["streams"][0]
    return int(stream["width"]), int(stream["height"]), float(data["format"]["duration"])


def write_concat_list(list_path: str, clips: list[str]) -> None:
    with open(list_path, "w", encoding="utf-8") as f:
        for clip in clips:
            path = os.path.abspath(clip).replace("\\", "/")
            # Names like N'Golo would otherwise end the quoted string early
            path = path.replace("'", "'\\''")
            f.write(f"file 'file:{path}'\n")


def build_segments(player_events: list, duration: float) -> list[tuple[float, float]]:
    """Apply pre-action padding, post-action padding and merge overlaps.

    Event start/end values have already been adjusted for half-specific video
    calibration by scrape_events.get_events().
    """
    segments = []
    pre_action_offset = float(VIDEO_CONFIG.get("start_offset") or 0)
    post_action_padding = float(VIDEO_CONFIG.get("post_action_padding", 0.5) or 0)

    for event in sorted(player_events, key=lambda e: e["start"]):
        start = max(0.0, float(event["start"]) - pre_action_offset)
        # Goal events already end exactly GOAL_CELEBRATION_DURATION after the
        # goal timestamp; do not add ordinary post-action padding on top.
        padding = 0.0 if event.get("goal_celebration") else post_action_padding
        end = min(float(event["end"]) + padding, duration)
        if end <= start:
            continue

        # Keep the original behaviour of merging overlapping footage, avoiding
        # repeated frames when two actions occur close together.
        if segments and start <= segments[-1][1]:
            segments[-1] = (segments[-1][0], max(segments[-1][1], end))
        else:
            segments.append((start, end))
    return segments


def cut_segment(video_path, start, end, out_path, watermark, width, height, keep_audio):
    args = ["-threads", str(THREADS_PER_JOB), "-ss", str(start), "-t", str(end - start), "-i", video_path]
    if watermark:
        padding = int(height * 0.03)
        args += ["-i", watermark, "-filter_complex",
                 f"[1:v]scale={int(width * 0.1)}:-1,format=yuva420p[wm];"
                 f"[0:v][wm]overlay=(W-w)/2:H-h-{padding}[v]",
                 "-map", "[v]"]
    else:
        args += ["-map", "0:v:0"]
    if keep_audio:
        # Uncompressed audio joins without clicks or drift; encoded once at the end
        args += ["-map", "0:a:0", "-c:a", "pcm_s16le"]
    args += [*VIDEO_CODEC, "-threads", str(THREADS_PER_JOB), out_path]
    run_ffmpeg(args, f"{video_path} at {start}s")


def join_plain(clips, output_file, audio_path, work_dir):
    """Join without re-encoding the video"""
    list_path = os.path.join(work_dir, "clips.txt")
    write_concat_list(list_path, clips)
    args = ["-f", "concat", "-safe", "0", "-i", list_path]
    if audio_path:
        args += ["-stream_loop", "-1", "-i", audio_path, "-map", "0:v", "-map", "1:a", "-shortest"]
    args += ["-c:v", "copy", "-c:a", "aac", "-b:a", "192k", output_file]
    run_ffmpeg(args, output_file)


def join_with_transitions(clips, durations, transition, output_file, audio_path, work_dir, level=0):
    """xfade has to re-encode, but only the short clips rather than the whole half"""
    td = VIDEO_CONFIG["transition_time"]

    if len(clips) > XFADE_BATCH:
        # Join in batches into high quality intermediates, then join those
        merged, merged_durations = [], []
        for n, i in enumerate(range(0, len(clips), XFADE_BATCH)):
            group, lengths = clips[i:i + XFADE_BATCH], durations[i:i + XFADE_BATCH]
            if len(group) == 1:
                merged.append(group[0])
            else:
                part = os.path.join(work_dir, f"batch{level}_{n}.mkv")
                xfade_pass(group, lengths, transition, part, not audio_path,
                           ["-c:v", "libx264", "-preset", "veryfast", "-crf", "16",
                            "-pix_fmt", "yuv420p", "-c:a", "pcm_s16le"])
                merged.append(part)
            merged_durations.append(sum(lengths) - td * (len(lengths) - 1))
        join_with_transitions(merged, merged_durations, transition, output_file,
                              audio_path, work_dir, level + 1)
        return

    xfade_pass(clips, durations, transition, output_file, not audio_path,
               [*VIDEO_CODEC, "-c:a", "aac", "-b:a", "192k"], audio_path)


def xfade_pass(clips, durations, transition, output_file, clip_audio, codec, audio_path=None):
    td = VIDEO_CONFIG["transition_time"]
    args, parts = [], []
    for clip in clips:
        args += ["-threads", "1", "-i", clip]

    video, audio, total = "0:v", "0:a", durations[0]
    for i in range(1, len(clips)):
        name = transition
        if name == "random":
            name = random.choice([t for t in VIDEO_TRANSITIONS if t != "random"])
        parts.append(f"[{video}][{i}:v]xfade=transition={name}:duration={td}:offset={total - td}[v{i}]")
        video = f"v{i}"
        if clip_audio:
            parts.append(f"[{audio}][{i}:a]acrossfade=d={td}[a{i}]")
            audio = f"a{i}"
        total += durations[i] - td

    if audio_path:
        args += ["-stream_loop", "-1", "-i", audio_path]
        maps = ["-map", f"[{video}]", "-map", f"{len(clips)}:a", "-shortest"]
    elif clip_audio:
        maps = ["-map", f"[{video}]", "-map", f"[{audio}]"]
    else:
        maps = ["-map", f"[{video}]"]

    args += ["-filter_complex", ";".join(parts), *maps, *codec, output_file]
    run_ffmpeg(args, output_file)


def render(player_events: list, video_path: str, output_file: str,
           transition: str | None = None, audio_path: str | None = None) -> bool:
    """Build one half's compilation. Returns False if there was nothing to cut."""
    width, height, duration = probe_video(video_path)
    segments = build_segments(player_events, duration)
    if not segments:
        return False

    durations = [end - start for start, end in segments]
    td = VIDEO_CONFIG["transition_time"]
    use_transition = bool(transition) and len(segments) > 1 and all(d > td * 2 for d in durations)
    watermark = VIDEO_CONFIG["watermark_path"]

    with tempfile.TemporaryDirectory(dir=os.path.dirname(output_file) or ".") as work_dir:
        clips = [os.path.join(work_dir, f"{i:04d}.mkv") for i in range(len(segments))]
        futures = [CUT_POOL.submit(cut_segment, video_path, start, end, clip,
                                   watermark, width, height, not audio_path)
                   for (start, end), clip in zip(segments, clips)]
        try:
            for future in futures:
                future.result()
        finally:
            # Don't delete the folder while cuts are still writing into it
            for future in futures:
                if not future.cancel():
                    future.exception()

        if use_transition:
            join_with_transitions(clips, durations, transition, output_file, audio_path, work_dir)
        else:
            join_plain(clips, output_file, audio_path, work_dir)
    return True