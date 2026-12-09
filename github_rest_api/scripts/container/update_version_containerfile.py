import argparse
import datetime
import os
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import requests
import yaml
from dulwich import porcelain
from dulwich.repo import Repo
from requests.exceptions import HTTPError

from github_rest_api import Repository
from github_rest_api.utils import as_str_sequence, next_minor_or_strip_patch


def parse_latest_version(
    repo: str = "",
    *,
    source: str = "github",
    package: str = "",
    token: str = "",
) -> str:
    """Fetch the latest version from GitHub, PyPI, or Go."""
    if source == "github":
        if not repo:
            raise ValueError("GitHub source requires a non-empty repo (owner/repo).")
        r = Repository(token=token, repo=repo)
        try:
            release = r.get_release_latest()
            version = release["tag_name"]
        except HTTPError as err:
            if err.response is not None and err.response.status_code == 404:
                tags = r.get_tags(n=1)
                if not tags:
                    raise ValueError(f"No releases or tags found for {repo}.") from err
                version = tags[0]["name"]
            else:
                raise err
        version = version.lstrip("v")
        print(f"The latest version of {repo} is v{version}.")
        return version

    if source == "pypi":
        if not package:
            raise ValueError("PyPI source requires a non-empty package name.")
        resp = requests.get(f"https://pypi.org/pypi/{package}/json", timeout=30)
        resp.raise_for_status()
        version = resp.json()["info"]["version"]
        print(f"The latest version of pypi:{package} is {version}.")
        return version

    if source == "go":
        resp = requests.get("https://go.dev/dl/?mode=json", timeout=30)
        resp.raise_for_status()
        releases = resp.json()
        for entry in releases:
            if entry.get("stable") is True:
                version = str(entry["version"]).removeprefix("go")
                print(f"The latest stable version of Go is {version}.")
                return version
        raise ValueError("No stable Go release found at go.dev/dl/?mode=json.")

    raise ValueError(f"Unsupported version source: {source}")


def discover_arg_containerfiles(
    arg_name: str,
    root: Path = Path("."),
) -> list[Path]:
    """Find root or immediate-subdir Containerfiles declaring `ARG <arg_name>=...`."""
    candidates: list[Path] = []
    root_cf = root / "Containerfile"
    if root_cf.is_file():
        candidates.append(root_cf)
    candidates.extend(sorted(p for p in root.glob("*/Containerfile") if p.is_file()))

    pattern = re.compile(rf"^ARG[ \t]+{re.escape(arg_name)}=(.+)$", re.MULTILINE)
    return [p for p in candidates if pattern.search(p.read_text(encoding="utf-8"))]


def update_version(
    containerfile: str | Path,
    version: str,
    pattern: str,
    replace: str,
    *,
    dry_run: bool = False,
) -> bool:
    """Update a version matching `pattern` in `containerfile`. Returns True if changed."""
    if not pattern:
        raise ValueError("The pattern to replace must not be empty.")
    if isinstance(containerfile, str):
        containerfile = Path(containerfile)
    original = containerfile.read_text(encoding="utf-8")
    repl = replace.replace("{version}", version)
    updated = re.sub(pattern, lambda _: repl, original)
    if updated != original:
        if not dry_run:
            containerfile.write_text(updated, encoding="utf-8")
        return True
    return False


def update_arg_version(
    containerfiles: Sequence[str | Path],
    arg_name: str,
    version: str,
    *,
    v_prefix: bool = False,
    dry_run: bool = False,
) -> list[Path]:
    """Update `ARG <arg_name>=...` across `containerfiles`. Returns modified paths."""
    target_val = f"v{version}" if v_prefix else version
    pattern = re.compile(rf"^(ARG[ \t]+{re.escape(arg_name)}=)(.+)$", re.MULTILINE)
    changed: list[Path] = []
    for cf in containerfiles:
        path = Path(cf)
        original = path.read_text(encoding="utf-8")
        updated = pattern.sub(lambda m: f"{m.group(1)}{target_val}", original)
        if updated != original:
            if not dry_run:
                path.write_text(updated, encoding="utf-8")
            changed.append(path)
    return changed


def _branch_prefix(source: str, target: str, name: str = "") -> str:
    if name:
        slug = re.sub(r"[^a-zA-Z0-9_.-]+", "_", name).strip("_")
        if not slug:
            raise ValueError(f"Branch name slug must not be empty (got {name!r}).")
        return f"{slug}_version"
    if source == "github":
        return target.replace("/", "_") + "_version"
    if source == "pypi":
        return "pypi_" + re.sub(r"[-/]+", "_", target) + "_version"
    if source == "go":
        return "go_version"
    raise ValueError(f"Unsupported version source: {source}")


