# /// script
# requires-python = ">=3.10"
# dependencies = ["textual>=0.80", "websockets>=14"]
# ///
"""tuicord: a terminal Discord client (DMs for now, demo mode without a token). Run: uv run tuicord.py"""
import asyncio
import base64
import json
import html
import http.server
import mimetypes
import os
import random
import re
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import urllib.error
import urllib.request
import webbrowser
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from rich.highlighter import Highlighter
from rich.style import Style
from rich.text import Text
from textual.app import App
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen, Screen
from textual.widgets import Input, RichLog, Static, Tree

ME = "you"
DMS = "Direct Messages"
STATUS = {"online": ("●", "green"), "idle": ("◐", "yellow"), "dnd": ("⊖", "red"), "offline": ("○", "bright_black"),
          "unknown": ("·", "bright_black")}  # real users: presence needs the gateway, not wired up yet
USERS = {
    "mira": {"color": "magenta", "status": "online", "since": "Mar 2019", "bio": "plays support, blames the tank"},
    "deko": {"color": "cyan", "status": "idle", "since": "Aug 2020", "bio": "probably asleep"},
    "sol": {"color": "yellow", "status": "dnd", "since": "Jan 2018", "bio": "shipping things. do not ping."},
    "rae": {"color": "red", "status": "offline", "since": "Nov 2021", "bio": "touching grass"},
    "bot": {"color": "green", "status": "online", "since": "Feb 2022", "bio": "beep boop, I deploy stuff"},
    ME: {"color": "blue", "status": "online", "since": "Jun 2017", "bio": "this is you"},
}
# server -> channel -> [(author, text, time[, attachment_url])]; DMs are a "server" whose channels are people
SERVERS = {
    DMS: {
        "mira": [("mira", "did you see the patch notes", "10:02"), (ME, "not yet", "10:05")],
        "deko": [("deko", "yo", "09:12")],
        "rae": [("rae", "back next week", "Mon")],
    },
    "gamers": {
        "general": [("mira", "anyone up for a game tonight?", "21:02"), ("deko", "yeah after 9", "21:04"),
                    ("sol", "count me in", "21:05")],
        "memes": [("deko", "", "12:13", "https://picsum.photos/id/237/800/600.jpg"), ("mira", "lmao", "12:15"),
                  ("sol", "look at this", "12:20", "https://interactive-examples.mdn.mozilla.net/media/cc0-videos/flower.mp4")],
    },
    "work": {
        "dev": [("sol", "pushed the fix, ci is green", "18:40"), ("bot", "deploy #482 succeeded", "18:41")],
        "standup": [("sol", "standup in 5, agenda:", "09:55",
                     "https://www.w3.org/WAI/ER/tests/xhtml/testfiles/resources/pdf/dummy.pdf")],
    },
}
REPLIES = ["fr", "lol", "wait what", "true", "ok bet", "send the link", "brb", "hmm idk about that"]
FRIEND_REQUESTS = [{"name": "rae", "direction": "incoming"}, {"name": "deko", "direction": "incoming"}]
HELP = "tab focus · / commands · ctrl+v paste image/files · click names & files"
COMMANDS = {"join": ("<#channel|@user>", "open a channel or DM"), "upload": ("", "pick files to attach"),
            "status": ("<online|idle|dnd|invisible>", "set your status"), "quit": ("", "exit tuicord")}
PALETTE = ["magenta", "cyan", "yellow", "green", "red", "bright_magenta", "bright_cyan", "bright_yellow"]
API = "https://discord.com/api/v10"
GATEWAY = "wss://gateway.discord.gg/?v=10&encoding=json"
LOCALE = "en-US"
# One consistent browser identity for REST + gateway. Discord flags a token whose client identity is
# missing or inconsistent (no X-Super-Properties on REST == looks like a scraper == "compromised account").
# shortcut: client_build_number goes stale over months. If Discord starts rejecting again, open the web
# app, copy a real X-Super-Properties from any /api request (DevTools > Network), and bump BUILD/UA below.
UA = "Mozilla/5.0 (X11; Linux x86_64; rv:161.0) Gecko/20100101 Firefox/161.0"
BUILD = 692354


def super_properties():
    return {"os": "Linux", "browser": "Firefox", "device": "", "device_model_name": "",
            "system_locale": LOCALE, "has_client_mods": False, "browser_user_agent": UA,
            "browser_version": UA.split("Firefox/")[1], "os_version": "", "referrer": "",
            "referring_domain": "", "referrer_current": "https://discord.com/",
            "referring_domain_current": "discord.com", "release_channel": "stable",
            "client_build_number": BUILD, "client_event_source": None,
            "client_launch_id": str(uuid.uuid4()), "launch_signature": str(uuid.uuid4()),
            "client_heartbeat_session_id": str(uuid.uuid4()), "client_app_state": "focused"}


# load .env if present (no dependency needed for KEY=VALUE lines)
_env = Path(__file__).resolve().parent / ".env"
if _env.is_file():
    for _line in _env.read_text().splitlines():
        if "=" in _line and not _line.lstrip().startswith("#"):
            _k, _, _v = _line.partition("=")
            os.environ.setdefault(_k.strip(), _v.strip())

SUPER = super_properties()  # one identity per run, shared by every request
XSUPER = base64.b64encode(json.dumps(SUPER, separators=(",", ":")).encode()).decode()
USER_IDS = {}  # discord user id -> display name used as the USERS key
CACHE = Path(tempfile.gettempdir()) / "tuicord"
KINDS = {"jpg": "image", "jpeg": "image", "png": "image", "gif": "image", "webp": "image",
         "mp4": "video", "webm": "video", "mov": "video"}


def dot(name):
    sym, color = STATUS[USERS[name]["status"]]
    return Text(sym, color)


def username(name, text=None):
    return Text(text or name, Style(bold=True, color=USERS[name]["color"], meta={"@click": f"app.profile({name!r})"}))


def fname(url):
    return unquote(urlparse(url).path.rsplit("/", 1)[-1])  # Discord CDN urls carry ?ex=…&hm=… params


LINK = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
HEADER = re.compile(r"^(#{1,3})\s+(.*)$")
QUOTE = re.compile(r"^>\s?(.*)$")
# delimiter -> rich style, longest first so ** beats *; code/spoiler don't parse their insides
SPANS = [("```", Style(reverse=True)), ("**", "bold"), ("__", "underline"), ("~~", "strike"),
         ("||", Style(color="black", bgcolor="black")), ("*", "italic"), ("`", Style(reverse=True))]


