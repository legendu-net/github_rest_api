"""Simple wrapper of GitHub REST APIs."""

import logging
import re
import time
from abc import ABCMeta, abstractmethod
from base64 import b64encode
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from pathlib import Path
from typing import Any, Callable, TypeGuard
from urllib.parse import quote

import requests
from nacl import encoding, public

from github_rest_api.pr_content import (
    deterministic_body,
    deterministic_title,
    generate_pr_content,
)
from github_rest_api.utils import as_str_sequence

logger = logging.getLogger(__name__)

URL_API = "https://api.github.com"

# Default connect/read timeout (in seconds) for a GitHub REST API request. It is a
# per-socket-operation deadline rather than a total-transfer one, so a slow but
# progressing response is not cut off. Callers may pass their own `timeout` to any
# of the request helpers, but never `None`: see `_apply_timeout`.
DEFAULT_TIMEOUT = 10

# Default LiteLLM 'provider/model' used to generate PR titles and descriptions.
DEFAULT_PR_MODEL = "anthropic/claude-haiku-4-5-20251001"

# Defaults for automatic pull request merging (see Repository.auto_merge_pull_requests).
# A marker comment from an allowlisted approver is accepted as an approval signal
# for AI reviewers that only comment instead of submitting a formal review.
DEFAULT_AUTO_MERGE_MARKER = "AUTO_MERGE_APPROVED"
# Conventional-commit title types eligible for auto-merge.
DEFAULT_AUTO_MERGE_TYPES = ("build", "chore", "ci", "docs", "deps", "style")
# A PR is only auto-merged once its head commit is at least this old, an anti-race
# guard so a PR that momentarily reads `clean` before CI registers is not merged.
# When a PR passes every other gate and is only blocked by this guard, the runner
# waits out the remaining seconds (unless `wait_for_age=False`, e.g. under
# `dry_run=True`) and re-verifies before merging; set to 0 to disable the guard.
DEFAULT_MIN_AGE_MINUTES = 2
# Check-run job names belonging to the auto-merge workflow itself. When `Merge PR`
# runs on `pull_request_review`, GitHub attaches its own in-progress check run to
# the PR's head SHA (either bare or as `<caller_job> / auto_merge_pull_request`),
# so those check runs must be ignored to avoid deadlocking on ourselves.
DEFAULT_AUTO_MERGE_IGNORED_CHECKS = ("auto_merge_pull_request",)
# Check-run conclusions considered passing for auto-merge.
_PASSING_CHECK_CONCLUSIONS = frozenset({"success", "skipped", "neutral"})


def _validate_secret_name(name: str) -> None:
    """Validate a secret name against GitHub's naming rules.

    GitHub rejects invalid secret names with a 422 response. Validating the
    name client-side surfaces a clear error before the request is sent.

    :param name: The name of the secret.
    :raises ValueError: If the name is empty, starts with the reserved
        ``GITHUB_`` prefix, starts with a digit, or contains characters other
        than alphanumerics and underscores.
    """
    if not name:
        raise ValueError("A secret name must not be empty.")
    if name.upper().startswith("GITHUB_"):
        raise ValueError(
            f"Invalid secret name {name!r}: names must not start with the "
            "reserved 'GITHUB_' prefix."
        )
    if not re.fullmatch(r"^[A-Za-z_][A-Za-z0-9_]*$", name):
        raise ValueError(
            f"Invalid secret name {name!r}: names may only contain alphanumeric "
            "characters and underscores, and must not start with a digit."
        )


def _apply_timeout(kwargs: dict[str, Any]) -> None:
    """Apply the default request timeout in place, rejecting an infinite one.

    `requests` treats `timeout=None` as "wait forever", which can hang a caller
    indefinitely on an unresponsive endpoint. No GitHub REST API call is worth
    that, so `None` is rejected rather than silently replaced: a caller that
    passed it meant to disable the deadline and should say what it wants instead.

    :param kwargs: Keyword arguments destined for a `requests` call. A `timeout`
        entry is added when absent; any other entry is left untouched.
    :raises ValueError: If `timeout` is explicitly None.
    """
    if kwargs.setdefault("timeout", DEFAULT_TIMEOUT) is None:
        raise ValueError(
            "timeout=None would wait indefinitely; pass a positive number of "
            f"seconds, or omit timeout to use the default of {DEFAULT_TIMEOUT}."
        )


def _encrypt_secret(public_key: str, value: str) -> str:
    """Encrypt a secret value using a LibSodium sealed box.
    :param public_key: The base64-encoded public key to encrypt against.
    :param value: The plaintext secret value to encrypt.
    """
    pkey = public.PublicKey(public_key.encode(), encoding.Base64Encoder)
    encrypted = public.SealedBox(pkey).encrypt(value.encode())
    return b64encode(encrypted).decode()


