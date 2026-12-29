"""Merge the latest stable upstream release, preserving Git ancestry and fork changes."""

import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from types import SimpleNamespace


UPSTREAM = "KazumaProject/JapaneseKeyboard"
BASE = "dev"
STATE = Path(".github/upstream.json")
VERSION_FILE = "app/build.gradle"
PROTECTED = (".github",)
spec = importlib.util.spec_from_file_location(
    "release_versions", Path(__file__).with_name("release-upstream.py"))
release_versions = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release_versions)
spec = importlib.util.spec_from_file_location(
    "conflict_resolver", Path(__file__).with_name("codex-resolver.py"))
conflict_resolver = importlib.util.module_from_spec(spec)
spec.loader.exec_module(conflict_resolver)

spec = importlib.util.spec_from_file_location("upstream_review", Path(__file__).with_name("upstream-review.py"))
upstream_review = importlib.util.module_from_spec(spec)
spec.loader.exec_module(upstream_review)
spec = importlib.util.spec_from_file_location("validation_repair", Path(__file__).with_name("validation-repair.py"))
validation_repair = importlib.util.module_from_spec(spec)
spec.loader.exec_module(validation_repair)


def run(*args, check=True, **kwargs):
    # Even successful commands can print arbitrary path bytes on either stream.
    return subprocess.run(args, capture_output=True, check=check, **kwargs)


def git(*args, **kwargs):
    """Return exact stdout. Decode only where the output format is known."""
    return run("git", *args, **kwargs).stdout


def git_value(*args, **kwargs):
    """Read Git-generated ASCII metadata, such as commit and tree IDs."""
    return git(*args, **kwargs).decode("ascii").strip()


def utf8_text(data, source):
    """Never repair text by guessing its encoding or inserting replacement characters."""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise conflict_resolver.policy.ReviewRequired(f"Non-UTF-8 {source}") from error


def git_file(revision, path):
    return utf8_text(git("show", f"{revision}:{path}"), f"file: {revision}:{path}")


def diagnostic(data):
    return data.decode("utf-8", errors="backslashreplace") if data else ""


def git_diff(*args):
    """Keep Git's exact bytes, including non-UTF-8 content and trailing whitespace."""
    return git("diff", "--no-ext-diff", "--no-textconv", *args)


def diff_paths(*args):
    paths = git_diff("--name-only", "-z", *args)
    return [os.fsdecode(path) for path in paths.split(b"\0") if path]


def diff_summary(*revisions):
    return diagnostic(git_diff("--shortstat", *revisions, "--")).strip()


def review_patch(*revisions):
    # A missing optional attachment must not prevent the review handoff.
    try:
        return git_diff(*revisions, "--")
    except subprocess.CalledProcessError:
        print("::warning::Could not capture candidate.patch for human review")
        return b""


def api(path):
    return json.loads(run("gh", "api", path).stdout)


def version(tag):
    match = re.fullmatch(r"v(\d+)\.(\d+)\.(\d+)", tag)
    if not match:
        raise ValueError(f"Not a stable version tag: {tag!r}")
    return tuple(map(int, match.groups()))


def release_tag(release, current):
    if release["draft"] or release["prerelease"]:
        raise ValueError("Expected a published stable release")
    tag = release["tag_name"]
    return tag if version(tag) > version(current) else None


def output(**values):
    values = {"review_required": "false", "full_validation": "false", **values}
    with open(os.environ["GITHUB_OUTPUT"], "a") as stream:
        for key, value in values.items():
            stream.write(f"{key}={value}\n")


def release_merge_base(previous, upstream, base):
    """Select one common baseline for the application tree and Gradle merge."""
    git("merge-base", "--is-ancestor", previous, base)
    common = run("git", "merge-base", "--all", previous, upstream, check=False)
    if common.returncode == 1:
        raise conflict_resolver.policy.ReviewRequired("Upstream releases have no common history")
    common.check_returncode()
    included = run("git", "merge-base", "--is-ancestor", upstream, base, check=False)
    if included.returncode == 0:
        raise conflict_resolver.policy.ReviewRequired("Upstream release is already in dev history")
    if included.returncode != 1:
        included.check_returncode()
    if previous.encode("ascii") not in common.stdout.splitlines():
        return previous  # Sibling releases are compared as successive snapshots.

    # After two release lines rejoin, Git may list either line first. Picking
    # the wrong one can silently keep files deleted since the last sync.
    candidates = git_value("merge-base", "--all", base, upstream).splitlines()
    if len(candidates) == 1:
        return candidates[0]
    if previous in candidates:
        return previous
    raise conflict_resolver.policy.ReviewRequired(
        f"Multiple merge bases do not include the last synced release {previous}: "
        + ", ".join(candidates))


