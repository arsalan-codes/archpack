"""Dependency resolution against the local pacman databases.

Strategy (best -> worst):

1. ELF ``DT_NEEDED`` sonames are matched against the soname ``provides``
   exported by Arch packages (``libgtk-3.so=0-64``). This is exact, fast and
   needs no network access.
2. Remaining explicit Debian dependencies are translated with a curated table
   plus conservative name heuristics.
3. Anything left over is surfaced to the user instead of being written into
   ``.PKGINFO`` (a bogus dependency would make the package uninstallable).
"""

from __future__ import annotations

import os
import pickle
import re
import time
from dataclasses import dataclass, field

from .control import ControlFile
from .elf import ElfInfo, needed_sonames, own_sonames, soname_parts

DEB_ARCH_TO_ARCH = {
    "amd64": "x86_64",
    "i386": "i686",
    "i486": "i686",
    "i586": "i686",
    "i686": "i686",
    "arm64": "aarch64",
    "armhf": "armv7h",
    "armel": "armv7h",
    "arm": "armv7h",
    "powerpc": "powerpc",
    "ppc64el": "powerpc64le",
    "riscv64": "riscv64",
    "s390x": "s390x",
    "all": "any",
}

# Debian package name -> Arch package name for the most common runtime deps.
DEBIAN_TO_ARCH = {
    "libc6": "glibc", "libc-bin": "glibc", "libc-dev-bin": "glibc",
    "libgcc-s1": "gcc-libs", "libgcc1": "gcc-libs", "libstdc++6": "gcc-libs",
    "zlib1g": "zlib", "libssl3": "openssl", "libssl3t64": "openssl",
    "libcrypto3": "openssl", "libssl1.1": "openssl-1.1",
    "libcurl4": "curl", "libcurl3-gnutls": "curl", "libcurl3": "curl",
    "libgtk-3-0": "gtk3", "libgtk-3-0t64": "gtk3", "libgtk-4-1": "gtk4",
    "libgtk2.0-0": "gtk2", "libgtk2.0-0t64": "gtk2",
    "libqt5core5a": "qt5-base", "libqt5gui5": "qt5-base",
    "libqt5widgets5": "qt5-base", "libqt5network5": "qt5-base",
    "libqt5dbus5": "qt5-base", "libqt5x11extras5": "qt5-x11extras",
    "libqt6core6": "qt6-base", "libqt6gui6": "qt6-base",
    "libqt6widgets6": "qt6-base", "libqt6network6": "qt6-base",
    "libnss3": "nss", "libnspr4": "nspr", "libnss3-tools": "nss",
    "libxss1": "libxss", "libxtst6": "libxtst",
    "libatspi2.0-0": "at-spi2-core", "libatk1.0-0": "at-spi2-core",
    "libatk-bridge2.0-0": "at-spi2-core",
    "libuuid1": "util-linux-libs", "libblkid1": "util-linux-libs",
    "libmount1": "util-linux-libs", "libfdisk1": "util-linux-libs",
    "libsecret-1-0": "libsecret", "libnotify4": "libnotify",
    "libappindicator3-1": "libappindicator-gtk3",
    "libappindicator1": "libappindicator-gtk3",
    "libayatana-appindicator3-1": "libayatana-appindicator",
    "xdg-utils": "xdg-utils", "libdrm2": "libdrm", "libgbm1": "mesa",
    "libxkbcommon0": "libxkbcommon", "libxkbcommon-x11-0": "libxkbcommon-x11",
    "libasound2": "alsa-lib", "libasound2t64": "alsa-lib",
    "libpulse0": "libpulse", "libcups2": "libcups",
    "libpango-1.0-0": "pango", "libpangocairo-1.0-0": "pango",
    "libcairo2": "cairo", "libcairo-gobject2": "cairo",
    "libgdk-pixbuf-2.0-0": "gdk-pixbuf2", "libgdk-pixbuf2.0-0": "gdk-pixbuf2",
    "libglib2.0-0": "glib2", "libglib2.0-0t64": "glib2",
    "libdbus-1-3": "dbus", "libexpat1": "expat", "libffi8": "libffi",
    "libpng16-16": "libpng", "libjpeg62-turbo": "libjpeg-turbo",
    "libwebp7": "libwebp", "libwebpdemux2": "libwebp", "libwebpmux3": "libwebp",
    "libsqlite3-0": "sqlite", "libxml2": "libxml2", "libxslt1.1": "libxslt",
    "python3": "python", "python3-minimal": "python", "python": "python",
    "perl": "perl", "bash": "bash", "libx11-6": "libx11", "libx11-xcb1": "libx11",
    "libxext6": "libxext", "libxrandr2": "libxrandr", "libxi6": "libxi",
    "libxcursor1": "libxcursor", "libxcomposite1": "libxcomposite",
    "libxdamage1": "libxdamage", "libxfixes3": "libxfixes",
    "libxrender1": "libxrender", "libxinerama1": "libxinerama",
    "libwayland-client0": "wayland", "libwayland-server0": "wayland",
    "libwayland-cursor0": "wayland", "libwayland-egl1": "wayland",
    "libegl1": "libglvnd", "libgl1": "libglvnd", "libgles2": "libglvnd",
    "libvulkan1": "vulkan-icd-loader", "libopenal1": "openal",
    "libudev1": "systemd-libs", "libsystemd0": "systemd-libs",
    "liblzma5": "xz", "libbz2-1.0": "bzip2", "libzstd1": "zstd",
    "liblz4-1": "lz4", "libncurses6": "ncurses", "libncursesw6": "ncurses",
    "libtinfo6": "ncurses", "libreadline8": "readline", "libpcre2-8-0": "pcre2",
    "libpcre3": "pcre", "libgmp10": "gmp", "libmpfr6": "mpfr", "libmpc3": "mpc",
    "libselinux1": "libselinux", "libcap2": "libcap", "libacl1": "acl",
    "libattr1": "attr", "libkrb5-3": "krb5", "libgssapi-krb5-2": "krb5",
    "libk5crypto3": "krb5", "libgnutls30": "gnutls", "libp11-kit0": "p11-kit",
    "libtasn1-6": "libtasn1", "libsasl2-2": "cyrus-sasl", "libldap-2.5-0": "libldap",
    "liblber-2.5-0": "libldap", "libpam0g": "pam", "libaudit1": "audit",
    "libcrypt1": "libxcrypt", "libice6": "libice", "libsm6": "libsm",
    "libfontconfig1": "fontconfig", "libfreetype6": "freetype2",
    "libharfbuzz0b": "harfbuzz", "libgraphite2-3": "graphite",
    "libepoxy0": "libepoxy", "libevdev2": "libevdev", "libinput10": "libinput",
    "libmtdev1": "mtdev", "libwacom9": "libwacom", "libwayland-client0": "wayland",
    "libxcb1": "libxcb", "libxcb-render0": "libxcb", "libxcb-shm0": "libxcb",
    "libxcb-util1": "xcb-util", "libxcb-keysyms1": "xcb-util-keysyms",
    "libxcb-image0": "xcb-util-image", "libxcb-icccm4": "xcb-util-wm",
    "libxcb-randr0": "libxcb", "libxcb-xinerama0": "libxcb",
    "libxcb-xkb1": "libxcb", "libxkbcommon0": "libxkbcommon",
    "libinput10": "libinput", "libdrm2": "libdrm",
    "libgbm1": "mesa", "libglapi-mesa": "mesa",
    "libgles2": "libglvnd", "libglx0": "libglvnd",
    "libopengl0": "libglvnd", "libegl-mesa0": "mesa",
    "libnvidia-gl": "nvidia-utils", "libcuda1": "cuda",
    "libva2": "libva", "libvdpau1": "libvdpau",
    "libx264-164": "x264", "libx265-199": "x265",
    "libavcodec60": "ffmpeg", "libavformat60": "ffmpeg",
    "libavutil58": "ffmpeg", "libswscale7": "ffmpeg",
    "libswresample4": "ffmpeg", "libavfilter9": "ffmpeg",
    "libtag1v5": "taglib", "libflac12": "flac", "libvorbis0a": "libvorbis",
    "libogg0": "libogg", "libopus0": "opus", "libmpg123-0": "mpg123",
    "libspeex1": "speex", "libtheora0": "libtheora",
}