def build_http_headers(token: str) -> dict[str, str]:
    """Build headers for GitHub REST APIs.
    :param token: The authentication token for GitHub REST APIs.
    """
    headers = {
        "Accept": "application/vnd.github+json",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _is_rust(file: str) -> bool:
    path = Path(file)
    if path.name in ("Cargo.toml", "Cargo.lock"):
        return True
    if path.suffix == ".rs":
        return True
    return False


def _login(obj: dict[str, Any]) -> str | None:
    """Return the author login of a GitHub object (PR, review, comment), or None.

    The ``user`` field can be absent or null (e.g. a ghost/deleted account), so
    it is guarded before reading ``login``.

    :param obj: A GitHub object carrying an optional ``user`` sub-object.
    """
    return (obj.get("user") or {}).get("login")


def _normalized_logins(logins: Sequence[str]) -> set[str]:
    """Lower-case GitHub logins into a set for case-insensitive membership tests.

    GitHub logins are case-insensitive, so normalizing the allowlist once (rather
    than per candidate) lets repeated membership tests compare against a stable
    lower-cased set.

    :param logins: The logins eligible for a gated action.
    """
    return {login.lower() for login in logins}


def _in_allowlist(login: str | None, allowlist: set[str]) -> TypeGuard[str]:
    """Check whether a GitHub login is in a normalized allowlist.

    ``allowlist`` must already be lower-cased (see :func:`_normalized_logins`).
    The login is lower-cased here before comparison, so casing differences
    between the configured allowlist and the API response do not cause spurious
    mismatches. A ``None`` login (e.g. a ghost/deleted account) is never a member.

    :param login: The login to test, or None.
    :param allowlist: A lower-cased set of logins eligible for the gated action.
    """
    return login is not None and login.lower() in allowlist


# Matches the leading Conventional-Commits type token of a title, e.g. the
# `chore` in "chore(deps): bump x" or "feat!: ...".
_CONVENTIONAL_TYPE = re.compile(r"^(\w+)(\([^)]*\))?!?:")


def _conventional_type(title: str) -> str | None:
    """Extract the lower-cased Conventional-Commits type token from a PR title.

    :param title: The pull request title.
    :return: The type token (e.g. ``chore``) lower-cased, or None when the title
        does not start with a Conventional-Commits type prefix.
    """
    match = _CONVENTIONAL_TYPE.match(title)
    return match.group(1).lower() if match else None


def _title_type_allowed(title: str, allowed_types: Sequence[str]) -> bool:
    """Check whether a PR title's Conventional-Commits type is auto-merge eligible.

    :param title: The pull request title.
    :param allowed_types: The Conventional-Commits types eligible for auto-merge.
    """
    type_ = _conventional_type(title)
    return type_ is not None and type_ in allowed_types


def _field_gate_failure(
    pr: dict[str, Any], authors: Sequence[str], allowed_types: Sequence[str]
) -> str | None:
    """Return why a PR fails the field-only auto-merge gates, or None if it passes.

    These gates (not a draft, trusted author, eligible title type) read only
    fields carried by both the list and single-PR payloads, so they can filter
    list items before the more expensive single-PR detail is fetched.

    :param pr: A PR payload (a list item or full detail).
    :param authors: Logins whose PRs are eligible for auto-merge.
    :param allowed_types: Conventional-Commits title types eligible for auto-merge.
    """
    if pr.get("draft"):
        return "it is a draft"
    if not _in_allowlist(_login(pr), _normalized_logins(authors)):
        return "its author is not in the allowlist"
    title = pr.get("title") or ""
    if not _title_type_allowed(title, allowed_types):
        type_ = _conventional_type(title)
        current = f"'{type_}'" if type_ is not None else "missing/unrecognized"
        eligible = ", ".join(allowed_types) or "none"
        return (
            f"its title type ({current}) is not auto-merge eligible "
            f"(eligible types: {eligible})"
        )
    return None


def _approver_review_states(
    reviews: Sequence[dict[str, Any]],
    approvers: Sequence[str],
    head_sha: str,
) -> set[str]:
    """Return the set of latest decisive review states among allowlisted reviewers.

    Only the latest decisive review per reviewer is kept. ``APPROVED``,
    ``CHANGES_REQUESTED`` and ``DISMISSED`` are decisive (so a later
    ``DISMISSED`` clears an earlier approval or change request), while
    ``COMMENTED`` and ``PENDING`` are ignored (a comment does not revoke an
    approval).

    An ``APPROVED`` review only counts as ``"APPROVED"`` when its
    ``commit_id`` matches ``head_sha`` (missing or mismatched ``commit_id``
    values fail closed). A stale ``APPROVED`` review (for an older commit)
    still clears any earlier ``CHANGES_REQUESTED`` from the same reviewer,
    without granting approval for ``head_sha``. By contrast, a standing
    ``CHANGES_REQUESTED`` persists across new commits until that reviewer
    submits a later ``APPROVED`` or ``DISMISSED`` review.

    Returning the set (rather than a single approved/not-approved boolean) lets
    the caller treat ``CHANGES_REQUESTED`` as a veto independently of how
    approval is granted, so a marker comment cannot override a standing change
    request.

    :param reviews: Reviews as returned by ``get_pull_request_reviews``.
    :param approvers: Logins whose reviews are trusted for auto-merge.
    :param head_sha: Current head commit SHA that ``APPROVED`` reviews must
        match.
    """
    approver_set = _normalized_logins(approvers)
    # Reviews are returned in chronological order, so a later decisive entry
    # overrides an earlier one for the same reviewer.
    latest: dict[str, str] = {}
    for review in reviews:
        login = _login(review)
        state = review.get("state")
        if not _in_allowlist(login, approver_set):
            continue
        key = login.lower()
        if state == "APPROVED":
            if head_sha and review.get("commit_id") == head_sha:
                latest[key] = "APPROVED"
            else:
                # A stale approval still clears an earlier CHANGES_REQUESTED
                # from this reviewer, but does not approve head_sha.
                latest.pop(key, None)
        elif state in ("CHANGES_REQUESTED", "DISMISSED"):
            latest[key] = state
    return set(latest.values())


def _marker_approved(
    comments: Sequence[dict[str, Any]],
    approvers: Sequence[str],
    marker: str,
    since: datetime,
) -> bool:
    """Check whether an allowlisted approver marked the current head for merge.

    Only comments created after ``since`` (the head commit's timestamp) count: a
    marker left before the current head commit approved an older revision, so
    honouring it would auto-merge newer, unreviewed changes.

    :param comments: Issue comments as returned by ``get_issue_comments``.
    :param approvers: Logins whose marker comments are trusted for auto-merge.
    :param marker: The marker substring signalling approval.
    :param since: The head commit's timestamp; earlier comments are ignored.
    """
    approver_set = _normalized_logins(approvers)
    return any(
        _in_allowlist(_login(comment), approver_set)
        and marker in (comment.get("body") or "")
        and _parse_iso(comment["created_at"]) > since
        for comment in comments
    )


def _parse_iso(timestamp: str) -> datetime:
    """Parse an ISO-8601 timestamp into a timezone-aware ``datetime``.

    A naive timestamp (no offset) is assumed to be UTC.

    :param timestamp: An ISO-8601 timestamp (e.g. ``2026-06-27T12:00:00Z``).
    """
    parsed = datetime.fromisoformat(timestamp)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _is_ignored_check_run(name: str, ignored_checks: Sequence[str]) -> bool:
    """Check whether a check run's name matches an ignored job name.

    Matches either the exact job name (e.g. ``auto_merge_pull_request``) or the
    reusable-workflow form ``<caller_job> / <job_name>`` (e.g.
    ``merge_pull_request / auto_merge_pull_request``).

    :param name: The check run's ``name`` field.
    :param ignored_checks: Job names to ignore.
    """
    return any(
        ignored and (name == ignored or name.endswith(f" / {ignored}"))
        for ignored in ignored_checks
    )


def _check_runs_failure(
    check_runs: Sequence[dict[str, Any]],
    ignored_checks: Sequence[str] = DEFAULT_AUTO_MERGE_IGNORED_CHECKS,
) -> str | None:
    """Return why check runs block auto-merge, or None if every check passes.

    Check runs matching ``ignored_checks`` (by default the auto-merge job itself)
    are skipped. Every remaining check run must have ``status == "completed"``
    and a ``conclusion`` in ``("success", "skipped", "neutral")``.

    :param check_runs: Check-run payloads as returned by ``get_check_runs``.
    :param ignored_checks: Job names to ignore.
    """
    incomplete: list[str] = []
    failed: list[str] = []
    for run in check_runs:
        name = run.get("name") or "<unnamed>"
        if _is_ignored_check_run(name, ignored_checks):
            continue
        status = run.get("status")
        if status != "completed":
            incomplete.append(f"{name} ({status})")
            continue
        conclusion = run.get("conclusion")
        if conclusion not in _PASSING_CHECK_CONCLUSIONS:
            failed.append(f"{name} ({conclusion})")
    reasons: list[str] = []
    if failed:
        reasons.append(f"check runs did not pass: {', '.join(failed)}")
    if incomplete:
        reasons.append(f"check runs are still incomplete: {', '.join(incomplete)}")
    return "; ".join(reasons) if reasons else None


def _remaining_age_seconds(committed: datetime, min_age_minutes: int) -> float:
    """Return seconds remaining until ``committed`` is ``min_age_minutes`` old.

    Returns ``<= 0.0`` when the commit already satisfies the age gate, a positive
    value up to ``min_age_minutes * 60`` when the commit is recent, and a value
    greater than ``min_age_minutes * 60`` when ``committed`` is in the future
    relative to the local clock (clock skew).

    :param committed: Timezone-aware commit timestamp.
    :param min_age_minutes: The minimum age in minutes.
    """
    min_age = timedelta(minutes=min_age_minutes)
    return (committed + min_age - datetime.now(timezone.utc)).total_seconds()


class GitHub:
    def __init__(self, token: str):
        self._token = token
        self._headers = build_http_headers(token)

    def _get(
        self, url: str, raise_for_status: bool = True, **kwargs
    ) -> requests.Response:
        """Send a GET request to a GitHub REST API endpoint.
        :param url: The endpoint URL to request.
        :param raise_for_status: Whether to raise on a non-2xx response.
        :param kwargs: Additional keyword arguments (e.g. `params`) forwarded
            to `requests.get`. `timeout` defaults to `DEFAULT_TIMEOUT`
            seconds and must not be None (see `_apply_timeout`).
        """
        _apply_timeout(kwargs)
        resp = requests.get(
            url=url,
            headers=self._headers,
            **kwargs,
        )
        if raise_for_status:
            resp.raise_for_status()
        return resp

    def _post(
        self, url: str, headers=None, raise_for_status: bool = True, **kwargs
    ) -> requests.Response:
        """Send a POST request to a GitHub REST API endpoint.
        :param url: The endpoint URL to request.
        :param headers: Request headers; defaults to the standard auth headers.
        :param raise_for_status: Whether to raise on a non-2xx response.
        :param kwargs: Additional keyword arguments (e.g. `json`) forwarded
            to `requests.post`. `timeout` defaults to `DEFAULT_TIMEOUT`
            seconds and must not be None (see `_apply_timeout`).
        """
        if headers is None:
            headers = self._headers
        _apply_timeout(kwargs)
        resp = requests.post(
            url=url,
            headers=headers,
            **kwargs,
        )
        if raise_for_status:
            resp.raise_for_status()
        return resp

    def _delete(
        self, url, raise_for_status: bool = True, **kwargs
    ) -> requests.Response:
        """Send a DELETE request to a GitHub REST API endpoint.
        :param url: The endpoint URL to request.
        :param raise_for_status: Whether to raise on a non-2xx response.
        :param kwargs: Additional keyword arguments (e.g. `json`) forwarded
            to `requests.delete`. `timeout` defaults to `DEFAULT_TIMEOUT`
            seconds and must not be None (see `_apply_timeout`).
        """
        _apply_timeout(kwargs)
        resp = requests.delete(
            url=url,
            headers=self._headers,
            **kwargs,
        )
        if raise_for_status:
            resp.raise_for_status()
        return resp

    def _put(
        self, url: str, raise_for_status: bool = True, **kwargs
    ) -> requests.Response:
        """Send a PUT request to a GitHub REST API endpoint.
        :param url: The endpoint URL to request.
        :param raise_for_status: Whether to raise on a non-2xx response.
        :param kwargs: Additional keyword arguments (e.g. `json`) forwarded
            to `requests.put`. `timeout` defaults to `DEFAULT_TIMEOUT`
            seconds and must not be None (see `_apply_timeout`).
        """
        _apply_timeout(kwargs)
        resp = requests.put(
            url=url,
            headers=self._headers,
            **kwargs,
        )
        if raise_for_status:
            resp.raise_for_status()
        return resp

    def _patch(self, url, raise_for_status: bool = True, **kwargs) -> requests.Response:
        """Send a PATCH request to a GitHub REST API endpoint.
        :param url: The endpoint URL to request.
        :param raise_for_status: Whether to raise on a non-2xx response.
        :param kwargs: Additional keyword arguments (e.g. `json`) forwarded
            to `requests.patch`. `timeout` defaults to `DEFAULT_TIMEOUT`
            seconds and must not be None (see `_apply_timeout`).
        """
        _apply_timeout(kwargs)
        resp = requests.patch(
            url=url,
            headers=self._headers,
            **kwargs,
        )
        if raise_for_status:
            resp.raise_for_status()
        return resp

    def _extract_all(
        self,
        url: str,
        params: dict[str, Any] | None = None,
        n: int = 0,
        key: str | None = None,
    ) -> list[dict[str, Any]]:
        """Collect all paginated items from a GitHub REST API endpoint.
        :param url: The endpoint URL to request.
        :param params: Query parameters forwarded to each request.
        :param n: The maximum number of items to return (0 means all).
        :param key: The key under which the list is nested in the response.
            Defaults to None for endpoints that return a plain JSON array.
        """
        params = params.copy() if params else {}
        if "per_page" not in params:
            params["per_page"] = min(100, n) if n > 0 else 100
        params["page"] = 1
        res = []
        while True:
            resp = self._get(url=url, params=params.copy())
            resp.raise_for_status()
            data = resp.json()
            items = data if key is None else data[key]
            res.extend(items)
            if n and len(res) >= n:
                return res[:n]
            if len(items) < params["per_page"]:
                return res
            params["page"] += 1


class IssueState(StrEnum):
    OPEN = "open"
    CLOSED = "closed"
    ALL = "all"


class IssueStateReason(StrEnum):
    """Why an issue was closed or reopened, accompanying an ``IssueState``."""

    COMPLETED = "completed"
    NOT_PLANNED = "not_planned"
    DUPLICATE = "duplicate"
    REOPENED = "reopened"


class MergeMethod(StrEnum):
    MERGE = "merge"
    SQUASH = "squash"
    REBASE = "rebase"


class Unset:
    """The type of :data:`UNSET`."""

    def __repr__(self) -> str:
        return "UNSET"


# Sentinel marking an update field the caller did not mention, so that a field
# left out is distinguishable from one explicitly set to an empty/null value.
# `None` cannot serve as that marker because GitHub gives it a meaning of its
# own: `{"milestone": None}` detaches the milestone, while omitting the key
# leaves it alone. See `Repository.update_issue`.
UNSET = Unset()


def _validate_issue_state(state: str, noun: str = "issue") -> None:
    """Validate a state an issue or milestone can be *set* to.

    ``IssueState.ALL`` is a filter for listing, not a state anything can hold;
    GitHub rejects it with a 422. It is caught here so the mistake is reported
    against the argument rather than as an opaque HTTP error.

    :param state: The state to set (``open`` or ``closed``).
    :param noun: What is being updated, for the error message.
    :raises ValueError: If the state is anything other than open or closed.
    """
    if state not in (IssueState.OPEN, IssueState.CLOSED):
        # `str(state)` so a StrEnum renders as 'all' rather than
        # <IssueState.ALL: 'all'>, matching how a plain string argument reads.
        raise ValueError(
            f"Invalid {noun} state {str(state)!r}: a {noun} can only be set to "
            f"'{IssueState.OPEN}' or '{IssueState.CLOSED}'."
        )


class Repository(GitHub):
    """Abstraction of a GitHub repository."""

    def __init__(self, token: str, repo: str):
        """Initialize Repository.
        :param token: An authorization token for GitHub REST APIs.
        :param repo: A GitHub repository (in the format of owner/repo).
        """
        super().__init__(token)
        self._repo = repo
        self._url_repo = f"{URL_API}/repos/{repo}"
        self._url_tags = f"{self._url_repo}/tags"
        self._url_transfer = f"{self._url_repo}/transfer"
        self._url_pull = f"{self._url_repo}/pulls"
        self._url_branches = f"{self._url_repo}/branches"
        self._url_refs = f"{self._url_repo}/git/refs"
        self._url_issues = f"{self._url_repo}/issues"
        # Issue comments are edited/deleted by comment id, not issue number, so
        # this endpoint is not nested under a specific issue.
        self._url_issue_comments = f"{self._url_issues}/comments"
        self._url_milestones = f"{self._url_repo}/milestones"
        self._url_releases = f"{self._url_repo}/releases"
        self._url_secrets = f"{self._url_repo}/actions/secrets"
        self._url_compare = f"{self._url_repo}/compare"

    def get_releases(self, n: int = 0) -> list[dict[str, Any]]:
        """List releases in this repository."""
        return self._extract_all(url=self._url_releases, n=n)

    def get_tags(self, n: int = 0) -> list[dict[str, Any]]:
        """List repository tags."""
        return self._extract_all(url=self._url_tags, n=n)

    def get_release_latest(self) -> dict[str, Any]:
        return self._get(url=f"{self._url_releases}/latest").json()

    def get_release_assets(self, release: int, n: int = 0) -> list[dict[str, Any]]:
        return self._extract_all(url=f"{self._url_releases}/{release}/assets", n=n)

    def create_release(self, json: dict[str, Any]):
        """Create a release.

        :param json: A dict containing the following info for the release.
            - tag_name
            - target_commitish
            - name
            - body
            - draft
            - prerelease
            - generate_release_notes
        It's passed to the json parameter of requests.post.
        For more details, please refer to
        https://docs.github.com/en/rest/releases/releases#create-a-release.
        """
        return self._post(
            url=self._url_releases,
            json=json,
        ).json()

    def upload_release_asset(
        self, release: int, name: str, path: str | Path
    ) -> dict[str, Any]:
        if isinstance(path, str):
            path = Path(path)
        with path.open(mode="rb") as fin:
            return self._post(
                url=f"{self._url_releases.replace('api', 'uploads', 1)}/{
                    release
                }/assets",
                params={
                    "name": name,
                },
                headers=self._headers
                | {
                    "Content-Type": "application/octet-stream",
                },
                data=fin,
            ).json()

    def get_pull_requests(self, n: int = 0) -> list[dict[str, Any]]:
        """List pull requests in this repository."""
        return self._extract_all(url=self._url_pull, n=n)

    def get_pull_request(self, pr_number: int) -> dict[str, Any]:
        """Get the full detail of a single pull request.

        Unlike ``get_pull_requests``, this returns fields computed per-PR such as
        ``mergeable`` and ``mergeable_state``. These are computed asynchronously
        by GitHub, so ``mergeable_state`` may be ``unknown`` immediately after a
        push; callers that need it should re-fetch until it settles.

        :param pr_number: The number of the pull request.
        """
        return self._get(url=f"{self._url_pull}/{pr_number}").json()

    def get_pull_request_reviews(
        self, pr_number: int, n: int = 0
    ) -> list[dict[str, Any]]:
        """List reviews on a pull request.

        :param pr_number: The number of the pull request.
        :param n: The maximum number of reviews to return (0 means all).
        """
        return self._extract_all(url=f"{self._url_pull}/{pr_number}/reviews", n=n)

    def get_pull_request_review_comments(
        self, pr_number: int, n: int = 0
    ) -> list[dict[str, Any]]:
        """List the review comments on a pull request.

        These are the line-anchored comments left on the diff, each carrying
        ``path``, ``line``/``original_line`` and ``diff_hunk``, and grouped into
        threads via ``in_reply_to_id``. They are a different resource from the
        conversation-level comments returned by ``get_issue_comments``, which the
        pull request shares with its issue; a full picture of a PR's discussion
        needs both.

        Every review comment is listed, whether it belongs to a submitted review
        or was posted as a standalone comment. Comments still pending in an
        unsubmitted review are not visible to anyone but their author, so they
        are absent.

        :param pr_number: The number of the pull request.
        :param n: The maximum number of review comments to return (0 means all).
        """
        return self._extract_all(url=f"{self._url_pull}/{pr_number}/comments", n=n)

    def get_issues(
        self, state: IssueState = IssueState.OPEN, n: int = 0
    ) -> list[dict[str, Any]]:
        """List issues in this repository.

        :param state: Filter issues by state: ``open`` (the default),
            ``closed``, or ``all``. Note that GitHub's issues endpoint also
            returns pull requests; each pull request carries a
            ``pull_request`` key.
        :param n: The maximum number of issues to return (0 means all).
        """
        return self._extract_all(url=self._url_issues, params={"state": state}, n=n)

    def _generate_pull_request_content(
        self, base: str, head: str, model: str
    ) -> tuple[str, str] | None:
        """Generate a `(title, body)` for a new PR from the head/base comparison.

        Returns None when there is nothing to describe (an empty comparison), so
        the caller keeps the provided title.

        :param base: The base branch the PR merges into.
        :param head: The head branch containing the changes.
        :param model: The LiteLLM 'provider/model' string for LLM generation.
            When empty, the title and body are generated deterministically from
            the commit messages and changed files; otherwise an LLM is used,
            falling back to deterministic generation on failure.
        """
        compare = self.compare(base=base, head=head)
        if not compare.get("commits"):
            return None
        if model:
            try:
                return generate_pr_content(compare, model=model)
            except Exception as error:
                logger.warning(
                    "LLM PR generation failed (%s); "
                    "falling back to deterministic content.",
                    error,
                    exc_info=True,
                )
        return deterministic_title(compare), deterministic_body(compare)

    def create_pull_request(
        self,
        json: dict[str, Any],
        model: str = "",
    ) -> dict[str, Any] | None:
        """Create a pull request.

        A Conventional-Commits title and a detailed Markdown body are generated
        for a newly created PR. A caller-provided 'title' or 'body' in `json`
        takes precedence; only the missing field(s) are generated. To skip
        generation entirely, provide both 'title' and 'body' in `json`.

        :param json: A dict containing info (e.g., base, head, title, body, etc.)
        about the pull request to be created.
        It's passed to the json parameter of requests.post.
        :param model: The LiteLLM 'provider/model' string. When empty (the
            default), missing title/body are generated deterministically from
            the commit messages and changed files. When non-empty, an LLM is
            used (with the optional 'ai' extra installed and the matching
            provider API key read from the environment), falling back to
            deterministic generation on failure.
        """
        if not ("head" in json and "base" in json):
            raise ValueError("The data dict must contains keys head and base!")
        # return an existing PR
        for pr in self.get_pull_requests():
            if pr["head"]["ref"] == json["head"] and pr["base"]["ref"] == json["base"]:
                return pr
        # generate any title/body not already provided by the caller
        if "title" not in json or "body" not in json:
            content = self._generate_pull_request_content(
                base=json["base"], head=json["head"], model=model
            )
            if content is not None:
                # caller-provided title/body take precedence over generated ones
                json = {"title": content[0], "body": content[1], **json}
        # create a new PR
        resp = self._post(
            url=self._url_pull,
            json=json,
            raise_for_status=False,
        )
        if resp.status_code == 422:
            return None
        resp.raise_for_status()
        return resp.json()

    def merge_pull_request(
        self,
        pr_number: int,
        merge_method: MergeMethod = MergeMethod.MERGE,
        sha: str = "",
    ) -> dict[str, Any]:
        """Merge a pull request in this repository.
        :param pr_number: The number of the pull quest to be merged.
        :param merge_method: The merge method to use (``merge``, ``squash`` or
            ``rebase``). Defaults to ``merge``.
        :param sha: When non-empty, the SHA that the PR head must still match for
            the merge to proceed (GitHub rejects the merge with 409 if the head
            has moved). Use it to pin a merge to a previously validated commit.
        """
        body: dict[str, Any] = {"merge_method": str(merge_method)}
        if sha:
            body["sha"] = sha
        resp = self._put(
            url=f"{self._url_pull}/{pr_number}/merge",
            json=body,
        )
        resp.raise_for_status()
        return resp.json()

    def update_branch(self, update: str, upstream: str) -> dict[str, Any] | None:
        """Update a branch by creating a PR from upstream and then merge it.
        :param update: The branch to update.
        :param upstream: The upstream branch.
        """
        # Provide a title and an (empty) body so no description is generated for
        # this mechanical, immediately merged update PR.
        pr = self.create_pull_request(
            {
                "base": update,
                "head": upstream,
                "title": f"Merge {upstream} into {update}",
                "body": "",
            },
        )
        if pr is None:
            return
        return self.merge_pull_request(pr["number"])

    def _settle_mergeable_state(
        self, pr: dict[str, Any], attempts: int = 3, delay: float = 2.0
    ) -> dict[str, Any]:
        """Re-fetch a PR until GitHub finishes computing ``mergeable_state``.

        GitHub computes ``mergeable_state`` asynchronously, returning ``unknown``
        until it settles. The PR is re-fetched (up to ``attempts`` times, waiting
        ``delay`` seconds between tries) until the state is no longer ``unknown``.

        :param pr: A PR detail dict as returned by ``get_pull_request``.
        :param attempts: The maximum number of fetches before giving up.
        :param delay: The delay in seconds between fetches.
        """
        for _ in range(attempts):
            if pr.get("mergeable_state") not in (None, "unknown"):
                break
            time.sleep(delay)
            pr = self.get_pull_request(pr["number"])
        return pr

    def get_check_runs(self, ref: str, n: int = 0) -> list[dict[str, Any]]:
        """List check runs for a commit SHA, branch name, or tag name.

        Uses GitHub's default ``filter=latest`` so re-run checks report their
        latest execution rather than stale failed attempts. Requires
        ``checks: read`` permission when authenticating with a GitHub App or
        ``GITHUB_TOKEN``.

        :param ref: The commit SHA, branch name, or tag name.
        :param n: The maximum number of check runs to return (0 means all).
        """
        return self._extract_all(
            url=f"{self._url_repo}/commits/{quote(ref, safe='')}/check-runs",
            n=n,
            key="check_runs",
        )

    def should_auto_merge(
        self,
        pr_number: int,
        *,
        authors: str | Sequence[str],
        approvers: str | Sequence[str],
        allowed_types: str | Sequence[str] = DEFAULT_AUTO_MERGE_TYPES,
        min_age_minutes: int = DEFAULT_MIN_AGE_MINUTES,
        marker: str = DEFAULT_AUTO_MERGE_MARKER,
        ignored_checks: str | Sequence[str] = DEFAULT_AUTO_MERGE_IGNORED_CHECKS,
        wait_for_age: bool = True,
    ) -> str | None:
        """Decide whether a pull request is eligible for automatic merging.

        All of the following must hold: the PR is not a draft; its author is in
        ``authors``; its Conventional-Commits title type is in ``allowed_types``;
        its ``mergeable_state`` is ``clean``; every non-ignored check run on its
        head SHA is ``completed`` with a passing conclusion (``success``,
        ``skipped``, or ``neutral``); it is approved either by an ``APPROVED``
        review on the head commit or by a ``marker`` comment posted after the
        head commit by an approver in ``approvers`` (with no outstanding
        ``CHANGES_REQUESTED``); and its head commit is at least
        ``min_age_minutes`` old.

        Field gates, ``mergeable_state``, check runs, and approver gates are
        checked before the age gate so ineligible PRs skip immediately without
        sleeping. When a PR passes every other gate and is only younger than
        ``min_age_minutes`` (and not ahead of the local clock beyond the
        ``min_age_minutes * 60`` second cap), this waits out the remaining
        seconds (when ``wait_for_age`` is True) and re-fetches the PR, its
        check runs, and its approval state to verify ``head_sha`` is unchanged,
        ``mergeable_state`` is still ``clean``, checks still pass, and approval
        still stands.

        :param pr_number: The number of the pull request.
        :param authors: Logins whose PRs are eligible for auto-merge, or a
            single login as a bare string.
        :param approvers: Logins whose reviews/marker comments grant approval,
            or a single login as a bare string.
        :param allowed_types: Conventional-Commits title types eligible for
            auto-merge, or a single type as a bare string.
        :param min_age_minutes: The minimum head-commit age in minutes; set to
            0 to disable the guard.
        :param marker: The marker substring an approver may comment to approve.
        :param ignored_checks: Check-run job names to ignore (exact match or
            reusable-workflow ``/ <name>`` suffix), e.g. the auto-merge
            workflow's own running job.
        :param wait_for_age: When True (the default), wait out the remaining
            seconds of ``min_age_minutes`` and re-verify instead of skipping a
            young commit that passed every other gate. Set to False (as
            ``auto_merge_pull_requests(..., dry_run=True)`` does) to skip
            immediately without sleeping.
        :return: The validated head SHA when the PR is eligible, else ``None``.
            Passing the SHA to ``merge_pull_request`` pins the merge to the exact
            commit checked here, so a push landing between this gate and the merge
            is rejected rather than silently merged.
        """
        authors = as_str_sequence(authors)
        approvers = as_str_sequence(approvers)
        allowed_types = as_str_sequence(allowed_types)
        ignored_checks = as_str_sequence(ignored_checks)
        pr = self.get_pull_request(pr_number)

        def skip(reason: str) -> None:
            logger.info("Skipping auto-merge of PR #%s: %s.", pr_number, reason)
            return None

        # Field-only gates first; these need no extra requests.
        if pr.get("state") not in (None, "open"):
            return skip(f"its state is {pr.get('state')!r}")
        field_failure = _field_gate_failure(pr, authors, allowed_types)
        if field_failure:
            return skip(field_failure)
        pr = self._settle_mergeable_state(pr)
        if pr.get("mergeable_state") != "clean":
            return skip(f"its mergeable_state is {pr.get('mergeable_state')!r}")
        # The head SHA is read after settling so it matches the mergeable_state
        # just validated, and is returned so the caller can pin the merge to it.
        head_sha = pr["head"]["sha"]
        # Verify actual check runs on head_sha so repos without named required
        # status checks still wait for running CI and reject failed checks.
        check_failure = _check_runs_failure(
            self.get_check_runs(head_sha), ignored_checks
        )
        if check_failure:
            return skip(check_failure)

        def check_approval(
            committed_dt: datetime | None,
        ) -> tuple[str | None, datetime | None]:
            reviews = self.get_pull_request_reviews(pr_number)
            review_states = _approver_review_states(reviews, approvers, head_sha)
            # A standing change request vetoes the merge regardless of how
            # approval would otherwise be granted, so it is checked first.
            if "CHANGES_REQUESTED" in review_states:
                return "an approver has requested changes", committed_dt
            if "APPROVED" in review_states:
                return None, committed_dt
            if committed_dt is None:
                committed_dt = _parse_iso(self._head_commit_date(head_sha))
            comments = self.get_issue_comments(pr_number)
            if _marker_approved(comments, approvers, marker, committed_dt):
                return None, committed_dt
            return "it lacks an approving review or marker comment", committed_dt

        approval_failure, committed_dt = check_approval(None)
        if approval_failure:
            return skip(approval_failure)

        if min_age_minutes > 0:
            if committed_dt is None:
                committed_dt = _parse_iso(self._head_commit_date(head_sha))
            remaining = _remaining_age_seconds(committed_dt, min_age_minutes)
            if remaining > 0:
                max_wait = min_age_minutes * 60
                if remaining > max_wait:
                    return skip(
                        f"its head commit timestamp is in the future "
                        f"({remaining:.1f}s remaining exceeds {max_wait}s cap)"
                    )
                if not wait_for_age:
                    return skip(
                        f"its head commit is newer than {min_age_minutes} minutes "
                        f"({remaining:.1f}s remaining)"
                    )
                logger.info(
                    "PR #%s passed all other gates; waiting %.1fs for head commit "
                    "%s to reach %s minutes old.",
                    pr_number,
                    remaining,
                    head_sha[:7],
                    min_age_minutes,
                )
                time.sleep(remaining)
                # Re-fetch and re-verify everything that could change while
                # waiting (new commits, newly registered/failed CI, state or
                # field edits, or a review change/dismissal).
                pr = self.get_pull_request(pr_number)
                if pr.get("state") not in (None, "open"):
                    return skip(f"its state became {pr.get('state')!r} while waiting")
                field_failure = _field_gate_failure(pr, authors, allowed_types)
                if field_failure:
                    return skip(f"{field_failure} after waiting")
                if pr["head"]["sha"] != head_sha:
                    return skip("its head commit changed while waiting")
                pr = self._settle_mergeable_state(pr)
                if pr["head"]["sha"] != head_sha:
                    return skip("its head commit changed while waiting")
                if pr.get("mergeable_state") != "clean":
                    return skip(
                        f"its mergeable_state became "
                        f"{pr.get('mergeable_state')!r} after waiting"
                    )
                check_failure = _check_runs_failure(
                    self.get_check_runs(head_sha), ignored_checks
                )
                if check_failure:
                    return skip(f"{check_failure} after waiting")
                approval_failure, _ = check_approval(committed_dt)
                if approval_failure:
                    return skip(f"{approval_failure} after waiting")
        return head_sha

    def auto_merge_pull_requests(
        self,
        *,
        authors: str | Sequence[str],
        approvers: str | Sequence[str],
        allowed_types: str | Sequence[str] = DEFAULT_AUTO_MERGE_TYPES,
        min_age_minutes: int = DEFAULT_MIN_AGE_MINUTES,
        marker: str = DEFAULT_AUTO_MERGE_MARKER,
        ignored_checks: str | Sequence[str] = DEFAULT_AUTO_MERGE_IGNORED_CHECKS,
        merge_method: MergeMethod = MergeMethod.MERGE,
        dry_run: bool = False,
    ) -> list[int]:
        """Auto-merge every open pull request that passes ``should_auto_merge``.

        :param authors: Logins whose PRs are eligible for auto-merge, or a
            single login as a bare string. An empty allowlist makes nothing
            eligible (fail-safe).
        :param approvers: Logins whose reviews/marker comments grant approval,
            or a single login as a bare string.
        :param allowed_types: Conventional-Commits title types eligible for
            auto-merge, or a single type as a bare string.
        :param min_age_minutes: The minimum head-commit age in minutes.
        :param marker: The marker substring an approver may comment to approve.
        :param ignored_checks: Check-run job names to ignore (exact match or
            reusable-workflow ``/ <name>`` suffix).
        :param merge_method: The merge method to use (``merge``, ``squash`` or
            ``rebase``).
        :param dry_run: When True, eligible PRs are logged and returned without
            waiting out the age gate or merging.
        :return: The numbers of the PRs that were merged (or, under ``dry_run``,
            that would have been merged).
        """
        authors = as_str_sequence(authors)
        approvers = as_str_sequence(approvers)
        allowed_types = as_str_sequence(allowed_types)
        ignored_checks = as_str_sequence(ignored_checks)
        eligible = []
        for pr in self.get_pull_requests():
            number = pr["number"]
            # Pre-filter on the list payload so PRs failing a field-only gate are
            # dropped without fetching their (more expensive) single-PR detail.
            field_failure = _field_gate_failure(pr, authors, allowed_types)
            if field_failure:
                logger.info("Skipping auto-merge of PR #%s: %s.", number, field_failure)
                continue
            # Both the eligibility checks and the merge issue requests that can
            # fail for a single PR (a force-pushed/deleted head, a PR that became
            # unmergeable, or a transient error). Isolate each PR so one failure
            # skips that PR without aborting the rest of the batch.
            try:
                sha = self.should_auto_merge(
                    number,
                    authors=authors,
                    approvers=approvers,
                    allowed_types=allowed_types,
                    min_age_minutes=min_age_minutes,
                    marker=marker,
                    ignored_checks=ignored_checks,
                    wait_for_age=not dry_run,
                )
                if sha is None:
                    continue
                if dry_run:
                    logger.info("[dry-run] PR #%s is eligible for auto-merge.", number)
                else:
                    logger.info("Auto-merging PR #%s.", number)
                    # Pin the merge to the SHA the gate validated so a push that
                    # landed in between is rejected (409) instead of merged.
                    self.merge_pull_request(number, merge_method, sha=sha)
            except Exception:
                logger.warning(
                    "Skipping PR #%s after an unexpected failure.",
                    number,
                    exc_info=True,
                )
                continue
            eligible.append(number)
        return eligible

    def get_pull_request_files(
        self, pr_number: int, n: int = 0
    ) -> list[dict[str, Any]]:
        """List changed files in the specified GitHub pull request.

        :param pr_number: The number of the pull request.
        """
        return self._extract_all(url=f"{self._url_pull}/{pr_number}/files", n=n)

    def compare(self, base: str, head: str) -> dict[str, Any]:
        """Compare two commits/branches in this repository.

        :param base: The base branch (or commit) of the comparison.
        :param head: The head branch (or commit) of the comparison.
        :return: The comparison result containing `commits` and `files`
            (each file with `filename`, `status`, `additions`, `deletions`,
            and `patch`). See
            https://docs.github.com/en/rest/commits/commits#compare-two-commits.
        """
        # Branch names may contain slashes, so each ref is URL-encoded while the
        # literal `...` separator between them is preserved.
        basehead = f"{quote(base, safe='')}...{quote(head, safe='')}"
        return self._get(url=f"{self._url_compare}/{basehead}").json()

    def _head_commit_date(self, sha: str) -> str:
        """Return the committer date of ``sha`` without fetching its file diff.

        The single-commit endpoint (``GET /commits/{sha}``) embeds the commit's
        full file diff, which is wasteful when only the timestamp is needed. The
        list-commits endpoint omits per-commit files, so requesting a single
        commit starting at ``sha`` stays cheap even for a large diff.

        :param sha: The head commit SHA.
        """
        resp = self._get(
            url=f"{self._url_repo}/commits",
            params={"sha": sha, "per_page": 1},
        )
        resp.raise_for_status()
        commits = resp.json()
        if not isinstance(commits, list) or not commits:
            raise ValueError(f"No commits found for SHA {sha}")
        try:
            return commits[0]["commit"]["committer"]["date"]
        except (KeyError, TypeError) as e:
            raise ValueError(
                f"Unexpected commit payload structure for SHA {sha}"
            ) from e

    def get_branches(self, n: int = 0) -> list[dict[str, Any]]:
        """List branches in this repository."""
        return self._extract_all(url=self._url_branches, n=n)

    def get_branch(self, branch: str) -> dict[str, Any]:
        """Get information about a specific branch.
        :param branch: The name of the branch.
        """
        return self._get(url=f"{self._url_branches}/{branch}").json()

    def delete(self) -> requests.Response:
        """Delete this repository from GitHub."""
        return self._delete(url=self._url_repo)

    def delete_ref(self, ref: str) -> requests.Response:
        """Delete a reference from this repository.
        :param ref: The reference to delete from this repository.
        """
        return self._delete(
            url=f"{self._url_refs}/{ref}",
        )

    def delete_branch(self, branch: str) -> requests.Response:
        """Delete a branch from this repository.
        :param branch: The branch to delete from this repository.
        """
        return self.delete_ref(ref=f"heads/{branch}")

    def get_secrets(self, n: int = 0) -> list[dict[str, Any]]:
        """List secrets in this repository."""
        return self._extract_all(url=self._url_secrets, n=n, key="secrets")

    def delete_secret(self, name: str) -> requests.Response:
        """Delete a secret from this repository.
        :param name: The name of the secret to delete.
        """
        return self._delete(
            url=f"{self._url_secrets}/{name}",
        )

    def get_secret_public_key(self) -> dict[str, Any]:
        """Get the public key for encrypting secrets in this repository."""
        return self._get(url=f"{self._url_secrets}/public-key").json()

    def create_or_update_secret(
        self, name: str, value: str, public_key: dict[str, Any] | None = None
    ) -> requests.Response:
        """Create or update a secret in this repository.
        :param name: The name of the secret.
        :param value: The plaintext value of the secret.
        :param public_key: A public key (as returned by `get_secret_public_key`)
            to encrypt the secret with. If not provided, it is fetched
            automatically. Fetch it once and reuse it to avoid a redundant
            request when creating or updating multiple secrets.
        """
        _validate_secret_name(name)
        if public_key is None:
            public_key = self.get_secret_public_key()
        return self._put(
            url=f"{self._url_secrets}/{name}",
            json={
                "encrypted_value": _encrypt_secret(public_key["key"], value),
                "key_id": public_key["key_id"],
            },
        )

    def pr_has_change(
        self, pr_number: int, pred: Callable[[str], bool] = lambda _: True
    ) -> bool:
        """Check whether a PR has any change satisfying pred.

        :param pr_number: The number of the corresponding pull request.
        :param pred: A boolean predictor (always true by default)
        checking whether a single file has specific changes.
        """
        files = self.get_pull_request_files(pr_number)
        return any(pred(file["filename"]) for file in files)

    def pr_has_rust_change(
        self, pr_number: int, pred: Callable[[str], bool] = _is_rust
    ) -> bool:
        """Check whether a PR has any Rust-related changes.

        :param token: The authorization token for GitHub REST API.
        :param pr_number: The number of the corresponding pull request.
        :param pred: A customized boolean predictor checking Rust-related changes.
        """
        return self.pr_has_change(pr_number=pr_number, pred=pred)

    def create_issue(
        self,
        title: str,
        body: str = "",
        labels: str | Sequence[str] = (),
        assignees: str | Sequence[str] = (),
        milestone: int | None = None,
    ) -> dict[str, Any]:
        """Create an issue in this repository.

        :param title: The title of the new issue.
        :param body: The Markdown body of the new issue.
        :param labels: Names of labels to attach to the new issue, or a single
            name as a bare string. Silently dropped unless the authenticated
            user has push access to the repository. Labels that do not already
            exist are created by GitHub.
        :param assignees: Logins of users to assign to the new issue, or a
            single login as a bare string. Silently dropped unless the
            authenticated user has push access to the repository.
        :param milestone: The number of the milestone to associate the new issue
            with (see ``get_milestones``). Silently dropped unless the
            authenticated user has push access to the repository.
        """
        labels = as_str_sequence(labels)
        assignees = as_str_sequence(assignees)
        json: dict[str, Any] = {"title": title}
        if body:
            json["body"] = body
        if labels:
            json["labels"] = list(labels)
        if assignees:
            json["assignees"] = list(assignees)
        if milestone is not None:
            json["milestone"] = milestone
        return self._post(url=self._url_issues, json=json).json()

    def get_issue(self, issue_number: int) -> dict[str, Any]:
        """Get a single issue in this repository.

        :param issue_number: The number of the issue. A pull request number is
            also accepted, since GitHub models pull requests as issues; the
            payload then carries a ``pull_request`` key.
        """
        return self._get(url=f"{self._url_issues}/{issue_number}").json()

    def update_issue(
        self,
        issue_number: int,
        *,
        title: str | Unset = UNSET,
        body: str | Unset = UNSET,
        state: IssueState | Unset = UNSET,
        state_reason: IssueStateReason | None | Unset = UNSET,
        duplicate_issue_id: int | Unset = UNSET,
        labels: str | Sequence[str] | Unset = UNSET,
        assignees: str | Sequence[str] | Unset = UNSET,
        milestone: int | None | Unset = UNSET,
    ) -> dict[str, Any]:
        """Update an issue in this repository.

        Only the fields passed are sent, so an update never disturbs a field the
        caller did not mention. That distinction is what the ``UNSET`` default
        buys: ``None`` and the empty sequence are meaningful values here (they
        detach the milestone and clear the labels/assignees respectively), so
        they cannot double as "leave this alone".

        ``labels`` and ``assignees`` replace the existing set rather than adding
        to it; to add or remove a few entries without knowing the rest, use
        ``add_issue_labels``/``remove_issue_label`` or
        ``add_issue_assignees``/``remove_issue_assignees``.

        :param issue_number: The number of the issue.
        :param title: A new title.
        :param body: A new Markdown body; pass ``""`` to empty it.
        :param state: ``open`` or ``closed`` (see also ``close_issue``).
        :param state_reason: Why the issue is in that state (``completed``,
            ``not_planned``, ``duplicate`` or ``reopened``), or None to clear it.
            It must be passed alongside ``state``, and GitHub applies it only
            when the state actually changes: re-closing an already-closed issue
            keeps the reason it was closed with.
        :param duplicate_issue_id: The id (not the number) of the issue this one
            duplicates. GitHub requires it when ``state_reason`` is ``duplicate``
            and ignores it otherwise, so the two must be passed together.
        :param labels: Names of the labels the issue should carry, replacing any
            current ones; a bare string is one label, and an empty sequence
            clears them all. Labels that do not already exist are created.
        :param assignees: Logins the issue should be assigned to, replacing any
            current ones; a bare string is one login, and an empty sequence
            unassigns everyone.
        :param milestone: The number of the milestone to associate the issue
            with; pass None to detach it.
        :raises ValueError: If no field is given (the request would be a no-op),
            if ``state`` is neither open nor closed, if ``state_reason`` is given
            without ``state``, or if ``state_reason='duplicate'`` and
            ``duplicate_issue_id`` are not given together.
        """
        # GitHub documents state_reason as "ignored unless state is changed", so
        # sending it alone silently does nothing. Refuse it rather than let the
        # caller believe an update happened.
        if isinstance(state, Unset) and not isinstance(state_reason, Unset):
            raise ValueError(
                "state_reason is ignored by GitHub unless state changes too; "
                "pass state (e.g. IssueState.CLOSED) alongside it."
            )
        # `duplicate` and `duplicate_issue_id` are only meaningful together:
        # without the id GitHub rejects the request, and without the reason it
        # drops the id. Comparison is by value so an equivalent plain string
        # still takes this path, as it does everywhere else a state is checked.
        is_duplicate = (
            not isinstance(state_reason, Unset)
            and state_reason is not None
            and str(state_reason) == IssueStateReason.DUPLICATE
        )
        if is_duplicate and isinstance(duplicate_issue_id, Unset):
            raise ValueError(
                "state_reason='duplicate' requires duplicate_issue_id, the id "
                "of the issue this one duplicates."
            )
        if not is_duplicate and not isinstance(duplicate_issue_id, Unset):
            raise ValueError(
                "duplicate_issue_id is ignored by GitHub unless state_reason is "
                "'duplicate'; pass IssueStateReason.DUPLICATE alongside it."
            )
        json: dict[str, Any] = {}
        if not isinstance(title, Unset):
            json["title"] = title
        if not isinstance(body, Unset):
            json["body"] = body
        if not isinstance(state, Unset):
            _validate_issue_state(state)
            json["state"] = str(state)
        if not isinstance(state_reason, Unset):
            json["state_reason"] = None if state_reason is None else str(state_reason)
        if not isinstance(duplicate_issue_id, Unset):
            json["duplicate_issue_id"] = duplicate_issue_id
        if not isinstance(labels, Unset):
            json["labels"] = list(as_str_sequence(labels))
        if not isinstance(assignees, Unset):
            json["assignees"] = list(as_str_sequence(assignees))
        if not isinstance(milestone, Unset):
            json["milestone"] = milestone
        if not json:
            raise ValueError(
                f"No field to update was given for issue #{issue_number}; "
                "pass at least one of title, body, state, state_reason, "
                "labels, assignees or milestone."
            )
        return self._patch(url=f"{self._url_issues}/{issue_number}", json=json).json()

    def close_issue(
        self,
        issue_number: int,
        state_reason: IssueStateReason = IssueStateReason.COMPLETED,
        duplicate_issue_id: int | Unset = UNSET,
    ) -> dict[str, Any]:
        """Close an issue in this repository.

        Closing an already-closed issue is not an error, but it is not a state
        change either, so GitHub keeps the existing ``state_reason``. Reopen the
        issue first to re-close it with a different reason.

        :param issue_number: The number of the issue.
        :param state_reason: Why the issue is being closed (``completed``, the
            default, ``not_planned`` or ``duplicate``).
        :param duplicate_issue_id: The id (not the number) of the issue this one
            duplicates. Required when ``state_reason`` is ``duplicate``, and
            rejected otherwise (see ``update_issue``).
        """
        return self.update_issue(
            issue_number,
            state=IssueState.CLOSED,
            state_reason=state_reason,
            duplicate_issue_id=duplicate_issue_id,
        )

    def reopen_issue(self, issue_number: int) -> dict[str, Any]:
        """Reopen a closed issue in this repository.

        :param issue_number: The number of the issue.
        """
        return self.update_issue(
            issue_number, state=IssueState.OPEN, state_reason=IssueStateReason.REOPENED
        )

    def update_issue_comment(self, comment_id: int, body: str) -> dict[str, Any]:
        """Edit an existing comment on an issue or pull request.

        :param comment_id: The id of the comment (its ``id`` field, which is
            unique repository-wide and unrelated to the issue number).
        :param body: The new Markdown body, replacing the current one.
        """
        return self._patch(
            url=f"{self._url_issue_comments}/{comment_id}",
            json={"body": body},
        ).json()

    def delete_issue_comment(self, comment_id: int) -> requests.Response:
        """Delete a comment from an issue or pull request.

        :param comment_id: The id of the comment (its ``id`` field, which is
            unique repository-wide and unrelated to the issue number).
        """
        return self._delete(url=f"{self._url_issue_comments}/{comment_id}")

    def get_issue_labels(self, issue_number: int, n: int = 0) -> list[dict[str, Any]]:
        """List the labels on an issue.

        :param issue_number: The number of the issue.
        :param n: The maximum number of labels to return (0 means all).
        """
        return self._extract_all(url=f"{self._url_issues}/{issue_number}/labels", n=n)

    def add_issue_labels(
        self, issue_number: int, labels: str | Sequence[str]
    ) -> list[dict[str, Any]]:
        """Add labels to an issue, keeping the ones already on it.

        :param issue_number: The number of the issue.
        :param labels: Names of the labels to add, or a single name as a bare
            string. Labels that do not already exist are created by GitHub.
        :return: All labels on the issue after the addition.
        :raises ValueError: If no label is given. GitHub rejects an empty list
            here with a 422; use ``set_issue_labels`` to clear labels instead.
        """
        names = list(as_str_sequence(labels))
        if not names:
            raise ValueError(
                f"No label to add was given for issue #{issue_number}; "
                "pass at least one name, or use set_issue_labels(..., ()) to "
                "remove every label."
            )
        return self._post(
            url=f"{self._url_issues}/{issue_number}/labels",
            json={"labels": names},
        ).json()

    def set_issue_labels(
        self, issue_number: int, labels: str | Sequence[str]
    ) -> list[dict[str, Any]]:
        """Replace all labels on an issue with the given ones.

        :param issue_number: The number of the issue.
        :param labels: Names of the labels the issue should carry, or a single
            name as a bare string; an empty sequence removes every label.
        :return: All labels on the issue after the replacement.
        """
        return self._put(
            url=f"{self._url_issues}/{issue_number}/labels",
            json={"labels": list(as_str_sequence(labels))},
        ).json()

    def remove_issue_label(self, issue_number: int, label: str) -> list[dict[str, Any]]:
        """Remove a single label from an issue.

        :param issue_number: The number of the issue.
        :param label: The name of the label to remove. GitHub responds with 404
            if the issue does not carry it.
        :return: The labels remaining on the issue.
        """
        # A label name may contain spaces and slashes (e.g. "good first issue"),
        # so it is URL-encoded rather than interpolated raw into the path.
        return self._delete(
            url=f"{self._url_issues}/{issue_number}/labels/{quote(label, safe='')}",
        ).json()

    def add_issue_assignees(
        self, issue_number: int, assignees: str | Sequence[str]
    ) -> dict[str, Any]:
        """Assign users to an issue, keeping those already assigned.

        :param issue_number: The number of the issue.
        :param assignees: Logins to assign, or a single login as a bare string.
            A login without push access to the repository is silently ignored.
        :return: The updated issue.
        """
        return self._post(
            url=f"{self._url_issues}/{issue_number}/assignees",
            json={"assignees": list(as_str_sequence(assignees))},
        ).json()

    def remove_issue_assignees(
        self, issue_number: int, assignees: str | Sequence[str]
    ) -> dict[str, Any]:
        """Unassign users from an issue, leaving the other assignees in place.

        :param issue_number: The number of the issue.
        :param assignees: Logins to unassign, or a single login as a bare string.
        :return: The updated issue.
        """
        return self._delete(
            url=f"{self._url_issues}/{issue_number}/assignees",
            json={"assignees": list(as_str_sequence(assignees))},
        ).json()

    def get_milestones(
        self, state: IssueState = IssueState.OPEN, n: int = 0
    ) -> list[dict[str, Any]]:
        """List milestones in this repository.

        :param state: Filter milestones by state: ``open`` (the default),
            ``closed``, or ``all``.
        :param n: The maximum number of milestones to return (0 means all).
        """
        return self._extract_all(url=self._url_milestones, params={"state": state}, n=n)

    def create_milestone(
        self,
        title: str,
        description: str = "",
        due_on: str = "",
    ) -> dict[str, Any]:
        """Create a milestone in this repository.

        :param title: The title of the milestone.
        :param description: A description of the milestone.
        :param due_on: When the milestone is due, as an ISO-8601 timestamp
            (e.g. ``2026-12-31T00:00:00Z``).
        :return: The new milestone, whose ``number`` is what ``create_issue``
            and ``update_issue`` take as their ``milestone``.
        """
        json: dict[str, Any] = {"title": title}
        if description:
            json["description"] = description
        if due_on:
            json["due_on"] = due_on
        return self._post(url=self._url_milestones, json=json).json()

    def update_milestone(
        self,
        milestone_number: int,
        *,
        title: str | Unset = UNSET,
        description: str | Unset = UNSET,
        state: IssueState | Unset = UNSET,
        due_on: str | Unset = UNSET,
    ) -> dict[str, Any]:
        """Update a milestone in this repository.

        As in ``update_issue``, only the fields passed are sent.

        :param milestone_number: The ``number`` of the milestone (not its id).
        :param title: A new title.
        :param description: A new description; pass ``""`` to empty it.
        :param state: ``open`` or ``closed``.
        :param due_on: A new due date, as an ISO-8601 timestamp. GitHub's
            milestone endpoint takes no null due date, so an existing one can be
            moved but not removed.
        :raises ValueError: If no field is given, if ``state`` is neither open
            nor closed, or if ``due_on`` is empty.
        """
        json: dict[str, Any] = {}
        if not isinstance(title, Unset):
            json["title"] = title
        if not isinstance(description, Unset):
            json["description"] = description
        if not isinstance(state, Unset):
            _validate_issue_state(state, noun="milestone")
            json["state"] = str(state)
        if not isinstance(due_on, Unset):
            if not due_on:
                raise ValueError(
                    "due_on must be a non-empty ISO-8601 timestamp; GitHub "
                    "rejects an empty one and offers no way to clear a due date."
                )
            json["due_on"] = due_on
        if not json:
            raise ValueError(
                f"No field to update was given for milestone #{milestone_number}; "
                "pass at least one of title, description, state or due_on."
            )
        return self._patch(
            url=f"{self._url_milestones}/{milestone_number}", json=json
        ).json()

    def delete_milestone(self, milestone_number: int) -> requests.Response:
        """Delete a milestone from this repository.

        Issues associated with the milestone are not deleted; they simply lose it.

        :param milestone_number: The ``number`` of the milestone (not its id).
        """
        return self._delete(url=f"{self._url_milestones}/{milestone_number}")

    def get_issue_comments(self, issue_number: int, n: int = 0) -> list[dict[str, Any]]:
        """List comments on an issue in this repository.

        :param issue_number: The number of the issue.
        :param n: The maximum number of comments to return (0 means all).
        """
        return self._extract_all(url=f"{self._url_issues}/{issue_number}/comments", n=n)

    def create_issue_comment(self, issue_number: int, body: str) -> dict[str, Any]:
        """Add a new comment to an issue.

        :param issue_number: The number of the issue.
        :param body: Body text of the new comment.
        """
        return self._post(
            url=f"{self._url_issues}/{issue_number}/comments",
            json={"body": body},
        ).json()

    def create_issue_comment_image(
        self, issue_number: int, url: str, alt: str = "", body: str = ""
    ) -> dict[str, Any]:
        """Add a comment containing an image to an issue.

        GitHub has no public API for the attachment upload that its web UI
        performs on drag and drop, so the image must already be hosted
        somewhere reachable; this method only references it.

        :param issue_number: The number of the issue.
        :param url: The URL of an already uploaded image.
        :param alt: Alt text of the image.
        :param body: Optional text placed above the image.
        """
        # A bracket in the alt text would close the markdown label early and
        # degrade the whole image to literal text, so escape both brackets
        # (and the escape character itself, which must come first).
        alt = alt.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")
        # The URL is wrapped in angle brackets so that spaces and unbalanced
        # parentheses, which are common in URLs derived from file names, do
        # not terminate the markdown link early.
        image = f"![{alt}](<{url}>)"
        return self.create_issue_comment(
            issue_number, f"{body}\n\n{image}" if body else image
        )

    def archive(self) -> requests.Response:
        return self._patch(
            url=self._url_repo,
            json={"archived": True},
        )

    def transfer(self, new_owner: str, new_name: str = "") -> requests.Response:
        data = {
            "new_owner": new_owner,
        }
        if new_name:
            data["new_name"] = new_name
        return self._post(url=self._url_transfer, json=data)


