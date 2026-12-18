#!/usr/bin/env python3
"""Presenter - a small web remote for an mpv image slideshow.

mpv shows the slides fullscreen. This Flask app serves a control page and
talks to mpv through its JSON IPC socket. See README.md for setup.

Slides live in <slides>/<format>/<folder>/<image>, where <format> is flat or
scope. A Pi shows only its own format: every slide that is switched on, in a
folder that is switched on, in order or shuffled.
"""
import glob
import hmac
import json
import os
import random
import re
import select
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
import time
import unicodedata
from contextlib import suppress
from functools import wraps
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import ProxyHandler, Request, build_opener

from flask import Flask, Response, abort, jsonify, render_template, request, send_file
from werkzeug.utils import secure_filename

try:
    from PIL import Image, ImageOps
except ImportError:  # no Pillow: thumbnails fall back to the full image
    Image = None

# --- Settings (environment variables override these defaults) ---
SLIDES_DIR = os.path.abspath(os.path.expanduser(os.environ.get("PRESENTER_SLIDES", "~/slides")))
MPV_SOCKET = os.environ.get("PRESENTER_SOCKET", "/tmp/mpv.sock")
USERNAME = os.environ.get("PRESENTER_USER", "cinema")
PASSWORD = os.environ.get("PRESENTER_PASSWORD", "")  # empty: no login, for a closed staff network
PORT = int(os.environ.get("PRESENTER_PORT", "8888"))
DEFAULT_DURATION = float(os.environ.get("PRESENTER_DURATION", "10"))  # seconds per slide
MAX_UPLOAD_MB = 200  # one request; a PDF presentation can be big
MIN_FREE_MB = 500  # refuse uploads when the SD card gets this full
EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
THUMB_DIR = os.path.expanduser("~/.cache/presenter/thumbs")
THUMB_SIZE = 400
# One slides subfolder per screen format: name -> (label, picture width / height).
# The mpv framing for each format is in mpv/formats.conf.
FORMATS = {"flat": ("Flat", 1998 / 1080), "scope": ("Scope", 2048 / 858)}
SIZES = {"flat": (1998, 1080), "scope": (2048, 858)}  # the stills the Upload stills page sorts in
# The format of this Pi's screen. Only its slides are shown, the other format is just stored.
FORMAT = os.environ.get("PRESENTER_FORMAT", "flat")
if FORMAT not in FORMATS:
    raise SystemExit(f"PRESENTER_FORMAT must be one of: {', '.join(FORMATS)}")
# How the picture is framed on screen (an mpv profile), normally the same as the format.
# A hall can keep another framing its projector is set up for: PRESENTER_FRAMING=flat.
FRAMING = os.environ.get("PRESENTER_FRAMING", "").strip() or FORMAT
if FRAMING not in FORMATS:
    raise SystemExit(f"PRESENTER_FRAMING must be one of: {', '.join(FORMATS)}")
PLAY_DIR = os.path.join(SLIDES_DIR, FORMAT)
# The halls on the web page, one Pi each. PRESENTER_NAME is this Pi's hall. PRESENTER_HALLS
# lists every hall with its Pi's address, the same line on every Pi, for example:
#   Veľká sála=http://velka-sala.local:8888, Malá sála=http://mala-sala.local:8888
# The page shows a tab per hall and passes what is done in another hall's tab on to its Pi.
HALL_NAME = os.environ.get("PRESENTER_NAME", "").strip() or FORMATS[FORMAT][0]
DEFAULT_FOLDER = "General"  # images put directly into a format folder are moved here
CONFIG_DIR = os.path.expanduser("~/.config/presenter")
STATE_FILE = os.path.join(CONFIG_DIR, "state.json")  # what was set on the web page
PLAYLIST_FILE = os.path.join(CONFIG_DIR, "playlist.m3u8")  # what mpv plays when it starts
PLAYER_CONF = os.path.join(CONFIG_DIR, "player.conf")  # mpv options set on the web page

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_MB * 1024 * 1024
lock = threading.RLock()  # one change at a time, so files, state and player stay in step
thumb_slots = threading.Semaphore(2)  # limit parallel thumbnail work to save RAM
os.makedirs(CONFIG_DIR, exist_ok=True)
for fmt in FORMATS:
    os.makedirs(os.path.join(SLIDES_DIR, fmt), exist_ok=True)


def plain(name):
    """A name without case and accents, so that "Velka sala" is "Veľká sála"."""
    return "".join(c for c in unicodedata.normalize("NFKD", name.casefold()) if not unicodedata.combining(c))


