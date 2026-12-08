#!/usr/bin/env python3
"""Audited linux-next platform stack maintenance command line."""

from __future__ import annotations

import argparse
import email
import email.utils
import gzip
import hashlib
import html
import fnmatch
import json
import mailbox
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus, unquote, urlsplit, urlunsplit


SCHEMA_VERSION = 1
AI_RESOLUTION_CACHE_VERSION = 2
MAIL_APPLY_CACHE_VERSION = 2
DEFAULT_STATE_DIR = "state"
DEFAULT_WORKSPACE_DIR = "workspace"
DEFAULT_CACHE_DIR = "cache"
DEFAULT_MAINLINE_URL = "https://git.kernel.org/pub/scm/linux/kernel/git/torvalds/linux.git"
REFERENCE_PATCH_PREFIXES = ("FROMLIST", "PENDING", "WORKAROUND", "FIXUP")
ATOM_NAMESPACE = {"atom": "http://www.w3.org/2005/Atom"}
PATCH_SUBJECT_RE = re.compile(r"^\[[^]]*\bPATCH\b[^]]*\]", re.IGNORECASE)
PATCH_COUNTER_RE = re.compile(r"(?:^|\s)(\d+)\s*/\s*(\d+)(?:\s|$)")
PATCH_VERSION_RE = re.compile(r"(?:^|\s)v(\d+)(?:\s|$)", re.IGNORECASE)
MESSAGE_ID_RE = re.compile(r"<([^<>\s]+@[^<>\s]+)>")
LORE_MESSAGE_RE = re.compile(
    r"https?://(?:lore\.kernel\.org/[^/\s]+|patch\.msgid\.link)/([^/#?\s>]+)"
)
KERNEL_TAG_RE = re.compile(r"^v(\d+)\.(\d+)(?:-rc(\d+))?$")
REVIEW_TRAILERS = ("Reviewed-by", "Tested-by", "Acked-by")


@dataclass(frozen=True)
class Paths:
    root: Path
    profiles: Path
    state: Path
    workspace: Path
    cache: Path


@dataclass(frozen=True)
class Check:
    name: str
    status: str
    detail: str

    def as_dict(self) -> dict[str, str]:
        return {"name": self.name, "status": self.status, "detail": self.detail}


class AgentError(RuntimeError):
    pass


def redact_arg(value: str) -> str:
    if "://" not in value:
        return value
    parsed = urlsplit(value)
    host = parsed.hostname or ""
    if parsed.port:
        host = f"{host}:{parsed.port}"
    return urlunsplit((parsed.scheme, host, parsed.path, "", ""))


def parse_key_values(items: list[str]) -> dict[str, str]:
    values: dict[str, str] = {}
    for item in items:
        if "=" not in item:
            raise AgentError(f"expected key=value argument, got {item!r}")
        key, value = item.split("=", 1)
        key = key.strip()
        if not key:
            raise AgentError(f"empty key in argument {item!r}")
        values[key] = value.strip()
    return values


