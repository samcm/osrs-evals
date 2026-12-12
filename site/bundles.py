"""The `site-runs` release: one bundle of site files per run package in the `run-logs` release.

    python site/bundles.py stale [<package> ...]   packages whose bundle is missing or older than the package
    python site/bundles.py name <package>          the asset name for a bundle of the package as it is now
    python site/bundles.py current <package>       the package's bundle the site serves, if any
    python site/bundles.py manifest                writes manifest.json: each package's newest bundle

A package is a run-logs asset (<name>, or <name>.part-NN when over 2 GiB) with <name>.sha256 beside
it. Its bundle (site/publish-package.sh) is <package>@<version>-<time>.tgz, where the version
digests the package's assets, so a package uploaded again is stale until it is published again. The
site's server (viewer/sync.ts) reads manifest.json and installs each package's newest bundle.
manifest.json lists every bundle in the release, also of packages no longer in run-logs: to take a
package's runs off the site, delete its bundles and run `manifest`.
"""

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = os.environ.get("GITHUB_REPOSITORY", "samcm/osrs-evals")
LOGS, BUNDLES = "run-logs", "site-runs"
PART = re.compile(r"\.part-\d+$")


def gh(*args: str, input: str | None = None) -> str:
    return subprocess.run(["gh", *args], check=True, capture_output=True, text=True, input=input).stdout


def assets(tag: str) -> list[dict]:
    try:
        release = json.loads(gh("api", f"repos/{REPO}/releases/tags/{tag}"))
    except subprocess.CalledProcessError:
        return []
    out = gh("api", "--paginate", f"repos/{REPO}/releases/{release['id']}/assets?per_page=100", "--jq", ".[]")
    return [a for a in map(json.loads, out.splitlines()) if a["state"] == "uploaded"]


def packages() -> dict[str, str]:
    """Each run package and its version: a digest of its assets' names and digests."""
    by_name: dict[str, list[str]] = {}
    for a in assets(LOGS):
        name = PART.sub("", a["name"].removesuffix(".sha256"))
        by_name.setdefault(name, []).append(f"{a['name']} {a['digest']}")
    return {n: hashlib.sha256("\n".join(sorted(v)).encode()).hexdigest()[:12] for n, v in sorted(by_name.items()) if any(not x.split()[0].endswith(".sha256") for x in v)}


def bundles() -> dict[str, list[dict]]:
    """Each package's bundles, newest last."""
    out: dict[str, list[dict]] = {}
    for a in assets(BUNDLES):
        if "@" in a["name"] and a["name"].endswith(".tgz"):
            out.setdefault(a["name"].split("@")[0], []).append(a)
    for v in out.values():
        v.sort(key=lambda a: a["name"].rsplit("-", 1)[-1])
    return out


def stale(only: list[str]) -> list[str]:
    have = bundles()
    return [p for p, v in packages().items() if (not only or p in only) and not any(b["name"].startswith(f"{p}@{v}-") for b in have.get(p, []))]


def manifest() -> None:
    have = bundles()
    newest = {p: v[-1] for p, v in have.items()}
    data = {"bundles": {p: {"asset": b["name"], "digest": b["digest"], "size": b["size"]} for p, b in sorted(newest.items())}}
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "manifest.json"
        path.write_text(json.dumps(data, indent=1))
        gh("release", "upload", BUNDLES, str(path), "--clobber", "-R", REPO)
    # Older bundles of a package are no longer served
    for v in have.values():
        for b in v[:-1]:
            gh("api", "-X", "DELETE", f"repos/{REPO}/releases/assets/{b['id']}")
    print(f"manifest: {len(newest)} bundles, {sum(b['size'] for b in newest.values()) / 1e9:.1f} GB")


if __name__ == "__main__":
    cmd, args = sys.argv[1], sys.argv[2:]
    if cmd == "stale":
        print(json.dumps(stale(args)))
    elif cmd == "name":
        print(f"{args[0]}@{packages()[args[0]]}-{time.strftime('%Y%m%d%H%M%S', time.gmtime())}.tgz")
    elif cmd == "current":
        print(next((v[-1]["name"] for p, v in bundles().items() if p == args[0]), ""))
    elif cmd == "manifest":
        manifest()
    else:
        sys.exit(__doc__)