def my_addresses():
    """The names and IP addresses that other Pis may use for this one."""
    host = socket.gethostname().lower()
    found = {"localhost", "127.0.0.1", host, f"{host}.local"}
    with suppress(OSError, subprocess.SubprocessError):
        found.update(subprocess.run(["hostname", "-I"], capture_output=True, text=True, timeout=5).stdout.split())
    return found


def parse_halls(text, me, addresses=(), port=PORT):
    """PRESENTER_HALLS as [{"name", "url", "local"}], in its order. This Pi finds its own hall
    by name (PRESENTER_NAME), or else by its own address and port in the line. If it is
    not in the line at all, it comes first."""
    halls = []
    for item in text.split(","):
        name, _, url = (part.strip() for part in item.partition("="))
        if name and url:
            halls.append({"name": name, "url": url.rstrip("/")})

    def at_my_address(hall):
        url = urlsplit(hall["url"])
        return (url.hostname or "").lower() in addresses and (url.port or 80) == port

    mine = (next((h for h in halls if plain(h["name"]) == plain(me)), None)
            or next((h for h in halls if at_my_address(h)), None))
    if mine is None:
        mine = {"name": me, "url": ""}
        halls.insert(0, mine)
    for hall in halls:
        hall["local"] = hall is mine
    return halls


HALLS = parse_halls(os.environ.get("PRESENTER_HALLS", ""), HALL_NAME, my_addresses())
HALL_NAME = next(h["name"] for h in HALLS if h["local"])  # as the tabs spell it
other_pis = build_opener(ProxyHandler({}))  # straight to the other Pis, never through a proxy


class MpvError(Exception):
    pass


def mpv(*commands):
    """Send commands to mpv over one socket connection and return their results."""
    if not commands:
        return []
    try:  # a fresh connection per call, so an mpv restart never leaves us stuck
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(3)
            sock.connect(MPV_SOCKET)
            sock.sendall(b"".join(json.dumps({"command": c, "request_id": i}).encode() + b"\n"
                                  for i, c in enumerate(commands)))
            replies = {}
            with sock.makefile("rb") as lines:
                for line in lines:  # skip event messages, collect our replies
                    msg = json.loads(line)
                    if "request_id" in msg and "event" not in msg:
                        replies[msg["request_id"]] = msg
                    if len(replies) == len(commands):
                        break
    except (OSError, ValueError) as e:
        raise MpvError(f"Slideshow player is not running ({e})")
    results = []
    for i, cmd in enumerate(commands):
        reply = replies.get(i)
        if reply is None:
            raise MpvError("Slideshow player did not answer")
        if reply["error"] != "success" and cmd[0] != "get_property":
            raise MpvError(f"Slideshow player error: {reply['error']}")
        results.append(reply.get("data"))
    return results


def player_state():
    paused, loop, loop_list, path, pos, count = mpv(
        ["get_property", "pause"], ["get_property", "loop-file"], ["get_property", "loop-playlist"],
        ["get_property", "path"], ["get_property", "playlist-pos"], ["get_property", "playlist-count"])
    return {"paused": bool(paused), "pinned": loop == "inf",
            "presenting": loop_list is False,  # a presentation does not start over at the end
            "path": path, "position": (pos or 0) + 1, "count": count or 0}


# Back to the normal slideshow's player settings, out of "Only this" or a presentation.
NORMAL_MODE = [["set_property", "loop-file", "no"], ["set_property", "loop-playlist", "inf"],
               ["set_property", "keep-open", "no"]]


def mpv_playlist():
    return [e["filename"] for e in mpv(["get_property", "playlist"])[0] or []]


# --- Settings made on the web page ---

def write_file(path, text):
    """Swap in a complete new file, so a power cut never leaves half of one."""
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def load_state():
    # folders_off and slides_off hold paths like "flat/Kids" and "flat/Kids/dino.jpg"
    state = {"duration": DEFAULT_DURATION, "shuffle": False, "folders_off": [], "slides_off": []}
    with suppress(OSError, ValueError):
        with open(STATE_FILE) as f:
            state.update(json.load(f))
    return state


def save_state():
    write_file(STATE_FILE, json.dumps(state, indent=1, ensure_ascii=False))
    framing = f"profile={FRAMING}\n" if FRAMING != FORMAT else ""  # after the format's profile, so it wins
    write_file(PLAYER_CONF, f"image-display-duration={state['duration']:g}\n{framing}")


def switch(key, kind, on):
    """Switch a folder or slide (kind "folders_off" or "slides_off") on or off."""
    off = state[kind]
    if on and key in off:
        off.remove(key)
    elif not on and key not in off:
        off.append(key)


# --- The library: format folders, slide folders, slides ---

def natural_key(name):
    """Sort like people do: case-insensitive, "slide2" before "slide10"."""
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", name.lower())]


