"""Echo Server's command line."""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path

from echo_server import config as settings
from echo_server import live, security, setup
from echo_server.importing import ImportFailure, import_recordings
from echo_server.library import Library, LibraryError
from echo_server.probe import ffprobe_available


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        config = settings.load(args.config)
        return args.run(args, config, Library(config.recordings_dir))
    except (settings.ConfigError, LibraryError, live.LiveError, ImportFailure, OSError) as e:
        print(f"Error: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nStopped. Run the same command again to carry on.", file=sys.stderr)
        return 130


def _import(args, config: settings.Config, library: Library) -> int:
    if not args.source.exists():
        raise ImportFailure(f"{args.source} does not exist")
    if args.recorded_at and not args.source.is_file():
        raise ImportFailure("--recorded-at works only when importing a single file")
    if not ffprobe_available():
        raise ImportFailure("ffprobe was not found. Install it with: sudo apt install ffmpeg")
    if not args.dry_run:
        library.create()

    counts: Counter[str] = Counter()
    with nullcontext() if args.dry_run else library.import_lock():
        for result in import_recordings(
            library,
            args.source,
            extensions=config.audio_extensions,
            device=args.device or config.default_device,
            workspace=args.workspace or config.default_workspace,
            recorded_at=args.recorded_at,
            dry_run=args.dry_run,
            on_start=lambda path: print(f"Reading {path.name}", flush=True),
        ):
            counts[result.outcome] += 1
            detail = f" ({result.detail})" if result.detail else ""
            print(f"  {result.outcome}: {result.path}{detail}", flush=True)
            for warning in (result.manifest or {}).get("warnings", []):
                print(f"    warning: {warning}")

    print(", ".join(f"{n} {outcome}" for outcome, n in counts.items()) or "No files found")
    return 1 if counts["failed"] else 0


def _serve(args, config: settings.Config, library: Library) -> int:
    import uvicorn

    from echo_server.api import create_app

    from echo_server.worker import Worker

    library.create()
    identity = security.load_or_create(config)
    setup.start(config.setup_port, identity.authority_file, security.server_url(config))
    print(f"Echo is at {security.server_url(config)}", flush=True)
    print("To connect a phone, run the pair command in another terminal.", flush=True)
    worker = Worker(config, args.config) if config.transcription.enabled else None
    if worker:
        worker.start()
    try:
        uvicorn.run(
            create_app(library, identity.access_key, config.state_dir if worker else None),
            host="0.0.0.0",
            port=config.port,
            ssl_certfile=identity.certificate_file,
            ssl_keyfile=identity.key_file,
            access_log=False,
        )
    finally:
        if worker:
            worker.stop()
    return 0


def _transcriber(args, config: settings.Config, library: Library) -> int:
    from echo_server.transcriber import Transcriber

    Transcriber(library, config.transcription, config.state_dir).run()
    return 0


def _get_models(args, config: settings.Config, library: Library) -> int:
    from echo_server import engine

    try:
        engine.get_models(config.transcription)
    except ImportError as e:
        raise LibraryError("faster-whisper is not installed. See server/README.md.") from e
    except engine.EngineUnavailable as e:
        raise LibraryError(str(e)) from e
    return 0


def _transcribe_again(args, config: settings.Config, library: Library) -> int:
    from echo_server import transcripts

    for recording_id in args.recording_id:
        library.load(recording_id)
        final = transcripts.folder(library, recording_id) / f"{transcripts.FINAL}.json"
        final.unlink(missing_ok=True)
        library.set_stage(recording_id, "transcription", "pending")
        print(f"{recording_id} will be transcribed again while serve is running")
    return 0


def _pair(args, config: settings.Config, library: Library) -> int:
    import segno

    identity = security.load_or_create(config)
    if args.app:
        link = security.app_link(config, identity)
        segno.make(link).terminal(compact=True)
        print(link)
        return 0

    print("Keep the serve command running, and put the phone on the same Wi-Fi.")
    print("\n1. The first time only: scan this and follow the steps on the phone.\n")
    segno.make(security.setup_url(config)).terminal(compact=True)
    print(security.setup_url(config))
    print(f"Certificate SHA-256: {identity.fingerprint}")
    print("\n2. Scan this to open Echo. It contains your key, so keep it private.\n")
    link = security.page_link(config, identity)
    segno.make(link).terminal(compact=True)
    print(link)
    if security.is_address(security.server_host(config)):
        print(
            "\nThis uses the laptop's current address. If the address changes, the phone has to\n"
            "connect again, and audio it has not sent stays under the old address. To use a\n"
            "name that does not change: sudo apt install avahi-daemon, then run pair again."
        )
    return 0


