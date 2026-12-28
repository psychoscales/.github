#!/usr/bin/env python3
"""Validate and publish SwiftScholar skills to ClawHub using clawhub.json."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_SITE = "https://clawhub.ai"
DEFAULT_REGISTRY = "https://clawhub.ai"
DEFAULT_NPX_PACKAGE = "clawhub@0.28.3"

SKILL_CATEGORY_SLUGS = frozenset(
    {
        "integrations",
        "automation",
        "research",
        "development",
        "productivity",
        "communication",
        "creative",
        "knowledge",
        "agents",
        "operations",
        "security",
        "finance",
        "lifestyle",
        "other",
    }
)
RESERVED_CATALOG_TOPIC_SLUGS = frozenset(
    {
        "approved",
        "audited",
        "certified",
        "clawhub",
        "community",
        "curated",
        "endorsed",
        "featured",
        "official",
        "officials",
        "openclaw",
        "recommended",
        "staff-pick",
        "trusted",
        "trusted-publisher",
        "verified",
    }
)
CATALOG_CATEGORY_LIMIT = 3
CATALOG_TOPIC_LIMIT = 5
CATALOG_TOPIC_MAX_LENGTH = 48

SLUG_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$")
OWNER_RE = re.compile(r"^[a-z0-9](?:[a-z0-9._-]{0,38}[a-z0-9])?$")
SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$")
RETRY_AFTER_RE = re.compile(r"retry[-_\s]?after[\"'=:\s]+(\d+)", re.IGNORECASE)


@dataclass
class PublishResult:
    skill: str
    slug: str
    version: str
    ok: bool
    status: str
    version_id: str = ""
    public_url: str = ""
    error: str = ""


def _strip_quotes(val: str) -> str:
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
        return val[1:-1]
    return val


def parse_skill_md(skill_md: Path) -> tuple[dict[str, str], str]:
    """Parse YAML frontmatter and return (frontmatter_dict, verbatim_body)."""
    if not skill_md.is_file():
        raise FileNotFoundError(f"Missing SKILL.md: {skill_md}")

    text = skill_md.read_text(encoding="utf-8")
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        raise ValueError(f"{skill_md}: missing opening '---' frontmatter delimiter")

    end_idx: int | None = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        raise ValueError(f"{skill_md}: missing closing '---' frontmatter delimiter")

    fm: dict[str, str] = {}
    current_key: str | None = None
    block_lines: list[str] = []

    for raw_line in lines[1:end_idx]:
        raw = raw_line.rstrip("\r\n")
        if current_key is not None and (
            raw.startswith("  ") or raw.startswith("\t") or not raw.strip()
        ):
            block_lines.append(raw.strip())
            continue
        if current_key is not None:
            fm[current_key] = " ".join(part for part in block_lines if part).strip()
            current_key = None
            block_lines = []

        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if ":" not in raw:
            raise ValueError(f"{skill_md}: invalid frontmatter line {raw!r}")
        key, val = raw.split(":", 1)
        key = key.strip()
        val = val.strip()
        if val in {">", "|", ">-", "|-"}:
            current_key = key
            block_lines = []
        else:
            fm[key] = _strip_quotes(val)

    if current_key is not None:
        fm[current_key] = " ".join(part for part in block_lines if part).strip()

    body = "".join(lines[end_idx + 1 :])
    return fm, body


def resolve_default_repo_root() -> Path:
    """Default to parent dir when vendored inside a skill repo, else cwd."""
    candidate = Path(__file__).resolve().parent.parent
    if (candidate / "skills").is_dir():
        return candidate
    return Path.cwd().resolve()


def validate_skill_md(repo_root: Path, skill_name: str) -> None:
    """Validate SKILL.md exists and has matching name and non-empty description."""
    src_dir = repo_root / "skills" / skill_name
    if not src_dir.is_dir():
        raise FileNotFoundError(f"Missing skill directory: {src_dir}")

    fm, _ = parse_skill_md(src_dir / "SKILL.md")
    name = fm.get("name", "").strip()
    description = fm.get("description", "").strip()
    if name != skill_name:
        raise ValueError(f"{skill_name}: SKILL.md frontmatter name={name!r} != {skill_name!r}")
    if not description:
        raise ValueError(f"{skill_name}: SKILL.md description is empty")


def run_suite_validator(repo_root: Path) -> None:
    """Run scripts/sync-and-validate.py --check and abort on failure."""
    validator = repo_root / "scripts" / "sync-and-validate.py"
    if not validator.is_file():
        raise FileNotFoundError(f"Validator script missing: {validator}")
    proc = subprocess.run(
        [sys.executable, str(validator), "--check"],
        cwd=str(repo_root),
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"Suite validation failed with exit code {proc.returncode}")


def normalize_topic_slug(value: str) -> str:
    """Normalize a topic label into its slug representation matching ClawHub."""
    normalized = unicodedata.normalize("NFKC", value).strip().lower()
    slug = re.sub(r"[^a-z0-9]+", "-", normalized).strip("-")
    return slug


def _validate_tags(raw_tags: Any, context: str) -> list[str]:
    if raw_tags is None:
        return ["latest"]
    if not isinstance(raw_tags, list) or not all(isinstance(t, str) for t in raw_tags):
        raise ValueError(f"{context}: tags must be a list of strings")
    clean_tags: list[str] = []
    seen: set[str] = set()
    for raw in raw_tags:
        t = raw.strip()
        if not t:
            raise ValueError(f"{context}: tags must not contain empty strings")
        if any(ch in t for ch in (",", "\n", "\r")):
            raise ValueError(f"{context}: invalid characters in tag {t!r}")
        if t not in seen:
            seen.add(t)
            clean_tags.append(t)
    if not clean_tags:
        raise ValueError(f"{context}: tags must not be empty")
    return clean_tags


def load_and_validate_manifest(
    repo_root: Path,
    manifest_path: Path,
    version_override: str,
    site_override: str,
    registry_override: str,
    owner_override: str,
    tags_override: str,
    skills_filter: str,
) -> tuple[str, str, str, str, list[str], list[tuple[str, dict[str, Any]]]]:
    """Load clawhub.json and validate all fields against skills/*/ directories."""
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Manifest file not found: {manifest_path}")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict):
        raise ValueError("Manifest root must be a JSON object")

    version = (version_override or "").strip() or str(manifest.get("version") or "").strip()
    if not version or not SEMVER_RE.match(version):
        raise ValueError(f"Invalid SemVer version: {version!r}")

    site = (site_override or "").strip() or str(manifest.get("site") or DEFAULT_SITE).strip()
    if not site.startswith(("http://", "https://")):
        raise ValueError(f"Invalid ClawHub site URL: {site!r}")

    registry = (registry_override or "").strip() or str(
        manifest.get("registry") or DEFAULT_REGISTRY
    ).strip()
    if not registry.startswith(("http://", "https://")):
        raise ValueError(f"Invalid ClawHub registry URL: {registry!r}")

    raw_owner = (owner_override or "").strip() or str(manifest.get("owner") or "").strip()
    owner = raw_owner.lstrip("@").lower()
    if not owner:
        raise ValueError(
            "ClawHub owner handle is required (set 'owner' in clawhub.json or pass --owner)."
        )
    if not OWNER_RE.match(owner):
        raise ValueError(f"Invalid ClawHub owner handle: {owner!r}")

    if tags_override.strip():
        tags = _validate_tags(
            [item for item in tags_override.split(",")],
            "--tags override",
        )
    else:
        tags = _validate_tags(manifest.get("tags"), "manifest")

    raw_skills = manifest.get("skills")
    if not isinstance(raw_skills, dict) or not raw_skills:
        raise ValueError("Manifest 'skills' must be a non-empty object")

    skills_dir = repo_root / "skills"
    if not skills_dir.is_dir():
        raise FileNotFoundError(f"Skills directory not found: {skills_dir}")
    actual_dirs = {p.name for p in skills_dir.iterdir() if p.is_dir()}
    manifest_keys = set(raw_skills.keys())
    if actual_dirs != manifest_keys:
        missing = sorted(actual_dirs - manifest_keys)
        extra = sorted(manifest_keys - actual_dirs)
        raise ValueError(
            "Manifest skills mismatch against skills/: "
            f"missing_from_manifest={missing}, unknown_in_manifest={extra}"
        )

    seen_slugs: set[str] = set()
    validated: dict[str, dict[str, Any]] = {}
    for skill_name, entry in raw_skills.items():
        if not isinstance(entry, dict):
            raise ValueError(f"Manifest entry for {skill_name!r} must be an object")

        slug = str(entry.get("slug") or "").strip()
        if not slug or not SLUG_RE.match(slug) or not (2 <= len(slug) <= 128):
            raise ValueError(f"{skill_name}: invalid slug {slug!r}")
        if slug in seen_slugs:
            raise ValueError(f"Duplicate slug in manifest: {slug!r}")
        seen_slugs.add(slug)

        display_name = str(entry.get("displayName") or "").strip()
        if not display_name or "\n" in display_name or "\r" in display_name:
            raise ValueError(f"{skill_name}: displayName must be a non-empty single line")

        raw_categories = entry.get("categories")
        if (
            not isinstance(raw_categories, list)
            or not all(isinstance(c, str) and c.strip() for c in raw_categories)
        ):
            raise ValueError(f"{skill_name}: categories must be a list of non-empty strings")
        categories: list[str] = []
        seen_cats: set[str] = set()
        for raw_cat in raw_categories:
            cat = raw_cat.strip()
            if cat not in SKILL_CATEGORY_SLUGS:
                raise ValueError(
                    f"{skill_name}: invalid category {cat!r}; "
                    f"allowed: {sorted(SKILL_CATEGORY_SLUGS)}"
                )
            if cat not in seen_cats:
                seen_cats.add(cat)
                categories.append(cat)
        if not (1 <= len(categories) <= CATALOG_CATEGORY_LIMIT):
            raise ValueError(
                f"{skill_name}: categories must contain 1..{CATALOG_CATEGORY_LIMIT} entries, "
                f"got {len(categories)}"
            )

        raw_topics = entry.get("topics", [])
        if (
            not isinstance(raw_topics, list)
            or not all(isinstance(t, str) for t in raw_topics)
        ):
            raise ValueError(f"{skill_name}: topics must be a list of strings")
        topics: list[str] = []
        seen_topic_slugs: set[str] = set()
        for raw_topic in raw_topics:
            if any(unicodedata.category(ch) == "Cf" for ch in raw_topic):
                raise ValueError(f"{skill_name}: topic contains invisible format controls: {raw_topic!r}")
            topic = re.sub(r"\s+", " ", unicodedata.normalize("NFKC", raw_topic).strip())
            if not topic:
                raise ValueError(f"{skill_name}: topics must not contain empty strings")
            if any(ch in topic for ch in (",", "\n", "\r")):
                raise ValueError(f"{skill_name}: invalid characters in topic {topic!r}")
            if len(topic) > CATALOG_TOPIC_MAX_LENGTH:
                raise ValueError(
                    f"{skill_name}: topic {topic!r} exceeds {CATALOG_TOPIC_MAX_LENGTH} chars"
                )
            topic_slug = normalize_topic_slug(topic)
            if not topic_slug:
                raise ValueError(f"{skill_name}: invalid topic {topic!r}")
            if topic_slug in RESERVED_CATALOG_TOPIC_SLUGS:
                raise ValueError(f"{skill_name}: topic {topic!r} is reserved by ClawHub")
            if topic_slug in seen_topic_slugs:
                raise ValueError(f"{skill_name}: duplicate topic slug {topic_slug!r}")
            seen_topic_slugs.add(topic_slug)
            topics.append(topic)
        if len(topics) > CATALOG_TOPIC_LIMIT:
            raise ValueError(
                f"{skill_name}: topics limit is {CATALOG_TOPIC_LIMIT}, got {len(topics)}"
            )

        validated[skill_name] = {
            "slug": slug,
            "displayName": display_name,
            "categories": categories,
            "topics": topics,
        }

    if skills_filter.strip():
        requested = [s.strip() for s in skills_filter.split(",") if s.strip()]
        if not requested:
            raise ValueError("--skills filter produced an empty list")
        selected: list[tuple[str, dict[str, Any]]] = []
        seen_req: set[str] = set()
        for name in requested:
            if name not in validated:
                raise ValueError(
                    f"Unknown skill {name!r} in --skills; valid choices: {sorted(validated)}"
                )
            if name not in seen_req:
                seen_req.add(name)
                selected.append((name, validated[name]))
    else:
        selected = [(name, validated[name]) for name in raw_skills.keys()]

    for skill_name, _ in selected:
        validate_skill_md(repo_root, skill_name)

    return version, site.rstrip("/"), registry.rstrip("/"), owner, tags, selected


def resolve_clawhub_cli(
    cli_arg: str,
    use_npx: bool,
    npx_package: str,
) -> list[str] | None:
    """Resolve explicit --cli path, installed clawhub binary, or optional npx fallback."""
    if cli_arg.strip():
        p = Path(cli_arg).expanduser().resolve()
        if not p.is_file():
            raise FileNotFoundError(f"Specified ClawHub CLI does not exist: {p}")
        return [str(p)]

    which = shutil.which("clawhub")
    if which:
        return [which]

    if use_npx:
        npx_bin = shutil.which("npx")
        if not npx_bin:
            raise RuntimeError("--use-npx was requested, but 'npx' is not installed on PATH.")
        return [npx_bin, "--yes", npx_package]

    return None


def verify_token(registry: str, owner: str, skip_auth_check: bool) -> str:
    """Validate CLAWHUB_TOKEN from env, verify /api/v1/whoami, and check org publisher access."""
    token = os.environ.get("CLAWHUB_TOKEN", "").strip()
    if not token:
        raise RuntimeError(
            "CLAWHUB_TOKEN environment variable is required when not using --dry-run."
        )
    if not token.startswith("clh_"):
        raise RuntimeError(
            "CLAWHUB_TOKEN must start with 'clh_' (personal ClawHub API token)."
        )

    if skip_auth_check:
        return token

    base = registry.rstrip("/")
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "User-Agent": "psychoscales-skills-cd/1.0",
    }
    url = f"{base}/api/v1/whoami"
    req = urllib.request.Request(url, method="GET", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            payload = json.loads((resp.read() or b"{}").decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body_snippet = ""
        try:
            body_snippet = (exc.read() or b"").decode("utf-8", errors="replace")[:300]
        except Exception:
            pass
        raise RuntimeError(
            f"ClawHub token verification failed (HTTP {exc.code}): {body_snippet}"
        ) from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"ClawHub auth check network error: {exc.reason}") from exc

    user_info = payload.get("user") if isinstance(payload.get("user"), dict) else payload
    handle = (user_info.get("handle") or "").strip().lstrip("@").lower() or "<unknown>"
    print(f"Authenticated with ClawHub as user=@{handle} (target publisher owner=@{owner})")

    if owner and handle != owner:
        stats_url = (
            f"{base}/api/v1/publishers/{urllib.parse.quote(owner, safe='')}/stats?limit=1"
        )
        stats_req = urllib.request.Request(stats_url, method="GET", headers=headers)
        try:
            with urllib.request.urlopen(stats_req, timeout=15):
                print(f"Verified publisher access for @{owner}")
        except urllib.error.HTTPError as exc:
            body_snippet = ""
            try:
                body_snippet = (exc.read() or b"").decode("utf-8", errors="replace")[:300]
            except Exception:
                pass
            if exc.code in (401, 403):
                raise RuntimeError(
                    f"ClawHub user @{handle} does not have publisher permission on @{owner} "
                    f"(HTTP {exc.code}): {body_snippet}"
                ) from exc
            if exc.code == 503:
                print(
                    "Warning: ClawHub publisher stats endpoint unavailable (HTTP 503); "
                    f"skipping @{owner} membership preflight."
                )
            else:
                raise RuntimeError(
                    f"ClawHub publisher access check failed for @{owner} "
                    f"(HTTP {exc.code}): {body_snippet}"
                ) from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(
                f"ClawHub publisher access check network error: {exc.reason}"
            ) from exc

    return token


def _parse_cli_json(stdout: str) -> dict[str, Any]:
    """Parse JSON object from CLI stdout, tolerating preamble lines (e.g. from npx)."""
    text = stdout.strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        pass

    decoder = json.JSONDecoder()
    last_obj: dict[str, Any] = {}
    idx = 0
    while True:
        start = text.find("{", idx)
        if start < 0:
            break
        try:
            obj, end = decoder.raw_decode(text, start)
        except json.JSONDecodeError:
            idx = start + 1
            continue
        if isinstance(obj, dict):
            last_obj = obj
        idx = end
    return last_obj


def _extract_retry_wait(combined_output: str, attempt: int) -> int:
    match = RETRY_AFTER_RE.search(combined_output)
    if match:
        try:
            val = int(match.group(1))
            return min(max(val, 5), 180) + 2
        except ValueError:
            pass
    return min(15 * attempt, 90)


def _write_isolated_config(config_dir: Path, registry: str, token: str | None) -> Path:
    """Create an isolated config path inside config_dir with 0600 mode when writing a token."""
    config_path = config_dir / "config.json"
    if token is None:
        return config_path
    payload = json.dumps({"registry": registry, "token": token}, indent=2) + "\n"
    fd = os.open(str(config_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
    except Exception:
        raise
    try:
        os.chmod(str(config_path), 0o600)
    except OSError:
        pass
    return config_path


def run_clawhub_publish(
    repo_root: Path,
    cli_cmd: list[str],
    skill_name: str,
    meta: dict[str, Any],
    version: str,
    changelog: str,
    site: str,
    registry: str,
    owner: str,
    tags: list[str],
    source_repo: str,
    source_commit: str,
    source_ref: str,
    config_path: Path,
    dry_run: bool,
    skip_existing: bool,
    max_retries: int,
) -> PublishResult:
    """Invoke official ClawHub CLI to validate or publish a single skill."""
    rel_skill_path = f"skills/{skill_name}"
    cmd = [
        *cli_cmd,
        "--no-input",
        "--workdir",
        str(repo_root),
        "--site",
        site,
        "--registry",
        registry,
        "skill",
        "publish",
        rel_skill_path,
        "--slug",
        meta["slug"],
        "--name",
        meta["displayName"],
        "--version",
        version,
        "--changelog",
        changelog,
        "--tags",
        ",".join(tags),
        "--categories",
        ",".join(meta["categories"]),
        "--topics",
        ",".join(meta["topics"]),
        "--json",
    ]
    if owner:
        cmd.extend(["--owner", owner])
    if source_repo and source_commit:
        cmd.extend(
            [
                "--source-repo",
                source_repo,
                "--source-commit",
                source_commit,
                "--source-path",
                rel_skill_path,
            ]
        )
        if source_ref:
            cmd.extend(["--source-ref", source_ref])
    if dry_run:
        cmd.append("--dry-run")

    env = os.environ.copy()
    env["CLAWHUB_CONFIG_PATH"] = str(config_path)
    env.pop("CLAWDHUB_CONFIG_PATH", None)
    env.pop("CLAWHUB_TOKEN", None)

    attempts = 1 if dry_run else max(1, max_retries + 1)
    last_error = ""
    last_status = ""
    public_url = f"{site.rstrip('/')}/{owner}/skills/{meta['slug']}"

    for attempt in range(1, attempts + 1):
        proc = subprocess.run(
            cmd,
            cwd=str(repo_root),
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        parsed = _parse_cli_json(proc.stdout)
        combined = f"{proc.stderr}\n{proc.stdout}".strip()

        if proc.returncode == 0:
            status = str(parsed.get("status") or "").strip()
            if dry_run:
                if parsed.get("ok") is True and status in {"would-publish", "unchanged"}:
                    return PublishResult(
                        skill=skill_name,
                        slug=str(parsed.get("slug") or meta["slug"]),
                        version=str(parsed.get("version") or version),
                        ok=True,
                        status=status,
                    )
                return PublishResult(
                    skill=skill_name,
                    slug=meta["slug"],
                    version=version,
                    ok=False,
                    status="unexpected-output",
                    error=proc.stdout.strip()
                    or proc.stderr.strip()
                    or "Unexpected dry-run JSON output from ClawHub CLI",
                )

            if parsed.get("ok") is True and status in {
                "published",
                "pending-publication",
                "submitted",
                "unchanged",
            }:
                return PublishResult(
                    skill=skill_name,
                    slug=str(parsed.get("slug") or meta["slug"]),
                    version=str(parsed.get("version") or version),
                    ok=True,
                    status=status,
                    version_id=str(parsed.get("versionId") or ""),
                    public_url=public_url,
                )

            return PublishResult(
                skill=skill_name,
                slug=meta["slug"],
                version=version,
                ok=False,
                status="unexpected-output",
                error=proc.stdout.strip()
                or proc.stderr.strip()
                or "Unexpected publish JSON output from ClawHub CLI",
            )

        last_status = f"exit-{proc.returncode}"
        last_error = (
            proc.stderr.strip()
            or proc.stdout.strip()
            or f"ClawHub CLI exited with code {proc.returncode}"
        )

        if not dry_run and skip_existing and "already exists" in combined.lower():
            return PublishResult(
                skill=skill_name,
                slug=meta["slug"],
                version=version,
                ok=True,
                status="already-exists",
                public_url=public_url,
            )

        is_rate_limit = bool(
            re.search(r"\b429\b|rate[-_\s]?limit", combined, re.IGNORECASE)
        )
        if not dry_run and is_rate_limit and attempt < attempts:
            wait_sec = _extract_retry_wait(combined, attempt)
            print(
                f"Rate limited publishing {meta['slug']} "
                f"(attempt {attempt}/{attempts}); sleeping {wait_sec}s before retry..."
            )
            time.sleep(wait_sec)
            continue
        break

    return PublishResult(
        skill=skill_name,
        slug=meta["slug"],
        version=version,
        ok=False,
        status=last_status,
        error=last_error,
    )


def format_summary_markdown(results: list[PublishResult], dry_run: bool, owner: str) -> str:
    mode = "Dry-run" if dry_run else "Publish"
    lines = [
        f"## ClawHub {mode} Summary (@{owner})",
        "",
        "| Skill | Slug | Version | Result | Status | Detail |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for res in results:
        outcome = "PASS" if res.ok else "FAIL"
        detail = (
            res.public_url
            or (f"versionId={res.version_id}" if res.version_id else "")
            or res.error
            or "-"
        )
        detail_escaped = detail.replace("|", "\\|").replace("\n", " ")
        lines.append(
            f"| `{res.skill}` | `{res.slug}` | `{res.version}` | {outcome} | `{res.status}` | {detail_escaped} |"
        )
    lines.append("")
    return "\n".join(lines)


def write_summary(
    results: list[PublishResult], dry_run: bool, owner: str, summary_file: str
) -> None:
    print()
    for res in results:
        outcome = "PASS" if res.ok else "FAIL"
        extra = res.public_url or res.version_id or res.error
        suffix = f" ({extra})" if extra else ""
        print(
            f"[{outcome}] {res.skill} -> @{owner}/{res.slug}@{res.version} "
            f"status={res.status}{suffix}"
        )

    if summary_file.strip():
        target = Path(summary_file)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as fh:
            fh.write(format_summary_markdown(results, dry_run, owner))


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repo-root",
        default="",
        help="Path to the skill repository root (defaults to parent dir if skills/ exists, else cwd)",
    )
    parser.add_argument(
        "--manifest",
        default="",
        help="Path to clawhub.json manifest (defaults to <repo-root>/clawhub.json)",
    )
    parser.add_argument(
        "--version",
        default="",
        help="Optional SemVer override (defaults to clawhub.json version)",
    )
    parser.add_argument(
        "--site",
        default="",
        help="ClawHub site URL override (defaults to clawhub.json site)",
    )
    parser.add_argument(
        "--registry",
        default="",
        help="ClawHub registry API URL override (defaults to clawhub.json registry)",
    )
    parser.add_argument(
        "--owner",
        default="",
        help="Optional ClawHub publisher/org handle override",
    )
    parser.add_argument(
        "--tags",
        default="",
        help="Optional comma-separated dist-tags override (defaults to clawhub.json tags)",
    )
    parser.add_argument(
        "--skills",
        default="",
        help="Comma-separated skill directory names to publish (defaults to all)",
    )
    parser.add_argument(
        "--changelog",
        default="",
        help="Release changelog text passed to clawhub skill publish",
    )
    parser.add_argument(
        "--source-repo",
        default="",
        help="GitHub source repo override (defaults to $GITHUB_REPOSITORY)",
    )
    parser.add_argument(
        "--source-commit",
        default="",
        help="GitHub source commit SHA override (defaults to $GITHUB_SHA)",
    )
    parser.add_argument(
        "--source-ref",
        default="",
        help="GitHub source ref override (defaults to $GITHUB_REF)",
    )
    parser.add_argument(
        "--no-source",
        action="store_true",
        help="Do not pass --source-* provenance flags to clawhub CLI",
    )
    parser.add_argument(
        "--cli",
        default="",
        help="Path to clawhub executable",
    )
    parser.add_argument(
        "--use-npx",
        action="store_true",
        help=f"Fallback to npx --yes {DEFAULT_NPX_PACKAGE} if clawhub is not on PATH",
    )
    parser.add_argument(
        "--npx-package",
        default=DEFAULT_NPX_PACKAGE,
        help=f"npm package spec for --use-npx (default: {DEFAULT_NPX_PACKAGE})",
    )
    parser.add_argument(
        "--require-cli",
        action="store_true",
        help="Fail if the ClawHub CLI cannot be found even in --dry-run mode",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate and run ClawHub CLI dry-run without uploading",
    )
    parser.add_argument(
        "--skip-existing",
        action="store_true",
        help="Treat 'version already exists' errors as success during publish",
    )
    parser.add_argument(
        "--skip-validate",
        action="store_true",
        help="Skip running scripts/sync-and-validate.py --check",
    )
    parser.add_argument(
        "--skip-auth-check",
        action="store_true",
        help="Skip preflight GET /api/v1/whoami check before publishing",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=3.0,
        help="Seconds to sleep between consecutive publishes in non-dry-run mode (default: 3.0)",
    )
    parser.add_argument(
        "--max-retries",
        type=int,
        default=3,
        help="Max retries per skill on rate-limit errors (default: 3)",
    )
    parser.add_argument(
        "--summary-file",
        default="",
        help="Optional file path (e.g. $GITHUB_STEP_SUMMARY) to append Markdown summary",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    repo_root = (
        Path(args.repo_root).expanduser().resolve()
        if args.repo_root.strip()
        else resolve_default_repo_root()
    )
    manifest_path = (
        Path(args.manifest).expanduser().resolve()
        if args.manifest.strip()
        else repo_root / "clawhub.json"
    )

    if not args.skip_validate:
        run_suite_validator(repo_root)

    version, site, registry, owner, tags, selected_skills = load_and_validate_manifest(
        repo_root=repo_root,
        manifest_path=manifest_path,
        version_override=args.version,
        site_override=args.site,
        registry_override=args.registry,
        owner_override=args.owner,
        tags_override=args.tags,
        skills_filter=args.skills,
    )
    repo_label = os.environ.get("GITHUB_REPOSITORY", "").strip() or repo_root.name
    changelog = (args.changelog or "").strip() or f"Release v{version} from {repo_label}"

    if args.no_source:
        source_repo = ""
        source_commit = ""
        source_ref = ""
    else:
        source_repo = (args.source_repo or os.environ.get("GITHUB_REPOSITORY", "")).strip()
        source_commit = (args.source_commit or os.environ.get("GITHUB_SHA", "")).strip()
        source_ref = (args.source_ref or os.environ.get("GITHUB_REF", "")).strip()

    cli_cmd = resolve_clawhub_cli(args.cli, args.use_npx, args.npx_package)
    if cli_cmd is None:
        if not args.dry_run or args.require_cli:
            raise RuntimeError(
                f"ClawHub CLI not found. Install it via: npm install -g {DEFAULT_NPX_PACKAGE}"
            )

    token: str | None = None
    if not args.dry_run or os.environ.get("CLAWHUB_TOKEN", "").strip():
        token = verify_token(registry, owner, skip_auth_check=args.skip_auth_check)

    results: list[PublishResult] = []
    with tempfile.TemporaryDirectory(prefix="psychoscales-clawhub-") as tmp:
        tmp_dir = Path(tmp)
        try:
            os.chmod(str(tmp_dir), 0o700)
        except OSError:
            pass
        config_path = _write_isolated_config(tmp_dir, registry, token)

        for idx, (skill_name, meta) in enumerate(selected_skills):
            if cli_cmd is None:
                results.append(
                    PublishResult(
                        skill=skill_name,
                        slug=meta["slug"],
                        version=version,
                        ok=True,
                        status="validated-only",
                    )
                )
                continue

            res = run_clawhub_publish(
                repo_root=repo_root,
                cli_cmd=cli_cmd,
                skill_name=skill_name,
                meta=meta,
                version=version,
                changelog=changelog,
                site=site,
                registry=registry,
                owner=owner,
                tags=tags,
                source_repo=source_repo,
                source_commit=source_commit,
                source_ref=source_ref,
                config_path=config_path,
                dry_run=args.dry_run,
                skip_existing=args.skip_existing,
                max_retries=args.max_retries,
            )
            results.append(res)

            if not args.dry_run and args.delay > 0 and idx < len(selected_skills) - 1:
                time.sleep(args.delay)

    write_summary(results, dry_run=args.dry_run, owner=owner, summary_file=args.summary_file)
    return 0 if all(r.ok for r in results) else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1)