def render_inline(text):
    out = Text()
    i = 0
    while i < len(text):
        m = LINK.match(text, i)
        if m:
            out.append(m.group(1), Style(color="blue", underline=True,
                       meta={"@click": f"app.open_url({m.group(2)!r})", "hover": m.group(2)}))
            i = m.end()
            continue
        for d, style in SPANS:
            if text.startswith(d, i):
                end = text.find(d, i + len(d))
                if end != -1:
                    inner = text[i + len(d):end]
                    if d in ("`", "```"):  # code: show verbatim, no nested formatting
                        out.append(inner, style)
                    else:
                        seg = render_inline(inner)
                        seg.stylize(style)
                        out.append_text(seg)
                    i = end + len(d)
                    break
        else:
            out.append(text[i])
            i += 1
    return out


def render_markdown(text):
    """Discord markdown -> a (possibly multi-line) Text."""
    lines, fenced = [], False
    for raw in text.rstrip("\n").split("\n"):
        if raw.strip().startswith("```"):  # code-fence toggle; drop the fence line itself
            fenced = not fenced
            continue
        if fenced:
            lines.append(Text(raw, Style(reverse=True)))
        elif h := HEADER.match(raw):
            head = render_inline(h.group(2))
            head.stylize("bold")
            lines.append(head)
        elif q := QUOTE.match(raw):
            quoted = Text("▎ ", "bright_black")
            quoted.append_text(render_inline(q.group(1)))
            lines.append(quoted)
        else:
            lines.append(render_inline(raw))
    return Text("\n").join(lines) if lines else Text()


def line(author, text, ts, url=None, nonce=None):
    if author == SYS:
        return Text.assemble((ts.rjust(5), "bright_black"), "  ", ("— " + text, "italic green"))
    shown = author if len(author) <= 20 else author[:19] + "…"
    out = Text.assemble((ts.rjust(5), "bright_black"), "  ", username(author, shown), "  ")
    start = len(out)
    indent = out.cell_len  # continuation lines line up under this message's content
    body = Text("\n" + " " * indent).join(render_markdown(text).split("\n"))
    out.append_text(body)
    if url:
        name = fname(url)
        kind = KINDS.get(name.rsplit(".", 1)[-1].lower(), "file")
        out.append(" " if text else "")
        out.append(f"[{kind}] {name}", Style(color="blue", underline=True,
                   meta={"@click": f"app.open_attachment({url!r})", "hover": url}))
    if nonce:  # sent by us, not yet confirmed by Discord
        out.stylize("dim", start)  # only the content, like Discord
    return out


def open_file(path):
    opener = {"darwin": ["open"], "win32": ["cmd", "/c", "start", ""]}.get(sys.platform, ["xdg-open"])
    subprocess.Popen([*opener, str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def download_and_open(url):
    if url.startswith("file://"):  # something you sent yourself: open it in place
        path = Path(urllib.request.url2pathname(urlparse(url).path))
    else:
        path = CACHE / "-".join(urlparse(url).path.split("/")[-2:])  # Discord: <attachment id>-<name>, unique
    if not path.exists():
        CACHE.mkdir(exist_ok=True)
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})  # some hosts reject urllib's UA
        with urllib.request.urlopen(req, timeout=30) as r, open(path.with_suffix(".part"), "wb") as f:
            f.write(r.read())
        path.with_suffix(".part").rename(path)  # no half-downloaded file left behind on failure
    open_file(path)
    return path


def paths_from(text):
    """Pasted text -> file paths, if every token is an existing file (else [] so normal text pastes as text)."""
    try:
        tokens = shlex.split(text)  # drag-and-drop pastes quoted paths like '/a b.png'
    except ValueError:
        return []
    paths = [Path(urllib.request.url2pathname(urlparse(t).path) if t.startswith("file://") else t).expanduser()
             for t in tokens]
    return paths if paths and all(p.is_file() for p in paths) else []


def clipboard(target=None):
    """Read the clipboard (X11 via xclip, Wayland via wl-paste). target=None lists available types."""
    wayland = os.environ.get("XDG_SESSION_TYPE") == "wayland"
    if target is None:
        cmd = ["wl-paste", "--list-types"] if wayland else ["xclip", "-selection", "clipboard", "-t", "TARGETS", "-o"]
    else:
        cmd = ["wl-paste", "--no-newline", "-t", target] if wayland else ["xclip", "-selection", "clipboard", "-t", target, "-o"]
    return subprocess.run(cmd, capture_output=True, timeout=5).stdout


def clipboard_files():
    """Screenshot in clipboard -> saved png; files copied in a file manager -> their paths."""
    types = clipboard().decode(errors="ignore").split()
    if image := next((t for t in types if t.startswith("image/")), None):
        CACHE.mkdir(exist_ok=True)
        path = CACHE / f"paste-{datetime.now():%H%M%S}.{image.split('/')[1]}"
        path.write_bytes(clipboard(image))
        return [path]
    if "text/uri-list" in types:
        return paths_from(clipboard("text/uri-list").decode(errors="ignore"))
    return []


def encode_multipart(body, files):
    """JSON payload + files as multipart/form-data, the way Discord takes uploads."""
    boundary = os.urandom(16).hex()
    out = [f'--{boundary}\r\nContent-Disposition: form-data; name="payload_json"\r\n'
           f'Content-Type: application/json\r\n\r\n'.encode(), json.dumps(body).encode(), b"\r\n"]
    for i, f in enumerate(files):
        ctype = mimetypes.guess_type(f.name)[0] or "application/octet-stream"
        name = f.name.replace('"', "").replace("\r", "").replace("\n", "")
        out += [f'--{boundary}\r\nContent-Disposition: form-data; name="files[{i}]"; filename="{name}"\r\n'
                f'Content-Type: {ctype}\r\n\r\n'.encode(), f.read_bytes(), b"\r\n"]
    out.append(f"--{boundary}--\r\n".encode())
    return b"".join(out), f"multipart/form-data; boundary={boundary}"


CAPTCHA_PAGE = """<!doctype html><meta charset=utf-8><title>tuicord · captcha</title>
<script src="https://js.hcaptcha.com/1/api.js" async defer></script>
<body style="font-family:system-ui;display:flex;flex-direction:column;align-items:center;gap:1rem;padding:3rem">
<h3>Discord wants a captcha. Solve it, then return to the terminal.</h3>
<div class="h-captcha" data-sitekey="{sitekey}" data-callback="onSolve"></div>
<script>function onSolve(t){{fetch("/done",{{method:"POST",body:t}}).then(()=>{{document.body.innerHTML="<h3>Done — closing…</h3>";setTimeout(()=>window.close(),500)}})}}</script>"""


def solve_captcha(sitekey):
    """Open a browser showing only Discord's hCaptcha; return the token the human solves, or None."""
    got = {}
    done = threading.Event()
    page = CAPTCHA_PAGE.format(sitekey=html.escape(sitekey)).encode()

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(page)

        def do_POST(self):
            got["token"] = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()
            done.set()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    webbrowser.open(f"http://127.0.0.1:{srv.server_address[1]}/")
    done.wait(timeout=180)
    srv.shutdown()
    return got.get("token")


