"""The result of a test job is published on GitHub once per job."""

import asyncio
import datetime
from collections.abc import AsyncIterator
from types import SimpleNamespace as NS
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pytest_mock import MockerFixture

from runboat import github, k8s
from runboat.controller import Controller
from runboat.github import GitHubStatusState

Event = tuple[str | None, Any]

OK = "✅ Tests pasaron."
KO = "❌ Tests fallaron."
PENDING = GitHubStatusState.pending
SUCCESS = GitHubStatusState.success
FAILURE = GitHubStatusState.failure


def _job(
    uid: str, state: str, *, event: str | None = "MODIFIED", deleting: bool = False
) -> Event:
    return event, NS(
        metadata=NS(
            name="build-a-test",
            uid=uid,
            resource_version="1",
            labels={"runboat/build": "build-a", "runboat/job-kind": "test"},
            deletion_timestamp=datetime.datetime.now() if deleting else None,
        ),
        status=NS(
            active=1 if state == "running" else None,
            succeeded=1 if state == "succeeded" else None,
            failed=1 if state == "failed" else None,
        ),
    )


def _run(uid: str, result: str) -> list[Event]:
    """Events of a complete run, as sent by Kubernetes."""
    return [
        _job(uid, "created", event="ADDED"),
        _job(uid, "running"),
        _job(uid, "finishing"),
        _job(uid, result),
    ]


def _killed(uid: str, state: str) -> list[Event]:
    """Events sent by Kubernetes when kill_job deletes a job in that state."""
    return [
        _job(uid, state, deleting=True),
        _job(uid, state, event="DELETED", deleting=True),
    ]


class Cluster:
    """A deployment, the job events to watch, and what is published on GitHub."""

    def __init__(self, mocker: MockerFixture) -> None:
        self.annotations = {
            "runboat/repo": "bmya/odoo-bmya",
            "runboat/target-branch": "19.0",
            "runboat/pr": "146",
            "runboat/git-commit": "0d35a10f161b410f2baa3d416a338d191b6dabc0",
            "runboat/init-status": "succeeded",
        }
        self.events: list[Event] = []
        self.notify_status: AsyncMock = mocker.patch.object(
            github, "notify_status", new=AsyncMock()
        )
        self.post_pr_comment: AsyncMock = mocker.patch.object(
            github, "post_pr_comment", new=AsyncMock()
        )
        mocker.patch.object(k8s, "read_deployment", new=self._read_deployment)
        mocker.patch.object(k8s, "patch_deployment", new=self._patch_deployment)
        mocker.patch.object(k8s, "watch_jobs", new=self._watch_jobs)

    async def _read_deployment(self, name: str) -> Any:
        return NS(
            metadata=NS(
                name=f"{name}-odoo",
                labels={"runboat/build": name},
                annotations=dict(self.annotations),
                creation_timestamp=datetime.datetime(2026, 12, 19),
                deletion_timestamp=None,
            ),
            spec=NS(replicas=1),
            status=NS(replicas=1, available_replicas=1),
        )

    async def _patch_deployment(
        self, name: str, ops: list[k8s.PatchOperation], not_found_ok: bool
    ) -> None:
        for op in ops:
            key = op["path"].removeprefix("/metadata/annotations/").replace("~1", "/")
            self.annotations[key] = str(op["value"])

    async def _watch_jobs(self) -> AsyncIterator[Event]:
        for event in self.events:
            yield event

    def watch(self, *events: Event) -> None:
        """Process the events in a new controller, as after a restart.

        Nothing is kept in memory from one call to the next.
        """
        self.events = list(events)
        asyncio.run(Controller().job_watcher())

    def published(self) -> tuple[list[GitHubStatusState], list[str]]:
        """What was published since the last call: commit statuses and comments."""
        states = [c.args[2] for c in self.notify_status.call_args_list]
        comments = [
            c.args[2].partition(" [")[0] for c in self.post_pr_comment.call_args_list
        ]
        self.notify_status.reset_mock()
        self.post_pr_comment.reset_mock()
        return states, comments


@pytest.fixture
def cluster(mocker: MockerFixture) -> Cluster:
    return Cluster(mocker)


@pytest.mark.parametrize(
    "result,state,comment", [("succeeded", SUCCESS, OK), ("failed", FAILURE, KO)]
)
def test_run(
    cluster: Cluster, result: str, state: GitHubStatusState, comment: str
) -> None:
    cluster.watch(*_run("uid1", result), _job("uid1", result))
    assert cluster.published() == ([PENDING, state], [comment])
    assert cluster.annotations["runboat/test-status"] == result


@pytest.mark.parametrize("result", ["succeeded", "failed"])
def test_restart_after_completion(cluster: Cluster, result: str) -> None:
    cluster.watch(*_run("uid1", result))
    cluster.published()
    cluster.watch(_job("uid1", result, event=None))
    assert cluster.published() == ([], [])


def test_restart_while_running(cluster: Cluster) -> None:
    cluster.watch(_job("uid1", "running"))
    cluster.published()
    cluster.watch(_job("uid1", "running", event=None))
    assert cluster.published() == ([], [])
    cluster.watch(_job("uid1", "succeeded", event=None))
    assert cluster.published() == ([SUCCESS], [OK])


@pytest.mark.parametrize("first", ["succeeded", "failed"])
@pytest.mark.parametrize(
    "second,state,comment", [("succeeded", SUCCESS, OK), ("failed", FAILURE, KO)]
)
def test_relaunch(
    cluster: Cluster, first: str, second: str, state: GitHubStatusState, comment: str
) -> None:
    cluster.watch(*_run("uid1", first))
    cluster.published()
    # The state of the first job must not come back.
    cluster.watch(*_killed("uid1", first), *_run("uid2", second)[:2])
    assert cluster.published() == ([PENDING], [])
    assert cluster.annotations["runboat/test-status"] == "running"
    # The result of the second one is published, even if it is the same.
    cluster.watch(_job("uid2", second))
    assert cluster.published() == ([state], [comment])


def test_relaunch_completed_while_controller_down(cluster: Cluster) -> None:
    cluster.watch(*_run("uid1", "succeeded"))
    cluster.published()
    cluster.watch(_job("uid2", "succeeded", event=None))
    assert cluster.published() == ([SUCCESS], [OK])


def test_relaunch_while_running(cluster: Cluster) -> None:
    cluster.watch(_job("uid1", "running"))
    cluster.published()
    # Killing the pod may also count as a failure of the first job.
    cluster.watch(
        *_killed("uid1", "running"),
        *_killed("uid1", "failed"),
        *_run("uid2", "succeeded"),
    )
    assert cluster.published() == ([PENDING, SUCCESS], [OK])


def test_result_published_before_uids_were_recorded(cluster: Cluster) -> None:
    cluster.annotations["runboat/test-status"] = "succeeded"
    cluster.watch(_job("uid1", "succeeded", event=None))
    assert cluster.published() == ([], [])
    cluster.watch(*_killed("uid1", "succeeded"), *_run("uid2", "succeeded"))
    assert cluster.published() == ([PENDING, SUCCESS], [OK])


def test_retry_when_github_is_unreachable(cluster: Cluster) -> None:
    cluster.watch(_job("uid1", "running"))
    cluster.notify_status.side_effect = ConnectionError
    with pytest.raises(ConnectionError):
        cluster.watch(_job("uid1", "succeeded"))
    cluster.notify_status.side_effect = None
    cluster.published()
    cluster.watch(_job("uid1", "succeeded", event=None))
    assert cluster.published() == ([SUCCESS], [OK])