def is_image(name):
    return not name.startswith(".") and os.path.splitext(name)[1].lower() in EXTENSIONS


def unique_name(folder_dir, name):
    base, ext = os.path.splitext(name)
    n = 1
    while os.path.exists(os.path.join(folder_dir, name)):
        name, n = f"{base}-{n}{ext}", n + 1
    return name


def folders(fmt):
    """Slide folders of a format. Images put directly into the format folder
    (for example copied over the network) are moved to DEFAULT_FOLDER first."""
    root = os.path.join(SLIDES_DIR, fmt)
    with os.scandir(root) as entries:
        loose = [e.name for e in entries if e.is_file() and is_image(e.name)]
    if loose:
        target = os.path.join(root, DEFAULT_FOLDER)
        os.makedirs(target, exist_ok=True)
        for name in loose:
            with suppress(OSError):
                os.rename(os.path.join(root, name), os.path.join(target, unique_name(target, name)))
    with os.scandir(root) as entries:
        return sorted((e.name for e in entries if e.is_dir() and not e.name.startswith(".")),
                      key=natural_key)


def slides(fmt, folder):
    """Images in a folder as {name: mtime}, in order."""
    with suppress(FileNotFoundError), os.scandir(os.path.join(SLIDES_DIR, fmt, folder)) as entries:
        found = {e.name: int(e.stat().st_mtime) for e in entries if e.is_file() and is_image(e.name)}
        return {n: found[n] for n in sorted(found, key=natural_key)}
    return {}


def folder_path(fmt, folder):
    """Path of an existing folder. Anything else, "../" tricks included, is a 404."""
    if fmt not in FORMATS or folder not in folders(fmt):
        abort(404)
    return os.path.join(SLIDES_DIR, fmt, folder)


def slide_path(fmt, folder, name):
    path = folder_path(fmt, folder)
    if name not in slides(fmt, folder):
        abort(404)
    return os.path.join(path, name)


def drop_thumb(fmt, folder, name):
    with suppress(FileNotFoundError):
        os.remove(os.path.join(THUMB_DIR, fmt, folder, name + ".jpg"))


# --- What the screen shows ---

def playlist_paths():
    """This screen's slideshow: switched-on slides in switched-on folders."""
    paths = [os.path.join(PLAY_DIR, folder, name)
             for folder in folders(FORMAT) if f"{FORMAT}/{folder}" not in state["folders_off"]
             for name in slides(FORMAT, folder) if f"{FORMAT}/{folder}/{name}" not in state["slides_off"]]
    if state["shuffle"]:
        random.shuffle(paths)
    return paths


def load_playlist(paths, start=None):
    """Give mpv a new playlist. Without `start`, the image on screen stays if it is
    still in the slideshow (no flicker), otherwise the slide that was due next follows."""
    current = mpv(["get_property", "path"])[0]
    if not paths:
        mpv(["stop"])
        return
    if start is None and current in paths:  # swap everything around the image on screen
        i = paths.index(current)
        mpv(["playlist-clear"], *(["loadfile", p, "append"] for p in paths[i + 1:] + paths[:i]))
        return
    if start is None:
        old = mpv_playlist()
        i = old.index(current) if current in old else -1
        start = next((p for p in old[i + 1:] + old[:i + 1] if p in paths), paths[0])
    i = paths.index(start)
    paths = paths[i:] + paths[:i]
    mpv(["loadfile", paths[0], "replace"], *(["loadfile", p, "append"] for p in paths[1:]))


def write_playlist_file(paths):
    global synced
    write_file(PLAYLIST_FILE, "#EXTM3U\n" + "".join(p + "\n" for p in paths))
    synced = sorted(paths)


def sync_player():
    """Bring the player, and the playlist file it starts with, in line with the library."""
    paths = playlist_paths()
    write_playlist_file(paths)
    with suppress(MpvError):  # if mpv is down it reads the playlist file when it starts
        state_now = player_state()
        if state_now["presenting"]:
            return  # a presentation keeps going, Resume slideshow brings the new slideshow
        if state_now["pinned"] and state_now["path"] and os.path.exists(state_now["path"]):
            return  # "Only this" stays on screen, Resume brings the new slideshow
        mpv(*NORMAL_MODE)
        load_playlist(paths)


def pick_up_outside_changes():
    """Slides copied in or deleted without the web page (over the network, from a
    USB stick) join or leave the slideshow. Runs every 30 seconds."""
    with lock:
        if sorted(playlist_paths()) != synced:
            sync_player()


def watch_library():
    while True:
        time.sleep(30)
        with suppress(Exception):  # e.g. a folder deleted halfway through a check
            pick_up_outside_changes()


