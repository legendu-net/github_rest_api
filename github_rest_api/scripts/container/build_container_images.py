import argparse
import datetime
import logging
import os
import subprocess as sp
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import cast

import requests
import yaml
from dulwich.diff_tree import tree_changes
from dulwich.errors import NotGitRepository
from dulwich.objects import Commit
from dulwich.refs import Ref
from dulwich.repo import Repo
from tenacity import retry, stop_after_attempt, wait_exponential

from github_rest_api.utils import as_str_sequence

logger = logging.getLogger(__name__)

QUAY_API_BASE = "https://quay.io/api/v1"
_ENSURED_QUAY_REPOS: set[tuple[str, str]] = set()
_QUAY_AUTH_FAILED_NAMESPACES: set[tuple[str, str]] = set()


def _get_commit(name: bytes) -> bytes:
    """Resolve a commit SHA or branch name to a commit SHA string."""
    repo = Repo(".")
    if name in repo:
        return name
    for prefix in [b"refs/heads/", b"refs/remotes/origin/", b"refs/tags/"]:
        ref = cast(Ref, prefix + name)
        if ref in repo.refs:
            return repo.refs[ref]
    raise KeyError(f"Cannot resolve commit or branch: {name}")


def changed_files_between(
    commit1: bytes, commit2: bytes, name1: str = "", name2: str = ""
) -> list[Path]:
    """Get a unique list of changed files between 2 commits.

    :param commit1: The first commit ID.
    :param commit2: The second commit ID.
    :param name1: Optional human-readable name for commit1 used in logging (defaults to the commit SHA).
    :param name2: Optional human-readable name for commit2 used in logging (defaults to the commit SHA).
    :return: A unique list of changed files.
    """
    repo = Repo(".")
    c1 = cast(Commit, repo[commit1])
    c2 = cast(Commit, repo[commit2])
    changes = tree_changes(repo.object_store, c1.tree, c2.tree)
    files = set()
    for change in changes:
        if change.old and change.old.path:
            files.add(change.old.path.decode())
        if change.new and change.new.path:
            files.add(change.new.path.decode())
    paths = sorted(Path(file) for file in files)
    print(
        f"Changed files between {name1 or commit1.decode()[:7]} and {
            name2 or commit2.decode()[:7]
        }:"
    )
    for p in paths:
        print(f"  {p}")
    return paths


def has_relevant_changes(
    commit1: str | bytes,
    commit2: str | bytes,
    image_dirs: Sequence[str],
    paths_monitoring: Sequence[str] = (),
    name1: str = "",
    name2: str = "",
) -> bool:
    if not commit1 or not commit2:
        return True
    image_dirs = as_str_sequence(image_dirs)
    paths_monitoring = as_str_sequence(paths_monitoring)
    if isinstance(commit1, str):
        commit1 = commit1.encode()
    if isinstance(commit2, str):
        commit2 = commit2.encode()
    monitored = [Path(m).resolve() for m in (*image_dirs, *paths_monitoring)]
    for p in changed_files_between(commit1, commit2, name1=name1, name2=name2):
        p_resolved = p.resolve()
        if any(p_resolved.is_relative_to(m) for m in monitored):
            return True
    return False


def has_relevant_changes_main_dev(
    image_dirs: Sequence[str], paths_monitoring: Sequence[str] = ()
) -> bool:
    try:
        c_main = _get_commit(b"main")
        c_dev = _get_commit(b"dev")
    except (KeyError, NotGitRepository):
        return True
    return has_relevant_changes(
        c_main, c_dev, image_dirs, paths_monitoring, name1="main", name2="dev"
    )


def _tag_date(tag: str) -> str:
    """Suffix a tag with the current date as a 6-digit string.

    :param tag: A tag of a Podman image.
    :return: A new tag.
    """
    return tag + datetime.datetime.now(tz=datetime.timezone.utc).strftime("_%m%d%H")


def _parse_quay_repo(image: str) -> tuple[str, str] | None:
    """Parse ``(namespace, repo)`` from a ``quay.io/<namespace>/<repo>`` image ref."""
    ref = image.split("@", 1)[0]
    parts = ref.split("/")
    if len(parts) != 3 or parts[0].lower() != "quay.io":
        return None
    namespace = parts[1].strip()
    repo = parts[2].split(":", 1)[0].strip()
    if not namespace or not repo:
        return None
    return namespace, repo


