import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from dulwich import porcelain
from dulwich.objects import Commit, Tree
from dulwich.refs import Ref
from dulwich.repo import Repo
from requests.exceptions import HTTPError
from requests.models import Response

from github_rest_api.scripts.container.update_version_containerfile import (
    _branch_prefix,
    discover_arg_containerfiles,
    has_open_pr,
    main,
    parse_latest_version,
    update_arg_version,
    update_version,
)


def _http_error(status_code: int) -> HTTPError:
    resp = Response()
    resp.status_code = status_code
    return HTTPError(response=resp)


def _init_git_repo(root: Path, *, detached: bool = False) -> bytes:
    """Initialize a real Dulwich repo with an initial commit."""
    repo = porcelain.init(str(root))
    try:
        (root / "lint").mkdir(exist_ok=True)
        cf = root / "lint" / "Containerfile"
        cf.write_text(
            "ARG RUFF_VERSION=0.14.0\nARG GO_VERSION=1.26.0\n",
            encoding="utf-8",
        )
        (root / "untracked_temp.txt").write_text("do not stage me", encoding="utf-8")
        porcelain.add(repo=repo, paths=[str(cf)])
        sha = porcelain.commit(
            repo=repo,
            message=b"initial commit",
            author=b"Test <test@example.com>",
            committer=b"Test <test@example.com>",
        )
        if detached:
            porcelain.checkout(repo=repo, target=sha)
        return sha
    finally:
        repo.close()


class TestParseLatestVersion:
    def test_github_release_lstrip_v_and_passes_token(self) -> None:
        mock_repo = MagicMock()
        mock_repo.get_release_latest.return_value = {"tag_name": "v1.2.3-dev"}
        with patch(
            "github_rest_api.scripts.container.update_version_containerfile.Repository",
            return_value=mock_repo,
        ) as repo_cls:
            version = parse_latest_version("owner/pkg", token="secret-tok")

        repo_cls.assert_called_once_with(token="secret-tok", repo="owner/pkg")
        assert version == "1.2.3-dev"

    def test_github_404_falls_back_to_tags(self) -> None:
        mock_repo = MagicMock()
        mock_repo.get_release_latest.side_effect = _http_error(404)
        mock_repo.get_tags.return_value = [{"name": "v0.9.1"}]
        with patch(
            "github_rest_api.scripts.container.update_version_containerfile.Repository",
            return_value=mock_repo,
        ):
            version = parse_latest_version("owner/pkg")

        assert version == "0.9.1"

    def test_github_404_empty_tags_raises(self) -> None:
        mock_repo = MagicMock()
        mock_repo.get_release_latest.side_effect = _http_error(404)
        mock_repo.get_tags.return_value = []
        with patch(
            "github_rest_api.scripts.container.update_version_containerfile.Repository",
            return_value=mock_repo,
        ):
            with pytest.raises(ValueError, match="No releases or tags"):
                parse_latest_version("owner/pkg")

    def test_pypi_source(self) -> None:
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"info": {"version": "0.15.4"}}
        with patch(
            "github_rest_api.scripts.container.update_version_containerfile.requests.get",
            return_value=mock_resp,
        ) as mock_get:
            version = parse_latest_version(source="pypi", package="ruff")

        mock_get.assert_called_once_with("https://pypi.org/pypi/ruff/json", timeout=30)
        mock_resp.raise_for_status.assert_called_once()
        assert version == "0.15.4"

    def test_go_source_picks_first_stable(self) -> None:
        mock_resp = MagicMock()
        mock_resp.json.return_value = [
            {"version": "go1.28rc1", "stable": False},
            {"version": "go1.27.1", "stable": True},
            {"version": "go1.26.9", "stable": True},
        ]
        with patch(
            "github_rest_api.scripts.container.update_version_containerfile.requests.get",
            return_value=mock_resp,
        ) as mock_get:
            version = parse_latest_version(source="go")

        mock_get.assert_called_once_with("https://go.dev/dl/?mode=json", timeout=30)
        assert version == "1.27.1"