class RepositoryType(StrEnum):
    ALL = "all"
    PUBLIC = "public"
    PRIVATE = "private"


class SecretVisibility(StrEnum):
    ALL = "all"
    PRIVATE = "private"
    SELECTED = "selected"


class Owner(GitHub, metaclass=ABCMeta):
    """An abstract owner class representing an organization or user."""

    def __init__(self, token: str, owner: str):
        """Initialize Repository.
        :param token: An authorization token for GitHub REST APIs.
        :param owner: The name of the owner (organization or user).
        """
        super().__init__(token)
        self._owner = owner
        self._url_owner = ""
        self._url_repos = ""
        self._url_create_repo = ""

    @abstractmethod
    def _set_urls(self) -> None:
        pass

    def get_repositories(
        self, type_: RepositoryType = RepositoryType.ALL, n: int = 0
    ) -> list[dict[str, Any]]:
        """Get all accessible repositories.

        :param type_: Type of repositories (e.g., public).
        """
        return self._extract_all(url=self._url_repos, params={"type": type_}, n=n)

    def instantiate_repository(self, repo: str) -> Repository:
        return Repository(token=self._token, repo=f"{self._owner}/{repo}")

    def create_repository(
        self, name: str, description: str = "", private: bool = True, **kwargs
    ) -> dict[str, Any]:
        """Create a repository for this owner.
        :param name: The name of the repository.
        :param description: A short description of the repository.
        :param private: Whether the repository is private.
        :param kwargs: Additional keyword arguments forwarded to `_post`
            (e.g. `params` or `raise_for_status`). Note `json` is already set
            from the other parameters and must not be passed here.
        """
        data = {
            "name": name,
            "description": description,
            "homepage": "https://github.com",
            "private": private,
            "has_issues": True,
            "has_projects": True,
            "has_wiki": True,
        }
        return self._post(url=self._url_create_repo, json=data, **kwargs).json()


