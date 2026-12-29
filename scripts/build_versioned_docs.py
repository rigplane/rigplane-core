"""build_versioned_docs.py — build the versioned documentation site.

Every documentation version is a plain ``mkdocs build --strict`` of one source
tree into ``<out>/<version>/``. The source is the working tree (``.``) or a
git ref, exported with ``git archive`` and built in its own environment from
its own ``uv.lock``, so a released version renders its own docstrings with its
own toolchain. A throwaway overlay config (``INHERIT: mkdocs.yml``) sets the
version's ``site_url``, turns on Material's version selector
(``extra.version.provider: mike``) and turns on the site analytics
(``extra.analytics.provider: custom``), so no source tree needs versioning or
analytics settings in its own ``mkdocs.yml``. Every exported version gets this
checkout's analytics partial, so the whole published site shares one snippet
and a plain ``mkdocs build`` or ``mkdocs serve`` never loads it.
Use ``--api-ref`` to render tagged Python sources with working-tree Markdown.

The site root then gets ``versions.json`` (read by the version selector), a
redirect page for every page path of every version (the unversioned URL goes
to the default version, or to the first listed version that has the page),
a redirect tree for each retired archive's published page paths (removed
pages go to the default version's home for 2.11, while the curated 3.0
paths require matching public guides),
the default version's ``404.html``, a ``sitemap.xml`` index of the version
sitemaps, and the top-level non-Markdown files of this checkout's ``docs/``
(dotfiles excepted).

Usage (from the repository root; versions are listed newest first, which is
the selector's order):

    uv run python scripts/build_versioned_docs.py --out site --default 3.5 \\
        --version 3.5 3.5 . --api-ref v3.5.1 \\
        --retired 2.11 --retired 3.0

An exported version installs only its ``dev`` dependency group: mkdocstrings
reads the package source through ``PYTHONPATH``, so the project itself (and
the web UI build its install triggers) is never installed for it.
"""

from __future__ import annotations

import argparse
import html
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from mkdocs.config import load_config
from mkdocs.structure.files import get_files

REPO_ROOT = Path(__file__).resolve().parents[1]
OVERLAY_NAME = ".mkdocs-versioned.yml"
WORKING_TREE = "."
VERSION_SEGMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
RETIRED_REFS = {"2.11": "v2.11.1"}
# 3.0 also contained working documents. Restore only selected public links,
# without exporting that archive or silently redirecting to the home page.
RETIRED_GUIDES = {
    "3.0": {
        "",
        "guide/audio-recipes",
        "guide/cli",
        "guide/commands",
        "guide/configuration",
        "guide/connection",
        "guide/diagnostic-reports",
        "guide/ftx1-usb-setup",
        "guide/g7250-setup",
        "guide/hamlib-rigctld-provider",
        "guide/ic705-usb-setup",
        "guide/ic7300-usb-setup",
        "guide/ic7610-usb-setup",
        "guide/ic9700-usb-setup",
        "guide/installation",
        "guide/profiles",
        "guide/quickstart",
        "guide/radio-probe",
        "guide/remote-operation",
        "guide/rig-profiles",
        "guide/sdr-panadapter",
        "guide/tci-setup",
        "guide/troubleshooting",
        "guide/web-ui",
        "guide/wsjtx-setup",
        "opuslib-macos-fix",
        "release-notes/2026-beta-known-limitations",
        "whats-new",
    }
}
OVERRIDES = Path("docs/overrides")
# Files of the theme custom_dir that the overlay's settings rely on, installed
# into every exported version. Material includes
# partials/integrations/analytics/<provider>.html when extra.analytics.provider
# is set; main.html fills the version warning's `outdated` block and
# partials/javascripts/outdated.html replaces Material's own script for it
# (which throws on MkDocs' relative base_url), both used when extra.version is
# set.
OVERLAY_TEMPLATES = (
    OVERRIDES / "partials/integrations/analytics/custom.html",
    OVERRIDES / "main.html",
    OVERRIDES / "partials/javascripts/outdated.html",
)

REDIRECT_TEMPLATE = """\
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Redirecting</title>
<link rel="canonical" href="{canonical}">
<meta http-equiv="refresh" content="0; url={href}">
<script>location.replace({href_js} + location.search + location.hash);</script>
</head>
<body>
<p>This page has moved to <a href="{href}">{canonical}</a>.</p>
</body>
</html>
"""


@dataclass(frozen=True)
class DocsVersion:
    """One documentation version: URL segment, selector title, source."""

    id: str
    title: str
    source: str


def overlay_config(site_url: str, version_id: str, default_id: str) -> str:
    """Return the MkDocs overlay that versions one build of ``mkdocs.yml``."""
    return (
        "INHERIT: mkdocs.yml\n"
        f"site_url: {site_url}{version_id}/\n"
        "extra:\n"
        "  version:\n"
        "    provider: mike\n"
        f"    default: '{default_id}'\n"
        "  analytics:\n"
        "    provider: custom\n"
    )


