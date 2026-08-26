"""argparse CLI entry point (Phase 8 scaffold).

Subcommands:
  validate <project.json>   check project semantics + source files (ffprobe)
  analyze  <audio>          detect BPM / beat grid (librosa or aubio)
  doctor                    report detected hardware / render capabilities
  plan     <project.json>   show the generated cut timeline (Director.plan)
  render   <project.json>   full render (pending Phase 7)
  batch    <projects...>    batch render (pending Phase 7)
  gui                       launch the PySide6 desktop app (Phase 2 / ADR-0002)
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import __version__
from .formats import profile_by_name
from .models import Project, ValidationError
from .persistence import load_project
from .renderer import Director
from .trimmer import probe

# Exit codes: 0 ok, 1 validation/analysis failure, 2 pending pipeline phases,
# 3 render failed, 4 render cancelled.
EXIT_OK = 0
EXIT_VALIDATION = 1
EXIT_PENDING = 2
EXIT_RENDER_FAILED = 3
EXIT_CANCELLED = 4


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="videoomatic",
        description="video-o-matic: automatic BPM-synced music-video mix compiler",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_val = sub.add_parser("validate", help="validate a project JSON")
    p_val.add_argument("project_json")
    p_val.add_argument("--no-probe", action="store_true", help="skip ffprobe of sources")

    p_an = sub.add_parser("analyze", help="analyze one source track (BPM, beats, loudness)")
    p_an.add_argument("audio")
    p_an.add_argument("--json", action="store_true", help="print machine-readable output")
    p_an.add_argument("--cache-dir", help="directory for the deterministic analysis cache")

    sub.add_parser("doctor", help="report detected hardware / render capabilities")

    p_plan = sub.add_parser("plan", help="show the generated cut timeline")
    p_plan.add_argument("project_json")
    p_plan.add_argument("--cache-dir", help="directory for per-source analysis cache")

    p_render = sub.add_parser("render", help="render a project to MP4 (youtube 16:9 + tiktok 9:16)")
    p_render.add_argument("project_json")
    p_render.add_argument("--formats", nargs="+", default=["youtube", "tiktok"])
    p_render.add_argument("--output-dir", help="destination directory (default: project dir)")
    p_render.add_argument("--cache-dir", help="directory for per-source analysis cache")

    p_batch = sub.add_parser("batch", help="render several projects (pending Phase 7)")
    p_batch.add_argument("projects", nargs="+")
    p_batch.add_argument("--formats", nargs="+", default=["youtube", "tiktok"])
    p_batch.add_argument("--output-dir")

    sub.add_parser("gui", help="launch the PySide6 desktop GUI (Phase 2, ADR-0002)")
    return parser


def _load_or_exit(path: str) -> Project:
    try:
        return load_project(path)
    except (FileNotFoundError, ValueError, KeyError) as exc:
        print(f"error: cannot load project {path}: {exc}", file=sys.stderr)
        raise SystemExit(EXIT_VALIDATION) from exc


def _cmd_validate(args) -> int:
    project = _load_or_exit(args.project_json)
    try:
        project.validate()
    except ValidationError as exc:
        print(f"invalid project: {exc}", file=sys.stderr)
        return EXIT_VALIDATION

    missing = [c.source_path for c in project.sources if not Path(c.source_path).is_file()]
    if missing:
        for path in missing:
            print(f"error: source file not found: {path}", file=sys.stderr)
        return EXIT_VALIDATION

    # Optional assets: file existence belongs to CLI validation (AGENTS.md).
    optional_assets = [
        ("intro voice-over", project.voice_over.intro_path),
        ("outro voice-over", project.voice_over.outro_path),
    ]
    if project.overlays.images:
        optional_assets.extend(
            (f"image overlay {index}", overlay.path)
            for index, overlay in enumerate(project.overlays.images, start=1)
        )
    elif project.overlays.logo_path:
        # Compatibility for callers still constructing legacy fields directly.
        optional_assets.append(("logo", project.overlays.logo_path))
    for label, path in optional_assets:
        if path and not Path(path).is_file():
            print(f"error: {label} file not found: {path}", file=sys.stderr)
            return EXIT_VALIDATION

    print(f"project '{project.name}': {len(project.sources)} clip(s), "
          f"{project.total_duration_sec():.1f}s total, transition={project.transition.kind}")

    if args.no_probe:
        return EXIT_OK

    problems = 0
    for clip in project.sources:
        info = probe(clip.source_path)
        if info is None:
            print(f"  ! {clip.source_path}: could not probe (ffprobe unavailable?)")
            problems += 1
            continue
        line = (f"  · {Path(clip.source_path).name}: {info.width}x{info.height} @ "
                f"{info.fps} fps, {info.duration_sec:.1f}s, "
                f"audio={'yes' if info.has_audio else 'no'}")
        if info.variable_fps:
            line += " [variable fps — will normalize]"
        print(line)
        if info.duration_sec < clip.start_offset_sec + clip.duration_sec:
            print(f"    ! clip longer than source: asks {clip.duration_sec}s from "
                  f"{clip.start_offset_sec}s but source is {info.duration_sec:.1f}s")
            problems += 1
    return EXIT_VALIDATION if problems else EXIT_OK


def _cmd_doctor(args) -> int:
    from .analysis import backend_available, backend_signature
    from .hardware import detect, ffmpeg_encoders, ffmpeg_hwaccels

    caps = detect()
    print(f"video-o-matic {__version__} — hardware doctor")
    print(caps.summary())
    backend, version = backend_signature()
    if backend == "none":
        print("  analysis backend: NONE — install librosa (preferred) or aubio "
              "for BPM/beat detection")
    else:
        print(f"  analysis backend: {backend} {version}")
    encoders = sorted(e for e in ffmpeg_encoders() if "264" in e or "265" in e)
    hwaccels = sorted(ffmpeg_hwaccels())
    if encoders:
        print(f"  encoders:    {', '.join(encoders)}")
    if hwaccels:
        print(f"  hwaccels:    {', '.join(hwaccels)}")
    if not caps.ffmpeg_available:
        print("  ! ffmpeg not found — install it or renders will fail", file=sys.stderr)
        return EXIT_VALIDATION
    return EXIT_OK


def _cmd_analyze(args) -> int:
    from .analysis import analyze_audio
    from .persistence import audio_analysis_to_dict

    try:
        analysis = analyze_audio(args.audio, cache_dir=args.cache_dir)
    except (FileNotFoundError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_VALIDATION
    if args.json:
        print(json.dumps(audio_analysis_to_dict(analysis), indent=2))
    else:
        bpm = f"{analysis.bpm:.2f}" if analysis.bpm is not None else "n/a"
        lufs = f"{analysis.integrated_lufs:.1f} LUFS" if analysis.integrated_lufs is not None else "n/a"
        peak = f"{analysis.true_peak_dbtp:.1f} dBTP" if analysis.true_peak_dbtp is not None else "n/a"
        print(f"BPM: {bpm}  (confidence {analysis.tempo_confidence:.2f})")
        print(f"beats: {len(analysis.beats_sec)}  "
              f"(first: {', '.join(f'{b:.2f}s' for b in analysis.beats_sec[:8])} ...)")
        print(f"loudness: {lufs} integrated / {peak} true peak")
        print(f"audible: {analysis.audible_start_sec:.2f}s → {analysis.audible_end_sec:.2f}s")
        print(f"waveform: {len(analysis.waveform)} points")
        key = (f"{analysis.key.tonic} {analysis.key.mode}"
               f" (conf {analysis.key.confidence:.2f})"
               if analysis.key.tonic else "n/a")
        print(f"key: {key}")
        print(f"onsets: {len(analysis.onsets_sec)}  "
              f"phrases: {len(analysis.phrase_boundaries_sec)}  "
              f"downbeats: {len(analysis.downbeats_sec)}")
        print(f"backend: {analysis.backend} {analysis.backend_version}")
    return EXIT_OK


def _cmd_plan(args) -> int:
    project = _load_or_exit(args.project_json)
    try:
        project.validate()
    except ValidationError as exc:
        print(f"invalid project: {exc}", file=sys.stderr)
        return EXIT_VALIDATION

    from .analysis import analyze_sources
    from .mix_planner import plan_mix

    profile = profile_by_name("youtube")
    try:
        analyses = analyze_sources(project, cache_dir=args.cache_dir)
        plan = plan_mix(project, analyses, fps=profile.fps)
    except (FileNotFoundError, RuntimeError, ValueError) as exc:
        print(f"error: cannot build N-track automix plan: {exc}", file=sys.stderr)
        return EXIT_VALIDATION
    print(f"plan '{plan.project_name}': {plan.total_duration_sec:.2f}s "
          f"({plan.transition_kind} {plan.transition_duration_sec}s)"
          + (f", BPM {plan.bpm}" if plan.bpm else ""))
    for cut in plan.cuts:
        snap = " [snapped]" if cut.snapped else ""
        print(f"  clip {cut.index + 1}: {cut.start_sec:7.2f}s → "
              f"{cut.start_sec + cut.duration_sec:7.2f}s{snap}")
    for note in plan.notes:
        print(f"  note: {note}")
    for index, transition in enumerate(plan.transitions, start=1):
        tempo = transition.tempo_match
        if tempo is None:
            print(f"  transition {index}: clean cut (analysis unavailable)")
        elif tempo.fallback_reason:
            print(f"  transition {index}: clean cut ({tempo.fallback_reason})")
        else:
            print(f"  transition {index}: phase locked "
                  f"{tempo.source_bpm:.2f}→{tempo.target_bpm:.2f} BPM "
                  f"(rate {tempo.playback_rate:.8f})")
    return EXIT_OK


def _cmd_render(args) -> int:
    project = _load_or_exit(args.project_json)
    try:
        project.validate()
    except ValidationError as exc:
        print(f"invalid project: {exc}", file=sys.stderr)
        return EXIT_VALIDATION

    from .analysis import analyze_sources
    from .formats import load_profiles
    from .mix_planner import plan_mix

    try:
        profiles = [profile_by_name(name, load_profiles()) for name in args.formats]
    except KeyError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_VALIDATION

    out_dir = args.output_dir or str(Path(args.project_json).parent)
    director = Director(project, profiles[0])
    mix_plan = None
    try:
        # ADR-0008: N-track automix — the persisted MixPlan drives BOTH the
        # timeline (cuts/fades/fps) and the phase-locked audio retiming.
        analyses = analyze_sources(project, cache_dir=args.cache_dir)
        mix_plan = plan_mix(project, analyses, fps=profiles[0].fps)
    except (FileNotFoundError, RuntimeError, ValueError) as exc:
        print(f"error: cannot build N-track automix plan: {exc}", file=sys.stderr)
        return EXIT_VALIDATION

    def _on_progress(event) -> None:
        if event.kind == "progress":
            print(f"\r  render {event.progress:5.1f}%", end="", flush=True)

    result = director.render(out_dir, profiles=profiles, mix_plan=mix_plan,
                             on_progress=_on_progress)
    print()
    if result.status == "completed":
        print(f"render ok: {result.frames} frames, "
              f"{result.duration_sec:.2f}s ({result.codec})")
        for out in result.outputs:
            print(f"  -> {out}")
        return EXIT_OK
    if result.status == "cancelled":
        print("render cancelled", file=sys.stderr)
        return EXIT_CANCELLED
    print(f"render failed: {result.error}", file=sys.stderr)
    return EXIT_RENDER_FAILED


def _cmd_batch(args) -> int:
    for project_path in args.projects:
        project = _load_or_exit(project_path)
        try:
            project.validate()
        except ValidationError as exc:
            print(f"invalid project {project_path}: {exc}", file=sys.stderr)
            return EXIT_VALIDATION
    print(f"batch ok: {len(args.projects)} project(s) validated")
    print("batch render pipeline is pending (Phase 7).", file=sys.stderr)
    return EXIT_PENDING


def _cmd_gui(args) -> int:
    from .gui import run
    return run()


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    handlers = {
        "validate": _cmd_validate,
        "analyze": _cmd_analyze,
        "doctor": _cmd_doctor,
        "plan": _cmd_plan,
        "render": _cmd_render,
        "batch": _cmd_batch,
        "gui": _cmd_gui,
    }
    return handlers[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