def ensure_quay_repo(
    image: str,
    token: str | None = None,
    quay_username: str | None = None,
    ensured_repos: set[tuple[str, str]] | None = None,
    timeout: int = 30,
) -> None:
    """Ensure a public Quay.io repository exists before pushing an image.

    Skips silently for non-Quay images or when no API token is available.
    On HTTP 401/403 or transient API errors, logs a warning and returns so the
    subsequent container push can proceed normally.
    """
    parsed = _parse_quay_repo(image)
    if parsed is None:
        return
    cache = _ENSURED_QUAY_REPOS if ensured_repos is None else ensured_repos
    if parsed in cache:
        return
    resolved_token = (
        token or os.environ.get("QUAY_API_TOKEN") or os.environ.get("QUAY_TOKEN")
    )
    if not resolved_token:
        return

    namespace, repo = parsed
    auth_key = (namespace, resolved_token)
    if ensured_repos is None and auth_key in _QUAY_AUTH_FAILED_NAMESPACES:
        return

    headers = {"Authorization": f"Bearer {resolved_token}"}
    repo_url = f"{QUAY_API_BASE}/repository/{namespace}/{repo}"

    try:
        resp = requests.get(repo_url, headers=headers, timeout=timeout)
    except requests.RequestException as exc:
        logger.warning(
            "Failed to check Quay.io repository %s/%s: %s", namespace, repo, exc
        )
        return

    if resp.status_code == 200:
        cache.add(parsed)
        return
    if resp.status_code not in (401, 403, 404):
        logger.warning(
            "Unexpected HTTP %s checking Quay.io repository %s/%s: %s",
            resp.status_code,
            namespace,
            repo,
            resp.text,
        )
        return

    try:
        create_resp = requests.post(
            f"{QUAY_API_BASE}/repository",
            headers=headers,
            json={
                "namespace": namespace,
                "repository": repo,
                "visibility": "public",
                "description": "",
            },
            timeout=timeout,
        )
    except requests.RequestException as exc:
        logger.warning(
            "Failed to create Quay.io repository %s/%s: %s", namespace, repo, exc
        )
        return

    if create_resp.status_code == 400 and "already exists" in create_resp.text.lower():
        # Repository was created concurrently; skip robot permission grant since
        # it was not newly created by this run.
        cache.add(parsed)
        return
    if create_resp.status_code in (401, 403):
        cache.add(parsed)
        if ensured_repos is None:
            _QUAY_AUTH_FAILED_NAMESPACES.add(auth_key)
        logger.warning(
            "Cannot create Quay.io repository %s/%s (HTTP %s). "
            "Creating a Quay.io repository requires an OAuth2 Application Token "
            "with 'repo:create' scope (set QUAY_API_TOKEN, or use '$oauthtoken' "
            "as QUAY_USERNAME with an OAuth2 token in QUAY_TOKEN), rather than "
            "a robot account password. Proceeding with push.",
            namespace,
            repo,
            create_resp.status_code,
        )
        return
    if create_resp.status_code != 201:
        logger.warning(
            "Unexpected HTTP %s creating Quay.io repository %s/%s: %s",
            create_resp.status_code,
            namespace,
            repo,
            create_resp.text,
        )
        return

    cache.add(parsed)
    print(f"Created public Quay.io repository: {namespace}/{repo}", flush=True)

    resolved_user = (
        quay_username
        if quay_username is not None
        else os.environ.get("QUAY_USERNAME", "")
    ).strip()
    if "+" in resolved_user and resolved_user != "$oauthtoken":
        perm_url = f"{repo_url}/permissions/user/{resolved_user}"
        try:
            perm_resp = requests.put(
                perm_url,
                headers=headers,
                json={"role": "write"},
                timeout=timeout,
            )
            if perm_resp.status_code not in (200, 201, 204):
                logger.warning(
                    "Failed to grant write permission on %s/%s to robot %s "
                    "(HTTP %s; token may lack 'repo:admin' scope): %s",
                    namespace,
                    repo,
                    resolved_user,
                    perm_resp.status_code,
                    perm_resp.text,
                )
        except requests.RequestException as exc:
            logger.warning(
                "Failed to grant write permission on %s/%s to robot %s: %s",
                namespace,
                repo,
                resolved_user,
                exc,
            )


@retry(
    stop=stop_after_attempt(3), wait=wait_exponential(multiplier=60, min=60, max=300)
)
def _push_image(image: str, tool: str = "podman"):
    sp.run(
        [tool, "push", image],
        shell=False,
        check=True,
    )


def _build_image(
    image_dir: str,
    tags: str | list[str],
    tool: str = "podman",
    registry: str = "quay.io/legendu",
    quay_api_token: str | None = None,
):
    if isinstance(tags, str):
        tags = [tags]
    image = f"{registry}/{image_dir}"
    print(f"\n\nBuilding the {tool} image {image}...", flush=True)
    cmd = [tool, "build", image_dir]
    for tag in tags:
        cmd.append("-t")
        cmd.append(f"{image}:{tag}")
    sp.run(cmd, shell=False, check=True)
    for tag in tags:
        tagged_image = f"{image}:{tag}"
        ensure_quay_repo(tagged_image, token=quay_api_token)
        _push_image(tagged_image, tool=tool)