# --- Presentation clickers ---
# A clicker (like a Logitech presenter with a USB dongle) is a keyboard to the Pi. These keys,
# from any keyboard plugged into the Pi, move the slides whichever window has the keyboard focus.
CLICKER_KEYS = {109: "next", 106: "next", 108: "next",  # Page Down, Right, Down
                104: "prev", 105: "prev", 103: "prev"}  # Page Up, Left, Up
INPUT_DIR, INPUT_SYS = "/dev/input", "/sys/class/input"
EVENT = struct.Struct("llHHi")  # Linux struct input_event: time (two longs), type, code, value
EV_KEY, KEY_PRESSED = 1, 1  # value 2 is a held key repeating: skipped, one press is one step
unreadable = set()  # devices we were not allowed to open, reported once


def clicker_devices():
    """Input devices that have any of the clicker keys (keyboards, clickers, not mice)."""
    found, digits = [], struct.calcsize("l") * 2  # hex digits per word of the key bitmap
    for path in sorted(glob.glob(os.path.join(INPUT_DIR, "event*"))):
        with suppress(OSError, ValueError):
            with open(os.path.join(INPUT_SYS, os.path.basename(path), "device/capabilities/key")) as f:
                keys = int("".join(w.zfill(digits) for w in f.read().split()) or "0", 16)
            if any(keys >> code & 1 for code in CLICKER_KEYS):
                found.append(path)
    return found


def pressed(data):
    """The clicker actions ("next", "prev") in input events read from a device."""
    events = (EVENT.unpack_from(data, i) for i in range(0, len(data) - EVENT.size + 1, EVENT.size))
    return [CLICKER_KEYS[code] for _, _, kind, code, value in events
            if kind == EV_KEY and value == KEY_PRESSED and code in CLICKER_KEYS]


def poll_clickers(devices, timeout=3):
    """One round: open newly plugged-in clickers, then act on key presses for up to `timeout` s."""
    for path in clicker_devices():
        if path not in devices:
            try:
                devices[path] = open(path, "rb", buffering=0)
            except PermissionError:
                if path not in unreadable:
                    unreadable.add(path)
                    print(f"Cannot read {path}: add this user to the input group (see README)", flush=True)
            except OSError:
                pass
    if not devices:
        time.sleep(timeout)
        return
    for device in select.select(list(devices.values()), [], [], timeout)[0]:
        try:
            data = device.read(EVENT.size * 64)
        except OSError:
            data = b""
        if not data:  # unplugged
            device.close()
            del devices[next(p for p, d in devices.items() if d is device)]
            continue
        for action in pressed(data):
            with suppress(MpvError):
                clicker_pressed(action)


def watch_clickers():
    devices = {}
    while True:
        try:
            poll_clickers(devices)
        except Exception as e:  # keep listening whatever happens
            print(f"Clicker: {e}", flush=True)
            time.sleep(3)


def where(path):
    """{"folder", "name"} of a path in this screen's format folder, else None."""
    folder, name = os.path.split(os.path.relpath(path, PLAY_DIR)) if path else ("", "")
    if not folder or os.sep in folder or folder.startswith(".."):
        return None
    return {"folder": folder, "name": name}


def save_upload(file, folder_dir):
    # Some browsers send the path inside a picked folder ("Digger/a.jpg"); keep only the name.
    base, ext = os.path.splitext(file.filename.replace("\\", "/").rsplit("/", 1)[-1])
    name = unique_name(folder_dir, (secure_filename(base) or "image") + ext.lower())
    tmp = os.path.join(folder_dir, f".{name}.part")  # hidden until complete
    try:
        file.save(tmp)
        os.replace(tmp, os.path.join(folder_dir, name))
    finally:  # no half-written leftovers if the disk fills up
        with suppress(FileNotFoundError):
            os.remove(tmp)
    return name


def body():
    return request.get_json(silent=True) or {}


def mutating(view):
    """Run changes one at a time (several staff members may click at once)."""
    @wraps(view)
    def locked(*args, **kwargs):
        with lock:
            return view(*args, **kwargs)
    return locked


@app.before_request
def require_login():
    if PASSWORD and request.endpoint != "static":  # the icon needs no login (phones fetch it for the home screen)
        auth = request.authorization
        given = f"{auth.username}:{auth.password}" if auth else ""
        if not hmac.compare_digest(given.encode(), f"{USERNAME}:{PASSWORD}".encode()):
            return Response("Login required\n", 401, {"WWW-Authenticate": 'Basic realm="Presenter"'})
    # Only our own page sends this header, so other websites cannot send commands.
    if request.method not in ("GET", "HEAD") and request.headers.get("X-Requested-With") != "presenter":
        abort(400)


