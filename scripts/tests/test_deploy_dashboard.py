import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

import deploy_dashboard as deploy
from deploy_dashboard import Action, InputError, Remote

CONFIG = b'{"apiUrl": "https://api.example.com"}\n'
STAMPED = 'const CACHE = "relay-shell-0123456789ab";\n'


def _outputs(**changes: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "api_url": "https://api.example.com",
        "auth_url": "https://relay.auth.eu-west-1.amazoncognito.com",
        "dashboard_client_id": "client123",
        "api_scopes": ["relay-api/runs:read", "relay-api/runs:write"],
        "dashboard_bucket": "relay-dashboard-abc",
        "dashboard_distribution_id": "E123",
    }
    values.update(changes)
    return {name: {"value": value, "type": "string"} for name, value in values.items()}


def _write(path: Path, data: dict[str, Any]) -> Path:
    path.write_text(json.dumps(data))
    return path


def _dist(root: Path, sw: str = STAMPED) -> Path:
    (root / "assets").mkdir(parents=True)
    (root / "index.html").write_text("<html></html>")
    (root / "sw.js").write_text(sw)
    (root / "manifest.webmanifest").write_text("{}")
    (root / "assets" / "index-AbC123.js").write_text("x")
    (root / "favicon.ico").write_bytes(b"\0")
    return root


def _remote(files: dict[str, bytes]) -> dict[str, Remote]:
    return {
        key: Remote(
            hashlib.md5(body).hexdigest(), deploy.cache_control(key), deploy.content_type(key)
        )
        for key, body in files.items()
    }


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("assets/index-AbC123.js", "public, max-age=31536000, immutable"),
        ("assets/fonts/a.woff2", "public, max-age=31536000, immutable"),
        ("index.html", "no-cache"),
        ("sw.js", "no-cache"),
        ("config.json", "no-cache"),
        ("manifest.webmanifest", "no-cache"),
        ("icons/icon.svg", "public, max-age=3600"),
        ("robots.txt", "public, max-age=3600"),
    ],
)
def test_cache_control_by_path(key: str, expected: str) -> None:
    assert deploy.cache_control(key) == expected


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("index.html", "text/html; charset=utf-8"),
        ("assets/a.js", "text/javascript; charset=utf-8"),
        ("assets/a.css", "text/css; charset=utf-8"),
        ("config.json", "application/json"),
        ("manifest.webmanifest", "application/manifest+json"),
        ("icons/icon.svg", "image/svg+xml"),
        ("icons/icon-192.png", "image/png"),
        ("favicon.ico", "image/x-icon"),
        ("assets/f.woff2", "font/woff2"),
        ("assets/a.js.map", "application/json"),
        ("robots.txt", "text/plain; charset=utf-8"),
        ("ICON.PNG", "image/png"),
    ],
)
def test_content_type_table(key: str, expected: str) -> None:
    assert deploy.content_type(key) == expected


def test_the_plan_puts_the_entry_files_last_in_order() -> None:
    names = ("index.html", "sw.js", "manifest.webmanifest", "b.png", "assets/a.js")
    keys = [a.key for a in deploy.plan(dict.fromkeys(names, b"x"), {}, CONFIG)]
    assert keys == [
        "assets/a.js",
        "b.png",
        "config.json",
        "manifest.webmanifest",
        "sw.js",
        "index.html",
    ]


def test_the_plan_skips_what_matches_and_puts_what_differs() -> None:
    files = {"index.html": b"new", "sw.js": b"same", "assets/a.js": b"a"}
    remote = _remote({**files, "config.json": CONFIG})
    remote["index.html"] = _remote({"index.html": b"old"})["index.html"]
    kinds = {a.key: a.kind for a in deploy.plan(files, remote, CONFIG)}
    assert kinds == {
        "assets/a.js": "skip",
        "config.json": "skip",
        "sw.js": "skip",
        "index.html": "put",
    }


def test_the_plan_puts_when_only_a_header_differs() -> None:
    files = {"sw.js": b"s"}
    remote = _remote({**files, "config.json": CONFIG})
    stale = Remote(remote["sw.js"].etag, "public, max-age=3600", remote["sw.js"].content_type)
    remote["sw.js"] = stale
    assert {a.key: a.kind for a in deploy.plan(files, remote, CONFIG)}["sw.js"] == "put"


def test_the_plan_deletes_what_is_not_built_after_the_uploads() -> None:
    remote = {"assets/old.js": Remote("e")}
    actions = deploy.plan({"index.html": b"i"}, remote, CONFIG)
    assert actions[-1] == Action("delete", "assets/old.js")
    assert all(a.kind == "put" for a in actions[:-1])


def test_the_plan_carries_the_headers() -> None:
    action = deploy.plan({"index.html": b"i"}, {}, CONFIG)[-1]
    assert (action.cache_control, action.content_type) == ("no-cache", "text/html; charset=utf-8")


