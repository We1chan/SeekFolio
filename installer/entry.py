"""Entry shared by the windowed app and its console-subsystem worker."""

import os
import sys
from importlib import import_module
from pathlib import Path


def main() -> int:
    if Path(sys.executable).stem.casefold() == "seekfoliotester":
        return import_module("bundle_probe").main()
    if len(sys.argv) > 1 and sys.argv[1] == "--parser":
        del sys.argv[1]
        from seekfolio.documents import _parser_main

        _parser_main()
        return 0
    if len(sys.argv) > 1 and sys.argv[1] == "--pdf-render":
        from seekfolio.pdf_render import main as render

        render()
        return 0
    if len(sys.argv) == 3 and sys.argv[1] == "--office-preview":
        from seekfolio.office_preview import worker

        return worker(Path(sys.argv[2]))
    # Windowed Python does not provide standard streams; libraries may log to them.
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")
    from seekfolio.__main__ import main as desktop

    return desktop()


if __name__ == "__main__":
    raise SystemExit(main())
