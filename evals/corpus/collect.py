"""Collect KiCad projects from public GitHub repositories, by their own licences.

    uv run python -I evals/corpus/collect.py CORPUS_FOLDER --target 200

Repositories are found through GitHub's repository search, one licence at a
time, most starred first, and each is then read directly: nothing comes from
a gallery. GitHub's own licence detection must name a licence on the lists
below for the repository's licence file; a repository with no licence, or
one whose licence GitHub cannot name, is skipped. So is one with a second
licence file beside its boards or a readme that restricts use.

Only what the study reads is fetched, at one commit: board files, project
files, schematics, the licence file and the readme. All of it goes under
CORPUS_FOLDER, which must lie outside this repository, since no third-party
board may be committed. The file tree alone is enough to note signs that a
project was built (photos, fabrication files, revisions).

The token is the one ``gh auth token`` gives; it is never written down. A
repository already read is not read again, so a run can be stopped and
continued, and a larger target only adds to the corpus.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
API = "https://api.github.com"
RAW = "https://raw.githubusercontent.com"

#: Licences the study may use, by GitHub's key and SPDX name.
PERMISSIVE = {
    "mit": "MIT",
    "bsd-2-clause": "BSD-2-Clause",
    "bsd-3-clause": "BSD-3-Clause",
    "apache-2.0": "Apache-2.0",
    "cc-by-4.0": "CC-BY-4.0",
    "cern-ohl-p-2.0": "CERN-OHL-P-2.0",
}
#: Open-hardware licences with reciprocal terms: collected, kept apart and
#: left out of everything rules or the placer draw on (A265).
RECIPROCAL = {
    "cern-ohl-w-2.0": "CERN-OHL-W-2.0",
    "cern-ohl-s-2.0": "CERN-OHL-S-2.0",
}
QUERIES = ("kicad", "topic:kicad", "topic:kicad-pcb", "kicad pcb", "kicad hardware")
SORTS = ("stars", "updated")
#: The most board files taken from one repository.
BOARDS_PER_REPO = 6
#: A board file over this size is a panel or a generated array.
MAX_BOARD_BYTES = 40_000_000
MAX_SCHEMATICS = 40
#: KiCad 6 was the first to write each pad's pin name and type.
FIRST_VERSION = 20210000
MAX_PATH = 240

SKIP_PATH = re.compile(
    r"(^|/)(\.?backups?|[^/]*-backups|\.history|old|archive[sd]?|deprecated"
    r"|_autosave[^/]*|~[^/]*)(/|$)|\.pretty/",
    re.IGNORECASE,
)
PHOTO = re.compile(r"\.(jpe?g|heic)$", re.IGNORECASE)
PHOTO_WORD = re.compile(
    r"photo|assembled|built|populated|soldered|prototype|in[-_ ]hand|img_\d|dsc\d",
    re.IGNORECASE,
)
RENDER_WORD = re.compile(r"render|3d|preview|schematic|kicad", re.IGNORECASE)
FAB = re.compile(
    r"(^|/)(gerbers?|fab|fabrication|production|manufactur\w*|jlc\w*|pcbway\w*"
    r"|oshpark|cam|outputs?)(/|$)|\.(gbr|gtl|gbl|drl|gbrjob)$|(bom|cpl|pos)[^/]*\.csv$",
    re.IGNORECASE,
)
REVISION = re.compile(
    r"(^|[/_ -])(rev|v)[._ -]?[a-z0-9.]{1,4}(/|[._ -]|$)", re.IGNORECASE
)
BUILT_WORDS = re.compile(
    r"\b(assembled|i built|we built|has been built|tested|ordered from|fabricated"
    r"|manufactured by|jlcpcb|pcbway|oshpark|tindie|crowd supply|in production)\b",
    re.IGNORECASE,
)
#: Words in a readme that take a board out of the permissive set.
RESTRICTED = re.compile(
    r"non[- ]?commercial|CC[- ]BY[- ]NC|CC[- ]BY[- ]ND|not for commercial",
    re.IGNORECASE,
)
OTHER_LICENCE = re.compile(
    r"CC[- ]BY[- ]SA|\bGPL|CERN[- ]OHL|TAPR|Solderpad", re.IGNORECASE
)
LICENCE_FILE = re.compile(r"(^|/)(licen[cs]e|copying)[^/]*$", re.IGNORECASE)
COPYRIGHT = re.compile(
    r"^\s*(?:\(c\)\s*)?copyright\s+(?:\(c\)\s*)?(.{3,120})$", re.I | re.M
)


def _token() -> str:
    done = subprocess.run(
        ["gh", "auth", "token"], capture_output=True, text=True, check=True
    )
    return done.stdout.strip()


class Hub:
    """GitHub's REST API, waiting out its limits."""

    def __init__(self) -> None:
        """Take the token `gh` holds."""
        self.token = _token()

    def _get(self, url: str, raw: bool = False) -> bytes:
        headers = {
            "User-Agent": "kairo-corpus",
            "Accept": "application/vnd.github+json",
        }
        if not raw:
            headers["Authorization"] = f"Bearer {self.token}"
        for attempt in range(5):
            request = urllib.request.Request(url, headers=headers)
            try:
                with urllib.request.urlopen(request, timeout=120) as response:
                    return bytes(response.read())
            except urllib.error.HTTPError as exc:
                if exc.code in (403, 429):
                    reset = exc.headers.get("x-ratelimit-reset")
                    wait = max(float(reset) - time.time(), 5) if reset else 60.0
                    print(f"limited, waiting {wait:.0f} s", flush=True)
                    time.sleep(min(wait + 1, 900))
                    continue
                if exc.code in (404, 409, 422, 451):
                    raise
                time.sleep(4 * 2**attempt)
            except (urllib.error.URLError, TimeoutError):
                time.sleep(4 * 2**attempt)
        raise TimeoutError(url)

    def get(self, path: str, **params: object) -> Any:
        """One JSON answer from the API."""
        query = f"?{urllib.parse.urlencode(params)}" if params else ""
        return json.loads(self._get(f"{API}{path}{query}"))

    def raw(self, repo: str, commit: str, path: str) -> bytes:
        """One file at one commit."""
        quoted = urllib.parse.quote(path)
        return self._get(f"{RAW}/{repo}/{commit}/{quoted}", raw=True)