@app.errorhandler(MpvError)
def mpv_error(e):
    return jsonify(error=str(e)), 503


@app.errorhandler(404)
def not_found(e):
    return jsonify(error="Not found. It may have been moved or deleted."), 404


@app.errorhandler(413)
def too_large(e):
    return jsonify(error=f"File is too large (max {MAX_UPLOAD_MB} MB)"), 413


@app.get("/")
def index():
    halls = [{"name": h["name"], "base": "" if h["local"] else f"/halls/{i}"} for i, h in enumerate(HALLS)]
    return render_template("index.html", max_upload_mb=MAX_UPLOAD_MB, halls=halls)


PASSED_ON = ("Content-Type", "Cache-Control")  # answer headers passed back from another Pi


@app.route("/halls/<int:i>/<path:rest>", methods=["GET", "POST", "DELETE"])
def other_hall(i, rest):
    """What is done in another hall's tab: passed on to that hall's Pi, its answer passed back."""
    if not 0 <= i < len(HALLS) or HALLS[i]["local"] or not rest.startswith(("api/", "thumb/")):
        abort(404)
    hall = HALLS[i]
    url = f"{hall['url']}/{quote(rest)}" + (f"?{request.query_string.decode()}" if request.query_string else "")
    headers = {k: v for k, v in request.headers.items() if k in ("Content-Type", "X-Requested-With", "Authorization")}
    data = request.get_data() if request.method != "GET" else None
    try:
        with other_pis.open(Request(url, data=data, headers=headers, method=request.method),
                            timeout=5 if request.method == "GET" else 600) as answer:
            return Response(answer.read(), answer.status, {k: v for k, v in answer.headers.items() if k in PASSED_ON})
    except HTTPError as answer:  # the other Pi answered, with an error: pass it back as it is
        return Response(answer.read(), answer.code, {k: v for k, v in answer.headers.items() if k in PASSED_ON})
    except (URLError, OSError) as e:
        return jsonify(error=f"The Pi of {hall['name']} is not reachable ({getattr(e, 'reason', e)})."), 502


@app.get("/api/library")
def library():
    return jsonify(hall={"name": HALL_NAME, "format": FORMAT, "label": FORMATS[FORMAT][0],
                         "ratio": FORMATS[FORMAT][1], "size": SIZES[FORMAT]},
                   duration=state["duration"], shuffle=state["shuffle"], formats={
        fmt: [{"name": folder, "on": f"{fmt}/{folder}" not in state["folders_off"],
               "slides": [{"name": n, "mtime": t, "on": f"{fmt}/{folder}/{n}" not in state["slides_off"]}
                          for n, t in slides(fmt, folder).items()]}
              for folder in folders(fmt)]
        for fmt in FORMATS})


@app.get("/api/status")
def status():
    state_now = player_state()
    return jsonify(paused=state_now["paused"], pinned=state_now["pinned"],
                   presenting=state_now["presenting"], position=state_now["position"],
                   count=state_now["count"], current=where(state_now["path"]))


@app.post("/api/settings")
@mutating
def settings():
    data = body()
    if "duration" in data:
        try:
            duration = float(data["duration"])
        except (TypeError, ValueError):
            duration = 0
        if not 1 <= duration <= 3600:
            return jsonify(error="Seconds per slide must be between 1 and 3600"), 400
        state["duration"] = duration
        with suppress(MpvError):  # applies to the slide on screen too
            mpv(["set_property", "image-display-duration", duration])
    if "shuffle" in data:
        state["shuffle"] = bool(data["shuffle"])
    save_state()
    if "shuffle" in data:
        sync_player()
    return jsonify(ok=True)


PLAYER_ACTIONS = {
    "next": ["playlist-next"],
    "prev": ["playlist-prev"],
    "pause": ["set_property", "pause", True],
    "play": ["set_property", "pause", False],
}


@app.post("/api/player/<action>")
def player(action):
    if action not in PLAYER_ACTIONS:
        abort(404)
    mpv(PLAYER_ACTIONS[action])
    return jsonify(ok=True)


def clicker_pressed(action):
    """Next or previous from a presentation clicker: like the buttons on the page."""
    if not player_state()["pinned"]:  # Next and Previous are off in "Only this" mode
        mpv(PLAYER_ACTIONS[action])


@app.post("/api/show/<folder>/<name>")
@mutating
def show(folder, name):
    path = slide_path(FORMAT, folder, name)
    playing = mpv_playlist()
    if not player_state()["pinned"] and path in playing:  # also jumps within a presentation
        mpv(["playlist-play-index", playing.index(path)])
        return jsonify(ok=True)
    paths = playlist_paths()
    if path not in paths:
        return jsonify(error="This slide is not in the slideshow: it or its folder is switched off."), 409
    mpv(*NORMAL_MODE)
    load_playlist(paths, start=path)
    return jsonify(ok=True)


