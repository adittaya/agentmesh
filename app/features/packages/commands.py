"""Shell command builders for package operations.

Every dynamic value is shell-quoted. Package names, versions, paths and plan
IDs are validated by the schema layer before they reach these helpers.
"""

from __future__ import annotations

import json
import re
import shlex
from typing import Any

from app.features.packages.schemas import PackageManager

_PRIVILEGE_PREFIX = (
    "if command -v sudo >/dev/null 2>&1; then SUDO=sudo; else SUDO=; fi; "
)


def q(value: object) -> str:
    """Shell-quote a dynamic value."""

    return shlex.quote(str(value))


def workdir_for(plan_id: str) -> str:
    """Deterministic scratch directory for a plan (plan IDs are validated)."""

    return f"/tmp/agentmesh-packages/{plan_id}"


def assemble_bundle_command(workdir: str, sha256: str) -> str:
    """Reassemble base64 chunks, verify the archive, and extract it."""

    if not re.fullmatch(r"[0-9a-f]{64}", sha256 or ""):
        raise ValueError("Invalid bundle checksum.")
    return (
        f"set -e; mkdir -p {q(workdir)}; "
        f": > {q(workdir + '/bundle.tar.gz')}; "
        f"for part in {q(workdir + '/parts')}/part-*.b64; do "
        f"base64 -d \"$part\" >> {q(workdir + '/bundle.tar.gz')}; done; "
        f"printf '%s  bundle.tar.gz\\n' {q(sha256)} | (cd {q(workdir)} && sha256sum -c -); "
        f"rm -rf {q(workdir + '/unpacked')}; "
        f"mkdir -p {q(workdir + '/unpacked')}; "
        f"tar -xzf {q(workdir + '/bundle.tar.gz')} -C {q(workdir + '/unpacked')}"
    )


def cleanup_command(workdir: str) -> str:
    return f"rm -rf {q(workdir)}"


def _artifact_paths(artifacts: list[str], unpacked_dir: str) -> list[str]:
    return [f"{unpacked_dir}/artifacts/{name}" for name in artifacts]


def offline_install_command(
    manager: PackageManager,
    artifacts: list[str],
    unpacked_dir: str,
    *,
    packages: list[dict[str, Any]] | None = None,
) -> str:
    """Build the offline installation command for the detected manager."""

    paths = _artifact_paths(artifacts, unpacked_dir)
    quoted = " ".join(q(path) for path in paths)
    artifact_dir = f"{unpacked_dir}/artifacts"
    packages = packages or []

    if manager == "apt":
        # --no-download plus empty source lists guarantee an offline install.
        return (
            _PRIVILEGE_PREFIX
            + "$SUDO env DEBIAN_FRONTEND=noninteractive apt-get install -y "
            "--no-download -o Dir::Etc::sourcelist=/dev/null "
            f"-o Dir::Etc::sourceparts=/dev/null {quoted}"
        )
    if manager == "rpm":
        return _PRIVILEGE_PREFIX + f"$SUDO rpm -Uvh --replacepkgs {quoted}"
    if manager == "apk":
        return (
            _PRIVILEGE_PREFIX
            + f"$SUDO apk add --no-network --allow-untrusted {quoted}"
        )
    if manager == "uv":
        return (
            "uv pip install --offline --no-index --no-deps "
            f"--find-links {q(artifact_dir)} {quoted}"
        )
    if manager == "pip":
        return (
            "python3 -m pip install --no-index --no-deps "
            f"--find-links {q(artifact_dir)} {quoted}"
        )
    if manager == "npm":
        return f"npm install --offline --no-audit --no-fund {quoted}"
    if manager == "pnpm":
        return f"pnpm add --offline {quoted}"
    if manager == "cargo":
        commands = []
        for item in packages:
            name = str(item.get("name") or "").strip()
            version = str(item.get("version") or "").strip()
            if not name:
                continue
            suffix = f" --version {q(version)}" if version else ""
            commands.append(
                f"CARGO_HOME={q(unpacked_dir + '/cargo')} cargo install --offline "
                f"--root {q(unpacked_dir + '/install')} {q(name)}{suffix}"
            )
        return "set -e; " + "; ".join(commands) if commands else "true"
    raise ValueError(f"Unsupported package manager: {manager}")