# Debian dependencies that are always present on a working Arch system.
BASE_DEPS = {
    "libc6", "libc-bin", "libgcc-s1", "libgcc1", "libstdc++6",
    "base-files", "base-passwd", "dpkg", "debconf", "debconf-i18n",
    "multiarch-support", "libcrypt1", "libselinux1",
}

_IGNORE_DEPS = {
    "libc6", "libc-bin", "libgcc-s1", "libstdc++6", "zlib1g",
}

_SPDX_LICENSE_HINTS = (
    ("GPL-3", ("gnu general public license", "version 3")),
    ("GPL-2.0", ("gnu general public license", "version 2")),
    ("LGPL", ("gnu lesser general public license",)),
    ("MIT", ("mit license",)),
    ("Apache-2.0", ("apache license",)),
    ("BSD-3-Clause", ("bsd 3-clause", "redistribution and use")),
    ("MPL-2.0", ("mozilla public license",)),
)


@dataclass
class Provider:
    name: str
    version: str
    repo: str
    provided_as: str
    installed: bool = False


# Arch does not export sonames for every library (notably glibc and X11), so
# keep a small fallback table for libraries that are not installed locally.
SYSTEM_SONAMES = {
    "libc.so.6": "glibc", "libm.so.6": "glibc", "libdl.so.2": "glibc",
    "libpthread.so.0": "glibc", "librt.so.1": "glibc", "libresolv.so.2": "glibc",
    "libanl.so.1": "glibc", "libmvec.so.1": "glibc", "libutil.so.1": "glibc",
    "libnsl.so.1": "glibc", "libcrypt.so.1": "libxcrypt",
    "ld-linux-x86-64.so.2": "glibc", "ld-linux.so.2": "glibc",
    "ld-linux-aarch64.so.1": "glibc",
    "libX11.so.6": "libx11", "libX11-xcb.so.1": "libx11",
    "libxcb.so.1": "libxcb", "libXau.so.6": "libxau", "libXdmcp.so.6": "libxdmcp",
    "libXext.so.6": "libxext", "libXrender.so.1": "libxrender",
    "libXrandr.so.2": "libxrandr", "libXfixes.so.3": "libxfixes",
    "libXcomposite.so.1": "libxcomposite", "libXdamage.so.1": "libxdamage",
    "libXcursor.so.1": "libxcursor", "libXi.so.6": "libxi",
    "libXinerama.so.1": "libxinerama", "libXss.so.1": "libxss",
    "libXtst.so.6": "libxtst", "libXxf86vm.so.1": "libxxf86vm",
    "libICE.so.6": "libice", "libSM.so.6": "libsm", "libXt.so.6": "libxt",
    "libfontconfig.so.1": "fontconfig", "libfreetype.so.6": "freetype2",
    "libharfbuzz.so.0": "harfbuzz", "libgraphite2.so.3": "graphite",
    "libpng16.so.16": "libpng", "libjpeg.so.8": "libjpeg-turbo",
    "libwebp.so.7": "libwebp", "libtiff.so.6": "libtiff",
    "libglib-2.0.so.0": "glib2", "libgobject-2.0.so.0": "glib2",
    "libgio-2.0.so.0": "glib2", "libgmodule-2.0.so.0": "glib2",
    "libxml2.so.2": "libxml2", "libxslt.so.1": "libxslt",
    "libdbus-1.so.3": "dbus", "libexpat.so.1": "expat", "libffi.so.8": "libffi",
    "libz.so.1": "zlib", "liblzma.so.5": "xz", "libbz2.so.1.0": "bzip2",
    "libzstd.so.1": "zstd", "liblz4.so.1": "lz4",
    "libssl.so.3": "openssl", "libcrypto.so.3": "openssl",
    "libcurl.so.4": "curl", "libnghttp2.so.14": "libnghttp2",
    "libnss3.so": "nss", "libnssutil3.so": "nss", "libsmime3.so": "nss",
    "libssl3.so": "nss", "libnspr4.so": "nspr", "libplc4.so": "nspr",
    "libplds4.so": "nspr", "libcups.so.2": "libcups",
    "libgbm.so.1": "mesa", "libdrm.so.2": "libdrm",
    "libEGL.so.1": "libglvnd", "libGL.so.1": "libglvnd",
    "libGLX.so.0": "libglvnd", "libGLdispatch.so.0": "libglvnd",
    "libGLESv2.so.2": "libglvnd", "libOpenGL.so.0": "libglvnd",
    "libvulkan.so.1": "vulkan-icd-loader",
    "libwayland-client.so.0": "wayland", "libwayland-cursor.so.0": "wayland",
    "libwayland-egl.so.1": "wayland", "libwayland-server.so.0": "wayland",
    "libxkbcommon.so.0": "libxkbcommon", "libxkbcommon-x11.so.0": "libxkbcommon-x11",
    "libpango-1.0.so.0": "pango", "libpangoft2-1.0.so.0": "pango",
    "libpangocairo-1.0.so.0": "pango", "libcairo.so.2": "cairo",
    "libcairo-gobject.so.2": "cairo", "libgdk_pixbuf-2.0.so.0": "gdk-pixbuf2",
    "libatk-1.0.so.0": "at-spi2-core", "libatk-bridge-2.0.so.0": "at-spi2-core",
    "libatspi.so.0": "at-spi2-core",
    "libappindicator3.so.1": "libappindicator-gtk3",
    "libayatana-appindicator3.so.1": "libayatana-appindicator",
    "libayatana-ido3-0.4.so.0": "libayatana-ido",
    "libayatana-indicator3.so.7": "libayatana-indicator",
    "libdbusmenu-glib.so.4": "libdbusmenu-glib",
    "libdbusmenu-gtk3.so.4": "libdbusmenu-gtk3",
    "libsecret-1.so.0": "libsecret", "libnotify.so.4": "libnotify",
    "libuuid.so.1": "util-linux-libs", "libblkid.so.1": "util-linux-libs",
    "libmount.so.1": "util-linux-libs", "libsystemd.so.0": "systemd-libs",
    "libudev.so.1": "systemd-libs", "libselinux.so.1": "libselinux",
    "libpcre2-8.so.0": "pcre2", "libpcre.so.3": "pcre",
    "libgcc_s.so.1": "libgcc", "libstdc++.so.6": "libstdc++",
    "libasound.so.2": "alsa-lib", "libpulse.so.0": "libpulse",
    "libva.so.2": "libva", "libvdpau.so.1": "libvdpau",
    "libudev.so.1": "systemd-libs", "libcap.so.2": "libcap",
    "libgnutls.so.30": "gnutls", "libp11-kit.so.0": "p11-kit",
    "libkrb5.so.3": "krb5", "libgssapi_krb5.so.2": "krb5",
    "libsasl2.so.2": "cyrus-sasl", "libldap.so.2": "libldap",
    "libpam.so.0": "pam", "libaudit.so.1": "audit",
}