def install_overlay_templates(repo: Path, source: Path) -> None:
    """Copy this checkout's overlay-dependent templates into an exported version.

    A released tag predates these files or carries an older copy of them; the
    overlay turns on the analytics provider and the version selector for every
    version, so each one needs the current files.
    """
    for template in OVERLAY_TEMPLATES:
        target = source / template
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(repo / template, target)


def page_dirs(version_root: Path) -> set[str]:
    """Return the page paths of one built version, ``""`` for its home page."""
    pages = set()
    for index in version_root.rglob("index.html"):
        rel = index.parent.relative_to(version_root).as_posix()
        pages.add("" if rel == "." else rel)
    return pages


def _url_path(*parts: str) -> str:
    return "/".join(part for part in parts if part) + "/"


def _redirect_page(href: str, canonical: str) -> str:
    return REDIRECT_TEMPLATE.format(
        href=html.escape(href),
        canonical=html.escape(canonical),
        href_js=json.dumps(href),
    )


def _sitemap_index(site_url: str, version_ids: Sequence[str]) -> str:
    entries = "".join(
        f"  <sitemap>\n    <loc>{site_url}{version_id}/sitemap.xml</loc>\n  </sitemap>\n"
        for version_id in version_ids
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"{entries}</sitemapindex>\n"
    )


def _validate_version_ids(live: Sequence[str], retired: Sequence[str]) -> None:
    ids = set()
    for version_id in (*live, *retired):
        if not VERSION_SEGMENT.fullmatch(version_id) or version_id.endswith("."):
            raise ValueError(f"invalid version segment: {version_id!r}")
        if version_id.casefold() in ids:
            raise ValueError(f"duplicate live or retired version: {version_id!r}")
        ids.add(version_id.casefold())


def assemble_root(
    out: Path,
    versions: Sequence[DocsVersion],
    default_id: str,
    site_url: str,
    static_dir: Path,
    retired: dict[str, set[str]] | None = None,
) -> None:
    """Write the site root and retired route redirects around the built versions."""
    retired = retired or {}
    ids = [version.id for version in versions]
    _validate_version_ids(ids, list(retired))
    if default_id not in ids:
        raise ValueError(f"default version {default_id!r} is not one of {ids}")

    pages = {version_id: page_dirs(out / version_id) for version_id in ids}
    for retired_id, paths in retired.items():
        if retired_id in RETIRED_GUIDES:
            missing = paths - pages[default_id]
            if missing:
                raise ValueError(
                    f"missing {default_id} targets for {retired_id}: {sorted(missing)}"
                )
    static_files = [
        path
        for path in sorted(static_dir.iterdir())
        if path.is_file() and path.suffix != ".md" and not path.name.startswith(".")
    ]
    root_names = {path.name.casefold() for path in (*static_files, *out.iterdir())} | {
        "404.html",
        "index.html",
        "sitemap.xml",
        "versions.json",
    }
    for retired_id in retired:
        if retired_id.casefold() in root_names:
            raise ValueError(
                f"retired version {retired_id!r} conflicts with a root path"
            )
    version_names = {version_id.casefold() for version_id in (*ids, *retired)}
    for version_id, version_pages in pages.items():
        for page in version_pages:
            if page.split("/")[0].casefold() in version_names:
                raise ValueError(
                    f"page {page!r} of version {version_id} would be shadowed "
                    "by a version directory"
                )

    base_path = urlsplit(site_url).path or "/"
    for page in sorted(set().union(*pages.values())):
        target = (
            default_id
            if page in pages[default_id]
            else next(version_id for version_id in ids if page in pages[version_id])
        )
        stub = out / page / "index.html" if page else out / "index.html"
        stub.parent.mkdir(parents=True, exist_ok=True)
        stub.write_text(
            _redirect_page(
                href=base_path + _url_path(target, page),
                canonical=site_url + _url_path(target, page),
            )
        )

    for retired_id, archive_pages in retired.items():
        for page in sorted(archive_pages):
            stub = out / retired_id / page / "index.html"
            target = page if page in pages[default_id] else ""
            stub.parent.mkdir(parents=True, exist_ok=True)
            stub.write_text(
                _redirect_page(
                    href=base_path + _url_path(default_id, target),
                    canonical=site_url + _url_path(default_id, target),
                )
            )

    shutil.copyfile(out / default_id / "404.html", out / "404.html")
    (out / "versions.json").write_text(
        json.dumps(
            [
                {"version": version.id, "title": version.title, "aliases": []}
                for version in versions
            ],
            indent=2,
        )
        + "\n"
    )
    (out / "sitemap.xml").write_text(_sitemap_index(site_url, ids))
    for path in static_files:
        shutil.copyfile(path, out / path.name)


