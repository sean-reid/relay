"""One module fetched from the real module proxy. Opt in with RELAY_REAL_GOPROXY=1: it downloads
about 7 MB from proxy.golang.org."""

import os
from pathlib import Path

import pytest
from deps_go_box import ENV, LABELS, Box, goproxy
from sandbox_fixtures import leftovers, remove_leftovers

from relay_controller.deps import Dependencies
from relay_controller.deps_go import GO
from relay_controller.environments import Sandboxes

pytestmark = [
    pytest.mark.docker,
    pytest.mark.skipif(
        os.environ.get("RELAY_REAL_GOPROXY") != "1", reason="set RELAY_REAL_GOPROXY=1 to run"
    ),
]

FILES = {
    "go.mod": b"module example.test/real\n\ngo 1.27\n\nrequire golang.org/x/text v0.44.0\n",
    "go.sum": (
        b"golang.org/x/text v0.44.0 h1:YItdp/mQNGnsmrgpcdA5yQ3bnRxCfo/Tj/iByGW9GGo=\n"
        b"golang.org/x/text v0.44.0/go.mod h1:S4FR1waQ9LbjQTls97SyRjDaUUVkaM+cXwwuG/G+MwY=\n"
    ),
    "title.go": (
        b'package real\n\nimport (\n\t"golang.org/x/text/cases"\n\t"golang.org/x/text/language"\n)\n\n'
        b"func Title(s string) string { return cases.Title(language.English).String(s) }\n"
    ),
    "title_test.go": (
        b'package real\n\nimport "testing"\n\nfunc TestTitle(t *testing.T) {\n'
        b'\tif Title("hello world") != "Hello World" {\n\t\tt.Fatal("no")\n\t}\n}\n'
    ),
}


def test_a_module_from_the_real_proxy_is_fetched_checked_and_built_against(tmp_path: Path) -> None:
    before = set(leftovers())
    with goproxy(tmp_path, []) as unused:
        ready = Box(
            tmp_path, Dependencies(tmp_path / "cache", (GO,)), unused, Sandboxes(labels=LABELS)
        )
        with ready.prepare(FILES) as found:
            log = ready.run(found[ENV], "go test -count=1 ./... 2>&1", ready.tree(FILES))
    assert found[ENV].count == 1
    assert "ok  \texample.test/real" in log
    assert [item for item in leftovers() if item not in before] == []
    remove_leftovers()