def api(token, path, body=None, files=(), method=None):
    """Call a Discord REST endpoint as the user: GET, or POST when body is given. Retries when rate limited."""
    headers = {"Authorization": token, "User-Agent": UA, "Accept": "*/*",
               "Accept-Language": f"{LOCALE},en;q=0.9", "X-Super-Properties": XSUPER,
               "X-Discord-Locale": LOCALE, "X-Debug-Options": "bugReporterEnabled",
               "Origin": "https://discord.com", "Referer": "https://discord.com/channels/@me"}
    data = None
    if files:
        data, headers["Content-Type"] = encode_multipart(body or {}, files)
    elif body is not None:
        data, headers["Content-Type"] = json.dumps(body).encode(), "application/json"
    req = urllib.request.Request(API + path, data=data, headers=headers, method=method)
    for _ in range(3):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                raw = r.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            if e.code == 429:
                time.sleep(float(json.load(e).get("retry_after", 1)))
                continue
            detail = e.read().decode(errors="ignore")
            try:
                info = json.loads(detail)
            except ValueError:
                info = {}
            if info.get("captcha_sitekey") and "X-Captcha-Key" not in headers:
                key = solve_captcha(info["captcha_sitekey"])
                if not key:
                    raise RuntimeError("captcha not solved in time") from None
                headers["X-Captcha-Key"] = key
                if info.get("captcha_rqtoken"):
                    headers["X-Captcha-Rqtoken"] = info["captcha_rqtoken"]
                req = urllib.request.Request(API + path, data=data, headers=headers, method=method)
                continue  # retry once with the solved captcha
            msg = info.get("message") or detail[:300]
            raise RuntimeError(f"HTTP {e.code}: {msg}") from None
    raise RuntimeError("rate limited by Discord, try again in a bit")


def remember(user):
    """Discord user -> display name, registering them in USERS for colors and profiles."""
    name = user.get("global_name") or user["username"]
    USER_IDS[user["id"]] = name
    joined = datetime.fromtimestamp(((int(user["id"]) >> 22) + 1420070400000) / 1000)  # snowflake -> date
    USERS.setdefault(name, {"color": PALETTE[int(user["id"]) % len(PALETTE)], "status": "unknown",
                            "since": joined.strftime("%b %Y"), "bio": "", "handle": user["username"],
                            "id": user["id"]})
    return name


def parse_profile(d):
    """Discord /profile response -> the text fields a terminal can show."""
    up, u = d.get("user_profile") or {}, d.get("user") or {}
    out = {"bio": up.get("bio") or u.get("bio") or "",
           "pronouns": up.get("pronouns") or u.get("pronouns") or "",
           "connections": [f"{c['type']}: {c['name']}" for c in d.get("connected_accounts") or []],
           "mutuals": len(d.get("mutual_guilds") or [])}
    if ps := d.get("premium_since"):
        out["nitro"] = datetime.fromisoformat(ps.replace("Z", "+00:00")).strftime("%b %Y")
    return out


SYS = "\x00system"  # sentinel author for system messages (not a real username)
NORMAL_TYPES = {0, 19, 20, 23}  # default, reply, slash-command, context-menu: everything else is a system message


def system_text(m):
    """Discord system message -> a human line. Covers the types that show up in DMs."""
    who = m["author"].get("global_name") or m["author"].get("username") or "someone"
    targets = ", ".join(u.get("global_name") or u["username"] for u in m.get("mentions", [])) or "someone"
    return {
        1: f"{who} added {targets} to the group",
        2: f"{who} removed {targets}" if m.get("mentions") else f"{who} left the group",
        3: f"{who} started a call",
        4: f"{who} changed the name: {m.get('content', '')}",
        5: f"{who} changed the icon",
        6: f"{who} pinned a message to this channel",
        7: f"{who} joined",
    }.get(m.get("type")) or m.get("content") or f"{who} sent a system message"


def embed_text(embeds):
    """Rich embeds -> markdown-ish text; a terminal skips images/colors/thumbnails."""
    blocks = []
    for e in embeds:
        parts = []
        if a := e.get("author"):
            parts.append(a.get("name", ""))
        if e.get("title"):
            parts.append("**" + e["title"] + "**")
        if e.get("description"):
            parts.append(e["description"])
        for f in e.get("fields", []):
            parts.append("**" + f.get("name", "") + "**")
            parts.append(f.get("value", ""))
        if f := e.get("footer"):
            parts.append(f.get("text", ""))
        blocks.append("\n".join(p for p in parts if p))
    return "\n\n".join(b for b in blocks if b)


def to_msgs(raw, me_id):
    """Discord messages (newest first) -> our (author, text, time, url) tuples, oldest first."""
    out = []
    for m in reversed(raw):
        ts = datetime.fromisoformat(m["timestamp"]).astimezone()
        when = ts.strftime("%H:%M") if ts.date() == datetime.now().date() else ts.strftime("%d/%m")
        if (m.get("type") or 0) not in NORMAL_TYPES:
            out.append((SYS, system_text(m), when, None))
            continue
        author = ME if m["author"]["id"] == me_id else remember(m["author"])
        text = m["content"]
        if eb := embed_text(m.get("embeds") or []):
            text = (text + "\n" if text else "") + "\n".join("> " + ln for ln in eb.split("\n"))
        if not text and not m.get("attachments"):
            text = ("[sticker]" if m.get("sticker_items")
                    else "[embed]" if m.get("embeds") else "[empty message]")
        urls = [a["url"] for a in m.get("attachments", [])] or [None]
        out.append((author, text, when, urls[0]))
        out += [(author, "", when, u) for u in urls[1:]]  # one line per extra attachment
    return out


class SlashHighlighter(Highlighter):
    def highlight(self, text):
        if text.plain.startswith("/"):
            text.stylize("bold blue", 0, len(text.plain.split(" ")[0]))


class ChatInput(Input):
    async def _on_paste(self, event):
        if paths := paths_from(event.text):  # pasted file paths become attachments, not text
            event.prevent_default()
            event.stop()
            self.app.attach(paths)


def title(key):
    server, ch = key
    return f"@{ch}" if server == DMS else f"#{ch}"