class TestArgDiscoveryAndUpdate:
    def test_discover_and_update_across_containerfiles(self, tmp_path: Path) -> None:
        (tmp_path / "lint").mkdir()
        (tmp_path / "jlab").mkdir()
        (tmp_path / "other").mkdir()

        cf1 = tmp_path / "lint" / "Containerfile"
        cf2 = tmp_path / "jlab" / "Containerfile"
        cf_other = tmp_path / "other" / "Containerfile"

        cf1.write_text(
            "FROM base\nARG RUFF_VERSION=0.14.0\nRUN echo hi\n", encoding="utf-8"
        )
        cf2.write_text("FROM py\nARG RUFF_VERSION=0.14.0\n", encoding="utf-8")
        cf_other.write_text("FROM alpine\nARG UV_VERSION=0.5.0\n", encoding="utf-8")

        found = discover_arg_containerfiles("RUFF_VERSION", root=tmp_path)
        assert found == [cf2, cf1]

        dry_changed = update_arg_version(
            found, "RUFF_VERSION", "0.15.2", v_prefix=False, dry_run=True
        )
        assert dry_changed == [cf2, cf1]
        assert "0.14.0" in cf1.read_text(encoding="utf-8")

        changed = update_arg_version(
            found, "RUFF_VERSION", "0.15.2", v_prefix=False, dry_run=False
        )
        assert changed == [cf2, cf1]
        assert "ARG RUFF_VERSION=0.15.2\n" in cf1.read_text(encoding="utf-8")
        assert "ARG RUFF_VERSION=0.15.2\n" in cf2.read_text(encoding="utf-8")
        assert "ARG UV_VERSION=0.5.0\n" in cf_other.read_text(encoding="utf-8")

    def test_update_arg_version_with_v_prefix(self, tmp_path: Path) -> None:
        cf = tmp_path / "Containerfile"
        cf.write_text("ARG ICON_VERSION=v0.50.0\n", encoding="utf-8")
        changed = update_arg_version(
            [cf], "ICON_VERSION", "0.51.0", v_prefix=True, dry_run=False
        )
        assert changed == [cf]
        assert cf.read_text(encoding="utf-8") == "ARG ICON_VERSION=v0.51.0\n"

    def test_update_version_pattern_replace(self, tmp_path: Path) -> None:
        cf = tmp_path / "Containerfile"
        cf.write_text('RUN pip install "jupyterhub<5.4.0"\n', encoding="utf-8")
        changed = update_version(
            cf,
            "5.5.0",
            r"jupyterhub<\d+\.\d+\.0",
            "jupyterhub<{version}",
        )
        assert changed is True
        assert cf.read_text(encoding="utf-8") == 'RUN pip install "jupyterhub<5.5.0"\n'


