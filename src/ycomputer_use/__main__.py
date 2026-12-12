"""Entry point: `ycomputer-use` / `python -m ycomputer_use`."""

import logging
import sys


def main(argv: list[str] | None = None) -> None:
    if sys.platform != "win32":
        raise SystemExit("ycomputer-use only runs on Windows.")
    sys.coinit_flags = 0  # COINIT_MULTITHREADED for comtypes; must be set before comtypes is imported

    from .win32 import enable_dpi_awareness

    enable_dpi_awareness()  # before any window / capture / UI Automation call

    from .config import default_log_path, load

    cfg = load(argv)

    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stderr)]
    handlers[0].setLevel(logging.WARNING)
    try:
        fh = logging.FileHandler(default_log_path(), encoding="utf-8")
        fh.setLevel(getattr(logging, cfg.log_level))
        handlers.append(fh)
    except OSError:
        pass
    logging.basicConfig(level=getattr(logging, cfg.log_level),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s", handlers=handlers, force=True)

    from .server import run

    run(cfg)


if __name__ == "__main__":
    main()
