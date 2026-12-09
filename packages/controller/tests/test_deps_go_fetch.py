import hashlib
import io
import stat
import threading
import time
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from relay_controller import deps_go_fetch as fetch
from relay_controller.deps_go_fetch import RefusedError, UnreachableError, escape, hash1, mod_hash

MODULE, VERSION = "example.com/evil", "v1.0.0"
PREFIX = f"{MODULE}@{VERSION}/"
GO_MOD = b"module example.com/evil\n"
REGULAR = stat.S_IFREG | 0o644
CLEAN = [(PREFIX + "go.mod", GO_MOD, REGULAR), (PREFIX + "a.go", b"package a\n", REGULAR)]
# What `go mod download` reported as the hash of these two files and of that go.mod.
GO_REPORTED_ZIP = "h1:57EN3AimquKYG37kirJSRTBXQranLFWzHOxb9AKL+NE="
GO_REPORTED_MOD = "h1:O+fMD822zBOF7bcNbJO2VYZ7ANpWZiobh1eFU4nzh4k="


def archive(members: list[tuple[str, bytes, int]]) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for name, data, mode in members:
            info = zipfile.ZipInfo(name)
            info.external_attr = mode << 16
            z.writestr(info, data)
    return out.getvalue()


def sums(members: list[tuple[str, bytes, int]]) -> str:
    return hash1([(n, hashlib.sha256(d).hexdigest()) for n, d, _ in members])


Response = tuple[int, bytes, dict[str, str]]
Routes = dict[str, Response | list[Response]]


@contextmanager
def serving(routes: Routes) -> Iterator[tuple[str, list[str]]]:
    seen: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:
            seen.append(self.path)
            found = routes.get(self.path, (404, b"not found", {}))
            status, body, headers = found.pop(0) if isinstance(found, list) else found
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            for key, value in headers.items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=lambda: server.serve_forever(0.01), daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", seen
    finally:
        server.shutdown()
        server.server_close()


def serve_module(members: list[tuple[str, bytes, int]], routes: Routes | None = None) -> Routes:
    routes = {} if routes is None else routes
    base = f"/{escape(MODULE)}/@v/{VERSION}"
    routes[base + ".mod"] = (200, GO_MOD, {})
    routes[base + ".zip"] = (200, archive(members), {})
    return routes