def candidates(hub: Hub, licences: dict[str, str]) -> list[dict[str, Any]]:
    """Repositories under these licences that mention KiCad, most starred first."""
    found: dict[str, dict[str, Any]] = {}
    for key in licences:
        for query in QUERIES:
            for sort in SORTS:
                for page in (1, 2, 3):
                    # A page GitHub keeps failing on costs only that page.
                    try:
                        answer = hub.get(
                            "/search/repositories",
                            q=f"{query} license:{key} fork:false archived:false",
                            sort=sort,
                            per_page=100,
                            page=page,
                        )
                    except (TimeoutError, urllib.error.HTTPError) as exc:
                        print(f"search failed: {key} {query} {sort} {page}: {exc}")
                        break
                    for item in answer["items"]:
                        found.setdefault(item["full_name"], item)
                    time.sleep(2.2)  # the search API allows 30 calls a minute
                    if len(answer["items"]) < 100:
                        break
    return sorted(
        found.values(), key=lambda r: (-r["stargazers_count"], r["full_name"])
    )


def evidence(paths: list[str], readme: str, tags: int) -> dict[str, Any]:
    """Signs in a repository that its boards were made, not only drawn."""
    photos = [
        p
        for p in paths
        if PHOTO.search(p) and not RENDER_WORD.search(p.rsplit("/", 1)[-1])
    ]
    named = [p for p in photos if PHOTO_WORD.search(p)]
    fab = sorted({p for p in paths if FAB.search(p)})
    boards = [p for p in paths if p.endswith(".kicad_pcb")]
    revisions = sorted({p for p in boards if REVISION.search(p)})
    words = sorted({w.lower() for w in BUILT_WORDS.findall(readme)})
    return {
        "photos": len(photos),
        "named_photos": len(named),
        "fab_files": len(fab),
        "revision_paths": len(revisions),
        "boards_in_tree": len(boards),
        "tags": tags,
        "readme_words": words[:8],
    }