@dataclass
class ResolvedRelation:
    raw: str
    kind: str
    arch_name: str | None = None
    repo: str | None = None
    installed: bool = False
    source: str = "unresolved"  # soname | exact | mapped | heuristic | bundled | unresolved
    alternatives: list[str] = field(default_factory=list)
    note: str = ""
    aur_hint: str | None = None


@dataclass
class DependencyPlan:
    depends: list[str] = field(default_factory=list)
    optdepends: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    replaces: list[str] = field(default_factory=list)
    provides: list[str] = field(default_factory=list)
    resolved: list[ResolvedRelation] = field(default_factory=list)
    unresolved: list[ResolvedRelation] = field(default_factory=list)
    bundled: list[str] = field(default_factory=list)
    aur_depends: list[str] = field(default_factory=list)
    sonames: dict[str, set[str]] = field(default_factory=dict)
    missing_from_system: list[str] = field(default_factory=list)

    @property
    def score_penalty(self) -> int:
        return min(45, len(self.unresolved) * 12)


class DepIndex:
    """In-memory index of sync + local pacman databases."""

    CACHE_VERSION = 4

    def __init__(self) -> None:
        self.packages: dict[str, dict[str, str]] = {}
        self.sonames: dict[tuple[str, str | None, int | None], list[dict[str, str]]] = {}
        self.virtuals: dict[str, list[str]] = {}
        self.file_sonames: dict[str, str] = {}
        self.installed: set[str] = set()
        self.installed_versions: dict[str, str] = {}
        self.available = False
        self.error: str | None = None

    # ------------------------------------------------------------------ build
    @classmethod
    def load(cls, cache_dir: str | None = None) -> "DepIndex":
        index = cls()
        db_signature = cls._db_signature()
        if cache_dir:
            cached = cls._load_cache(cache_dir, db_signature)
            if cached is not None:
                return cached
        index._build()
        if cache_dir and index.available:
            index._save_cache(cache_dir, db_signature)
        return index

    @staticmethod
    def _db_signature() -> tuple:
        signature = []
        for base in ("/var/lib/pacman/local", "/var/lib/pacman/sync"):
            try:
                stat = os.stat(base)
                signature.append((base, stat.st_mtime_ns))
            except OSError:
                signature.append((base, 0))
        return tuple(signature)

    @classmethod
    def _cache_path(cls, cache_dir: str) -> str:
        return os.path.join(cache_dir, f"dep-index-v{cls.CACHE_VERSION}.pkl")

    @classmethod
    def _load_cache(cls, cache_dir: str, signature: tuple) -> "DepIndex | None":
        path = cls._cache_path(cache_dir)
        try:
            with open(path, "rb") as handle:
                payload = pickle.load(handle)
            if payload.get("version") != cls.CACHE_VERSION:
                return None
            if tuple(payload.get("signature", ())) != signature:
                return None
            index = cls()
            index.packages = payload["packages"]
            index.sonames = payload["sonames"]
            index.virtuals = payload["virtuals"]
            index.file_sonames = payload.get("file_sonames", {})
            index.installed = set(payload["installed"])
            index.installed_versions = payload["installed_versions"]
            index.available = True
            return index
        except Exception:
            return None

    def _save_cache(self, cache_dir: str, signature: tuple) -> None:
        os.makedirs(cache_dir, exist_ok=True)
        path = self._cache_path(cache_dir)
        tmp = path + f".{os.getpid()}.tmp"
        try:
            with open(tmp, "wb") as handle:
                pickle.dump(
                    {
                        "version": self.CACHE_VERSION,
                        "signature": signature,
                        "packages": self.packages,
                        "sonames": self.sonames,
                        "virtuals": self.virtuals,
                        "file_sonames": self.file_sonames,
                        "installed": sorted(self.installed),
                        "installed_versions": self.installed_versions,
                    },
                    handle,
                    protocol=pickle.HIGHEST_PROTOCOL,
                )
            os.replace(tmp, path)
            current = os.path.basename(path)
            for name in os.listdir(cache_dir):
                if name.startswith("dep-index-v") and name.endswith(".pkl") and name != current:
                    try:
                        os.unlink(os.path.join(cache_dir, name))
                    except OSError:
                        pass
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    def _build(self) -> None:
        try:
            import pyalpm
        except Exception as exc:  # pragma: no cover
            self.error = f"pyalpm unavailable: {exc}"
            return

        started = time.time()
        try:
            handle = pyalpm.Handle("/", "/var/lib/pacman")
        except Exception as exc:
            self.error = f"cannot open pacman databases: {exc}"
            return

        try:
            for repo_name in ("core", "extra", "multilib"):
                try:
                    db = handle.register_syncdb(repo_name, pyalpm.SIG_DATABASE_OPTIONAL)
                except Exception:
                    continue
                for package in db.pkgcache:
                    self._add_package(package, repo_name, pyalpm)
        except Exception as exc:
            self.error = f"failed to read sync databases: {exc}"

        try:
            local = handle.get_localdb()
            for package in local.pkgcache:
                self.installed.add(package.name)
                self.installed_versions[package.name] = package.version
                for entry in package.files or []:
                    path = entry[0] if isinstance(entry, (tuple, list)) else str(entry)
                    basename = path.rsplit("/", 1)[-1]
                    if ".so" in basename:
                        self.file_sonames.setdefault(basename, package.name)
        except Exception:
            pass

        self.available = bool(self.packages)
        if not self.available and not self.error:
            self.error = "no pacman sync databases found"

    def _add_package(self, package, repo: str, pyalpm) -> None:  # noqa: ANN001
        record = {
            "name": package.name,
            "version": package.version,
            "repo": repo,
            "desc": package.desc or "",
        }
        self.packages[package.name] = record
        for provide in package.provides or []:
            self._add_provide(record, provide)
        # A package always provides its own name.
        self.virtuals.setdefault(package.name, []).append(package.name)

    def _add_provide(self, record: dict[str, str], provide: str) -> None:
        name, _, version = provide.partition("=")
        name = name.strip()
        version = version.strip() or None
        if ".so" in name:
            base = name
            soname_version: str | None = None
            bits: int | None = None
            if version:
                if version.endswith("-64") or version.endswith("-32"):
                    soname_version = version[:-3]
                    bits = int(version[-2:])
                else:
                    soname_version = version
            entry = {
                "name": record["name"],
                "version": record["version"],
                "repo": record["repo"],
                "provided_as": provide,
            }
            self.sonames.setdefault((base, soname_version, bits), []).append(entry)
            if soname_version is None:
                self.sonames.setdefault((base, None, None), []).append(entry)
        else:
            self.virtuals.setdefault(name, []).append(record["name"])

    # -------------------------------------------------------------- lookups
    def has_package(self, name: str) -> bool:
        return name in self.packages

    def package_info(self, name: str) -> dict[str, str] | None:
        return self.packages.get(name)

    def is_installed(self, name: str) -> bool:
        return name in self.installed

    def resolve_soname(self, soname: str, bits: int = 64) -> Provider | None:
        soname = soname.rsplit("/", 1)[-1]
        base, version = soname_parts(soname)
        candidates: list[dict[str, str]] = []
        for key in (
            (base, version, bits),
            (base, version, None),
            (base, None, bits),
            (base, None, None),
            (soname, None, None),
        ):
            candidates = self.sonames.get(key, [])
            if candidates:
                break
        if candidates:
            repo_priority = {"core": 0, "extra": 1, "multilib": 2}
            ordered = sorted(
                candidates,
                key=lambda item: (
                    0 if item["name"] in self.installed else 1,
                    repo_priority.get(item["repo"], 9),
                    item["name"],
                ),
            )
            best = ordered[0]
            return Provider(
                name=best["name"],
                version=best["version"],
                repo=best["repo"],
                provided_as=best["provided_as"],
                installed=best["name"] in self.installed,
            )

        owner = self.file_sonames.get(soname)
        if owner:
            provider = self._provider(owner, f"file owner of {soname}")
            if provider:
                return provider

        mapped = SYSTEM_SONAMES.get(soname)
        if mapped:
            provider = self._provider(mapped, f"known mapping for {soname}")
            if provider:
                return provider

        # Conservative heuristic for packages that export no sonames.
        base_name = base[3:] if base.startswith("lib") else base
        variants = [base, base_name, re.sub(r"\d+$", "", base_name)]
        for variant in variants:
            provider = self._provider(variant, f"guessed from {soname}")
            if provider:
                return provider
        return None

    def _provider(self, name: str, provided_as: str) -> Provider | None:
        record = self.packages.get(name)
        if record is not None:
            return Provider(
                name=name,
                version=record["version"],
                repo=record["repo"],
                provided_as=provided_as,
                installed=name in self.installed,
            )
        if name in self.installed:
            return Provider(
                name=name,
                version=self.installed_versions.get(name, "?"),
                repo="installed",
                provided_as=provided_as,
                installed=True,
            )
        return None

    def resolve_name(self, debian_name: str) -> tuple[str | None, str]:
        """Return (arch name, how) for a Debian package name."""
        name = debian_name.lower().strip()
        if name in self.packages:
            return name, "exact"
        mapped = DEBIAN_TO_ARCH.get(name)
        if mapped and mapped in self.packages:
            return mapped, "mapped"
        if mapped:
            return mapped, "mapped-missing"

        # libgtk-3-0t64 / libfoo1 / libfoo1.2 -> strip version-ish suffixes
        candidates: list[str] = []
        candidates.append(re.sub(r"t64$", "", name))
        candidates.append(re.sub(r"\d+(?:\.\d+)*$", "", name))
        candidates.append(re.sub(r"-dev$", "", name))
        candidates.append(re.sub(r"^lib32-", "", name))
        candidates.append(name.replace("_", "-"))
        candidates.append(re.sub(r"^python3-", "python-", name))
        if name.startswith("lib"):
            candidates.append(name[3:])
        for candidate in candidates:
            if candidate and candidate in self.packages:
                return candidate, "heuristic"
        return mapped if mapped else None, "unresolved"


