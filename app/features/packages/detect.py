"""Linux distribution / architecture detection and package-manager selection.

APT (Debian/Ubuntu) is the highest-priority target, followed by RPM-based
distributions and APK, with language managers (pip/uv, npm/pnpm, Cargo)
available on any distribution.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import Any

from app.features.packages.errors import PackageDetectionError, PackageManagerMismatch
from app.features.packages.schemas import PackageManager

# A command runner returns the captured stdout of a sandbox command.
CommandRunner = Callable[[str], Awaitable[str]]

DEBIAN_IDS = {
    "debian",
    "ubuntu",
    "linuxmint",
    "pop",
    "raspbian",
    "kali",
    "elementary",
    "zorin",
    "mx",
    "devuan",
}
RPM_IDS = {
    "fedora",
    "rhel",
    "centos",
    "rocky",
    "almalinux",
    "ol",
    "oracle",
    "amzn",
    "sles",
    "opensuse",
    "opensuse-leap",
    "opensuse-tumbleweed",
}
APK_IDS = {"alpine"}
LANGUAGE_MANAGERS = {"pip", "uv", "npm", "pnpm", "cargo"}

ARCH_ALIASES = {
    "x86_64": "amd64",
    "amd64": "amd64",
    "x64": "amd64",
    "aarch64": "arm64",
    "arm64": "arm64",
    "armv7l": "armhf",
    "armv6l": "armhf",
    "i386": "i386",
    "i686": "i386",
    "x86": "i386",
}

_ARCH_MARKER = "__AGENTMESH_ARCH__"


@dataclass(frozen=True)
class TargetInfo:
    """Resolved target metadata used by download, bundle and install steps."""

    os: str
    distro: str
    arch: str
    manager: PackageManager
    codename: str | None = None
    id_like: str = ""
    detected: bool = True
    raw: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "os": self.os,
            "distro": self.distro,
            "codename": self.codename,
            "arch": self.arch,
            "manager": self.manager,
            "id_like": self.id_like,
            "detected": self.detected,
        }


def normalize_arch(value: str) -> str:
    """Normalize common uname architectures to distribution package architectures."""

    key = (value or "").strip().lower()
    return ARCH_ALIASES.get(key, key)


def parse_os_release(text: str) -> dict[str, str]:
    """Parse the key=value format of /etc/os-release."""

    values: dict[str, str] = {}
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, raw = line.partition("=")
        value = raw.strip().strip('"').strip("'")
        values[key.strip().upper()] = value
    return values


def select_manager(os_id: str, id_like: str = "") -> PackageManager:
    """Select the native package manager for a Linux distribution."""

    os_id = (os_id or "").strip().lower()
    family = {part.strip().lower() for part in (id_like or "").split() if part.strip()}
    family.add(os_id)
    if family & APK_IDS:
        return "apk"
    if family & RPM_IDS:
        return "rpm"
    if family & DEBIAN_IDS:
        return "apt"
    # Unknown distributions get the most common target; callers can override it.
    return "apt"


def _family_ids(target: TargetInfo) -> set[str]:
    ids = {target.os.lower(), target.distro.lower()}
    ids.update(part.strip().lower() for part in target.id_like.split() if part.strip())
    return ids


def assert_manager_compatible(manager: PackageManager, target: TargetInfo) -> None:
    """Reject manager/distribution combinations that cannot work."""

    if manager in LANGUAGE_MANAGERS:
        return
    ids = _family_ids(target)
    required = {"apt": DEBIAN_IDS, "rpm": RPM_IDS, "apk": APK_IDS}[manager]
    if not (ids & required):
        raise PackageManagerMismatch(
            f"Package manager '{manager}' is not compatible with {target.distro} "
            f"({target.os}); native managers for this distribution: "
            f"{select_manager(target.os, target.id_like)}.",
            details={"manager": manager, "target": target.as_dict()},
        )


def with_manager(target: TargetInfo, manager: PackageManager | None) -> TargetInfo:
    """Apply an explicit manager override after validating compatibility."""

    if manager is None:
        return target
    assert_manager_compatible(manager, target)
    return replace(target, manager=manager)


def target_from_override(
    data: dict[str, Any], manager_override: PackageManager | None = None
) -> TargetInfo:
    """Build target metadata from an explicit client override."""

    os_id = str(data.get("os") or "").strip().lower()
    distro = str(data.get("distro") or os_id).strip() or os_id
    codename = str(data.get("codename") or "").strip() or None
    arch = normalize_arch(str(data.get("arch") or ""))
    manager = manager_override or data.get("manager") or select_manager(os_id)
    target = TargetInfo(
        os=os_id,
        distro=distro,
        codename=codename,
        arch=arch,
        manager=manager,  # type: ignore[arg-type]
        detected=False,
    )
    return with_manager(target, manager_override)


async def detect_target(
    run: CommandRunner, manager_override: PackageManager | None = None
) -> TargetInfo:
    """Detect distribution and architecture via the bridge command adapter."""

    command = (
        "cat /etc/os-release 2>/dev/null || cat /etc/redhat-release 2>/dev/null; "
        f"printf '\\n{_ARCH_MARKER}\\n'; uname -m 2>/dev/null"
    )
    stdout = await run(command)
    release_text, _, arch_text = stdout.partition(_ARCH_MARKER)
    info = parse_os_release(release_text)
    os_id = (info.get("ID") or info.get("ID_LIKE") or "").strip().lower()
    arch_raw = ""
    for line in arch_text.splitlines():
        candidate = line.strip()
        if candidate:
            arch_raw = candidate
            break

    if not os_id:
        raise PackageDetectionError(
            "Could not detect the sandbox Linux distribution. Provide an explicit "
            "'target' (os, arch, manager) instead.",
            details={"stdout_preview": stdout[:500]},
        )

    distro = info.get("PRETTY_NAME") or info.get("ID") or os_id
    target = TargetInfo(
        os=os_id.split()[0],
        distro=distro.strip('"'),
        codename=(info.get("VERSION_CODENAME") or "").strip() or None,
        arch=normalize_arch(arch_raw),
        manager=select_manager(os_id, info.get("ID_LIKE", "")),
        id_like=info.get("ID_LIKE", ""),
        raw=release_text.strip()[:1000],
    )
    return with_manager(target, manager_override)