@pytest.fixture(autouse=True)
def out(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(fetch, "OUT", str(tmp_path / "out"))
    monkeypatch.setattr(time, "sleep", lambda _: None)
    return tmp_path / "out"


def line(members: list[tuple[str, bytes, int]] = CLEAN, zipped: str | None = None) -> str:
    return f"{MODULE} {VERSION} {zipped or sums(members)} {mod_hash(GO_MOD)}"


def test_the_hash_of_an_archive_and_of_a_go_mod_is_the_one_go_reports(tmp_path: Path) -> None:
    path = tmp_path / "a.zip"
    path.write_bytes(archive(CLEAN))
    assert fetch.zip_hash(path, MODULE, VERSION) == GO_REPORTED_ZIP
    assert mod_hash(GO_MOD) == GO_REPORTED_MOD


def test_capitals_are_escaped_the_way_the_proxy_wants() -> None:
    assert escape("github.com/Azure/azure-sdk-for-go") == "github.com/!azure/azure-sdk-for-go"
    assert escape("v1.0.0-RC1") == "v1.0.0-!r!c1"


def test_a_list_is_fetched_checked_and_laid_out_the_way_go_reads_a_file_proxy(out: Path) -> None:
    with serving(serve_module(CLEAN)) as (base, seen):
        size = fetch.run([line()], base)
    folder = out / "example.com" / "evil" / "@v"
    assert sorted(p.name for p in folder.iterdir()) == ["v1.0.0.info", "v1.0.0.mod", "v1.0.0.zip"]
    assert (folder / "v1.0.0.mod").read_bytes() == GO_MOD
    assert size == len(GO_MOD) + len(archive(CLEAN))
    assert sorted(seen) == [
        f"/{MODULE}/@v/{VERSION}.mod",
        f"/{MODULE}/@v/{VERSION}.zip",
    ]


def test_a_module_with_only_a_go_mod_hash_downloads_no_archive(out: Path) -> None:
    only = f"{MODULE} {VERSION} - {mod_hash(GO_MOD)}"
    with serving(serve_module(CLEAN)) as (base, seen):
        fetch.run([only], base)
    assert not list(out.rglob("*.zip"))
    assert all(path.endswith(".mod") for path in seen)


def test_paths_with_capitals_are_requested_and_stored_escaped(out: Path) -> None:
    routes: Routes = {"/github.com/!azure/x/@v/v1.0.0.mod": (200, GO_MOD, {})}
    with serving(routes) as (base, seen):
        fetch.run([f"github.com/Azure/x v1.0.0 - {mod_hash(GO_MOD)}"], base)
    assert seen == ["/github.com/!azure/x/@v/v1.0.0.mod"]
    assert (out / "github.com" / "!azure" / "x" / "@v" / "v1.0.0.mod").is_file()


def test_an_archive_that_does_not_match_go_sum_is_refused_and_named() -> None:
    other = [*CLEAN, (PREFIX + "extra.go", b"package a\n", REGULAR)]
    with serving(serve_module(other)) as (base, _), pytest.raises(RefusedError) as caught:
        fetch.run([line(CLEAN)], base)
    assert f"{MODULE} {VERSION}: the archive does not match go.sum" in str(caught.value)


def test_a_go_mod_that_does_not_match_go_sum_is_refused_and_named() -> None:
    routes = serve_module(CLEAN)
    routes[f"/{MODULE}/@v/{VERSION}.mod"] = (200, b"module example.com/other\n", {})
    with (
        serving(routes) as (base, _),
        pytest.raises(RefusedError, match=r"the go\.mod does not match"),
    ):
        fetch.run([line()], base)


@pytest.mark.parametrize("status", [404, 410])
def test_a_module_the_proxy_does_not_have_is_named(status: int) -> None:
    routes: Routes = {f"/{MODULE}/@v/{VERSION}.mod": (status, b"", {})}
    with serving(routes) as (base, _), pytest.raises(RefusedError, match=f"{MODULE}.*is not on"):
        fetch.run([line()], base)


def test_a_server_that_fails_once_is_tried_again() -> None:
    routes = serve_module(CLEAN)
    path = f"/{MODULE}/@v/{VERSION}.mod"
    routes[path] = [(503, b"", {"Retry-After": "1"}), (200, GO_MOD, {})]
    with serving(routes) as (base, seen):
        fetch.run([line()], base)
    assert seen.count(path) == 2


def test_a_server_that_keeps_failing_is_an_outage_not_a_refusal() -> None:
    routes: Routes = {f"/{MODULE}/@v/{VERSION}.mod": (503, b"", {})}
    with serving(routes) as (base, seen), pytest.raises(UnreachableError, match="status 503"):
        fetch.run([line()], base)
    assert len(seen) == fetch.ATTEMPTS


def test_a_redirect_from_the_proxy_to_the_archive_store_is_followed() -> None:
    with serving(serve_module(CLEAN)) as (store, seen_store):
        routes = serve_module(CLEAN)
        location = store + f"/{MODULE}/@v/{VERSION}.zip"
        routes[f"/{MODULE}/@v/{VERSION}.zip"] = (302, b"", {"Location": location})
        with serving(routes) as (base, _):
            fetch.run([line()], base, store)
    assert seen_store == [f"/{MODULE}/@v/{VERSION}.zip"]


def test_a_redirect_to_any_other_host_is_refused() -> None:
    with serving(serve_module(CLEAN)) as (elsewhere, seen_elsewhere):
        routes = serve_module(CLEAN)
        location = elsewhere + f"/{MODULE}/@v/{VERSION}.zip"
        routes[f"/{MODULE}/@v/{VERSION}.zip"] = (302, b"", {"Location": location})
        with (
            serving(routes) as (base, _),
            pytest.raises(
                RefusedError, match=r"redirected to http://127\.0\.0\.1:\d+, which is not allowed"
            ),
        ):
            fetch.run([line()], base)
    assert seen_elsewhere == []


def test_a_second_redirect_from_the_archive_store_is_refused() -> None:
    routes = serve_module(CLEAN)
    with serving(routes) as (base, _):
        store = base
        routes[f"/{MODULE}/@v/{VERSION}.zip"] = (302, b"", {"Location": base + "/again"})
        routes["/again"] = (302, b"", {"Location": base + "/again"})
        with pytest.raises(RefusedError, match="redirected twice"):
            fetch.run([line()], base, store)


def test_a_redirect_from_the_store_back_to_the_proxy_is_refused_as_a_second_hop() -> None:
    routes = serve_module(CLEAN)
    with serving(routes) as (base, _):
        routes[f"/{MODULE}/@v/{VERSION}.zip"] = (302, b"", {"Location": base + "/x"})
        routes["/x"] = (302, b"", {"Location": base + f"/{MODULE}/@v/{VERSION}.zip"})
        with pytest.raises(RefusedError, match="redirected twice"):
            fetch.run([line()], base, base)


def test_an_archive_over_the_size_limit_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fetch, "MAX_ARCHIVE", 64)
    with serving(serve_module(CLEAN)) as (base, _), pytest.raises(RefusedError, match="is over"):
        fetch.run([line()], base)