def strength(ev: dict[str, Any]) -> str:
    """How strongly the signs say a board was built: strong, some or none."""
    signs = sum(
        (
            ev["photos"] > 0,
            ev["fab_files"] > 0,
            ev["revision_paths"] > 1 or ev["tags"] > 0,
            bool(ev["readme_words"]),
        )
    )
    return "strong" if signs >= 2 else "some" if signs else "none"


def _safe(path: str) -> bool:
    parts = path.split("/")
    return (
        ".." not in parts
        and not path.startswith("/")
        and not re.search(r'[<>:"\\|?*\x00-\x1f]', path)
    )


def _version(head: bytes) -> int:
    found = re.search(rb"\(version\s+(\d+)\)", head[:400])
    return int(found.group(1)) if found else 0


def read_repo(hub: Hub, item: dict[str, Any], tier: str, out: Path) -> dict[str, Any]:
    """Fetch one repository's boards and return its manifest entry, or why not."""
    repo: str = item["full_name"]
    entry: dict[str, Any] = {"repo": repo, "tier": tier}
    branch = hub.get(f"/repos/{repo}/branches/{item['default_branch']}")
    commit: str = branch["commit"]["sha"]
    tree = hub.get(f"/repos/{repo}/git/trees/{commit}", recursive=1)
    blobs = {
        t["path"]: t.get("size", 0)
        for t in tree["tree"]
        if t["type"] == "blob" and t["mode"] != "120000" and _safe(t["path"])
    }
    paths = sorted(blobs)
    boards = [
        p
        for p in paths
        if p.endswith(".kicad_pcb")
        and not SKIP_PATH.search(p)
        and 2000 < blobs[p] < MAX_BOARD_BYTES
    ]
    if not boards:
        return {**entry, "skip": "no board file"}
    licence = hub.get(f"/repos/{repo}/license")
    named: dict[str, Any] = licence.get("license") or {}
    key = str(named.get("key", ""))
    table = RECIPROCAL if tier == "reciprocal" else PERMISSIVE
    if key not in table:
        return {**entry, "skip": f"licence file reads as {key or 'unknown'}"}
    text = base64.b64decode(licence["content"]).decode("utf-8", "replace")
    root_licence = str(licence["path"])
    # A hardware folder with a licence of its own may say something else, and
    # GitHub has not read it.
    others = [
        p
        for p in paths
        if LICENCE_FILE.search(p)
        and p != root_licence
        and any(b.startswith(p.rsplit("/", 1)[0] + "/") for b in boards if "/" in p)
    ]
    if others:
        return {**entry, "skip": f"another licence file beside its boards: {others[0]}"}
    readme_path = next(
        (p for p in paths if re.fullmatch(r"readme(\.\w+)?", p, re.IGNORECASE)), None
    )
    readme = (
        hub.raw(repo, commit, readme_path).decode("utf-8", "replace")
        if readme_path
        else ""
    )
    if RESTRICTED.search(readme):
        return {**entry, "skip": "its readme restricts use"}
    tags = len(hub.get(f"/repos/{repo}/tags", per_page=5))

    home = out / hashlib.sha256(repo.encode()).hexdigest()[:12]
    picked: list[str] = []
    seen: set[str] = set()
    for path in sorted(boards, key=lambda p: -blobs[p]):
        folder = path.rsplit("/", 1)[0] if "/" in path else ""
        if folder in seen:
            continue
        seen.add(folder)
        picked.append(path)
    kept: list[dict[str, Any]] = []
    for path in picked[: BOARDS_PER_REPO * 2]:
        if len(kept) >= BOARDS_PER_REPO:
            break
        if len(str(home / path)) > MAX_PATH:
            continue
        data = hub.raw(repo, commit, path)
        version = _version(data)
        if version < FIRST_VERSION or b"(footprint" not in data:
            continue
        _save(home / path, data)
        folder = path.rsplit("/", 1)[0] + "/" if "/" in path else ""
        project = path.removesuffix(".kicad_pcb") + ".kicad_pro"
        sheets = [
            p
            for p in paths
            if p.startswith(folder)
            and p.endswith(".kicad_sch")
            and not SKIP_PATH.search(p)
        ][:MAX_SCHEMATICS]
        for extra in ([project] if project in blobs else []) + sheets:
            target = home / extra
            if len(str(target)) <= MAX_PATH and not target.exists():
                _save(target, hub.raw(repo, commit, extra))
        kept.append(
            {
                "path": path,
                "sha256": hashlib.sha256(data).hexdigest(),
                "version": version,
                "schematics": len(sheets),
            }
        )
    if not kept:
        return {**entry, "skip": "no board in KiCad 6 format or later"}
    _save(home / "LICENSE.upstream", text.encode("utf-8"))
    holder = COPYRIGHT.search(text)
    ev = evidence(paths, readme, tags)
    return {
        **entry,
        "folder": home.name,
        "commit": commit,
        "branch": item["default_branch"],
        "author": item["owner"]["login"],
        "copyright": holder.group(1).strip() if holder else "",
        "licence": table[key],
        "licence_file": root_licence,
        "stars": item["stargazers_count"],
        "pushed": item["pushed_at"],
        "readme_mentions_other_licence": bool(OTHER_LICENCE.search(readme)),
        "boards": kept,
        "built": strength(ev),
        "evidence": ev,
    }


