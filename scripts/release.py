"""Submit a new version to AMO (listed) and publish release notes on GitHub.

    python3 -I scripts/release.py [--dry-run] [patch|minor|major]   (default: patch)

Bumps the version, runs the tests and lint, commits "Release X.Y.Z", then
submits dist/ with the source package (scripts/source-zip.py) and the listing
metadata (amo/listing.json, with the source commit added to the reviewer
notes) to AMO's listed channel. AMO reviews it and installs update from AMO.
It doesn't wait for approval. Then it tags, pushes, and creates a GitHub
release with the notes. See RELEASING.md.

--dry-run runs the tests and lint and builds the source package, but changes
nothing: no version bump, commit, upload, tag or push, and no credentials are
needed.

Needs AMO API credentials in the macOS Keychain (see README, "Releasing"),
`gh` logged in with push access, and a clean, up-to-date main.
"""

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from amo_api import Client, credentials  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
REPO = "zcorpan/github-merge-helper-ext"
ARTIFACTS = ROOT / "web-ext-artifacts"


def run(*cmd, env=None, capture=False):
    print("+", " ".join(cmd), flush=True)
    result = subprocess.run(cmd, cwd=ROOT, env=env, check=True, text=True, capture_output=capture)
    return result.stdout.strip() if capture else None


class SignFailed(Exception):
    def __init__(self, output):
        super().__init__("web-ext sign failed")
        self.output = output


def sign(*cmd, env):
    """Runs web-ext sign, echoing its output, which the failure hints need."""
    print("+", " ".join(cmd), flush=True)
    proc = subprocess.Popen(cmd, cwd=ROOT, env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    lines = []
    for line in proc.stdout:
        sys.stdout.write(line)
        lines.append(line)
    if proc.wait():
        raise SignFailed("".join(lines))


def bumped(version, level):
    parts = [int(part) for part in version.split(".")[:3]]
    if len(parts) != 3:
        sys.exit(f"Can't bump version {version}")
    major, minor, patch = parts
    if level == "major":
        return f"{major + 1}.0.0"
    if level == "minor":
        return f"{major}.{minor + 1}.0"
    return f"{major}.{minor}.{patch + 1}"


def check_clean_main():
    if run("git", "status", "--porcelain", capture=True):
        sys.exit("The working tree isn't clean; commit or stash first.")
    if run("git", "rev-parse", "--abbrev-ref", "HEAD", capture=True) != "main":
        sys.exit("Release from main.")
    run("git", "fetch", "-q", "origin")
    if run("git", "rev-list", "--count", "main..origin/main", capture=True) != "0":
        sys.exit("origin/main has commits that main doesn't; pull first.")


def run_checks():
    run("npm", "test")
    if (ROOT / "native" / ".venv" / "bin" / "python").exists():
        run("npm", "run", "test:native")
    run("npm", "run", "lint")


def release_notes(new):
    tags = run("git", "tag", "--list", "v*", "--sort=-v:refname", capture=True).split()
    previous = next((tag for tag in tags if tag != f"v{new}"), None)
    if not previous:
        return "First signed release."
    lines = run("git", "log", "--no-merges", "--pretty=format:- %s", f"{previous}..HEAD~1", capture=True)
    return lines or "Maintenance release."


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("level", nargs="?", choices=["patch", "minor", "major"], default="patch")
    parser.add_argument("--dry-run", action="store_true", help="check and build the source package; change nothing")
    args = parser.parse_args()

    check_clean_main()
    manifest_path = ROOT / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    new = bumped(manifest["version"], args.level)
    print(f"Releasing {manifest['version']} -> {new}" + (" (dry run)" if args.dry_run else ""))
    ARTIFACTS.mkdir(exist_ok=True)
    source = ARTIFACTS / f"github-merge-helper-source-{new}.zip"

    if args.dry_run:
        run_checks()
        run(sys.executable, "-I", str(ROOT / "scripts" / "source-zip.py"), str(source))
        print("Dry run: nothing was bumped, committed, uploaded, tagged or pushed.")
        return

    # Passed to web-ext through the environment, never on a command line.
    creds = credentials()
    env = {**os.environ, "WEB_EXT_API_KEY": creds[0], "WEB_EXT_API_SECRET": creds[1]}

    committed = False
    try:
        manifest["version"] = new
        manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n")
        run("npm", "version", new, "--no-git-tag-version", "--allow-same-version")

        run_checks()

        # Commit first, so the source package and the reviewer notes name an exact commit.
        run("git", "add", "manifest.json", "package.json", "package-lock.json")
        run("git", "commit", "-q", "-m", f"Release {new}")
        committed = True
        commit = run("git", "rev-parse", "HEAD", capture=True)
        run(sys.executable, "-I", str(ROOT / "scripts" / "source-zip.py"), str(source))

        metadata = json.loads((ROOT / "amo" / "listing.json").read_text())
        metadata["version"]["approval_notes"] += (
            f"\n\nThis version's source: commit {commit} (https://github.com/{REPO}/commit/{commit}), tag v{new}."
        )
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(metadata, f)
        sign(
            "npx", "web-ext", "sign", "--channel", "listed", "--approval-timeout", "0",
            "--source-dir", "dist", "--artifacts-dir", str(ARTIFACTS),
            "--amo-metadata", f.name, "--upload-source-code", str(source),
            env=env,
        )
    except BaseException as e:
        # If AMO got the version anyway (e.g. web-ext failed after creating it),
        # its number is used up: keep the release commit and finish by hand.
        if committed and Client(creds).version(new):
            sys.exit(
                f"web-ext sign failed, but AMO has version {new}. Check it (and its source package) at "
                f"https://addons.mozilla.org/en-US/developers/addon/github-merge-helper-ext/versions, then finish with: "
                f"git tag -a v{new} -m 'Version {new}' && git push origin v{new} main && gh release create v{new} --repo {REPO} --title {new} --generate-notes"
            )
        # Nothing was submitted; undo the release commit and the version bump.
        if committed:
            subprocess.run(["git", "reset", "-q", "--soft", "HEAD~1"], cwd=ROOT, check=False)
            subprocess.run(["git", "restore", "--staged", "manifest.json", "package.json", "package-lock.json"], cwd=ROOT, check=False)
        subprocess.run(["git", "checkout", "--", "manifest.json", "package.json", "package-lock.json"], cwd=ROOT, check=False)
        if isinstance(e, SignFailed) and "Distribution Agreement" in e.output:
            sys.exit(
                "AMO wants the account owner to accept its updated terms first, at "
                "https://addons.mozilla.org/en-US/developers/addon/api/key/. Nothing was submitted; "
                "rerun after accepting them."
            )
        raise

    run("git", "tag", "-a", f"v{new}", "-m", f"Version {new}")
    run("git", "push", "-q", "origin", f"v{new}")
    run("gh", "release", "create", f"v{new}", "--repo", REPO, "--title", new, "--notes", release_notes(new))
    run("git", "push", "-q", "origin", "main")
    print(f"Submitted {new} to AMO: https://addons.mozilla.org/en-US/developers/addon/github-merge-helper-ext/versions")


if __name__ == "__main__":
    main()