def parse_bool(value: str | bool | None, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    lowered = value.strip().lower()
    if lowered in {"1", "true", "yes", "y", "on"}:
        return True
    if lowered in {"0", "false", "no", "n", "off"}:
        return False
    raise AgentError(f"invalid boolean value {value!r}")


def repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def build_paths(root: Path) -> Paths:
    return Paths(
        root=root,
        profiles=root / "profiles",
        state=root / DEFAULT_STATE_DIR,
        workspace=root / DEFAULT_WORKSPACE_DIR,
        cache=root / DEFAULT_CACHE_DIR,
    )


def load_profile(paths: Paths, platform: str) -> dict[str, Any]:
    profile_path = paths.profiles / f"{platform}.json"
    if not profile_path.exists():
        raise AgentError(f"profile not found: {profile_path}")
    with profile_path.open("r", encoding="utf-8") as handle:
        profile = json.load(handle)
    if profile.get("platform") != platform:
        raise AgentError(
            f"profile platform mismatch: expected {platform!r}, got {profile.get('platform')!r}"
        )
    return profile


def detect_ai_tool() -> dict[str, Any] | None:
    selected = next(
        (
            (provider, executable)
            for provider in ("codex", "claude")
            if (executable := shutil.which(provider))
        ),
        None,
    )
    if not selected:
        return None
    provider, executable = selected
    if provider == "codex":
        command = [
            executable,
            "exec",
            "--ephemeral",
            "--sandbox",
            "workspace-write",
            "--color",
            "never",
            "-C",
            "{worktree}",
            "{prompt}",
        ]
    else:
        command = [
            executable,
            "-p",
            "{prompt}",
            "--permission-mode",
            "acceptEdits",
        ]
    return {
        "provider": provider,
        "command": command,
        "timeout_seconds": 900,
    }


def now_utc() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def run_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")


def run_id(platform: str, base: str, stamp: str) -> str:
    safe_base = base.replace("/", "-")
    return f"run_{platform}_{safe_base}_{stamp}"


def unique_run_path(workspace: Path, rid: str) -> tuple[str, Path]:
    candidate = workspace / rid
    suffix = 2
    while candidate.exists():
        candidate = workspace / f"{rid}-{suffix}"
        suffix += 1
    return candidate.name, candidate


def ensure_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    ensure_dir(path.parent)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
        raise


def write_text(path: Path, content: str) -> None:
    ensure_dir(path.parent)
    path.write_text(content, encoding="utf-8")


def parse_atom_entries(content: bytes) -> list[dict[str, str]]:
    try:
        root = ET.fromstring(content)
    except ET.ParseError as exc:
        raise AgentError(f"invalid lore Atom feed: {exc}") from exc
    entries: list[dict[str, str]] = []
    for node in root.findall("atom:entry", ATOM_NAMESPACE):
        link_node = node.find("atom:link[@rel='alternate']", ATOM_NAMESPACE)
        if link_node is None:
            link_node = node.find("atom:link", ATOM_NAMESPACE)
        link = link_node.get("href", "") if link_node is not None else ""
        entry_id = (node.findtext("atom:id", default="", namespaces=ATOM_NAMESPACE)).strip()
        message_id = message_id_from_text(link) or message_id_from_text(entry_id)
        if not message_id:
            continue
        author = node.find("atom:author", ATOM_NAMESPACE)
        entries.append(
            {
                "message_id": message_id,
                "subject": (node.findtext("atom:title", default="", namespaces=ATOM_NAMESPACE)).strip(),
                "updated": (node.findtext("atom:updated", default="", namespaces=ATOM_NAMESPACE)).strip(),
                "link": link,
                "author_name": (
                    author.findtext("atom:name", default="", namespaces=ATOM_NAMESPACE).strip()
                    if author is not None
                    else ""
                ),
                "author_email": (
                    author.findtext("atom:email", default="", namespaces=ATOM_NAMESPACE).strip()
                    if author is not None
                    else ""
                ),
            }
        )
    return entries


def message_id_from_text(value: str) -> str | None:
    match = MESSAGE_ID_RE.search(value)
    if match:
        return match.group(1)
    match = LORE_MESSAGE_RE.search(value)
    if match:
        return unquote(match.group(1))
    if value.startswith("mailto:") and "@" in value:
        return value.removeprefix("mailto:").strip("<>")
    return None


def reference_commit_message_ids(body: str) -> list[str]:
    prioritized: list[str] = []
    for line in body.splitlines():
        key, separator, value = line.partition(":")
        if not separator or key.casefold() not in {"link", "message-id"}:
            continue
        message_id = message_id_from_text(value.strip())
        if message_id:
            prioritized.append(message_id)
    prioritized.extend(
        unquote(match.group(1)) for match in LORE_MESSAGE_RE.finditer(body)
    )
    return list(dict.fromkeys(prioritized))


def patch_subject_metadata(subject: str) -> dict[str, int] | None:
    marker = PATCH_SUBJECT_RE.match(subject.strip())
    if not marker:
        return None
    bracket = marker.group(0)[1:-1]
    counter = PATCH_COUNTER_RE.search(bracket)
    version = PATCH_VERSION_RE.search(bracket)
    return {
        "version": int(version.group(1)) if version else 1,
        "index": int(counter.group(1)) if counter else 1,
        "total": int(counter.group(2)) if counter else 1,
    }


def display_patch_subject(subject: str) -> str:
    value = " ".join(subject.split()).strip()
    prefix = value.split(":", 1)[0]
    if prefix in REFERENCE_PATCH_PREFIXES and ":" in value:
        value = value.split(":", 1)[1].strip()
    marker = PATCH_SUBJECT_RE.match(value)
    if marker:
        value = value[marker.end():].strip()
    return value


def normalize_patch_subject(subject: str) -> str:
    return display_patch_subject(subject).casefold()


def message_id_tracking(message_id: str) -> dict[str, Any] | None:
    value = message_id.strip().strip("<>")
    versioned = re.match(r"^(.*)-v(\d+)-(\d+)-([^@]+)@(.+)$", value, re.IGNORECASE)
    if versioned:
        stem, version, index, tail, domain = versioned.groups()
        return {
            "message_id": value,
            "series_key": f"{stem}|{tail}@{domain}".casefold(),
            "version": int(version),
            "index": int(index),
        }
    unversioned = re.match(r"^(.*)-(\d+)-([^@]+)@(.+)$", value)
    if unversioned:
        stem, index, tail, domain = unversioned.groups()
        return {
            "message_id": value,
            "series_key": f"{stem}|{tail}@{domain}".casefold(),
            "version": 1,
            "index": int(index),
        }
    return {
        "message_id": value,
        "series_key": value.casefold(),
        "version": 1,
        "index": 1,
    }


def cached_patch_version_index(
    mail_cache_root: Path | None,
) -> dict[str, dict[str, Any]]:
    index: dict[str, dict[str, Any]] = {
        "message_ids": {},
        "subjects": {},
        "subject_message_ids": {},
        "indices": {},
        "totals": {},
    }
    if not mail_cache_root or not mail_cache_root.exists():
        return index
    for path in mail_cache_root.rglob("*"):
        if not path.is_file() or path.name.startswith(".") or path.suffix == ".json":
            continue
        box: mailbox.mbox | None = None
        try:
            box = mailbox.mbox(path, create=False)
            for message in box:
                subject = str(message.get("Subject", ""))
                metadata = patch_subject_metadata(subject)
                if not metadata:
                    continue
                version = metadata["version"]
                message_id = str(message.get("Message-ID", "")).strip().strip("<>")
                if message_id:
                    index["message_ids"][message_id] = max(
                        version, index["message_ids"].get(message_id, 0)
                    )
                    index["indices"][message_id] = metadata["index"]
                    index["totals"][message_id] = metadata["total"]
                normalized = normalize_patch_subject(subject)
                if normalized:
                    previous_version = index["subjects"].get(normalized, 0)
                    index["subjects"][normalized] = max(
                        version, previous_version
                    )
                    if message_id and version > previous_version:
                        index["subject_message_ids"][normalized] = message_id
        except (OSError, mailbox.Error):
            continue
        finally:
            if box is not None:
                box.close()
    return index


def message_text(message: Any) -> str:
    parts = message.walk() if message.is_multipart() else [message]
    text_parts: list[str] = []
    for part in parts:
        if part.get_content_type() != "text/plain":
            continue
        disposition = str(part.get("Content-Disposition", "")).casefold()
        if disposition.startswith("attachment"):
            continue
        payload = part.get_payload(decode=True)
        if isinstance(payload, bytes):
            charset = part.get_content_charset() or "utf-8"
            text_parts.append(payload.decode(charset, errors="replace"))
        elif isinstance(payload, str):
            text_parts.append(payload)
    return "\n".join(text_parts)


def review_trailers(text: str) -> dict[str, list[str]]:
    return {
        name: list(
            dict.fromkeys(
                line.split(":", 1)[1].strip()
                for line in text.splitlines()
                if line.casefold().startswith(f"{name}:".casefold())
                and line.split(":", 1)[1].strip()
            )
        )
        for name in REVIEW_TRAILERS
    }


def merge_review_trailers(
    *sources: dict[str, list[str]],
) -> dict[str, list[str]]:
    return {
        name: list(
            dict.fromkeys(
                value
                for source in sources
                for value in source.get(name, [])
                if value
            )
        )
        for name in REVIEW_TRAILERS
    }


def cached_patch_trailer_index(
    mail_cache_root: Path | None,
) -> dict[str, dict[str, dict[str, list[str]]]]:
    index: dict[str, dict[str, dict[str, list[str]]]] = {
        "message_ids": {},
        "subjects": {},
    }
    if not mail_cache_root or not mail_cache_root.exists():
        return index

    messages: dict[str, dict[str, Any]] = {}
    for path in mail_cache_root.rglob("*"):
        if not path.is_file() or path.name.startswith(".") or path.suffix == ".json":
            continue
        box: mailbox.mbox | None = None
        try:
            box = mailbox.mbox(path, create=False)
            for message in box:
                message_id = str(message.get("Message-ID", "")).strip().strip("<>")
                if not message_id:
                    continue
                current = messages.setdefault(
                    message_id,
                    {
                        "subject": str(message.get("Subject", "")),
                        "parent": message_id_from_text(
                            str(message.get("In-Reply-To", ""))
                        ),
                        "trailers": {name: [] for name in REVIEW_TRAILERS},
                    },
                )
                current["trailers"] = merge_review_trailers(
                    current["trailers"], review_trailers(message_text(message))
                )
        except (OSError, mailbox.Error):
            continue
        finally:
            if box is not None:
                box.close()

    patch_ids = {
        message_id
        for message_id, item in messages.items()
        if (metadata := patch_subject_metadata(str(item["subject"])))
        and metadata["index"] != 0
    }
    for message_id, item in messages.items():
        target = message_id
        visited: set[str] = set()
        while target not in patch_ids and target not in visited:
            visited.add(target)
            parent = messages.get(target, {}).get("parent")
            if not parent:
                target = ""
                break
            target = str(parent)
        if not target or target not in patch_ids:
            continue
        existing = index["message_ids"].get(
            target, {name: [] for name in REVIEW_TRAILERS}
        )
        index["message_ids"][target] = merge_review_trailers(
            existing, item["trailers"]
        )

    for message_id in patch_ids:
        subject = normalize_patch_subject(str(messages[message_id]["subject"]))
        if not subject:
            continue
        existing = index["subjects"].get(
            subject, {name: [] for name in REVIEW_TRAILERS}
        )
        index["subjects"][subject] = merge_review_trailers(
            existing, index["message_ids"].get(message_id, {})
        )
    return index


def resolved_review_trailers(
    message_ids: list[str],
    subject: str,
    commit_trailers: dict[str, list[str]],
    trailer_index: dict[str, dict[str, dict[str, list[str]]]],
) -> dict[str, list[str]]:
    matched = [
        trailer_index.get("message_ids", {}).get(message_id, {})
        for message_id in message_ids
        if message_id in trailer_index.get("message_ids", {})
    ]
    if not matched and not message_ids:
        matched = [
            trailer_index.get("subjects", {}).get(
                normalize_patch_subject(subject), {}
            )
        ]
    return merge_review_trailers(commit_trailers, *matched)


def resolved_patch_version(
    message_ids: list[str],
    subject: str,
    tracking: dict[str, Any] | None,
    version_index: dict[str, dict[str, Any]],
) -> int | None:
    message_versions = [
        version_index.get("message_ids", {}).get(message_id, 0)
        for message_id in message_ids
    ]
    exact_version = max(message_versions, default=0)
    if exact_version:
        return exact_version
    subject_version = version_index.get("subjects", {}).get(
        normalize_patch_subject(subject), 0
    )
    if subject_version:
        return subject_version
    return int(tracking["version"]) if tracking else None


def reference_patch_version(
    message_ids: list[str],
    tracking: dict[str, Any],
    version_index: dict[str, dict[str, Any]],
) -> int:
    exact_versions = [
        version_index.get("message_ids", {}).get(message_id, 0)
        for message_id in message_ids
    ]
    return max(exact_versions, default=0) or int(tracking["version"])


def is_series_representative(subject: str) -> bool:
    metadata = patch_subject_metadata(subject)
    if not metadata:
        return False
    return metadata["total"] == 1 or metadata["index"] in {0, 1}


def lore_feed_url(mailing_list: dict[str, Any]) -> str:
    if mailing_list.get("feed"):
        return str(mailing_list["feed"])
    archive = str(mailing_list.get("archive", "")).rstrip("/")
    if not archive:
        raise AgentError(f"mailing list {mailing_list.get('name', '<unnamed>')} has no archive")
    return f"{archive}/new.atom"


def fetch_url(url: str, timeout: int = 30) -> bytes:
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "linux-next-agent/1 (+https://kernel.org/)"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read()
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise AgentError(f"failed to fetch {url}: {exc}") from exc


def parse_search_mbox(content: bytes) -> list[dict[str, str]]:
    try:
        raw_mbox = gzip.decompress(content)
    except (gzip.BadGzipFile, EOFError, OSError) as exc:
        raise AgentError(f"invalid lore search response: {exc}") from exc
    entries: list[dict[str, str]] = []
    with tempfile.NamedTemporaryFile() as handle:
        handle.write(raw_mbox)
        handle.flush()
        try:
            box = mailbox.mbox(handle.name, create=False)
            for message in box:
                message_id = str(message.get("Message-ID", "")).strip().strip("<>")
                if not message_id:
                    continue
                raw_date = str(message.get("Date", ""))
                try:
                    parsed_date = email.utils.parsedate_to_datetime(raw_date)
                    if parsed_date.tzinfo is None:
                        parsed_date = parsed_date.replace(tzinfo=timezone.utc)
                    updated = parsed_date.astimezone(timezone.utc).replace(microsecond=0).isoformat()
                except (TypeError, ValueError, OverflowError):
                    updated = ""
                author_name, author_email = email.utils.parseaddr(str(message.get("From", "")))
                entries.append(
                    {
                        "message_id": message_id,
                        "subject": str(message.get("Subject", "")),
                        "updated": updated,
                        "link": f"https://lore.kernel.org/r/{message_id}",
                        "author_name": author_name,
                        "author_email": author_email,
                        "in_reply_to": (
                            message_id_from_text(str(message.get("In-Reply-To", "")))
                            or ""
                        ),
                    }
                )
        except (OSError, mailbox.Error) as exc:
            raise AgentError(f"failed to parse lore search mbox: {exc}") from exc
    deduplicated = {entry["message_id"]: entry for entry in entries}
    return list(deduplicated.values())


def valid_mail_watermark(value: str, current: datetime | None = None) -> str:
    if not value:
        return ""
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise AgentError(f"invalid mailing-list watermark {value!r}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    parsed = parsed.astimezone(timezone.utc).replace(microsecond=0)
    current = (current or datetime.now(timezone.utc)).astimezone(timezone.utc)
    if parsed > current:
        return ""
    return parsed.isoformat()


def search_lore(
    mailing_list: dict[str, Any],
    watermark: str,
) -> tuple[str, list[dict[str, str]]]:
    archive = str(mailing_list.get("archive", "")).rstrip("/")
    if not archive:
        raise AgentError(f"mailing list {mailing_list.get('name', '<unnamed>')} has no archive")
    lookback_days = int(mailing_list.get("initial_lookback_days", 7))
    watermark = valid_mail_watermark(watermark)
    if watermark:
        start = datetime.fromisoformat(watermark.replace("Z", "+00:00")) - timedelta(days=1)
    else:
        start = datetime.now(timezone.utc) - timedelta(days=lookback_days)
    end = datetime.now(timezone.utc) + timedelta(days=1)
    query = f"d:{start:%Y%m%d}..{end:%Y%m%d} AND s:PATCH"
    url = f"{archive}/?x=m&t=1&q={quote_plus(query)}"
    request = urllib.request.Request(
        url,
        data=b"",
        headers={"User-Agent": "linux-next-agent/1 (+https://kernel.org/)"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(
            request, timeout=int(mailing_list.get("timeout", 30))
        ) as response:
            content = response.read()
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise AgentError(f"failed to search {archive}: {exc}") from exc
    entries = parse_search_mbox(content)
    start_iso = start.astimezone(timezone.utc).replace(microsecond=0).isoformat()
    return url, [entry for entry in entries if entry["updated"] >= start_iso]


def is_cover_duplicate(
    entry: dict[str, Any],
    entries_by_id: dict[str, dict[str, Any]],
) -> bool:
    metadata = patch_subject_metadata(str(entry.get("subject", "")))
    if not metadata or metadata["index"] != 1 or metadata["total"] <= 1:
        return False
    parent = entries_by_id.get(str(entry.get("in_reply_to", "")))
    parent_metadata = (
        patch_subject_metadata(str(parent.get("subject", ""))) if parent else None
    )
    return bool(
        parent_metadata
        and parent_metadata["index"] == 0
        and parent_metadata["total"] == metadata["total"]
        and parent_metadata["version"] == metadata["version"]
    )


def command_exists(name: str) -> bool:
    return shutil.which(name) is not None


def git(args: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd) if cwd else None,
        text=True,
        errors="replace",
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )


def run_git(
    args: list[str],
    cwd: Path | None = None,
    log_path: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    result = git(args, cwd=cwd)
    if log_path:
        ensure_dir(log_path.parent)
        command = " ".join(redact_arg(arg) for arg in ["git", *args])
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(f"$ {command}\n")
            if result.stdout:
                handle.write(result.stdout)
                if not result.stdout.endswith("\n"):
                    handle.write("\n")
            if result.stderr:
                handle.write(result.stderr)
                if not result.stderr.endswith("\n"):
                    handle.write("\n")
    if result.returncode != 0:
        detail = "\n".join(
            part for part in [result.stdout.strip(), result.stderr.strip()] if part
        ) or "unknown git error"
        raise AgentError(f"git {' '.join(args[:2])} failed: {detail}")
    return result


def stable_patch_id(
    repo: Path,
    commit_sha: str,
    log_path: Path | None = None,
) -> str | None:
    patch = run_git(
        ["show", "--pretty=format:", "--binary", commit_sha],
        cwd=repo,
        log_path=log_path,
    ).stdout
    result = subprocess.run(
        ["git", "patch-id", "--stable"],
        input=patch,
        text=True,
        errors="replace",
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if result.returncode != 0:
        return None
    fields = result.stdout.split()
    return fields[0] if fields else None


def conflict_files_from_error(error: str) -> list[str]:
    return sorted(
        set(
            match.group(1).strip()
            for match in re.finditer(
                r"^CONFLICT .*? in (.+)$",
                error,
                re.MULTILINE,
            )
        )
    )


def patch_paths_from_diff(patch: str) -> list[str]:
    paths: set[str] = set()
    for line in patch.splitlines():
        match = re.match(r"^diff --git a/(.+) b/(.+)$", line)
        if match:
            for path in match.groups():
                if path != "/dev/null":
                    paths.add(path)
    return sorted(paths)


def current_failed_patch_paths(
    worktree: Path,
    operation: str,
    log_path: Path | None = None,
) -> list[str]:
    try:
        if operation == "am":
            patch = run_git(
                ["am", "--show-current-patch=diff"],
                cwd=worktree,
                log_path=log_path,
            ).stdout
            return patch_paths_from_diff(patch)
        return run_git(
            ["show", "--format=", "--name-only", "CHERRY_PICK_HEAD"],
            cwd=worktree,
            log_path=log_path,
        ).stdout.splitlines()
    except AgentError:
        return []


def ai_resolution_cache_entry(
    worktree: Path,
    subject: str,
    conflict_files: list[str],
    operation: str,
    log_path: Path | None = None,
) -> Path:
    git_dir = Path(
        run_git(
            ["rev-parse", "--absolute-git-dir"],
            cwd=worktree,
            log_path=log_path,
        ).stdout.strip()
    )
    rerere_cache = git_dir / "rr-cache"
    shared_git_dir = rerere_cache.resolve().parent if rerere_cache.exists() else git_dir
    digest = hashlib.sha256()
    digest.update(f"v{AI_RESOLUTION_CACHE_VERSION}".encode("ascii"))
    digest.update(b"\0")
    digest.update(operation.encode("utf-8"))
    digest.update(b"\0")
    digest.update(subject.encode("utf-8", errors="replace"))
    root = worktree.resolve()
    for relative in sorted(conflict_files):
        digest.update(b"\0")
        digest.update(relative.encode("utf-8", errors="replace"))
        path = (worktree / relative).resolve()
        try:
            path.relative_to(root)
        except ValueError as exc:
            raise AgentError(f"conflict path escapes candidate tree: {relative}") from exc
        if path.exists():
            digest.update(b"\1")
            digest.update(path.read_bytes())
        else:
            digest.update(b"\0")
    return shared_git_dir / "ai-resolutions" / digest.hexdigest()


def current_conflicting_patch(
    worktree: Path,
    operation: str,
    log_path: Path | None = None,
) -> str:
    try:
        if operation == "am":
            return run_git(
                ["am", "--show-current-patch=diff"],
                cwd=worktree,
                log_path=log_path,
            ).stdout
        if operation == "cherry-pick":
            return run_git(
                ["show", "--format=", "--no-ext-diff", "CHERRY_PICK_HEAD"],
                cwd=worktree,
                log_path=log_path,
            ).stdout
    except AgentError:
        pass
    return ""


def patch_is_already_applied(worktree: Path, patch: str) -> bool:
    if not patch.strip():
        return False
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        prefix="linux-next-agent-reverse-",
        suffix=".patch",
        dir=worktree.parent,
        delete=False,
    ) as handle:
        handle.write(patch)
        patch_path = Path(handle.name)
    try:
        result = git(
            ["apply", "--reverse", "--check", str(patch_path)],
            cwd=worktree,
        )
        return result.returncode == 0
    finally:
        patch_path.unlink(missing_ok=True)


def restore_ai_resolution(
    worktree: Path,
    entry: Path,
    conflict_files: list[str],
) -> bool:
    manifest_path = entry / "manifest.json"
    if not manifest_path.exists():
        return False
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    records = manifest.get("files", [])
    if {str(item.get("path", "")) for item in records} != set(conflict_files):
        return False
    root = worktree.resolve()
    for item in records:
        relative = str(item["path"])
        destination = (worktree / relative).resolve()
        try:
            destination.relative_to(root)
        except ValueError:
            return False
        if item.get("exists"):
            source = entry / "files" / relative
            if not source.is_file():
                return False
            ensure_dir(destination.parent)
            shutil.copyfile(source, destination)
        elif destination.exists():
            destination.unlink()
    return True


def store_ai_resolution(
    worktree: Path,
    entry: Path,
    subject: str,
    operation: str,
    conflict_files: list[str],
) -> None:
    records: list[dict[str, Any]] = []
    root = worktree.resolve()
    for relative in conflict_files:
        source = (worktree / relative).resolve()
        try:
            source.relative_to(root)
        except ValueError as exc:
            raise AgentError(f"conflict path escapes candidate tree: {relative}") from exc
        exists = source.is_file()
        records.append({"path": relative, "exists": exists})
        if exists:
            destination = entry / "files" / relative
            ensure_dir(destination.parent)
            shutil.copyfile(source, destination)
    atomic_write_json(
        entry / "manifest.json",
        {
            "created_at": now_utc(),
            "operation": operation,
            "subject": display_patch_subject(subject),
            "files": records,
        },
    )


def resolve_conflict_with_external(
    worktree: Path,
    subject: str,
    conflict_files: list[str],
    operation: str,
    log_path: Path | None = None,
    resolver: dict[str, Any] | None = None,
    _retry_empty: bool = False,
) -> dict[str, Any]:
    if not conflict_files:
        return {
            "status": "failed",
            "resolution": "external-resolver",
            "error": "Git did not report any unresolved files",
        }

    cache_entry = ai_resolution_cache_entry(
        worktree,
        subject,
        conflict_files,
        operation,
        log_path=log_path,
    )
    before_untracked = set(
        run_git(
            ["ls-files", "--others", "--exclude-standard"],
            cwd=worktree,
            log_path=log_path,
        ).stdout.splitlines()
    )
    cache_hit = restore_ai_resolution(worktree, cache_entry, conflict_files)
    resolver_log = (
        log_path.with_name("conflict-resolver.log")
        if log_path
        else worktree.parent / "logs" / "conflict-resolver.log"
    )
    if not cache_hit:
        if not resolver:
            return {
                "status": "disabled",
                "resolution": "external-resolver",
                "error": "codex and claude were not found in PATH",
            }
        reference_refs = run_git(
            [
                "for-each-ref",
                "--format=%(refname) @ %(objectname)",
                "refs/remotes/reference",
            ],
            cwd=worktree,
            log_path=log_path,
        ).stdout.splitlines()
        reference_context = (
            "\n".join(f"- {ref}" for ref in reference_refs)
            if reference_refs
            else "- none"
        )
        file_list = "\n".join(f"- {path}" for path in conflict_files)
        retry_guidance = ""
        if _retry_empty:
            retry_guidance = """
Your previous attempt produced no effective change, but Git proved that the patch is not already
present. Re-evaluate where the patch's intended behavior belongs in the current tree and perform
the required forward-port. Do not report success without an effective source change.
"""
        prompt = f"""Resolve this Linux kernel Git {operation} conflict.

Patch: {display_patch_subject(subject)}
Files requiring resolution or manual patch replay:
{file_list}

Known platform reference branches:
{reference_context}

Inspect the current tree, the conflict stages, and the patch being applied. Preserve both the
current linux-next changes and the patch's intended behavior. Prefer editing the files listed
above. If the relevant code, definition, or API moved in linux-next, you may also edit the minimum
additional existing tracked files required to forward-port the patch correctly. Do not create
unrelated files. If Git could not create conflict stages, manually apply the current patch's
intended changes. Remove all conflict markers and leave the files in a buildable, coherent state.
Use `git show <reference-ref>:<path>` and `git diff <reference-ref> -- <path>` to inspect the
platform's known working implementation when reference branches are listed. Treat that branch as
strong implementation evidence while retaining newer linux-next changes and newer mail revisions.
Do not run git add, git commit, git am/cherry-pick --continue, --skip, --abort, reset, checkout,
or clean. Finish after editing the required files.
{retry_guidance}
"""
        ensure_dir(resolver_log.parent)
        command = [
            item.replace("{worktree}", str(worktree)).replace("{prompt}", prompt)
            for item in resolver["command"]
        ]
        try:
            result = subprocess.run(
                command,
                cwd=worktree,
                text=True,
                errors="replace",
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=resolver["timeout_seconds"],
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            with resolver_log.open("a", encoding="utf-8") as handle:
                handle.write(f"{now_utc()} {display_patch_subject(subject)}\n{exc}\n")
            return {
                "status": "failed",
                "resolution": "external-resolver",
                "error": str(exc),
                "log": str(resolver_log),
            }
        with resolver_log.open("a", encoding="utf-8") as handle:
            handle.write(f"{now_utc()} {display_patch_subject(subject)}\n")
            if result.stdout:
                handle.write(result.stdout)
                if not result.stdout.endswith("\n"):
                    handle.write("\n")
            if result.stderr:
                handle.write(result.stderr)
                if not result.stderr.endswith("\n"):
                    handle.write("\n")
        if result.returncode != 0:
            return {
                "status": "failed",
                "resolution": "external-resolver",
                "error": f"conflict resolver exited with status {result.returncode}",
                "log": str(resolver_log),
            }

    after_untracked = set(
        run_git(
            ["ls-files", "--others", "--exclude-standard"],
            cwd=worktree,
            log_path=log_path,
        ).stdout.splitlines()
    )
    created = sorted((after_untracked - before_untracked) - set(conflict_files))
    if created:
        return {
            "status": "failed",
            "resolution": "external-resolver",
            "error": f"conflict resolver created unexpected files: {', '.join(created)}",
            "log": str(resolver_log),
        }
    unstaged = set(
        run_git(["diff", "--name-only"], cwd=worktree, log_path=log_path).stdout.splitlines()
    )
    additional = sorted(unstaged - set(conflict_files))
    if len(additional) > 32:
        return {
            "status": "failed",
            "resolution": "external-resolver",
            "error": f"conflict resolver modified too many additional files: {len(additional)}",
            "log": str(resolver_log),
        }
    untracked_additional: list[str] = []
    for relative in additional:
        tracked = git(
            ["ls-files", "--error-unmatch", "--", relative],
            cwd=worktree,
        )
        if tracked.returncode != 0:
            untracked_additional.append(relative)
    if untracked_additional:
        return {
            "status": "failed",
            "resolution": "external-resolver",
            "error": (
                "conflict resolver modified files that are not tracked: "
                + ", ".join(untracked_additional)
            ),
            "log": str(resolver_log),
        }
    resolved_files = sorted(set(conflict_files) | set(additional))
    try:
        run_git(["diff", "--check"], cwd=worktree, log_path=log_path)
        run_git(["add", "--", *resolved_files], cwd=worktree, log_path=log_path)
        run_git(["diff", "--cached", "--check"], cwd=worktree, log_path=log_path)
    except AgentError as exc:
        return {
            "status": "failed",
            "resolution": "external-resolver",
            "error": str(exc),
            "log": str(resolver_log),
        }
    remaining = run_git(
        ["diff", "--name-only", "--diff-filter=U"],
        cwd=worktree,
        log_path=log_path,
    ).stdout.splitlines()
    if remaining:
        return {
            "status": "failed",
            "resolution": "external-resolver",
            "error": f"unresolved files remain: {', '.join(remaining)}",
            "log": str(resolver_log),
        }
    staged = git(["diff", "--cached", "--quiet"], cwd=worktree)
    if staged.returncode not in {0, 1}:
        return {
            "status": "failed",
            "resolution": "external-resolver",
            "error": staged.stderr.strip() or "failed to inspect resolver changes",
            "log": str(resolver_log),
        }
    empty = staged.returncode == 0
    if empty:
        patch = current_conflicting_patch(
            worktree,
            operation,
            log_path=log_path,
        )
        if not patch_is_already_applied(worktree, patch):
            if cache_hit:
                shutil.rmtree(cache_entry, ignore_errors=True)
            if not _retry_empty:
                return resolve_conflict_with_external(
                    worktree,
                    subject,
                    conflict_files,
                    operation,
                    log_path=log_path,
                    resolver=resolver,
                    _retry_empty=True,
                )
            return {
                "status": "failed",
                "resolution": "external-resolver",
                "error": (
                    "conflict resolver produced no effective change and Git cannot prove "
                    "that the patch is already applied"
                ),
                "log": str(resolver_log),
            }
    if not cache_hit and not additional:
        store_ai_resolution(
            worktree,
            cache_entry,
            subject,
            operation,
            conflict_files,
        )
    resolution = "resolver-cache" if cache_hit else "external-resolver"
    return {
        "status": "resolved",
        "resolution": f"{resolution}-already-applied" if empty else resolution,
        "empty": empty,
        "files": resolved_files,
        "log": str(resolver_log) if not cache_hit else None,
        "cache": str(cache_entry) if not additional else None,
    }


def ensure_bare_cache(cache: Path, log_path: Path | None = None) -> None:
    if not cache.exists():
        ensure_dir(cache.parent)
        run_git(["init", "--bare", str(cache)], log_path=log_path)
    result = run_git(["rev-parse", "--is-bare-repository"], cwd=cache, log_path=log_path)
    if result.stdout.strip() != "true":
        raise AgentError(f"cache is not a bare Git repository: {cache}")
    run_git(["config", "rerere.enabled", "true"], cwd=cache, log_path=log_path)
    run_git(["config", "rerere.autoupdate", "true"], cwd=cache, log_path=log_path)


def configure_remote(
    cache: Path,
    name: str,
    url: str,
    log_path: Path | None = None,
) -> None:
    remotes = run_git(["remote"], cwd=cache, log_path=log_path).stdout.splitlines()
    if name in remotes:
        run_git(["remote", "set-url", name, url], cwd=cache, log_path=log_path)
    else:
        run_git(["remote", "add", name, url], cwd=cache, log_path=log_path)


def remote_tags(
    cache: Path,
    remote: str,
    pattern: str,
    log_path: Path | None = None,
) -> list[str]:
    result = run_git(
        ["ls-remote", "--tags", "--refs", remote, f"refs/tags/{pattern}"],
        cwd=cache,
        log_path=log_path,
    )
    tags: list[str] = []
    for line in result.stdout.splitlines():
        fields = line.split()
        if len(fields) == 2 and fields[1].startswith("refs/tags/"):
            tags.append(fields[1].removeprefix("refs/tags/"))
    return sorted(set(tags))


def kernel_tag_version(tag: str) -> tuple[int, int, int | None] | None:
    match = KERNEL_TAG_RE.fullmatch(tag)
    if not match:
        return None
    return (
        int(match.group(1)),
        int(match.group(2)),
        int(match.group(3)) if match.group(3) else None,
    )


def next_kernel_version(version: tuple[int, int]) -> tuple[int, int]:
    major, minor = version
    return (major + 1, 0) if minor >= 19 else (major, minor + 1)


def select_release_cycle(tags: list[str]) -> dict[str, str]:
    rc1_tags = [
        (parsed[:2], tag)
        for tag in tags
        if (parsed := kernel_tag_version(tag)) and parsed[2] == 1
    ]
    if not rc1_tags:
        raise AgentError("mainline remote has no vX.Y-rc1 tag")
    release_version, rc1_tag = max(rc1_tags)
    final_tags = [
        (parsed[:2], tag)
        for tag in tags
        if (parsed := kernel_tag_version(tag))
        and parsed[2] is None
        and parsed[:2] < release_version
    ]
    if not final_tags:
        raise AgentError(f"no final release tag precedes {rc1_tag}")
    _, previous_final = max(final_tags)
    likely_next = next_kernel_version(release_version)
    return {
        "rc1_tag": rc1_tag,
        "release": f"{release_version[0]}.{release_version[1]}",
        "previous_final": previous_final,
        "likely_next": f"{likely_next[0]}.{likely_next[1]}",
    }


def remote_heads(
    cache: Path,
    remote: str,
    log_path: Path | None = None,
) -> dict[str, str]:
    result = run_git(["ls-remote", "--heads", remote], cwd=cache, log_path=log_path)
    heads: dict[str, str] = {}
    for line in result.stdout.splitlines():
        fields = line.split()
        if len(fields) == 2 and fields[1].startswith("refs/heads/"):
            heads[fields[1].removeprefix("refs/heads/")] = fields[0]
    return heads


def fetch_base(
    cache: Path,
    base: dict[str, Any],
    override: str | None,
    log_path: Path | None = None,
) -> dict[str, str]:
    pattern = str(base.get("tag_pattern", "next-*"))
    tags = remote_tags(cache, "linux-next", pattern, log_path=log_path)
    selected = override or latest_next_tag(tags, pattern)
    if not selected:
        raise AgentError(f"no remote tag matches {pattern!r}")
    if selected not in tags:
        raise AgentError(f"requested base tag not found on linux-next remote: {selected}")
    run_git(
        [
            "fetch",
            "--force",
            "linux-next",
            f"+refs/tags/{selected}:refs/tags/{selected}",
        ],
        cwd=cache,
        log_path=log_path,
    )
    sha = run_git(
        ["rev-parse", f"refs/tags/{selected}^{{commit}}"],
        cwd=cache,
        log_path=log_path,
    ).stdout.strip()
    return {"tag": selected, "sha": sha}


def fetch_mainline_cycle(
    cache: Path,
    config: dict[str, Any],
    log_path: Path | None = None,
) -> dict[str, str]:
    url = str(config.get("url") or DEFAULT_MAINLINE_URL)
    branch = str(config.get("branch") or "master")
    configure_remote(cache, "mainline", url, log_path=log_path)
    tags = remote_tags(cache, "mainline", "v*", log_path=log_path)
    cycle = select_release_cycle(tags)
    run_git(
        [
            "fetch",
            "--force",
            "--no-tags",
            "mainline",
            f"+refs/heads/{branch}:refs/remotes/mainline/{branch}",
            f"+refs/tags/{cycle['rc1_tag']}:refs/tags/{cycle['rc1_tag']}",
            f"+refs/tags/{cycle['previous_final']}:refs/tags/{cycle['previous_final']}",
        ],
        cwd=cache,
        log_path=log_path,
    )
    mainline_ref = f"refs/remotes/mainline/{branch}"
    cycle.update(
        {
            "url": url,
            "branch": branch,
            "mainline_ref": mainline_ref,
            "mainline_sha": run_git(
                ["rev-parse", f"{mainline_ref}^{{commit}}"],
                cwd=cache,
                log_path=log_path,
            ).stdout.strip(),
        }
    )
    return cycle


def select_reference_branches(
    reference: dict[str, Any],
    available: dict[str, str],
) -> list[str]:
    selectors = reference_selectors(reference)
    selected: list[str] = []
    missing: list[str] = []
    for branch in selectors["branches"]:
        if branch in available:
            selected.append(branch)
        else:
            missing.append(branch)
    for pattern in selectors["branch_patterns"]:
        for branch in sorted(available):
            if fnmatch.fnmatch(branch, pattern) and branch not in selected:
                selected.append(branch)
    if missing:
        raise AgentError("reference branches not found: " + ", ".join(missing))
    if selectors["branch_patterns"] and not selected and not reference.get("optional"):
        raise AgentError("reference branch patterns matched no remote branches")
    return selected


def fetch_reference(
    cache: Path,
    reference: dict[str, Any],
    log_path: Path | None = None,
) -> list[dict[str, str]]:
    selectors = reference_selectors(reference)
    if not selectors["branches"] and not selectors["branch_patterns"]:
        if reference.get("optional"):
            return []
        raise AgentError("no reference branches configured")
    using_cache = False
    try:
        available = remote_heads(cache, "reference", log_path=log_path)
    except AgentError:
        result = run_git(
            [
                "for-each-ref",
                "--format=%(refname:strip=3) %(objectname)",
                "refs/remotes/reference",
            ],
            cwd=cache,
            log_path=log_path,
        )
        available = {}
        for line in result.stdout.splitlines():
            branch, separator, sha = line.partition(" ")
            if separator and branch and sha:
                available[branch] = sha
        if not available:
            raise
        using_cache = True
    selected = select_reference_branches(reference, available)
    if not selected:
        return []
    refspecs = [
        f"+refs/heads/{branch}:refs/remotes/reference/{branch}" for branch in selected
    ]
    if not using_cache:
        run_git(
            ["fetch", "--force", "--no-tags", "reference", *refspecs],
            cwd=cache,
            log_path=log_path,
        )
    branches: list[dict[str, str]] = []
    for branch in selected:
        sha = run_git(
            ["rev-parse", f"refs/remotes/reference/{branch}^{{commit}}"],
            cwd=cache,
            log_path=log_path,
        ).stdout.strip()
        branches.append(
            {"branch": branch, "sha": sha, "source": "cache" if using_cache else "remote"}
        )
    return branches


def create_candidate_worktree(
    cache: Path,
    destination: Path,
    platform: str,
    base_tag: str,
    rid: str,
    log_path: Path | None = None,
) -> dict[str, str]:
    branch = f"linux-next-agent/{platform}/{base_tag}/{rid}"
    if destination.exists() and any(destination.iterdir()):
        raise AgentError(f"candidate worktree path is not empty: {destination}")
    run_git(
        [
            "clone",
            "--shared",
            "--no-checkout",
            "--single-branch",
            "--branch",
            base_tag,
            str(cache),
            str(destination),
        ],
        cwd=cache,
        log_path=log_path,
    )
    run_git(
        ["checkout", "-B", branch, f"refs/tags/{base_tag}"],
        cwd=destination,
        log_path=log_path,
    )
    run_git(["config", "log.decorate", "false"], cwd=destination, log_path=log_path)
    run_git(["config", "rerere.enabled", "true"], cwd=destination, log_path=log_path)
    run_git(["config", "rerere.autoupdate", "true"], cwd=destination, log_path=log_path)
    git_dir = Path(
        run_git(
            ["rev-parse", "--absolute-git-dir"],
            cwd=destination,
            log_path=log_path,
        ).stdout.strip()
    )
    shared_rerere = cache.resolve() / "rr-cache"
    ensure_dir(shared_rerere)
    local_rerere = git_dir / "rr-cache"
    if local_rerere.is_symlink():
        if local_rerere.resolve() != shared_rerere:
            raise AgentError(f"candidate rerere cache points elsewhere: {local_rerere}")
    elif local_rerere.exists():
        if any(local_rerere.iterdir()):
            raise AgentError(f"candidate rerere cache is not empty: {local_rerere}")
        local_rerere.rmdir()
        local_rerere.symlink_to(shared_rerere, target_is_directory=True)
    else:
        local_rerere.symlink_to(shared_rerere, target_is_directory=True)
    sha = run_git(["rev-parse", "HEAD"], cwd=destination, log_path=log_path).stdout.strip()
    return {"branch": branch, "sha": sha, "path": str(destination)}


def finalize_candidate_repository(
    cache: Path,
    worktree: Path,
    branch: str,
    base_sha: str,
    log_path: Path | None = None,
) -> None:
    run_git(
        ["push", "--force", str(cache), f"HEAD:refs/heads/{branch}"],
        cwd=worktree,
        log_path=log_path,
    )
    git_dir = run_git(
        ["rev-parse", "--git-dir"], cwd=worktree, log_path=log_path
    ).stdout.strip()
    git_dir_path = Path(git_dir)
    if not git_dir_path.is_absolute():
        git_dir_path = worktree / git_dir_path
    ensure_dir(git_dir_path)
    shallow_path = git_dir_path / "shallow"
    shallow_path.write_text(f"{base_sha}\n", encoding="utf-8")


def install_candidate_reference_refs(
    worktree: Path,
    references: list[dict[str, str]],
    log_path: Path | None = None,
) -> None:
    for reference in references:
        branch = str(reference["branch"])
        run_git(
            [
                "update-ref",
                f"refs/remotes/reference/{branch}",
                str(reference["sha"]),
            ],
            cwd=worktree,
            log_path=log_path,
        )


def reference_stack(
    cache: Path,
    reference_ref: str,
    log_path: Path | None = None,
) -> dict[str, Any]:
    try:
        base_ref = run_git(
            [
                "describe",
                "--first-parent",
                "--tags",
                "--match",
                "next-*",
                "--abbrev=0",
                reference_ref,
            ],
            cwd=cache,
            log_path=log_path,
        ).stdout.strip()
    except AgentError:
        base_ref = ""

    if base_ref:
        base_fields = run_git(
            [
                "show",
                "-s",
                "--format=%H%x09%aI%x09%an%x09%ae%x09%s",
                f"{base_ref}^{{commit}}",
            ],
            cwd=cache,
            log_path=log_path,
        ).stdout.strip().split("\t", 4)
        if len(base_fields) != 5:
            raise AgentError(f"could not identify patch stack base for {reference_ref}")
        base_sha, base_date, base_name, base_email, base_subject = base_fields
        result = run_git(
            [
                "log",
                "--first-parent",
                "--reverse",
                "--format=%H%x09%P%x09%aI%x09%an%x09%ae%x09%s",
                f"{base_ref}..{reference_ref}",
            ],
            cwd=cache,
            log_path=log_path,
        )
        commits: list[dict[str, str]] = []
        for line in result.stdout.splitlines():
            fields = line.split("\t", 5)
            if len(fields) != 6:
                continue
            sha, parents, author_date, author_name, author_email, subject = fields
            prefix = subject.split(":", 1)[0]
            commits.append(
                {
                    "sha": sha,
                    "parents": parents,
                    "subject": subject,
                    "author_date": author_date,
                    "author_name": author_name,
                    "author_email": author_email,
                    "classification": (
                        prefix if prefix in REFERENCE_PATCH_PREFIXES else "REFERENCE"
                    ),
                }
            )
        if not commits:
            raise AgentError(f"no patch stack found at {reference_ref}")
        return {
            "reference_ref": reference_ref,
            "base": {
                "sha": base_sha,
                "subject": base_subject,
                "author_date": base_date,
                "author_name": base_name,
                "author_email": base_email,
                "tag": base_ref,
            },
            "commits": commits,
        }

    result = run_git(
        [
            "log",
            "--first-parent",
            "--max-count=4096",
            "--format=%H%x09%P%x09%aI%x09%an%x09%ae%x09%s",
            reference_ref,
        ],
        cwd=cache,
        log_path=log_path,
    )
    newest_first: list[dict[str, str]] = []
    stack_base: dict[str, str] | None = None
    for line in result.stdout.splitlines():
        fields = line.split("\t", 5)
        if len(fields) != 6:
            continue
        sha, parents, author_date, author_name, author_email, subject = fields
        prefix = subject.split(":", 1)[0]
        if prefix in REFERENCE_PATCH_PREFIXES:
            newest_first.append(
                {
                    "sha": sha,
                    "parents": parents,
                    "subject": subject,
                    "author_date": author_date,
                    "author_name": author_name,
                    "author_email": author_email,
                    "classification": prefix,
                }
            )
            continue
        stack_base = {
            "sha": sha,
            "subject": subject,
            "author_date": author_date,
            "author_name": author_name,
            "author_email": author_email,
        }
        break
    if not newest_first:
        raise AgentError(f"no classified patch stack found at {reference_ref}")
    if not stack_base:
        raise AgentError(f"could not identify patch stack base for {reference_ref}")
    return {
        "reference_ref": reference_ref,
        "base": stack_base,
        "commits": list(reversed(newest_first)),
    }


def reference_message_ids(
    cache: Path,
    stacks: list[dict[str, Any]],
    log_path: Path | None = None,
) -> set[str]:
    message_ids: set[str] = set()
    for stack in stacks:
        revision_range = f"{stack['base']['sha']}..{stack['reference_ref']}"
        bodies = run_git(
            ["log", "--format=%B%x00", revision_range],
            cwd=cache,
            log_path=log_path,
        ).stdout
        for body in bodies.split("\x00"):
            for match in LORE_MESSAGE_RE.finditer(body):
                message_ids.add(unquote(match.group(1)))
            for line in body.splitlines():
                if line.lower().startswith("message-id:"):
                    value = line.split(":", 1)[1].strip()
                    message_id = message_id_from_text(value)
                    if message_id:
                        message_ids.add(message_id)
    return message_ids


def enrich_reference_tracking(
    cache: Path,
    stacks: list[dict[str, Any]],
    mail_cache_root: Path | None = None,
    log_path: Path | None = None,
) -> list[dict[str, Any]]:
    series: list[dict[str, Any]] = []
    version_index = cached_patch_version_index(mail_cache_root)
    trailer_index = cached_patch_trailer_index(mail_cache_root)
    for stack in stacks:
        current: dict[str, Any] | None = None
        for commit in stack["commits"]:
            body = run_git(
                ["show", "-s", "--format=%B", commit["sha"]],
                cwd=cache,
                log_path=log_path,
            ).stdout
            message_ids = reference_commit_message_ids(body)
            tracking = message_id_tracking(message_ids[0]) if message_ids else None
            if tracking:
                tracking = {
                    **tracking,
                    # Reference lineage must not inherit a newer version merely
                    # because another cached patch has the same Subject.
                    "version": reference_patch_version(
                        message_ids, tracking, version_index
                    ),
                }
                mail_index = version_index.get("indices", {}).get(message_ids[0])
                if mail_index is not None:
                    tracking["index"] = mail_index
            commit["normalized_subject"] = normalize_patch_subject(commit["subject"])
            commit["message_ids"] = message_ids
            commit["tracking"] = tracking
            commit["patch_id"] = stable_patch_id(
                cache, commit["sha"], log_path=log_path
            )
            commit["trailers"] = resolved_review_trailers(
                message_ids,
                commit["subject"],
                review_trailers(body),
                trailer_index,
            )
            key = tracking["series_key"] if tracking else None
            if not key:
                current = None
                continue
            if not current or current["series_key"] != key:
                current = {
                    "id": hashlib.sha256(
                        f"{stack['branch']}:{key}".encode("utf-8")
                    ).hexdigest()[:16],
                    "branch": stack["branch"],
                    "series_key": key,
                    "version": tracking["version"],
                    "commits": [],
                }
                series.append(current)
            current["commits"].append(commit)
            current["version"] = max(current["version"], tracking["version"])

    for item in series:
        indices = [commit["tracking"]["index"] for commit in item["commits"]]
        item["message_ids"] = [
            commit["tracking"]["message_id"] for commit in item["commits"]
        ]
        item["normalized_subjects"] = [
            commit["normalized_subject"] for commit in item["commits"]
        ]
        item["complete"] = sorted(indices) == list(range(1, len(indices) + 1))
    return series


def identify_stale_series(
    tracked_series: list[dict[str, Any]],
    stale_after_days: int,
    current_time: datetime | None = None,
) -> list[dict[str, Any]]:
    current_time = current_time or datetime.now(timezone.utc)
    stale: list[dict[str, Any]] = []
    for series in tracked_series:
        dates: list[datetime] = []
        for commit in series.get("commits", []):
            raw_date = str(commit.get("author_date", ""))
            if not raw_date:
                continue
            try:
                parsed = datetime.fromisoformat(raw_date.replace("Z", "+00:00"))
            except ValueError:
                continue
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            dates.append(parsed.astimezone(timezone.utc))
        if not dates:
            continue
        latest = max(dates)
        age_days = max(0, (current_time - latest).days)
        if age_days < stale_after_days:
            continue
        commits = series.get("commits", [])
        stale.append(
            {
                "id": series.get("id"),
                "title": display_patch_subject(
                    str(commits[0].get("subject", "tracked series"))
                    if commits
                    else "tracked series"
                ),
                "version": series.get("version"),
                "patch_count": len(commits),
                "last_update": latest.replace(microsecond=0).isoformat(),
                "age_days": age_days,
            }
        )
    return sorted(stale, key=lambda item: (-item["age_days"], item["title"]))


def load_json(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    if not path.exists():
        return default
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AgentError(f"failed to read JSON state {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise AgentError(f"JSON state is not an object: {path}")
    return value


def platform_stack_state_path(paths: Paths, platform: str) -> Path:
    return paths.state / f"{platform}.stack.json"


def platform_upstream_state_path(paths: Paths, platform: str) -> Path:
    return paths.state / f"{platform}.upstream.json"


def home_drop_list_path() -> Path:
    return Path.home() / "drop.list"


def load_drop_message_ids(path: Path | None = None) -> list[str]:
    path = path or home_drop_list_path()
    if not path.exists():
        return []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise AgentError(f"failed to read drop list {path}: {exc}") from exc
    return sorted(
        {
            message_id
            for line in lines
            if (item := line.strip()) and not item.startswith("#")
            if (message_id := message_id_from_text(item) or item.strip("<>"))
        }
    )


def apply_drop_message_ids(
    stacks: list[dict[str, Any]],
    tracked_series: list[dict[str, Any]],
    drop_message_ids: list[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    selectors = set(drop_message_ids)
    selector_keys = {
        tracking["series_key"]
        for message_id in selectors
        if (tracking := message_id_tracking(message_id))
    }
    dropped_shas: set[str] = set()
    dropped: list[dict[str, Any]] = []
    for series in tracked_series:
        if not (
            selectors.intersection(series.get("message_ids", []))
            or series.get("series_key") in selector_keys
        ):
            continue
        commits = series.get("commits", [])
        dropped_shas.update(commit["sha"] for commit in commits)
        dropped.append(
            {
                "type": "series",
                "series_key": series.get("series_key"),
                "version": series.get("version"),
                "commits": [
                    {"sha": commit["sha"], "subject": commit["subject"]}
                    for commit in commits
                ],
            }
        )
    for stack in stacks:
        for commit in stack.get("commits", []):
            if commit["sha"] in dropped_shas:
                continue
            matched_ids = selectors.intersection(commit.get("message_ids", []))
            if not matched_ids:
                continue
            dropped_shas.add(commit["sha"])
            dropped.append(
                {
                    "type": "patch",
                    "message_ids": sorted(matched_ids),
                    "commits": [
                        {"sha": commit["sha"], "subject": commit["subject"]}
                    ],
                }
            )
    for stack in stacks:
        for sha in dropped_shas:
            if sha in stack.get("statuses", {}):
                stack["statuses"][sha] = "dropped"
    retained_series = [
        series
        for series in tracked_series
        if not any(commit["sha"] in dropped_shas for commit in series.get("commits", []))
    ]
    return dropped, retained_series


def recover_cached_platform_stack(
    cache: Path,
    platform: str,
    log_path: Path | None = None,
) -> str | None:
    prefix = f"refs/heads/linux-next-agent/{platform}/"
    refs = run_git(
        ["for-each-ref", "--format=%(refname)", prefix],
        cwd=cache,
        log_path=log_path,
    ).stdout.splitlines()
    candidates: list[tuple[int, str]] = []
    for ref in refs:
        try:
            stack = reference_stack(cache, ref, log_path=log_path)
        except AgentError:
            continue
        candidates.append((len(stack["commits"]), ref))
    if not candidates:
        return None
    return max(candidates, key=lambda item: (item[0], item[1]))[1]


def persistent_platform_stack_ref(
    paths: Paths,
    cache: Path,
    platform: str,
    log_path: Path | None = None,
) -> tuple[str | None, dict[str, Any]]:
    state_path = platform_stack_state_path(paths, platform)
    state_exists = state_path.exists()
    state = load_json(
        state_path,
        {
            "schema_version": SCHEMA_VERSION,
            "platform": platform,
            "candidate_ref": None,
            "pending_series": [],
        },
    )
    candidate_ref = state.get("candidate_ref")
    if candidate_ref:
        try:
            run_git(
                ["rev-parse", "--verify", f"{candidate_ref}^{{commit}}"],
                cwd=cache,
                log_path=log_path,
            )
        except AgentError as exc:
            raise AgentError(
                f"persistent stack ref is missing for {platform}: {candidate_ref}"
            ) from exc
        return str(candidate_ref), state
    if state_exists:
        return None, state
    return recover_cached_platform_stack(cache, platform, log_path=log_path), state


def series_plan_key(plan: dict[str, Any]) -> str:
    subject = normalize_patch_subject(str(plan.get("subject", "")))
    return subject or str(plan.get("thread_id") or plan.get("message_id") or "")


def merge_pending_series(
    pending: list[dict[str, Any]],
    planned: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {}
    for plan in [*pending, *planned]:
        if plan.get("status") != "new" or not plan.get("mbox"):
            continue
        if not Path(str(plan["mbox"])).exists():
            continue
        key = series_plan_key(plan)
        if not key:
            continue
        current = merged.get(key)
        if current is None or int(plan.get("version", 1)) >= int(current.get("version", 1)):
            merged[key] = plan
    return list(merged.values())


def persist_platform_stack_state(
    paths: Paths,
    profile: dict[str, Any],
    analysis: dict[str, Any],
) -> None:
    reference = profile.get("reference", {})
    if resolve_url(reference) or not reference.get("optional"):
        return
    platform = str(profile["platform"])
    state_path = platform_stack_state_path(paths, platform)
    state = load_json(
        state_path,
        {
            "schema_version": SCHEMA_VERSION,
            "platform": platform,
            "candidate_ref": None,
            "pending_series": [],
        },
    )
    verdict = analysis.get("verdict")
    if verdict in {"SYNCED", "UPDATED"}:
        replay = analysis.get("replay", [])
        candidate_commits = sum(
            len(result.get("applied", []))
            + sum(
                len(item.get("applied", []))
                for item in result.get("replaced", [])
                if item.get("status") == "complete"
            )
            + sum(
                len(item.get("applied", []))
                for item in result.get("new_series", [])
                if item.get("status") == "complete"
            )
            for result in replay
        )
        candidate = analysis.get("sync", {}).get("candidate", {})
        branch = candidate.get("branch")
        state["candidate_ref"] = (
            f"refs/heads/{branch}" if branch and candidate_commits else None
        )
        state["candidate_sha"] = candidate.get("sha")
        state["base"] = analysis.get("sync", {}).get("base")
        state["pending_series"] = []
        state["last_success_at"] = now_utc()
    elif verdict in {"CONFLICT", "FAILED"}:
        planned = [
            item
            for item in analysis.get("new_mail_series", [])
            if item.get("status") == "new"
        ]
        state["pending_series"] = merge_pending_series(
            list(state.get("pending_series", [])), planned
        )
        persistent = analysis.get("persistent_stack", {})
        if not state.get("candidate_ref") and persistent.get("ref"):
            state["candidate_ref"] = persistent["ref"]
    else:
        return
    state["updated_at"] = now_utc()
    atomic_write_json(state_path, state)


def summarize_mbox(path: Path) -> dict[str, Any]:
    messages: list[dict[str, str]] = []
    box: mailbox.mbox | None = None
    try:
        box = mailbox.mbox(path, create=False)
        for message in box:
            messages.append(
                {
                    "message_id": str(message.get("Message-ID", "")).strip("<>"),
                    "subject": str(message.get("Subject", "")),
                    "from": str(message.get("From", "")),
                    "date": str(message.get("Date", "")),
                }
            )
    except (OSError, mailbox.Error) as exc:
        return {"path": str(path), "error": str(exc), "message_count": 0, "messages": []}
    finally:
        if box is not None:
            box.close()
    return {
        "path": str(path),
        "message_count": len(messages),
        "messages": messages,
    }


def mail_cache_directory(cache_root: Path, category: str, message_id: str) -> Path:
    key = hashlib.sha256(message_id.encode("utf-8")).hexdigest()[:16]
    return cache_root / "mail" / category / key


def cached_mail_files(destination: Path) -> list[Path]:
    marker = destination / ".complete.json"
    if not marker.exists():
        return []
    return sorted(path for path in destination.iterdir() if path.name != marker.name)


def download_lore_thread(
    message_id: str,
    destination: Path,
    log_path: Path,
) -> dict[str, Any]:
    ensure_dir(destination)
    cached = cached_mail_files(destination)
    if cached:
        return {
            "status": "downloaded",
            "returncode": 0,
            "cache_hit": True,
            "files": [str(path) for path in cached],
            "mboxes": [
                summarize_mbox(path)
                for path in cached
                if path.is_file() and not path.name.endswith(".cover")
            ],
        }
    stem = "series-" + hashlib.sha256(message_id.encode("utf-8")).hexdigest()[:12]
    before = {path.resolve() for path in destination.iterdir()}
    command = [
        "b4",
        "--no-interactive",
        "mbox",
        "--check-newer-revisions",
        "--outdir",
        str(destination),
        "--mbox-name",
        stem,
        message_id,
    ]
    result = subprocess.run(
        command,
        text=True,
        errors="replace",
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    ensure_dir(log_path.parent)
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write("$ " + " ".join(command[:-1]) + " <message-id>\n")
        if result.stdout:
            handle.write(result.stdout)
            if not result.stdout.endswith("\n"):
                handle.write("\n")
        if result.stderr:
            handle.write(result.stderr)
            if not result.stderr.endswith("\n"):
                handle.write("\n")
    after = {path.resolve() for path in destination.iterdir()}
    generated = sorted(after - before)
    if not generated:
        generated = sorted(destination.glob(f"{stem}*"))
    payload: dict[str, Any] = {
        "status": "downloaded" if result.returncode == 0 else "failed",
        "returncode": result.returncode,
        "files": [str(path) for path in generated],
    }
    if result.returncode != 0:
        payload["error"] = (result.stderr.strip() or result.stdout.strip() or "b4 failed")
    else:
        atomic_write_json(
            destination / ".complete.json",
            {"message_id": message_id, "updated_at": now_utc()},
        )
    payload["cache_hit"] = False
    payload["mboxes"] = [
        summarize_mbox(path)
        for path in generated
        if path.is_file() and not path.name.endswith(".cover")
    ]
    return payload


def parse_apply_mbox(path: Path) -> dict[str, Any]:
    patches: list[dict[str, Any]] = []
    box: mailbox.mbox | None = None
    try:
        box = mailbox.mbox(path, create=False)
        for message in box:
            subject = str(message.get("Subject", ""))
            metadata = patch_subject_metadata(subject)
            if not metadata:
                continue
            payload = message.get_payload(decode=True)
            if isinstance(payload, bytes):
                charset = message.get_content_charset() or "utf-8"
                text_payload = payload.decode(charset, errors="replace")
            else:
                text_payload = str(message.get_payload())
            touched_paths = sorted(
                set(
                    match.group(1)
                    for match in re.finditer(
                        r"^diff --git a/(\S+) b/\S+$",
                        text_payload,
                        re.MULTILINE,
                    )
                )
            )
            patches.append(
                {
                    "message_id": str(message.get("Message-ID", "")).strip("<>"),
                    "subject": subject,
                    "normalized_subject": normalize_patch_subject(subject),
                    "version": metadata["version"],
                    "index": metadata["index"],
                    "total": metadata["total"],
                    "touched_paths": touched_paths,
                    "content": text_payload,
                }
            )
    except (OSError, mailbox.Error) as exc:
        raise AgentError(f"failed to parse b4 am mailbox {path}: {exc}") from exc
    finally:
        if box is not None:
            box.close()
    if not patches:
        raise AgentError(f"b4 am mailbox contains no patches: {path}")
    return {
        "path": str(path),
        "version": max(patch["version"] for patch in patches),
        "patches": patches,
    }


def select_apply_mbox(
    source: Path,
    destination: Path,
    indices: set[int],
) -> dict[str, Any]:
    ensure_dir(destination.parent)
    destination.unlink(missing_ok=True)
    source_box: mailbox.mbox | None = None
    target_box: mailbox.mbox | None = None
    try:
        source_box = mailbox.mbox(source, create=False)
        target_box = mailbox.mbox(destination, create=True)
        for message in source_box:
            metadata = patch_subject_metadata(str(message.get("Subject", "")))
            if metadata and metadata["index"] in indices:
                target_box.add(message)
        target_box.flush()
    except (OSError, mailbox.Error) as exc:
        raise AgentError(f"failed to select patches from {source}: {exc}") from exc
    finally:
        if source_box is not None:
            source_box.close()
        if target_box is not None:
            target_box.close()
    selected = parse_apply_mbox(destination)
    selected_indices = {patch["index"] for patch in selected["patches"]}
    if selected_indices != indices:
        raise AgentError(
            f"selected mail indices {sorted(selected_indices)} do not match "
            f"reference indices {sorted(indices)}"
        )
    return selected


def message_id_exists_in_history(
    worktree: Path,
    message_id: str,
    log_path: Path | None = None,
    base_revision: str | None = None,
) -> bool:
    if not message_id:
        return False
    revision = f"{base_revision}..HEAD" if base_revision else "HEAD"
    return bool(
        run_git(
            [
                "log",
                "-1",
                "--format=%H",
                "--fixed-strings",
                f"--grep={message_id}",
                revision,
            ],
            cwd=worktree,
            log_path=log_path,
        ).stdout.strip()
    )


def prepare_latest_revision(
    message_id: str,
    destination: Path,
    name: str,
    log_path: Path,
    refresh: bool = False,
) -> dict[str, Any]:
    ensure_dir(destination)
    mbox_path = destination / f"{name}.mbx"
    marker = destination / ".complete.json"
    if not refresh and marker.exists() and mbox_path.exists():
        prepared = parse_apply_mbox(mbox_path)
        prepared["source_message_id"] = message_id
        prepared["cache_hit"] = True
        return prepared
    for path in destination.iterdir():
        if path.is_file():
            path.unlink()
    command = [
        "b4",
        "--no-interactive",
        "am",
        "--check-newer-revisions",
        "--add-link",
        "--outdir",
        str(destination),
        "--mbox-name",
        name,
        message_id,
    ]
    result = subprocess.run(
        command,
        text=True,
        errors="replace",
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    ensure_dir(log_path.parent)
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write("$ " + " ".join(command[:-1]) + " <message-id>\n")
        if result.stdout:
            handle.write(result.stdout)
            if not result.stdout.endswith("\n"):
                handle.write("\n")
        if result.stderr:
            handle.write(result.stderr)
            if not result.stderr.endswith("\n"):
                handle.write("\n")
    if result.returncode != 0 or not mbox_path.exists():
        detail = result.stderr.strip() or result.stdout.strip() or "b4 am failed"
        raise AgentError(f"b4 am failed for tracked series: {detail}")
    prepared = parse_apply_mbox(mbox_path)
    prepared["source_message_id"] = message_id
    prepared["cache_hit"] = False
    atomic_write_json(
        marker,
        {
            "message_id": message_id,
            "version": prepared["version"],
            "updated_at": now_utc(),
        },
    )
    return prepared


def discover_lore_candidates(
    paths: Paths,
    profile: dict[str, Any],
    reference_ids: set[str],
    run_path: Path,
) -> dict[str, Any]:
    state_path = paths.state / f"{profile['platform']}.mail.json"
    state = load_json(
        state_path,
        {
            "schema_version": SCHEMA_VERSION,
            "platform": profile["platform"],
            "lists": {},
        },
    )
    results: list[dict[str, Any]] = []
    max_downloads = int(profile.get("mail_max_downloads", 100))
    remaining_downloads = max_downloads
    scan_time = datetime.now(timezone.utc).replace(microsecond=0)

    for mailing_list in profile.get("mailing_lists", []):
        name = str(mailing_list.get("name") or mailing_list.get("address") or "mailing-list")
        previous = state.setdefault("lists", {}).setdefault(
            name,
            {"watermark": "", "seen_message_ids": [], "pending": []},
        )
        seen = set(previous.get("seen_message_ids", []))
        pending = {
            item["message_id"]: item
            for item in previous.get("pending", [])
            if isinstance(item, dict)
            and item.get("message_id")
            and is_series_representative(str(item.get("subject", "")))
        }
        watermark = valid_mail_watermark(
            str(previous.get("watermark", "")), scan_time
        )
        previous["watermark"] = watermark
        if mailing_list.get("feed"):
            source_url = lore_feed_url(mailing_list)
            content = fetch_url(
                source_url, timeout=int(mailing_list.get("timeout", 30))
            )
            entries = parse_atom_entries(content)
        else:
            pending_dates = [
                valid
                for item in pending.values()
                if item.get("updated")
                for valid in [valid_mail_watermark(str(item["updated"]), scan_time)]
                if valid
            ]
            search_watermark = min([watermark, *pending_dates]) if watermark else ""
            source_url, entries = search_lore(mailing_list, search_watermark)
        entries_by_id = {entry["message_id"]: entry for entry in entries}
        observed = [
            {**entry, "series": patch_subject_metadata(entry["subject"])}
            for entry in entries
            if patch_subject_metadata(entry["subject"])
        ]
        for message_id, candidate in list(pending.items()):
            current = entries_by_id.get(message_id)
            if current:
                candidate.update(current)
                if is_cover_duplicate(current, entries_by_id):
                    del pending[message_id]
                    seen.add(message_id)
        fresh = [
            entry
            for entry in entries
            if entry["message_id"] not in seen
            and (not watermark or entry["updated"] >= watermark)
        ]
        skipped: list[dict[str, str]] = []
        for entry in fresh:
            message_id = entry["message_id"]
            metadata = patch_subject_metadata(entry["subject"])
            if not metadata:
                skipped.append({**entry, "reason": "not a patch"})
                seen.add(message_id)
            elif message_id in reference_ids:
                skipped.append({**entry, "reason": "already linked by reference stack"})
                seen.add(message_id)
            elif not is_series_representative(entry["subject"]):
                skipped.append({**entry, "reason": "non-representative series member"})
                seen.add(message_id)
            elif is_cover_duplicate(entry, entries_by_id):
                skipped.append({**entry, "reason": "series cover letter selected"})
                seen.add(message_id)
            else:
                pending[message_id] = {**entry, "series": metadata}

        candidates: list[dict[str, Any]] = []
        next_pending: list[dict[str, Any]] = []
        for message_id, candidate in sorted(
            pending.items(), key=lambda item: (item[1].get("updated", ""), item[0])
        ):
            record = dict(candidate)
            if message_id in seen:
                record["status"] = "covered-by-downloaded-thread"
            elif message_id in reference_ids:
                record["status"] = "already-reference"
                seen.add(message_id)
            elif remaining_downloads <= 0:
                record["status"] = "deferred"
                next_pending.append(candidate)
            else:
                download = download_lore_thread(
                    message_id,
                    mail_cache_directory(paths.cache, "threads", message_id),
                    run_path / "logs" / "b4.log",
                )
                record["download"] = download
                record["status"] = download["status"]
                remaining_downloads -= 1
                if download["status"] == "downloaded":
                    seen.add(message_id)
                    for mbox_summary in download.get("mboxes", []):
                        for message in mbox_summary.get("messages", []):
                            downloaded_id = message.get("message_id")
                            if downloaded_id:
                                seen.add(downloaded_id)
                else:
                    next_pending.append(candidate)
            candidates.append(record)

        valid_entry_dates = [
            valid
            for entry in entries
            if entry.get("updated")
            for valid in [valid_mail_watermark(str(entry["updated"]), scan_time)]
            if valid
        ]
        if valid_entry_dates:
            previous["watermark"] = max(valid_entry_dates)
        previous["seen_message_ids"] = sorted(seen)[-2000:]
        previous["pending"] = next_pending
        previous["last_success_at"] = now_utc()
        previous["source"] = source_url
        results.append(
            {
                "name": name,
                "address": mailing_list.get("address"),
                "source": source_url,
                "entry_count": len(entries),
                "fresh_count": len(fresh),
                "observed_patches": observed,
                "candidates": candidates,
                "skipped": skipped,
                "watermark": previous.get("watermark", ""),
            }
        )

    state["updated_at"] = now_utc()
    atomic_write_json(state_path, state)
    return {
        "state_path": str(state_path),
        "max_downloads": max_downloads,
        "lists": results,
    }


def plan_tracked_revision_upgrades(
    reference_series: list[dict[str, Any]],
    stacks: list[dict[str, Any]],
    lore: dict[str, Any],
    run_path: Path,
    mail_cache_root: Path | None = None,
) -> list[dict[str, Any]]:
    mail_cache_root = mail_cache_root or run_path / "cache"
    version_index = cached_patch_version_index(mail_cache_root)
    observed: dict[str, list[str]] = {}
    for mailing_list in lore.get("lists", []):
        for patch in mailing_list.get("observed_patches", []):
            subject = normalize_patch_subject(str(patch.get("subject", "")))
            if subject:
                observed.setdefault(subject, []).append(str(patch.get("message_id", "")))
    statuses_by_branch = {
        stack["branch"]: stack.get("statuses", {}) for stack in stacks
    }
    results: list[dict[str, Any]] = []
    for series in reference_series:
        matching_subjects = sorted(set(series["normalized_subjects"]) & set(observed))
        classifications = {commit["classification"] for commit in series["commits"]}
        if not classifications <= {"FROMLIST", "PENDING"}:
            continue
        branch_statuses = statuses_by_branch.get(series["branch"], {})
        selected_commits = [
            commit
            for commit in series["commits"]
            if branch_statuses.get(commit["sha"]) == "apply"
        ]
        record: dict[str, Any] = {
            "id": series["id"],
            "branch": series["branch"],
            "old_version": series["version"],
            "old_message_ids": series["message_ids"],
            "old_commits": [commit["sha"] for commit in selected_commits],
            "matched_subjects": matching_subjects,
            "reference_partial": not series["complete"],
        }
        if not selected_commits:
            record.update(
                status="current",
                reason="all tracked mail patches are already upstream or dropped",
            )
            results.append(record)
            continue
        source_commit = min(
            series["commits"], key=lambda commit: commit["tracking"]["index"]
        )
        title = str(
            source_commit.get("subject")
            or next(iter(series.get("normalized_subjects", [])), "tracked series")
        )
        if title.split(":", 1)[0] in REFERENCE_PATCH_PREFIXES and ":" in title:
            title = title.split(":", 1)[1].strip()
        record["title"] = title
        source_message_id = source_commit["tracking"]["message_id"]
        cached_candidates = [
            (
                int(version_index.get("subjects", {}).get(subject, 0)),
                str(
                    version_index.get("subject_message_ids", {}).get(subject, "")
                ),
            )
            for subject in series.get("normalized_subjects", [])
        ]
        cached_version, cached_message_id = max(
            cached_candidates, default=(0, "")
        )
        if cached_version > int(series["version"]) and cached_message_id:
            source_message_id = cached_message_id
        try:
            prepared = prepare_latest_revision(
                source_message_id,
                mail_cache_directory(
                    mail_cache_root,
                    "prepared",
                    source_commit["tracking"]["message_id"],
                ),
                f"tracked-{series['id']}",
                run_path / "logs" / "b4.log",
                refresh=bool(matching_subjects) or cached_version > int(series["version"]),
            )
        except AgentError as exc:
            record.update(status="failed", reason=str(exc))
            results.append(record)
            continue
        record["new_version"] = prepared["version"]
        record["new_message_ids"] = [
            patch["message_id"] for patch in prepared["patches"]
        ]
        prepared_by_subject: dict[str, list[int]] = {}
        for patch in prepared["patches"]:
            normalized = str(patch.get("normalized_subject", "")) or normalize_patch_subject(
                str(patch.get("subject", ""))
            )
            if normalized:
                prepared_by_subject.setdefault(normalized, []).append(
                    int(patch["index"])
                )
        old_subjects = {
            str(commit.get("normalized_subject", ""))
            for commit in selected_commits
            if commit.get("normalized_subject")
        }
        prepared_subjects = set(prepared_by_subject)
        matched_indices: list[int] = []
        for commit in selected_commits:
            matches = prepared_by_subject.get(
                str(commit.get("normalized_subject", "")), []
            )
            if len(matches) == 1:
                matched_indices.append(matches[0])
        complete_subject_lineage = (
            len(matched_indices) == len(selected_commits)
            and len(set(matched_indices)) == len(selected_commits)
        )
        prepared_subject_lineage = (
            bool(prepared_subjects)
            and prepared_subjects <= old_subjects
            and all(len(indices) == 1 for indices in prepared_by_subject.values())
        )
        if complete_subject_lineage:
            selected_indices = set(matched_indices)
        else:
            selected_indices = {
                int(commit["tracking"]["index"]) for commit in selected_commits
            }
        prepared_indices = {int(patch["index"]) for patch in prepared["patches"]}
        if (
            series["complete"]
            and (complete_subject_lineage or prepared_subject_lineage)
            and prepared["version"] > series["version"]
        ):
            selected_indices = prepared_indices
            removed_subjects = old_subjects - prepared_subjects
            if removed_subjects:
                record["removed_subjects"] = sorted(removed_subjects)
        if not selected_indices <= prepared_indices:
            record.update(
                status="ambiguous",
                reason=(
                    "latest mail is missing tracked patch indices "
                    f"{sorted(selected_indices - prepared_indices)}"
                ),
            )
        else:
            selected = prepared
            if selected_indices != prepared_indices:
                selection_key = hashlib.sha256(
                    ",".join(str(index) for index in sorted(selected_indices)).encode(
                        "utf-8"
                    )
                ).hexdigest()[:8]
                selected = select_apply_mbox(
                    Path(prepared["path"]),
                    run_path
                    / "artifacts"
                    / "mail"
                    / f"tracked-{series['id']}-{selection_key}.mbx",
                    selected_indices,
                )
            record["mbox"] = selected["path"]
            record["selected_indices"] = sorted(selected_indices)
            if prepared["version"] > series["version"]:
                record.update(
                    status="upgrade",
                    reason=f"b4 confirmed v{series['version']} -> v{prepared['version']}",
                )
            else:
                record.update(
                    status="mail",
                    reason=f"replay public mail revision v{prepared['version']}",
                )
        results.append(record)
    return results


def relevance_terms(profile: dict[str, Any]) -> list[str]:
    configured = profile.get("mail_relevance_terms")
    values = configured if configured is not None else [
        profile["platform"],
        *profile.get("aliases", []),
    ]
    terms: list[str] = []
    for value in values:
        term = str(value).strip().casefold()
        if len(term) >= 3 and term not in terms:
            terms.append(term)
    return terms


def relevance_term_matches(term: str, text: str) -> bool:
    pattern = rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])"
    return bool(re.search(pattern, text, re.IGNORECASE))


def subject_is_rfc(subject: str) -> bool:
    marker = PATCH_SUBJECT_RE.match(" ".join(subject.split()).strip())
    return bool(marker and re.search(r"\bRFC\b", marker.group(0), re.IGNORECASE))


def observed_series(lore: dict[str, Any]) -> list[dict[str, Any]]:
    entries: dict[str, dict[str, Any]] = {}
    for mailing_list in lore.get("lists", []):
        for entry in mailing_list.get("observed_patches", []):
            message_id = str(entry.get("message_id", ""))
            if message_id:
                entries[message_id] = entry

    def root_id(entry: dict[str, Any]) -> str:
        current = entry
        visited: set[str] = set()
        while current.get("in_reply_to") in entries:
            parent_id = str(current["in_reply_to"])
            if parent_id in visited:
                break
            visited.add(parent_id)
            current = entries[parent_id]
        return str(current.get("message_id", entry["message_id"]))

    groups: dict[str, list[dict[str, Any]]] = {}
    for entry in entries.values():
        groups.setdefault(root_id(entry), []).append(entry)

    result: list[dict[str, Any]] = []
    for root, members in groups.items():
        ordered = sorted(
            members,
            key=lambda item: (
                item.get("series", {}).get("index", 9999),
                item.get("updated", ""),
                item["message_id"],
            ),
        )
        representative = next(
            (
                item
                for item in ordered
                if item.get("series", {}).get("index") == 0
            ),
            ordered[0],
        )
        result.append(
            {
                "thread_id": root,
                "representative": representative,
                "members": ordered,
                "updated": max(str(item.get("updated", "")) for item in ordered),
            }
        )
    return sorted(result, key=lambda item: (item["updated"], item["thread_id"]))


def prepared_series_relevance(
    prepared: dict[str, Any],
    discovery: dict[str, Any],
    terms: list[str],
) -> dict[str, Any]:
    subject_hits = sorted(
        {
            term
            for member in discovery["members"]
            for term in terms
            if relevance_term_matches(term, str(member.get("subject", "")))
        }
    )
    path_hits = sorted(
        {
            path
            for patch in prepared["patches"]
            for path in patch.get("touched_paths", [])
            if any(relevance_term_matches(term, path) for term in terms)
        }
    )
    added_line_hits: list[str] = []
    for patch in prepared["patches"]:
        for line in str(patch.get("content", "")).splitlines():
            if not line.startswith("+") or line.startswith("+++"):
                continue
            if any(relevance_term_matches(term, line) for term in terms):
                added_line_hits.append(line[:240])
                if len(added_line_hits) >= 20:
                    break
        if len(added_line_hits) >= 20:
            break
    return {
        "subject_terms": subject_hits,
        "paths": path_hits,
        "added_lines": added_line_hits,
        "high_confidence": bool(subject_hits and (path_hits or added_line_hits)),
    }


def plan_new_mail_series(
    profile: dict[str, Any],
    lore: dict[str, Any],
    tracked_series: list[dict[str, Any]],
    revision_upgrades: list[dict[str, Any]],
    run_path: Path,
    mail_cache_root: Path | None = None,
) -> list[dict[str, Any]]:
    mail_cache_root = mail_cache_root or run_path / "cache"
    terms = relevance_terms(profile)
    known_message_ids = {
        message_id
        for series in tracked_series
        for message_id in series.get("message_ids", [])
    }
    for upgrade in revision_upgrades:
        known_message_ids.update(upgrade.get("new_message_ids", []))
    known_subjects = {
        subject
        for series in tracked_series
        for subject in series.get("normalized_subjects", [])
    }
    limit = int(profile.get("mail_max_new_series", 100))
    prepared_count = 0
    results: list[dict[str, Any]] = []
    for discovery in observed_series(lore):
        representative = discovery["representative"]
        member_ids = {str(item["message_id"]) for item in discovery["members"]}
        member_subjects = {
            normalize_patch_subject(str(item.get("subject", "")))
            for item in discovery["members"]
        }
        record: dict[str, Any] = {
            "thread_id": discovery["thread_id"],
            "message_id": representative["message_id"],
            "subject": representative["subject"],
            "updated": discovery["updated"],
        }
        if not any(
            relevance_term_matches(term, str(item.get("subject", "")))
            for item in discovery["members"]
            for term in terms
        ):
            continue
        if any(subject_is_rfc(str(item.get("subject", ""))) for item in discovery["members"]):
            record.update(status="skipped", reason="RFC series")
        elif member_ids & known_message_ids or member_subjects & known_subjects:
            record.update(status="tracked", reason="already represented by reference tracking")
        elif prepared_count >= limit:
            record.update(status="deferred", reason="new-series preparation limit reached")
        else:
            prepared_count += 1
            series_id = hashlib.sha256(
                discovery["thread_id"].encode("utf-8")
            ).hexdigest()[:16]
            try:
                prepared = prepare_latest_revision(
                    str(representative["message_id"]),
                    mail_cache_directory(
                        mail_cache_root,
                        "prepared",
                        str(representative["message_id"]),
                    ),
                    f"new-{series_id}",
                    run_path / "logs" / "b4.log",
                )
            except AgentError as exc:
                record.update(status="failed", reason=str(exc))
                results.append(record)
                continue
            patch_count = len(prepared["patches"])
            complete = (
                sorted(patch["index"] for patch in prepared["patches"])
                == list(range(1, patch_count + 1))
                and all(patch["total"] == patch_count for patch in prepared["patches"])
            )
            prepared_ids = {patch["message_id"] for patch in prepared["patches"]}
            prepared_subjects = {
                patch["normalized_subject"] for patch in prepared["patches"]
            }
            evidence = prepared_series_relevance(prepared, discovery, terms)
            record.update(
                version=prepared["version"],
                patch_count=patch_count,
                message_ids=sorted(prepared_ids),
                mbox=prepared["path"],
                evidence=evidence,
            )
            if prepared_ids & known_message_ids or prepared_subjects & known_subjects:
                record.update(status="tracked", reason="latest revision overlaps reference")
            elif not complete:
                record.update(status="ambiguous", reason="latest revision is incomplete")
            elif not evidence["high_confidence"]:
                record.update(status="ambiguous", reason="insufficient platform relevance evidence")
            else:
                record.update(status="new", reason="complete high-confidence platform series")
                known_message_ids.update(prepared_ids)
                known_subjects.update(prepared_subjects)
        results.append(record)
    return results


def classify_new_series_against_base(
    cache: Path,
    base_ref: str,
    plans: list[dict[str, Any]],
    log_path: Path | None = None,
) -> list[dict[str, Any]]:
    for plan in plans:
        if plan.get("status") != "new":
            continue
        message_ids = [str(value) for value in plan.get("message_ids", []) if value]
        if not message_ids:
            continue
        upstream_shas: list[str] = []
        for message_id in message_ids:
            result = run_git(
                [
                    "log",
                    "-1",
                    "--format=%H",
                    "--fixed-strings",
                    f"--grep={message_id}",
                    base_ref,
                ],
                cwd=cache,
                log_path=log_path,
            ).stdout.strip()
            if result:
                upstream_shas.append(result)
        if len(upstream_shas) == len(message_ids):
            plan.update(
                status="upstreamed",
                reason="all series patches are already in linux-next",
                upstream_shas=upstream_shas,
            )
        elif upstream_shas:
            plan.update(
                status="ambiguous",
                reason="series is partially present in linux-next",
                upstream_shas=upstream_shas,
            )
    return plans


def cherry_status(
    cache: Path,
    base_ref: str,
    reference_ref: str,
    stack_base: str,
    log_path: Path | None = None,
) -> dict[str, str]:
    result = run_git(
        ["cherry", base_ref, reference_ref, stack_base],
        cwd=cache,
        log_path=log_path,
    )
    statuses: dict[str, str] = {}
    for line in result.stdout.splitlines():
        fields = line.split()
        if len(fields) == 2 and fields[0] in {"+", "-"}:
            statuses[fields[1]] = "apply" if fields[0] == "+" else "upstreamed"
    return statuses


def single_commit_upstreamed(
    cache: Path,
    upstream_ref: str,
    commit_sha: str,
    log_path: Path | None = None,
) -> bool | None:
    try:
        parent = run_git(
            ["rev-parse", f"{commit_sha}^"], cwd=cache, log_path=log_path
        ).stdout.strip()
        statuses = cherry_status(
            cache, upstream_ref, commit_sha, parent, log_path=log_path
        )
    except AgentError:
        return None
    status = statuses.get(commit_sha)
    return status == "upstreamed" if status else None


def tracked_message_id(commit: dict[str, Any]) -> str:
    tracking = commit.get("tracking") or {}
    return str(tracking.get("message_id", "")).strip("<>")


def record_message_id(record: dict[str, Any]) -> str:
    message_ids = record.get("message_ids") or []
    return str(message_ids[0]).strip("<>") if message_ids else ""


def message_id_date(message_id: str) -> datetime | None:
    match = re.match(r"^(20\d{6})", message_id)
    if not match:
        return None
    try:
        return datetime.strptime(match.group(1), "%Y%m%d").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def message_commits_in_revision(
    cache: Path,
    revision: str,
    message_ids: list[str],
    dates: list[datetime] | None = None,
    log_path: Path | None = None,
    index_root: Path | None = None,
) -> dict[str, str]:
    message_ids = sorted({value for value in message_ids if value})
    if not message_ids:
        return {}
    dates = list(dates or [])
    dates.extend(
        parsed for value in message_ids if (parsed := message_id_date(value)) is not None
    )
    since_args: list[str] = []
    if dates:
        since = min(dates) - timedelta(days=7)
        since_args.append(f"--since={since.isoformat()}")
    revision_sha = run_git(
        ["rev-parse", revision], cwd=cache, log_path=log_path
    ).stdout.strip()
    cached_index: dict[str, Any] = {}
    cache_path: Path | None = None
    if index_root:
        ensure_dir(index_root)
        cache_path = index_root / f"{revision_sha}.json"
        cached_index = load_json(cache_path, {}) if cache_path.exists() else {}
    cached_since_raw = cached_index.get("scanned_since")
    cached_since: datetime | None = None
    if cached_since_raw:
        try:
            cached_since = datetime.fromisoformat(
                str(cached_since_raw).replace("Z", "+00:00")
            )
        except ValueError:
            cached_since = None
    cache_covers_request = bool(
        cached_index.get("revision_sha") == revision_sha
        and isinstance(cached_index.get("messages"), dict)
        and (
            cached_index.get("full_history") is True
            or (dates and cached_since is not None and cached_since <= min(dates) - timedelta(days=7))
        )
    )
    if cache_covers_request:
        messages = cached_index["messages"]
        return {
            message_id: str(messages[message_id])
            for message_id in message_ids
            if message_id in messages
        }
    result = run_git(
        [
            "log",
            "--format=%H%x00%B%x00%x00",
            *since_args,
            revision,
        ],
        cwd=cache,
        log_path=log_path,
    ).stdout
    indexed_messages: dict[str, str] = {}
    for record in result.split("\0\0"):
        sha, separator, body = record.lstrip("\n").partition("\0")
        if not separator:
            continue
        for message_id in reference_commit_message_ids(body):
            indexed_messages.setdefault(message_id, sha.strip())
    if cache_path:
        atomic_write_json(
            cache_path,
            {
                "schema_version": SCHEMA_VERSION,
                "revision_sha": revision_sha,
                "scanned_since": since.isoformat() if dates else None,
                "full_history": not dates,
                "messages": indexed_messages,
                "updated_at": now_utc(),
            },
        )
    return {
        message_id: indexed_messages[message_id]
        for message_id in message_ids
        if message_id in indexed_messages
    }


def tracked_message_commits_in_revision(
    cache: Path,
    revision: str,
    commits: list[dict[str, Any]],
    log_path: Path | None = None,
    index_root: Path | None = None,
) -> dict[str, str]:
    dates: list[datetime] = []
    for commit in commits:
        raw_date = str(commit.get("author_date", ""))
        if not raw_date:
            continue
        try:
            parsed = datetime.fromisoformat(raw_date.replace("Z", "+00:00"))
        except ValueError:
            continue
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        dates.append(parsed.astimezone(timezone.utc))
    return message_commits_in_revision(
        cache,
        revision,
        [tracked_message_id(commit) for commit in commits],
        dates,
        log_path=log_path,
        index_root=index_root,
    )


def revision_contains_commit(cache: Path, revision: str, sha: str) -> bool:
    if not sha:
        return False
    return git(["merge-base", "--is-ancestor", sha, revision], cwd=cache).returncode == 0


def upstream_patch_status(
    in_mainline: bool,
    in_previous_final: bool,
    in_linux_next: bool,
) -> str:
    if in_mainline:
        return "historical" if in_previous_final else "mainline"
    if in_linux_next:
        return "in_next"
    return "carried"


def upstream_record_id(commit: dict[str, Any]) -> str:
    message_ids = commit.get("message_ids", [])
    if message_ids:
        identity = f"message-id:{str(message_ids[0]).strip('<>').casefold()}"
        return hashlib.sha256(identity.encode("utf-8")).hexdigest()[:20]
    if commit.get("patch_id"):
        return str(commit["patch_id"])
    identity = commit.get("normalized_subject")
    identity = identity or commit.get("subject") or commit.get("sha")
    return hashlib.sha256(str(identity).casefold().encode("utf-8")).hexdigest()[:20]


def upstream_status_rank(status: str) -> int:
    return {
        "carried": 1,
        "in_next": 2,
        "mainline": 3,
        "historical": 4,
    }.get(status, 1)


def upstream_record_score(record: dict[str, Any]) -> tuple[int, int, int, int, str]:
    trailers = record.get("trailers", {})
    trailer_count = sum(len(trailers.get(name, [])) for name in REVIEW_TRAILERS)
    branch = str(record.get("branch", ""))
    return (
        upstream_status_rank(str(record.get("status", "carried"))),
        1 if branch == "candidate" else 0,
        int(record.get("version") or 0),
        trailer_count,
        str(record.get("last_checked", "")),
    )


def merge_upstream_records(
    old: dict[str, Any], new: dict[str, Any]
) -> dict[str, Any]:
    primary, secondary = (
        (new, old)
        if upstream_record_score(new) >= upstream_record_score(old)
        else (old, new)
    )
    merged = dict(primary)
    merged["message_ids"] = list(
        dict.fromkeys(
            [
                *primary.get("message_ids", []),
                *secondary.get("message_ids", []),
            ]
        )
    )
    merged["trailers"] = merge_review_trailers(
        secondary.get("trailers", {}), primary.get("trailers", {})
    )
    merged["version"] = max(
        int(primary.get("version") or 0), int(secondary.get("version") or 0)
    ) or None
    for field in ("author_name", "author_email", "subject"):
        if not merged.get(field) and secondary.get(field):
            merged[field] = secondary[field]
    merged["last_checked"] = max(
        str(primary.get("last_checked", "")), str(secondary.get("last_checked", ""))
    )
    commit = {
        "patch_id": merged.get("patch_id"),
        "message_ids": merged.get("message_ids", []),
        "normalized_subject": normalize_patch_subject(str(merged.get("subject", ""))),
        "subject": merged.get("subject", ""),
        "sha": merged.get("source_sha", ""),
    }
    merged["id"] = upstream_record_id(commit)
    return merged


def dedupe_upstream_records(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    for record in records:
        identity = {
            "patch_id": record.get("patch_id"),
            "message_ids": record.get("message_ids", []),
            "normalized_subject": normalize_patch_subject(
                str(record.get("subject", ""))
            ),
            "subject": record.get("subject", ""),
            "sha": record.get("source_sha", ""),
        }
        record_id = (
            upstream_record_id(identity)
            if identity["message_ids"] or identity["patch_id"]
            else str(record.get("id") or upstream_record_id(identity))
        )
        record = {**record, "id": record_id}
        existing = by_id.get(record_id)
        by_id[record_id] = (
            merge_upstream_records(existing, record) if existing else dict(record)
        )

    by_patch_id: dict[str, dict[str, Any]] = {}
    without_patch_id: list[dict[str, Any]] = []
    for record in by_id.values():
        patch_id = str(record.get("patch_id") or "")
        if not patch_id:
            without_patch_id.append(record)
            continue
        existing = by_patch_id.get(patch_id)
        by_patch_id[patch_id] = (
            merge_upstream_records(existing, record) if existing else dict(record)
        )

    deduped: list[dict[str, Any]] = []
    subject_only: dict[tuple[str, int | None], dict[str, Any]] = {}
    for record in [*by_patch_id.values(), *without_patch_id]:
        if record.get("message_ids"):
            deduped.append(record)
            continue
        subject = normalize_patch_subject(str(record.get("subject", "")))
        version = int(record["version"]) if record.get("version") else None
        key = (subject, version)
        existing = subject_only.get(key)
        subject_only[key] = (
            merge_upstream_records(existing, record) if existing else dict(record)
        )

    return [*deduped, *subject_only.values()]


def discover_platform_patches_in_range(
    cache: Path,
    revision_range: str,
    profile: dict[str, Any],
    status: str,
    branch: str,
    mail_cache_root: Path | None = None,
    log_path: Path | None = None,
    known_records: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    terms = relevance_terms(profile)
    version_index = cached_patch_version_index(mail_cache_root)
    trailer_index = cached_patch_trailer_index(mail_cache_root)
    known_by_sha = {
        str(record["source_sha"]): record
        for record in known_records or []
        if record.get("source_sha")
    }
    result = run_git(
        [
            "log",
            "--no-merges",
            "--reverse",
            "--format=%H%x1f%an%x1f%ae%x1f%B%x1e",
            revision_range,
        ],
        cwd=cache,
        log_path=log_path,
    )
    records: list[dict[str, Any]] = []
    for raw in result.stdout.split("\x1e"):
        fields = raw.strip().split("\x1f", 3)
        if len(fields) != 4:
            continue
        sha, author_name, author_email, body = fields
        subject = body.splitlines()[0].strip() if body else ""
        if not subject or not any(
            relevance_term_matches(term, subject) for term in terms
        ):
            continue
        message_ids = reference_commit_message_ids(body)
        tracking = message_id_tracking(message_ids[0]) if message_ids else None
        known = known_by_sha.get(sha, {})
        commit = {
            "sha": sha,
            "subject": subject,
            "normalized_subject": normalize_patch_subject(subject),
            "message_ids": message_ids,
            "patch_id": known.get("patch_id")
            or stable_patch_id(cache, sha, log_path=log_path),
        }
        records.append(
            {
                "id": upstream_record_id(commit),
                "patch_id": commit["patch_id"],
                "source_sha": sha,
                "subject": display_patch_subject(subject),
                "author_name": author_name,
                "author_email": author_email,
                "branch": branch,
                "version": resolved_patch_version(
                    message_ids, subject, tracking, version_index
                ),
                "message_ids": message_ids,
                "trailers": resolved_review_trailers(
                    message_ids,
                    subject,
                    review_trailers(body),
                    trailer_index,
                ),
                "status": status,
                "last_checked": now_utc(),
            }
        )
    return records


def discover_mainline_platform_patches(
    cache: Path,
    cycle: dict[str, str],
    profile: dict[str, Any],
    mail_cache_root: Path | None = None,
    log_path: Path | None = None,
    known_records: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    return discover_platform_patches_in_range(
        cache,
        f"refs/tags/{cycle['previous_final']}..{cycle['mainline_ref']}",
        profile,
        "mainline",
        "mainline",
        mail_cache_root,
        log_path,
        known_records,
    )


def classify_upstream_patches(
    paths: Paths,
    cache: Path,
    platform: str,
    cycle: dict[str, str],
    base: dict[str, str],
    stacks: list[dict[str, Any]],
    log_path: Path | None = None,
    profile: dict[str, Any] | None = None,
) -> dict[str, Any]:
    state = load_json(
        platform_upstream_state_path(paths, platform),
        {"schema_version": SCHEMA_VERSION, "platform": platform, "patches": []},
    )
    same_cycle = state.get("cycle", {}).get("rc1_tag") == cycle["rc1_tag"]
    previous_records = {
        str(item["id"]): dict(item)
        for item in state.get("patches", [])
        if item.get("id")
        and (same_cycle or item.get("status") in {"in_next", "carried"})
    }
    current_shas = {
        str(commit.get("sha"))
        for stack in stacks
        for commit in stack.get("commits", [])
        if commit.get("sha")
    }

    previous_to_check: list[dict[str, Any]] = []
    for record in previous_records.values():
        if not record.get("author_name") or not record.get("author_email"):
            sha = str(record.get("source_sha", ""))
            if sha:
                try:
                    identity = run_git(
                        ["show", "-s", "--format=%an%x00%ae", sha],
                        cwd=cache,
                        log_path=log_path,
                    ).stdout.rstrip("\n").split("\x00", 1)
                except AgentError:
                    identity = []
                if len(identity) == 2:
                    record["author_name"], record["author_email"] = identity
        if record.get("branch") == "mainline":
            continue
        sha = str(record.get("source_sha", ""))
        if not sha or sha in current_shas:
            continue
        previous_to_check.append(record)

    previous_message_commits = message_commits_in_revision(
        cache,
        f"refs/tags/{base['tag']}",
        [record_message_id(record) for record in previous_to_check],
        log_path=log_path,
        index_root=paths.cache / "upstream" / "message-ids",
    )
    upstream_sha_statuses: dict[str, str] = {}
    for upstream_sha in set(previous_message_commits.values()):
        if revision_contains_commit(
            cache, f"refs/tags/{cycle['previous_final']}", upstream_sha
        ):
            upstream_sha_statuses[upstream_sha] = "historical"
        elif revision_contains_commit(cache, cycle["mainline_ref"], upstream_sha):
            upstream_sha_statuses[upstream_sha] = "mainline"
        else:
            upstream_sha_statuses[upstream_sha] = "in_next"

    for record in previous_to_check:
        message_id = record_message_id(record)
        if message_id:
            upstream_sha = previous_message_commits.get(message_id, "")
            record["status"] = upstream_sha_statuses.get(upstream_sha, "carried")
            record["last_checked"] = now_utc()
            continue
        sha = str(record["source_sha"])
        in_mainline = single_commit_upstreamed(
            cache, cycle["mainline_ref"], sha, log_path=log_path
        )
        in_previous = single_commit_upstreamed(
            cache, f"refs/tags/{cycle['previous_final']}", sha, log_path=log_path
        )
        in_next = single_commit_upstreamed(
            cache, f"refs/tags/{base['tag']}", sha, log_path=log_path
        )
        if None not in {in_mainline, in_previous, in_next}:
            record["status"] = upstream_patch_status(
                bool(in_mainline), bool(in_previous), bool(in_next)
            )
            record["last_checked"] = now_utc()

    for stack in stacks:
        mainline_statuses = cherry_status(
            cache,
            cycle["mainline_ref"],
            stack["reference_ref"],
            stack["base"]["sha"],
            log_path=log_path,
        )
        previous_statuses = cherry_status(
            cache,
            f"refs/tags/{cycle['previous_final']}",
            stack["reference_ref"],
            stack["base"]["sha"],
            log_path=log_path,
        )
        next_statuses = stack["statuses"]
        next_message_commits = tracked_message_commits_in_revision(
            cache,
            f"refs/tags/{base['tag']}",
            stack["commits"],
            log_path=log_path,
            index_root=paths.cache / "upstream" / "message-ids",
        )
        message_upstream_statuses: dict[str, str] = {}
        for message_id, upstream_sha in next_message_commits.items():
            if revision_contains_commit(
                cache, f"refs/tags/{cycle['previous_final']}", upstream_sha
            ):
                message_upstream_statuses[message_id] = "historical"
            elif revision_contains_commit(cache, cycle["mainline_ref"], upstream_sha):
                message_upstream_statuses[message_id] = "mainline"
            else:
                message_upstream_statuses[message_id] = "in_next"
        stack["upstream_statuses"] = {}
        for commit in stack["commits"]:
            sha = commit["sha"]
            message_id = tracked_message_id(commit)
            status = message_upstream_statuses.get(message_id) or upstream_patch_status(
                mainline_statuses.get(sha) == "upstreamed",
                previous_statuses.get(sha) == "upstreamed",
                next_statuses.get(sha) == "upstreamed",
            )
            stack["upstream_statuses"][sha] = status
            if status in {"mainline", "historical", "in_next"}:
                stack["statuses"][sha] = "upstreamed"
            tracking = commit.get("tracking") or {}
            record = {
                "id": upstream_record_id(commit),
                "patch_id": commit.get("patch_id"),
                "source_sha": sha,
                "subject": display_patch_subject(str(commit.get("subject", sha))),
                "author_name": commit.get("author_name", ""),
                "author_email": commit.get("author_email", ""),
                "branch": stack.get("branch", ""),
                "version": tracking.get("version"),
                "message_ids": commit.get("message_ids", []),
                "trailers": commit.get("trailers", {}),
                "status": status,
                "last_checked": now_utc(),
            }
            previous_records = {
                key: item
                for key, item in previous_records.items()
                if item.get("source_sha") != sha or key == record["id"]
            }
            previous_records[record["id"]] = record

    if profile:
        known_records = list(previous_records.values())
        discovered = [
            *discover_platform_patches_in_range(
                cache,
                f"{cycle['mainline_ref']}..refs/tags/{base['tag']}",
                profile,
                "in_next",
                "linux-next",
                paths.cache / "mail",
                log_path=log_path,
                known_records=known_records,
            ),
            *discover_mainline_platform_patches(
                cache,
                cycle,
                profile,
                paths.cache / "mail",
                log_path=log_path,
                known_records=known_records,
            ),
        ]
        for record in discovered:
            existing = previous_records.get(record["id"], {})
            record["version"] = record.get("version") or existing.get("version")
            record["message_ids"] = list(
                dict.fromkeys(
                    [
                        *record.get("message_ids", []),
                        *existing.get("message_ids", []),
                    ]
                )
            )
            record["trailers"] = merge_review_trailers(
                existing.get("trailers", {}), record.get("trailers", {})
            )
            previous_records[record["id"]] = record

    patches = sorted(
        dedupe_upstream_records(list(previous_records.values())),
        key=lambda item: (str(item.get("status")), str(item.get("subject"))),
    )
    counts = {
        status: sum(1 for item in patches if item.get("status") == status)
        for status in ("mainline", "in_next", "carried", "historical")
    }
    reviewed = {
        trailer: sum(
            1
            for item in patches
            if item.get("status") != "historical"
            and item.get("trailers", {}).get(trailer)
        )
        for trailer in REVIEW_TRAILERS
    }
    return {
        "schema_version": SCHEMA_VERSION,
        "platform": platform,
        "updated_at": now_utc(),
        "cycle": cycle,
        "linux_next": base,
        "counts": counts,
        "reviewed": reviewed,
        "patches": patches,
    }


def refresh_upstream_from_candidate(
    upstream: dict[str, Any],
    worktree: Path,
    base_sha: str,
    excluded_shas: set[str],
    mail_cache_root: Path | None = None,
    log_path: Path | None = None,
) -> None:
    version_index = cached_patch_version_index(mail_cache_root)
    trailer_index = cached_patch_trailer_index(mail_cache_root)
    records = {
        str(item["id"]): dict(item)
        for item in upstream.get("patches", [])
        if item.get("id") and item.get("source_sha") not in excluded_shas
    }
    result = run_git(
        [
            "log",
            "--reverse",
            "--format=%H%x1f%an%x1f%ae%x1f%B%x1e",
            f"{base_sha}..HEAD",
        ],
        cwd=worktree,
        log_path=log_path,
    )
    current_candidate_ids: set[str] = set()
    for raw in result.stdout.split("\x1e"):
        fields = raw.strip().split("\x1f", 3)
        if len(fields) != 4:
            continue
        sha, author_name, author_email, body = fields
        if not sha or not body:
            continue
        subject = body.splitlines()[0].strip()
        message_ids = reference_commit_message_ids(body)
        tracking = message_id_tracking(message_ids[0]) if message_ids else None
        commit = {
            "sha": sha,
            "subject": subject,
            "normalized_subject": normalize_patch_subject(subject),
            "message_ids": message_ids,
            "patch_id": stable_patch_id(worktree, sha, log_path=log_path),
        }
        record = {
            "id": upstream_record_id(commit),
            "patch_id": commit.get("patch_id"),
            "source_sha": sha,
            "subject": display_patch_subject(subject),
            "author_name": author_name,
            "author_email": author_email,
            "branch": "candidate",
            "version": resolved_patch_version(
                message_ids, subject, tracking, version_index
            ),
            "message_ids": message_ids,
            "trailers": resolved_review_trailers(
                message_ids,
                subject,
                review_trailers(body),
                trailer_index,
            ),
            "status": "carried",
            "last_checked": now_utc(),
        }
        records[record["id"]] = record
        current_candidate_ids.add(record["id"])

    records = {
        record_id: record
        for record_id, record in records.items()
        if not (
            record.get("branch") == "candidate"
            and record.get("status") == "carried"
            and record_id not in current_candidate_ids
        )
    }

    patches = sorted(
        dedupe_upstream_records(list(records.values())),
        key=lambda item: (str(item.get("status")), str(item.get("subject"))),
    )
    upstream["patches"] = patches
    upstream["counts"] = {
        status: sum(1 for item in patches if item.get("status") == status)
        for status in ("mainline", "in_next", "carried", "historical")
    }
    upstream["reviewed"] = {
        trailer: sum(
            1
            for item in patches
            if item.get("status") != "historical"
            and item.get("trailers", {}).get(trailer)
        )
        for trailer in REVIEW_TRAILERS
    }
    upstream["updated_at"] = now_utc()


def persist_upstream_state(paths: Paths, analysis: dict[str, Any]) -> None:
    upstream = analysis.get("upstream")
    if not upstream or analysis.get("verdict") not in {"SYNCED", "UPDATED", "CONFLICT"}:
        return
    atomic_write_json(
        platform_upstream_state_path(paths, str(upstream["platform"])), upstream
    )


def mail_apply_check_key(base_sha: str, mbox_path: Path) -> str:
    digest = hashlib.sha256()
    digest.update(f"v{MAIL_APPLY_CACHE_VERSION}".encode("ascii"))
    digest.update(b"\0")
    digest.update(base_sha.encode("ascii"))
    digest.update(b"\0")
    with mbox_path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def check_mail_plans_against_linux_next(
    worktree: Path,
    base_sha: str,
    plans: list[dict[str, Any]],
    cache_root: Path,
    log_path: Path | None = None,
) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    ensure_dir(cache_root)
    try:
        for plan in plans:
            mbox_value = plan.get("mbox")
            if not mbox_value:
                continue
            mbox_path = Path(str(mbox_value))
            key = mail_apply_check_key(base_sha, mbox_path)
            cache_path = cache_root / f"{key}.json"
            cached = load_json(cache_path, {}) if cache_path.exists() else {}
            if cached.get("base_sha") == base_sha and cached.get("status") in {
                "clean",
                "conflict",
            }:
                result = {
                    **cached,
                    "mbox": str(mbox_path),
                    "cache_hit": True,
                }
            else:
                run_git(["reset", "--hard", base_sha], cwd=worktree, log_path=log_path)
                applied = git(
                    [
                        "-c",
                        "rerere.enabled=false",
                        "-c",
                        "user.name=linux-next-agent",
                        "-c",
                        "user.email=linux-next-agent@localhost",
                        "am",
                        "--3way",
                        str(mbox_path),
                    ],
                    cwd=worktree,
                )
                if applied.returncode == 0:
                    status = "clean"
                    error = ""
                    patch_subject = ""
                    message_id = ""
                    conflict_files: list[str] = []
                else:
                    status = "conflict"
                    error = "\n".join(
                        value.strip()
                        for value in (applied.stdout, applied.stderr)
                        if value.strip()
                    )
                    current_patch = git(
                        ["am", "--show-current-patch=raw"], cwd=worktree
                    ).stdout
                    message = email.message_from_string(current_patch)
                    patch_subject = str(message.get("Subject", ""))
                    message_id = str(message.get("Message-ID", "")).strip("<>")
                    conflict_files = run_git(
                        ["diff", "--name-only", "--diff-filter=U"],
                        cwd=worktree,
                        log_path=log_path,
                    ).stdout.splitlines()
                    if not conflict_files:
                        conflict_files = current_failed_patch_paths(
                            worktree, "am", log_path=log_path
                        )
                    git(["am", "--abort"], cwd=worktree)
                result = {
                    "base_sha": base_sha,
                    "checked_at": now_utc(),
                    "mbox": str(mbox_path),
                    "status": status,
                    "error": error,
                    "patch_subject": patch_subject,
                    "message_id": message_id,
                    "files": conflict_files,
                    "cache_hit": False,
                }
                atomic_write_json(cache_path, result)
            plan["linux_next_apply"] = result
            checks.append(
                {
                    "id": plan.get("id") or plan.get("thread_id"),
                    "subject": plan.get("title") or plan.get("subject"),
                    **result,
                }
            )
    finally:
        git(["am", "--abort"], cwd=worktree)
        run_git(["reset", "--hard", base_sha], cwd=worktree, log_path=log_path)
    return checks


def replay_reference_stack(
    worktree: Path,
    stack: dict[str, Any],
    statuses: dict[str, str],
    upgrades: list[dict[str, Any]] | None = None,
    new_series: list[dict[str, Any]] | None = None,
    log_path: Path | None = None,
    resolver: dict[str, Any] | None = None,
) -> dict[str, Any]:
    applied: list[dict[str, str]] = []
    upstreamed: list[dict[str, str]] = []
    dropped: list[dict[str, str]] = []
    replaced: list[dict[str, Any]] = []
    new_series_results: list[dict[str, Any]] = []
    resolved_conflicts: list[dict[str, Any]] = []
    history_base = str(stack.get("base", {}).get("sha", "")) or None
    upgrade_by_commit: dict[str, dict[str, Any]] = {}
    for upgrade in upgrades or []:
        if (
            upgrade.get("status") not in {"mail", "upgrade"}
            or upgrade.get("branch") != stack.get("branch")
        ):
            continue
        for sha in upgrade["old_commits"]:
            upgrade_by_commit[sha] = upgrade
    insertion_index = len(stack["commits"])
    if new_series:
        while (
            insertion_index > 0
            and stack["commits"][insertion_index - 1]["classification"]
            in {"WORKAROUND", "FIXUP"}
        ):
            insertion_index -= 1
    for commit_index, commit in enumerate(stack["commits"]):
        if new_series and commit_index == insertion_index:
            new_series_results = apply_new_series_plans(
                worktree,
                new_series,
                log_path=log_path,
                history_base=history_base,
                resolver=resolver,
            )
            failed_new = next(
                (item for item in new_series_results if item["status"] != "complete"),
                None,
            )
            if failed_new:
                return {
                    "status": "conflict",
                    "applied": applied,
                    "upstreamed": upstreamed,
                    "dropped": dropped,
                    "replaced": replaced,
                    "new_series": new_series_results,
                    "resolved_conflicts": resolved_conflicts,
                    "conflict": failed_new["conflict"],
                }
        status = statuses.get(commit["sha"])
        if status == "dropped":
            dropped.append(commit)
            continue
        upgrade = upgrade_by_commit.get(commit["sha"])
        if upgrade:
            if commit["sha"] != upgrade["old_commits"][0]:
                continue
            replacement = apply_prepared_series(
                worktree,
                Path(upgrade["mbox"]),
                log_path=log_path,
                history_base=history_base,
                needs_resend=(
                    upgrade.get("linux_next_apply", {}).get("status") == "conflict"
                ),
                resolver=resolver,
            )
            replacement["upgrade_id"] = upgrade["id"]
            replacement["old_commits"] = upgrade["old_commits"]
            replaced.append(replacement)
            if replacement["status"] != "complete":
                return {
                    "status": "conflict",
                    "applied": applied,
                    "upstreamed": upstreamed,
                    "dropped": dropped,
                    "replaced": replaced,
                    "new_series": new_series_results,
                    "conflict": replacement["conflict"],
                }
            continue
        if status == "upstreamed":
            upstreamed.append(commit)
            continue
        if status != "apply":
            raise AgentError(f"git cherry returned no status for {commit['sha']}")
        before_sha = run_git(
            ["rev-parse", "HEAD"], cwd=worktree, log_path=log_path
        ).stdout.strip()
        try:
            run_git(["cherry-pick", commit["sha"]], cwd=worktree, log_path=log_path)
        except AgentError as exc:
            detected_conflict_files = conflict_files_from_error(str(exc))
            conflict_files = run_git(
                ["diff", "--name-only", "--diff-filter=U"],
                cwd=worktree,
                log_path=log_path,
            ).stdout.splitlines()
            if not conflict_files:
                try:
                    run_git(
                        ["-c", "core.editor=true", "cherry-pick", "--continue"],
                        cwd=worktree,
                        log_path=log_path,
                    )
                except AgentError:
                    conflict_files = current_failed_patch_paths(
                        worktree, "cherry-pick", log_path=log_path
                    )
                else:
                    candidate_sha = run_git(
                        ["rev-parse", "HEAD"], cwd=worktree, log_path=log_path
                    ).stdout.strip()
                    already_applied = candidate_sha == before_sha
                    if already_applied:
                        upstreamed.append(commit)
                    else:
                        applied.append({**commit, "candidate_sha": candidate_sha})
                    resolved_conflicts.append(
                        {
                            "subject": commit["subject"],
                            "source_sha": commit["sha"],
                            "candidate_sha": candidate_sha,
                            "files": detected_conflict_files,
                            "resolution": (
                                "git-rerere-already-applied"
                                if already_applied
                                else "git-rerere"
                            ),
                            "source": "reference",
                            "needs_resend": False,
                            "resolved": True,
                        }
                    )
                    continue
            ai_resolution = resolve_conflict_with_external(
                worktree,
                commit["subject"],
                conflict_files,
                "cherry-pick",
                log_path=log_path,
                resolver=resolver,
            )
            if ai_resolution["status"] == "resolved":
                try:
                    if ai_resolution.get("empty"):
                        run_git(
                            ["cherry-pick", "--skip"],
                            cwd=worktree,
                            log_path=log_path,
                        )
                    else:
                        run_git(
                            ["-c", "core.editor=true", "cherry-pick", "--continue"],
                            cwd=worktree,
                            log_path=log_path,
                        )
                except AgentError as continue_error:
                    ai_resolution["status"] = "failed"
                    ai_resolution["error"] = str(continue_error)
                else:
                    candidate_sha = run_git(
                        ["rev-parse", "HEAD"], cwd=worktree, log_path=log_path
                    ).stdout.strip()
                    if ai_resolution.get("empty"):
                        upstreamed.append(commit)
                    else:
                        applied.append({**commit, "candidate_sha": candidate_sha})
                    resolved_conflicts.append(
                        {
                            "subject": commit["subject"],
                            "source_sha": commit["sha"],
                            "candidate_sha": candidate_sha,
                            "files": conflict_files,
                            "source": "reference",
                            "needs_resend": False,
                            "resolved": True,
                            **ai_resolution,
                        }
                    )
                    continue
            return {
                "status": "conflict",
                "applied": applied,
                "upstreamed": upstreamed,
                "dropped": dropped,
                "replaced": replaced,
                "new_series": new_series_results,
                "resolved_conflicts": resolved_conflicts,
                "conflict": {
                    "type": "reference-commit",
                    "source": "reference",
                    "needs_resend": False,
                    "commit": commit,
                    "files": conflict_files,
                    "error": str(exc),
                    "ai_resolution": ai_resolution,
                },
            }
        candidate_sha = run_git(
            ["rev-parse", "HEAD"], cwd=worktree, log_path=log_path
        ).stdout.strip()
        applied.append({**commit, "candidate_sha": candidate_sha})
    if new_series and insertion_index == len(stack["commits"]):
        new_series_results = apply_new_series_plans(
            worktree,
            new_series,
            log_path=log_path,
            history_base=history_base,
            resolver=resolver,
        )
        failed_new = next(
            (item for item in new_series_results if item["status"] != "complete"),
            None,
        )
        if failed_new:
            return {
                "status": "conflict",
                "applied": applied,
                "upstreamed": upstreamed,
                "dropped": dropped,
                "replaced": replaced,
                "new_series": new_series_results,
                "resolved_conflicts": resolved_conflicts,
                "conflict": failed_new["conflict"],
            }
    return {
        "status": "complete",
        "applied": applied,
        "upstreamed": upstreamed,
        "dropped": dropped,
        "replaced": replaced,
        "new_series": new_series_results,
        "resolved_conflicts": resolved_conflicts,
        "conflict": None,
    }


def apply_prepared_series(
    worktree: Path,
    mbox_path: Path,
    log_path: Path | None = None,
    history_base: str | None = None,
    needs_resend: bool = True,
    resolver: dict[str, Any] | None = None,
) -> dict[str, Any]:
    try:
        box = mailbox.mbox(mbox_path, create=False)
        messages = list(box)
        box.close()
    except (OSError, mailbox.Error) as exc:
        raise AgentError(f"failed to open prepared series {mbox_path}: {exc}") from exc
    applied: list[dict[str, str]] = []
    resolved_conflicts: list[dict[str, Any]] = []
    apply_dir = worktree.parent / "artifacts" / "apply"
    ensure_dir(apply_dir)
    for index, message in enumerate(messages, start=1):
        before_sha = run_git(
            ["rev-parse", "HEAD"], cwd=worktree, log_path=log_path
        ).stdout.strip()
        skip_current = False
        message_id = str(message.get("Message-ID", "")).strip("<>")
        if message_id_exists_in_history(
            worktree,
            message_id,
            log_path=log_path,
            base_revision=history_base,
        ):
            continue
        message_path = apply_dir / f"{mbox_path.stem}-{index:04d}.mbx"
        message_path.write_bytes(message.as_bytes(unixfrom=True))
        try:
            run_git(["am", "--3way", str(message_path)], cwd=worktree, log_path=log_path)
        except AgentError as exc:
            detected_conflict_files = conflict_files_from_error(str(exc))
            conflict_files = run_git(
                ["diff", "--name-only", "--diff-filter=U"],
                cwd=worktree,
                log_path=log_path,
            ).stdout.splitlines()
            if not conflict_files:
                try:
                    run_git(
                        ["-c", "core.editor=true", "am", "--continue"],
                        cwd=worktree,
                        log_path=log_path,
                    )
                except AgentError:
                    conflict_files = current_failed_patch_paths(
                        worktree, "am", log_path=log_path
                    )
                else:
                    candidate_sha = run_git(
                        ["rev-parse", "HEAD"], cwd=worktree, log_path=log_path
                    ).stdout.strip()
                    already_applied = candidate_sha == before_sha
                    conflict_files = []
                    resolved_conflicts.append(
                        {
                            "subject": str(message.get("Subject", "")),
                            "message_id": message_id,
                            "files": detected_conflict_files,
                            "resolution": (
                                "git-rerere-already-applied"
                                if already_applied
                                else "git-rerere"
                            ),
                            "source": "mail",
                            "needs_resend": needs_resend,
                            "resolved": True,
                        }
                    )
                    exc = None
                    skip_current = already_applied
            ai_resolution: dict[str, Any] | None = None
            if exc is not None:
                ai_resolution = resolve_conflict_with_external(
                    worktree,
                    str(message.get("Subject", "")),
                    conflict_files,
                    "am",
                    log_path=log_path,
                    resolver=resolver,
                )
                if ai_resolution["status"] == "resolved":
                    try:
                        if ai_resolution.get("empty"):
                            run_git(
                                ["am", "--skip"],
                                cwd=worktree,
                                log_path=log_path,
                            )
                            skip_current = True
                        else:
                            run_git(
                                ["-c", "core.editor=true", "am", "--continue"],
                                cwd=worktree,
                                log_path=log_path,
                            )
                    except AgentError as continue_error:
                        ai_resolution["status"] = "failed"
                        ai_resolution["error"] = str(continue_error)
                    else:
                        resolved_conflicts.append(
                            {
                                "subject": str(message.get("Subject", "")),
                                "message_id": message_id,
                                "files": conflict_files,
                                "source": "mail",
                                "needs_resend": needs_resend,
                                "resolved": True,
                                **ai_resolution,
                            }
                        )
                        exc = None
            if exc is not None:
                return {
                    "status": "conflict",
                    "applied": applied,
                    "resolved_conflicts": resolved_conflicts,
                    "conflict": {
                        "type": "mail-series",
                        "source": "mail",
                        "needs_resend": needs_resend,
                        "mbox": str(mbox_path),
                        "message_index": index,
                        "message_id": message_id,
                        "subject": str(message.get("Subject", "")),
                        "files": conflict_files,
                        "error": str(exc),
                        "ai_resolution": ai_resolution,
                    },
                }
            if skip_current:
                continue
        after_apply_sha = run_git(
            ["rev-parse", "HEAD"], cwd=worktree, log_path=log_path
        ).stdout.strip()
        if after_apply_sha == before_sha:
            continue
        commit_body = run_git(
            ["log", "-1", "--format=%B"], cwd=worktree, log_path=log_path
        ).stdout.rstrip()
        lines = commit_body.splitlines()
        if lines and not lines[0].startswith(REFERENCE_PATCH_PREFIXES):
            lines[0] = f"FROMLIST: {lines[0]}"
            message_file = apply_dir / f"{mbox_path.stem}-{index:04d}.message"
            write_text(message_file, "\n".join(lines) + "\n")
            run_git(
                ["commit", "--amend", "--no-gpg-sign", "-F", str(message_file)],
                cwd=worktree,
                log_path=log_path,
            )
        sha = run_git(["rev-parse", "HEAD"], cwd=worktree, log_path=log_path).stdout.strip()
        subject = run_git(
            ["log", "-1", "--format=%s"], cwd=worktree, log_path=log_path
        ).stdout.strip()
        applied.append({"sha": sha, "subject": subject})
    return {
        "status": "complete",
        "applied": applied,
        "resolved_conflicts": resolved_conflicts,
        "conflict": None,
    }


def apply_new_series_plans(
    worktree: Path,
    plans: list[dict[str, Any]],
    log_path: Path | None = None,
    history_base: str | None = None,
    resolver: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for plan in plans:
        if plan.get("status") != "new":
            continue
        applied = apply_prepared_series(
            worktree,
            Path(plan["mbox"]),
            log_path=log_path,
            history_base=history_base,
            needs_resend=(
                plan.get("linux_next_apply", {}).get("status") == "conflict"
            ),
            resolver=resolver,
        )
        applied["thread_id"] = plan["thread_id"]
        applied["message_id"] = plan["message_id"]
        applied["version"] = plan["version"]
        results.append(applied)
        if applied["status"] != "complete":
            break
    return results


def find_previous_sync(paths: Paths, platform: str, rid: str) -> dict[str, Any] | None:
    pattern = f"run_{platform}_*/analysis.json"
    for analysis_path in sorted(paths.workspace.glob(pattern), reverse=True):
        if analysis_path.parent.name == rid:
            continue
        try:
            analysis = json.loads(analysis_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if analysis.get("sync") and analysis.get("verdict") in {"SYNCED", "UPDATED"}:
            return {
                "run_id": analysis_path.parent.name,
                "analysis": analysis,
            }
    return None


def commits_in_range(
    cache: Path,
    revision_range: str,
    log_path: Path | None = None,
) -> list[dict[str, str]]:
    result = run_git(
        ["log", "--format=%H%x09%s", revision_range],
        cwd=cache,
        log_path=log_path,
    )
    commits: list[dict[str, str]] = []
    for line in result.stdout.splitlines():
        fields = line.split("\t", 1)
        if len(fields) == 2:
            commits.append({"sha": fields[0], "subject": fields[1]})
    return commits


def compare_reference_with_previous(
    cache: Path,
    previous: dict[str, Any] | None,
    references: list[dict[str, str]],
    log_path: Path | None = None,
) -> dict[str, Any] | None:
    if not previous or not references:
        return None
    current = references[0]
    old_references = previous["analysis"]["sync"].get("references", [])
    old = next(
        (item for item in old_references if item.get("branch") == current["branch"]),
        None,
    )
    if not old:
        return None
    return {
        "previous_run_id": previous["run_id"],
        "branch": current["branch"],
        "old_sha": old["sha"],
        "new_sha": current["sha"],
        "added": commits_in_range(cache, f"{old['sha']}..{current['sha']}", log_path),
        "removed": commits_in_range(cache, f"{current['sha']}..{old['sha']}", log_path),
    }


def resolve_url(section: dict[str, Any]) -> str | None:
    return section.get("url")


def reference_selectors(reference: dict[str, Any]) -> dict[str, list[str]]:
    branches: list[str] = []
    if reference.get("branch"):
        branches.append(str(reference["branch"]))
    for branch in reference.get("branches", []):
        branch = str(branch)
        if branch not in branches:
            branches.append(branch)

    patterns: list[str] = []
    for pattern in reference.get("branch_patterns", []):
        pattern = str(pattern)
        if pattern not in patterns:
            patterns.append(pattern)

    return {"branches": branches, "branch_patterns": patterns}


def reference_summary(reference: dict[str, Any]) -> str:
    selectors = reference_selectors(reference)
    parts: list[str] = []
    if selectors["branches"]:
        parts.append("branches=" + ",".join(selectors["branches"]))
    if selectors["branch_patterns"]:
        parts.append("patterns=" + ",".join(selectors["branch_patterns"]))
    return "; ".join(parts) if parts else "no reference branches configured"


def latest_next_tag(tags: list[str], pattern: str = "next-*") -> str | None:
    matching = sorted(tag for tag in tags if fnmatch.fnmatch(tag, pattern))
    return matching[-1] if matching else None


def collect_doctor_checks(
    paths: Paths, profile: dict[str, Any], resolver: dict[str, Any] | None
) -> list[Check]:
    checks: list[Check] = []

    checks.append(Check("profile", "PASS", f"loaded platform {profile['platform']}"))

    for tool in ["git", "b4"]:
        status = "PASS" if command_exists(tool) else "FAIL"
        detail = shutil.which(tool) or "not found in PATH"
        checks.append(Check(f"tool:{tool}", status, detail))
    checks.append(
        Check(
            "tool:make",
            "PASS" if command_exists("make") else "WARN",
            shutil.which("make") or "not found; current update command does not build",
        )
    )
    if resolver:
        executable = resolver["command"][0]
        checks.append(
            Check(
                "tool:ai",
                "PASS",
                f"{resolver['provider']}: {executable}",
            )
        )
    else:
        checks.append(
            Check(
                "tool:ai",
                "WARN",
                "codex and claude not found; unresolved conflicts require manual resolution",
            )
        )

    cross_compile = profile.get("build", {}).get("cross_compile", "")
    compiler = f"{cross_compile}gcc" if cross_compile else "gcc"
    checks.append(
        Check(
            f"tool:{compiler}",
            "PASS" if command_exists(compiler) else "WARN",
            shutil.which(compiler) or "compiler not found; build will fail until installed",
        )
    )

    for label, path in [
        ("state", paths.state),
        ("workspace", paths.workspace),
        ("cache", paths.cache),
    ]:
        try:
            ensure_dir(path)
            probe = path / ".write-test"
            probe.write_text("ok\n", encoding="utf-8")
            probe.unlink()
            checks.append(Check(f"writable:{label}", "PASS", str(path)))
        except OSError as exc:
            checks.append(Check(f"writable:{label}", "FAIL", f"{path}: {exc}"))

    base_url = resolve_url(profile.get("base", {}))
    checks.append(
        Check(
            "remote:linux-next",
            "PASS" if base_url else "FAIL",
            base_url or "missing linux-next URL",
        )
    )
    mainline_url = resolve_url(profile.get("mainline", {})) or DEFAULT_MAINLINE_URL
    checks.append(Check("remote:mainline", "PASS", mainline_url))

    reference = profile.get("reference", {})
    reference_url = resolve_url(reference)
    reference_optional = bool(reference.get("optional"))
    if reference_url:
        checks.append(Check("remote:reference", "PASS", reference_url))
    else:
        status = "WARN" if reference_optional else "FAIL"
        checks.append(Check("remote:reference", status, "missing reference URL in profile"))

    lock_path = paths.state / f"{profile['platform']}.lock"
    checks.append(
        Check(
            "run-lock",
            "FAIL" if lock_path.exists() else "PASS",
            str(lock_path) if lock_path.exists() else "no active lock",
        )
    )

    return checks


def make_plan(profile: dict[str, Any], args: dict[str, str], checks: list[Check]) -> dict[str, Any]:
    dry_run = parse_bool(args.get("dry_run"), default=False)
    sync_only = parse_bool(args.get("sync_only"), default=False)
    build = parse_bool(args.get("build"), default=False)
    force = parse_bool(args.get("force"), default=False)
    base_override = args.get("base")

    stages = [
        {
            "name": "select-base",
            "status": "planned",
            "detail": base_override
            or f"select latest tag matching {profile['base'].get('tag_pattern', 'next-*')}",
        },
        {
            "name": "fetch-reference",
            "status": "planned",
            "detail": reference_summary(profile.get("reference", {})),
        },
        {
            "name": "analyze-reference-stack",
            "status": "planned",
            "detail": "extract Link trailers, Message-IDs, patch-id, PENDING, WORKAROUND",
        },
        {
            "name": "discover-lore-candidates",
            "status": "planned",
            "detail": "scan configured mailing list watermarks and validate candidates with b4",
        },
        {
            "name": "detect-upstreamed-patches",
            "status": "planned",
            "detail": "use ancestry, stable patch-id, Link trailers, and range-diff evidence",
        },
        {
            "name": "rebuild-candidate-stack",
            "status": "planned",
            "detail": "create isolated worktree and apply retained/upgraded/new patches",
        },
        {
            "name": "build",
            "status": "planned" if build and not dry_run and not sync_only else "skipped",
            "detail": (
                "skipped by dry_run/sync_only"
                if dry_run or sync_only
                else "build disabled; pass build=true to enable"
                if not build
                else "build candidate and automatically repair source failures"
            ),
        },
    ]

    blocking_checks = [check.as_dict() for check in checks if check.status == "FAIL"]
    return {
        "schema_version": SCHEMA_VERSION,
        "created_at": now_utc(),
        "platform": profile["platform"],
        "mode": {
            "dry_run": dry_run,
            "sync_only": sync_only,
            "build": build,
            "force": force,
            "base_override": base_override,
        },
        "profile": profile,
        "preflight": [check.as_dict() for check in checks],
        "blocking_checks": blocking_checks,
        "stages": stages,
        "verdict": "BLOCKED" if blocking_checks and not dry_run else "DRY_RUN" if dry_run else "PLANNED",
    }


def update_stage(analysis: dict[str, Any], name: str, status: str, detail: str) -> None:
    for stage in analysis["stages"]:
        if stage["name"] == name:
            stage["status"] = status
            stage["detail"] = detail
            return
    raise AgentError(f"unknown update stage: {name}")


def build_log_tail(path: Path, lines: int = 160) -> str:
    try:
        return "\n".join(path.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:])
    except OSError:
        return ""


def run_kernel_build(
    worktree: Path,
    output: Path,
    build_config: dict[str, Any],
    jobs: int,
    log_path: Path,
    configure: bool,
) -> dict[str, Any]:
    ensure_dir(output)
    arch = str(build_config.get("arch", "arm64"))
    cross_compile = str(build_config.get("cross_compile", ""))
    common = [
        "make",
        "-C",
        str(worktree),
        f"O={output}",
        f"ARCH={arch}",
    ]
    if cross_compile:
        common.append(f"CROSS_COMPILE={cross_compile}")
    commands: list[list[str]] = []
    if configure:
        commands.append([*common, str(build_config.get("config", "defconfig"))])
    targets = [str(target) for target in build_config.get("targets", [])]
    commands.append([*common, f"-j{jobs}", *targets])

    ensure_dir(log_path.parent)
    with log_path.open("a", encoding="utf-8") as handle:
        for command in commands:
            handle.write(f"$ {' '.join(command)}\n")
            handle.flush()
            try:
                result = subprocess.run(
                    command,
                    cwd=worktree,
                    text=True,
                    errors="replace",
                    stdout=handle,
                    stderr=subprocess.STDOUT,
                    check=False,
                )
            except OSError as exc:
                handle.write(f"{exc}\n")
                return {
                    "status": "failed",
                    "returncode": None,
                    "command": command,
                    "error": str(exc),
                    "log": str(log_path),
                    "tail": build_log_tail(log_path),
                }
            if result.returncode != 0:
                return {
                    "status": "failed",
                    "returncode": result.returncode,
                    "command": command,
                    "error": f"build command exited with status {result.returncode}",
                    "log": str(log_path),
                    "tail": build_log_tail(log_path),
                }
    return {
        "status": "passed",
        "returncode": 0,
        "command": commands[-1],
        "log": str(log_path),
        "tail": build_log_tail(log_path),
    }


def repair_build_with_external(
    worktree: Path,
    platform: str,
    failure: dict[str, Any],
    resolver: dict[str, Any] | None,
    attempt: int,
    log_path: Path,
) -> dict[str, Any]:
    if not resolver:
        return {
            "status": "disabled",
            "error": "codex and claude were not found in PATH",
        }
    prompt = f"""Repair this Linux kernel candidate build failure.

Platform: {platform}
Attempt: {attempt}
Build log tail:
{failure.get('tail', '')}

Inspect the current candidate tree and identify the source-level cause. Modify only existing,
tracked kernel source files required to fix this build. Preserve linux-next behavior and the
candidate patches. Do not modify generated build output. Do not run git add, commit, reset,
checkout, clean, rebase, cherry-pick, or am. Do not create new files. Finish after editing the
source; the caller will rebuild and commit only after successful validation. If this is purely an
environment or toolchain problem, make no source changes.
"""
    command = [
        item.replace("{worktree}", str(worktree)).replace("{prompt}", prompt)
        for item in resolver["command"]
    ]
    ensure_dir(log_path.parent)
    try:
        result = subprocess.run(
            command,
            cwd=worktree,
            text=True,
            errors="replace",
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=resolver["timeout_seconds"],
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(f"attempt {attempt}: {exc}\n")
        return {"status": "failed", "error": str(exc), "log": str(log_path)}
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write(f"attempt {attempt}: {resolver['provider']}\n")
        if result.stdout:
            handle.write(result.stdout)
            if not result.stdout.endswith("\n"):
                handle.write("\n")
        if result.stderr:
            handle.write(result.stderr)
            if not result.stderr.endswith("\n"):
                handle.write("\n")
    if result.returncode != 0:
        return {
            "status": "failed",
            "error": f"build resolver exited with status {result.returncode}",
            "log": str(log_path),
        }
    modified = run_git(["diff", "--name-only"], cwd=worktree).stdout.splitlines()
    untracked = run_git(
        ["ls-files", "--others", "--exclude-standard"], cwd=worktree
    ).stdout.splitlines()
    if untracked:
        root = worktree.resolve()
        for relative in untracked:
            path = (worktree / relative).resolve()
            try:
                path.relative_to(root)
            except ValueError:
                continue
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink(missing_ok=True)
        return {
            "status": "failed",
            "error": "build resolver created untracked files: " + ", ".join(untracked),
            "log": str(log_path),
        }
    if not modified:
        return {
            "status": "no-change",
            "error": "build resolver made no source changes",
            "log": str(log_path),
        }
    try:
        run_git(["diff", "--check"], cwd=worktree)
    except AgentError as exc:
        return {"status": "failed", "error": str(exc), "log": str(log_path)}
    return {
        "status": "changed",
        "provider": resolver["provider"],
        "files": modified,
        "log": str(log_path),
    }


def build_candidate(
    cache: Path,
    worktree: Path,
    run_path: Path,
    profile: dict[str, Any],
    args: dict[str, str],
    candidate_branch: str,
    base_sha: str,
    resolver: dict[str, Any] | None,
    git_log_path: Path,
) -> dict[str, Any]:
    build_config = dict(profile.get("build", {}))
    jobs = int(args.get("jobs", os.cpu_count() or 1))
    if jobs < 1 or jobs > 512:
        raise AgentError(f"invalid build jobs: {jobs}")
    max_repairs = int(args.get("build_repair_attempts", "2"))
    if max_repairs < 0 or max_repairs > 5:
        raise AgentError(f"invalid build_repair_attempts: {max_repairs}")
    build_log = run_path / "logs" / "build.log"
    resolver_log = run_path / "logs" / "build-resolver.log"
    original_head = run_git(["rev-parse", "HEAD"], cwd=worktree).stdout.strip()
    original_untracked = set(
        run_git(
            ["ls-files", "--others", "--exclude-standard"], cwd=worktree
        ).stdout.splitlines()
    )
    result = run_kernel_build(
        worktree,
        run_path / "build",
        build_config,
        jobs,
        build_log,
        configure=True,
    )
    repairs: list[dict[str, Any]] = []
    for attempt in range(1, max_repairs + 1):
        if result["status"] == "passed":
            break
        repair = repair_build_with_external(
            worktree,
            str(profile["platform"]),
            result,
            resolver,
            attempt,
            resolver_log,
        )
        repairs.append(repair)
        if repair["status"] != "changed":
            break
        result = run_kernel_build(
            worktree,
            run_path / "build",
            build_config,
            jobs,
            build_log,
            configure=False,
        )

    result["jobs"] = jobs
    result["repairs"] = repairs
    result["output"] = str(run_path / "build")
    if result["status"] == "passed":
        modified = run_git(["diff", "--name-only"], cwd=worktree).stdout.splitlines()
        if modified:
            run_git(["add", "--", *modified], cwd=worktree, log_path=git_log_path)
            run_git(
                [
                    "-c",
                    "user.name=linux-next-agent",
                    "-c",
                    "user.email=linux-next-agent@localhost",
                    "commit",
                    "-m",
                    f"FIXUP: build: repair {profile['platform']} candidate",
                ],
                cwd=worktree,
                log_path=git_log_path,
            )
            result["fixup_commit"] = run_git(
                ["rev-parse", "HEAD"], cwd=worktree, log_path=git_log_path
            ).stdout.strip()
            result["fixup_files"] = modified
            finalize_candidate_repository(
                cache,
                worktree,
                candidate_branch,
                base_sha,
                log_path=git_log_path,
            )
        return result

    run_git(["reset", "--hard", original_head], cwd=worktree, log_path=git_log_path)
    root = worktree.resolve()
    current_untracked = set(
        run_git(
            ["ls-files", "--others", "--exclude-standard"], cwd=worktree
        ).stdout.splitlines()
    )
    for relative in sorted(current_untracked - original_untracked, reverse=True):
        path = (worktree / relative).resolve()
        try:
            path.relative_to(root)
        except ValueError:
            continue
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink(missing_ok=True)
    return result


def execute_fetch_update(
    paths: Paths,
    profile: dict[str, Any],
    args: dict[str, str],
    analysis: dict[str, Any],
    rid: str,
    run_path: Path,
    stamp: str,
    resolver: dict[str, Any] | None = None,
) -> dict[str, Any]:
    cache = paths.cache / "kernel.git"
    log_path = run_path / "logs" / "git.log"
    ensure_bare_cache(cache, log_path=log_path)

    base_url = resolve_url(profile.get("base", {}))
    if not base_url:
        raise AgentError("missing linux-next URL")
    configure_remote(cache, "linux-next", base_url, log_path=log_path)

    try:
        base = fetch_base(
            cache,
            profile.get("base", {}),
            args.get("base"),
            log_path=log_path,
        )
    except AgentError as exc:
        update_stage(analysis, "select-base", "failed", str(exc))
        raise
    update_stage(
        analysis,
        "select-base",
        "complete",
        f"{base['tag']} @ {base['sha']}",
    )

    try:
        release_cycle = fetch_mainline_cycle(
            cache, profile.get("mainline", {}), log_path=log_path
        )
    except AgentError as exc:
        update_stage(analysis, "detect-upstreamed-patches", "failed", str(exc))
        raise

    final_rid, final_run_path = unique_run_path(
        paths.workspace,
        run_id(profile["platform"], base["tag"], stamp),
    )
    os.replace(run_path, final_run_path)
    rid = final_rid
    run_path = final_run_path
    log_path = run_path / "logs" / "git.log"
    analysis["_runtime"] = {"run_id": rid, "run_path": str(run_path)}

    reference_config = profile.get("reference", {})
    reference_url = resolve_url(reference_config)
    references: list[dict[str, str]] = []
    if reference_url:
        configure_remote(cache, "reference", reference_url, log_path=log_path)
        try:
            references = fetch_reference(cache, reference_config, log_path=log_path)
        except AgentError as exc:
            update_stage(analysis, "fetch-reference", "failed", str(exc))
            raise
        detail = ", ".join(
            f"{item['branch']} @ {item['sha']}" for item in references
        ) or "no reference branches selected"
        update_stage(analysis, "fetch-reference", "complete", detail)
    elif reference_config.get("optional"):
        update_stage(analysis, "fetch-reference", "skipped", "optional reference has no URL")
    else:
        update_stage(analysis, "fetch-reference", "failed", "missing reference URL")
        raise AgentError("missing reference URL")

    previous = find_previous_sync(paths, profile["platform"], rid)
    comparison = compare_reference_with_previous(
        cache, previous, references, log_path=log_path
    )
    if comparison:
        analysis["reference_comparison"] = comparison

    stack_sources = [
        {
            "branch": reference["branch"],
            "ref": f"refs/remotes/reference/{reference['branch']}",
            "source": "reference",
        }
        for reference in references
    ]
    stack_state: dict[str, Any] = {"pending_series": []}
    if not references and reference_config.get("optional"):
        persistent_ref, stack_state = persistent_platform_stack_ref(
            paths, cache, profile["platform"], log_path=log_path
        )
        if persistent_ref:
            analysis["persistent_stack"] = {"ref": persistent_ref}
            stack_sources.append(
                {
                    "branch": persistent_ref.removeprefix("refs/heads/"),
                    "ref": persistent_ref,
                    "source": "persistent",
                }
            )

    stacks: list[dict[str, Any]] = []
    for source in stack_sources:
        stack = reference_stack(cache, source["ref"], log_path=log_path)
        statuses = cherry_status(
            cache,
            f"refs/tags/{base['tag']}",
            source["ref"],
            stack["base"]["sha"],
            log_path=log_path,
        )
        stack["branch"] = source["branch"]
        stack["source"] = source["source"]
        stack["statuses"] = statuses
        stacks.append(stack)
    analysis["reference_stacks"] = stacks
    tracked_series = enrich_reference_tracking(
        cache, stacks, paths.cache / "mail", log_path=log_path
    )
    drop_message_ids = load_drop_message_ids()
    dropped_patches, tracked_series = apply_drop_message_ids(
        stacks, tracked_series, drop_message_ids
    )
    analysis["drop_message_ids"] = drop_message_ids
    analysis["dropped_patches"] = dropped_patches
    analysis["tracked_series"] = tracked_series
    stale_after_days = int(profile.get("stale_after_days", 30))
    analysis["stale_after_days"] = stale_after_days
    analysis["stale_series"] = identify_stale_series(
        tracked_series, stale_after_days
    )
    if stacks:
        total_commits = sum(len(stack["commits"]) for stack in stacks)
        update_stage(
            analysis,
            "analyze-reference-stack",
            "complete",
            f"identified {total_commits} classified commits across {len(stacks)} branch(es)",
        )
        upstream = classify_upstream_patches(
            paths,
            cache,
            profile["platform"],
            release_cycle,
            base,
            stacks,
            log_path=log_path,
            profile=profile,
        )
        analysis["upstream"] = upstream
        update_stage(
            analysis,
            "detect-upstreamed-patches",
            "complete",
            f"release {release_cycle['release']}: "
            f"mainline {upstream['counts']['mainline']}; "
            f"linux-next {upstream['counts']['in_next']}; "
            f"carried {upstream['counts']['carried']}",
        )
    else:
        update_stage(analysis, "analyze-reference-stack", "skipped", "no reference stack")
        analysis["upstream"] = classify_upstream_patches(
            paths,
            cache,
            profile["platform"],
            release_cycle,
            base,
            [],
            log_path=log_path,
            profile=profile,
        )
        update_stage(
            analysis,
            "detect-upstreamed-patches",
            "complete",
            f"release {release_cycle['release']}: retained cycle history",
        )

    mailing_lists = profile.get("mailing_lists", [])
    if mailing_lists:
        try:
            lore = discover_lore_candidates(
                paths,
                profile,
                reference_message_ids(cache, stacks, log_path=log_path),
                run_path,
            )
            analysis["lore"] = lore
            revision_upgrades = plan_tracked_revision_upgrades(
                tracked_series,
                stacks,
                lore,
                run_path,
                paths.cache,
            )
            analysis["revision_upgrades"] = revision_upgrades
            new_mail_series = plan_new_mail_series(
                profile,
                lore,
                tracked_series,
                revision_upgrades,
                run_path,
                paths.cache,
            )
            new_mail_series = classify_new_series_against_base(
                cache,
                f"refs/tags/{base['tag']}",
                new_mail_series,
                log_path=log_path,
            )
            if not references and reference_config.get("optional"):
                planned_other = [
                    item for item in new_mail_series if item.get("status") != "new"
                ]
                new_mail_series = planned_other + merge_pending_series(
                    list(stack_state.get("pending_series", [])),
                    [
                        item
                        for item in new_mail_series
                        if item.get("status") == "new"
                    ],
                )
            analysis["new_mail_series"] = new_mail_series
            candidate_count = sum(
                len(item["candidates"]) for item in lore["lists"]
            )
            fetched_count = sum(
                sum(
                    1
                    for candidate in item["candidates"]
                    if candidate["status"] == "downloaded"
                    and not candidate.get("download", {}).get("cache_hit")
                )
                for item in lore["lists"]
            )
            cache_hit_count = sum(
                sum(
                    1
                    for candidate in item["candidates"]
                    if candidate["status"] == "downloaded"
                    and candidate.get("download", {}).get("cache_hit")
                )
                for item in lore["lists"]
            )
            pending_count = sum(
                sum(
                    1
                    for candidate in item["candidates"]
                    if candidate["status"] in {"deferred", "failed"}
                )
                for item in lore["lists"]
            )
            upgrade_count = sum(
                1 for item in revision_upgrades if item["status"] == "upgrade"
            )
            ambiguous_count = sum(
                1 for item in revision_upgrades if item["status"] in {"ambiguous", "failed"}
            )
            new_series_count = sum(
                1 for item in new_mail_series if item["status"] == "new"
            )
            update_stage(
                analysis,
                "discover-lore-candidates",
                "complete",
                f"found {candidate_count} candidate series; "
                f"fetched {fetched_count}; cache hits {cache_hit_count}; "
                f"pending {pending_count}; "
                f"tracked upgrades {upgrade_count}; new platform series {new_series_count}; "
                f"ambiguous {ambiguous_count}",
            )
        except AgentError as exc:
            analysis["lore"] = {"error": str(exc), "lists": []}
            try:
                analysis["revision_upgrades"] = plan_tracked_revision_upgrades(
                    tracked_series,
                    stacks,
                    analysis["lore"],
                    run_path,
                    paths.cache,
                )
            except AgentError as planning_error:
                analysis["revision_upgrades"] = []
                analysis["tracked_mail_error"] = str(planning_error)
            analysis["new_mail_series"] = []
            update_stage(
                analysis,
                "discover-lore-candidates",
                "warning",
                str(exc),
            )
    else:
        update_stage(
            analysis,
            "discover-lore-candidates",
            "skipped",
            "no mailing lists configured",
        )

    try:
        candidate = create_candidate_worktree(
            cache,
            run_path / "kernel",
            profile["platform"],
            base["tag"],
            rid,
            log_path=log_path,
        )
    except AgentError as exc:
        update_stage(analysis, "rebuild-candidate-stack", "failed", str(exc))
        raise
    install_candidate_reference_refs(
        run_path / "kernel",
        references,
        log_path=log_path,
    )
    analysis["sync"] = {
        "cache": str(cache),
        "base": base,
        "references": references,
        "candidate": candidate,
        "git_log": str(log_path),
    }

    mail_plans_to_check = [
        item
        for item in analysis.get("revision_upgrades", [])
        if item.get("status") in {"mail", "upgrade"} and item.get("mbox")
    ] + [
        item
        for item in analysis.get("new_mail_series", [])
        if item.get("status") == "new" and item.get("mbox")
    ]
    analysis["mail_apply_checks"] = check_mail_plans_against_linux_next(
        run_path / "kernel",
        base["sha"],
        mail_plans_to_check,
        paths.cache / "mail" / "apply-checks",
        log_path=log_path,
    )

    replay_results: list[dict[str, Any]] = []
    new_series_to_apply = [
        item for item in analysis.get("new_mail_series", []) if item["status"] == "new"
    ]
    for stack_index, stack in enumerate(stacks):
        replay = replay_reference_stack(
            run_path / "kernel",
            stack,
            stack["statuses"],
            upgrades=analysis.get("revision_upgrades", []),
            new_series=(
                new_series_to_apply if stack_index == len(stacks) - 1 else None
            ),
            log_path=log_path,
            resolver=resolver,
        )
        replay["branch"] = stack["branch"]
        replay["stack_base"] = stack["base"]
        replay_results.append(replay)
        if replay["status"] == "conflict":
            analysis["replay"] = replay_results
            analysis["sync"]["candidate"]["sha"] = run_git(
                ["rev-parse", "HEAD"], cwd=run_path / "kernel", log_path=log_path
            ).stdout.strip()
            finalize_candidate_repository(
                cache,
                run_path / "kernel",
                candidate["branch"],
                base["sha"],
                log_path=log_path,
            )
            conflict = replay["conflict"]
            if conflict.get("commit"):
                conflict_detail = (
                    f"stopped at {conflict['commit']['sha']}: "
                    f"{conflict['commit']['subject']}"
                )
            else:
                conflict_detail = (
                    f"stopped applying {conflict.get('subject', 'tracked revision upgrade')}"
                )
            update_stage(
                analysis,
                "rebuild-candidate-stack",
                "conflict",
                conflict_detail,
            )
            analysis["verdict"] = "CONFLICT"
            return analysis["sync"]

    if not stacks and new_series_to_apply:
        new_results = apply_new_series_plans(
            run_path / "kernel",
            new_series_to_apply,
            log_path=log_path,
            resolver=resolver,
        )
        replay = {
            "branch": None,
            "stack_base": None,
            "status": "complete",
            "applied": [],
            "upstreamed": [],
            "dropped": [],
            "replaced": [],
            "new_series": new_results,
            "resolved_conflicts": [],
            "conflict": None,
        }
        failed_new = next(
            (item for item in new_results if item["status"] != "complete"),
            None,
        )
        if failed_new:
            replay["status"] = "conflict"
            replay["conflict"] = failed_new["conflict"]
        replay_results.append(replay)
        if failed_new:
            analysis["replay"] = replay_results
            analysis["sync"]["candidate"]["sha"] = run_git(
                ["rev-parse", "HEAD"], cwd=run_path / "kernel", log_path=log_path
            ).stdout.strip()
            finalize_candidate_repository(
                cache,
                run_path / "kernel",
                candidate["branch"],
                base["sha"],
                log_path=log_path,
            )
            update_stage(
                analysis,
                "rebuild-candidate-stack",
                "conflict",
                f"stopped applying new series patch {failed_new['conflict'].get('subject', '')}",
            )
            analysis["verdict"] = "CONFLICT"
            return analysis["sync"]

    analysis["replay"] = replay_results
    candidate_sha = run_git(
        ["rev-parse", "HEAD"], cwd=run_path / "kernel", log_path=log_path
    ).stdout.strip()
    analysis["sync"]["candidate"]["sha"] = candidate_sha
    finalize_candidate_repository(
        cache,
        run_path / "kernel",
        candidate["branch"],
        base["sha"],
        log_path=log_path,
    )
    applied_count = sum(len(result["applied"]) for result in replay_results)
    upstreamed_count = sum(len(result["upstreamed"]) for result in replay_results)
    dropped_count = sum(len(result.get("dropped", [])) for result in replay_results)
    replaced_count = sum(
        len(replacement["old_commits"])
        for result in replay_results
        for replacement in result.get("replaced", [])
        if replacement["status"] == "complete"
    )
    replacement_patch_count = sum(
        len(replacement["applied"])
        for result in replay_results
        for replacement in result.get("replaced", [])
        if replacement["status"] == "complete"
    )
    new_patch_count = sum(
        len(item["applied"])
        for result in replay_results
        for item in result.get("new_series", [])
        if item["status"] == "complete"
    )
    excluded_upstream_shas = {
        str(commit["sha"])
        for item in analysis.get("dropped_patches", [])
        for commit in item.get("commits", [])
    }
    excluded_upstream_shas.update(
        str(sha)
        for item in analysis.get("revision_upgrades", [])
        if item.get("status") == "upgrade"
        for sha in item.get("old_commits", [])
    )
    excluded_upstream_shas.update(
        str(commit["sha"])
        for result in replay_results
        for commit in result.get("applied", [])
        if commit.get("sha")
    )
    refresh_upstream_from_candidate(
        analysis["upstream"],
        run_path / "kernel",
        base["sha"],
        excluded_upstream_shas,
        paths.cache / "mail",
        log_path=log_path,
    )
    upstream_counts = analysis["upstream"]["counts"]
    update_stage(
        analysis,
        "detect-upstreamed-patches",
        "complete",
        f"release {release_cycle['release']}: "
        f"mainline {upstream_counts['mainline']}; "
        f"linux-next {upstream_counts['in_next']}; "
        f"carried {upstream_counts['carried']}",
    )
    update_stage(
        analysis,
        "rebuild-candidate-stack",
        "complete",
        f"applied {applied_count} retained commits; replaced {replaced_count} old commits "
        f"with {replacement_patch_count} newer patches; applied {new_patch_count} patches "
        f"from new platform series; skipped {upstreamed_count} already upstream; "
        f"dropped {dropped_count} by state policy",
    )
    analysis["verdict"] = "UPDATED" if stacks or new_patch_count else "SYNCED"
    if parse_bool(args.get("build"), default=False):
        build = build_candidate(
            cache,
            run_path / "kernel",
            run_path,
            profile,
            args,
            candidate["branch"],
            base["sha"],
            resolver,
            log_path,
        )
        analysis["build"] = build
        if build["status"] == "passed":
            fixup = build.get("fixup_commit")
            detail = "kernel build passed"
            if fixup:
                detail += f" after AI repair {str(fixup)[:12]}"
                analysis["sync"]["candidate"]["sha"] = str(fixup)
            update_stage(analysis, "build", "complete", detail)
        else:
            update_stage(
                analysis,
                "build",
                "failed",
                build.get("error", "kernel build failed"),
            )
            analysis["verdict"] = "BUILD_FAILED"
    else:
        update_stage(analysis, "build", "skipped", "build disabled")
    return analysis["sync"]


def resolved_conflicts_from_replay(
    replay_results: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    resolved = [
        conflict
        for result in replay_results
        for conflict in result.get("resolved_conflicts", [])
    ]
    resolved.extend(
        conflict
        for result in replay_results
        for replacement in result.get("replaced", [])
        for conflict in replacement.get("resolved_conflicts", [])
    )
    resolved.extend(
        conflict
        for result in replay_results
        for series in result.get("new_series", [])
        for conflict in series.get("resolved_conflicts", [])
    )
    return resolved


def mail_apply_conflicts(analysis: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "type": "linux-next-mail-preflight",
            "source": "mail",
            "needs_resend": True,
            "resolved": False,
            "subject": check.get("patch_subject") or check.get("subject"),
            "message_id": check.get("message_id", ""),
            "files": check.get("files", []),
            "error": check.get("error", ""),
            "mbox": check.get("mbox", ""),
        }
        for check in analysis.get("mail_apply_checks", [])
        if check.get("status") == "conflict"
    ]


def conflict_identity(conflict: dict[str, Any]) -> tuple[str, str]:
    message_id = str(conflict.get("message_id", "")).strip().strip("<>")
    if message_id:
        return ("message-id", message_id.casefold())
    commit = conflict.get("commit") or {}
    subject = str(conflict.get("subject") or commit.get("subject") or "")
    if subject:
        return ("subject", display_patch_subject(subject))
    if commit.get("sha"):
        return ("commit", str(commit["sha"]))
    return ("files", "\0".join(sorted(str(path) for path in conflict.get("files", []))))


def dedupe_conflicts(conflicts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    deduped: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for conflict in conflicts:
        identity = conflict_identity(conflict)
        if identity in seen:
            continue
        seen.add(identity)
        deduped.append(conflict)
    return deduped


def filter_upstreamed_mail_conflicts(
    conflicts: list[dict[str, Any]], upstream: dict[str, Any]
) -> list[dict[str, Any]]:
    upstreamed_statuses = {"mainline", "in_next", "historical"}
    upstreamed = [
        item
        for item in dedupe_upstream_records(list(upstream.get("patches", [])))
        if item.get("status") in upstreamed_statuses
    ]
    message_ids = {
        str(message_id).strip().strip("<>").casefold()
        for item in upstreamed
        for message_id in item.get("message_ids", [])
        if message_id
    }
    subjects = {
        normalize_patch_subject(str(item.get("subject", "")))
        for item in upstreamed
        if item.get("subject")
    }

    filtered: list[dict[str, Any]] = []
    for conflict in conflicts:
        message_id = str(conflict.get("message_id", "")).strip().strip("<>")
        if message_id:
            if message_id.casefold() in message_ids:
                continue
        else:
            commit = conflict.get("commit") or {}
            subject = conflict.get("subject") or commit.get("subject") or ""
            if normalize_patch_subject(str(subject)) in subjects:
                continue
        filtered.append(conflict)
    return dedupe_conflicts(filtered)


def mail_conflicts_requiring_resend(
    analysis: dict[str, Any], upstream: dict[str, Any]
) -> list[dict[str, Any]]:
    replay = analysis.get("replay", [])
    direct_mail_conflicts = mail_apply_conflicts(analysis)
    replay_mail_conflicts = [
        item
        for item in (
            [
                result["conflict"]
                for result in replay
                if result.get("conflict")
                and result["conflict"].get("source") == "mail"
                and result["conflict"].get("needs_resend")
            ]
            + [
                item
                for item in resolved_conflicts_from_replay(replay)
                if item.get("source") == "mail" and item.get("needs_resend")
            ]
        )
    ]
    return filter_upstreamed_mail_conflicts(
        direct_mail_conflicts + replay_mail_conflicts,
        upstream,
    )


def summary_markdown(run: dict[str, Any], run_path: Path) -> str:
    lines = [
        f"Platform: {run['platform']}",
        f"Run ID: {run['run_id']}",
        f"Created: {run['created_at']}",
        f"Verdict: {run['analysis']['verdict']}",
    ]
    if run["analysis"].get("error"):
        lines.append(f"Error: {run['analysis']['error']}")
    sync = run["analysis"].get("sync")
    if sync:
        lines.extend(
            [
            f"Base: {sync['base']['tag']} @ {sync['base']['sha']}",
            "Reference: "
            + (
                ", ".join(
                    f"{item['branch']} @ {item['sha']}" for item in sync["references"]
                )
                or "none"
            ),
            f"Candidate: {sync['candidate']['branch']} @ {sync['candidate']['sha']}",
            ]
        )
    build = run["analysis"].get("build")
    if build:
        lines.extend(
            [
                "",
                f"Build: {str(build.get('status', 'unknown')).upper()}",
                f"- log: {build.get('log', '-')}",
                f"- output: {build.get('output', '-')}",
                f"- AI repair attempts: {len(build.get('repairs', []))}",
            ]
        )
        if build.get("fixup_commit"):
            lines.append(f"- fixup commit: {build['fixup_commit']}")
        if build.get("status") != "passed" and build.get("error"):
            lines.append(f"- error: {build['error']}")
    upstream = run["analysis"].get("upstream")
    if upstream:
        cycle = upstream["cycle"]
        counts = upstream["counts"]
        reviewed = upstream.get("reviewed", {})
        lines.extend(
            [
                "",
                f"Release cycle: {cycle['rc1_tag']} ({cycle['release']})",
                f"- mainline {cycle['release']}: {counts['mainline']}",
                f"- linux-next, likely {cycle['likely_next']}: {counts['in_next']}",
                f"- carried by agent: {counts['carried']}",
                f"- already in older releases: {counts['historical']}",
                "- review tags: "
                + ", ".join(
                    f"{name}={reviewed.get(name, 0)}" for name in REVIEW_TRAILERS
                ),
            ]
        )
    replay_results = run["analysis"].get("replay", [])
    if replay_results:
        applied_count = sum(len(result["applied"]) for result in replay_results)
        upstreamed_count = sum(len(result["upstreamed"]) for result in replay_results)
        dropped_count = sum(len(result.get("dropped", [])) for result in replay_results)
        revisions_by_id = {
            item.get("id"): item
            for item in run["analysis"].get("revision_upgrades", [])
        }
        completed_replacements = [
            replacement
            for result in replay_results
            for replacement in result.get("replaced", [])
            if replacement["status"] == "complete"
        ]
        upgraded_count = sum(
            len(replacement["old_commits"])
            for replacement in completed_replacements
            if revisions_by_id.get(replacement.get("upgrade_id"), {}).get("status")
            == "upgrade"
        )
        mail_replay_count = sum(
            len(replacement["old_commits"])
            for replacement in completed_replacements
            if revisions_by_id.get(replacement.get("upgrade_id"), {}).get("status")
            == "mail"
        )
        replacement_patch_count = sum(
            len(replacement["applied"])
            for result in replay_results
            for replacement in result.get("replaced", [])
            if replacement["status"] == "complete"
        )
        replaced_upgrade_ids = {
            replacement["upgrade_id"]
            for result in replay_results
            for replacement in result.get("replaced", [])
            if replacement["status"] == "complete"
        }
        new_series_count = sum(
            1
            for result in replay_results
            for item in result.get("new_series", [])
            if item["status"] == "complete"
        )
        new_patch_count = sum(
            len(item["applied"])
            for result in replay_results
            for item in result.get("new_series", [])
            if item["status"] == "complete"
        )
        reference_count = sum(
            len(stack["commits"])
            for stack in run["analysis"].get("reference_stacks", [])
            if stack.get("source") != "persistent"
        )
        previous_candidate_count = sum(
            len(stack["commits"])
            for stack in run["analysis"].get("reference_stacks", [])
            if stack.get("source") == "persistent"
        )
        candidate_count = applied_count + replacement_patch_count + new_patch_count
        lines.extend(
            [
                "",
                f"Candidate stack: {candidate_count} commits",
                f"- reference: {reference_count} commits",
            ]
        )
        if previous_candidate_count:
            lines.append(f"- previous candidate: {previous_candidate_count} commits")
        lines.extend(
            [
                f"- retained: {applied_count}",
                f"- replayed from mailing list: {mail_replay_count}",
                f"- replaced by newer mail revision: {upgraded_count}",
                f"- already upstream: {upstreamed_count}",
                f"- dropped by state policy: {dropped_count}",
                f"- new mail series: {new_series_count} ({new_patch_count} patches)",
            ]
        )
        completed_upgrades = [
            item
            for item in run["analysis"].get("revision_upgrades", [])
            if item.get("id") in replaced_upgrade_ids and item.get("status") == "upgrade"
        ]
        if completed_upgrades:
            lines.append("Replaced series:")
            for item in completed_upgrades:
                patch_count = len(
                    item.get("selected_indices", item.get("old_commits", []))
                )
                lines.append(
                    f"- {item.get('title', 'tracked series')}: "
                    f"v{item['old_version']} -> v{item['new_version']} "
                    f"({patch_count} patches)"
                )
        resolved_conflicts = resolved_conflicts_from_replay(replay_results)
        mail_conflicts = mail_conflicts_requiring_resend(
            run["analysis"],
            run["analysis"].get("upstream", {}),
        )
        if mail_conflicts:
            lines.append(
                f"Mail conflicts requiring resend: {len(mail_conflicts)} patches"
            )
            for item in mail_conflicts:
                subject = display_patch_subject(item.get("subject", "unknown patch"))
                files = ", ".join(item.get("files", [])) or "files not detected"
                lines.append(f"- {subject}: {files}")
                if item.get("message_id"):
                    lines.append(f"  Message-ID: {item['message_id']}")
        if resolved_conflicts:
            lines.append(f"Auto-resolved conflicts: {len(resolved_conflicts)} patches")
            for item in resolved_conflicts:
                subject = display_patch_subject(item.get("subject", "unknown patch"))
                files = ", ".join(item.get("files", [])) or "files not detected"
                action = " (mail patch still needs resend)" if item.get("needs_resend") else ""
                lines.append(f"- {subject} [{item['resolution']}]: {files}{action}")
        conflict = next(
            (result["conflict"] for result in replay_results if result.get("conflict")),
            None,
        )
        if conflict:
            mail_conflict_keys = {conflict_identity(item) for item in mail_conflicts}
            if (
                conflict.get("source") == "mail"
                and conflict.get("needs_resend")
                and conflict_identity(conflict) in mail_conflict_keys
            ):
                pass
            elif (
                conflict.get("source") == "mail"
                and conflict.get("needs_resend")
            ):
                lines.append(
                    "Mail conflict requiring resend: "
                    f"{display_patch_subject(conflict.get('subject', 'unknown patch'))}"
                )
                if conflict.get("message_id"):
                    lines.append(f"- Message-ID: {conflict['message_id']}")
            elif conflict.get("source") == "mail":
                lines.append(
                    "Mail integration stopped; the patch applies to clean linux-next: "
                    f"{display_patch_subject(conflict.get('subject', 'unknown patch'))}"
                )
            elif conflict.get("commit"):
                lines.append(
                    "Internal reference conflict: "
                    f"{conflict['commit']['sha']} {conflict['commit']['subject']}"
                )
            else:
                lines.append(
                    "Internal reference conflict: "
                    f"{conflict.get('subject', 'unknown patch')}"
                )
            for path in conflict["files"]:
                lines.append(f"- {path}")
    comparison = run["analysis"].get("reference_comparison")
    if comparison:
        lines.append(
            f"Reference changes since {comparison['previous_run_id']}: "
            f"+{len(comparison['added'])} -{len(comparison['removed'])}"
        )
    stale_series = run["analysis"].get("stale_series", [])
    if stale_series:
        stale_after_days = run["analysis"].get("stale_after_days", 30)
        lines.append(
            f"Stale series: {len(stale_series)} "
            f"(no update for at least {stale_after_days} days)"
        )
        for series in stale_series:
            lines.append(
                f"- v{series.get('version', '?')} {series['title']}: "
                f"{series['patch_count']} patches, {series['age_days']} days old"
            )
    lore = run["analysis"].get("lore")
    if lore:
        if lore.get("error"):
            lines.append(f"Mail discovery: warning - {lore['error']}")
        else:
            candidates = sum(len(item["candidates"]) for item in lore["lists"])
            fetched = sum(
                sum(
                    1
                    for candidate in item["candidates"]
                    if candidate["status"] == "downloaded"
                    and not candidate.get("download", {}).get("cache_hit")
                )
                for item in lore["lists"]
            )
            cache_hits = sum(
                sum(
                    1
                    for candidate in item["candidates"]
                    if candidate["status"] == "downloaded"
                    and candidate.get("download", {}).get("cache_hit")
                )
                for item in lore["lists"]
            )
            pending = sum(
                sum(1 for candidate in item["candidates"] if candidate["status"] in {"deferred", "failed"})
                for item in lore["lists"]
            )
            lines.append(
                f"Mail discovery: {candidates} candidate series, "
                f"{fetched} fetched, {cache_hits} cache hits, {pending} pending"
            )
    revision_upgrades = run["analysis"].get("revision_upgrades", [])
    if revision_upgrades:
        upgraded = [item for item in revision_upgrades if item["status"] == "upgrade"]
        ambiguous = [
            item for item in revision_upgrades if item["status"] in {"ambiguous", "failed"}
        ]
        lines.append(
            f"Tracked revisions: {len(upgraded)} upgrades, {len(ambiguous)} ambiguous/failed"
        )
    new_mail_series = run["analysis"].get("new_mail_series", [])
    if new_mail_series:
        new_count = sum(1 for item in new_mail_series if item["status"] == "new")
        ambiguous_count = sum(
            1 for item in new_mail_series if item["status"] in {"ambiguous", "failed"}
        )
        lines.append(
            f"New-series planning: {new_count} accepted, "
            f"{ambiguous_count} ambiguous/failed"
        )
        for item in new_mail_series:
            if item["status"] == "new":
                lines.append(
                    f"- new: v{item['version']} {item['subject']} "
                    f"({item['patch_count']} patches)"
                )

    lines.extend(["", "Preflight:"])
    for check in run["analysis"]["preflight"]:
        lines.append(f"- {check['status']}: {check['name']} - {check['detail']}")

    lines.extend(["", "Stages:"])
    for stage in run["analysis"]["stages"]:
        lines.append(f"- {stage['status']}: {stage['name']} - {stage['detail']}")

    lines.extend(
        [
            "",
            "Artifacts:",
            f"- inputs: {run_path / 'inputs.json'}",
            f"- analysis: {run_path / 'analysis.json'}",
            f"- dashboard: {run_path / 'report' / 'dashboard.html'}",
            f"- proposed state: {run_path / 'state' / 'proposed-state.json'}",
        ]
    )
    if (run_path / "logs" / "git.log").exists():
        lines.append(f"- git log: {run_path / 'logs' / 'git.log'}")
    if (run_path / "artifacts" / "reference-stack.json").exists():
        lines.append(
            f"- reference stack: {run_path / 'artifacts' / 'reference-stack.json'}"
        )
    if (run_path / "artifacts" / "lore-candidates.json").exists():
        lines.append(
            f"- lore candidates: {run_path / 'artifacts' / 'lore-candidates.json'}"
        )
    if (run_path / "artifacts" / "tracked-revisions.json").exists():
        lines.append(
            f"- tracked revisions: {run_path / 'artifacts' / 'tracked-revisions.json'}"
        )
    if (run_path / "artifacts" / "new-mail-series.json").exists():
        lines.append(
            f"- new mail series: {run_path / 'artifacts' / 'new-mail-series.json'}"
        )
    if (run_path / "artifacts" / "upstream-status.json").exists():
        lines.append(
            f"- upstream status: {run_path / 'artifacts' / 'upstream-status.json'}"
        )
    if (run_path / "logs" / "b4.log").exists():
        lines.append(f"- b4 log: {run_path / 'logs' / 'b4.log'}")
    if (run_path / "logs" / "conflict-resolver.log").exists():
        lines.append(
            f"- conflict resolver log: {run_path / 'logs' / 'conflict-resolver.log'}"
        )
    return "\n".join(lines) + "\n"


def dashboard_styles() -> str:
    return """
body{margin:0;background:#f4f6f8;color:#17202a;font:14px Arial,sans-serif}
header{background:#17202a;color:#fff;padding:24px 32px}header h1{margin:0 0 6px;font-size:24px}header p{margin:0;color:#c7d0d9}
main{max-width:1320px;margin:0 auto;padding:24px 32px}.metrics{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin-bottom:24px}
.metric{background:#fff;border:1px solid #dce2e7;border-radius:6px;padding:16px}.metric strong{display:block;font-size:26px;margin-top:6px}.mainline strong{color:#16794b}.next strong{color:#a35b00}.carried strong{color:#2458a6}.conflict strong{color:#b42318}
section{margin:24px 0}h2{font-size:18px;margin:0 0 12px}table{width:100%;border-collapse:collapse;background:#fff;border:1px solid #dce2e7}th,td{text-align:left;padding:10px 12px;border-bottom:1px solid #e7ebef;vertical-align:top}th{background:#eef1f4;font-size:12px;text-transform:uppercase}tr:last-child td{border-bottom:0}.status{font-weight:700}.status-mainline{color:#16794b}.status-in_next{color:#a35b00}.status-carried{color:#2458a6}.status-historical{color:#66717d}.needs-resend{color:#b42318;font-weight:700}.reviews summary{cursor:pointer;white-space:nowrap}.reviews div{margin-top:8px;line-height:1.5}.reviews strong{font-size:12px}a{color:#2458a6}code{font-size:12px}@media(max-width:700px){header,main{padding:18px}table{display:block;overflow:auto;white-space:nowrap}}
""".strip()


def platform_dashboard_html(run: dict[str, Any]) -> str:
    analysis = run["analysis"]
    upstream = analysis.get("upstream", {})
    cycle = upstream.get("cycle", {})
    build = analysis.get("build", {})
    patches = sorted(
        dedupe_upstream_records(list(upstream.get("patches", []))),
        key=lambda item: (str(item.get("status")), str(item.get("subject"))),
    )
    counts = {
        status: sum(1 for item in patches if item.get("status") == status)
        for status in ("mainline", "in_next", "carried", "historical")
    }
    reviewed = {
        trailer: sum(
            1
            for item in patches
            if item.get("status") != "historical"
            and item.get("trailers", {}).get(trailer)
        )
        for trailer in REVIEW_TRAILERS
    }
    unresolved_conflicts = [
        item["conflict"]
        for item in analysis.get("replay", [])
        if item.get("conflict")
    ]
    resolved_conflicts = resolved_conflicts_from_replay(analysis.get("replay", []))
    replay_conflicts = [
        item
        for item in unresolved_conflicts + resolved_conflicts
        if not item.get("needs_resend")
    ]
    mail_conflicts = mail_conflicts_requiring_resend(analysis, upstream)
    mail_conflict_keys = {conflict_identity(item) for item in mail_conflicts}
    conflicts = mail_conflicts + [
        item
        for item in replay_conflicts
        if conflict_identity(item) not in mail_conflict_keys
    ]
    reference_conflicts = [
        item for item in conflicts if item.get("source") == "reference"
    ]
    reference_failures = [
        item for item in reference_conflicts if not item.get("resolved")
    ]
    reference_resolutions = [
        item for item in reference_conflicts if item.get("resolved")
    ]
    if reference_failures:
        reference_metric = (
            "Reference failures",
            len(reference_failures),
            " conflict",
        )
    elif reference_resolutions:
        reference_metric = (
            "Reference resolutions",
            len(reference_resolutions),
            "",
        )
    else:
        reference_metric = ("Reference failures", 0, "")
    rows: list[str] = []
    labels = {
        "mainline": f"Mainline {cycle.get('release', '')}",
        "in_next": f"linux-next, likely {cycle.get('likely_next', '')}",
        "carried": "Carried by agent",
        "historical": "Older release",
    }
    for patch in patches:
        status = str(patch.get("status", "carried"))
        trailers = patch.get("trailers", {})
        review = ", ".join(
            f"{name.removesuffix('-by')} {len(trailers.get(name, []))}"
            for name in REVIEW_TRAILERS
            if trailers.get(name)
        ) or "-"
        review_html = html.escape(review)
        if review != "-":
            details = "".join(
                f"<div><strong>{html.escape(name)}:</strong><br>"
                + "<br>".join(html.escape(str(value)) for value in trailers[name])
                + "</div>"
                for name in REVIEW_TRAILERS
                if trailers.get(name)
            )
            review_html = (
                f'<details class="reviews"><summary>{review_html}</summary>'
                f"{details}</details>"
            )
        version = f"v{patch['version']}" if patch.get("version") else "-"
        author_name = str(patch.get("author_name", "")).strip()
        author_email = str(patch.get("author_email", "")).strip()
        author = html.escape(author_name or author_email or "-")
        if author_name and author_email:
            author += f"<br><small>{html.escape(author_email)}</small>"
        rows.append(
            "<tr>"
            f"<td>{html.escape(str(patch.get('subject', '')))}</td>"
            f"<td>{author}</td>"
            f"<td>{html.escape(version)}</td>"
            f"<td class=\"status status-{html.escape(status)}\">{html.escape(labels.get(status, status))}</td>"
            f"<td>{review_html}</td>"
            f"<td><code>{html.escape(str(patch.get('source_sha', ''))[:12])}</code></td>"
            "</tr>"
        )
    if not rows:
        rows.append('<tr><td colspan="6">No tracked patches in this release cycle.</td></tr>')
    conflict_rows: list[str] = []
    for conflict in conflicts:
        commit = conflict.get("commit", {})
        subject = display_patch_subject(
            str(conflict.get("subject") or commit.get("subject") or "unknown patch")
        )
        is_mail = conflict.get("source") == "mail"
        source = "Mailing list" if is_mail else "Internal reference"
        if is_mail and conflict.get("needs_resend"):
            status = "Conflict"
        elif is_mail and conflict.get("resolved"):
            status = "Resolved"
        elif is_mail:
            status = "Integration stopped"
        elif conflict.get("resolved"):
            status = "Resolved"
        else:
            status = "Reference conflict"
        message_id = str(conflict.get("message_id", ""))
        files = ", ".join(str(path) for path in conflict.get("files", [])) or "-"
        conflict_rows.append(
            "<tr>"
            f"<td>{html.escape(subject)}</td>"
            f"<td>{html.escape(source)}</td>"
            f"<td><code>{html.escape(message_id or '-')}</code></td>"
            f"<td>{html.escape(files)}</td>"
            f'<td class="{"needs-resend" if conflict.get("needs_resend") else ""}">{html.escape(status)}</td>'
            "</tr>"
        )
    conflict_section = ""
    if conflict_rows:
        conflict_section = (
            "<section><h2>Conflicts</h2><table><thead><tr><th>Patch</th>"
            "<th>Source</th><th>Message-ID</th><th>Files</th><th>Status</th>"
            f"</tr></thead><tbody>{''.join(conflict_rows)}</tbody></table></section>"
        )
    title = f"{run['platform']} kernel patch dashboard"
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{html.escape(title)}</title><style>{dashboard_styles()}</style></head><body>
<header><h1>{html.escape(title)}</h1><p>{html.escape(str(cycle.get('rc1_tag', 'release cycle unavailable')))} · linux-next {html.escape(str(upstream.get('linux_next', {}).get('tag', '-')))} · {html.escape(str(run['created_at']))}</p></header>
<main><div class="metrics"><div class="metric mainline">Mainline {html.escape(str(cycle.get('release', '')))}<strong>{counts.get('mainline', 0)}</strong></div><div class="metric next">Likely {html.escape(str(cycle.get('likely_next', '')))}<strong>{counts.get('in_next', 0)}</strong></div><div class="metric carried">Carried<strong>{counts.get('carried', 0)}</strong></div><div class="metric">Build<strong>{html.escape(str(build.get('status', 'not run')).upper())}</strong></div><div class="metric">Stale series<strong>{len(analysis.get('stale_series', []))}</strong></div><div class="metric conflict">Conflicts<strong>{len(mail_conflicts)}</strong></div><div class="metric{reference_metric[2]}">{reference_metric[0]}<strong>{reference_metric[1]}</strong></div></div>
{conflict_section}
<section><h2>Review coverage</h2><div class="metrics">{''.join(f'<div class="metric">{html.escape(name)}<strong>{reviewed.get(name, 0)}</strong></div>' for name in REVIEW_TRAILERS)}</div></section>
<section><h2>Patches</h2><table><thead><tr><th>Patch</th><th>Author</th><th>Version</th><th>Status</th><th>Review tags</th><th>Source</th></tr></thead><tbody>{''.join(rows)}</tbody></table></section></main></body></html>"""


def acquire_run_lock(path: Path, rid: str) -> None:
    ensure_dir(path.parent)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError as exc:
        raise AgentError(f"active run lock exists: {path}") from exc
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(f"run_id={rid}\npid={os.getpid()}\n")


def command_update(
    paths: Paths,
    args: dict[str, str],
    *,
    emit: bool = True,
    result: dict[str, Any] | None = None,
) -> int:
    platform = args.get("platform")
    if not platform:
        raise AgentError("missing required argument: platform=<name>")
    profile = load_profile(paths, platform)
    resolver = detect_ai_tool()
    checks = collect_doctor_checks(paths, profile, resolver)
    analysis = make_plan(profile, args, checks)

    stamp = run_stamp()
    initial_base = (
        args.get("base") or "dry-run"
        if analysis["verdict"] == "DRY_RUN"
        else "pending"
    )
    rid, run_path = unique_run_path(
        paths.workspace,
        run_id(platform, initial_base, stamp),
    )
    for subdir in ["conflicts", "logs", "artifacts", "report", "state"]:
        ensure_dir(run_path / subdir)

    inputs = {
        "schema_version": SCHEMA_VERSION,
        "created_at": analysis["created_at"],
        "run_id": rid,
        "argv": args,
        "paths": {
            "root": str(paths.root),
            "state": str(paths.state),
            "workspace": str(paths.workspace),
            "cache": str(paths.cache),
        },
    }
    lock_path = paths.state / f"{platform}.lock"
    lock_acquired = False
    if analysis["verdict"] == "PLANNED":
        try:
            acquire_run_lock(lock_path, rid)
            lock_acquired = True
            execute_fetch_update(
                paths,
                profile,
                args,
                analysis,
                rid,
                run_path,
                stamp,
                resolver=resolver,
            )
        except AgentError as exc:
            analysis["verdict"] = "FAILED"
            analysis["error"] = str(exc)
        except Exception as exc:
            analysis["verdict"] = "FAILED"
            analysis["error"] = f"unexpected {type(exc).__name__}: {exc}"
        finally:
            if lock_acquired:
                lock_path.unlink(missing_ok=True)

    runtime = analysis.pop("_runtime", None)
    if runtime:
        rid = runtime["run_id"]
        run_path = Path(runtime["run_path"])
    inputs["run_id"] = rid

    persist_platform_stack_state(paths, profile, analysis)
    persist_upstream_state(paths, analysis)

    run_record = {
        "run_id": rid,
        "created_at": analysis["created_at"],
        "platform": platform,
        "analysis": analysis,
    }
    proposed_state = {
        "schema_version": SCHEMA_VERSION,
        "platform": platform,
        "last_run_id": rid,
        "last_run_verdict": analysis["verdict"],
        "updated_at": analysis["created_at"],
        "sync": analysis.get("sync"),
        "note": "proposed only; kernel build and successful state promotion are not implemented",
    }

    atomic_write_json(run_path / "inputs.json", inputs)
    atomic_write_json(run_path / "analysis.json", analysis)
    if analysis.get("reference_stacks"):
        atomic_write_json(
            run_path / "artifacts" / "reference-stack.json",
            {
                "stacks": analysis["reference_stacks"],
                "tracked_series": analysis.get("tracked_series", []),
                "replay": analysis.get("replay", []),
                "comparison": analysis.get("reference_comparison"),
            },
        )
    if analysis.get("lore"):
        atomic_write_json(
            run_path / "artifacts" / "lore-candidates.json",
            analysis["lore"],
        )
    if analysis.get("revision_upgrades") is not None:
        atomic_write_json(
            run_path / "artifacts" / "tracked-revisions.json",
            {"upgrades": analysis.get("revision_upgrades", [])},
        )
    if analysis.get("new_mail_series") is not None:
        atomic_write_json(
            run_path / "artifacts" / "new-mail-series.json",
            {"series": analysis.get("new_mail_series", [])},
        )
    if analysis.get("upstream"):
        atomic_write_json(
            run_path / "artifacts" / "upstream-status.json",
            analysis["upstream"],
        )
    atomic_write_json(run_path / "state" / "proposed-state.json", proposed_state)
    write_text(run_path / "report" / "summary.md", summary_markdown(run_record, run_path))
    write_text(
        run_path / "report" / "dashboard.html", platform_dashboard_html(run_record)
    )

    summary_path = run_path / "report" / "summary.md"
    if result is not None:
        result.update(
            {
                "platform": platform,
                "run_id": rid,
                "run_path": str(run_path),
                "summary": str(summary_path),
                "dashboard": str(run_path / "report" / "dashboard.html"),
                "analysis": analysis,
            }
        )
    if emit:
        print(f"run_id={rid}")
        print(f"summary={summary_path}")
        print(f"dashboard={run_path / 'report' / 'dashboard.html'}")
        print(
            "build="
            + str(analysis.get("build", {}).get("status", "not-run")).upper()
        )
        print(f"verdict={analysis['verdict']}")

    return 0 if analysis["verdict"] in {"DRY_RUN", "SYNCED", "UPDATED"} else 1


def configured_platforms(paths: Paths) -> list[str]:
    platforms: list[str] = []
    for path in sorted(paths.profiles.glob("*.json")):
        if path.name.endswith(".example.json"):
            continue
        try:
            profile = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise AgentError(f"failed to load profile {path}: {exc}") from exc
        platform = str(profile.get("platform", ""))
        if platform:
            platforms.append(platform)
    if not platforms:
        raise AgentError("no platform profiles found")
    return platforms


def batch_platform_summary(record: dict[str, Any]) -> dict[str, Any]:
    analysis = record.get("analysis", {})
    replay = analysis.get("replay", [])
    candidate_commits = sum(
        len(result.get("applied", []))
        + sum(
            len(item.get("applied", []))
            for item in result.get("replaced", [])
            if item.get("status") == "complete"
        )
        + sum(
            len(item.get("applied", []))
            for item in result.get("new_series", [])
            if item.get("status") == "complete"
        )
        for result in replay
    )
    new_series = [
        item for item in analysis.get("new_mail_series", []) if item.get("status") == "new"
    ]
    pending = sum(
        1
        for mailing_list in analysis.get("lore", {}).get("lists", [])
        for candidate in mailing_list.get("candidates", [])
        if candidate.get("status") in {"deferred", "failed"}
    )
    upstream = analysis.get("upstream", {})
    report_mail_conflicts = mail_conflicts_requiring_resend(analysis, upstream)
    upstream_counts = upstream.get("counts", {})
    cycle = upstream.get("cycle", {})
    return {
        "platform": record.get("platform", "unknown"),
        "run_id": record.get("run_id", ""),
        "summary": record.get("summary", ""),
        "dashboard": record.get("dashboard", ""),
        "verdict": analysis.get("verdict", "FAILED"),
        "candidate_commits": candidate_commits,
        "new_series": len(new_series),
        "new_patches": sum(int(item.get("patch_count", 0)) for item in new_series),
        "pending": pending,
        "stale": len(analysis.get("stale_series", [])),
        "release": cycle.get("release", ""),
        "likely_next": cycle.get("likely_next", ""),
        "mainline": upstream_counts.get("mainline", 0),
        "in_next": upstream_counts.get("in_next", 0),
        "carried": upstream_counts.get("carried", candidate_commits),
        "reviewed": upstream.get("reviewed", {}),
        "build": analysis.get("build", {}).get("status", "not run"),
        "mail_conflicts": len(report_mail_conflicts),
        "error": analysis.get("error", record.get("error", "")),
    }


def batch_summary_markdown(
    rid: str, created_at: str, verdict: str, records: list[dict[str, Any]]
) -> str:
    rows = [batch_platform_summary(record) for record in records]
    lines = [
        "# All Platforms",
        "",
        f"Run ID: {rid}",
        f"Created: {created_at}",
        f"Verdict: {verdict}",
        "",
        "Platforms:",
    ]
    for row in rows:
        lines.append(
            f"- {row['platform']}: {row['verdict']}, "
            f"mainline={row['mainline']}, in_next={row['in_next']}, "
            f"carried={row['carried']}, "
            f"new_mail={row['new_series']} series / {row['new_patches']} patches, "
            f"pending={row['pending']}, stale={row['stale']}, "
            f"mail_conflicts={row['mail_conflicts']}, build={row['build']}"
        )
    lines.extend(["", "Platform reports:"])
    for row in rows:
        lines.append(f"- {row['platform']}: {row['summary'] or 'not created'}")
    return "\n".join(lines) + "\n"


def batch_dashboard_html(
    rid: str, created_at: str, verdict: str, records: list[dict[str, Any]]
) -> str:
    rows = [batch_platform_summary(record) for record in records]
    total = lambda key: sum(int(row.get(key, 0)) for row in rows)
    table_rows: list[str] = []
    for row in rows:
        dashboard = row.get("dashboard", "")
        href = (
            f"../../{html.escape(str(row['run_id']))}/report/dashboard.html"
            if dashboard
            else "#"
        )
        table_rows.append(
            "<tr>"
            f"<td><a href=\"{href}\">{html.escape(str(row['platform']))}</a></td>"
            f"<td>{html.escape(str(row['verdict']))}</td>"
            f"<td>{html.escape(str(row['build']).upper())}</td>"
            f"<td>{row['mainline']}</td><td>{row['in_next']}</td><td>{row['carried']}</td>"
            f"<td>{row['stale']}</td><td>{row['mail_conflicts']}</td>"
            "</tr>"
        )
    release = next((row["release"] for row in rows if row.get("release")), "-")
    likely_next = next(
        (row["likely_next"] for row in rows if row.get("likely_next")), "-"
    )
    title = "Linux platform patch dashboard"
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{title}</title><style>{dashboard_styles()}</style></head><body>
<header><h1>{title}</h1><p>Run {html.escape(rid)} · {html.escape(created_at)} · {html.escape(verdict)}</p></header><main>
<div class="metrics"><div class="metric mainline">Mainline {html.escape(str(release))}<strong>{total('mainline')}</strong></div><div class="metric next">Likely {html.escape(str(likely_next))}<strong>{total('in_next')}</strong></div><div class="metric carried">Carried<strong>{total('carried')}</strong></div><div class="metric">Stale series<strong>{total('stale')}</strong></div><div class="metric conflict">Mail conflicts<strong>{total('mail_conflicts')}</strong></div></div>
<section><h2>Platforms</h2><table><thead><tr><th>Platform</th><th>Verdict</th><th>Build</th><th>Mainline</th><th>linux-next</th><th>Carried</th><th>Stale</th><th>Mail conflicts</th></tr></thead><tbody>{''.join(table_rows)}</tbody></table></section></main></body></html>"""


def command_update_all(paths: Paths, args: dict[str, str]) -> int:
    stamp = run_stamp()
    rid, run_path = unique_run_path(paths.workspace, f"run_all_{stamp}")
    records: list[dict[str, Any]] = []
    exit_codes: list[int] = []
    for platform in configured_platforms(paths):
        print(f"updating={platform}")
        platform_args = {**args, "platform": platform}
        record: dict[str, Any] = {"platform": platform}
        try:
            exit_codes.append(
                command_update(paths, platform_args, emit=False, result=record)
            )
        except AgentError as exc:
            exit_codes.append(1)
            record["error"] = str(exc)
            record["analysis"] = {"verdict": "FAILED", "error": str(exc)}
        records.append(record)
        platform_analysis = record.get("analysis", {})
        platform_verdict = str(platform_analysis.get("verdict", "FAILED"))
        build_status = str(
            platform_analysis.get("build", {}).get("status", "not-run")
        ).upper()
        print(
            f"finished={platform} verdict={platform_verdict} build={build_status}"
        )

    verdicts = [record.get("analysis", {}).get("verdict", "FAILED") for record in records]
    if "FAILED" in verdicts:
        verdict = "FAILED"
    elif "BUILD_FAILED" in verdicts:
        verdict = "BUILD_FAILED"
    elif "CONFLICT" in verdicts:
        verdict = "CONFLICT"
    elif "UPDATED" in verdicts:
        verdict = "UPDATED"
    elif all(item == "DRY_RUN" for item in verdicts):
        verdict = "DRY_RUN"
    else:
        verdict = "SYNCED"

    ensure_dir(run_path / "report")
    summary_path = run_path / "report" / "summary.md"
    created_at = now_utc()
    write_text(summary_path, batch_summary_markdown(rid, created_at, verdict, records))
    dashboard_path = run_path / "report" / "dashboard.html"
    write_text(
        dashboard_path,
        batch_dashboard_html(rid, created_at, verdict, records),
    )
    atomic_write_json(
        run_path / "analysis.json",
        {
            "schema_version": SCHEMA_VERSION,
            "run_id": rid,
            "created_at": created_at,
            "verdict": verdict,
            "platforms": [batch_platform_summary(record) for record in records],
        },
    )
    print(f"run_id={rid}")
    print(f"summary={summary_path}")
    print(f"dashboard={dashboard_path}")
    print(f"verdict={verdict}")
    return 0 if all(code == 0 for code in exit_codes) else 1


def build_parser() -> argparse.ArgumentParser:
    platforms = ", ".join(
        path.stem
        for path in sorted((repo_root() / "profiles").glob("*.json"))
        if not path.name.endswith(".example.json")
    )
    parser = argparse.ArgumentParser(
        description="Update linux-next platform patch stacks and optionally build them.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=f"""examples:
  %(prog)s help
  %(prog)s --help
  %(prog)s update platform=all
  %(prog)s update platform=all build=true
  %(prog)s update platform=nord build=true jobs=192

parameters:
  platform=<name|all>       platform profile to update (required)
  build=<true|false>        build the generated candidate (default: false)
  jobs=<1..512>             parallel build jobs (default: CPU count)
  build_repair_attempts=<n> AI build repair attempts (default: 2)
  dry_run=<true|false>      inspect configuration without updating
  base=<next-tag>           override the selected linux-next tag

available platforms:
  all, {platforms}

build configuration:
  arch, cross_compile, config, and targets are read from
  profiles/<platform>.json
""",
    )
    parser.add_argument(
        "command",
        choices=["update", "help"],
        help="update candidates or show this help",
    )
    parser.add_argument("params", nargs="*", help="options in key=value form")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    ns = parser.parse_args(argv)
    if ns.command == "help":
        parser.print_help()
        return 0
    paths = build_paths(repo_root())
    try:
        args = parse_key_values(ns.params)
        if args.get("platform") == "all":
            return command_update_all(paths, args)
        return command_update(paths, args)
    except AgentError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
