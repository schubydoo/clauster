"""Guards for the conftest hook that keeps pytest-xdist from retitling macOS workers.

TASK-634: each ``setproctitle`` call in an xdist worker is a LaunchServices name change on
macOS, which kept launchservicesd at 25% of a core for the whole CI pytest step. The hook
reaches into xdist's worker namespace, so these tests fail if a pytest-xdist upgrade moves
the seam it patches, instead of letting the load come back without a sign.
"""

from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest

from conftest import _no_title, quiet_xdist_worker_titles


def _worker_namespace(config: pytest.Config) -> dict:
    if not hasattr(config, "workerinput"):
        pytest.skip("runs only inside a pytest-xdist worker")
    interactor = next(
        p for p in config.pluginmanager.get_plugins() if type(p).__name__ == "WorkerInteractor"
    )
    return type(interactor).pytest_runtestloop.__globals__


def test_the_swap_silences_the_title_xdist_sets(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    namespace = _worker_namespace(request.config)
    titles: list[str] = []
    # setitem restores the worker's own setproctitle at teardown, so this test does not
    # change what the rest of this worker's tests see.
    monkeypatch.setitem(namespace, "setproctitle", titles.append)
    namespace["worker_title"]("before")  # positive control: the global is read per call
    assert titles == ["before"]

    assert quiet_xdist_worker_titles(request.config) is True
    namespace["worker_title"]("after")
    assert titles == ["before"]
    assert namespace["setproctitle"] is _no_title


@pytest.mark.skipif(sys.platform != "darwin", reason="the hook acts on macOS only")
def test_macos_workers_set_no_title(request: pytest.FixtureRequest) -> None:
    assert _worker_namespace(request.config)["setproctitle"] is _no_title


@pytest.mark.skipif(sys.platform == "darwin", reason="the hook acts on macOS only")
def test_other_platforms_keep_the_worker_title(request: pytest.FixtureRequest) -> None:
    assert _worker_namespace(request.config)["setproctitle"] is not _no_title


def test_no_worker_plugin_is_not_swapped() -> None:
    config = SimpleNamespace(pluginmanager=SimpleNamespace(get_plugins=lambda: [object()]))
    assert quiet_xdist_worker_titles(config) is False  # type: ignore[arg-type]
