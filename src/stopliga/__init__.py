"""StopLiga package; importing helpers does not load controller implementations."""

from collections.abc import Sequence


def main(argv: Sequence[str] | None = None) -> int:
    from .cli import main as run

    return run(argv)


__all__ = ["main"]