def _finish(args, config: settings.Config, library: Library) -> int:
    manifest = live.finish_without_phone(library, args.recording_id)
    print(f"Saved {args.recording_id}, {_length(manifest['duration_seconds'])}")
    for warning in manifest["warnings"]:
        print(f"  warning: {warning}")
    return 0


def _list(args, config: settings.Config, library: Library) -> int:
    recordings = library.load_all()
    unfinished = [i for i in library.live_ids() if i not in library.ids()]
    for recording_id in unfinished:
        print(f"{recording_id} is still arriving from the phone")
    if not recordings:
        if unfinished:
            return 0
        print("No recordings yet")
        return 0
    print(f"{'ID':<16}{'Recorded':<18}{'Length':<10}{'Workspace':<14}{'Device':<16}Next stage")
    for m in recordings:
        stage = next(
            (f"{s} ({p['status']})" for s, p in m["processing"].items() if p["status"] != "done"),
            "complete",
        )
        recorded = datetime.fromisoformat(m["recorded_at"]).strftime("%Y-%m-%d %H:%M")
        print(
            f"{m['recording_id']:<16}{recorded:<18}{_length(m['duration_seconds']):<10}"
            f"{m['workspace']:<14}{m['source']['device']:<16}{stage}"
        )
    return 0


def _verify(args, config: settings.Config, library: Library) -> int:
    checked = damaged = 0
    for recording_id, problem in library.verify():
        checked += 1
        damaged += problem is not None
        print(f"{recording_id}: {problem or 'ok'}", flush=True)
    print(f"{checked} checked, {damaged} damaged")
    return 1 if damaged else 0


def _length(seconds: float | None) -> str:
    if seconds is None:
        return "unknown"
    minutes, seconds = divmod(round(seconds), 60)
    return f"{minutes // 60}:{minutes % 60:02d}:{seconds:02d}"


def _time(value: str) -> datetime:
    try:
        return datetime.fromisoformat(value).astimezone()
    except ValueError as e:
        raise argparse.ArgumentTypeError(
            f"{value!r} is not a time such as '2027-01-04 08:30'"
        ) from e


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m echo_server", description=__doc__)
    parser.add_argument("--config", type=Path, default=settings.DEFAULT_CONFIG)
    commands = parser.add_subparsers(required=True, metavar="command")

    serving = commands.add_parser("serve", help="receive recordings from the phone")
    serving.set_defaults(run=_serve)

    pairing = commands.add_parser("pair", help="show the codes that connect a phone")
    pairing.add_argument("--app", action="store_true", help="show the code for the native app")
    pairing.set_defaults(run=_pair)

    models = commands.add_parser("get-models", help="download the transcription models")
    models.set_defaults(run=_get_models)

    again = commands.add_parser(
        "transcribe-again", help="make a new transcript, for example with a better model"
    )
    again.add_argument("recording_id", nargs="+")
    again.set_defaults(run=_transcribe_again)

    # Started by serve. It has no help text, so it is not listed.
    transcriber = commands.add_parser("transcriber")
    transcriber.set_defaults(run=_transcriber)

    finishing = commands.add_parser(
        "finish", help="save an unfinished recording when the phone cannot send the rest"
    )
    finishing.add_argument("recording_id")
    finishing.set_defaults(run=_finish)

    importing = commands.add_parser("import", help="import new recordings from a folder or file")
    importing.add_argument("source", type=Path, help="the recorder's folder, or one audio file")
    importing.add_argument("--device", help="a name for the recorder")
    importing.add_argument("--workspace", choices=settings.WORKSPACES)
    importing.add_argument(
        "--recorded-at", type=_time, metavar="TIME", help="start time, for a single file"
    )
    importing.add_argument(
        "--dry-run", action="store_true", help="show what is new without importing it"
    )
    importing.set_defaults(run=_import)

    listing = commands.add_parser("list", help="list recordings and their processing status")
    listing.set_defaults(run=_list)

    verifying = commands.add_parser("verify", help="check that every original is unchanged")
    verifying.set_defaults(run=_verify)
    return parser


if __name__ == "__main__":
    sys.exit(main())