def aur_hint_for_soname(soname: str) -> str | None:
    """Best-effort AUR package name for an unresolved soname."""
    base = soname.rsplit("/", 1)[-1]
    if ".so" in base:
        base = base.split(".so", 1)[0]
    base = re.sub(r"[-.]\d+(?:\.\d+)*$", "", base)
    base = re.sub(r"\d+$", "", base)
    base = base.lower().strip("-")
    return base or None


def _bits_for(infos: dict[str, ElfInfo], soname: str) -> int:
    bits = 64
    for info in infos.values():
        if soname in info.needed:
            bits = info.bits
            break
    return bits


def _resolve_soname_relations(infos: dict[str, ElfInfo], index: DepIndex,
                               plan: DependencyPlan) -> tuple[set[str], list[ResolvedRelation]]:
    """Resolve DT_NEEDED sonames; shared by the deb and rpm pipelines."""
    needed = needed_sonames(infos)
    owned = own_sonames(infos)
    plan.sonames = needed

    depends: set[str] = set()
    resolved: list[ResolvedRelation] = []

    for soname in sorted(needed):
        lookup = soname.rsplit("/", 1)[-1]
        if soname in owned or lookup in owned:
            continue
        provider = index.resolve_soname(lookup, _bits_for(infos, soname))
        if provider is not None:
            resolved.append(ResolvedRelation(
                raw=soname,
                kind="depend",
                arch_name=provider.name,
                repo=provider.repo,
                installed=provider.installed,
                source="soname",
                note=f"provided as {provider.provided_as}",
            ))
            depends.add(provider.name)
            continue

        bundled = any(os.path.basename(path) == lookup for path in infos)
        if bundled:
            plan.bundled.append(soname)
            resolved.append(ResolvedRelation(
                raw=soname, kind="depend", source="bundled",
                note="library is shipped inside the package",
            ))
            continue

        plan.unresolved.append(ResolvedRelation(
            raw=soname, kind="depend", source="unresolved",
            aur_hint=aur_hint_for_soname(soname),
            note="not provided by any enabled Arch repository",
        ))
    return depends, resolved


