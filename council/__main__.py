"""Command line: ``python -m council ask ...`` and ``python -m council serve ...``."""

import argparse
import sys

from .core import CouncilError, ask, load_config
from .server import CouncilServer, load_token


def _read_part(path: str) -> str:
    if path == "-":
        return sys.stdin.read()
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def _cmd_ask(args) -> int:
    parts = [args.prompt] if args.prompt else []
    for path in args.file or []:
        parts.append(f"--- {'stdin' if path == '-' else path} ---\n{_read_part(path)}")
    text = "\n\n".join(parts)
    if not text.strip():
        print("error: empty prompt", file=sys.stderr)
        return 2
    try:
        result = ask(
            [{"role": "user", "content": text}],
            "private" if args.private else "public" if args.public else None,
            load_config(),
        )
    except CouncilError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(result.answer)
    print(
        f"lane={result.lane} chair={result.chair or '-'} "
        f"answered={len(result.answered)} failed={len(result.failed)} "
        f"members={','.join(result.answered) or '-'}"
        + "".join(f" rerouted={a}->{b}" for a, b in result.rerouted.items())
        + "".join(f" failed={m}({why})" for m, why in result.failed.items()),
        file=sys.stderr,
    )
    return 0


def _cmd_serve(args) -> int:
    try:
        token = load_token()
        cfg = load_config()
    except CouncilError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    server = CouncilServer((args.host, args.port), cfg, token)
    print(f"council listening on {args.host}:{args.port}", file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="council", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    ask_p = sub.add_parser("ask", help="ask the council once from the command line")
    lane = ask_p.add_mutually_exclusive_group()
    lane.add_argument("--private", action="store_true", help="force the private lane")
    lane.add_argument("--public", action="store_true", help="force the public lane")
    ask_p.add_argument(
        "-f", "--file", action="append", metavar="FILE",
        help="append a file to the prompt ('-' reads stdin); repeatable",
    )
    ask_p.add_argument("prompt", nargs="?", default="", help="the prompt text")
    ask_p.set_defaults(func=_cmd_ask)

    serve_p = sub.add_parser("serve", help="run the OpenAI-compatible HTTP server")
    serve_p.add_argument("--host", default="127.0.0.1")
    serve_p.add_argument("--port", type=int, default=8765)
    serve_p.set_defaults(func=_cmd_serve)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
