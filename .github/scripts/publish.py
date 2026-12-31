"""Turns an uploaded mod into a GitHub release.

Runs when a zip, 7z or RAR is added to the repo. It's published as a zip in a release,
given a manifest.json if it has none, and then removed from the file list.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from urllib.parse import urlencode

STARTER_MARK = "<!-- starter:"
ARCHIVES = (".zip", ".7z", ".rar")
MANIFEST_NAMES = ("manifest.json", "mod.json")
TEXT_MANIFEST_NAMES = ("manifest.txt", "mod.txt", "info.txt")
MAX_MANIFEST_BYTES = 64 * 1024
GAME_FILES = re.compile(r"\.(nsp|nsz|xci|xcz|nca|tik)$|(^|/)(prod|title)\.keys$", re.I)
VERSION = re.compile(r"[0-9A-Za-z][0-9A-Za-z._+-]*")


class Problem(Exception):
    """Something the mod's creator can fix. The text is shown to them."""


def run(*command):
    return subprocess.run(command, check=True, text=True, stdout=subprocess.PIPE).stdout


def make_zip(source, target):
    """Copies a zip, or turns a 7z or RAR into one, since every mod manager opens zips."""
    if source.suffix.lower() == ".zip":
        shutil.copyfile(source, target)
        return
    program = shutil.which("7z") or r"C:\Program Files\7-Zip\7z.exe"
    with tempfile.TemporaryDirectory() as folder:
        # The empty password makes locked files fail instead of waiting for an answer.
        result = subprocess.run([program, "x", "-y", "-p", f"-o{folder}", "--", str(source)],
                                stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace")
        if result.returncode:
            if "password" in result.stderr.lower():
                raise Problem("That file has a password. Pack your mod again without one.")
            raise Problem(f"That file isn't a working {source.suffix[1:]} file. Try packing your mod folder again, or use a zip.")
        with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED, strict_timestamps=False) as archive:
            for path in sorted(Path(folder).rglob("*")):
                if path.is_file() and not path.is_symlink():
                    archive.write(path, path.relative_to(folder).as_posix())


def parse_json(raw):
    # Manifests may have a BOM and comments. Strings are matched first so "https://" survives.
    text = re.sub(
        r'("(?:\\.|[^"\\])*")|//[^\n]*|/\*.*?\*/',
        lambda match: match.group(1) or "",
        raw.decode("utf-8-sig"),
        flags=re.S,
    )
    return json.loads(text)


def paths_in(archive):
    # Some Windows tools write "\" as the separator inside zips.
    return {
        info.filename.replace("\\", "/"): info
        for info in archive.infolist()
        if not info.is_dir()
    }


def read_manifest(archive, paths):
    for path, info in sorted(paths.items(), key=lambda item: item[0].count("/")):
        if path.split("/")[-1] not in MANIFEST_NAMES or info.file_size > MAX_MANIFEST_BYTES:
            continue
        try:
            data = parse_json(archive.read(info))
        except ValueError as error:
            raise Problem(f"`{path}` has a mistake in it, so it can't be read: {error}")
        if isinstance(data, dict) and data.get("id"):
            return data
    return None


def manifest_folder(paths):
    """The one folder a manifest belongs in, or None if that isn't clear."""
    game_folders, plugins, modules = set(), set(), set()
    for path in paths:
        parts = path.split("/")
        for index, part in enumerate(parts[:-1]):
            if part.lower() in ("romfs", "exefs"):
                game_folders.add("/".join(parts[:index]))
                break
        folder = "/".join(parts[:-1])
        if path.lower().endswith(".nro"):
            plugins.add(folder)
        elif path.lower().endswith((".dll", ".so")):
            modules.add(folder)
    folders = game_folders or plugins or modules
    return folders.pop() if len(folders) == 1 else None