def merge_app_version(base, upstream, tag, previous_tag, ancestor):
    """Merge real Gradle changes normally, handling only release numbers specially."""
    original = git_file(ancestor, VERSION_FILE)
    ours = git_file(base, VERSION_FILE)
    theirs = git_file(upstream, VERSION_FILE)
    old_name, old_code = release_versions.version_info(original)
    fork_name, fork_code = release_versions.version_info(ours)
    upstream_name, upstream_code = release_versions.version_info(theirs)
    release_versions.assert_version_base(fork_name, previous_tag)
    if tag != f"v{upstream_name}":
        raise ValueError("Upstream tag and application version do not match")
    # Remove only our version-number edits before doing a three-way merge.
    # Non-version conflicts are passed to the resolver when the API is enabled.
    ours = release_versions.replace_version_info(ours, old_name, old_code)
    with tempfile.TemporaryDirectory() as directory:
        paths = [Path(directory) / name for name in ("ours", "base", "theirs")]
        for path, content in zip(paths, (ours, original, theirs)):
            path.write_bytes(content.encode("utf-8"))
        merged = run("git", "merge-file", "--diff3", "-L", "fork", "-L", "merge-base", "-L", "upstream", "-p", *map(str, paths), check=False)
    if not 0 <= merged.returncode < 128:
        raise RuntimeError("Manual upstream merge required: app/build.gradle has non-version conflicts")
    content = utf8_text(merged.stdout, f"merge result: {VERSION_FILE}")
    if merged.returncode:
        return content
    return release_versions.replace_version_info(
        content, upstream_name, max(upstream_code, fork_code + 1))


def application_tree(revision):
    """Substitute the trusted subtree before Git can check out upstream automation."""
    def entries(*args):
        return git("ls-tree", "-z", *args).split(b"\0")[:-1]

    root = [entry for entry in entries(revision) if entry.partition(b"\t")[2] != b".github"]
    root.extend(entries("HEAD", "--", *PROTECTED))
    return git_value("mktree", "-z", input=b"".join(entry + b"\0" for entry in root))


def merge_upstream(upstream, ancestor):
    # Keep the real parent for ancestry and retries. Merge the application trees
    # with identical .github entries on all sides, including on sibling releases.
    original = application_tree(ancestor)
    target = application_tree(upstream)
    git("merge", "--no-ff", "--no-commit", "-s", "ours", upstream)
    merged = run("git", "-c", "merge.conflictStyle=diff3", "merge-recursive",
                 original, "--", "HEAD", target, check=False)
    if merged.returncode not in (0, 1):
        merged.check_returncode()
    return merged, diff_paths("--diff-filter=U")


def prepare_conflicts(conflicts):
    """Classify ALL files before spending any tokens or applying any repair."""
    prepared = []
    for path in conflicts:
        try:
            conflict_resolver.edits.check_path_encoding(path)
        except UnicodeError as error:
            raise conflict_resolver.policy.ReviewRequired(str(error)) from error
        file = Path(path)
        stages = git("--literal-pathspecs", "ls-files", "--stage", "-z", "--", path)
        modes = [entry.partition(b"\t")[0].split() for entry in stages.split(b"\0") if entry]
        if (len(modes) not in (2, 3) or
                {line[2] for line in modes} not in ({b"1", b"2", b"3"}, {b"2", b"3"}) or
                any(line[0] not in (b"100644", b"100755") for line in modes)
                or not file.is_file() or file.is_symlink()):
            raise conflict_resolver.policy.ReviewRequired(f"Unsupported conflict type: {path}")
        content = utf8_text(file.read_bytes(), f"conflict: {path}")
        conflict_resolver.policy.check_conflict(path, content)
        prepared.append((path, content))
    return prepared


def review_target(base):
    # The final review and its cache key must identify the complete staged tree.
    return f"Review all changes from review-base ({base}) to the staged tree {git_value('write-tree')}."


def matches_pending_repair(pulls, pending, repo, base, branch, head):
    if len(pulls) != 1:
        return False
    pull = pulls[0]
    # Older checkpoints only recorded the run ID and the exact base/head pair.
    return (pull["state"] == "open" and not pull["draft"]
            and pending.get("pr", pull["number"]) == pull["number"]
            and pull["base"]["ref"] == BASE and pull["base"]["sha"] == base
            and (pull["head"]["repo"] or {}).get("full_name") == repo
            and pull["head"]["ref"] == branch and pull["head"]["sha"] == head)


