"""Worktree bookkeeping for tasks.py: `land` and `sync`.

land: from a linked worktree, bring its commits to the main branch on the
remote, update the main checkout, then remove the worktree and its branch.
sync: update the main checkout from its upstream and remove the worktrees
that landed and are idle.

Nothing here forces: no --force, no reset, no stash. A conflict outside the
generated index aborts the merge and leaves everything as it was.
"""

import os
import subprocess
import sys
import time
from pathlib import Path

import tasks

IDLE_MINUTES = 60
PUSH_TRIES = 3
WORKTREES = Path(".claude") / "worktrees"


class Stop(Exception):
    """A state the user or the session has to settle; the text says which."""


def git(cwd, *args, ok=False):
    """Output of a git command; Stop on failure, or None with ok=True."""
    done = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, encoding="utf-8")
    if done.returncode == 0:
        return done.stdout.strip()
    if ok:
        return None
    lines = (done.stderr or done.stdout).strip().splitlines() or ["no output"]
    raise Stop(f"git {args[0]} failed: {lines[0]}")


def listed(cwd):
    """Every checkout of the repo, the main one first: path, branch, locked."""
    out = []
    for line in git(cwd, "worktree", "list", "--porcelain").splitlines():
        key, _, value = line.partition(" ")
        if key == "worktree":
            out.append({"path": Path(value).resolve(), "branch": None, "locked": False, "bare": False})
        elif key == "branch":
            out[-1]["branch"] = value.removeprefix("refs/heads/")
        elif key in ("locked", "bare"):
            out[-1][key] = True
    return out


def main_checkout(cwd):
    main = listed(cwd)[0]
    if main["bare"] or main["branch"] is None:
        raise Stop("the main checkout is not on a branch")
    upstream = git(main["path"], "rev-parse", "--abbrev-ref", "@{u}", ok=True)
    if upstream is None:
        raise Stop(f"{main['branch']} has no upstream")
    remote = git(main["path"], "config", f"branch.{main['branch']}.remote")
    target = git(main["path"], "config", f"branch.{main['branch']}.merge").removeprefix("refs/heads/")
    return main["path"], main["branch"], upstream, remote, target


def dirty(cwd, untracked=True):
    return git(cwd, "status", "--porcelain", "--untracked-files=" + ("normal" if untracked else "no"))


def contains(cwd, new, old):
    """True when `new` already has every commit of `old`."""
    return git(cwd, "merge-base", "--is-ancestor", old, new, ok=True) is not None


def _hand_written(text):
    head, mark, rest = text.partition(tasks.INDEX_START)
    return head + rest.partition(tasks.INDEX_END)[2] if mark else text


def _settle_index(cwd):
    """Settle a merge whose only conflicts are in the generated indexes; False if another conflict is left."""
    done_index = f"tasks/{tasks.DONE.folder}/{tasks.DONE_INDEX}"
    files = git(cwd, "diff", "--name-only", "--diff-filter=U").splitlines()
    if not files or set(files) - {"TASKS.md", done_index}:
        return False
    for name in files:
        base, ours, theirs = (git(cwd, "show", f":{n}:{name}", ok=True) for n in (1, 2, 3))
        if ours is None or theirs is None:
            return False
        side = "--ours"
        if name == "TASKS.md":
            b, o, t = (_hand_written(x or "") for x in (base, ours, theirs))
            if o != t and b == o:
                side = "--theirs"
            elif o != t and b != t:
                return False
        git(cwd, "checkout", side, "--", name)
    tasks.refresh_index(tasks.Board(cwd))
    git(cwd, "add", "--", *files)
    git(cwd, "commit", "--no-edit")
    return True


def merge(cwd, ref):
    if git(cwd, "merge", "--no-edit", ref, ok=True) is not None:
        # Two sides that each moved a task can merge cleanly into a stale index.
        tasks.refresh_index(tasks.Board(cwd))
        if dirty(cwd, untracked=False):
            git(cwd, "commit", "-am", "Tasks: index after the merge")
        return
    files = git(cwd, "diff", "--name-only", "--diff-filter=U").splitlines()
    try:
        settled = _settle_index(cwd)
    except Stop:
        settled = False
    if not settled:
        git(cwd, "merge", "--abort", ok=True)
        raise Stop(f"conflict with {ref}, merge aborted: {', '.join(files) or 'git refused the merge'}")


def check(cwd):
    tool = Path(tasks.__file__)
    done = subprocess.run([sys.executable, str(tool), "--root", str(cwd), "check"],
                          capture_output=True, text=True, encoding="utf-8")
    if done.returncode:
        raise Stop("`taskflow check` fails after the merge:\n" + (done.stdout or done.stderr).strip())