def push_changes(
    repo: str,
    token: str,
    branch: str | None = None,
    paths: Sequence[str | Path] | None = None,
    message: str | None = None,
) -> None:
    if not porcelain.status().unstaged:
        print("No changes!")
        return
    if paths is not None:
        porcelain.add(paths=[str(p) for p in paths])
    else:
        porcelain.add()
    porcelain.commit(
        message=message if message is not None else f"update version of {repo}"
    )
    gh_repo = os.environ["GITHUB_REPOSITORY"]
    refspecs = f"refs/heads/{branch}" if branch else None
    porcelain.push(
        repo=".",
        remote_location=f"https://github.com/{gh_repo}.git",
        refspecs=refspecs,
        username="x-access-token",
        password=token,
    )


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse command-line arguments."""
    parser = argparse.ArgumentParser(
        description="Update the version of a package in a Dockerfile or Containerfile."
    )
    parser.add_argument(
        "--containerfile",
        dest="containerfiles",
        action="append",
        default=None,
        help="The Dockerfile or Containerfile to update (repeatable).",
    )
    parser.add_argument(
        "--arg-name",
        dest="arg_name",
        default=None,
        help="Auto-discover Containerfiles declaring `ARG <NAME>=...` and update them.",
    )
    parser.add_argument(
        "--v-prefix",
        dest="v_prefix",
        action="store_true",
        help="Prefix `v` to the version when updating `ARG <NAME>=...`.",
    )
    parser.add_argument(
        "--token",
        dest="token",
        default=os.environ.get("GITHUB_TOKEN", ""),
        help="A GitHub token for the repo to be updated.",
    )
    parser.add_argument(
        "--repo",
        dest="repo",
        default=None,
        help="The GitHub repo (owner/repo) whose release versions are watched.",
    )
    parser.add_argument(
        "--pypi",
        dest="pypi",
        default=None,
        help="The PyPI package name whose latest version is watched.",
    )
    parser.add_argument(
        "--go",
        dest="go",
        action="store_true",
        help="Watch the latest stable Go release from go.dev.",
    )
    parser.add_argument(
        "--name",
        dest="name",
        default="",
        help="Optional explicit tool slug for branch naming.",
    )
    parser.add_argument(
        "--pattern",
        dest="pattern",
        default=None,
        help="The version pattern to replace.",
    )
    parser.add_argument(
        "--replace",
        dest="replace",
        default=None,
        help="The replacement for the matched version pattern.",
    )
    parser.add_argument(
        "--next-minor-or-strip-patch",
        dest="next_minor_or_strip_patch",
        type=int,
        default=None,
        help=(
            "If provided, transform the version with next_minor_or_strip_patch(version, N): "
            "bump to next minor if patch >= N, otherwise strip patch to 0."
        ),
    )
    parser.add_argument(
        "--config",
        dest="config",
        default=None,
        help="Path to a YAML config file (e.g. versions.yaml) for batch updates.",
    )
    parser.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        help="Fetch latest versions and report planned edits without modifying files or git branches.",
    )
    return parser.parse_args(argv)


def _fetch_open_pr_heads(token: str = "") -> list[str]:
    prs = Repository(
        token=token, repo=os.environ["GITHUB_REPOSITORY"]
    ).get_pull_requests()
    return [pr["head"]["ref"] for pr in prs]


def has_open_pr(head_prefix: str, token: str = "") -> bool:
    """Check if there's an open PR whose head starts with head_prefix.

    :param head_prefix: The prefix of head to check for.
    :param token: Optional GitHub token for authenticated API calls.
    """
    return any(
        head.startswith(head_prefix) for head in _fetch_open_pr_heads(token=token)
    )


def _current_base_ref() -> str | bytes:
    """Return the active branch name or HEAD commit SHA for restoring after a tool run."""
    try:
        return porcelain.active_branch(".")
    except (IndexError, KeyError):
        with Repo(".") as repo:
            return repo.head()


def checkout_branch(branch: str, base_ref: str | bytes | None = None) -> str:
    """Create and checkout `branch` off `base_ref` (or current HEAD), returning the branch name."""
    objectish = base_ref if base_ref is not None else _current_base_ref()
    porcelain.branch_create(repo=".", name=branch, objectish=objectish)
    porcelain.checkout(repo=".", target=branch)
    return branch


def _resolve_source(
    repo: str | None = None,
    pypi: str | None = None,
    go: bool | str | None = None,
) -> tuple[str, str, str]:
    """Validate and return `(source, target, display_label)`."""
    configured = [
        ("github", repo) if repo else None,
        ("pypi", pypi) if pypi else None,
        ("go", "go") if go else None,
    ]
    active = [item for item in configured if item is not None]
    if len(active) != 1:
        raise ValueError("Specify exactly one version source: github, pypi, or go.")
    source, target = active[0]
    label = f"pypi:{target}" if source == "pypi" else target
    return source, target, label


@dataclass(frozen=True)
class _ToolEntry:
    source: str
    target: str
    label: str
    name: str
    arg_name: str | None
    v_prefix: bool
    containerfiles: list[str] | None
    pattern: str | None
    replace: str | None
    patch_threshold: int | None


def _parse_tool_entry(entry: dict[str, Any]) -> _ToolEntry:
    source, target, label = _resolve_source(
        repo=entry.get("github"),
        pypi=entry.get("pypi"),
        go=entry.get("go"),
    )
    raw_cfs = entry.get("containerfiles")
    if raw_cfs is None:
        raw_cfs = entry.get("containerfile")
    cf_list = list(as_str_sequence(raw_cfs)) if raw_cfs is not None else None
    return _ToolEntry(
        source=source,
        target=target,
        label=label,
        name=entry.get("name") or "",
        arg_name=entry.get("arg"),
        v_prefix=bool(entry.get("v_prefix", False)),
        containerfiles=cf_list,
        pattern=entry.get("pattern"),
        replace=entry.get("replace"),
        patch_threshold=entry.get("next_minor_or_strip_patch"),
    )


@dataclass(frozen=True)
class _PlannedToolUpdate:
    label: str
    version: str
    arg_name: str | None
    v_prefix: bool
    target_files: list[Path]
    changed: list[Path]
    pattern: str | None
    replace: str | None


def _has_matching_open_pr(
    prefix: str,
    *,
    token: str,
    dry_run: bool,
    open_pr_heads: Sequence[str] | None,
) -> bool:
    if open_pr_heads is not None:
        return any(head.startswith(prefix) for head in open_pr_heads)
    if not (dry_run and not os.environ.get("GITHUB_REPOSITORY")):
        return has_open_pr(head_prefix=prefix, token=token)
    return False


def _plan_tool_update(
    *,
    source: str,
    target: str,
    label: str,
    arg_name: str | None = None,
    v_prefix: bool = False,
    containerfiles: Sequence[str | Path] | None = None,
    pattern: str | None = None,
    replace: str | None = None,
    patch_threshold: int | None = None,
    token: str = "",
    root: Path = Path("."),
) -> _PlannedToolUpdate:
    """Fetch latest version and compute dry-run planned edits for a single tool."""
    version = parse_latest_version(
        repo=target if source == "github" else "",
        source=source,
        package=target if source == "pypi" else "",
        token=token,
    )
    if patch_threshold is not None:
        version = next_minor_or_strip_patch(version, patch_threshold)

    if arg_name:
        target_files = (
            [Path(p) for p in containerfiles]
            if containerfiles
            else discover_arg_containerfiles(arg_name, root=root)
        )
        if not target_files:
            raise ValueError(f"No Containerfiles matched ARG {arg_name}.")
        changed = update_arg_version(
            target_files,
            arg_name,
            version,
            v_prefix=v_prefix,
            dry_run=True,
        )
    else:
        if not containerfiles:
            raise ValueError("No target Containerfiles specified.")
        if not pattern or not replace:
            raise ValueError(
                "--pattern and --replace are required when --arg-name is not set."
            )
        target_files = [Path(p) for p in containerfiles]
        changed = [
            cf
            for cf in target_files
            if update_version(cf, version, pattern, replace, dry_run=True)
        ]

    return _PlannedToolUpdate(
        label=label,
        version=version,
        arg_name=arg_name,
        v_prefix=v_prefix,
        target_files=target_files,
        changed=changed,
        pattern=pattern,
        replace=replace,
    )


def _apply_tool_update(plan: _PlannedToolUpdate) -> None:
    """Write a planned tool update to disk."""
    if plan.arg_name:
        update_arg_version(
            plan.target_files,
            plan.arg_name,
            plan.version,
            v_prefix=plan.v_prefix,
            dry_run=False,
        )
    else:
        assert plan.pattern is not None and plan.replace is not None
        for cf in plan.target_files:
            update_version(cf, plan.version, plan.pattern, plan.replace, dry_run=False)


def _group_commit_message(
    group: str,
    changed_plans: Sequence[_PlannedToolUpdate],
) -> str:
    if len(changed_plans) == 1:
        return f"update version of {changed_plans[0].label}"
    lines = [f"update versions of {group}", ""]
    for plan in changed_plans:
        lines.append(f"- {plan.label}: {plan.version}")
    return "\n".join(lines)


def _process_tool(
    *,
    source: str,
    target: str,
    label: str,
    name: str = "",
    arg_name: str | None = None,
    v_prefix: bool = False,
    containerfiles: Sequence[str | Path] | None = None,
    pattern: str | None = None,
    replace: str | None = None,
    patch_threshold: int | None = None,
    token: str = "",
    dry_run: bool = False,
    root: Path = Path("."),
    base_ref: str | bytes | None = None,
    open_pr_heads: Sequence[str] | None = None,
) -> bool:
    """Run the version check and update workflow for a single tool."""
    prefix = _branch_prefix(source, target, name=name)
    if _has_matching_open_pr(
        prefix,
        token=token,
        dry_run=dry_run,
        open_pr_heads=open_pr_heads,
    ):
        print(f"Open PR already exists for {prefix}; skipping.")
        return False

    plan = _plan_tool_update(
        source=source,
        target=target,
        label=label,
        arg_name=arg_name,
        v_prefix=v_prefix,
        containerfiles=containerfiles,
        pattern=pattern,
        replace=replace,
        patch_threshold=patch_threshold,
        token=token,
        root=root,
    )

    if not plan.changed:
        print(f"No changes for {label} ({plan.version}).")
        return False

    if dry_run:
        paths_str = ", ".join(str(p) for p in plan.changed)
        print(f"[dry-run] Would update {label} to {plan.version} in: {paths_str}")
        return True

    if not token:
        raise ValueError("--token is required when not running with --dry-run.")

    branch = prefix + datetime.date.today().strftime("_%Y%m%d")
    checked_out = False
    try:
        checkout_branch(branch, base_ref=base_ref)
        checked_out = True
        _apply_tool_update(plan)
        push_changes(repo=label, token=token, branch=branch, paths=plan.changed)
    finally:
        if checked_out and base_ref is not None:
            porcelain.reset(repo=".", mode="hard", treeish="HEAD")
            porcelain.checkout(repo=".", target=base_ref)
    return True


def _process_group(
    *,
    group: str,
    entries: Sequence[tuple[int, dict[str, Any]]],
    token: str = "",
    dry_run: bool = False,
    root: Path = Path("."),
    base_ref: str | bytes | None = None,
    open_pr_heads: Sequence[str] | None = None,
) -> bool:
    """Run an atomic version check and update workflow for a group of tools."""
    prefix = _branch_prefix("", "", name=group)
    if _has_matching_open_pr(
        prefix,
        token=token,
        dry_run=dry_run,
        open_pr_heads=open_pr_heads,
    ):
        print(f"Open PR already exists for {prefix}; skipping.")
        return False

    plans: list[_PlannedToolUpdate] = []
    for idx, entry in entries:
        label: str | None = None
        try:
            spec = _parse_tool_entry(entry)
            label = spec.label
            plans.append(
                _plan_tool_update(
                    source=spec.source,
                    target=spec.target,
                    label=spec.label,
                    arg_name=spec.arg_name,
                    v_prefix=spec.v_prefix,
                    containerfiles=spec.containerfiles,
                    pattern=spec.pattern,
                    replace=spec.replace,
                    patch_threshold=spec.patch_threshold,
                    token=token,
                    root=root,
                )
            )
        except Exception as err:
            ctx = f"tool entry #{idx} ({label})" if label else f"tool entry #{idx}"
            raise RuntimeError(f"{ctx}: {err}") from err

    changed_plans = [p for p in plans if p.changed]
    for plan in plans:
        if not plan.changed:
            print(f"No changes for {plan.label} ({plan.version}).")

    if not changed_plans:
        print(f"No changes for group {group}.")
        return False

    if dry_run:
        for plan in changed_plans:
            paths_str = ", ".join(str(p) for p in plan.changed)
            print(
                f"[dry-run] [group:{group}] Would update {plan.label} "
                f"to {plan.version} in: {paths_str}"
            )
        return True

    if not token:
        raise ValueError("--token is required when not running with --dry-run.")

    changed_paths = list(
        dict.fromkeys(path for plan in changed_plans for path in plan.changed)
    )
    commit_msg = _group_commit_message(group, changed_plans)
    branch = prefix + datetime.date.today().strftime("_%Y%m%d")
    checked_out = False
    try:
        checkout_branch(branch, base_ref=base_ref)
        checked_out = True
        for plan in changed_plans:
            _apply_tool_update(plan)
        push_changes(
            repo=group,
            token=token,
            branch=branch,
            paths=changed_paths,
            message=commit_msg,
        )
    finally:
        if checked_out and base_ref is not None:
            porcelain.reset(repo=".", mode="hard", treeish="HEAD")
            porcelain.checkout(repo=".", target=base_ref)
    return True


def _load_config(config_path: Path) -> list[dict[str, Any]]:
    data = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("tools"), list):
        raise ValueError(
            f"Config file {config_path} must contain a top-level 'tools' list."
        )
    return data["tools"]


def _run_config(args: argparse.Namespace) -> int:
    tools = _load_config(Path(args.config))
    base_ref = None if args.dry_run else _current_base_ref()
    open_pr_heads: list[str] | None = None
    if not (args.dry_run and not os.environ.get("GITHUB_REPOSITORY")):
        open_pr_heads = _fetch_open_pr_heads(token=args.token)
    had_error = False

    # Preserve config order: ungrouped entries run in place, grouped entries run
    # together at the position of the group's first appearance.
    work_items: list[tuple[str | None, list[tuple[int, dict[str, Any]]]]] = []
    group_buckets: dict[str, list[tuple[int, dict[str, Any]]]] = {}

    for idx, entry in enumerate(tools):
        if not isinstance(entry, dict):
            print(f"Tool entry #{idx} must be a mapping.", file=sys.stderr)
            had_error = True
            continue
        if "group" in entry:
            raw_group = entry["group"]
            if not isinstance(raw_group, str) or not raw_group.strip():
                print(
                    f"Error processing tool entry #{idx}: "
                    "Tool entry 'group' must be a non-empty string.",
                    file=sys.stderr,
                )
                had_error = True
                continue
            group_name = raw_group.strip()
            if group_name not in group_buckets:
                bucket: list[tuple[int, dict[str, Any]]] = []
                group_buckets[group_name] = bucket
                work_items.append((group_name, bucket))
            group_buckets[group_name].append((idx, entry))
        else:
            work_items.append((None, [(idx, entry)]))

    for group_name, entries in work_items:
        if group_name is not None:
            try:
                _process_group(
                    group=group_name,
                    entries=entries,
                    token=args.token,
                    dry_run=args.dry_run,
                    base_ref=base_ref,
                    open_pr_heads=open_pr_heads,
                )
            except Exception as err:
                print(
                    f"Error processing group '{group_name}': {err}",
                    file=sys.stderr,
                )
                had_error = True
            continue

        idx, entry = entries[0]
        try:
            spec = _parse_tool_entry(entry)
            _process_tool(
                source=spec.source,
                target=spec.target,
                label=spec.label,
                name=spec.name,
                arg_name=spec.arg_name,
                v_prefix=spec.v_prefix,
                containerfiles=spec.containerfiles,
                pattern=spec.pattern,
                replace=spec.replace,
                patch_threshold=spec.patch_threshold,
                token=args.token,
                dry_run=args.dry_run,
                base_ref=base_ref,
                open_pr_heads=open_pr_heads,
            )
        except Exception as err:
            print(f"Error processing tool entry #{idx}: {err}", file=sys.stderr)
            had_error = True

    return 1 if had_error else 0


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    if args.config:
        try:
            return _run_config(args)
        except Exception as err:
            print(str(err), file=sys.stderr)
            return 1

    try:
        source, target, label = _resolve_source(
            repo=args.repo,
            pypi=args.pypi,
            go=args.go,
        )
        _process_tool(
            source=source,
            target=target,
            label=label,
            name=args.name,
            arg_name=args.arg_name,
            v_prefix=args.v_prefix,
            containerfiles=args.containerfiles,
            pattern=args.pattern,
            replace=args.replace,
            patch_threshold=args.next_minor_or_strip_patch,
            token=args.token,
            dry_run=args.dry_run,
        )
    except Exception as err:
        print(str(err), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