def resolve_dependencies(control: ControlFile, infos: dict[str, ElfInfo],
                         index: DepIndex,
                         keep_version_constraints: bool = False) -> DependencyPlan:
    plan = DependencyPlan()
    depends, resolved = _resolve_soname_relations(infos, index, plan)

    # 2. Explicit Debian dependencies.
    for field_name, kind in (("depends", "depend"), ("pre-depends", "depend")):
        for group in control.relations(field_name):
            if not group:
                continue
            choice: tuple[str, str] | None = None
            for relation in group:
                if relation.name in BASE_DEPS or relation.name in _IGNORE_DEPS:
                    choice = (None, "base")
                    break
                arch_name, how = index.resolve_name(relation.name)
                if arch_name and index.has_package(arch_name):
                    choice = (arch_name, how)
                    break
            if choice is None:
                plan.unresolved.append(ResolvedRelation(
                    raw=group[0].raw, kind=kind, source="unresolved",
                    alternatives=[relation.name for relation in group],
                    aur_hint=group[0].name,
                ))
                continue
            arch_name, how = choice
            if arch_name is None:
                resolved.append(ResolvedRelation(
                    raw=group[0].raw, kind=kind, source="base",
                    note="satisfied by the Arch base system",
                ))
                continue
            if arch_name in depends:
                continue
            depends.add(arch_name)
            relation = ResolvedRelation(
                raw=group[0].raw, kind=kind, arch_name=arch_name,
                repo=(index.package_info(arch_name) or {}).get("repo"),
                installed=index.is_installed(arch_name),
                source=how,
                alternatives=[item.name for item in group],
            )
            resolved.append(relation)

    # 3. Recommends -> optdepends.
    for group in control.relations("recommends"):
        if not group:
            continue
        for relation in group:
            arch_name, how = index.resolve_name(relation.name)
            if arch_name and index.has_package(arch_name):
                label = f"{arch_name}: recommended by {relation.name}"
                if label not in plan.optdepends:
                    plan.optdepends.append(label)
                resolved.append(ResolvedRelation(
                    raw=relation.raw, kind="optdepend", arch_name=arch_name,
                    repo=(index.package_info(arch_name) or {}).get("repo"),
                    installed=index.is_installed(arch_name), source=how,
                ))
                break

    # 4. Conflicts / Replaces (only when the translated name exists).
    for field_name, bucket in (("conflicts", plan.conflicts), ("breaks", plan.conflicts),
                               ("replaces", plan.replaces)):
        for group in control.relations(field_name):
            for relation in group:
                arch_name, _how = index.resolve_name(relation.name)
                if arch_name and index.has_package(arch_name) and arch_name not in bucket:
                    bucket.append(arch_name)

    plan.depends = sorted(depends)
    plan.resolved = resolved
    plan.unresolved = [item for item in plan.unresolved if item.raw]
    for dep in plan.depends:
        if not index.is_installed(dep):
            plan.missing_from_system.append(dep)
    return plan


