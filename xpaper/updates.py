"""Check GitHub for a newer XPaper, and update this folder to it.

Checking makes one request: GET https://api.github.com/repos/<REPO>/releases/latest (no account,
nothing about the library; GitHub sees the IP address and the User-Agent "XPaper/<version>").

XPaper runs straight from its git checkout, so updating means: fetch the release's tag from
https://github.com/<REPO> with git and fast-forward this checkout to it. Git checks every object
it receives against its hash. Nothing is changed when files in the folder were edited by hand
or the local history has commits the release does not have. The library (~/.xpaper) is never
touched. Python and page changes take effect when the server restarts; a change to the window
app (macapp.swift / macapp.py) also needs `xpaper install-app`, which the app runs on relaunch.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import REPO, __version__, store

API_URL = f"https://api.github.com/repos/{REPO}/releases/latest"
RELEASES_URL = f"https://github.com/{REPO}/releases/latest"
GIT_URL = os.environ.get("XPAPER_UPDATE_GIT") or f"https://github.com/{REPO}.git"   # tests: a local repo
AUTO_INTERVAL_H = 20          # the automatic check runs at most about once a day
ROOT = Path(__file__).resolve().parent.parent
APP_FILES = ("xpaper/macapp.swift", "xpaper/macapp.py")
SKILL_FILE = "xpaper/skill/SKILL.md"


def parse_version(text):
    """'v1.2.10' -> (1, 2, 10); None if there is no version number in the text."""
    match = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", str(text or ""))
    return tuple(int(group or 0) for group in match.groups()) if match else None


def is_newer(latest, current) -> bool:
    a, b = parse_version(latest), parse_version(current)
    return bool(a and b and a > b)


def current_version() -> str:
    """The running version. XPAPER_FAKE_VERSION pretends to be older (for testing updates)."""
    return os.environ.get("XPAPER_FAKE_VERSION") or __version__


def notes_excerpt(body, max_lines=8) -> str:
    """First lines of the release notes as plain text (Markdown markup dropped)."""
    lines = []
    for line in str(body or "").splitlines():
        text = line.strip()
        if text.startswith("---"):
            break
        if not text or text.startswith("|"):
            continue
        text = re.sub(r"^#+\s*", "", text)
        text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
        text = re.sub(r"`([^`]*)`", r"\1", text)
        text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
        lines.append(text)
        if len(lines) >= max_lines:
            lines.append("…")
            break
    return "\n".join(lines)


def interpret(payload: bytes, current=None) -> dict:
    """The API answer as {ok, newer, latest, tag, current, page, notes} (or ok=False, error)."""
    current = current or current_version()
    try:
        data = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return {"ok": False, "error": "GitHub 返回的内容无法解析"}
    tag = data.get("tag_name") if isinstance(data, dict) else None
    if not tag or parse_version(tag) is None:
        message = data.get("message") if isinstance(data, dict) else None
        return {"ok": False, "error": message or "没有找到发布版本"}
    page = str(data.get("html_url") or "")
    if not page.startswith(f"https://github.com/{REPO}/"):
        page = RELEASES_URL
    return {"ok": True, "newer": is_newer(tag, current), "latest": tag.lstrip("vV"), "tag": tag,
            "current": current, "page": page, "notes": notes_excerpt(data.get("body"))}


def check(timeout: float = 12) -> dict:
    """Ask GitHub for the latest release. Adds can_install / why when a newer one exists."""
    request = urllib.request.Request(API_URL, headers={
        "Accept": "application/vnd.github+json", "User-Agent": f"XPaper/{__version__}"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as reply:
            result = interpret(reply.read())
    except urllib.error.HTTPError as exc:
        if exc.code == 403:
            message = "GitHub 暂时限制了访问次数（每小时 60 次），请稍后再试"
        elif exc.code == 404:
            message = "还没有发布版本"
        else:
            message = f"GitHub 返回错误 {exc.code}"
        result = {"ok": False, "error": message}
    except (urllib.error.URLError, OSError, ValueError) as exc:
        reason = getattr(exc, "reason", None) or exc
        result = {"ok": False, "error": f"连不上 GitHub（{reason}）"}
    result["checked"] = time.time()
    if result.get("newer"):
        result["can_install"], result["why"] = can_install()
    return result


# ── when it was last checked (a small file, so the library's revision does not change) ──

def _stamp() -> Path:
    return store.home() / "update-check.json"


def last_checked() -> float:
    try:
        return float(json.loads(_stamp().read_text("utf-8")).get("checked", 0))
    except (OSError, ValueError, AttributeError):
        return 0.0


def remember_check(when: float) -> None:
    try:
        _stamp().parent.mkdir(parents=True, exist_ok=True)
        _stamp().write_text(json.dumps({"checked": when}), "utf-8")
    except OSError:
        pass


def due() -> bool:
    return time.time() - last_checked() >= AUTO_INTERVAL_H * 3600


# ── installing ──────────────────────────────────────────────────────────────

def _git(*args, timeout: float = 60) -> subprocess.CompletedProcess:
    git = shutil.which("git") or "/usr/bin/git"
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"}
    return subprocess.run([git, "-C", str(ROOT), *args], capture_output=True, text=True,
                          timeout=timeout, env=env, stdin=subprocess.DEVNULL)


def _tail(result: subprocess.CompletedProcess) -> str:
    lines = (result.stderr or result.stdout or "").strip().splitlines()
    return lines[-1] if lines else f"git 退出码 {result.returncode}"


def can_install():
    """(True, "") if this folder can update itself in place, else (False, reason in Chinese)."""
    if not (ROOT / ".git").exists():
        return False, "这份 XPaper 不是用 git clone 下载的"
    if sys.platform == "darwin":
        try:   # without the developer tools /usr/bin/git only offers to install them
            if subprocess.run(["xcode-select", "-p"], capture_output=True).returncode != 0:
                return False, "需要 Apple 命令行开发者工具（xcode-select --install）"
        except OSError:
            return False, "需要 Apple 命令行开发者工具（xcode-select --install）"
    try:
        status = _git("status", "--porcelain", "--untracked-files=no", timeout=20)
    except (OSError, subprocess.SubprocessError):
        return False, "无法运行 git"
    if status.returncode != 0:
        return False, "无法读取 git 状态：" + _tail(status)
    if status.stdout.strip():
        return False, "XPaper 文件夹里有改动过的文件，请用 git 自己更新"
    return True, ""


def install(tag: str) -> dict:
    """Fast-forward this checkout to the release tag. Returns {changed, app, skill, tag}."""
    if not re.fullmatch(r"v?\d+\.\d+(\.\d+)?", tag or ""):
        raise store.XPaperError(f"版本号不对：{tag}")
    ok, why = can_install()
    if not ok:
        raise store.XPaperError(why)
    try:
        fetched = _git("fetch", "--quiet", "--no-tags", GIT_URL, f"+refs/tags/{tag}:refs/tags/{tag}", timeout=180)
        if fetched.returncode != 0:
            raise store.XPaperError("从 GitHub 取回新版本失败：" + _tail(fetched))
        old = _git("rev-parse", "HEAD").stdout.strip()
        new = _git("rev-parse", f"refs/tags/{tag}^{{commit}}").stdout.strip()
        if not old or not new:
            raise store.XPaperError("找不到新版本的提交")
        if _git("merge-base", "--is-ancestor", new, old).returncode == 0:
            changed = []                                          # already has it
        elif _git("merge-base", "--is-ancestor", old, new).returncode != 0:
            raise store.XPaperError("本地有发布版本里没有的提交，没有自动更新；请用 git 自己合并")
        else:
            merged = _git("merge", "--ff-only", "--quiet", f"refs/tags/{tag}")
            if merged.returncode != 0:
                raise store.XPaperError("更新没有完成：" + _tail(merged))
            changed = _git("diff", "--name-only", old, new).stdout.split()
    except subprocess.TimeoutExpired:
        raise store.XPaperError("连接 GitHub 超时，没有更新") from None
    except OSError as exc:
        raise store.XPaperError(f"无法运行 git：{exc}") from None
    skill = SKILL_FILE in changed and _refresh_skill()
    return {"changed": changed, "app": any(path in APP_FILES for path in changed), "skill": skill, "tag": tag}


def _refresh_skill() -> bool:
    """Rewrite the Claude Code skill if it was installed, so it describes the new version."""
    target = Path.home() / ".claude" / "skills" / "xpaper" / "SKILL.md"
    if not target.exists():
        return False
    try:
        subprocess.run([sys.executable, str(ROOT / "bin" / "xpaper"), "install-skill"],
                       capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return False
    return True


def restart_command() -> list:
    """How to start this server again from the (updated) folder, same arguments."""
    return [sys.executable, str(ROOT / "bin" / "xpaper"), *sys.argv[1:]]
