"""Offline package bundle format (tar.gz + signed manifest with SHA-256 sums)."""

from __future__ import annotations

import hashlib
import io
import json
import re
import tarfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.features.packages.detect import TargetInfo
from app.features.packages.errors import PackageBundleError

FORMAT = "agentmesh-package-bundle"
FORMAT_VERSION = 1
_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+@-]{0,179}$")


def safe_filename(name: str) -> str:
    """Return a flat, portable artifact filename (no paths or traversal)."""

    candidate = Path(str(name or "")).name.replace(" ", "_")
    candidate = "".join(char for char in candidate if ord(char) > 31 and char != "\\")
    if not _SAFE_NAME_RE.fullmatch(candidate):
        candidate = "artifact.bin"
    return candidate


@dataclass
class Artifact:
    """A downloaded package artifact with verified integrity metadata."""

    filename: str
    content: bytes
    package: str
    version: str | None = None
    sha256: str = ""
    size_bytes: int = 0

    def __post_init__(self) -> None:
        self.filename = safe_filename(self.filename)
        self.size_bytes = int(self.size_bytes or len(self.content))
        if not self.sha256:
            self.sha256 = hashlib.sha256(self.content).hexdigest()


def build_manifest(
    target: TargetInfo,
    packages: list[dict[str, Any]],
    artifacts: list[Artifact],
    *,
    include_dependencies: bool,
) -> dict[str, Any]:
    """Create the manifest stored inside the offline bundle."""

    return {
        "format": FORMAT,
        "version": FORMAT_VERSION,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "target": target.as_dict(),
        "packages": packages,
        "include_dependencies": bool(include_dependencies),
        "artifacts": [
            {
                "filename": item.filename,
                "sha256": item.sha256,
                "size_bytes": item.size_bytes,
                "package": item.package,
                "version": item.version,
            }
            for item in artifacts
        ],
        "checksums": {item.filename: item.sha256 for item in artifacts},
    }


def write_bundle(path: str | Path, manifest: dict[str, Any], artifacts: list[Artifact]) -> dict[str, Any]:
    """Write a reproducible tar.gz bundle and return its integrity metadata."""

    destination = Path(path)
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        manifest_bytes = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
        with tarfile.open(destination, "w:gz") as archive:
            info = tarfile.TarInfo("manifest.json")
            info.size = len(manifest_bytes)
            info.mode = 0o644
            archive.addfile(info, io.BytesIO(manifest_bytes))
            for item in artifacts:
                member = tarfile.TarInfo(f"artifacts/{item.filename}")
                member.size = len(item.content)
                member.mode = 0o644
                archive.addfile(member, io.BytesIO(item.content))
        destination.chmod(0o600)
        digest = hashlib.sha256(destination.read_bytes()).hexdigest()
        return {
            "path": str(destination),
            "sha256": digest,
            "size_bytes": destination.stat().st_size,
        }
    except OSError as exc:  # pragma: no cover - defensive boundary
        raise PackageBundleError(
            "Could not create the offline package bundle.",
            details={"error": type(exc).__name__},
        ) from exc


def verify_bundle(path: str | Path, expected_sha256: str) -> dict[str, Any]:
    """Verify the archive digest and every artifact checksum, then return the manifest."""

    source = Path(path)
    try:
        actual = hashlib.sha256(source.read_bytes()).hexdigest()
    except OSError as exc:  # pragma: no cover - defensive boundary
        raise PackageBundleError("Offline bundle is missing or unreadable.") from exc
    if expected_sha256 and actual != expected_sha256:
        raise PackageBundleError(
            "Offline bundle checksum mismatch; refusing to install.",
            details={"expected": expected_sha256, "actual": actual},
        )

    try:
        with tarfile.open(source, "r:gz") as archive:
            member = archive.extractfile("manifest.json")
            if member is None:
                raise PackageBundleError("Offline bundle has no manifest.json.")
            manifest = json.loads(member.read().decode("utf-8"))
            for artifact in manifest.get("artifacts", []):
                name = safe_filename(str(artifact.get("filename") or ""))
                expected = str(artifact.get("sha256") or "")
                entry = archive.extractfile(f"artifacts/{name}")
                if entry is None:
                    raise PackageBundleError(f"Bundle is missing artifact '{name}'.")
                if expected and hashlib.sha256(entry.read()).hexdigest() != expected:
                    raise PackageBundleError(f"Artifact checksum mismatch: {name}.")
    except (tarfile.TarError, ValueError, OSError) as exc:
        raise PackageBundleError(
            "Offline bundle is corrupt or has an invalid manifest.",
            details={"error": type(exc).__name__},
        ) from exc
    return manifest