# RPM capability names that are provided by the build/packaging system or by
# interpreters and therefore do not translate to an Arch package dependency.
_RPM_IGNORE_CAPABILITIES = {
    "rpmlib", "rtld", "config", "application", "mimehandler", "python",
    "perl", "ruby", "php", "mono", "java", "libtool", "debuginfo", "font",
    "user", "group", "modalias", "namespace", "rich", "meta",
}

_RPM_FILE_CAPABILITIES = {
    "/bin/sh": "bash", "/usr/bin/sh": "bash",
    "/bin/bash": "bash", "/usr/bin/bash": "bash",
    "/bin/env": "coreutils", "/usr/bin/env": "coreutils",
}


def normalize_rpm_capability(name: str) -> str | None:
    """Map an RPM capability string to a plain name, or ``None`` to ignore it."""
    name = name.strip()
    if not name:
        return None
    if name.startswith("pkgconfig(") and name.endswith(")"):
        return name[len("pkgconfig("):-1].strip() or None
    base = name.split("(", 1)[0].strip()
    if not base:
        return None
    if base.startswith("/"):
        mapped = _RPM_FILE_CAPABILITIES.get(base)
        if mapped:
            return mapped
        if base.startswith(("/usr/bin/python3", "/usr/bin/python")):
            return "python"
        if base.startswith("/usr/bin/perl"):
            return "perl"
        if base.startswith("/usr/bin/php"):
            return "php"
        if base.startswith("/usr/bin/ruby"):
            return "ruby"
        if base.startswith(("/usr/bin/awk", "/usr/bin/gawk")):
            return "gawk"
        return None
    lowered = base.lower()
    if lowered in _RPM_IGNORE_CAPABILITIES:
        return None
    if lowered.endswith((".src", ".debug", ".debuginfo")):
        return None
    return base