def next_version(tags):
    numbers = [
        tuple(map(int, match.groups()))
        for match in (re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", tag) for tag in tags)
        if match
    ]
    if not numbers:
        return "1.0.0"
    major, minor, patch = max(numbers)
    return f"{major}.{minor}.{patch + 1}"


def new_manifest(owner, repo, description, version, paths):
    needs_forge = any(path.lower().endswith(".nro") for path in paths)
    return {
        "manifest_version": 4,
        "id": f"{owner}/{repo}".lower(),
        "version": version,
        "name": re.sub(r"[-_]+", " ", repo).strip().title() or repo,
        "authors": [owner],
        "description": description,
        "github_link": f"https://github.com/{owner}/{repo}",
        "requires": {"fexty12573/forge": {"version": ">=2.0.0", "targets": ["game"]}}
        if needs_forge
        else {},
        "conflicts": {},
        "load": {"after": [], "before": []},
    }


def prepare(source, target, owner, repo, description, tags):
    """Checks the mod, writes the version to publish to target, and returns its manifest."""
    make_zip(source, target)
    try:
        with zipfile.ZipFile(target) as archive:
            paths = paths_in(archive)
            manifest = read_manifest(archive, paths)
    except zipfile.BadZipFile:
        raise Problem("That file isn't a working zip. Try zipping your mod folder again.")

    if not paths:
        raise Problem("That file is empty.")
    banned = next((path for path in paths if GAME_FILES.search(path)), None)
    if banned:
        raise Problem(f"`{banned}` looks like a game file or console key. Those can't be shared, so remove it.")

    if manifest:
        version = str(manifest.get("version") or "").strip() or next_version(tags)
        if not VERSION.fullmatch(version):
            raise Problem(f"The version in your manifest, `{version}`, should look like `1.0.0`.")
        if f"v{version}" in tags or version in tags:
            raise Problem(f"Version {version} is already published. Raise `version` in your `manifest.json`.")
        return {**manifest, "version": version}

    manifest = new_manifest(owner, repo, description, next_version(tags), paths)
    folder = manifest_folder(paths)
    has_text_manifest = any(path.split("/")[-1] in TEXT_MANIFEST_NAMES for path in paths)
    if folder is not None and not has_text_manifest:
        with zipfile.ZipFile(target, "a", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr(f"{folder}/manifest.json".lstrip("/"), json.dumps(manifest, indent=2) + "\n")
    return manifest


def message(title, body):
    run("gh", "issue", "create", "--title", title, "--body", body)


def credit():
    # The mod list searches READMEs for this sentence, since a workflow can't add a topic to its repo.
    template = os.environ.get("TEMPLATE", "").strip()
    return f"\nMade with the MHGU mod template ([get it here](https://github.com/{template})).\n" if template else ""


def listing_message(name, page):
    registry = os.environ.get("REGISTRY", "").strip()
    if not registry:
        return "Your mod is published. Share this link:\n\n" + page + "/releases/latest"
    query = urlencode({"template": "submit-mod.yml", "title": f"[Mod] {name}", "repo": page})
    return (
        "Your mod is published. It will be found and put up for approval by itself, usually within a few hours.\n\n"
        f"Want to choose its category and where it plays? "
        f"**[Fill in this short form](https://github.com/{registry}/issues/new?{query})** instead of waiting.\n\n"
        f"Got pictures? **[Add them here]({page}/upload/main/screenshots)** and they'll show up next to your mod.\n\n"
        "Later versions are picked up by themselves "
        f"([how to update]({page}/blob/HEAD/UPDATING.md))."
    )


def publish(uploads, owner, repo, description):
    if len(uploads) > 1:
        raise Problem("There was more than one file. Upload them one at a time.")

    tags = [item["tagName"] for item in json.loads(run("gh", "release", "list", "--limit", "200", "--json", "tagName"))]
    page = f"https://github.com/{owner}/{repo}"

    with tempfile.TemporaryDirectory() as folder:
        draft = Path(folder) / "mod.zip"
        manifest = prepare(uploads[0], draft, owner, repo, description, tags)
        version, name = manifest["version"], str(manifest.get("name") or repo)
        final = draft.rename(Path(folder) / f"{repo}-{version}.zip")
        run("gh", "release", "create", f"v{version}", str(final),
            "--title", f"{name} {version}", "--notes", f"{name} {version}")

    readme = Path("README.md")
    if readme.exists() and STARTER_MARK in readme.read_text("utf-8"):
        about = str(manifest.get("description") or description or "").strip()
        readme.write_text(
            f"# {name}\n\n{about}\n\n**[Download the latest version]({page}/releases/latest)**\n{credit()}", "utf-8")
    if not tags:
        message(f"{name} is published", listing_message(name, page))


def tidy_up(uploads):
    for path in uploads:
        path.unlink()
    run("git", "config", "user.name", "github-actions[bot]")
    run("git", "config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com")
    run("git", "add", "-A")
    run("git", "commit", "-m", "Tidy up after publishing")
    # Someone may have added pictures in the meantime.
    run("git", "pull", "--rebase")
    run("git", "push")


def main():
    uploads = sorted(path for path in Path(".").iterdir() if path.suffix.lower() in ARCHIVES)
    if not uploads:
        return 0

    owner, repo = os.environ["GITHUB_REPOSITORY"].split("/")
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text("utf-8"))
    description = event.get("repository", {}).get("description") or ""

    failed = False
    try:
        publish(uploads, owner, repo, description)
    except Problem as problem:
        failed = True
        message("Your mod wasn't published yet", f"{problem}\n\nThen [upload it again](https://github.com/{owner}/{repo}/upload).")
    tidy_up(uploads)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
