#!/usr/bin/env python3
"""Auto-discover ikuaiapp plugin releases, audit them, sync to plugin-hub Release, and rebuild plugins.json."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import posixpath
import re
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import build_index, public_audit  # noqa: E402

DEFAULT_ORG = "ikuaiapp"
DEFAULT_RELEASE_REPO = "ikuaiapp/plugin-hub"
DEFAULT_RELEASE_TAG = "v1.0.0"
DEFAULT_EXCLUDED_REPOS = frozenset(
    {
        "ikuaiapp/plugin-hub",
        "ikuaiapp/plugin-store",
        "ikuaiapp/q3000",
        "ikuaiapp/reinstall",
        "ikuaiapp/ikuai-plus",
    }
)
INNER_SENSITIVE_FILENAMES = frozenset({"hosts.yml", ".env", ".netrc", "id_rsa", "id_ed25519", "id_ecdsa"})
INNER_SENSITIVE_SUFFIXES = frozenset(
    {
        ".key",
        ".p12",
        ".pfx",
        ".sqlite",
        ".sqlite-wal",
        ".sqlite-shm",
        ".sqlite-journal",
        ".sqlite3",
        ".sqlite3-wal",
        ".sqlite3-shm",
        ".sqlite3-journal",
        ".db",
        ".db-wal",
        ".db-shm",
        ".db-journal",
        ".bak",
        ".backup",
    }
)
REAL_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN (?:[A-Z ]+ )?" + r"PRIVATE KEY(?: BLOCK)?-----[\r\n]+[A-Za-z0-9+/=\r\n]{40,}-----END ",
    re.ASCII,
)
# Inner archive content audit enforces real secrets/credentials/tokens/host-paths/real PEM keys,
# while allowing legitimate router plugin LAN/VPN/Docker RFC1918 subnet defaults and JS library
# PEM header string constants.
ARCHIVE_SKIP_RULE_NAMES = frozenset(
    {
        "private RFC1918 192.168 IP",
        "private RFC1918 10.x IP",
        "private RFC1918 172.16-31 IP",
        "private key block",
    }
)
ARCHIVE_CONTENT_RULES = tuple(
    (name, pat) for name, pat in public_audit.CONTENT_RULES if name not in ARCHIVE_SKIP_RULE_NAMES
) + (("private key material", REAL_PRIVATE_KEY_RE),)


class SyncHubError(Exception):
    """Raised when syncing plugin-hub fails due to security, audit, or command errors."""


class NonPluginReleaseError(Exception):
    """Raised when a repository release is not an installable iKuai plugin package."""


@dataclass
class InspectedPlugin:
    name: str
    alias: str
    version: str
    description: str
    manufacturer: str
    releasenotes: str
    only_offline_install: bool
    arch: list[str]
    compat: list[str]
    icon_bytes: bytes
    sha256: str
    size: int


def _validate_png_bytes(data: bytes, label: str) -> None:
    if not data:
        raise SyncHubError(f"{label}: icon file is empty")
    if len(data) > build_index.MAX_ICON_BYTES:
        raise SyncHubError(f"{label}: icon exceeds {build_index.MAX_ICON_BYTES} bytes ({len(data)} bytes)")
    if not data.startswith(build_index.PNG_MAGIC):
        raise SyncHubError(f"{label}: invalid PNG magic header")
    if len(data) < 33 or data[12:16] != b"IHDR":
        raise SyncHubError(f"{label}: missing PNG IHDR chunk")
    ihdr_len = struct.unpack(">I", data[8:12])[0]
    if ihdr_len != 13:
        raise SyncHubError(f"{label}: invalid PNG IHDR length {ihdr_len}")
    width, height = struct.unpack(">II", data[16:24])
    if width <= 0 or height <= 0:
        raise SyncHubError(f"{label}: invalid PNG dimensions {width}x{height}")


def _infer_arch_compat(
    asset_name: str,
    metadata: dict[str, Any],
    existing: dict[str, Any] | None,
    *,
    single_tarball: bool = True,
) -> tuple[list[str], list[str]]:
    try:
        filename_arch = build_index.detect_asset_arch(asset_name)
    except build_index.BuildIndexError as exc:
        raise SyncHubError(str(exc)) from exc

    meta_arches: list[str] | None = None
    arch_val = metadata.get("arch")
    try:
        if isinstance(arch_val, list) and arch_val:
            meta_arches = build_index.normalize_arch_list(arch_val, f"{asset_name}.metadata.arch")
        elif isinstance(arch_val, str) and arch_val.strip():
            meta_arches = [build_index.normalize_arch(arch_val, f"{asset_name}.metadata.arch")]
    except build_index.BuildIndexError as exc:
        raise SyncHubError(str(exc)) from exc

    if single_tarball and meta_arches == ["all"]:
        arch = ["all"]
    elif filename_arch is not None:
        arch = [filename_arch]
    elif meta_arches is not None:
        if len(meta_arches) != 1:
            raise SyncHubError(
                f"{asset_name}: filename must specify an architecture when metadata.json lists multiple arches ({meta_arches!r})"
            )
        arch = meta_arches
    elif single_tarball and existing and isinstance(existing.get("arch"), list) and len(existing["arch"]) == 1:
        try:
            arch = build_index.normalize_arch_list(existing["arch"], f"{asset_name}.existing.arch")
        except build_index.BuildIndexError as exc:
            raise SyncHubError(str(exc)) from exc
    else:
        arch = ["x64"]

    compat_val = metadata.get("compat")
    if isinstance(compat_val, list) and compat_val:
        compat = [str(x).strip() for x in compat_val if str(x).strip()]
    elif isinstance(compat_val, str) and compat_val.strip():
        compat = [compat_val.strip()]
    elif existing and isinstance(existing.get("compat"), list) and existing["compat"]:
        compat = list(existing["compat"])
    elif "3.7.26" in asset_name:
        compat = ["3.7.26"]
    else:
        compat = ["3.7.x"]
    return arch, compat


def _check_safe_member_path(name: str, *, is_link: bool = False, linkname: str = "") -> str:
    if not name or "\x00" in name or "\\" in name:
        raise SyncHubError(f"unsafe tar member path: {name!r}")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        raise SyncHubError(f"control character in tar member path: {name!r}")
    cleaned = name
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if cleaned.startswith("/") or ".." in cleaned.split("/"):
        raise SyncHubError(f"path traversal in tar member: {name!r}")
    norm = posixpath.normpath(cleaned)
    if norm == "." and cleaned in ("", ".", "./"):
        return "."
    if norm.startswith("/") or norm == ".." or norm.startswith("../"):
        raise SyncHubError(f"path escapes package root: {name!r}")

    if is_link:
        if not linkname or "\x00" in linkname or linkname.startswith("/"):
            raise SyncHubError(f"unsafe link target in {name!r}: {linkname!r}")
        parent = posixpath.dirname(norm)
        joined = posixpath.normpath(posixpath.join(parent, linkname)) if parent else posixpath.normpath(linkname)
        if joined.startswith("/") or joined == ".." or joined.startswith("../"):
            raise SyncHubError(f"link target escapes package root in {name!r}: {linkname!r}")
    return norm


def _archive_text_findings(label: str, text: str) -> list[str]:
    return [f"{label}: {rule_name}" for rule_name, pattern in ARCHIVE_CONTENT_RULES if pattern.search(text)]


def _archive_bytes_findings(label: str, raw_bytes: bytes) -> list[str]:
    findings: list[str] = []
    seen: set[str] = set()

    def _record(items: list[str]) -> None:
        for item in items:
            if item not in seen:
                seen.add(item)
                findings.append(item)

    _record(_archive_text_findings(label, raw_bytes.decode("utf-8", errors="replace")))
    if b"\x00" in raw_bytes:
        _record(_archive_text_findings(label, raw_bytes.decode("utf-16-le", errors="ignore")))
        _record(_archive_text_findings(label, raw_bytes.decode("utf-16-be", errors="ignore")))
        _record(_archive_text_findings(label, raw_bytes.replace(b"\x00", b"").decode("latin-1", errors="replace")))
    return findings


def _inner_filename_findings(norm_path: str) -> list[str]:
    findings: list[str] = []
    p = Path(norm_path)
    lower = p.name.lower()
    if (
        lower in INNER_SENSITIVE_FILENAMES
        or lower.startswith(".env.")
        or any(s.lower() in INNER_SENSITIVE_SUFFIXES for s in p.suffixes)
    ):
        findings.append(f"{norm_path}: sensitive filename inside plugin archive")
    for rule_name, pattern in ARCHIVE_CONTENT_RULES:
        if pattern.search(norm_path):
            findings.append(f"{norm_path}: sensitive filename ({rule_name})")
    return findings


def inspect_plugin_tarball(
    tar_path: Path,
    *,
    asset_name: str,
    existing: dict[str, Any] | None = None,
    single_tarball: bool = True,
) -> InspectedPlugin:
    if tar_path.is_symlink() or not tar_path.is_file():
        raise SyncHubError(f"tarball missing or symlinked: {tar_path}")

    actual_size = tar_path.stat().st_size
    if actual_size <= 0:
        raise SyncHubError(f"tarball is empty: {tar_path}")
    actual_sha = build_index.sha256_file(tar_path)

    has_install_sh = False
    metadata_members: list[tuple[str, tarfile.TarInfo]] = []
    reg_members: dict[str, tarfile.TarInfo] = {}
    audit_findings: list[str] = []

    try:
        with tarfile.open(tar_path, "r:gz") as tf:
            for member in tf.getmembers():
                is_link = member.issym() or member.islnk()
                norm = _check_safe_member_path(member.name, is_link=is_link, linkname=member.linkname)
                if norm == ".":
                    continue
                if member.isdev() or member.ischr() or member.isblk() or member.isfifo():
                    raise SyncHubError(f"forbidden special file in archive: {norm}")
                parts = norm.split("/")
                if norm == "install.sh" or (len(parts) == 2 and parts[1] == "install.sh"):
                    if member.isreg():
                        has_install_sh = True
                if (len(parts) == 2 and parts == ["html", "metadata.json"]) or (
                    len(parts) == 3 and parts[1:] == ["html", "metadata.json"]
                ):
                    if member.isreg():
                        metadata_members.append((norm, member))
                if member.isreg():
                    reg_members[norm] = member
                    audit_findings.extend(_inner_filename_findings(norm))
                    if member.size <= public_audit.MAX_FILE_BYTES:
                        extracted = tf.extractfile(member)
                        if extracted is not None:
                            data = extracted.read(public_audit.MAX_FILE_BYTES + 1)
                            if not data.startswith(public_audit.ELF_MAGIC):
                                audit_findings.extend(_archive_bytes_findings(norm, data))

            if not has_install_sh or len(metadata_members) != 1:
                raise NonPluginReleaseError(
                    f"{asset_name}: not a valid iKuai plugin package (install.sh={has_install_sh}, metadata_count={len(metadata_members)})"
                )

            meta_norm, meta_member = metadata_members[0]
            meta_file = tf.extractfile(meta_member)
            if meta_file is None:
                raise SyncHubError(f"unable to read {meta_norm} from {asset_name}")
            try:
                metadata = json.loads(meta_file.read(public_audit.MAX_FILE_BYTES).decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise SyncHubError(f"invalid metadata.json in {asset_name}: {exc}") from exc
            if not isinstance(metadata, dict):
                raise SyncHubError(f"metadata.json must be a JSON object in {asset_name}")

            name = build_index.strip_invisible(str(metadata.get("name", "")))
            if not build_index.NAME_RE.match(name):
                raise SyncHubError(f"invalid metadata.json name {name!r} in {asset_name}")
            if name in build_index.FORBIDDEN_PLUGIN_NAMES:
                raise NonPluginReleaseError(
                    f"{asset_name}: internal store package {name!r} is excluded from online hub"
                )
            version = build_index.strip_invisible(str(metadata.get("version", "")))
            if not version:
                raise SyncHubError(f"empty metadata.json version in {asset_name}")
            alias = build_index.strip_invisible(str(metadata.get("alias") or name))
            description = build_index.strip_invisible(str(metadata.get("description") or alias))
            manufacturer = build_index.strip_invisible(str(metadata.get("manufacturer", "")))
            releasenotes = build_index.strip_invisible(str(metadata.get("releasenotes", "")))
            if "onlyOfflineInstall" in metadata:
                only_offline = build_index.normalize_bool(
                    metadata["onlyOfflineInstall"], f"{name}.onlyOfflineInstall"
                )
            elif "only_offline_install" in metadata:
                only_offline = build_index.normalize_bool(
                    metadata["only_offline_install"], f"{name}.only_offline_install"
                )
            elif existing and "only_offline_install" in existing:
                only_offline = build_index.normalize_bool(
                    existing["only_offline_install"], f"{name}.only_offline_install"
                )
            else:
                only_offline = False

            html_dir = posixpath.dirname(meta_norm)
            icon_norm = posixpath.join(html_dir, f"{name}.png")
            icon_member = reg_members.get(icon_norm)
            if icon_member is None:
                raise SyncHubError(f"{asset_name}: missing regular icon file {icon_norm}")
            icon_file = tf.extractfile(icon_member)
            if icon_file is None:
                raise SyncHubError(f"{asset_name}: unable to extract {icon_norm}")
            icon_bytes = icon_file.read(build_index.MAX_ICON_BYTES + 1)
            _validate_png_bytes(icon_bytes, f"{asset_name}:{icon_norm}")

    except (tarfile.TarError, EOFError, OSError) as exc:
        raise SyncHubError(f"failed reading tarball {tar_path}: {exc}") from exc

    audit_findings.extend(
        public_audit.text_findings(
            f"{asset_name}:metadata.json",
            json.dumps(
                {
                    "name": name,
                    "alias": alias,
                    "description": description,
                    "manufacturer": manufacturer,
                    "releasenotes": releasenotes,
                },
                ensure_ascii=False,
            ),
        )
    )
    if audit_findings:
        joined = "; ".join(audit_findings[:10])
        raise SyncHubError(f"desensitization audit failed for {asset_name}: {joined}")

    arch, compat = _infer_arch_compat(asset_name, metadata, existing, single_tarball=single_tarball)
    return InspectedPlugin(
        name=name,
        alias=alias,
        version=version,
        description=description,
        manufacturer=manufacturer,
        releasenotes=releasenotes,
        only_offline_install=only_offline,
        arch=arch,
        compat=compat,
        icon_bytes=icon_bytes,
        sha256=actual_sha,
        size=actual_size,
    )


def _collect_release_assets(assets: list[dict[str, Any]]) -> list[tuple[dict[str, Any], dict[str, Any] | None]]:
    tarballs = [
        a
        for a in assets
        if isinstance(a.get("name"), str)
        and a["name"].endswith(".tar.gz")
        and build_index.ASSET_RE.match(a["name"])
        and ".." not in a["name"]
    ]
    if not tarballs:
        return []
    tarballs.sort(key=lambda a: (0 if "-ikuai-" in a["name"] else 1, a["name"]))
    assets_by_name = {
        a["name"]: a for a in assets if isinstance(a.get("name"), str)
    }
    return [(tb, assets_by_name.get(f"{tb['name']}.sha256")) for tb in tarballs]


def _choose_release_asset(assets: list[dict[str, Any]]) -> tuple[dict[str, Any], dict[str, Any] | None] | None:
    collected = _collect_release_assets(assets)
    return collected[0] if collected else None


def _existing_asset_expectations(existing: dict[str, Any]) -> dict[str, tuple[int, str]] | None:
    raw_packages = existing.get("packages")
    if isinstance(raw_packages, dict) and raw_packages:
        expected: dict[str, tuple[int, str]] = {}
        for pkg in raw_packages.values():
            if not isinstance(pkg, dict):
                return None
            pkg_name = pkg.get("asset_name")
            pkg_size = pkg.get("size")
            pkg_sha = pkg.get("sha256")
            if not isinstance(pkg_name, str) or not isinstance(pkg_sha, str) or isinstance(pkg_size, bool) or not isinstance(pkg_size, int):
                return None
            expected[pkg_name] = (pkg_size, pkg_sha)
        return expected if expected else None
    asset_name = existing.get("asset_name")
    size = existing.get("size")
    sha256 = existing.get("sha256")
    if isinstance(asset_name, str) and isinstance(sha256, str) and not isinstance(size, bool) and isinstance(size, int):
        return {asset_name: (size, sha256)}
    return None


def _bump_patch_version(version: str) -> str:
    m = re.match(r"^(\d+)\.(\d+)\.(\d+)\Z", version.strip())
    if not m:
        raise SyncHubError(f"invalid SemVer VERSION: {version!r}")
    major, minor, patch = int(m.group(1)), int(m.group(2)), int(m.group(3))
    return f"{major}.{minor}.{patch + 1}"


def _run_gh(gh_bin: str, args: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run([gh_bin, *args], capture_output=True, text=True)
    if check and proc.returncode != 0:
        raise SyncHubError(f"gh {' '.join(args)} failed ({proc.returncode}): {proc.stderr.strip() or proc.stdout.strip()}")
    return proc


class _LiveProvider:
    def __init__(self, gh_bin: str) -> None:
        self.gh_bin = gh_bin

    def list_repos(self, org: str) -> list[dict[str, Any]]:
        proc = _run_gh(
            self.gh_bin,
            ["repo", "list", org, "--limit", "200", "--json", "name,nameWithOwner,visibility,isArchived"],
        )
        data = json.loads(proc.stdout)
        if not isinstance(data, list):
            raise SyncHubError("unexpected output from gh repo list")
        return data

    def get_latest_release(self, repo: str) -> dict[str, Any] | None:
        proc = _run_gh(
            self.gh_bin,
            ["release", "view", "--repo", repo, "--json", "tagName,isDraft,isPrerelease,assets"],
            check=False,
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").lower()
            if "release not found" in err or "not found" in err:
                return None
            raise SyncHubError(f"gh release view --repo {repo} failed: {proc.stderr.strip() or proc.stdout.strip()}")
        doc = json.loads(proc.stdout)
        if doc.get("isDraft") or doc.get("isPrerelease"):
            return None
        return doc

    def download_asset(self, repo: str, tag: str, asset_name: str, dest_dir: Path) -> Path:
        _run_gh(
            self.gh_bin,
            [
                "release",
                "download",
                tag,
                "--repo",
                repo,
                "--pattern",
                asset_name,
                "--dir",
                str(dest_dir),
                "--clobber",
            ],
        )
        target = dest_dir / asset_name
        if not target.is_file():
            raise SyncHubError(f"downloaded asset missing: {target}")
        return target

    def upload_release_assets(self, release_repo: str, release_tag: str, files: list[Path]) -> None:
        _run_gh(
            self.gh_bin,
            [
                "release",
                "upload",
                release_tag,
                *[str(f) for f in files],
                "--repo",
                release_repo,
                "--clobber",
            ],
        )


class _OfflineProvider:
    def __init__(self, offline_dir: Path) -> None:
        self.offline_dir = offline_dir.resolve()
        self.uploaded: list[tuple[str, str, list[str]]] = []

    def list_repos(self, org: str) -> list[dict[str, Any]]:
        repos_file = self.offline_dir / "repos.json"
        if not repos_file.is_file():
            raise SyncHubError(f"missing offline repos.json: {repos_file}")
        return json.loads(repos_file.read_text(encoding="utf-8"))

    def get_latest_release(self, repo: str) -> dict[str, Any] | None:
        short_name = repo.split("/", 1)[-1]
        rel_file = self.offline_dir / "releases" / f"{short_name}.json"
        if not rel_file.is_file():
            return None
        doc = json.loads(rel_file.read_text(encoding="utf-8"))
        if doc.get("isDraft") or doc.get("isPrerelease"):
            return None
        return doc

    def download_asset(self, repo: str, tag: str, asset_name: str, dest_dir: Path) -> Path:
        short_name = repo.split("/", 1)[-1]
        src = self.offline_dir / "assets" / short_name / asset_name
        if not src.is_file():
            raise SyncHubError(f"missing offline asset: {src}")
        dst = dest_dir / asset_name
        shutil.copy2(src, dst)
        return dst

    def upload_release_assets(self, release_repo: str, release_tag: str, files: list[Path]) -> None:
        self.uploaded.append((release_repo, release_tag, [f.name for f in files]))


def _update_sources_manifest(
    manifest_path: Path,
    *,
    catalog_sources: dict[str, Any],
    catalog_version: str,
    release_repo: str,
    release_tag: str,
    icon_hashes: dict[str, str],
) -> None:
    if manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    else:
        manifest = {"target": {}, "upstream": {"plugins": {}, "mirrors": {}, "pending_private_repos": []}}

    manifest.setdefault("target", {})["catalog_version"] = catalog_version
    upstream = manifest.setdefault("upstream", {})
    plugins_map: dict[str, Any] = upstream.get("plugins", {})
    if not isinstance(plugins_map, dict):
        plugins_map = {}

    new_plugins_map: dict[str, Any] = {}
    for entry in catalog_sources["sources"]:
        if entry.get("visibility") != "public":
            continue
        pname = entry["name"]
        prev = plugins_map.get(pname, {})
        entry_release_repo = entry.get("release_repo", release_repo)
        entry_release_tag = entry.get("release_tag", release_tag)
        entry_arch = entry.get("arch", ["x64"])
        raw_packages = entry.get("packages")
        if isinstance(raw_packages, dict) and raw_packages:
            manifest_packages = {
                arch_key: {
                    "asset_name": pkg["asset_name"],
                    "download_url": (
                        f"https://github.com/{pkg.get('release_repo', entry_release_repo)}"
                        f"/releases/download/{pkg.get('release_tag', entry_release_tag)}/{pkg['asset_name']}"
                    ),
                    "sha256": pkg["sha256"],
                    "size": pkg["size"],
                }
                for arch_key, pkg in raw_packages.items()
            }
        else:
            primary_arch = entry_arch[0] if isinstance(entry_arch, list) and entry_arch else "x64"
            manifest_packages = {
                primary_arch: {
                    "asset_name": entry["asset_name"],
                    "download_url": (
                        f"https://github.com/{entry_release_repo}"
                        f"/releases/download/{entry_release_tag}/{entry['asset_name']}"
                    ),
                    "sha256": entry["sha256"],
                    "size": entry["size"],
                }
            }
        record = {
            "repo": entry["repo"],
            "source_visibility": entry.get("source_visibility", "public"),
            "release_repo": entry_release_repo,
            "release_tag": entry_release_tag,
            "tag": entry["tag"],
            "version": entry["version"],
            "arch": entry_arch,
            "asset_name": entry["asset_name"],
            "download_url": (
                f"https://github.com/{entry_release_repo}"
                f"/releases/download/{entry_release_tag}/{entry['asset_name']}"
            ),
            "sha256": entry["sha256"],
            "size": entry["size"],
            "packages": manifest_packages,
        }
        if isinstance(prev.get("icon_source_relpath"), str):
            record["icon_source_relpath"] = prev["icon_source_relpath"]
        record["icon_sha256"] = icon_hashes.get(pname, prev.get("icon_sha256", ""))
        new_plugins_map[pname] = record

    upstream["plugins"] = new_plugins_map
    upstream["mirrors"] = catalog_sources["mirrors"]
    upstream["pending_private_repos"] = [
        entry["repo"] for entry in catalog_sources["sources"] if entry.get("visibility") == "private_pending"
    ]
    build_index._atomic_write_text(manifest_path, json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")


def _escape_md_cell(text: Any) -> str:
    return " ".join(str(text).split()).replace("|", "\\|")


def _format_human_size(size: int) -> str:
    if size >= 1024 * 1024:
        return f"`{size:,} B` (~{size / (1024 * 1024):.1f} MiB)"
    if size >= 1024:
        return f"`{size:,} B` (~{round(size / 1024)} KiB)"
    return f"`{size:,} B`"


def _update_readme_table(
    readme_path: Path,
    *,
    catalog_sources: dict[str, Any],
    release_tag: str,
) -> None:
    if not readme_path.is_file() or readme_path.is_symlink():
        return
    original = readme_path.read_text(encoding="utf-8")
    public_entries = [e for e in catalog_sources["sources"] if e.get("visibility") == "public"]
    count = len(public_entries)

    lines = [
        f"- **已收录的插件（全部 {count} 款 `ikuaiapp` 插件，统一托管于 `ikuaiapp/plugin-hub` Release `{release_tag}`）**：",
        "",
        "| 插件内部名 (`name`) | 显示名称 (`alias`) | 上游源码仓库 (`repo`) | 源码可见性 | 当前版本 / Tag | 兼容固件 | 安装包大小 | 说明 |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for entry in public_entries:
        src_vis = entry.get("source_visibility", "public")
        vis_cell = "`PUBLIC`" if src_vis == "public" else "`PRIVATE`（Release 同步收录）"
        compat_cell = ", ".join(f"`{_escape_md_cell(c)}`" for c in entry.get("compat", []))
        lines.append(
            "| "
            + " | ".join(
                [
                    f"`{_escape_md_cell(entry['name'])}`",
                    _escape_md_cell(entry.get("alias", entry["name"])),
                    f"`{_escape_md_cell(entry['repo'])}`",
                    vis_cell,
                    f"`{_escape_md_cell(entry['version'])}` / `{_escape_md_cell(entry['tag'])}`",
                    compat_cell,
                    _format_human_size(int(entry["size"])),
                    _escape_md_cell(entry.get("description", "")),
                ]
            )
            + " |"
        )
    replacement_block = "\n".join(lines) + "\n"

    table_re = re.compile(
        r"- \*\*已收录的插件（全部 \d+ 款 `ikuaiapp` 插件，统一托管于 `ikuaiapp/plugin-hub` Release `[^`]+`）\*\*：\n\n"
        r"\| 插件内部名 \(`name`\) \|[^\n]*\n"
        r"\|[-|]+\|\n"
        r"(?:\|[^\n]*\n)+"
    )
    updated, subs = table_re.subn(lambda _m: replacement_block, original, count=1)
    if subs == 0:
        return
    updated = re.sub(r"全部 \d+ 款插件", f"全部 {count} 款插件", updated)
    updated = re.sub(r"全部 \d+ 条", f"全部 {count} 条", updated)
    if updated != original:
        build_index._atomic_write_text(readme_path, updated)


def sync_hub(
    *,
    repo_root: Path = REPO_ROOT,
    org: str = DEFAULT_ORG,
    release_repo: str = DEFAULT_RELEASE_REPO,
    release_tag: str = DEFAULT_RELEASE_TAG,
    dry_run: bool = False,
    force: bool = False,
    upload_release: bool = False,
    bump_version: bool = False,
    offline_dir: Path | None = None,
    gh_bin: str | None = None,
) -> dict[str, Any]:
    repo_root = repo_root.resolve()
    sources_path = repo_root / "catalog_sources.json"
    output_path = repo_root / "plugins.json"
    manifest_path = repo_root / "SOURCES.json"
    version_path = repo_root / "VERSION"
    icons_dir = repo_root / "icons"

    catalog = build_index._load_json(sources_path, "catalog_sources.json")
    sources = catalog.get("sources")
    if not isinstance(sources, list):
        raise SyncHubError("catalog_sources.json 'sources' must be a list")

    excluded = set(DEFAULT_EXCLUDED_REPOS)
    extra_excluded = catalog.get("excluded_repos")
    if isinstance(extra_excluded, list):
        excluded.update(str(item).strip() for item in extra_excluded if str(item).strip())

    if offline_dir is not None:
        provider: _LiveProvider | _OfflineProvider = _OfflineProvider(offline_dir)
    else:
        resolved_gh = gh_bin or os.environ.get("GH_BIN", "").strip() or shutil.which("gh")
        if not resolved_gh:
            raise SyncHubError("gh CLI binary not found in PATH or GH_BIN")
        provider = _LiveProvider(resolved_gh)

    by_repo: dict[str, int] = {
        str(entry["repo"]).lower(): idx for idx, entry in enumerate(sources) if isinstance(entry, dict) and entry.get("repo")
    }

    repos = provider.list_repos(org)
    repos_sorted = sorted(
        (r for r in repos if isinstance(r, dict) and isinstance(r.get("nameWithOwner"), str)),
        key=lambda r: r["nameWithOwner"].lower(),
    )

    added: list[dict[str, Any]] = []
    updated: list[dict[str, Any]] = []
    visibility_updated: list[dict[str, str]] = []
    skipped: list[dict[str, str]] = []
    metadata_changed = False

    with tempfile.TemporaryDirectory(prefix="plugin-hub-sync-") as td:
        tmp_dir = Path(td)
        for repo_idx, repo_info in enumerate(repos_sorted):
            full_name = repo_info["nameWithOwner"]
            if full_name.lower() in {x.lower() for x in excluded}:
                skipped.append({"repo": full_name, "reason": "excluded"})
                continue
            if repo_info.get("isArchived"):
                skipped.append({"repo": full_name, "reason": "archived"})
                continue

            src_vis = "public" if str(repo_info.get("visibility", "")).upper() == "PUBLIC" else "private"
            existing_idx = by_repo.get(full_name.lower())
            existing = sources[existing_idx] if existing_idx is not None else None
            if existing is not None and existing.get("visibility") == "disabled":
                skipped.append({"repo": full_name, "reason": "disabled"})
                continue

            rel = provider.get_latest_release(full_name)
            if rel is None:
                skipped.append({"repo": full_name, "reason": "no_published_release"})
                continue

            tag_name = str(rel.get("tagName", "")).strip()
            if not tag_name or not build_index.TAG_RE.match(tag_name) or ".." in tag_name:
                skipped.append({"repo": full_name, "reason": f"invalid_tag:{tag_name}"})
                continue

            assets = rel.get("assets")
            if not isinstance(assets, list):
                skipped.append({"repo": full_name, "reason": "no_assets"})
                continue

            collected_assets = _collect_release_assets(assets)
            if not collected_assets:
                skipped.append({"repo": full_name, "reason": "no_tar_gz_asset"})
                continue

            repo_tmp_dir = tmp_dir / f"repo_{repo_idx}"
            repo_tmp_dir.mkdir(parents=True, exist_ok=True)

            if existing is not None and not force:
                expected_assets = _existing_asset_expectations(existing)
                same_coords = (
                    existing.get("tag") == tag_name
                    and expected_assets is not None
                    and len(expected_assets) == len(collected_assets)
                    and all(
                        str(a_info["name"]) in expected_assets
                        and int(a_info.get("size", 0)) == expected_assets[str(a_info["name"])][0]
                        for a_info, _ in collected_assets
                    )
                )
                if same_coords and expected_assets is not None:
                    sidecar_match = True
                    for a_info, s_info in collected_assets:
                        a_name = str(a_info["name"])
                        expected_sha = expected_assets[a_name][1]
                        if s_info is not None:
                            sidecar_file = provider.download_asset(full_name, tag_name, str(s_info["name"]), repo_tmp_dir)
                            sidecar_digest, sidecar_target = build_index.parse_sha256_sidecar(
                                sidecar_file.read_text(encoding="utf-8"), str(sidecar_file)
                            )
                            if sidecar_digest != expected_sha or sidecar_target != a_name:
                                sidecar_match = False
                                break
                    if sidecar_match:
                        if existing.get("source_visibility") != src_vis:
                            if not dry_run:
                                existing["source_visibility"] = src_vis
                                metadata_changed = True
                            visibility_updated.append({"repo": full_name, "name": existing["name"], "source_visibility": src_vis})
                        else:
                            skipped.append({"repo": full_name, "reason": "up_to_date"})
                        continue

            inspected_by_arch: dict[str, tuple[str, Path, InspectedPlugin]] = {}
            non_plugin_errors: list[str] = []
            single_tarball = len(collected_assets) == 1

            for asset_info, sidecar_info in collected_assets:
                asset_name = str(asset_info["name"])
                tar_path = provider.download_asset(full_name, tag_name, asset_name, repo_tmp_dir)
                if sidecar_info is not None:
                    sidecar_file = provider.download_asset(full_name, tag_name, str(sidecar_info["name"]), repo_tmp_dir)
                    sidecar_digest, sidecar_target = build_index.parse_sha256_sidecar(
                        sidecar_file.read_text(encoding="utf-8"), str(sidecar_file)
                    )
                    if sidecar_target != asset_name or sidecar_digest != build_index.sha256_file(tar_path):
                        raise SyncHubError(f"{full_name}: upstream .sha256 verification failed for {asset_name}")

                try:
                    inspected_pkg = inspect_plugin_tarball(
                        tar_path,
                        asset_name=asset_name,
                        existing=existing,
                        single_tarball=single_tarball,
                    )
                except NonPluginReleaseError as exc:
                    non_plugin_errors.append(str(exc))
                    continue

                if len(inspected_pkg.arch) != 1:
                    raise SyncHubError(
                        f"{full_name}: tarball {asset_name} resolved to unexpected arch list {inspected_pkg.arch!r}"
                    )
                pkg_arch = inspected_pkg.arch[0]
                if pkg_arch in inspected_by_arch:
                    prev_asset = inspected_by_arch[pkg_arch][0]
                    raise SyncHubError(
                        f"{full_name}: duplicate architecture {pkg_arch!r} in release ({prev_asset} and {asset_name})"
                    )
                for prev_asset, _prev_path, prev_inspected in inspected_by_arch.values():
                    if prev_inspected.name != inspected_pkg.name:
                        raise SyncHubError(
                            f"{full_name}: mismatched plugin name across release tarballs "
                            f"({prev_asset}: {prev_inspected.name!r} != {asset_name}: {inspected_pkg.name!r})"
                        )
                    if prev_inspected.version != inspected_pkg.version:
                        raise SyncHubError(
                            f"{full_name}: mismatched plugin version across release tarballs "
                            f"({prev_asset}: {prev_inspected.version!r} != {asset_name}: {inspected_pkg.version!r})"
                        )
                inspected_by_arch[pkg_arch] = (asset_name, tar_path, inspected_pkg)

            if not inspected_by_arch:
                reason = non_plugin_errors[0] if non_plugin_errors else "no valid plugin tarballs"
                skipped.append({"repo": full_name, "reason": f"non_plugin:{reason}"})
                continue

            if "all" in inspected_by_arch and len(inspected_by_arch) > 1:
                raise SyncHubError(
                    f"{full_name}: release cannot mix 'all' tarball with architecture-specific tarballs "
                    f"({sorted(inspected_by_arch)!r})"
                )

            ordered_arches = [
                arch_key for arch_key in build_index.CANONICAL_ARCH_ORDER if arch_key in inspected_by_arch
            ]
            primary_arch = build_index.select_primary_arch(ordered_arches)
            primary_asset_name, _primary_tar_path, inspected = inspected_by_arch[primary_arch]

            merged_compat: list[str] = []
            for arch_key in ordered_arches:
                for item in inspected_by_arch[arch_key][2].compat:
                    if item not in merged_compat:
                        merged_compat.append(item)

            if existing is None and any(
                isinstance(e, dict) and e.get("name") == inspected.name for e in sources
            ):
                raise SyncHubError(
                    f"{full_name}: plugin name {inspected.name!r} collides with existing catalog entry"
                )

            packages_entry: dict[str, dict[str, Any]] = {
                arch_key: {
                    "asset_name": inspected_by_arch[arch_key][0],
                    "sha256": inspected_by_arch[arch_key][2].sha256,
                    "size": inspected_by_arch[arch_key][2].size,
                }
                for arch_key in ordered_arches
            }

            new_entry: dict[str, Any] = {
                "name": inspected.name,
                "alias": inspected.alias,
                "repo": full_name,
                "visibility": "public",
                "tag": tag_name,
                "version": inspected.version,
                "arch": ordered_arches,
                "compat": merged_compat,
                "description": inspected.description,
                "manufacturer": inspected.manufacturer,
                "releasenotes": inspected.releasenotes,
                "only_offline_install": inspected.only_offline_install,
                "asset_name": primary_asset_name,
                "sha256": inspected.sha256,
                "size": inspected.size,
                "packages": packages_entry,
                "icon": f"icons/{inspected.name}.png",
            }
            if existing is not None and isinstance(existing.get("local_source"), dict):
                if existing.get("sha256") == inspected.sha256:
                    new_entry["local_source"] = existing["local_source"]
            new_entry["source_visibility"] = src_vis
            new_entry["release_repo"] = release_repo
            new_entry["release_tag"] = release_tag

            icon_dest = icons_dir / f"{inspected.name}.png"
            if existing is not None and not force:
                existing_without_vis = {k: v for k, v in existing.items() if k != "source_visibility"}
                new_without_vis = {k: v for k, v in new_entry.items() if k != "source_visibility"}
                icon_unchanged = icon_dest.is_file() and not icon_dest.is_symlink() and icon_dest.read_bytes() == inspected.icon_bytes
                if existing_without_vis == new_without_vis and icon_unchanged:
                    if existing.get("source_visibility") != src_vis:
                        if not dry_run:
                            existing["source_visibility"] = src_vis
                            metadata_changed = True
                        visibility_updated.append({"repo": full_name, "name": existing["name"], "source_visibility": src_vis})
                    else:
                        skipped.append({"repo": full_name, "reason": "up_to_date"})
                    continue

            if upload_release and not dry_run:
                upload_files: list[Path] = []
                for arch_key in ordered_arches:
                    pkg_asset_name, pkg_tar_path, pkg_inspected = inspected_by_arch[arch_key]
                    sha_sidecar_path = repo_tmp_dir / f"{pkg_asset_name}.sha256"
                    sha_sidecar_path.write_text(f"{pkg_inspected.sha256}  {pkg_asset_name}\n", encoding="utf-8")
                    upload_files.extend([pkg_tar_path, sha_sidecar_path])
                provider.upload_release_assets(release_repo, release_tag, upload_files)

            if existing is None:
                added.append({"repo": full_name, "name": inspected.name, "tag": tag_name, "version": inspected.version, "arch": ordered_arches})
            else:
                updated.append({"repo": full_name, "name": inspected.name, "tag": tag_name, "version": inspected.version, "arch": ordered_arches})

            if not dry_run:
                if icons_dir.is_symlink():
                    raise SyncHubError(f"refusing symlinked icons directory: {icons_dir}")
                build_index._atomic_write_bytes(icon_dest, inspected.icon_bytes)
                if existing_idx is not None:
                    sources[existing_idx] = new_entry
                else:
                    by_repo[full_name.lower()] = len(sources)
                    sources.append(new_entry)
                metadata_changed = True

        plugins_changed = bool(added or updated)
        if not dry_run and metadata_changed:
            current_ver = version_path.read_text(encoding="utf-8").strip() if version_path.is_file() else "1.0.0"
            if bump_version and plugins_changed:
                current_ver = _bump_patch_version(current_ver)
                build_index._atomic_write_text(version_path, f"{current_ver}\n")

            build_index._atomic_write_text(
                sources_path, json.dumps(catalog, ensure_ascii=False, indent=2) + "\n"
            )
            icon_hashes = {
                entry["name"]: hashlib.sha256((icons_dir / f"{entry['name']}.png").read_bytes()).hexdigest()
                for entry in sources
                if entry.get("visibility") == "public" and (icons_dir / f"{entry['name']}.png").is_file()
            }
            _update_sources_manifest(
                manifest_path,
                catalog_sources=catalog,
                catalog_version=current_ver,
                release_repo=release_repo,
                release_tag=release_tag,
                icon_hashes=icon_hashes,
            )
            build_index.build_index(
                sources_path=sources_path,
                output_path=output_path,
                repo_root=repo_root,
            )
            _update_readme_table(
                repo_root / "README.md",
                catalog_sources=catalog,
                release_tag=release_tag,
            )

    return {
        "changed": bool(added or updated or visibility_updated),
        "plugins_changed": bool(added or updated),
        "dry_run": dry_run,
        "added": added,
        "updated": updated,
        "visibility_updated": visibility_updated,
        "skipped": skipped,
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=REPO_ROOT, help="Path to plugin-hub repository root")
    parser.add_argument("--org", default=DEFAULT_ORG, help="GitHub organization/owner to scan")
    parser.add_argument("--release-repo", default=DEFAULT_RELEASE_REPO, help="Target repository hosting plugin assets")
    parser.add_argument("--release-tag", default=DEFAULT_RELEASE_TAG, help="Target release tag hosting plugin assets")
    parser.add_argument("--dry-run", action="store_true", help="Inspect and report changes without modifying files or releases")
    parser.add_argument("--force", action="store_true", help="Force re-download and re-index even when tag/asset/sha256 match")
    parser.add_argument("--upload-release", action="store_true", help="Upload new/updated plugin tarballs and .sha256 to hub release")
    parser.add_argument("--bump-version", action="store_true", help="Increment VERSION patch number when plugins are added/updated")
    parser.add_argument("--offline-dir", type=Path, default=None, help="Offline fixture directory for deterministic tests")
    parser.add_argument("--gh-bin", default=None, help="Explicit path to gh CLI binary")
    parser.add_argument("--json", action="store_true", help="Print JSON summary")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        summary = sync_hub(
            repo_root=args.root,
            org=args.org,
            release_repo=args.release_repo,
            release_tag=args.release_tag,
            dry_run=args.dry_run,
            force=args.force,
            upload_release=args.upload_release,
            bump_version=args.bump_version,
            offline_dir=args.offline_dir,
            gh_bin=args.gh_bin,
        )
    except (SyncHubError, build_index.BuildIndexError, OSError, json.JSONDecodeError) as exc:
        print(f"sync_hub error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print(
            f"sync_hub complete: changed={summary['changed']}, "
            f"added={len(summary['added'])}, updated={len(summary['updated'])}, "
            f"visibility_updated={len(summary['visibility_updated'])}, skipped={len(summary['skipped'])}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