class TestBranchPrefixAndOpenPr:
    def test_branch_prefixes(self) -> None:
        assert (
            _branch_prefix("github", "legendu-net/icon") == "legendu-net_icon_version"
        )
        assert _branch_prefix("pypi", "mdformat-gfm") == "pypi_mdformat_gfm_version"
        assert _branch_prefix("go", "go") == "go_version"
        assert (
            _branch_prefix("github", "a/b", name="custom-tool") == "custom-tool_version"
        )
        with pytest.raises(ValueError, match="must not be empty"):
            _branch_prefix("github", "a/b", name="///")

    def test_has_open_pr_passes_token(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("GITHUB_REPOSITORY", "legendu-net/podman")
        mock_repo = MagicMock()
        mock_repo.get_pull_requests.return_value = [
            {"head": {"ref": "pypi_ruff_version_20261204"}}
        ]
        with patch(
            "github_rest_api.scripts.container.update_version_containerfile.Repository",
            return_value=mock_repo,
        ) as repo_cls:
            assert has_open_pr("pypi_ruff_version", token="tok") is True
            assert has_open_pr("go_version", token="tok") is False

        repo_cls.assert_called_with(token="tok", repo="legendu-net/podman")


class TestBatchConfigAndCli:
    def test_config_dry_run_skips_pr_check_when_env_unset(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
        (tmp_path / "lint").mkdir()
        (tmp_path / "lint" / "Containerfile").write_text(
            "ARG RUFF_VERSION=0.14.0\nARG GO_VERSION=1.26.0\n",
            encoding="utf-8",
        )
        cfg = tmp_path / "versions.yaml"
        cfg.write_text(
            """tools:
  - pypi: ruff
    arg: RUFF_VERSION
  - go: stable
    arg: GO_VERSION
""",
            encoding="utf-8",
        )

        def fake_parse(
            repo: str = "",
            *,
            source: str = "github",
            package: str = "",
            token: str = "",
        ) -> str:
            if source == "pypi":
                return "0.15.0"
            if source == "go":
                return "1.26.0"
            raise AssertionError(f"Unexpected source {source}")

        with patch(
            "github_rest_api.scripts.container.update_version_containerfile.parse_latest_version",
            side_effect=fake_parse,
        ):
            rc = main(["--config", str(cfg), "--dry-run"])

        assert rc == 0
        out = capsys.readouterr().out
        assert "[dry-run] Would update pypi:ruff to 0.15.0" in out
        assert "No changes for go (1.26.0)." in out
        assert "0.14.0" in (tmp_path / "lint" / "Containerfile").read_text(
            encoding="utf-8"
        )

    def test_real_dulwich_batch_branches_are_isolated_and_clean(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        base_sha = _init_git_repo(tmp_path, detached=False)
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("GITHUB_REPOSITORY", "legendu-net/podman")
        cfg = tmp_path / "versions.yaml"
        cfg.write_text(
            """tools:
  - pypi: ruff
    arg: RUFF_VERSION
  - go: stable
    arg: GO_VERSION
""",
            encoding="utf-8",
        )
        today = datetime.date.today().strftime("%Y%m%d")
        ruff_branch = f"pypi_ruff_version_{today}"
        go_branch = f"go_version_{today}"

        def fake_parse(
            repo: str = "",
            *,
            source: str = "github",
            package: str = "",
            token: str = "",
        ) -> str:
            return "0.15.0" if source == "pypi" else "1.27.4"

        with (
            patch(
                "github_rest_api.scripts.container.update_version_containerfile._fetch_open_pr_heads",
                return_value=[],
            ),
            patch(
                "github_rest_api.scripts.container.update_version_containerfile.parse_latest_version",
                side_effect=fake_parse,
            ),
            patch(
                "github_rest_api.scripts.container.update_version_containerfile.porcelain.push"
            ) as mock_push,
        ):
            rc = main(["--config", str(cfg), "--token", "tok"])

        assert rc == 0
        assert mock_push.call_count == 2
        with Repo(str(tmp_path)) as repo:
            assert repo.head() == base_sha
            ruff_commit = repo[repo.refs[Ref(f"refs/heads/{ruff_branch}".encode())]]
            go_commit = repo[repo.refs[Ref(f"refs/heads/{go_branch}".encode())]]
            assert isinstance(ruff_commit, Commit)
            assert isinstance(go_commit, Commit)
            assert ruff_commit.parents == [base_sha]
            assert go_commit.parents == [base_sha]
            # Neither branch should contain untracked_temp.txt or the other tool's bump
            ruff_tree = repo[ruff_commit.tree]
            assert isinstance(ruff_tree, Tree)
            assert b"untracked_temp.txt" not in ruff_tree

    def test_real_dulwich_detached_head_and_dirty_error_recovery(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        base_sha = _init_git_repo(tmp_path, detached=True)
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("GITHUB_REPOSITORY", "legendu-net/podman")
        cfg = tmp_path / "versions.yaml"
        cfg.write_text(
            """tools:
  - pypi: ruff
    arg: RUFF_VERSION
  - go: stable
    arg: GO_VERSION
""",
            encoding="utf-8",
        )
        today = datetime.date.today().strftime("%Y%m%d")
        go_branch = f"go_version_{today}"

        def fake_parse(
            repo: str = "",
            *,
            source: str = "github",
            package: str = "",
            token: str = "",
        ) -> str:
            return "0.15.0" if source == "pypi" else "1.27.4"

        def fail_first_push(*args: object, **kwargs: object) -> None:
            if kwargs.get("refspecs") == f"refs/heads/pypi_ruff_version_{today}":
                raise RuntimeError("push failed after file edit and commit")

        with (
            patch(
                "github_rest_api.scripts.container.update_version_containerfile._fetch_open_pr_heads",
                return_value=[],
            ),
            patch(
                "github_rest_api.scripts.container.update_version_containerfile.parse_latest_version",
                side_effect=fake_parse,
            ),
            patch(
                "github_rest_api.scripts.container.update_version_containerfile.porcelain.push",
                side_effect=fail_first_push,
            ),
        ):
            rc = main(["--config", str(cfg), "--token", "tok"])

        # First tool failed during push, but repo cleanly reset/restored to detached base_sha
        # so the second tool succeeded cleanly on its own branch off base_sha.
        assert rc == 1
        with Repo(str(tmp_path)) as repo:
            assert repo.head() == base_sha
            go_commit = repo[repo.refs[Ref(f"refs/heads/{go_branch}".encode())]]
            assert isinstance(go_commit, Commit)
            assert go_commit.parents == [base_sha]
        assert (tmp_path / "lint" / "Containerfile").read_text(
            encoding="utf-8"
        ) == "ARG RUFF_VERSION=0.14.0\nARG GO_VERSION=1.26.0\n"

    def test_backward_compatible_single_tool_cli(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("GITHUB_REPOSITORY", "legendu-net/podman")
        cf = tmp_path / "Containerfile"
        cf.write_text('RUN pip install "jupyterhub<5.4.0"\n', encoding="utf-8")

        with (
            patch(
                "github_rest_api.scripts.container.update_version_containerfile.has_open_pr",
                return_value=False,
            ),
            patch(
                "github_rest_api.scripts.container.update_version_containerfile.parse_latest_version",
                return_value="5.4.3",
            ),
            patch(
                "github_rest_api.scripts.container.update_version_containerfile.checkout_branch",
                return_value="jupyterhub_jupyterhub_version_20261204",
            ),
            patch(
                "github_rest_api.scripts.container.update_version_containerfile.push_changes"
            ) as mock_push,
        ):
            rc = main(
                [
                    "--containerfile",
                    str(cf),
                    "--token",
                    "tok",
                    "--repo",
                    "jupyterhub/jupyterhub",
                    "--pattern",
                    r"jupyterhub<\d+\.\d+\.0",
                    "--replace",
                    "jupyterhub<{version}",
                    "--next-minor-or-strip-patch",
                    "3",
                ]
            )

        assert rc == 0
        mock_push.assert_called_once()
        assert cf.read_text(encoding="utf-8") == 'RUN pip install "jupyterhub<5.5.0"\n'


def _init_grouped_git_repo(root: Path) -> bytes:
    """Initialize a Dulwich repo with multiple Containerfiles for group tests."""
    repo = porcelain.init(str(root))
    try:
        (root / "lint").mkdir(exist_ok=True)
        (root / "jlab").mkdir(exist_ok=True)
        cf_lint = root / "lint" / "Containerfile"
        cf_jlab = root / "jlab" / "Containerfile"
        cf_lint.write_text(
            "ARG RUFF_VERSION=0.14.0\nARG PYRIGHT_VERSION=1.1.390\nARG GO_VERSION=1.26.0\n",
            encoding="utf-8",
        )
        cf_jlab.write_text(
            "ARG RUFF_VERSION=0.14.0\nARG UV_VERSION=0.5.0\n",
            encoding="utf-8",
        )
        (root / "untracked_temp.txt").write_text("do not stage me", encoding="utf-8")
        porcelain.add(repo=repo, paths=[str(cf_lint), str(cf_jlab)])
        return porcelain.commit(
            repo=repo,
            message=b"initial commit",
            author=b"Test <test@example.com>",
            committer=b"Test <test@example.com>",
        )
    finally:
        repo.close()


class TestGroupedConfigUpdates:
    def test_group_multiple_changed_creates_single_branch_and_commit(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        base_sha = _init_grouped_git_repo(tmp_path)
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("GITHUB_REPOSITORY", "legendu-net/podman")
        cfg = tmp_path / "versions.yaml"
        cfg.write_text(
            """tools:
  - pypi: ruff
    arg: RUFF_VERSION
    group: python-lint
  - pypi: pyright
    arg: PYRIGHT_VERSION
    group: python-lint
  - go: stable
    arg: GO_VERSION
""",
            encoding="utf-8",
        )
        today = datetime.date.today().strftime("%Y%m%d")
        group_branch = f"python-lint_version_{today}"
        go_branch = f"go_version_{today}"

        def fake_parse(
            repo: str = "",
            *,
            source: str = "github",
            package: str = "",
            token: str = "",
        ) -> str:
            if source == "pypi" and package == "ruff":
                return "0.15.0"
            if source == "pypi" and package == "pyright":
                return "1.1.400"
            if source == "go":
                return "1.27.4"
            raise AssertionError(f"Unexpected call: {source=} {package=} {repo=}")

        with (
            patch(
                "github_rest_api.scripts.container.update_version_containerfile._fetch_open_pr_heads",
                return_value=[],
            ),
            patch(
                "github_rest_api.scripts.container.update_version_containerfile.parse_latest_version",
                side_effect=fake_parse,
            ),
            patch(
                "github_rest_api.scripts.container.update_version_containerfile.porcelain.push"
            ) as mock_push,
        ):
            rc = main(["--config", str(cfg), "--token", "tok"])

        assert rc == 0
        assert mock_push.call_count == 2
        pushed_refs = [call.kwargs["refspecs"] for call in mock_push.call_args_list]
        assert pushed_refs == [f"refs/heads/{group_branch}", f"refs/heads/{go_branch}"]

        with Repo(str(tmp_path)) as repo:
            assert repo.head() == base_sha
            group_commit = repo[repo.refs[Ref(f"refs/heads/{group_branch}".encode())]]
            go_commit = repo[repo.refs[Ref(f"refs/heads/{go_branch}".encode())]]
            assert isinstance(group_commit, Commit)
            assert isinstance(go_commit, Commit)
            assert group_commit.parents == [base_sha]
            assert go_commit.parents == [base_sha]
            assert group_commit.message.decode("utf-8") == (
                "update versions of python-lint\n\n"
                "- pypi:ruff: 0.15.0\n"
                "- pypi:pyright: 1.1.400"
            )
            group_tree = repo[group_commit.tree]
            assert isinstance(group_tree, Tree)
            assert b"untracked_temp.txt" not in group_tree
            lint_tree = repo[group_tree[b"lint"][1]]
            jlab_tree = repo[group_tree[b"jlab"][1]]
            assert isinstance(lint_tree, Tree)
            assert isinstance(jlab_tree, Tree)
            lint_content = repo[lint_tree[b"Containerfile"][1]].as_raw_string().decode()
            jlab_content = repo[jlab_tree[b"Containerfile"][1]].as_raw_string().decode()
            assert "ARG RUFF_VERSION=0.15.0\n" in lint_content
            assert "ARG PYRIGHT_VERSION=1.1.400\n" in lint_content
            assert "ARG GO_VERSION=1.26.0\n" in lint_content
            assert "ARG RUFF_VERSION=0.15.0\n" in jlab_content

    def test_group_subset_changed_uses_single_tool_commit_message(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        base_sha = _init_grouped_git_repo(tmp_path)
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("GITHUB_REPOSITORY", "legendu-net/podman")
        cfg = tmp_path / "versions.yaml"
        cfg.write_text(
            """tools:
  - pypi: ruff
    arg: RUFF_VERSION
    group: python-lint
  - pypi: pyright
    arg: PYRIGHT_VERSION
    group: python-lint
""",
            encoding="utf-8",
        )
        today = datetime.date.today().strftime("%Y%m%d")
        group_branch = f"python-lint_version_{today}"

        def fake_parse(
            repo: str = "",
            *,
            source: str = "github",
            package: str = "",
            token: str = "",
        ) -> str:
            return "0.15.0" if package == "ruff" else "1.1.390"

        with (
            patch(
                "github_rest_api.scripts.container.update_version_containerfile._fetch_open_pr_heads",
                return_value=[],
            ),
            patch(
                "github_rest_api.scripts.container.update_version_containerfile.parse_latest_version",
                side_effect=fake_parse,
            ),
            patch(
                "github_rest_api.scripts.container.update_version_containerfile.porcelain.push"
            ) as mock_push,
        ):
            rc = main(["--config", str(cfg), "--token", "tok"])

        assert rc == 0
        mock_push.assert_called_once()
        with Repo(str(tmp_path)) as repo:
            assert repo.head() == base_sha
            group_commit = repo[repo.refs[Ref(f"refs/heads/{group_branch}".encode())]]
            assert isinstance(group_commit, Commit)
            assert group_commit.message.decode("utf-8") == "update version of pypi:ruff"

    def test_group_none_changed_creates_no_branch(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        base_sha = _init_grouped_git_repo(tmp_path)
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("GITHUB_REPOSITORY", "legendu-net/podman")
        cfg = tmp_path / "versions.yaml"
        cfg.write_text(
            """tools:
  - pypi: ruff
    arg: RUFF_VERSION
    group: python-lint
  - pypi: pyright
    arg: PYRIGHT_VERSION
    group: python-lint
""",
            encoding="utf-8",
        )

        def fake_parse(
            repo: str = "",
            *,
            source: str = "github",
            package: str = "",
            token: str = "",
        ) -> str:
            return "0.14.0" if package == "ruff" else "1.1.390"

        with (
            patch(
                "github_rest_api.scripts.container.update_version_containerfile._fetch_open_pr_heads",
                return_value=[],
            ),
            patch(
                "github_rest_api.scripts.container.update_version_containerfile.parse_latest_version",
                side_effect=fake_parse,
            ),
            patch(
                "github_rest_api.scripts.container.update_version_containerfile.porcelain.push"
            ) as mock_push,
        ):
            rc = main(["--config", str(cfg), "--token", "tok"])

        assert rc == 0
        mock_push.assert_not_called()
        out = capsys.readouterr().out
        assert "No changes for group python-lint." in out
        today = datetime.date.today().strftime("%Y%m%d")
        with Repo(str(tmp_path)) as repo:
            assert repo.head() == base_sha
            assert (
                Ref(f"refs/heads/python-lint_version_{today}".encode()) not in repo.refs
            )

    def test_group_open_pr_skips_entire_group(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _init_grouped_git_repo(tmp_path)
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("GITHUB_REPOSITORY", "legendu-net/podman")
        cfg = tmp_path / "versions.yaml"
        cfg.write_text(
            """tools:
  - pypi: ruff
    arg: RUFF_VERSION
    group: python-lint
  - pypi: pyright
    arg: PYRIGHT_VERSION
    group: python-lint
  - go: stable
    arg: GO_VERSION
""",
            encoding="utf-8",
        )

        with (
            patch(
                "github_rest_api.scripts.container.update_version_containerfile._fetch_open_pr_heads",
                return_value=["python-lint_version_20261201"],
            ),
            patch(
                "github_rest_api.scripts.container.update_version_containerfile.parse_latest_version",
                return_value="1.27.4",
            ) as mock_parse,
            patch(
                "github_rest_api.scripts.container.update_version_containerfile.porcelain.push"
            ) as mock_push,
        ):
            rc = main(["--config", str(cfg), "--token", "tok"])

        assert rc == 0
        # Only ungrouped `go` was fetched and pushed; the entire group was skipped.
        mock_parse.assert_called_once()
        mock_push.assert_called_once()
        out = capsys.readouterr().out
        assert "Open PR already exists for python-lint_version; skipping." in out

    def test_group_dry_run_logs_without_modifying_files_or_branches(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        base_sha = _init_grouped_git_repo(tmp_path)
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
        cfg = tmp_path / "versions.yaml"
        cfg.write_text(
            """tools:
  - pypi: ruff
    arg: RUFF_VERSION
    group: python-lint
  - pypi: pyright
    arg: PYRIGHT_VERSION
    group: python-lint
""",
            encoding="utf-8",
        )

        def fake_parse(
            repo: str = "",
            *,
            source: str = "github",
            package: str = "",
            token: str = "",
        ) -> str:
            return "0.15.0" if package == "ruff" else "1.1.400"

        with patch(
            "github_rest_api.scripts.container.update_version_containerfile.parse_latest_version",
            side_effect=fake_parse,
        ):
            rc = main(["--config", str(cfg), "--dry-run"])

        assert rc == 0
        out = capsys.readouterr().out
        assert "[dry-run] [group:python-lint] Would update pypi:ruff to 0.15.0" in out
        assert (
            "[dry-run] [group:python-lint] Would update pypi:pyright to 1.1.400" in out
        )
        assert "ARG RUFF_VERSION=0.14.0\n" in (
            tmp_path / "lint" / "Containerfile"
        ).read_text(encoding="utf-8")
        today = datetime.date.today().strftime("%Y%m%d")
        with Repo(str(tmp_path)) as repo:
            assert repo.head() == base_sha
            assert (
                Ref(f"refs/heads/python-lint_version_{today}".encode()) not in repo.refs
            )

    def test_group_aborts_atomically_on_single_tool_failure_and_others_succeed(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        base_sha = _init_grouped_git_repo(tmp_path)
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("GITHUB_REPOSITORY", "legendu-net/podman")
        cfg = tmp_path / "versions.yaml"
        cfg.write_text(
            """tools:
  - pypi: ruff
    arg: RUFF_VERSION
    group: broken-group
  - pypi: missing-tool
    arg: MISSING_ARG_VERSION
    group: broken-group
  - go: stable
    arg: GO_VERSION
  - pypi: uv
    arg: UV_VERSION
    group: uv-group
""",
            encoding="utf-8",
        )
        today = datetime.date.today().strftime("%Y%m%d")
        broken_branch = f"broken-group_version_{today}"
        go_branch = f"go_version_{today}"
        uv_branch = f"uv-group_version_{today}"

        def fake_parse(
            repo: str = "",
            *,
            source: str = "github",
            package: str = "",
            token: str = "",
        ) -> str:
            if source == "pypi" and package == "ruff":
                return "0.15.0"
            if source == "pypi" and package == "missing-tool":
                return "2.0.0"
            if source == "pypi" and package == "uv":
                return "0.6.0"
            if source == "go":
                return "1.27.4"
            raise AssertionError(f"Unexpected call: {source=} {package=}")

        with (
            patch(
                "github_rest_api.scripts.container.update_version_containerfile._fetch_open_pr_heads",
                return_value=[],
            ),
            patch(
                "github_rest_api.scripts.container.update_version_containerfile.parse_latest_version",
                side_effect=fake_parse,
            ),
            patch(
                "github_rest_api.scripts.container.update_version_containerfile.porcelain.push"
            ) as mock_push,
        ):
            rc = main(["--config", str(cfg), "--token", "tok"])

        assert rc == 1
        err = capsys.readouterr().err
        assert (
            "Error processing group 'broken-group': tool entry #1 (pypi:missing-tool)"
            in err
        )
        pushed_refs = [call.kwargs["refspecs"] for call in mock_push.call_args_list]
        assert pushed_refs == [f"refs/heads/{go_branch}", f"refs/heads/{uv_branch}"]
        with Repo(str(tmp_path)) as repo:
            assert repo.head() == base_sha
            assert Ref(f"refs/heads/{broken_branch}".encode()) not in repo.refs
            assert Ref(f"refs/heads/{go_branch}".encode()) in repo.refs
            assert Ref(f"refs/heads/{uv_branch}".encode()) in repo.refs

    def test_invalid_group_value_reports_error_and_continues(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _init_grouped_git_repo(tmp_path)
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
        cfg = tmp_path / "versions.yaml"
        cfg.write_text(
            """tools:
  - pypi: ruff
    arg: RUFF_VERSION
    group: ""
  - pypi: pyright
    arg: PYRIGHT_VERSION
    group: 123
  - go: stable
    arg: GO_VERSION
""",
            encoding="utf-8",
        )

        with patch(
            "github_rest_api.scripts.container.update_version_containerfile.parse_latest_version",
            return_value="1.27.4",
        ):
            rc = main(["--config", str(cfg), "--dry-run"])

        assert rc == 1
        captured = capsys.readouterr()
        assert "Tool entry 'group' must be a non-empty string." in captured.err
        assert "[dry-run] Would update go to 1.27.4" in captured.out

    def test_group_non_contiguous_members_preserve_config_order(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        base_sha = _init_grouped_git_repo(tmp_path)
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("GITHUB_REPOSITORY", "legendu-net/podman")
        cfg = tmp_path / "versions.yaml"
        cfg.write_text(
            """tools:
  - pypi: ruff
    arg: RUFF_VERSION
    group: python-lint
  - go: stable
    arg: GO_VERSION
  - pypi: pyright
    arg: PYRIGHT_VERSION
    group: python-lint
""",
            encoding="utf-8",
        )
        today = datetime.date.today().strftime("%Y%m%d")
        group_branch = f"python-lint_version_{today}"
        go_branch = f"go_version_{today}"

        def fake_parse(
            repo: str = "",
            *,
            source: str = "github",
            package: str = "",
            token: str = "",
        ) -> str:
            if source == "pypi" and package == "ruff":
                return "0.15.0"
            if source == "pypi" and package == "pyright":
                return "1.1.400"
            if source == "go":
                return "1.27.4"
            raise AssertionError(f"Unexpected call: {source=} {package=}")

        with (
            patch(
                "github_rest_api.scripts.container.update_version_containerfile._fetch_open_pr_heads",
                return_value=[],
            ),
            patch(
                "github_rest_api.scripts.container.update_version_containerfile.parse_latest_version",
                side_effect=fake_parse,
            ),
            patch(
                "github_rest_api.scripts.container.update_version_containerfile.porcelain.push"
            ) as mock_push,
        ):
            rc = main(["--config", str(cfg), "--token", "tok"])

        assert rc == 0
        pushed_refs = [call.kwargs["refspecs"] for call in mock_push.call_args_list]
        assert pushed_refs == [f"refs/heads/{group_branch}", f"refs/heads/{go_branch}"]
        with Repo(str(tmp_path)) as repo:
            assert repo.head() == base_sha
            group_commit = repo[repo.refs[Ref(f"refs/heads/{group_branch}".encode())]]
            assert isinstance(group_commit, Commit)
            assert group_commit.message.decode("utf-8") == (
                "update versions of python-lint\n\n"
                "- pypi:ruff: 0.15.0\n"
                "- pypi:pyright: 1.1.400"
            )