def test_outputs_build_the_config(tmp_path: Path) -> None:
    values = deploy.read_outputs(_write(tmp_path / "o.json", _outputs()))
    assert json.loads(deploy.build_config(values)) == {
        "apiUrl": "https://api.example.com",
        "authUrl": "https://relay.auth.eu-west-1.amazoncognito.com",
        "clientId": "client123",
        "scopes": "openid email relay-api/runs:read relay-api/runs:write",
    }


def test_scopes_from_a_map_use_its_values() -> None:
    scopes = {"read": "relay-api/runs:read", "write": "relay-api/runs:write"}
    assert deploy.scope_string(scopes) == "openid email relay-api/runs:read relay-api/runs:write"


def test_a_trailing_slash_is_dropped_from_the_origins(tmp_path: Path) -> None:
    path = _write(tmp_path / "o.json", _outputs(api_url="https://api.example.com/"))
    config = json.loads(deploy.build_config(deploy.read_outputs(path)))
    assert config["apiUrl"] == "https://api.example.com"


def test_a_missing_output_is_named(tmp_path: Path) -> None:
    data = _outputs()
    del data["dashboard_bucket"]
    with pytest.raises(InputError, match="dashboard_bucket is missing"):
        deploy.read_outputs(_write(tmp_path / "o.json", data))


@pytest.mark.parametrize("name", ["api_url", "dashboard_client_id", "dashboard_distribution_id"])
@pytest.mark.parametrize("value", ["", 5, None, ["a"]])
def test_a_wrong_shape_is_named(tmp_path: Path, name: str, value: object) -> None:
    with pytest.raises(InputError, match=f"output {name} must be"):
        deploy.read_outputs(_write(tmp_path / "o.json", _outputs(**{name: value})))


@pytest.mark.parametrize("scopes", [[], "relay-api/runs:read", [1], {"a": 1}])
def test_bad_scopes_are_refused(scopes: object) -> None:
    with pytest.raises(InputError, match="api_scopes"):
        deploy.scope_string(scopes)


@pytest.mark.parametrize("name", ["api_url", "auth_url"])
@pytest.mark.parametrize(
    "url", ["http://api.example.com", "ftp://x.example.com", "api.example.com"]
)
def test_a_non_https_origin_is_refused(tmp_path: Path, name: str, url: str) -> None:
    values = deploy.read_outputs(_write(tmp_path / "o.json", _outputs(**{name: url})))
    with pytest.raises(InputError, match=f"output {name} must be an https URL"):
        deploy.build_config(values)


def test_a_loopback_http_origin_is_allowed(tmp_path: Path) -> None:
    path = _write(tmp_path / "o.json", _outputs(api_url="http://localhost:8080"))
    config = json.loads(deploy.build_config(deploy.read_outputs(path)))
    assert config["apiUrl"] == "http://localhost:8080"


def test_unreadable_outputs_are_refused(tmp_path: Path) -> None:
    (tmp_path / "o.json").write_text("not json")
    with pytest.raises(InputError, match="not readable JSON"):
        deploy.read_outputs(tmp_path / "o.json")
    with pytest.raises(InputError, match="not readable JSON"):
        deploy.read_outputs(tmp_path / "absent.json")


def test_a_built_dist_is_read(tmp_path: Path) -> None:
    files = deploy.read_dist(_dist(tmp_path / "dist"))
    assert sorted(files) == [
        "assets/index-AbC123.js",
        "favicon.ico",
        "index.html",
        "manifest.webmanifest",
        "sw.js",
    ]


def test_an_unstamped_service_worker_is_refused(tmp_path: Path) -> None:
    dist = _dist(tmp_path / "dist", 'const CACHE = "relay-shell-__BUILD_ID__";\n')
    with pytest.raises(InputError, match="no build stamp"):
        deploy.read_dist(dist)


@pytest.mark.parametrize("name", ["index.html", "sw.js", "manifest.webmanifest"])
def test_a_missing_entry_file_is_refused(tmp_path: Path, name: str) -> None:
    dist = _dist(tmp_path / "dist")
    (dist / name).unlink()
    with pytest.raises(InputError, match=name):
        deploy.read_dist(dist)


def test_an_unknown_extension_stops_before_anything_is_planned(tmp_path: Path) -> None:
    dist = _dist(tmp_path / "dist")
    (dist / "assets" / "font.otf").write_bytes(b"f")
    with pytest.raises(InputError, match=r"\.otf"):
        deploy.read_dist(dist)


def test_the_invalidation_request_shape() -> None:
    assert deploy.invalidation_args("E123", "ref-1") == {
        "DistributionId": "E123",
        "InvalidationBatch": {
            "Paths": {
                "Quantity": 5,
                "Items": ["/index.html", "/sw.js", "/config.json", "/manifest.webmanifest", "/"],
            },
            "CallerReference": "ref-1",
        },
    }


def test_bad_input_exits_2(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code = deploy.main(["--outputs", str(tmp_path / "absent.json"), "--dist", str(tmp_path)])
    assert code == 2
    assert "not readable JSON" in capsys.readouterr().err