class Consent(Screen):
    """First screen: warn that this is unofficial and ask before using the token."""
    BINDINGS = [("escape", "quit", "quit")]
    CSS = """
    Consent { align: center middle; background: ansi_default; }
    #warn { width: 70; height: auto; border: round yellow; background: ansi_default; padding: 1 2; }
    #warn > Static { background: ansi_default; }
    """

    def compose(self):
        btn = lambda label, action, style: Text(f" {label} ", Style.parse(style) + Style(meta={"@click": action}))
        with Vertical(id="warn"):
            yield Static(Text.assemble(
                ("⚠  Unofficial Discord client\n\n", "bold yellow"),
                "tuicord is not made by, endorsed by, or affiliated with Discord.\n\n",
                "Using your account token outside the official app breaks Discord's\n",
                "Terms of Service and ", ("can get your account suspended or banned", "bold"), ".\n\n",
                "By continuing, you allow tuicord to read your Discord token and use\n",
                "it to send and receive messages as you. Your token gives full access\n",
                "to your account: never share it with anyone.\n\n",
                ("Paste your token below (or set DISCORD_TOKEN). It stays in memory, never\n"
                 "saved. Leave it empty for a demo with fake messages.", "bright_black"),
            ))
            yield Input(os.environ.get("DISCORD_TOKEN", ""), placeholder="token (empty = demo)", password=True)
            yield Static(id="err")
            yield Static(Text.assemble(btn("enter  continue", "screen.accept", "bold reverse green"), "   ",
                                         btn("esc  quit", "screen.quit", "reverse bright_black")))

    def on_mount(self):
        if os.environ.get("DISCORD_TOKEN"):
            self.action_accept()

    def on_input_submitted(self, event):
        event.stop()  # keep it away from the chat's submit handler
        self.action_accept()

    def action_accept(self):
        token = self.query_one(Input).value.strip()
        if not token:
            return self.dismiss(None)
        self.query_one("#err", Static).update(Text("checking token…", "bright_black"))
        self.run_worker(lambda: self.login(token), thread=True)

    def login(self, token):
        try:
            me = api(token, "/users/@me")
        except RuntimeError as e:
            msg = "invalid token" if "HTTP 401" in str(e) else str(e)
            return self.app.call_from_thread(self.query_one("#err", Static).update, Text(msg, "red"))
        except OSError as e:
            return self.app.call_from_thread(self.query_one("#err", Static).update, Text(f"can't reach Discord: {e}", "red"))
        self.app.call_from_thread(self.dismiss, (token, me))

    def action_quit(self):
        self.app.exit()


class Profile(ModalScreen):
    BINDINGS = [("escape", "dismiss", "close"), ("m", "message", "message")]
    CSS = """
    Profile { align: center middle; }
    #card { width: 44; height: auto; border: round ansi_bright_black; background: ansi_default; padding: 1 2; }
    """

    def __init__(self, name):
        super().__init__()
        self.user = name

    def compose(self):
        yield Static(self.render_card(), id="card")

    def on_mount(self):
        u = USERS[self.user]
        if self.app.token and u.get("id") and self.user != ME and "profile" not in u:
            self.app.run_worker(lambda: self.fetch(u["id"]), thread=True)

    def fetch(self, uid):
        try:
            d = api(self.app.token, f"/users/{uid}/profile?with_mutual_guilds=true")
        except Exception as e:
            self.app.call_from_thread(self.app.notify, f"couldn't load profile: {e}", severity="warning")
            d = None
        USERS[self.user]["profile"] = parse_profile(d) if d else {}  # {} marks "tried, nothing extra"
        self.app.call_from_thread(self.refresh_card)

    def refresh_card(self):
        try:
            self.query_one("#card", Static).update(self.render_card())  # may already be closed
        except Exception:
            pass

    def render_card(self):
        name, u = self.user, USERS[self.user]
        p = u.get("profile")
        status = "invisible" if name == ME and u["status"] == "offline" else u["status"]
        card = Text.assemble(dot(name), " ", (name, f"bold {u['color']}"), ("  " + status, "bright_black"))
        if u.get("handle"):
            card.append(f"  @{u['handle']}", "bright_black")
        if p and p.get("pronouns"):
            card.append_text(Text.assemble("\n", (p["pronouns"], "italic bright_black")))

        def section(head, body):
            if body:
                card.append_text(Text.assemble("\n\n", (head + "\n", "bold bright_black"), body))

        section("ABOUT ME", (p.get("bio") if p else None) or u.get("bio"))
        section("MEMBER SINCE", u["since"])
        if p:
            section("NITRO SINCE", p.get("nitro"))
            section("CONNECTIONS", "\n".join(p["connections"]))
        if name != ME:
            if p:
                m = str(p["mutuals"])
            elif self.app.token:
                m = "loading…"
            else:  # demo: count the fake servers this user appears in
                m = ", ".join(sv for sv, chans in SERVERS.items() if sv != DMS
                              and any(mm[0] == name for msgs in chans.values() for mm in msgs)) or "none"
            section("MUTUAL SERVERS", m)
        card.append_text(Text("\n\n" + ("esc close" if name == ME else "m message · esc close"), "bright_black"))
        return card

    def on_click(self, event):
        if event.widget is self:  # click outside the card closes it
            self.dismiss()

    def action_message(self):
        if self.user != ME:
            self.dismiss(self.user)


