"""Aprepo — ArchPack's built-in Arch Linux mirror selector.

Aprepo is a small, self-contained mirror engine: it
downloads the official mirror status JSON, filters and ranks mirrors, can
measure real download speed, and writes ``/etc/pacman.d/mirrorlist`` after a
single polkit prompt.  It has no external mirror-tool dependency.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone

MIRRORLIST = "/etc/pacman.d/mirrorlist"
BACKUP = "/etc/pacman.d/mirrorlist.archpack.bak"
DEFAULT_URL = "https://archlinux.org/mirrors/status/json/"
CACHE_NAME = "aprepo-status.json"

PROTOCOLS = ["https", "http", "ftp", "rsync"]
SORTS = ["rate", "delay", "score", "age", "country"]

# (code, Persian label, English label)
COUNTRIES = [
    ("IR", "ایران", "Iran"),
    ("DE", "آلمان", "Germany"),
    ("NL", "هلند", "Netherlands"),
    ("FR", "فرانسه", "France"),
    ("GB", "بریتانیا", "United Kingdom"),
    ("US", "آمریکا", "United States"),
    ("CA", "کانادا", "Canada"),
    ("TR", "ترکیه", "Turkey"),
    ("AE", "امارات", "United Arab Emirates"),
    ("QA", "قطر", "Qatar"),
    ("SA", "عربستان", "Saudi Arabia"),
    ("IN", "هند", "India"),
    ("JP", "ژاپن", "Japan"),
    ("KR", "کره جنوبی", "South Korea"),
    ("SG", "سنگاپور", "Singapore"),
    ("AU", "استرالیا", "Australia"),
    ("AT", "اتریش", "Austria"),
    ("CH", "سوئیس", "Switzerland"),
    ("SE", "سوئد", "Sweden"),
    ("NO", "نروژ", "Norway"),
    ("FI", "فنلاند", "Finland"),
    ("DK", "دانمارک", "Denmark"),
    ("PL", "لهستان", "Poland"),
    ("CZ", "چک", "Czechia"),
    ("IT", "ایتالیا", "Italy"),
    ("ES", "اسپانیا", "Spain"),
    ("BR", "برزیل", "Brazil"),
    ("RU", "روسیه", "Russia"),
]


class AprepoError(RuntimeError):
    pass


@dataclass
class Mirror:
    url: str
    protocol: str = "https"
    country: str = ""
    country_code: str = ""
    completion: float = 100.0
    delay: float = 9999.0
    duration: float = 9999.0
    score: float = 0.0
    last_sync: float = 0.0
    active: bool = True
    isos: bool = False
    ipv4: bool = True
    ipv6: bool = False
    speed: float = -1.0

    @classmethod
    def from_json(cls, item: dict) -> "Mirror":
        return cls(
            url=str(item.get("url", "")).strip(),
            protocol=str(item.get("protocol", "https")).lower(),
            country=str(item.get("country", "")),
            country_code=str(item.get("country_code", "")).upper(),
            completion=_completion(item.get("completion_pct")),
            delay=_number(item.get("delay"), 9999.0),
            duration=_number(item.get("duration_avg"), 9999.0),
            score=_number(item.get("score"), 0.0),
            last_sync=_timestamp(item.get("last_sync")),
            active=bool(item.get("active", True)),
            isos=bool(item.get("isos", False)),
            ipv4=bool(item.get("ipv4", True)),
            ipv6=bool(item.get("ipv6", False)),
        )

    @property
    def server(self) -> str:
        return self.url.rstrip("/") + "/$repo/os/$arch"

    @property
    def label(self) -> str:
        name = self.country or self.country_code or "?"
        return f"{name} ({self.country_code}) — {self.url}"


def _number(value, default: float) -> float:  # noqa: ANN001
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _completion(value) -> float:  # noqa: ANN001
    """The mirror status API reports completion as a 0–1 ratio."""
    number = _number(value, 1.0)
    if number <= 1.0:
        number *= 100.0
    return max(0.0, min(100.0, number))


def _timestamp(value) -> float:  # noqa: ANN001
    if not value:
        return 0.0
    try:
        text = str(value).replace("Z", "+00:00")
        return datetime.fromisoformat(text).astimezone(timezone.utc).timestamp()
    except (TypeError, ValueError):
        return 0.0


@dataclass
class AprepoOptions:
    country: str = ""
    protocol: str = "https"
    sort: str = "rate"
    number: int = 10
    latest: int = 24
    completion: int = 100
    rate: bool = True
    ipv4: bool = False
    ipv6: bool = False


def automatic_options() -> AprepoOptions:
    """One-click preset: fresh HTTPS mirrors ranked by live speed."""
    return AprepoOptions(
        country="", protocol="https", sort="rate",
        number=10, latest=24, completion=100, rate=True,
    )


# ------------------------------------------------------------------ status
def cache_path() -> str:
    from ..config import cache_dir

    return os.path.join(cache_dir(), CACHE_NAME)


def fetch_status(url: str = DEFAULT_URL, timeout: float = 25.0) -> dict:
    request = urllib.request.Request(
        url, headers={"User-Agent": "Aprepo/ArchPack"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.load(response)
    except Exception as exc:  # noqa: BLE001
        raise AprepoError(f"cannot download mirror status: {exc}") from exc


def load_status(url: str = DEFAULT_URL, max_age: float = 6 * 3600,
                refresh: bool = False) -> dict:
    path = cache_path()
    if not refresh:
        try:
            age = time.time() - os.path.getmtime(path)
            if age < max_age:
                with open(path, "r", encoding="utf-8") as handle:
                    return json.load(handle)
        except (OSError, ValueError):
            pass
    payload = fetch_status(url)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + f".{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        os.replace(tmp, path)
    except OSError:
        pass
    return payload


def mirrors_from_payload(payload: dict) -> list[Mirror]:
    mirrors = []
    for item in payload.get("urls", []):
        try:
            mirror = Mirror.from_json(item)
        except Exception:  # noqa: BLE001
            continue
        if mirror.url:
            mirrors.append(mirror)
    return mirrors


# ---------------------------------------------------------------- filters
def filter_mirrors(mirrors: list[Mirror], options: AprepoOptions,
                   now: float | None = None) -> list[Mirror]:
    now = time.time() if now is None else now
    protocols = {item.strip().lower()
                 for item in options.protocol.split(",") if item.strip()}
    countries = {item.strip().upper()
                 for item in options.country.split(",") if item.strip()}
    latest = max(0, options.latest)
    completion = max(0, min(100, options.completion))
    selected = []
    for mirror in mirrors:
        if not mirror.active:
            continue
        if protocols and mirror.protocol not in protocols:
            continue
        if countries and mirror.country_code not in countries:
            continue
        if mirror.completion < completion:
            continue
        if latest and mirror.last_sync and (
                now - mirror.last_sync) > latest * 3600:
            continue
        if options.ipv4 and not mirror.ipv4:
            continue
        if options.ipv6 and not mirror.ipv6:
            continue
        selected.append(mirror)
    return selected


# ----------------------------------------------------------------- ranking
def _speed_test(mirror: Mirror, timeout: float = 8.0,
                sample: int = 384 * 1024) -> float:
    url = mirror.url.rstrip("/") + "/core/os/x86_64/core.db"
    started = time.monotonic()
    total = 0
    try:
        request = urllib.request.Request(
            url, headers={"User-Agent": "Aprepo/ArchPack"})
        with urllib.request.urlopen(request, timeout=timeout) as response:
            while total < sample:
                chunk = response.read(min(65536, sample - total))
                if not chunk:
                    break
                total += len(chunk)
                if time.monotonic() - started > timeout:
                    break
    except Exception:  # noqa: BLE001
        return -1.0
    elapsed = max(0.001, time.monotonic() - started)
    return total / elapsed if total else -1.0


def rate_mirrors(mirrors: list[Mirror], limit: int = 48, workers: int = 6,
                 progress=None) -> list[Mirror]:  # noqa: ANN001
    """Measure real download speed; unrated mirrors sort last."""
    candidates = sorted(
        mirrors, key=lambda item: (-item.score, item.delay))[:limit]
    total = len(candidates)
    done = 0
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = {pool.submit(_speed_test, mirror): mirror
                   for mirror in candidates}
        for future in as_completed(futures):
            mirror = futures[future]
            try:
                mirror.speed = future.result()
            except Exception:  # noqa: BLE001
                mirror.speed = -1.0
            done += 1
            if progress is not None:
                progress(min(95, 35 + int(done * 60 / max(1, total))),
                         f"rating {done}/{total}")
    return mirrors


def sort_mirrors(mirrors: list[Mirror], options: AprepoOptions) -> list[Mirror]:
    def key(mirror: Mirror):
        if options.sort == "rate":
            return (-mirror.speed, -mirror.score, mirror.delay)
        if options.sort == "delay":
            return (mirror.delay, -mirror.score)
        if options.sort == "score":
            return (-mirror.score, mirror.delay)
        if options.sort == "age":
            return (-mirror.last_sync, -mirror.score)
        return (mirror.country.lower(), mirror.country_code,
                mirror.delay, -mirror.score)

    return sorted(mirrors, key=key)


def select_mirrors(options: AprepoOptions, payload: dict | None = None,
                   progress=None) -> list[Mirror]:  # noqa: ANN001
    if payload is None:
        if progress:
            progress(5, "downloading mirror status")
        payload = load_status()
    mirrors = mirrors_from_payload(payload)
    if progress:
        progress(15, f"{len(mirrors)} mirrors in status")
    selected = filter_mirrors(mirrors, options)
    if progress:
        progress(25, f"{len(selected)} mirrors match filters")
    if options.rate and selected:
        if progress:
            progress(35, "testing download speed")
        selected = rate_mirrors(selected, progress=progress)
    selected = sort_mirrors(selected, options)
    if options.number > 0:
        selected = selected[:options.number]
    if progress:
        progress(100, f"{len(selected)} mirrors selected")
    return selected


# ------------------------------------------------------------- mirrorlist
def render_mirrorlist(mirrors: list[Mirror],
                      options: AprepoOptions | None = None) -> str:
    from .. import __version__

    options = options or automatic_options()
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    lines = [
        "################################################################################",
        "#################      Arch Linux mirrorlist by Aprepo      #################",
        "################################################################################",
        "",
        f"# Generated by Aprepo {__version__} on {stamp}",
        f"# Sort: {options.sort} · Protocol: {options.protocol or 'all'}"
        + (f" · Country: {options.country}" if options.country else ""),
        "# Aprepo is part of ArchPack: https://github.com/arsalan-codes/archpack",
        "",
    ]
    country = None
    for mirror in mirrors:
        if mirror.country and mirror.country != country:
            country = mirror.country
            lines += ["", f"## {country}", ""]
        lines.append(f"Server = {mirror.server}")
    lines.append("")
    return "\n".join(lines)


# ------------------------------------------------------------- privilege
def privileged_prefix(quiet: bool = True) -> list[str]:
    if quiet and shutil.which("pkexec"):
        return ["pkexec"]
    return ["sudo"]


def write_argv(text: str, quiet: bool = True,
               directory: str | None = None) -> tuple[list[str], str]:
    """Write ``text`` to a temp file and build the root install command."""
    handle, path = tempfile.mkstemp(prefix="archpack-mirrorlist-",
                                    suffix=".txt", dir=directory)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(text if text.endswith("\n") else text + "\n")
        os.chmod(path, 0o644)
    except OSError:
        try:
            os.unlink(path)
        except OSError:
            pass
        raise
    script = (
        "set -e; "
        f"[ -e {shlex.quote(BACKUP)} ] || "
        f"cp -a {shlex.quote(MIRRORLIST)} {shlex.quote(BACKUP)}; "
        f"install -m 644 -o root -g root {shlex.quote(path)} "
        f"{shlex.quote(MIRRORLIST)}"
    )
    return privileged_prefix(quiet) + ["bash", "-c", script], path


def restore_argv(quiet: bool = True) -> list[str]:
    script = (
        "set -e; "
        f"test -e {shlex.quote(BACKUP)}; "
        f"cp -a {shlex.quote(BACKUP)} {shlex.quote(MIRRORLIST)}"
    )
    return privileged_prefix(quiet) + ["bash", "-c", script]


def read_mirrorlist(path: str = MIRRORLIST) -> str:
    with open(path, "r", encoding="utf-8", errors="replace") as stream:
        return stream.read()


def mirror_count(text: str) -> int:
    count = 0
    for line in (text or "").splitlines():
        stripped = line.strip()
        if stripped.startswith("Server") and "=" in stripped:
            count += 1
    return count


def current_mirror_count() -> int:
    try:
        return mirror_count(read_mirrorlist())
    except OSError:
        return 0


def backup_exists() -> bool:
    return os.path.exists(BACKUP)


def apply_argv(options: AprepoOptions, quiet: bool = True) -> list[str]:
    """Command line used by the GUI to run Aprepo in the embedded terminal."""
    argv = [
        sys.executable, "-m", "archpack.core.aprepo",
        "--protocol", options.protocol,
        "--sort", options.sort,
        "--number", str(options.number),
        "--latest", str(options.latest),
        "--completion-percent", str(options.completion),
        "--progress",
    ]
    if options.country:
        argv += ["--country", options.country]
    if not options.rate:
        argv.append("--no-rate")
    if options.ipv4:
        argv.append("--ipv4")
    if options.ipv6:
        argv.append("--ipv6")
    if not quiet:
        argv.append("--visible")
    return argv


# -------------------------------------------------------------------- CLI
def _parse_args(argv: list[str] | None):  # noqa: ANN202
    import argparse

    parser = argparse.ArgumentParser(
        prog="aprepo",
        description="Select the best Arch Linux mirrors (ArchPack).",
    )
    parser.add_argument("--country", default="")
    parser.add_argument("--protocol", default="https")
    parser.add_argument("--sort", default="rate", choices=SORTS)
    parser.add_argument("--number", type=int, default=10)
    parser.add_argument("--latest", type=int, default=24)
    parser.add_argument("--completion-percent", type=int, default=100)
    parser.add_argument("--no-rate", action="store_true")
    parser.add_argument("--ipv4", action="store_true")
    parser.add_argument("--ipv6", action="store_true")
    parser.add_argument("--refresh", action="store_true")
    parser.add_argument("--save", default=MIRRORLIST)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--progress", action="store_true")
    parser.add_argument("--visible", action="store_true")
    parser.add_argument("--quiet", action="store_true")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    options = AprepoOptions(
        country=args.country, protocol=args.protocol, sort=args.sort,
        number=args.number, latest=args.latest,
        completion=args.completion_percent, rate=not args.no_rate,
        ipv4=args.ipv4, ipv6=args.ipv6,
    )

    def progress(percent: int, message: str) -> None:
        if args.progress:
            print(f"APREPO {percent} {message}", flush=True)
        elif not args.quiet:
            print(f"[{percent:3d}%] {message}", flush=True)

    try:
        if args.progress:
            progress(2, "starting Aprepo")
        payload = load_status(refresh=args.refresh)
        mirrors = select_mirrors(options, payload, progress)
        text = render_mirrorlist(mirrors, options)
    except AprepoError as exc:
        print(f"aprepo: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001
        print(f"aprepo: {exc}", file=sys.stderr)
        return 1

    if not mirrors:
        print("aprepo: no mirror matched the selected filters", file=sys.stderr)
        return 2
    if args.dry_run:
        print(text, end="")
        return 0
    if args.save != MIRRORLIST:
        try:
            with open(args.save, "w", encoding="utf-8") as handle:
                handle.write(text)
        except OSError as exc:
            print(f"aprepo: cannot write {args.save}: {exc}", file=sys.stderr)
            return 1
        progress(100, f"saved {args.save}")
        return 0

    quiet = not args.visible
    command, temp = write_argv(text, quiet=quiet)
    try:
        progress(96, "writing /etc/pacman.d/mirrorlist")
        result = subprocess.run(command)
    finally:
        try:
            os.unlink(temp)
        except OSError:
            pass
    if result.returncode != 0:
        print("aprepo: mirrorlist was not updated", file=sys.stderr)
        return result.returncode or 1
    progress(100, "mirrorlist updated")
    if not args.quiet:
        print(f"aprepo: {len(mirrors)} mirrors written to {MIRRORLIST}",
              flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