def _save(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def main() -> None:
    """Grow the corpus to the target."""
    parser = argparse.ArgumentParser(
        description=__doc__.splitlines()[0] if __doc__ else ""
    )
    parser.add_argument("corpus", type=Path)
    parser.add_argument(
        "--target", type=int, default=200, help="permissive repositories"
    )
    parser.add_argument("--reciprocal", type=int, default=50)
    parser.add_argument("--threads", type=int, default=8)
    args = parser.parse_args()
    corpus: Path = args.corpus.resolve()
    if corpus.is_relative_to(HERE.parent.parent):
        sys.exit("the corpus must lie outside the repository")
    corpus.mkdir(parents=True, exist_ok=True)
    log_path = corpus / "repos.jsonl"
    done: dict[str, dict[str, Any]] = {}
    if log_path.exists():
        for line in log_path.read_text(encoding="utf-8").splitlines():
            row = json.loads(line)
            done[row["repo"]] = row
    hub = Hub()
    with log_path.open("a", encoding="utf-8") as log:
        for tier, table, target in (
            ("permissive", PERMISSIVE, args.target),
            ("reciprocal", RECIPROCAL, args.reciprocal),
        ):
            pool = candidates(hub, table)
            print(f"{tier}: {len(pool)} candidates", flush=True)
            have = sum(
                1 for r in done.values() if r["tier"] == tier and "skip" not in r
            )

            def work(item: dict[str, Any], tier: str = tier) -> dict[str, Any]:
                try:
                    return read_repo(hub, item, tier, corpus / tier)
                except Exception as exc:  # one bad repository must not stop the run
                    return {
                        "repo": item["full_name"],
                        "tier": tier,
                        "skip": f"failed: {type(exc).__name__}: {exc}"[:200],
                    }

            with ThreadPoolExecutor(args.threads) as threads:
                todo = [i for i in pool if i["full_name"] not in done]
                step = args.threads * 2
                for start in range(0, len(todo), step):
                    if have >= target:
                        break
                    for row in threads.map(work, todo[start : start + step]):
                        done[row["repo"]] = row
                        log.write(json.dumps(row) + "\n")
                        have += "skip" not in row
                    log.flush()
                    print(f"{tier}: {have} of {target}", flush=True)


if __name__ == "__main__":
    main()
