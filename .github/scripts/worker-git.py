"""Export selected history and the merge index to a disposable Git database."""

import os
import re
import subprocess


def export(workspace, home, base, upstream):
    """Keep the copied working files (including conflicts) exactly as supplied."""
    # No inherited checkout/config overrides, templates, replacement refs or hooks.
    env = dict(PATH=os.defpath, HOME=str(home), GIT_CONFIG_NOSYSTEM="1",
               GIT_CONFIG_GLOBAL=os.devnull, GIT_NO_REPLACE_OBJECTS="1")

    def git(*args, cwd=None, data=None):
        return subprocess.run(["git", *args], input=data, cwd=cwd, env=env, check=True,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout

    head = git("rev-parse", "HEAD").decode("ascii").strip()
    refs = {"HEAD": head, "refs/heads/review-base": base, "refs/heads/upstream-release": upstream}
    for sha in refs.values():
        if not re.fullmatch("[0-9a-f]{40}", sha) or git("cat-file", "-t", sha) != b"commit\n":
            raise ValueError("Expected an exact commit for worker history")

    # Export stage entries, not the checkout's binary index (which can point to
    # shared indexes or carry extensions). Include auto-merged and staged blobs
    # that are not reachable from a commit. Gitlinks belong to separate repos.
    entries = git("ls-files", "--stage", "-z")
    objects = {sha.encode() for sha in refs.values()}
    for entry in entries.split(b"\0"):
        if entry:
            mode, oid, _ = entry.partition(b"\t")[0].split()
            if mode != b"160000":
                objects.add(oid)

    database = workspace / ".git"
    if os.path.lexists(database):
        raise ValueError("Worker must start without Git metadata")
    git("init", "--quiet", "--template=", cwd=workspace)
    # Write a self-contained pack. No local clone, hard links or alternates.
    git("pack-objects", "--revs", "--window=0", "--quiet",
        str(database / "objects/pack/pack"), data=b"\n".join(sorted(objects)) + b"\n")
    git("config", "core.logAllRefUpdates", "false", cwd=workspace)
    git("config", "core.hooksPath", os.devnull, cwd=workspace)
    for name, sha in refs.items():
        git("update-ref", "--no-deref", name, sha, cwd=workspace)
    git("update-index", "-z", "--index-info", cwd=workspace, data=entries)
    # The final review names the exact staged tree, including new repair blobs.
    if not git("ls-files", "--unmerged", cwd=workspace):
        git("write-tree", cwd=workspace)
    # The worker runs as a separate UID. Trust only this fresh, parent-owned copy.
    git("config", "--file", str(home / ".gitconfig"), "safe.directory", str(workspace))