def status_command(manager: PackageManager, name: str) -> str:
    """Read-only command that reports whether a package is installed."""

    if manager == "apt":
        return f"dpkg-query -W -f='${{Status}} ${{Version}}\\n' {q(name)} 2>/dev/null || true"
    if manager == "rpm":
        return f"rpm -q --qf '%{{NAME}} %{{VERSION}}\\n' {q(name)} 2>/dev/null || true"
    if manager == "apk":
        return f"apk info -e {q(name)} >/dev/null 2>&1 && apk info {q(name)} | head -1 || true"
    if manager in {"pip", "uv"}:
        return f"python3 -m pip show {q(name)} 2>/dev/null | grep -E '^(Name|Version):' || true"
    if manager == "npm":
        return f"npm ls --depth=0 --json {q(name)} 2>/dev/null || true"
    if manager == "pnpm":
        return f"pnpm list --depth=0 --json {q(name)} 2>/dev/null || true"
    if manager == "cargo":
        return f"cargo install --list 2>/dev/null | grep -E '^{re.escape(name)} v' || true"
    raise ValueError(f"Unsupported package manager: {manager}")


def parse_status(manager: PackageManager, name: str, stdout: str) -> dict[str, Any]:
    """Interpret the output of :func:`status_command`."""

    text = (stdout or "").strip()
    if manager == "apt":
        installed = "install ok installed" in text
    elif manager == "rpm":
        installed = bool(text) and "not installed" not in text
    elif manager == "apk":
        installed = bool(text)
    elif manager in {"pip", "uv"}:
        installed = "Name:" in text
    elif manager in {"npm", "pnpm"}:
        try:
            payload = json.loads(text) if text else {}
            installed = isinstance(payload, dict) and name in payload.get("dependencies", {})
        except (TypeError, ValueError):
            installed = bool(text) and name in text
    elif manager == "cargo":
        installed = bool(text) and name in text
    else:  # pragma: no cover - guarded by schema Literal
        installed = bool(text)

    version = None
    match = re.search(r"^Version:\s*(.+)$", text, re.M)
    if match:
        version = match.group(1).strip()
    return {"installed": installed, "version": version, "raw": text[:4000]}


def simulate_command(manager: PackageManager, packages: list[dict[str, Any]]) -> str:
    """Dry-run command used by ``resolve_dependencies`` when no service is set."""

    specs: list[str] = []
    for item in packages:
        name = str(item.get("name") or "").strip()
        version = str(item.get("version") or "").strip()
        if not name:
            continue
        if manager in {"pip", "uv"} and version:
            specs.append(f"{name}=={version}")
        elif version:
            specs.append(f"{name}={version}" if manager == "apt" else f"{name}@{version}")
        else:
            specs.append(name)
    quoted = " ".join(q(spec) for spec in specs)

    if manager == "apt":
        return f"apt-get -s install {quoted} 2>/dev/null || true"
    if manager == "rpm":
        return f"dnf install --assumeno {quoted} 2>/dev/null || true"
    if manager == "apk":
        return f"apk add --simulate {quoted} 2>/dev/null || true"
    if manager == "pip":
        return f"python3 -m pip install --dry-run --ignore-installed {quoted} 2>/dev/null || true"
    if manager == "uv":
        return f"uv pip install --dry-run {quoted} 2>/dev/null || true"
    if manager == "npm":
        return f"npm install --dry-run --json {quoted} 2>/dev/null || true"
    if manager == "pnpm":
        return f"pnpm add --dry-run {quoted} 2>/dev/null || true"
    return f"echo 'Cargo dependency resolution requires an MCP download service: {quoted}'"


def _strip_version(token: str) -> str:
    """Best-effort removal of a trailing version from a package token."""

    match = re.match(r"^(.+?)-[0-9]", token)
    return match.group(1) if match else token


def parse_simulated_packages(
    manager: PackageManager, stdout: str, requested: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Parse a simulation into a normalized dependency list."""

    text = stdout or ""
    found: list[dict[str, Any]] = []
    if manager == "apt":
        for match in re.finditer(r"^Inst\s+(\S+)\s+\((\S+)", text, re.M):
            found.append({"name": match.group(1), "version": match.group(2)})
    elif manager == "rpm":
        for match in re.finditer(r"^\s*(?:Installing|Upgrading)\s*:\s*(\S+)", text, re.M):
            name = _strip_version(match.group(1))
            found.append({"name": name, "version": None})
    elif manager == "apk":
        for match in re.finditer(r"\(installing\)\s+(\S+)", text):
            found.append({"name": _strip_version(match.group(1)), "version": None})
    elif manager in {"pip", "uv"}:
        match = re.search(r"^Would install (.+)$", text, re.M)
        if match:
            for token in match.group(1).split():
                name, sep, version = token.rpartition("-")
                found.append(
                    {"name": name if sep else token, "version": version if sep else None}
                )
    if not found:
        # Dry-run output varies by distro/tool version; always keep the request.
        found = [{"name": str(item["name"]), "version": item.get("version")} for item in requested]

    deduped: dict[str, dict[str, Any]] = {}
    for item in found:
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        deduped.setdefault(name, {"name": name, "version": item.get("version")})
    return list(deduped.values())