def resolve_rpm_dependencies(rpm, infos: dict[str, ElfInfo],  # noqa: ANN001
                             index: DepIndex) -> DependencyPlan:
    """Resolve an RPM's requires using the same Arch package index.

    ELF ``DT_NEEDED`` entries remain authoritative for shared libraries; RPM's
    capability list is used for non-soname requirements (interpreters,
    ``pkgconfig(...)`` names and plain package names).
    """
    plan = DependencyPlan()
    depends, resolved = _resolve_soname_relations(infos, index, plan)
    seen_names = set(depends)

    for requirement in rpm.requires:
        base = normalize_rpm_capability(requirement.name)
        if not base or base in seen_names:
            continue
        if base == rpm.name:
            continue
        if ".so" in base:
            # Libraries that are not in DT_NEEDED are usually optional
            # plugins loaded with dlopen(); skip them instead of producing a
            # package that pacman cannot satisfy.
            provider = index.resolve_soname(base, 64)
            if provider is None:
                continue
            if provider.name in depends:
                continue
            depends.add(provider.name)
            seen_names.add(base)
            resolved.append(ResolvedRelation(
                raw=requirement.name, kind="depend",
                arch_name=provider.name, repo=provider.repo,
                installed=provider.installed, source="soname",
                note="required by rpm metadata",
            ))
            continue

        arch_name, how = index.resolve_name(base)
        if not arch_name or not index.has_package(arch_name):
            continue
        if arch_name in depends:
            continue
        depends.add(arch_name)
        seen_names.add(base)
        resolved.append(ResolvedRelation(
            raw=requirement.name, kind="depend", arch_name=arch_name,
            repo=(index.package_info(arch_name) or {}).get("repo"),
            installed=index.is_installed(arch_name), source=how,
            note="required by rpm metadata",
        ))

    for recommendation in rpm.recommends:
        base = normalize_rpm_capability(recommendation.name)
        if not base:
            continue
        arch_name, how = index.resolve_name(base)
        if not arch_name or not index.has_package(arch_name):
            continue
        label = f"{arch_name}: recommended by rpm"
        if label not in plan.optdepends:
            plan.optdepends.append(label)
        resolved.append(ResolvedRelation(
            raw=recommendation.name, kind="optdepend", arch_name=arch_name,
            repo=(index.package_info(arch_name) or {}).get("repo"),
            installed=index.is_installed(arch_name), source=how,
        ))

    for conflict in rpm.conflicts:
        base = normalize_rpm_capability(conflict.name)
        if not base:
            continue
        arch_name, _how = index.resolve_name(base)
        if arch_name and index.has_package(arch_name) and arch_name not in plan.conflicts:
            plan.conflicts.append(arch_name)

    plan.depends = sorted(depends)
    plan.resolved = resolved
    plan.unresolved = [item for item in plan.unresolved if item.raw]
    for dep in plan.depends:
        if not index.is_installed(dep):
            plan.missing_from_system.append(dep)
    return plan


def detect_existing(pkgname: str, index: DepIndex) -> dict[str, str | bool | list[str] | None]:
    info = index.package_info(pkgname)
    similar = sorted(
        name for name in index.packages
        if name != pkgname and (name.startswith(pkgname) or pkgname in name)
    )[:6]
    return {
        "installed": index.is_installed(pkgname),
        "repo": info["repo"] if info else None,
        "repo_version": info["version"] if info else None,
        "similar": similar,
    }


def guess_license_from_text(text: str) -> str:
    lowered = text.lower()
    for spdx, tokens in _SPDX_LICENSE_HINTS:
        if all(token in lowered for token in tokens):
            return spdx
    return "custom"