def prepare(context):
    repo = os.environ["GITHUB_REPOSITORY"]
    if repo != "ajctrl/Sumire":
        raise ValueError("This workflow is configured for ajctrl/Sumire")
    state = json.loads(STATE.read_text(encoding="utf-8"))
    if state["repository"] != UPSTREAM:
        raise ValueError("Unexpected upstream repository")
    if git("status", "--porcelain", "-z"):
        raise RuntimeError("The working tree must be clean")
    git("fetch", "--no-tags", "origin", BASE)
    base = git_value("rev-parse", f"origin/{BASE}")
    if git_value("rev-parse", "HEAD") != base:
        raise RuntimeError("dev changed after checkout; rerun the workflow")
    tag = release_tag(api(f"repos/{UPSTREAM}/releases/latest"), state["tag"])
    if tag is None:
        output(changed="false", paused="false", base=base)
        print(f"Already at {state['tag']} or newer")
        return
    git("fetch", "--no-tags", f"https://github.com/{UPSTREAM}.git",
        f"refs/tags/{tag}")
    upstream = git_value("rev-parse", "FETCH_HEAD^{commit}")
    context.update(repo=repo, base=base, upstream=upstream, tag=tag)
    pending = upstream_review.find(repo, base, upstream)
    if pending:
        upstream_review.evidence(pending, base, upstream, pending.get("body") or "Review is pending")
        review_outcome(context, pending["html_url"])
        return
    task = f"{repo}:{base}:{upstream}"
    resolver = None
    ancestor = release_merge_base(state["commit"], upstream, base)
    branch = f"upstream/{tag}-{base[:12]}"
    pulls_url = f"repos/{repo}/pulls?state=all&base={BASE}&head={repo.split('/')[0]}:{branch}"
    pulls = None
    next_state = {"repository": UPSTREAM, "tag": tag, "commit": upstream}
    existing = git("ls-remote", "--heads", "origin", f"refs/heads/{branch}")
    if existing:
        # Reuse the exact candidate: AI output can differ between requests.
        # Validate its parents, checkpoint and trusted automation before checkout.
        git("fetch", "--no-tags", "origin", f"refs/heads/{branch}")
        previous = git_value("rev-parse", "FETCH_HEAD")
        validation_repair.candidate_depth(SimpleNamespace(**globals()), base, upstream, previous, next_state)
        resolver = conflict_resolver.Resolver(task=task)
        pending = resolver.state.data["repairs"].get(validation_repair.pending_key(base, previous))
        if pending:
            outcome = validation_repair.resume(SimpleNamespace(**globals()), pending["failed_run"], context,
                                               latest_upstream=upstream)
            if outcome is not validation_repair.REVALIDATE:
                return
            pulls = api(pulls_url)
            if not matches_pending_repair(pulls, pending, repo, base, branch, previous):
                output(changed="false", paused="true", base=base)
                print("Pending repair no longer matches an open update PR; revalidation paused")
                return
        resolver.state.prune_app_repairs(repo, base, upstream, latest=True, head=previous)
        git("switch", "-c", branch, previous)
        run("python3", ".github/scripts/check-fork-invariants.py")
        head = previous
        if pending:
            resolver.state.finish(pending["task"])
            resolver = None
            print(f"::notice::Validation {pending['failed_run']} no longer needs repair; revalidating {head}")
    else:
        merged_gradle = merge_app_version(base, upstream, tag, state["tag"], ancestor)
        git("switch", "-c", branch)
        git("config", "user.name", "github-actions[bot]")
        git("config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com")
        try:
            merged, conflicts = merge_upstream(upstream, ancestor)
            if merged.returncode and not conflicts:
                raise RuntimeError(f"Upstream merge failed: {diagnostic(merged.stderr)}")
            # A separate draft tracks the original upstream .github diff.
            if any(p.startswith(".github/") for p in conflicts) or diff_paths("HEAD", "--", *PROTECTED):
                raise conflict_resolver.policy.ReviewRequired("Update changes fork automation; manual review required")
            Path(VERSION_FILE).write_bytes(merged_gradle.encode("utf-8"))
            conflicts = [p for p in conflicts if p != VERSION_FILE]
            if conflict_resolver.policy.HUNK.search(merged_gradle):
                conflicts.append(VERSION_FILE)
            else:
                git("add", "--", VERSION_FILE)
            prepared = prepare_conflicts(conflicts)
            if prepared:
                resolver = conflict_resolver.Resolver(task=task, revisions=(base, upstream))
                if not resolver.enabled:
                    raise RuntimeError(f"Manual upstream merge required:\n{conflicts}")
                resolver.state.prune_app_repairs(repo, base, upstream, latest=True)
                overview = {"base": base, "upstream": upstream, "summary": diff_summary("HEAD")}
                changed = resolver.repair_update(prepared, overview=overview)
                _, fork_code = release_versions.version_info(git_file(base, VERSION_FILE))
                name, upstream_code = release_versions.version_info(git_file(upstream, VERSION_FILE))
                gradle = utf8_text(Path(VERSION_FILE).read_bytes(), f"file: {VERSION_FILE}")
                updated = release_versions.replace_version_info(gradle, name, max(upstream_code, fork_code + 1))
                Path(VERSION_FILE).write_bytes(updated.encode("utf-8"))
                git("--literal-pathspecs", "add", "--all", "--", *changed, VERSION_FILE)
            if diff_paths("HEAD", "--", *PROTECTED):
                raise conflict_resolver.policy.ReviewRequired("Update changes fork automation; manual review required")
            run("python3", ".github/scripts/check-fork-invariants.py")
            if resolver is not None:
                resolver.assess_update(review_target(base))
            STATE.write_text(json.dumps(next_state, indent=2) + "\n")
            git("add", "--", str(STATE))
            git("commit", "-m", f"Merge upstream {tag}", "-m",
                f"Sumire-Sync-Tree: {git_value('write-tree')}\n"
                f"Sumire-Conflict-Policy: {conflict_resolver.policy.VERSION}")
        except conflict_resolver.BudgetPaused as error:
            if run("git", "rev-parse", "--verify", "MERGE_HEAD", check=False).returncode == 0:
                git("merge", "--abort")
            output(changed="false", paused="true", base=base)
            print(f"::notice::Repair paused: {error}")
            if os.environ.get("GITHUB_STEP_SUMMARY"):
                with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as summary:
                    summary.write("## Repair paused\n\nThe daily API allowance is reached. "
                                  "Saved repairs will be reused on the next scheduled or manual run. "
                                  "No merge or release was started.\n")
            return
        except Exception as error:
            if isinstance(error, conflict_resolver.policy.ReviewRequired):
                context["patch"] = review_patch("HEAD")
            if run("git", "rev-parse", "--verify", "MERGE_HEAD", check=False).returncode == 0:
                git("merge", "--abort")
            raise
        head = git_value("rev-parse", "HEAD")
        git("push", "origin", f"HEAD:refs/heads/{branch}")
    if resolver is not None:
        resolver.finish()
    if pulls is None:
        pulls = api(pulls_url)
    if pulls:
        if len(pulls) != 1 or pulls[0]["state"] != "open":
            raise RuntimeError("Update PR was closed; review it before retrying")
        pr = pulls[0]["number"]
    else:
        body = (f"## Upstream update\n\nMerge [{tag}](https://github.com/{UPSTREAM}/releases/tag/{tag}) "
                f"into `{BASE}`, preserving the clipboard sync bridge and fork application ID.\n\n"
                f"Upstream: `{upstream}`\nBase: `{base}`\n\n"
                "The Validate and publish upstream update workflow runs the Lite debug build, all app unit tests, "
                "Lint and fork invariant checks before merging this exact revision. "
                "Full debug build, unit tests, Lint, dictionary checks, Mushroom device regression and Nazuna "
                "APK and emulator checks also run before merging. Failed validation starts a separate bounded repair run.\n\n"
                "Use a merge commit to preserve upstream ancestry.\n")
        with tempfile.NamedTemporaryFile(mode="w", suffix=".md") as file:
            file.write(body)
            file.flush()
            run("gh", "pr", "create", "--repo", repo, "--base", BASE, "--head", branch,
                "--title", f"Merge upstream {tag}", "--body-file", file.name)
        pr = api(f"repos/{repo}/pulls?state=open&base={BASE}&head={repo.split('/')[0]}:{branch}")[0]["number"]
    output(changed="true", paused="false", head=head, base=base, pr=pr, full_validation="true")
    print(f"Prepared https://github.com/{repo}/pull/{pr} at {head}")


def review_outcome(context, url):
    output(changed="false", paused="false", review_required="true", full_validation="false", base=context["base"])
    print(f"::notice::Upstream update awaits human review: {url}")
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as summary:
            summary.write(f"## Human review required\n\n{url}\n\nNo merge or release was started.\n")


def main():
    context = {}
    try:
        failed_run = os.environ.get("SUMIRE_FAILED_VALIDATION_RUN")
        if failed_run:
            validation_repair.resume(SimpleNamespace(**globals()), failed_run, context)
        else:
            prepare(context)
    except conflict_resolver.policy.ReviewRequired as error:
        if "upstream" not in context:
            raise
        # Failed CI refers to an immutable candidate, even after local repair edits.
        if "candidate" in context:
            context["patch"] = review_patch(context["base"], context["candidate"])
        issue = upstream_review.record(context["repo"], context["base"], context["upstream"],
                                       context["tag"], str(error), context.get("patch", b""))
        review_outcome(context, issue["html_url"])


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as error:
        raise SystemExit(f"Command failed: {error.cmd}\n{diagnostic(error.stderr)}") from error
