"""Artifact extraction.

Corvid keys on the *artifact* -- the thing a call was about (a file, a unit,
a port, a URL, a skill, a query) -- not on the call. A call is an event; the
artifact is what recurs across sessions. Two sessions that both read
`config.yaml` are the same fact, even though the calls share nothing.

Extraction returns normalised (kind, key) pairs, most specific first.
"""

import json
import os
import re

HOME = os.path.expanduser("~")

_PATH_EXT = (
    "md|py|json|ya?ml|toml|ini|cfg|conf|service|socket|timer|sh|bash|zsh|lua|qml|ts|tsx|js|jsx"
    "|sql|db|sqlite|csv|log|txt|html|css|svg|excalidraw|canvas|base|docx|pdf|epub|png|jpe?g|webp"
    "|mp4|mp3|wav|nix|rs|go|c|h|cpp|hpp|java|kt|rb|pl|php|xml|lock|env|gitignore"
)

_RE_UNIT = re.compile(r"(?<![\w.-])([A-Za-z0-9@:_-]+\.(?:service|socket|timer|scope))\b")
_RE_URL = re.compile(r"https?://[^\s\"'`<>)\]]+")
_RE_PORT = re.compile(r"(?:\bport\s+|--port[= ]|:|localhost:)(\d{2,5})\b")
_RE_ABS_PATH = re.compile(r"(?<![\w/:.~-])((?:~|\.{1,2})?/[\w.@%+=:,~\-\u00c0-\uffff/]{2,})")
_RE_REL_PATH = re.compile(
    r"(?<![\w/.-])((?:[\w.@-]+/)+[\w.@-]+\.(?:%s))\b" % _PATH_EXT, re.I
)
_RE_BARE_FILE = re.compile(r"(?<![\w/.-])([\w.@-]{2,}\.(?:%s))\b" % _PATH_EXT, re.I)
_RE_QUOTED = re.compile(r"[\"'`]([^\"'`\n]{3,80})[\"'`]")
_RE_SKILL = re.compile(r"\bskill[:/ ]([a-z0-9][a-z0-9-]{2,})\b", re.I)

PKG_HINT = re.compile(r"\b(?:pacman|yay|paru)\s+(?:-S|--sync|-U|--upgrade)\s+(?:-\S+\s+)*([\w@.+-]+)")

MAX_KEY = 320

# Pseudo-paths and scratch sinks that recur constantly and mean nothing.
PSEUDO = {
    "/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty", "/dev/random",
    "/dev/urandom", "/dev/zero", "2>&1", "$HOME/.cache", "$HOME/.corvid/ledger.db",
}


def norm_path(p):
    if not p:
        return ""
    p = p.strip().strip("'\"").rstrip(".,;:)]}")
    p = p.replace("~", "$HOME", 1) if p.startswith("~") else p
    if p.startswith(HOME):
        p = "$HOME" + p[len(HOME):]
    p = re.sub(r"/{2,}", "/", p)
    return p[:MAX_KEY]


def _clean(s):
    return re.sub(r"\s+", " ", (s or "").strip())[:MAX_KEY]


def _query_key(pat, where):
    """A search pattern is an artifact only in a canonical, comparable form."""
    pat = re.sub(r"[\s|]+", " ", (pat or "").strip())[:120]
    where = norm_path(str(where or ".")) or "."
    return f"{pat}@{where}"


def _dedupe(pairs):
    seen, out = set(), []
    for kind, key in pairs:
        key = _clean(key)
        if not key or (kind, key) in seen:
            continue
        if kind == "file" and key.rstrip("/") in PSEUDO:
            continue
        if kind == "file" and _RE_UNIT.fullmatch(key.rsplit("/", 1)[-1] or ""):
            continue
        if kind == "call" and len(key) < 8:
            continue
        seen.add((kind, key))
        out.append((kind, key))
    return out


def from_text(text):
    """Artifacts named in free text (a question, a note, a command line)."""
    t = text or ""
    pairs = []
    for m in _RE_URL.finditer(t):
        pairs.append(("url", m.group(0).rstrip(".,;:)]")))
    for m in _RE_UNIT.finditer(t):
        pairs.append(("unit", m.group(1)))
    for m in _RE_SKILL.finditer(t):
        pairs.append(("skill", m.group(1)))
    for m in _RE_ABS_PATH.finditer(t):
        pairs.append(("file", norm_path(m.group(1))))
    for m in _RE_REL_PATH.finditer(t):
        pairs.append(("file", norm_path(m.group(1))))
    for m in _RE_BARE_FILE.finditer(t):
        pairs.append(("file", norm_path(m.group(1))))
    for m in _RE_PORT.finditer(t):
        pairs.append(("port", m.group(1)))
    return _dedupe(pairs)


def _args_dict(args):
    if isinstance(args, dict):
        return args
    if isinstance(args, str):
        try:
            d = json.loads(args)
            return d if isinstance(d, dict) else {}
        except Exception:
            return {}
    return {}


def from_call(tool, args):
    """Artifacts a single tool call was about, primary first."""
    a = _args_dict(args)
    tool = tool or ""
    pairs = []

    if tool in ("read_file", "write_file", "patch", "notebook_edit"):
        pairs.append(("file", norm_path(str(a.get("path", "")))))
        if a.get("file_path"):
            pairs.append(("file", norm_path(str(a["file_path"]))))
    elif tool == "search_files":
        where = str(a.get("path", ".") or ".")
        pat = str(a.get("pattern", ""))
        if pat:
            pairs.append(("query", _query_key(pat, where)))
        pairs.extend(from_text(pat)[:3])
    elif tool in ("terminal", "process_manage"):
        cmd = str(a.get("command", "") or "")
        pairs.extend(from_text(cmd))
        m = PKG_HINT.search(cmd)
        if m:
            pairs.append(("package", m.group(1)))
        if not pairs:
            head = " ".join(cmd.split()[:3])
            pairs.append(("command", head))
    elif tool == "skill_view":
        name = str(a.get("name", ""))
        fp = str(a.get("file_path", "") or "")
        pairs.append(("skill", f"{name}/{fp}" if fp else name))
    elif tool in ("web_search", "miyo_search", "reddit_read", "arxiv"):
        pairs.append(("query", str(a.get("query", "") or a.get("q", ""))))
    elif tool == "web_extract":
        urls = a.get("urls") or a.get("url") or []
        if isinstance(urls, str):
            urls = [urls]
        for u in urls[:4]:
            pairs.append(("url", str(u)))
    elif tool in ("vision_analyze",):
        pairs.append(("file", norm_path(str(a.get("image_url", "")))))
    elif tool == "execute_code":
        body = [
            ln.strip()
            for ln in str(a.get("code", "")).splitlines()
            if ln.strip() and not ln.strip().startswith(("#", "import ", "from "))
        ]
        pairs.extend(from_text(body[0] if body else ""))
        if not pairs:
            pairs.append(("command", (body[0] if body else "execute_code")[:120]))
    elif a:
        for v in list(a.values())[:6]:
            if isinstance(v, str):
                pairs.extend(from_text(v))
        if not pairs:
            pairs.append(("call", json.dumps(a, sort_keys=True)[:MAX_KEY]))
    return _dedupe(pairs)


def primary(tool, args):
    pairs = from_call(tool, args)
    return pairs[0] if pairs else ("call", "")
