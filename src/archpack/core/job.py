"""Progress reporting primitives shared by the CLI and the GUI."""

from __future__ import annotations

from dataclasses import dataclass, field

from ..i18n import tr


@dataclass
class ProgressEvent:
    stage: str
    message: str
    fraction: float | None = None


class Reporter:
    """No-op reporter; subclasses override what they need."""

    def stage(self, stage: str, message: str, fraction: float | None = None) -> None:
        pass

    def log(self, message: str) -> None:
        pass

    def warning(self, message: str) -> None:
        pass


class ListReporter(Reporter):
    """Collects events; useful for tests and headless runs."""

    def __init__(self) -> None:
        self.events: list[ProgressEvent] = []
        self.logs: list[str] = []
        self.warnings: list[str] = []

    def stage(self, stage: str, message: str, fraction: float | None = None) -> None:
        self.events.append(ProgressEvent(stage, message, fraction))

    def log(self, message: str) -> None:
        self.logs.append(message)

    def warning(self, message: str) -> None:
        self.warnings.append(message)


class ConsoleReporter(Reporter):
    def __init__(self, verbose: bool = True) -> None:
        self.verbose = verbose
        self._last = ""

    def stage(self, stage: str, message: str, fraction: float | None = None) -> None:
        if not self.verbose:
            return
        suffix = f" ({fraction * 100:.0f}%)" if fraction is not None else ""
        line = f"  › {tr(message)}{suffix}"
        if line != self._last:
            print(line, flush=True)
            self._last = line

    def log(self, message: str) -> None:
        if self.verbose:
            print(f"    {tr(message)}", flush=True)

    def warning(self, message: str) -> None:
        print(f"  ! {tr(message)}", flush=True)


@dataclass
class CancellationToken:
    cancelled: bool = field(default=False)

    def cancel(self) -> None:
        self.cancelled = True

    def check(self) -> None:
        if self.cancelled:
            raise ConversionCancelled()


class ConversionCancelled(Exception):
    """Raised when the user cancels an in-flight conversion."""