def update_main(main, upstream, wait):
    """Bring the main checkout to its upstream. One line that says what happened."""
    if contains(main, "HEAD", upstream):
        return "main checkout: up to date"
    lock = tasks.lock_path(main)
    if not tasks.acquire_lock(lock, f"pid {os.getpid()}: taskflow sync", wait * 60):
        return "main checkout: NOT updated, a suite is running; the next `taskflow sync` does it"
    try:
        if contains(main, upstream, "HEAD"):
            if git(main, "merge", "--ff-only", upstream, ok=True) is None:
                return "main checkout: NOT updated, uncommitted files are in the way"
            return f"main checkout: updated to {git(main, 'rev-parse', '--short', 'HEAD')}"
        if dirty(main, untracked=False):
            return "main checkout: NOT updated, it has its own commits and uncommitted files"
        merge(main, upstream)
        return "main checkout: merged with the remote; run the suite before you push"
    finally:
        lock.unlink(missing_ok=True)


def remove(main, tree):
    """Remove a landed worktree. git itself refuses when files are modified or untracked."""
    git(main, "worktree", "remove", str(tree["path"]))
    # -d compares with the upstream of the branch or with HEAD, and both can be behind: the caller proved that it landed.
    git(main, "branch", "-D", tree["branch"])
    return f"removed: {tree['path'].name} (branch {tree['branch']})"


def _idle_minutes(tree):
    log = git(tree["path"], "rev-parse", "--path-format=absolute", "--git-path", "logs/HEAD", ok=True)
    try:
        return (time.time() - Path(log).stat().st_mtime) / 60
    except (OSError, TypeError):
        return 0.0


def prune(main, upstream, idle, here):
    out = []
    for tree in listed(main)[1:]:
        path, branch = tree["path"], tree["branch"]
        if not path.is_relative_to((main / WORKTREES).resolve()) or not path.is_dir() or branch is None:
            continue
        if tree["locked"] or here.is_relative_to(path) or not contains(main, upstream, branch):
            continue
        # A branch that never moved is a worktree somebody just made, not one that landed.
        moves = (git(main, "reflog", "show", "--format=%H", branch, ok=True) or "").splitlines()
        if len(set(moves)) < 2 or _idle_minutes(tree) < idle:
            continue
        if dirty(path):
            out.append(f"kept: {path.name} landed, but it has uncommitted files")
            continue
        try:
            out.append(remove(main, tree))
        except Stop as exc:
            out.append(f"kept: {path.name}: {exc}")
    return out


def cmd_sync(board, args):
    try:
        main, _, upstream, remote, _ = main_checkout(board.root)
        git(main, "fetch", "--quiet", remote)
        print(update_main(main, upstream, args.wait))
        for line in prune(main, upstream, args.idle, Path.cwd().resolve()):
            print(line)
    except Stop as exc:
        print(f"sync stopped: {exc}", file=sys.stderr)
        return 1
    return 0


def cmd_land(board, args):
    try:
        here = Path(git(board.root, "rev-parse", "--show-toplevel")).resolve()
        main, branch, upstream, remote, target = main_checkout(here)
        tree = next(t for t in listed(here) if t["path"] == here)
        if here == main:
            raise Stop("this is the main checkout: use `taskflow sync`")
        if tree["branch"] is None:
            raise Stop("this worktree is not on a branch")
        if dirty(here):
            raise Stop("commit first, these files are not committed:\n" + dirty(here))
        for attempt in range(PUSH_TRIES):
            git(here, "fetch", "--quiet", remote)
            if contains(here, upstream, "HEAD"):
                print(f"nothing to push: {upstream} has every commit")
                break
            if not contains(here, "HEAD", upstream):
                merge(here, upstream)
            check(here)
            try:
                git(here, "push", "--quiet", remote, f"HEAD:refs/heads/{target}")
                print(f"pushed to {upstream}: {git(here, 'rev-parse', '--short', 'HEAD')}")
                break
            except Stop:
                # Another session can push between the fetch and the push.
                if attempt == PUSH_TRIES - 1:
                    raise
        git(here, "fetch", "--quiet", remote)
    except Stop as exc:
        print(f"not landed: {exc}", file=sys.stderr)
        return 1
    # The work is safe on the remote from here on.
    code = 0
    try:
        print(update_main(main, upstream, args.wait))
    except Stop as exc:
        print(f"main checkout: NOT updated: {exc}", file=sys.stderr)
        code = 1
    if args.keep or tree["locked"]:
        print(f"kept: {here.name}")
        return code
    try:
        os.chdir(main)  # a process cannot stay in the folder it removes
        print(remove(main, tree))
        print(f"continue in {main}")
    except Stop as exc:
        print(f"kept: {here.name}: {exc}", file=sys.stderr)
        code = 1
    return code