@app.post("/api/pin/<folder>/<name>")
@mutating
def pin(folder, name):
    path = slide_path(FORMAT, folder, name)
    mpv(*NORMAL_MODE, ["set_property", "loop-file", "inf"], ["loadfile", path, "replace"])
    return jsonify(ok=True)


@app.post("/api/present/<folder>")
@mutating
def present(folder):
    """Present a folder: its switched-on slides in order, paused, one step at a time
    (Next, Previous or a clicker), not starting over at the end. Also works for a folder
    that is switched off in the slideshow. {"start": name} starts at that slide.
    Leaves the slideshow settings alone: Resume slideshow goes back to it."""
    folder_path(FORMAT, folder)
    if not present_folder(folder, str(body().get("start", ""))):
        return jsonify(error="This folder has no switched-on slides to present."), 409
    return jsonify(ok=True)


def present_folder(folder, start=""):
    names = [n for n in slides(FORMAT, folder) if f"{FORMAT}/{folder}/{n}" not in state["slides_off"]]
    if not names:
        return False
    i = names.index(start) if start in names else 0
    paths = [os.path.join(PLAY_DIR, folder, n) for n in names]
    # The start slide goes on screen first and is moved to its place, so slide 1 never flashes up.
    first = (["playlist-clear"] if mpv(["get_property", "path"])[0] == paths[i]
             else ["loadfile", paths[i], "replace"])
    mpv(["set_property", "pause", True], ["set_property", "loop-file", "no"],
        ["set_property", "loop-playlist", "no"], ["set_property", "keep-open", "yes"], first,
        *(["loadfile", p, "append"] for p in paths[:i] + paths[i + 1:]), ["playlist-move", 0, i + 1])
    return True


# --- PDF presentations: each page becomes a slide in a new folder ---

def pdf_pages(pdf):
    """Each page's size in points, turned as it is shown: [(width, height), ...]."""
    info = subprocess.run(["pdfinfo", "-f", "1", "-l", "9999", pdf], capture_output=True, text=True, timeout=60)
    if info.returncode:
        raise ValueError(info.stderr.strip().splitlines()[-1] if info.stderr.strip() else "not a PDF")
    sizes, turns = {}, {}
    for line in info.stdout.splitlines():
        if m := re.match(r"Page\s+(\d+) size:\s+([\d.]+) x ([\d.]+)", line):
            sizes[int(m[1])] = (float(m[2]), float(m[3]))
        elif m := re.match(r"Page\s+(\d+) rot:\s+(\d+)", line):
            turns[int(m[1])] = int(m[2]) % 180 == 90
    return [(h, w) if turns.get(n) else (w, h) for n, (w, h) in sorted(sizes.items())]


def render_pdf(pdf, out_dir):
    """Renders every page as a JPG that fits this screen's picture (no cropping).
    Returns the number of pages."""
    box_w, box_h = SIZES[FRAMING]
    pages = pdf_pages(pdf)
    if not pages:
        raise ValueError("the PDF has no pages")
    digits = max(2, len(str(len(pages))))
    for n, (w, h) in enumerate(pages, 1):
        dpi = 72 * min(box_w / w, box_h / h)
        stem = os.path.join(out_dir, f"Page {n:0{digits}d}")
        done = subprocess.run(["pdftoppm", "-f", str(n), "-l", str(n), "-singlefile", "-r", f"{dpi:.3f}",
                               "-jpeg", "-jpegopt", "quality=92", pdf, stem],
                              capture_output=True, text=True, timeout=300)
        if done.returncode or not os.path.exists(stem + ".jpg"):
            raise ValueError(f"page {n} could not be drawn")
    return len(pages)


def pdf_folder_name(filename):
    base = os.path.splitext(filename.replace("\\", "/").rsplit("/", 1)[-1])[0]
    name = " ".join(re.sub(r"[_\x00-\x1f]", " ", base).split()).lstrip(".")[:52].strip() or "Presentation"
    taken = {f.lower() for f in folders(FORMAT)}
    candidate, n = name, 2
    while candidate.lower() in taken:
        candidate, n = f"{name} ({n})", n + 1
    return candidate