class Friends(ModalScreen):
    BINDINGS = [("escape", "dismiss", "close")]
    CSS = """
    Friends { align: center middle; }
    #fpanel { width: 50; height: auto; max-height: 80%; border: round ansi_bright_black; background: ansi_default; padding: 1 2; }
    #fpanel Input { margin: 1 0 0 0; }
    """

    def compose(self):
        with Vertical(id="fpanel"):
            yield Static(id="flist")
            yield Input(placeholder="add friend by username")
            yield Static(Text("enter send · esc close", "bright_black"))

    def on_mount(self):
        self.refresh_list()
        if self.app.token:
            self.app.run_worker(lambda: self._reload(), thread=True)

    def refresh_list(self):
        t = Text.assemble(("Friends\n", "bold"))
        incoming = [r for r in self.app.relationships if r["direction"] == "incoming"]
        if incoming:
            t.append(f"\nPENDING — {len(incoming)}\n", "bold bright_black")
            for r in incoming:
                name = r["name"]
                t.append_text(dot(name) if name in USERS else Text("· ", "bright_black"))
                t.append(f" {name}  ")
                t.append("✓ accept", Style(bold=True, color="green",
                         meta={"@click": f"screen.accept({name!r})"}))
                t.append("  ")
                t.append("✗ decline", Style(bold=True, color="red",
                         meta={"@click": f"screen.reject({name!r})"}))
                t.append("\n")
        outgoing = [r for r in self.app.relationships if r["direction"] == "outgoing"]
        if outgoing:
            t.append(f"\nSENT — {len(outgoing)}\n", "bold bright_black")
            for r in outgoing:
                t.append(f"  {r['name']}  ")
                t.append("pending…", "italic bright_black")
                t.append("  ")
                t.append("✗ cancel", Style(color="red",
                         meta={"@click": f"screen.reject({r['name']!r})"}))
                t.append("\n")
        if not incoming and not outgoing:
            t.append("\nno pending requests\n", "bright_black")
        t.append("\nADD FRIEND\n", "bold bright_black")
        self.query_one("#flist", Static).update(t)

    def on_input_submitted(self, event):
        event.stop()
        name = event.value.strip()
        if not name:
            return
        event.input.clear()
        if self.app.token:
            self.app.run_worker(lambda: self._send(name), thread=True)
        else:
            self.app.relationships.append({"name": name, "direction": "outgoing"})
            self.refresh_list()
            self.app.refresh_header()
            self.app.notify(f"friend request sent to {name}")

    def _send(self, uname):
        try:
            api(self.app.token, "/users/@me/relationships", {"username": uname, "discriminator": None})
            self.app.call_from_thread(self.app.notify, f"friend request sent to {uname}")
            self._reload()
        except RuntimeError as e:
            self.app.call_from_thread(self.app.notify, f"couldn't send: {e}", severity="error")

    def action_accept(self, name):
        rel = next((r for r in self.app.relationships if r["name"] == name and r["direction"] == "incoming"), None)
        if not rel:
            return
        if self.app.token:
            self.app.run_worker(lambda: self._do_accept(rel), thread=True)
        else:
            self.app.relationships.remove(rel)
            self.refresh_list()
            self.app.refresh_header()
            self.app.notify(f"you're now friends with {name}")

    def _do_accept(self, rel):
        try:
            api(self.app.token, f"/users/@me/relationships/{rel['id']}", {}, method="PUT")
            self.app.call_from_thread(self.app.notify, f"you're now friends with {rel['name']}")
            self._reload()
        except RuntimeError as e:
            self.app.call_from_thread(self.app.notify, f"couldn't accept: {e}", severity="error")

    def action_reject(self, name):
        rel = next((r for r in self.app.relationships if r["name"] == name), None)
        if not rel:
            return
        if self.app.token:
            self.app.run_worker(lambda: self._do_reject(rel), thread=True)
        else:
            self.app.relationships.remove(rel)
            self.refresh_list()
            self.app.refresh_header()

    def _do_reject(self, rel):
        try:
            api(self.app.token, f"/users/@me/relationships/{rel['id']}", method="DELETE")
            self._reload()
        except RuntimeError as e:
            self.app.call_from_thread(self.app.notify, f"couldn't remove: {e}", severity="error")

    def _reload(self):
        try:
            raw = api(self.app.token, "/users/@me/relationships")
        except Exception:
            return
        rels = [{"name": remember(r["user"]),
                 "direction": {3: "incoming", 4: "outgoing"}[r["type"]],
                 "id": r["id"]}
                for r in raw if r["type"] in (3, 4)]
        def apply():
            self.app.relationships = rels
            self.app.refresh_header()
            self.refresh_list()
        self.app.call_from_thread(apply)

    def on_click(self, event):
        if event.widget is self:
            self.dismiss()


