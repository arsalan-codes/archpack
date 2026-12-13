"""AUR resolution for dependencies that are not in the official repositories.

Two data sources are used:

* The official bulk metadata archive ``packages-meta-ext-v1.json.gz`` (~15 MB)
  which is cached locally and supports offline resolution, including
  ``Provides`` lookups.
* The AUR RPC v5 API for exact-name lookups when the archive is not available.

The AUR requires a User-Agent (Anubis bot protection) and the RPC is limited
to 4000 requests/day/IP, so the archive is always preferred.
"""

from __future__ import annotations

import gzip
import json
import os
import pickle
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

from .job import Reporter

AUR_META_URL = "https://aur.archlinux.org/packages-meta-ext-v1.json.gz"
AUR_RPC = "https://aur.archlinux.org/rpc/v5"
USER_AGENT = "ArchPack/0.4.0 (dependency resolution and package manager)"
DEFAULT_MAX_AGE = 6 * 3600


@dataclass(slots=True)
class AurRecord:
    name: str
    version: str
    description: str = ""
    maintainer: str | None = None
    out_of_date: int | None = None
    provides: list[str] = field(default_factory=list)
    depends: list[str] = field(default_factory=list)
    popularity: float = 0.0

    @property
    def url(self) -> str:
        return f"https://aur.archlinux.org/packages/{self.name}"