def _site_url(repo: Path) -> str:
    match = re.search(
        r"^site_url:\s*(\S+)\s*$", (repo / "mkdocs.yml").read_text(), re.MULTILINE
    )
    if match is None:
        raise ValueError("mkdocs.yml has no site_url")
    return match.group(1).rstrip("/") + "/"


def _export(repo: Path, ref: str, dest: Path, *paths: str) -> None:
    archive = subprocess.run(
        ["git", "archive", "--format=tar", ref, "--", *paths],
        cwd=repo,
        check=True,
        stdout=subprocess.PIPE,
    ).stdout
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as tar:
        tar.extractall(dest, filter="data")


def _retired_pages(repo: Path, version_id: str, source: Path) -> set[str]:
    """Read the archive's MkDocs file inventory, including noindex pages."""
    if version_id in RETIRED_GUIDES:
        return RETIRED_GUIDES[version_id].copy()
    _export(repo, RETIRED_REFS[version_id], source)
    config = load_config(config_file=str(source / "mkdocs.yml"))
    return {
        page.dest_uri.removesuffix("/index.html") if "/" in page.dest_uri else ""
        for page in get_files(config).documentation_pages(
            inclusion=lambda level: level.is_included()
        )
    }


def _build_version(
    repo: Path,
    version: DocsVersion,
    default_id: str,
    site_url: str,
    out: Path,
    workdir: Path,
    api_source: Path | None = None,
) -> None:
    env = {key: value for key, value in os.environ.items() if key != "VIRTUAL_ENV"}
    if version.source == WORKING_TREE:
        source = repo
        mkdocs = [sys.executable, "-m", "mkdocs"]
    else:
        source = workdir / version.id
        source.mkdir(parents=True)
        _export(repo, version.source, source)
        install_overlay_templates(repo, source)
        subprocess.run(
            ["uv", "sync", "--frozen", "--only-group", "dev", "--quiet"],
            cwd=source,
            env=env,
            check=True,
        )
        mkdocs = ["uv", "run", "--no-sync", "mkdocs"]
    api_root = (api_source or source) if version.source == WORKING_TREE else source
    env["PYTHONPATH"] = os.pathsep.join(
        filter(None, [str(api_root / "src"), env.get("PYTHONPATH")])
    )

    overlay = source / OVERLAY_NAME
    overlay.write_text(overlay_config(site_url, version.id, default_id))
    try:
        subprocess.run(
            [
                *mkdocs,
                "build",
                "--strict",
                "--config-file",
                OVERLAY_NAME,
                "--site-dir",
                str(out / version.id),
            ],
            cwd=source,
            env=env,
            check=True,
        )
    finally:
        overlay.unlink()


def _parse_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build the versioned docs site.")
    parser.add_argument("--out", type=Path, required=True, help="output directory")
    parser.add_argument(
        "--default", required=True, help="version the unversioned URLs redirect to"
    )
    parser.add_argument(
        "--version",
        nargs=3,
        action="append",
        required=True,
        metavar=("ID", "TITLE", "SOURCE"),
        help='URL segment, selector title, and "." (working tree) or a git ref',
    )
    parser.add_argument(
        "--api-ref", help="git ref for the working tree's generated API reference"
    )
    parser.add_argument(
        "--retired",
        action="append",
        default=[],
        metavar="ID",
        help="retired version id: write redirect stubs to the default "
        "version instead of building it (repeatable)",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    versions = [DocsVersion(*fields) for fields in args.version]
    try:
        _validate_version_ids([version.id for version in versions], args.retired)
        if unknown := set(args.retired) - RETIRED_REFS.keys() - RETIRED_GUIDES.keys():
            raise ValueError(
                f"unknown retired version(s): {', '.join(sorted(unknown))}"
            )
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 2
    out = args.out.resolve()
    if out.exists() and not (out / "versions.json").is_file():
        print(f"refusing to replace {out}: not a previous output", file=sys.stderr)
        return 2

    site_url = _site_url(REPO_ROOT)
    with tempfile.TemporaryDirectory(prefix="rigplane-docs-") as workdir:
        staging = Path(workdir) / "site"
        api_source = Path(workdir) / "api" if args.api_ref else None
        if api_source is not None:
            _export(REPO_ROOT, args.api_ref, api_source, "src")
        retired = {
            version_id: _retired_pages(
                REPO_ROOT, version_id, Path(workdir) / "archive" / version_id
            )
            for version_id in args.retired
        }
        for version in versions:
            _build_version(
                REPO_ROOT,
                version,
                args.default,
                site_url,
                staging,
                Path(workdir) / "versions",
                api_source,
            )
        assemble_root(
            staging, versions, args.default, site_url, REPO_ROOT / "docs", retired
        )
        out.parent.mkdir(parents=True, exist_ok=True)
        if out.exists():
            shutil.rmtree(out)
        shutil.move(staging, out)
    print(f"built {', '.join(v.id for v in versions)} into {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