HOSTILE = {
    "a path that climbs out": [*CLEAN, (PREFIX + "../../pwn", b"x", REGULAR)],
    "an absolute path": [*CLEAN, ("/etc/pwn", b"x", REGULAR)],
    "a backslash path": [*CLEAN, (PREFIX + "a\\..\\pwn", b"x", REGULAR)],
    "an empty element": [*CLEAN, (PREFIX + "a//b", b"x", REGULAR)],
    "another module's directory": [*CLEAN, ("example.com/other@v1.0.0/x.go", b"x", REGULAR)],
    "a symbolic link": [*CLEAN, (PREFIX + "link", b"/etc/passwd", stat.S_IFLNK | 0o777)],
    "a device": [*CLEAN, (PREFIX + "dev", b"", stat.S_IFCHR | 0o666)],
    "two names that differ in case": [*CLEAN, (PREFIX + "A.go", b"x", REGULAR)],
    "the same name twice": [*CLEAN, (PREFIX + "a.go", b"package a\n", REGULAR)],
}


@pytest.mark.filterwarnings("ignore:Duplicate name")
@pytest.mark.parametrize("name", HOSTILE)
def test_a_hostile_archive_is_refused_even_when_its_hash_is_the_one_in_go_sum(name: str) -> None:
    members = HOSTILE[name]
    with serving(serve_module(members)) as (base, _), pytest.raises(RefusedError, match=MODULE):
        fetch.run([line(members)], base)


def test_an_archive_that_unpacks_to_too_much_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fetch, "MAX_UNPACKED", 8)
    with (
        serving(serve_module(CLEAN)) as (base, _),
        pytest.raises(RefusedError, match="unpacks to more"),
    ):
        fetch.run([line()], base)


def test_a_file_that_is_not_a_zip_is_refused() -> None:
    routes = serve_module(CLEAN)
    routes[f"/{MODULE}/@v/{VERSION}.zip"] = (200, b"<html>captive portal</html>", {})
    with serving(routes) as (base, _), pytest.raises(RefusedError, match="not a zip archive"):
        fetch.run([line()], base)


def test_the_script_refuses_a_list_line_that_is_not_a_module_and_a_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    listing = tmp_path / "list"
    monkeypatch.setattr(fetch, "LIST", str(listing))
    for bad in (
        f"--help {VERSION} - {mod_hash(GO_MOD)}",
        f"{MODULE} {VERSION} - sha256:abc",
        f"{MODULE} latest - {mod_hash(GO_MOD)}",
        f"{MODULE} {VERSION} {mod_hash(GO_MOD)}",
    ):
        listing.write_text(bad + "\n", encoding="utf-8")
        assert fetch.main() == 3
        assert "relay-fetch: bad-list" in capsys.readouterr().out


def test_the_script_reports_a_refusal_and_an_outage_with_different_exit_codes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    listing = tmp_path / "list"
    listing.write_text(line() + "\n", encoding="utf-8")
    monkeypatch.setattr(fetch, "LIST", str(listing))
    with serving({}) as (base, _):
        monkeypatch.setenv("RELAY_GO_PROXY", base)
        assert fetch.main() == 3
    assert "relay-fetch: refused" in capsys.readouterr().out
    with serving({f"/{MODULE}/@v/{VERSION}.mod": (500, b"", {})}) as (base, _):
        monkeypatch.setenv("RELAY_GO_PROXY", base)
        assert fetch.main() == 4
    assert "relay-fetch: unreachable" in capsys.readouterr().out


def test_the_script_reports_the_module_count_and_bytes_it_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    listing = tmp_path / "list"
    listing.write_text(line() + "\n", encoding="utf-8")
    monkeypatch.setattr(fetch, "LIST", str(listing))
    with serving(serve_module(CLEAN)) as (base, _):
        monkeypatch.setenv("RELAY_GO_PROXY", base)
        assert fetch.main() == 0
    assert "relay-fetch: ok modules=1" in capsys.readouterr().out


def test_the_store_is_an_https_origin_and_a_redirect_to_it_over_http_is_refused() -> None:
    assert fetch.STORE.startswith("https://")
    with serving(serve_module(CLEAN)) as (elsewhere, seen):
        routes = serve_module(CLEAN)
        location = elsewhere + f"/{MODULE}/@v/{VERSION}.zip"
        routes[f"/{MODULE}/@v/{VERSION}.zip"] = (302, b"", {"Location": location})
        with serving(routes) as (base, _):
            store = "https://" + elsewhere.removeprefix("http://")
            with pytest.raises(RefusedError, match=r"redirected to http://127\.0\.0\.1:\d+"):
                fetch.run([line()], base, store)
    assert seen == []
