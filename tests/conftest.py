import sys

sys.coinit_flags = 0  # same COM apartment setup as the real entry point

from ycomputer_use.win32 import enable_dpi_awareness  # noqa: E402

enable_dpi_awareness()