class Tuicord(App):
    AUTO_FOCUS = "Input"
    BINDINGS = [Binding("ctrl+v", "paste_clipboard", priority=True), ("escape", "clear_attachments")]
    CSS = """
    Screen { background: ansi_default; }
    #sidebar { width: 24; max-width: 45%; border-right: solid ansi_bright_black; }
    #header { height: auto; max-height: 2; padding: 0 1; border-bottom: solid ansi_bright_black; background: ansi_default; }
    Horizontal { height: 1fr; }
    #side { background: ansi_default; padding: 0 1; height: 1fr; scrollbar-size: 0 0; overflow-x: hidden; }
    #side > .tree--cursor { background: ansi_bright_black; text-style: bold; }
    #side > .tree--guides, #side > .tree--guides-hover, #side > .tree--guides-selected { color: ansi_bright_black; }
    #me { height: auto; padding: 0 1; border-top: solid ansi_bright_black; background: ansi_default; }
    #main { padding: 0 1; }
    #top, #hint { height: 1; color: ansi_bright_black; background: ansi_default; }
    #hint { padding: 0 1; }
    RichLog { scrollbar-size: 0 0; background: ansi_default; padding: 1 0 0 0; }
    #cmds, #attach { height: auto; max-height: 8; padding: 0 2; background: ansi_default; display: none; }
    Input { border: round ansi_bright_black; background: ansi_default; padding: 0 1; }
    Input:focus { border: round ansi_bright_black; }
    """

    def __init__(self):
        super().__init__(ansi_color=True)  # use the terminal's own colors and background

    def compose(self):
        tree = Tree("tuicord", id="side")
        tree.show_root = False
        tree.guide_depth = 2
        self.nodes, self.branches = {}, {}
        # two top-level sections, each collapsible: DMs, and Servers (which holds every server)
        self.branches[DMS] = tree.root.add("", expand=True)
        self.branches["Servers"] = tree.root.add("", expand=True)
        for server, chans in SERVERS.items():
            if server != DMS:
                self.branches[server] = self.branches["Servers"].add("", expand=True)
            for ch in chans:
                self.nodes[server, ch] = self.branches[server].add_leaf("", data=(server, ch))
        yield Static(id="header")
        with Horizontal():
            with Vertical(id="sidebar"):
                yield tree
                yield Static(id="me")
            with Vertical(id="main"):
                yield Static(id="top")
                yield RichLog(wrap=True, id="log")
                yield Static(id="cmds")
                yield Static(id="attach")
                yield ChatInput(highlighter=SlashHighlighter())
                yield Static(HELP, id="hint")

    def on_mount(self):
        self.query_one(RichLog).can_focus = False
        self.pending, self.token, self.channel_ids = [], None, {}
        self.by_cid, self.last_ids, self.ws, self.seq, self.typing_timer = {}, {}, None, None, None
        self.relationships = list(FRIEND_REQUESTS)
        self.unread = dict.fromkeys(self.nodes, 0)
        self.unread["work", "dev"] = 1  # demo: open #dev to see the NEW divider
        self.unread[DMS, "deko"] = 1
        self.channel = (None, None)
        self.join(("gamers", "general"))
        self.refresh_me()
        self.refresh_header()
        self.push_screen(Consent(), self.start)

    def start(self, login):
        self.query_one(Input).focus()
        if not login:
            self.set_interval(12, self.random_incoming)
            return
        self.token, me = login
        self.me_id = me["id"]
        self.relationships = []
        self.refresh_header()
        self.notify(f"logged in as {me.get('global_name') or me['username']}")
        self.query_one("#log", RichLog).clear().write(Text("loading DMs…", "bright_black"))
        self.run_worker(self.load_dms, thread=True)
        self.run_worker(self.load_friends, thread=True)

    # --- real Discord ------------------------------------------------------------
    def load_dms(self):
        try:
            chans = api(self.token, "/users/@me/channels")
        except Exception as e:
            return self.call_from_thread(self.notify, f"couldn't load DMs: {e}", severity="error")
        chans.sort(key=lambda c: int(c.get("last_message_id") or 0), reverse=True)  # newest first, like Discord
        self.call_from_thread(self.show_dms, chans)

    def show_dms(self, chans):
        for server in [s for s in SERVERS if s != DMS]:  # drop the demo servers: real servers come later
            del SERVERS[server]
        self.branches["Servers"].remove_children()
        self.branches = {k: self.branches[k] for k in (DMS, "Servers")}
        self.branches[DMS].remove_children()
        SERVERS[DMS], self.nodes, self.unread = {}, {}, {}
        for c in chans:
            self.add_dm(c)
        self.relabel_branches()
        if self.nodes:
            self.join(next(iter(self.nodes)))
        else:
            self.query_one("#log", RichLog).clear().write(Text("no DMs", "bright_black"))
        self.run_worker(self.gateway(), group="gateway", exclusive=True)  # own group: exclusive cancels its group

    def add_dm(self, c):
        if c["id"] in self.by_cid:
            return self.by_cid[c["id"]]
        people = [remember(u) for u in c.get("recipients", [])]
        name = base = c.get("name") or ", ".join(people) or "unknown"
        while (DMS, name) in self.nodes:  # two DMs with the same display name
            name += "'"
        USERS.setdefault(name, USERS.get(base) or {"color": "white", "status": "unknown", "since": "", "bio": ""})
        key = (DMS, name)
        SERVERS[DMS][name] = None  # messages load when opened
        self.channel_ids[key], self.by_cid[c["id"]] = c["id"], key
        self.last_ids[key] = c.get("last_message_id")
        self.nodes[key] = self.branches[DMS].add_leaf("", data=key)
        self.unread[key] = 0
        self.relabel(key)
        return key

    async def gateway(self):
        """Live connection: new messages, presences, typing, read state. Reconnects with backoff."""
        from websockets.asyncio.client import connect
        from websockets.exceptions import ConnectionClosed
        delay = 1
        while True:
            try:
                async with connect(GATEWAY, max_size=None, user_agent_header=UA) as ws:
                    interval = json.loads(await ws.recv())["d"]["heartbeat_interval"] / 1000
                    await ws.send(json.dumps({"op": 2, "d": {
                        "token": self.token, "compress": False,
                        "properties": SUPER,  # same client identity as the REST calls
                        # "unknown" keeps whatever status you set in the official app
                        "presence": {"status": "unknown", "since": 0, "activities": [], "afk": False}}}))
                    beat = asyncio.create_task(self.heartbeat(ws, interval))
                    self.ws = ws
                    try:
                        async for raw in ws:
                            msg = json.loads(raw)
                            self.seq = msg.get("s") or self.seq
                            if msg["op"] == 0:
                                delay = 1
                                try:
                                    self.dispatch(msg["t"], msg["d"])
                                except Exception as e:  # one odd event shouldn't drop the connection
                                    self.notify(f"couldn't handle {msg['t']}: {e}", severity="error")
                            elif msg["op"] == 1:
                                await ws.send(json.dumps({"op": 1, "d": self.seq}))
                            elif msg["op"] in (7, 9):  # server asks us to reconnect / session invalid
                                break
                    finally:
                        beat.cancel()
                        self.ws = None
            except ConnectionClosed as e:
                if e.rcvd and e.rcvd.code == 4004:
                    return self.notify("Discord rejected the token, log in again", severity="error")
            except OSError:
                pass
            self.notify(f"connection lost, reconnecting in {delay}s…", severity="warning", timeout=delay + 1)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60)

    async def heartbeat(self, ws, interval):
        # shortcut: no heartbeat-ACK check, so a silently dead connection is only noticed when the socket closes
        await asyncio.sleep(interval * random.random())
        while True:
            await ws.send(json.dumps({"op": 1, "d": self.seq}))
            await asyncio.sleep(interval)

    def dispatch(self, t, d):
        if t == "READY":
            self.apply_read_state(d.get("read_state"))
            for p in d.get("presences", []):
                self.presence(p)
        elif t == "READY_SUPPLEMENTAL":
            for p in d.get("merged_presences", {}).get("friends", []):
                self.presence(p)
        elif t == "PRESENCE_UPDATE":
            self.presence(d)
        elif t == "MESSAGE_CREATE" and not d.get("guild_id"):  # servers come later
            self.incoming(d)
        elif t == "TYPING_START":
            self.typing(d)
        elif t == "CHANNEL_CREATE" and d.get("type") in (1, 3):  # new DM / group DM
            self.add_dm(d)

    def apply_read_state(self, rs):
        entries = rs.get("entries", []) if isinstance(rs, dict) else rs or []
        read = {e["id"]: e for e in entries}
        for key, cid in self.channel_ids.items():
            e, last = read.get(cid), self.last_ids.get(key)
            if key != self.channel and e and last and int(last) > int(e.get("last_message_id") or 0):
                self.unread[key] = e.get("mention_count") or 1  # in DMs every message counts as a mention
                self.relabel(key)

    def presence(self, p):
        name = USER_IDS.get(p.get("user_id") or p.get("user", {}).get("id"))
        if name:
            USERS[name]["status"] = p.get("status", "offline")
            for k in self.nodes:
                self.relabel(k)
            if self.channel == (DMS, name):
                self.refresh_top()

    def incoming(self, d):
        key = self.by_cid.get(d["channel_id"])
        if not key:
            return
        self.last_ids[key] = d["id"]
        msgs, history = to_msgs([d], self.me_id), SERVERS[DMS][key[1]]
        # our own message confirmed: swap the dimmed placeholder for the real one
        confirmed = history is not None and d.get("nonce") and self.drop_pending(key, d["nonce"], redraw=False)
        if history is not None:
            history += msgs
        if key == self.channel:
            if confirmed:
                self.redraw()
            else:
                for m in msgs:
                    self.query_one("#log", RichLog).write(line(*m))
            self.query_one("#hint", Static).update(HELP)
            self.ack(key)
        elif d["author"]["id"] != self.me_id:
            self.unread[key] += 1
            self.relabel(key)

    def typing(self, d):
        name = USER_IDS.get(d["user_id"])
        if d["user_id"] == self.me_id or not name or self.by_cid.get(d.get("channel_id")) != self.channel:
            return
        self.query_one("#hint", Static).update(Text.assemble(username(name), (" is typing…", "italic")))
        if self.typing_timer:
            self.typing_timer.stop()
        self.typing_timer = self.set_timer(10, lambda: self.query_one("#hint", Static).update(HELP))

    def ack(self, key):
        """Mark the DM read on Discord, so other devices stop showing it as unread."""
        cid, mid = self.channel_ids.get(key), self.last_ids.get(key)
        if self.token and cid and mid:
            def send():
                try:
                    api(self.token, f"/channels/{cid}/messages/{mid}/ack", {"token": None})
                except Exception:
                    pass  # not worth bothering the user: worst case it stays unread on their phone
            self.run_worker(send, thread=True)

    def drop_pending(self, key, nonce, redraw=True):
        """Remove the dimmed placeholder(s) of a sent message. Returns whether there were any."""
        history = SERVERS[key[0]][key[1]] or []
        kept = [m for m in history if len(m) < 5 or m[4] != nonce]
        if len(kept) == len(history):
            return False
        history[:] = kept
        if redraw and key == self.channel:
            self.redraw()
        return True

    def send(self, key, text, files, nonce):
        try:
            if len(text) > 2000:
                raise ValueError("message is over 2000 characters")
            if len(files) > 10:
                raise ValueError("at most 10 files per message")
            if big := [f.name for f in files if f.stat().st_size > 10 * 1024 * 1024]:
                raise ValueError(f"over the 10 MB upload limit: {', '.join(big)}")
            body = {"content": text, "nonce": nonce}
            if files:  # v10 rejects files[n] without a matching attachments entry
                body["attachments"] = [{"id": i, "filename": f.name} for i, f in enumerate(files)]
            api(self.token, f"/channels/{self.channel_ids[key]}/messages", body, files)
        except Exception as e:  # put it back so nothing typed is lost
            self.call_from_thread(self.send_failed, key, text, files, nonce, e)

    def send_failed(self, key, text, files, nonce, error):
        self.drop_pending(key, nonce)
        self.notify(f"couldn't send: {error}", severity="error")
        box = self.query_one("#main Input", Input)
        if not box.value:
            box.value = text
        self.attach([f for f in files if f not in self.pending])

    def load_messages(self, key):
        try:
            raw = api(self.token, f"/channels/{self.channel_ids[key]}/messages?limit=50")
        except Exception as e:
            return self.call_from_thread(self.notify, f"couldn't load {title(key)}: {e}", severity="error")
        self.call_from_thread(self.show_messages, key, raw)

    def show_messages(self, key, raw):
        SERVERS[key[0]][key[1]] = to_msgs(raw, self.me_id)
        if raw:
            self.last_ids[key] = raw[0]["id"]
        if self.channel == key:
            self.join(key)

    def join(self, key):
        self.channel, n = key, self.unread[key]
        self.unread[key] = 0
        if n and self.token:
            self.ack(key)
        self.redraw(n)
        if SERVERS[key[0]][key[1]] is None:  # real DM not fetched yet
            self.run_worker(lambda: self.load_messages(key), thread=True)
        self.query_one(Input).placeholder = f"Message {title(key)}"
        self.refresh_top()
        node = self.nodes[key]
        while node.parent:  # reveal the channel if its section is collapsed
            node.parent.expand()
            node = node.parent
        self.query_one(Tree).move_cursor(self.nodes[key])
        for k in self.nodes:
            self.relabel(k)

    def redraw(self, n=0):
        """Render the open channel's messages; n = how many are new (draws the NEW divider above them)."""
        key, log = self.channel, self.query_one(RichLog)
        log.clear()
        log.write(Text(f"This is the start of {title(key)}", "bold"))
        msgs = SERVERS[key[0]][key[1]]
        if msgs is None:
            return log.write(Text("loading…", "bright_black"))
        for i, msg in enumerate(msgs):
            if n and i == len(msgs) - n:
                self.divider(log)
            log.write(line(*msg))

    def refresh_top(self):
        key = self.channel
        top = Text(f"{key[0]} › ", "bright_black") if key[0] != DMS else Text.assemble(dot(key[1]), " ")
        top.append(title(key), "bold")
        self.query_one("#top", Static).update(top)

    def relabel(self, key):
        n = self.unread[key]
        style = "bold" if n or key == self.channel else "bright_black"
        label = Text.assemble(dot(key[1]), " ", (key[1], style)) if key[0] == DMS else Text(title(key), style)
        if n:
            label.append(f" {n}", "bold reverse red")
        self.nodes[key].set_label(label)
        self.relabel_branches()

    def relabel_branches(self):
        """Section/server headers; a collapsed one shows the unread total hidden inside it."""
        for name, branch in self.branches.items():
            n = sum(u for k, u in self.unread.items()
                    if k[0] == name or (name == "Servers" and k[0] != DMS))
            label = Text(name, "bold")
            if n and not branch.is_expanded:
                label.append(f" {n}", "bold reverse red")
            branch.set_label(label)
        self.call_after_refresh(self.fit_sidebar)

    def fit_sidebar(self):
        """Size the sidebar to its widest line, so nothing is cut off and no scrollbar appears."""
        widest = max(self.query_one(Tree).virtual_size.width, getattr(self, "me_width", 0))
        self.query_one("#sidebar").styles.width = widest + 2 + 1  # + tree padding + border

    def on_tree_node_collapsed(self):
        self.relabel_branches()

    def on_tree_node_expanded(self):
        self.relabel_branches()

    def refresh_me(self):
        me = Text.assemble(dot(ME), " ", username(ME), "  ", (USERS[ME]["status"], "bright_black"))
        self.me_width = me.cell_len
        self.query_one("#me", Static).update(me)
        self.call_after_refresh(self.fit_sidebar)

    def refresh_header(self):
        left = Text.assemble(("(", "bright_blue"), ("● ●", ""), (")", "bright_blue"), ("  tuicord", "bold bright_blue"))
        n = sum(1 for r in self.relationships if r["direction"] == "incoming")
        label = f"Friends ({n})" if n else "Friends"
        style = Style(bold=True, color="yellow" if n else "bright_black",
                      meta={"@click": "app.friends"})
        right = Text(label, style)
        w = self.size.width - 2
        gap = max(1, w - left.cell_len - right.cell_len)
        out = Text()
        out.append_text(left)
        out.append(" " * gap)
        out.append_text(right)
        self.query_one("#header", Static).update(out)

    def on_resize(self):
        if hasattr(self, "relationships"):
            self.refresh_header()

    def action_friends(self):
        self.push_screen(Friends())

    def load_friends(self):
        try:
            raw = api(self.token, "/users/@me/relationships")
        except Exception:
            return
        rels = [{"name": remember(r["user"]),
                 "direction": {3: "incoming", 4: "outgoing"}[r["type"]],
                 "id": r["id"]}
                for r in raw if r["type"] in (3, 4)]
        def apply():
            self.relationships = rels
            self.refresh_header()
        self.call_from_thread(apply)

    def divider(self, log):
        w = max(log.scrollable_content_region.width, 20) - 6
        log.write(Text.assemble(("─" * w, "red"), (" NEW ", "bold reverse red")))

    def post(self, key, author, text, url=None):
        msg = (author, text, datetime.now().strftime("%H:%M"), url)
        SERVERS[key[0]][key[1]].append(msg)
        if key == self.channel:
            self.query_one(RichLog).write(line(*msg))
        else:
            self.unread[key] += 1
            self.relabel(key)

    # --- attachments -------------------------------------------------------
    def attach(self, paths):
        self.pending += paths
        box = self.query_one("#attach", Static)
        box.update(Text("  ").join([Text(f"📎 {p.name}", "blue") for p in self.pending]
                                   + [Text("esc remove", "bright_black")]))
        box.display = bool(self.pending)

    def action_clear_attachments(self):
        self.pending = []
        self.attach([])

    def action_paste_clipboard(self):
        try:
            paths = clipboard_files()
        except (OSError, subprocess.SubprocessError) as e:
            return self.notify(f"clipboard unavailable: {e}", severity="error")
        if paths:
            self.attach(paths)
        else:  # plain text: paste it like normal
            self.query_one(Input).insert_text_at_cursor(clipboard("UTF8_STRING").decode(errors="ignore"))

    def action_open_url(self, url):
        webbrowser.open(url)

    def on_mouse_move(self, event):
        hint = self.query("#hint")  # absent while a modal/consent screen is up
        if not hint:
            return
        url = event.style.meta.get("hover") if event.style else None
        if url:
            hint.first(Static).update(Text(url, "underline bright_black"))
            self._hovering = True
        elif getattr(self, "_hovering", False):
            hint.first(Static).update(HELP)
            self._hovering = False

    def action_open_attachment(self, url):
        self.notify(f"opening {fname(url)}…", timeout=2)
        self.run_worker(lambda: self._open(url), thread=True)

    def _open(self, url):
        try:
            download_and_open(url)
        except Exception as e:  # network / viewer errors shouldn't kill the app
            self.call_from_thread(self.notify, f"couldn't open: {e}", severity="error")

    # --- profiles ----------------------------------------------------------
    def action_profile(self, name):
        self.push_screen(Profile(name), self.open_dm)

    def open_dm(self, name):
        if not name:
            return
        key = (DMS, name)
        if key not in self.nodes and self.token:
            return self.notify("starting new DMs isn't supported yet", severity="warning")
        if key not in self.nodes:  # first DM with this person: add it to the sidebar
            SERVERS[DMS][name] = []
            self.nodes[key] = self.branches[DMS].add_leaf("", data=key)
            self.unread[key] = 0
        self.join(key)
        self.query_one(Input).focus()

    # --- input -------------------------------------------------------------
    def on_tree_node_selected(self, event):
        if event.node.data:
            self.join(event.node.data)
            self.query_one(Input).focus()

    def on_input_changed(self, event):
        box = self.query_one("#cmds", Static)
        cmd, space, arg = event.value[1:].partition(" ")
        rows = []
        if event.value.startswith("/") and not space:
            rows = [Text.assemble((f"/{name}", "bold blue"), f" {args}".ljust(30), (desc, "bright_black"))
                    for name, (args, desc) in COMMANDS.items() if name.startswith(cmd)]
        elif event.value.startswith("/") and cmd == "join":
            rows = [Text.assemble((title(k), "bold"), ("" if k[0] == DMS else f"  {k[0]}", "bright_black"))
                    for k in self.nodes if k[1].startswith(arg.lstrip("#@"))]
        elif event.value.startswith("/") and cmd == "status":
            rows = [Text.assemble(Text(*STATUS["offline" if s == "invisible" else s]), f" {s}")
                    for s in ["online", "idle", "dnd", "invisible"] if s.startswith(arg)]
        box.update(Text("\n").join(rows))
        box.display = bool(rows)

    def on_input_submitted(self, event):
        text = event.value.strip()
        if self.token and not text.startswith("/"):
            if not text and not self.pending:
                return
            files, key = self.pending, self.channel
            self.action_clear_attachments()
            event.input.clear()
            # show it dimmed right away; it turns normal when Discord echoes it back with the same nonce
            nonce = str((int(time.time() * 1000) - 1420070400000) << 22)
            history = SERVERS[key[0]][key[1]]
            if history is not None:
                now, uris = datetime.now().strftime("%H:%M"), [f.resolve().as_uri() for f in files] or [None]
                mine = [(ME, text, now, uris[0], nonce)] + [(ME, "", now, u, nonce) for u in uris[1:]]
                history += mine
                for m in mine:
                    self.query_one("#log", RichLog).write(line(*m))
            self.run_worker(lambda: self.send(key, text, files, nonce), thread=True)
            return
        event.input.clear()
        if text.startswith("/"):
            return self.command(*text[1:].split(maxsplit=1))
        if not text and not self.pending:
            return
        files = self.pending
        self.action_clear_attachments()
        self.post(self.channel, ME, text, files[0].resolve().as_uri() if files else None)
        for f in files[1:]:  # one message per extra file
            self.post(self.channel, ME, "", f.resolve().as_uri())
        # fake reply: in a DM the other person answers, in a server a random member does
        key = self.channel
        who = key[1] if key[0] == DMS else random.choice(["mira", "deko", "sol"])
        self.query_one("#hint", Static).update(Text.assemble(username(who), (" is typing…", "italic")))
        self.set_timer(random.uniform(1, 2.5), lambda: self.fake_reply(key, who))

    def fake_reply(self, key, who):
        self.query_one("#hint", Static).update(HELP)
        self.post(key, who, random.choice(REPLIES))

    def random_incoming(self):
        key = random.choice([k for k in self.nodes if k != self.channel])
        who = key[1] if key[0] == DMS else random.choice(["mira", "deko", "sol"])
        self.post(key, who, random.choice(REPLIES))
        friend = random.choice([u for u in USERS if u not in (ME, "bot")])
        USERS[friend]["status"] = random.choice(list(STATUS))
        for k in self.nodes:
            self.relabel(k)

    def pick_files(self):
        """Native file chooser (zenity/kdialog); its newline-separated paths become attachments."""
        for tool in (["zenity", "--file-selection", "--multiple", "--separator=\n"], ["kdialog", "--getopenfilename"]):
            try:
                r = subprocess.run(tool, capture_output=True, text=True, timeout=300)
            except (OSError, subprocess.SubprocessError):
                continue
            picked = [Path(p) for p in r.stdout.split("\n") if p.strip()]
            if picked:
                self.call_from_thread(self.attach, picked)
            return
        self.call_from_thread(self.notify, "no file chooser found (install zenity)", severity="error")

    def command(self, cmd, arg=""):
        name = arg.lstrip("#@")
        # prefix match like the suggestion list; prefer exact names, then the current server
        matches = sorted((k for k in self.nodes if name and k[1].startswith(name)),
                         key=lambda k: (k[1] != name, k[0] != self.channel[0]))
        if cmd == "join" and matches:
            self.join(matches[0])
        elif cmd == "status" and arg in ("online", "idle", "dnd", "invisible"):
            USERS[ME]["status"] = "offline" if arg == "invisible" else arg
            self.refresh_me()
            if self.ws:  # tell Discord too
                op3 = {"op": 3, "d": {"status": arg, "since": 0, "activities": [], "afk": False}}
                self.run_worker(self.ws.send(json.dumps(op3)))
        elif cmd == "upload":
            self.run_worker(self.pick_files, thread=True)
        elif cmd == "quit":
            self.exit()
        else:
            self.query_one(RichLog).write(Text(f"unknown: /{cmd} {arg}  ·  {HELP}", "red"))


if __name__ == "__main__":
    Tuicord().run()