def _validate_paths_exist(paths: Sequence[str], label: str) -> None:
    missing = [p for p in paths if not Path(p).exists()]
    if missing:
        raise FileNotFoundError(
            f"\nError: the following {label} do not exist:\n{'\n'.join(missing)}"
        )


def build_images(
    commit1: str,
    commit2: str,
    image_dirs: Sequence[str],
    paths_monitoring: Sequence[str] = (),
    tool: str = "podman",
    registry: str = "quay.io/legendu",
    quay_api_token: str | None = None,
):
    image_dirs = as_str_sequence(image_dirs)
    paths_monitoring = as_str_sequence(paths_monitoring)
    _validate_paths_exist(image_dirs, "image dirs")
    _validate_paths_exist(paths_monitoring, "monitored paths")
    if not has_relevant_changes(commit1, commit2, image_dirs, paths_monitoring):
        print(
            f"Skip building {tool} images as there are no relevant changes between {
                commit1
            } and {commit2}.\n"
        )
        return
    tags = ["next"]
    if not has_relevant_changes_main_dev(image_dirs, paths_monitoring):
        tags.append("latest")
    tags.extend([_tag_date(tag) for tag in tags])
    print(f"Building {tool} images using tags:", ", ".join(tags), "\n", flush=True)
    failures = []
    for image_dir in image_dirs:
        try:
            _build_image(
                image_dir,
                tags=tags,
                tool=tool,
                registry=registry,
                quay_api_token=quay_api_token,
            )
        except (sp.CalledProcessError, FileNotFoundError) as e:
            print(f"Error building {image_dir}: {e}", flush=True)
            failures.append(image_dir)
    if failures:
        raise RuntimeError(
            f"\n\nError: failed to build images: {', '.join(failures)}\n"
        )


def parse_args():
    """Parse command-line arguments.

    :return: An object containing the parsed arguments.
    """
    parser = argparse.ArgumentParser(description="Build container images.")
    parser.add_argument(
        "-c1",
        "--commit1",
        dest="commit1",
        default="",
        help="The first commit ID (empty by default).",
    )
    parser.add_argument(
        "-c2",
        "--commit2",
        dest="commit2",
        default="",
        help="The second commit ID (empty by default).",
    )
    parser.add_argument(
        "-r",
        "--registry",
        dest="registry",
        default="quay.io/legendu",
        help="Container registry prefix (default: quay.io/legendu).",
    )
    parser.add_argument(
        "-t",
        "--tool",
        dest="tool",
        default="podman",
        choices=["podman", "docker"],
        help="Container tool to use for building and pushing images (default: podman).",
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "-i",
        "--image-dirs",
        dest="image_dirs",
        nargs="+",
        default=None,
        metavar="IMAGE_DIR",
        help="Explicit list of image directories to build.",
    )
    group.add_argument(
        "-y",
        "--yaml-image-dirs",
        dest="yaml_image_dirs",
        default=None,
        metavar="YAML_FILE",
        help="Path to a YAML file containing a list of image dirs to build.",
    )
    parser.add_argument(
        "--paths-monitoring",
        dest="paths_monitoring",
        nargs="*",
        default=(),
        metavar="PATH",
        help="Extra paths to monitor for changes in addition to the image directories.",
    )
    parser.add_argument(
        "--quay-api-token",
        dest="quay_api_token",
        default=None,
        help=(
            "Quay.io OAuth2 API token for on-demand public repository creation "
            "(prefer setting the QUAY_API_TOKEN or QUAY_TOKEN env var instead of "
            "passing a secret on the command line)."
        ),
    )
    return parser.parse_args()


def _resolve_image_dirs(args: argparse.Namespace) -> list[str]:
    if args.image_dirs:
        return args.image_dirs
    with Path(args.yaml_image_dirs).open(encoding="utf-8") as fin:
        data = yaml.safe_load(fin)
        if data is None:
            return []
        if not isinstance(data, list) or not all(
            isinstance(item, str) for item in data
        ):
            raise ValueError(
                f"{args.yaml_image_dirs} must contain a YAML list of strings."
            )
        return [s for item in data if (s := item.strip())]


def main() -> int:
    args = parse_args()
    try:
        build_images(
            args.commit1,
            args.commit2,
            _resolve_image_dirs(args),
            paths_monitoring=args.paths_monitoring,
            tool=args.tool,
            registry=args.registry,
            quay_api_token=args.quay_api_token,
        )
    except Exception as e:
        print(str(e), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