@app.post("/api/pdf")
def present_pdf():
    """One PDF: its pages become slides in a new folder of this screen's format, switched
    off in the slideshow. With form field present=1 the presentation starts on page 1."""
    file = request.files.get("file")
    if not file or not file.filename.lower().endswith(".pdf"):
        return jsonify(error="Please choose a PDF file."), 400
    if not shutil.which("pdftoppm") or not shutil.which("pdfinfo"):
        return jsonify(error="This Pi cannot open PDFs yet: run sudo apt install poppler-utils on it."), 501
    if shutil.disk_usage(SLIDES_DIR).free < MIN_FREE_MB * 1024 * 1024:
        return jsonify(error="The Pi is running out of disk space, delete some images first"), 507
    # Drawn into a hidden folder without the lock (it takes a while), then put in place at once.
    work = tempfile.mkdtemp(prefix=".pdf-", dir=PLAY_DIR)
    try:
        pdf = os.path.join(work, ".upload.pdf")
        file.save(pdf)
        try:
            pages = render_pdf(pdf, work)
        except (ValueError, subprocess.TimeoutExpired) as e:
            return jsonify(error=f"{file.filename}: this PDF could not be opened ({e})."), 400
        os.remove(pdf)
        with lock:
            name = pdf_folder_name(file.filename)
            os.rename(work, os.path.join(PLAY_DIR, name))
            switch(f"{FORMAT}/{name}", "folders_off", False)
            changed(FORMAT)
            presenting = False
            if request.form.get("present") == "1":
                with suppress(MpvError):  # the slides are kept either way
                    presenting = present_folder(name)
        return jsonify(ok=True, folder=name, pages=pages, presenting=presenting)
    finally:
        shutil.rmtree(work, ignore_errors=True)  # gone already when it worked


@app.post("/api/resume")
@mutating
def resume():
    """Back to the slideshow, from "Only this" or a presentation."""
    mpv(*NORMAL_MODE, ["set_property", "pause", False])
    sync_player()  # continues from the image on screen
    return jsonify(ok=True)


@app.post("/api/folders/<fmt>")
@mutating
def create_folder(fmt):
    if fmt not in FORMATS:
        abort(404)
    name = " ".join(str(body().get("name", "")).split())
    if not re.fullmatch(r"[^/\\\x00-\x1f.][^/\\\x00-\x1f]{0,59}", name):
        return jsonify(error="A folder name needs 1 to 60 characters, without / or \\, "
                             "and must not start with a dot."), 400
    if name.lower() in (f.lower() for f in folders(fmt)):
        return jsonify(error=f'A folder called "{name}" already exists.'), 409
    os.mkdir(os.path.join(SLIDES_DIR, fmt, name))
    return jsonify(ok=True, name=name)


@app.delete("/api/folders/<fmt>/<folder>")
@mutating
def delete_folder(fmt, folder):
    """Deletes an empty folder; with ?with_slides=1 also a full one, slides and all."""
    path = folder_path(fmt, folder)
    if request.args.get("with_slides") == "1":
        shutil.rmtree(path)
        shutil.rmtree(os.path.join(THUMB_DIR, fmt, folder), ignore_errors=True)
    else:
        try:
            os.rmdir(path)
        except OSError:
            return jsonify(error="The folder is not empty."), 409
    switch(f"{fmt}/{folder}", "folders_off", True)
    state["slides_off"] = [k for k in state["slides_off"] if not k.startswith(f"{fmt}/{folder}/")]
    changed(fmt)
    return jsonify(ok=True)


@app.post("/api/folders/<fmt>/<folder>/switch")
@mutating
def switch_folder(fmt, folder):
    """{"on": true/false}; with "only": true every other folder is switched off."""
    folder_path(fmt, folder)
    data = body()
    if data.get("only"):
        for other in folders(fmt):
            switch(f"{fmt}/{other}", "folders_off", other == folder)
    else:
        switch(f"{fmt}/{folder}", "folders_off", bool(data.get("on")))
    changed(fmt)
    return jsonify(ok=True)


@app.post("/api/upload/<fmt>/<folder>")
@mutating
def upload(fmt, folder):
    folder_dir = folder_path(fmt, folder)
    files = request.files.getlist("files")
    if not files:
        return jsonify(error="No file received"), 400
    for f in files:
        if os.path.splitext(f.filename or "")[1].lower() not in EXTENSIONS:  # the name is cleaned up later
            return jsonify(error=f"{f.filename}: only JPG, PNG, WebP and GIF images are allowed"), 400
    if shutil.disk_usage(SLIDES_DIR).free < MIN_FREE_MB * 1024 * 1024:
        return jsonify(error="The Pi is running out of disk space, delete some images first"), 507
    saved = [save_upload(f, folder_dir) for f in files]
    if fmt == FORMAT:
        sync_player()
    return jsonify(saved=saved)


# Slide changes, used for one slide and for several at once.

def set_slide(fmt, folder, name, on):
    switch(f"{fmt}/{folder}/{name}", "slides_off", on)


