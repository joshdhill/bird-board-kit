"""Keeps a public copy of the bird board up to date on GitHub Pages.

Run by the 15-minute rebuild (run_board.bat) once github-publish.txt exists.
It builds the public copy (no place name, no sunrise/sunset), compares it
with what is on GitHub and uploads only what changed, as one commit. A page
build on GitHub takes about a minute. The public copy is meant to be slow: the
screens at home get live data straight from this PC and never wait for GitHub.
New birds are batched into one push at most every 5 minutes, a changed count is
pushed at most every 30 minutes, and there is always a refresh within an hour
so the "updated" time stays fresh. A new day or a new page layout goes up at
once. GitHub Pages allows about 10 page builds an hour, so no more than 6 go
out in any hour.

github-publish.txt (in this folder) holds, one per line:
    yourname/bird-board           <- the repository
    github_pat_xxxxxxxx           <- a token that can write to that repository
    place: Your Town, State       <- optional; leave this line out to hide the place
The token is only ever sent to api.github.com. It is never printed or logged.
Everything that happens is written to publish-log.txt. Standard library only.

Deploys: GitHub's built-in branch deploy fails now and then (a Pages server
error, a deploy that hangs, or a new push landing while the last deploy is
still running) and emails a "Run failed" notice each time. So this script also
keeps .github/workflows/pages.yml in the repository and switches Pages to
deploy with it: that workflow queues behind a running deploy and retries
GitHub's hiccups. If the token is not allowed to do either step, the old
branch deploy carries on, the log says which permission is missing, and
pushes simply wait while a branch deploy is still running.
"""

import base64
import calendar
import hashlib
import json
import os
import sys
import time
import traceback
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.environ.get("BIRDBOARD_GH_CONFIG") or os.path.join(HERE, "github-publish.txt")
STATE = os.environ.get("BIRDBOARD_GH_STATE") or os.path.join(HERE, "publish-state.json")
LOG = os.environ.get("BIRDBOARD_GH_LOG") or os.path.join(HERE, "publish-log.txt")
LINK = os.path.join(HERE, "public-link.txt")
API = os.environ.get("BIRDBOARD_GH_API", "https://api.github.com").rstrip("/")
FRESH_SECONDS = 55 * 60
HOUR = 3600
DAY = 24 * HOUR
MAX_PER_HOUR = 6          # GitHub Pages' soft limit is 10 builds an hour; stay well under it
ROUTINE_PER_HOUR = 2      # count-only updates stop here, so a new bird can always get through
ROUTINE_GAP = 30 * 60     # and are at least this far apart
BIRD_GAP = 5 * 60         # new birds are batched: one push per this many seconds
WORKFLOW_PATH = ".github/workflows/pages.yml"
WORKFLOW_FILE = os.path.join(HERE, "pages-workflow.yml")
sys.path.insert(0, HERE)


def log(msg):
    line = time.strftime("%Y-%m-%d %H:%M:%S  ") + msg
    print(line)
    try:
        if os.path.exists(LOG) and os.path.getsize(LOG) > 100000:
            with open(LOG, "r", encoding="utf-8", errors="replace") as f:
                keep = f.read().splitlines()[-150:]
            with open(LOG, "w", encoding="utf-8") as f:
                f.write("\n".join(keep) + "\n")
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def read_config():
    lines = []
    with open(CONFIG, "r", encoding="utf-8-sig") as f:
        for raw in f:
            raw = raw.strip()
            if raw and not raw.startswith("#"):
                lines.append(raw)
    if len(lines) < 2:
        raise ValueError("github-publish.txt needs the repository on line 1 and the token on line 2")
    repo = lines[0]
    for junk in ("https://github.com/", "http://github.com/", "github.com/"):
        if repo.lower().startswith(junk):
            repo = repo[len(junk):]
    repo = repo.rstrip("/")
    if repo.endswith(".git"):
        repo = repo[:-4]
    if repo.count("/") != 1:
        raise ValueError("line 1 of github-publish.txt should look like  yourname/bird-board")
    token = lines[1]
    place = ""
    for extra in lines[2:]:
        if extra.lower().startswith("place:"):
            place = extra.split(":", 1)[1].strip()
    return repo, token, place


class Hub:
    def __init__(self, repo, token):
        self.repo = repo
        self.token = token

    def call(self, method, path, body=None):
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(API + path, data=data, method=method)
        req.add_header("Authorization", "Bearer " + self.token)
        req.add_header("Accept", "application/vnd.github+json")
        req.add_header("X-GitHub-Api-Version", "2022-11-28")
        req.add_header("User-Agent", "bird-board-publisher")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=90) as resp:
                raw = resp.read()
                code = resp.status
        except urllib.error.HTTPError as err:
            raw = err.read()
            code = err.code
        try:
            return code, (json.loads(raw.decode("utf-8")) if raw else {})
        except ValueError:
            return code, {"raw": raw[:200].decode("utf-8", "replace")}

    def need(self, method, path, body=None, ok=(200, 201)):
        code, js = self.call(method, path, body)
        if code not in ok:
            raise RuntimeError("GitHub said %d for %s %s: %s" % (
                code, method, path.split("?")[0], str(js.get("message", js))[:160]))
        return js


