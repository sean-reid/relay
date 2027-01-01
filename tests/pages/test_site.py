"""The landing page in site/: what it links to exists, and it loads nothing from elsewhere."""

import json
import re
import struct
from html.parser import HTMLParser
from pathlib import Path

SITE = Path(__file__).resolve().parents[2] / "site"
LOADED = {"href": ("link",), "src": ("img", "script"), "srcset": ("source",)}


class Page(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.tags: list[tuple[str, dict[str, str]]] = []
        self.feed((SITE / "index.html").read_text())

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append((tag, {name: value or "" for name, value in attrs}))

    def values(self, name: str) -> list[str]:
        return [attrs[name] for _, attrs in self.tags if name in attrs]


def test_every_local_link_and_file_exists() -> None:
    page = Page()
    ids = page.values("id")
    assert len(ids) == len(set(ids))
    local = [
        target
        for name in LOADED
        for target in page.values(name)
        if not target.startswith(("https://", "#"))
    ]
    assert len(local) > 5
    assert [target for target in local if not (SITE / target).is_file()] == []
    anchors = [target[1:] for target in page.values("href") if target.startswith("#")]
    assert set(anchors) <= set(ids)
    for target in re.findall(r"url\(([^)#]+)\)", (SITE / "style.css").read_text()):
        assert (SITE / target).is_file(), target


def test_nothing_is_loaded_from_another_host() -> None:
    for tag, attrs in Page().tags:
        for name, tags in LOADED.items():
            if tag in tags and name in attrs and attrs.get("rel") != "canonical":
                assert "//" not in attrs[name], attrs
    assert "//" not in re.sub(r"/\*.*?\*/", "", (SITE / "style.css").read_text())


def test_each_screenshot_is_described_and_declares_its_real_size() -> None:
    shots = [(tag, attrs) for tag, attrs in Page().tags if tag in ("img", "source")]
    assert len(shots) == 4
    for tag, attrs in shots:
        data = (SITE / attrs.get("src", attrs.get("srcset", ""))).read_bytes()
        assert struct.unpack(">II", data[16:24]) == (int(attrs["width"]), int(attrs["height"]))
        assert tag == "source" or attrs["alt"]


def test_every_command_block_gets_a_copy_button() -> None:
    page = (SITE / "index.html").read_text()
    assert page.count("<pre") == page.count('<pre tabindex="0"><code>') > 0
    assert len(re.findall(r'<div class="cmd[^"]*"><pre', page)) == page.count("<pre")
    assert ("script", {"src": "copy.js", "defer": ""}) in Page().tags


def unfold(shell: str) -> str:
    return re.sub(r"[ \t]*\\\n[ \t]*", " ", shell)


def test_the_page_installs_what_the_readme_installs_and_releases_bump_both() -> None:
    root = SITE.parent
    marked = r"<!-- x-release-please-start-version -->\n(.*?)<!-- x-release-please-end -->"
    (readme,) = re.findall(marked, (root / "README.md").read_text(), re.S)
    (page,) = re.findall(marked, (SITE / "index.html").read_text(), re.S)
    commands = page.split("<code>")[1].split("</code>")[0]
    assert unfold(commands) == unfold(readme.removeprefix("```sh\n").removesuffix("\n```\n"))
    config = json.loads((root / "release-please-config.json").read_text())
    assert {"README.md", "site/index.html"} <= set(config["packages"]["."]["extra-files"])


def test_the_share_image_is_published_with_the_site_at_its_declared_size() -> None:
    tags = [attrs for tag, attrs in Page().tags if tag == "meta"]
    shared = {attrs["property"]: attrs["content"] for attrs in tags if "property" in attrs}
    home = next(attrs["href"] for _, attrs in Page().tags if attrs.get("rel") == "canonical")
    assert shared["og:url"] == home
    assert shared["og:image"].startswith(home)
    data = (SITE / shared["og:image"].removeprefix(home)).read_bytes()
    size = (int(shared["og:image:width"]), int(shared["og:image:height"]))
    assert struct.unpack(">II", data[16:24]) == size == (1200, 630)
    assert shared["og:image:alt"]
    assert {"name": "twitter:card", "content": "summary_large_image"} in tags


def test_a_phone_sees_one_small_screenshot_and_the_others_are_hidden() -> None:
    page = Page()
    phone = [attrs for tag, attrs in page.tags if tag == "source"]
    assert [attrs["srcset"] for attrs in phone] == ["images/runs-phone.png"]
    assert phone[0]["media"] == "(max-width: 860px)"
    assert (SITE / phone[0]["srcset"]).stat().st_size < 200_000
    assert all(attrs["loading"] == "lazy" for tag, attrs in page.tags if tag == "img")
    css = (SITE / "style.css").read_text()
    narrow = css[css.index("@media (max-width: 860px)") : css.index("@media (max-width: 760px)")]
    assert ".shots figure + figure { display: none; }" in narrow
    assert ".shots a { pointer-events: none;" in narrow
    assert "width: 300px; max-width: 100%" in narrow