def move_slide_file(fmt, folder, name, to):
    """Moves a slide to folder `to` (keeping it off if it was off). Returns its new name."""
    if to == folder:
        return name
    target = os.path.join(SLIDES_DIR, fmt, to)
    new_name = unique_name(target, name)
    os.rename(os.path.join(SLIDES_DIR, fmt, folder, name), os.path.join(target, new_name))
    drop_thumb(fmt, folder, name)
    if f"{fmt}/{folder}/{name}" in state["slides_off"]:
        set_slide(fmt, folder, name, True)
        set_slide(fmt, to, new_name, False)
    return new_name


def delete_slide_file(fmt, folder, name):
    os.remove(os.path.join(SLIDES_DIR, fmt, folder, name))
    drop_thumb(fmt, folder, name)
    set_slide(fmt, folder, name, True)  # forget that it was off


def changed(fmt):
    """Save the switches and, for this screen's format, update the slideshow."""
    save_state()
    if fmt == FORMAT:
        sync_player()


@app.post("/api/slides/<fmt>/<folder>/<name>/switch")
@mutating
def switch_slide(fmt, folder, name):
    slide_path(fmt, folder, name)
    set_slide(fmt, folder, name, bool(body().get("on")))
    changed(fmt)
    return jsonify(ok=True)


@app.post("/api/slides/<fmt>/<folder>/<name>/move")
@mutating
def move_slide(fmt, folder, name):
    slide_path(fmt, folder, name)
    to = str(body().get("to", ""))
    folder_path(fmt, to)
    new_name = move_slide_file(fmt, folder, name, to)
    changed(fmt)
    return jsonify(ok=True, name=new_name)


@app.delete("/api/slides/<fmt>/<folder>/<name>")
@mutating
def delete_slide(fmt, folder, name):
    slide_path(fmt, folder, name)
    delete_slide_file(fmt, folder, name)
    changed(fmt)
    return jsonify(ok=True)


@app.post("/api/slides/<fmt>/<folder>")
@mutating
def change_slides(fmt, folder):
    """Several slides at once: {"names": [...], "action": "delete", "move", "on" or "off",
    "to": target folder for "move"}. The slideshow is updated once, at the end."""
    folder_path(fmt, folder)
    data = body()
    names, action, to = data.get("names"), data.get("action"), str(data.get("to", ""))
    if not isinstance(names, list) or action not in ("delete", "move", "on", "off"):
        return jsonify(error='Needs "names" and an "action": delete, move, on or off'), 400
    if action == "move":
        folder_path(fmt, to)  # an unknown target is a 404 before anything is touched
    present = slides(fmt, folder)
    done = [n for n in dict.fromkeys(map(str, names)) if n in present]  # gone ones are skipped
    for name in done:
        if action == "delete":
            delete_slide_file(fmt, folder, name)
        elif action == "move":
            move_slide_file(fmt, folder, name, to)
        else:
            set_slide(fmt, folder, name, action == "on")
    changed(fmt)
    return jsonify(done=len(done), skipped=len(names) - len(done))


@app.get("/thumb/<fmt>/<folder>/<name>")
def thumb(fmt, folder, name):
    src = slide_path(fmt, folder, name)
    if Image is None:
        return send_file(src, max_age=86400)
    dst = os.path.join(THUMB_DIR, fmt, folder, name + ".jpg")
    if not os.path.exists(dst) or os.path.getmtime(dst) < os.path.getmtime(src):
        with thumb_slots:
            try:
                with Image.open(src) as im:
                    im.draft("RGB", (THUMB_SIZE, THUMB_SIZE))  # fast JPEG downscale while decoding
                    small = ImageOps.exif_transpose(im).convert("RGB")
                small.thumbnail((THUMB_SIZE, THUMB_SIZE))
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                tmp = f"{dst}.{threading.get_ident()}.tmp"
                small.save(tmp, "JPEG", quality=80)
                os.replace(tmp, dst)
            except Exception:  # Pillow cannot read it, let the browser try the original
                return send_file(src, max_age=60)
    return send_file(dst, max_age=86400)


state, synced = load_state(), []
with suppress(OSError):  # the files mpv starts with, in case they are missing or outdated
    save_state()
    write_playlist_file(playlist_paths())

if __name__ == "__main__":
    if not PASSWORD:
        print("No login on the web page (PRESENTER_PASSWORD is not set)")
    threading.Thread(target=watch_library, daemon=True).start()
    threading.Thread(target=watch_clickers, daemon=True).start()
    try:
        from waitress import serve
    except ImportError:
        app.run(host="0.0.0.0", port=PORT, threaded=True)
    else:
        print(f"Presenter running on http://0.0.0.0:{PORT}")
        serve(app, host="0.0.0.0", port=PORT, threads=8)