def blob_sha(data):
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def load_state():
    try:
        with open(STATE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(state):
    try:
        with open(STATE, "w", encoding="utf-8") as f:
            json.dump(state, f)
    except OSError:
        pass


def species_key(sig):
    """The signature without the counts: it changes when a new bird is heard, the
    day changes or the page's own code changes, not when a count goes up."""
    try:
        data = json.loads(sig)
        return json.dumps([data[0], data[1]] + [[e[0], e[2], e[3]] for e in data[2:]])
    except (ValueError, TypeError, IndexError, KeyError):
        return sig


def head(key):
    """The page code and the date from a species_key: if either changed, it is a
    new layout or a new day, which goes up at once instead of being batched."""
    try:
        data = json.loads(key)
        return [data[0], data[1]]
    except (ValueError, TypeError, IndexError, KeyError):
        return key


def decide(state, repo, sig, now, force=False):
    """(publish?, why). Keeps the public site under GitHub's build limit."""
    if force:
        return True, "forced"
    hist = [t for t in state.get("history", []) if now - t < HOUR]
    same_repo = state.get("repo") == repo
    changed = not same_repo or state.get("sig") != sig
    stale = now - state.get("pushed", 0) >= FRESH_SECONDS
    if not changed and not stale:
        return False, "nothing new"
    old_key = species_key(state.get("sig") or "")
    urgent = not same_repo or old_key != species_key(sig)
    if urgent:
        if len(hist) >= MAX_PER_HOUR:
            return False, "waiting for room (%d builds in the last hour)" % len(hist)
        if same_repo and head(old_key) == head(species_key(sig)) and now - state.get("pushed", 0) < BIRD_GAP:
            return False, "batching new birds; last push was under 5 minutes ago"
        return True, "new bird or page"
    if len(hist) >= ROUTINE_PER_HOUR:
        return False, "counts only; hourly allowance used (%d)" % len(hist)
    if now - state.get("pushed", 0) < ROUTINE_GAP:
        return False, "counts only; last push was under 30 minutes ago"
    return True, "counts" if changed else "hourly refresh"


def build_site(place):
    import build_live_board as B
    if not B.PLATES:
        raise RuntimeError("plates.json is missing or empty")
    db_path = B.find_db(None, deep=False)[0]
    if not db_path:
        raise RuntimeError("could not find birdnet.db")
    return B.site_files(db_path, HERE, os.path.join(HERE, "cutouts"), place)


def workflow_bytes():
    try:
        with open(WORKFLOW_FILE, "rb") as f:
            return f.read().replace(b"\r\n", b"\n")
    except OSError:
        return None


def branch_deploy_busy(hub, repo):
    """True while GitHub's branch deploy is still building the last push.
    Pushing then is what made 'in progress deployment' failures."""
    code, js = hub.call("GET", "/repos/%s/pages/builds/latest" % repo)
    if code != 200 or (js.get("status") or "") not in ("queued", "building"):
        return False
    # A build whose deploy failed can be left showing "building" for good, so
    # only a recent one counts (GitHub gives up on a deploy after 10 minutes).
    try:
        started = calendar.timegm(time.strptime(js.get("created_at", "")[:19], "%Y-%m-%dT%H:%M:%S"))
    except (TypeError, ValueError):
        return False
    return time.time() - started < 12 * 60


def use_workflow(hub, repo, state):
    """Switch Pages to deploy from pages.yml (once the file is on GitHub)."""
    if state.get("pages_mode") == "workflow" or time.time() - state.get("switch_blocked", 0) < DAY:
        return
    code, js = hub.call("GET", "/repos/%s/pages" % repo)
    if code == 200 and js.get("build_type") == "workflow":
        state["pages_mode"] = "workflow"
        return
    code, js = hub.call("PUT", "/repos/%s/pages" % repo, {"build_type": "workflow"})
    if code in (200, 204):
        state["pages_mode"] = "workflow"
        log("Switched GitHub Pages to the retrying deploy (pages.yml).")
    else:
        state["switch_blocked"] = time.time()   # try again tomorrow, in case the token changes
        log("Could not switch GitHub Pages to the retrying deploy (%d: %s). The token "
            "needs 'Pages: Read and write'. The usual branch deploy keeps working."
            % (code, str(js.get("message", ""))[:120]))


def publish(force=False):
    if not os.path.exists(CONFIG):
        return 0                       # not set up yet: nothing to do
    repo, token, place = read_config()
    state = load_state()
    files, sig = build_site(place)
    now = time.time()
    go, why = decide(state, repo, sig, now, force)
    if not go:
        if why.startswith("waiting") and now - state.get("waited", 0) > 600:
            log("Holding back a push: " + why + ".")
            state["waited"] = now
            save_state(state)
        return 0
    hub = Hub(repo, token)
    info = hub.need("GET", "/repos/" + repo)
    if not info.get("permissions", {}).get("push", True):
        raise RuntimeError("this token can read %s but not write to it" % repo)
    branch = info.get("default_branch") or "main"
    code, ref = hub.call("GET", "/repos/%s/git/ref/heads/%s" % (repo, branch))
    if code in (404, 409):             # brand-new empty repository: make the first commit
        log("The repository is empty; making its first commit.")
        hub.need("PUT", "/repos/%s/contents/.nojekyll" % repo, {
            "message": "Start the bird board",
            "content": base64.b64encode(b"\n").decode("ascii")})
        code, ref = hub.call("GET", "/repos/%s/git/ref/heads/%s" % (repo, branch))
    if code != 200:
        raise RuntimeError("could not read branch %s (%d)" % (branch, code))
    head = ref["object"]["sha"]
    if state.get("pages_mode") != "workflow" and not force and branch_deploy_busy(hub, repo):
        log("GitHub is still deploying the last push; trying again on the next run.")
        return 0
    wf = None if now - state.get("workflow_blocked", 0) < DAY else workflow_bytes()
    if wf is not None:
        files = dict(files)
        files[WORKFLOW_PATH] = wf
    commit = hub.need("GET", "/repos/%s/git/commits/%s" % (repo, head))
    base_tree = commit["tree"]["sha"]
    tree = hub.need("GET", "/repos/%s/git/trees/%s?recursive=1" % (repo, base_tree))
    remote = {t["path"]: t["sha"] for t in tree.get("tree", []) if t.get("type") == "blob"}
    if wf is not None and state.get("pages_ok") and remote.get(WORKFLOW_PATH) == blob_sha(wf):
        # The deploy file went up on an earlier run; switching now, before this
        # push, means only the new workflow deploys it.
        use_workflow(hub, repo, state)
    changed = [p for p, data in sorted(files.items()) if remote.get(p) != blob_sha(data)]
    if changed:
        entries = []
        for path in changed:
            blob = hub.need("POST", "/repos/%s/git/blobs" % repo, {
                "content": base64.b64encode(files[path]).decode("ascii"),
                "encoding": "base64"})
            entries.append({"path": path, "mode": "100644", "type": "blob", "sha": blob["sha"]})
        msg = "Bird board " + time.strftime("%Y-%m-%d %H:%M")

        def try_commit(items):
            code, js = hub.call("POST", "/repos/%s/git/trees" % repo,
                                {"base_tree": base_tree, "tree": items})
            if code not in (200, 201):
                return code, js
            code, js = hub.call("POST", "/repos/%s/git/commits" % repo, {
                "message": msg, "tree": js["sha"], "parents": [head]})
            if code not in (200, 201):
                return code, js
            code, js = hub.call("PATCH", "/repos/%s/git/refs/heads/%s" % (repo, branch),
                                {"sha": js["sha"]})
            return (200 if code == 200 else code), js

        code, js = try_commit(entries)
        if code != 200 and WORKFLOW_PATH in changed:
            # GitHub refuses workflow files from tokens without the Workflows
            # permission: send the board without it and stay on the branch deploy.
            state["workflow_blocked"] = now   # try again tomorrow, in case the token changes
            log("GitHub would not take the retrying deploy file (%d: %s). The token needs "
                "'Workflows: Read and write'. Publishing without it."
                % (code, str(js.get("message", ""))[:120]))
            save_state(state)
            entries = [e for e in entries if e["path"] != WORKFLOW_PATH]
            changed = [p for p in changed if p != WORKFLOW_PATH]
            if not entries:
                state.update({"repo": repo, "sig": sig, "pushed": now})
                save_state(state)
                return 0
            code, js = try_commit(entries)
        if code != 200:
            raise RuntimeError("GitHub said %d while saving the commit: %s"
                               % (code, str(js.get("message", js))[:160]))
        state["history"] = [t for t in state.get("history", []) if now - t < HOUR] + [now]
        log("Published %d changed file(s) of %d (%s)." % (len(changed), len(files), why))
    else:
        log("Nothing changed on GitHub.")
    owner, name = repo.split("/")
    url = "https://%s.github.io/%s/" % (owner.lower(), name)
    if not state.get("pages_ok"):
        code, _ = hub.call("GET", "/repos/%s/pages" % repo)
        if code == 200:
            state["pages_ok"] = True
        else:
            code, js = hub.call("POST", "/repos/%s/pages" % repo,
                                {"source": {"branch": branch, "path": "/"}})
            if code in (201, 409):
                state["pages_ok"] = True
                log("Turned on GitHub Pages.")
            else:
                log("Could not turn on GitHub Pages automatically (%d). On GitHub open the "
                    "repository > Settings > Pages > Deploy from a branch > %s / (root) > Save."
                    % (code, branch))
    state.update({"repo": repo, "sig": sig, "pushed": now})
    save_state(state)
    try:
        with open(LINK, "w", encoding="utf-8") as f:
            f.write("Your public bird board link (it can take a minute or two to appear the first time):\n\n"
                    "  %s\n" % url)
    except OSError:
        pass
    return 0


def main():
    try:
        return publish(force="--force" in sys.argv)
    except Exception as exc:          # never let this get in the way of the rebuild
        log("FAILED: %s" % exc)
        if "--trace" in sys.argv:
            traceback.print_exc()
        return 1


if __name__ == "__main__":
    sys.exit(main())