class User(Owner):
    """A GitHub user."""

    def __init__(self, token: str, user: str):
        """Initialize a User.
        :param token: An authorization token for GitHub REST APIs.
        :param user: The name of the user.
        """
        super().__init__(token=token, owner=user)
        self._set_urls()

    def _set_urls(self) -> None:
        self._url_owner = f"{URL_API}/users/{self._owner}"
        self._url_repos = f"{self._url_owner}/repos"
        self._url_create_repo = f"{URL_API}/user/repos"


class Organization(Owner):
    """A GitHub organization."""

    def __init__(self, token: str, org: str):
        """Initialize an Organization.
        :param token: An authorization token for GitHub REST APIs.
        :param org: The name of the organization.
        """
        super().__init__(token=token, owner=org)
        self._set_urls()

    def _set_urls(self) -> None:
        self._url_owner = f"{URL_API}/orgs/{self._owner}"
        self._url_repos = f"{self._url_owner}/repos"
        self._url_create_repo = self._url_repos
        self._url_secrets = f"{self._url_owner}/actions/secrets"

    def get_secrets(self, n: int = 0) -> list[dict[str, Any]]:
        """List secrets in this organization."""
        return self._extract_all(url=self._url_secrets, n=n, key="secrets")

    def delete_secret(self, name: str) -> requests.Response:
        """Delete an organization secret.
        :param name: The name of the secret to delete.
        """
        return self._delete(
            url=f"{self._url_secrets}/{name}",
        )

    def get_secret_public_key(self) -> dict[str, Any]:
        """Get the public key for encrypting secrets in this organization."""
        return self._get(url=f"{self._url_secrets}/public-key").json()

    def create_or_update_secret(
        self,
        name: str,
        value: str,
        public_key: dict[str, Any] | None = None,
        visibility: SecretVisibility = SecretVisibility.ALL,
        selected_repository_ids: Sequence[int] = (),
    ) -> requests.Response:
        """Create or update an organization secret.
        :param name: The name of the secret.
        :param value: The plaintext value of the secret.
        :param public_key: A public key (as returned by `get_secret_public_key`)
            to encrypt the secret with. If not provided, it is fetched
            automatically. Fetch it once and reuse it to avoid a redundant
            request when creating or updating multiple secrets.
        :param visibility: Which repositories can access the secret
            (all, private, or selected).
        :param selected_repository_ids: Repository IDs that can access the secret
            when visibility is `selected`.
        """
        _validate_secret_name(name)
        if selected_repository_ids and visibility != SecretVisibility.SELECTED:
            raise ValueError(
                "`selected_repository_ids` can only be provided when `visibility` is 'selected'."
            )
        if public_key is None:
            public_key = self.get_secret_public_key()
        json: dict[str, Any] = {
            "encrypted_value": _encrypt_secret(public_key["key"], value),
            "key_id": public_key["key_id"],
            "visibility": visibility,
        }
        if selected_repository_ids:
            json["selected_repository_ids"] = list(selected_repository_ids)
        return self._put(
            url=f"{self._url_secrets}/{name}",
            json=json,
        )