class AurIndex:
    """Lazy, cached AUR index."""

    CACHE_VERSION = 3

    def __init__(self, cache_dir: str, reporter: Reporter | None = None,
                 timeout: int = 20) -> None:
        self.cache_dir = cache_dir
        self.reporter = reporter
        self.timeout = timeout
        self.packages: dict[str, AurRecord] = {}
        self.provides: dict[str, list[str]] = {}
        self.loaded = False
        self.error: str | None = None
        self.source: str | None = None
        self.from_cache = False

    # ---------------------------------------------------------------- loading
    @property
    def _archive_path(self) -> str:
        return os.path.join(self.cache_dir, "aur-meta-ext-v1.json.gz")

    @property
    def _pickle_path(self) -> str:
        return os.path.join(self.cache_dir, f"aur-index-v{self.CACHE_VERSION}.pkl")

    @property
    def _meta_path(self) -> str:
        return os.path.join(self.cache_dir, f"aur-index-v{self.CACHE_VERSION}.meta.json")

    def load(self, max_age: int = DEFAULT_MAX_AGE, offline: bool = False) -> bool:
        if self.loaded:
            return True
        os.makedirs(self.cache_dir, exist_ok=True)
        self._cleanup_old_caches()
        archive = self._archive_path
        fresh = os.path.exists(archive) and (time.time() - os.path.getmtime(archive)) < max_age
        if not fresh and not offline:
            self._download(archive)
        if not os.path.exists(archive):
            if not self.error:
                self.error = "AUR metadata archive is not available"
            return False
        if self._load_pickle(archive):
            self.loaded = True
            if not os.path.exists(self._meta_path):
                self._write_meta()
            return True
        try:
            with gzip.open(archive, "rt", encoding="utf-8") as handle:
                records = json.load(handle)
            self._build(records)
            self._save_pickle(archive)
            self.loaded = True
            self.source = "bulk-archive"
            self.from_cache = not fresh
            return True
        except Exception as exc:  # noqa: BLE001
            self.error = f"cannot parse AUR metadata: {exc}"
            return False

    def _cleanup_old_caches(self) -> None:
        try:
            current = os.path.basename(self._pickle_path)
            now = time.time()
            for extra in os.listdir(self.cache_dir):
                if extra.endswith(".part") and now - os.path.getmtime(
                        os.path.join(self.cache_dir, extra)) > 3600:
                    try:
                        os.unlink(os.path.join(self.cache_dir, extra))
                    except OSError:
                        pass
            for name in os.listdir(self.cache_dir):
                if not name.startswith("aur-index-v"):
                    continue
                if name.endswith((".pkl", ".meta.json")) and name.split(".", 1)[0] != current.split(".", 1)[0]:
                    try:
                        os.unlink(os.path.join(self.cache_dir, name))
                    except OSError:
                        pass
        except OSError:
            pass

    def _download(self, destination: str) -> None:
        tmp = destination + f".{os.getpid()}.part"
        request = urllib.request.Request(
            AUR_META_URL,
            headers={"User-Agent": USER_AGENT, "Accept-Encoding": "identity"},
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                with open(tmp, "wb") as out:
                    while True:
                        chunk = response.read(1 << 20)
                        if not chunk:
                            break
                        out.write(chunk)
            os.replace(tmp, destination)
            if self.reporter:
                self.reporter.log("AUR metadata archive updated")
        except (urllib.error.URLError, OSError) as exc:
            self.error = f"AUR download failed: {exc}"
            try:
                os.unlink(tmp)
            except OSError:
                pass
            if self.reporter:
                self.reporter.warning(self.error)

    def _load_pickle(self, archive: str) -> bool:
        try:
            if os.path.getmtime(self._pickle_path) < os.path.getmtime(archive):
                return False
            with open(self._pickle_path, "rb") as handle:
                payload = pickle.load(handle)
            if payload.get("version") != self.CACHE_VERSION:
                return False
            self.packages = payload["packages"]
            self.provides = payload["provides"]
            self.from_cache = True
            return True
        except Exception:
            return False

    def _save_pickle(self, archive: str) -> None:
        try:
            with open(self._pickle_path, "wb") as handle:
                pickle.dump(
                    {"version": self.CACHE_VERSION,
                     "packages": self.packages, "provides": self.provides},
                    handle, protocol=pickle.HIGHEST_PROTOCOL,
                )
            os.utime(self._pickle_path, None)
            self._write_meta()
        except Exception:
            pass

    def _write_meta(self) -> None:
        try:
            with open(self._meta_path, "w", encoding="utf-8") as handle:
                json.dump({
                    "version": self.CACHE_VERSION,
                    "packages": len(self.packages),
                    "provides": len(self.provides),
                    "saved": time.time(),
                }, handle)
        except OSError:
            pass

    def _build(self, records: list[dict]) -> None:
        for raw in records:
            record = AurRecord(
                name=raw.get("Name", ""),
                version=raw.get("Version", ""),
                description=raw.get("Description") or "",
                maintainer=raw.get("Maintainer"),
                out_of_date=raw.get("OutOfDate"),
                provides=list(raw.get("Provides") or []),
                depends=list(raw.get("Depends") or []),
                popularity=float(raw.get("Popularity") or 0.0),
            )
            if not record.name:
                continue
            self.packages[record.name] = record
            for provide in record.provides:
                base = provide.split("=", 1)[0]
                self.provides.setdefault(base, []).append(record.name)

    # --------------------------------------------------------------- lookups
    def get(self, name: str) -> AurRecord | None:
        return self.packages.get(name)

    def resolve_name(self, candidates: list[str]) -> AurRecord | None:
        for name in candidates:
            if not name:
                continue
            record = self.packages.get(name)
            if record is not None:
                return record
        return None

    def resolve_soname(self, soname: str) -> AurRecord | None:
        soname = soname.rsplit("/", 1)[-1]
        base = soname.split(".so", 1)[0]
        for key in (soname, base + ".so", base):
            for name in self.provides.get(key, []):
                record = self.packages.get(name)
                if record is not None:
                    return record
        # Package names are often the library name without the "lib" prefix.
        variants = [base, base[3:] if base.startswith("lib") else base]
        for variant in variants:
            record = self.packages.get(variant)
            if record is not None:
                return record
        return None

    # ------------------------------------------------------------ management
    @classmethod
    def quick_stats(cls, cache_dir: str) -> dict | None:
        """Return index size/age without unpickling 27 MB of package data."""
        meta_path = os.path.join(cache_dir, f"aur-index-v{cls.CACHE_VERSION}.meta.json")
        try:
            with open(meta_path, "r", encoding="utf-8") as handle:
                meta = json.load(handle)
            if meta.get("version") == cls.CACHE_VERSION:
                age = None
                archive = os.path.join(cache_dir, "aur-meta-ext-v1.json.gz")
                if os.path.exists(archive):
                    age = max(0.0, time.time() - os.path.getmtime(archive))
                return {"packages": int(meta.get("packages", 0)), "age": age}
        except (OSError, ValueError):
            pass

        path = os.path.join(cache_dir, f"aur-index-v{cls.CACHE_VERSION}.pkl")
        try:
            with open(path, "rb") as handle:
                payload = pickle.load(handle)
            if payload.get("version") != cls.CACHE_VERSION:
                return None
            age = None
            archive = os.path.join(cache_dir, "aur-meta-ext-v1.json.gz")
            if os.path.exists(archive):
                age = max(0.0, time.time() - os.path.getmtime(archive))
            return {"packages": len(payload.get("packages", {})), "age": age}
        except Exception:  # noqa: BLE001
            return None

    def age(self) -> float | None:
        """Seconds since the metadata archive was downloaded."""
        try:
            return max(0.0, time.time() - os.path.getmtime(self._archive_path))
        except OSError:
            return None

    def stats(self) -> dict:
        return {
            "loaded": self.loaded,
            "packages": len(self.packages),
            "provides": len(self.provides),
            "age": self.age(),
            "source": self.source,
            "error": self.error,
        }

    def refresh(self, reporter: Reporter | None = None) -> bool:
        """Force a new download of the bulk metadata archive.

        The previous archive is kept until the new download has completed, so
        a failed or interrupted refresh never leaves the user without an index.
        """
        for path in (self._pickle_path, self._meta_path):
            try:
                os.unlink(path)
            except OSError:
                pass
        self.loaded = False
        self.error = None
        self.packages.clear()
        self.provides.clear()
        ok = self.load(max_age=0)
        if reporter:
            if ok:
                reporter.log(f"AUR index refreshed: {len(self.packages)} packages")
            else:
                reporter.warning(self.error or "AUR refresh failed")
        return ok

    def search(self, query: str, limit: int = 40) -> list[AurRecord]:
        """Substring search over name/description/provides, ranked by relevance."""
        query = (query or "").strip().lower()
        if not query or not self.loaded:
            return []
        matches: list[tuple[int, float, AurRecord]] = []
        for record in self.packages.values():
            name = record.name.lower()
            if query in name:
                rank = 0 if name == query else (1 if name.startswith(query) else 2)
            elif query in (record.description or "").lower():
                rank = 3
            elif any(query == provide.split("=")[0].lower() for provide in record.provides):
                rank = 4
            else:
                continue
            matches.append((rank, -record.popularity, record))
        matches.sort(key=lambda item: (item[0], item[1], item[2].name))
        return [record for _rank, _pop, record in matches[:limit]]

    def rpc_info(self, names: list[str]) -> list[AurRecord]:
        """Exact-name fallback query (small number of packages)."""
        if not names:
            return []
        query = urllib.parse.urlencode([("arg[]", name) for name in names])
        url = f"{AUR_RPC}/info?{query}"
        try:
            request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                payload = json.load(response)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            self.error = f"AUR RPC failed: {exc}"
            return []
        records = []
        for raw in payload.get("results", []):
            records.append(AurRecord(
                name=raw.get("Name", ""),
                version=raw.get("Version", ""),
                description=raw.get("Description") or "",
                maintainer=raw.get("Maintainer"),
                out_of_date=raw.get("OutOfDate"),
                provides=list(raw.get("Provides") or []),
                depends=list(raw.get("Depends") or []),
                popularity=float(raw.get("Popularity") or 0.0),
            ))
        return records


def resolve_with_aur(plan, index: AurIndex, installed: set[str],  # noqa: ANN001
                     reporter: Reporter | None = None) -> int:
    """Move resolvable unresolved dependencies to the AUR bucket.

    Returns the number of newly resolved dependencies.
    """
    resolved_count = 0
    if not index.loaded:
        index.load()
    if not index.packages:
        return 0

    for item in list(plan.unresolved):
        candidates = []
        if item.aur_hint:
            candidates.append(item.aur_hint)
        raw = item.raw
        if ".so" not in raw:
            candidates.append(raw.split()[0])
        record = index.resolve_name(candidates)
        if record is None:
            record = index.resolve_soname(raw)
        if record is None:
            continue
        item.arch_name = record.name
        item.repo = "AUR"
        item.source = "aur"
        item.installed = record.name in installed
        item.note = f"AUR {record.version}" + (f" · {record.description[:60]}" if record.description else "")
        plan.aur_depends.append(record.name)
        if record.name not in plan.depends:
            plan.depends.append(record.name)
        plan.resolved.append(item)
        plan.unresolved.remove(item)
        resolved_count += 1
        if reporter:
            reporter.log(f"AUR: {item.raw} → {record.name}")

    plan.depends.sort()
    plan.aur_depends = sorted(dict.fromkeys(plan.aur_depends))
    if resolved_count and reporter:
        reporter.log(f"resolved {resolved_count} dependencies via the AUR")
    return resolved_count


def aur_native_alternative(pkgname: str, index: AurIndex) -> AurRecord | None:
    if not index.loaded:
        index.load()
    return index.get(pkgname)
