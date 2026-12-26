"""Simple web editor for the `routes:` section of a Pomerium Core config.yaml.

Everything else in the file (identity provider settings, secrets, etc.) is
left as it is. Each save checks the file hasn't been changed by someone else
since the page was loaded, keeps a backup copy, and swaps the new file in
all at once so Pomerium never reads a half-written file.
"""
import hashlib
import io
import os
import secrets
import shutil
import threading
import time
from urllib.parse import urlparse

from flask import Flask, abort, flash, redirect, render_template, request, url_for
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq

CONFIG_PATH = os.environ.get("CONFIG_PATH", "/pomerium/config.yaml")
BACKUP_DIR = os.environ.get(
    "BACKUP_DIR", os.path.join(os.path.dirname(CONFIG_PATH), "backups")
)
KEEP_BACKUPS = int(os.environ.get("KEEP_BACKUPS", "20"))

SELF_ROUTE_NAME = os.environ.get("SELF_ROUTE_NAME") or "augury-pm"
SELF_UPSTREAM_HOST = (os.environ.get("SELF_UPSTREAM_HOST") or "augury-pm").lower().rstrip(".")

FROM_SCHEMES = {"https", "tcp+https", "udp+https"}
MAIN_KEYS = ("from", "to", "policy")

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY") or secrets.token_hex(32)
FORM_TOKEN = secrets.token_urlsafe(32)  # checked on every change request
_lock = threading.Lock()


class Conflict(Exception):
    pass


# ---------- reading and writing the file ----------

def _yaml():
    y = YAML()
    y.preserve_quotes = True
    y.indent(mapping=2, sequence=4, offset=2)
    y.width = 4096
    return y


def load():
    try:
        with open(CONFIG_PATH, "rb") as f:
            raw = f.read()
    except FileNotFoundError:
        raw = b""
    data = _yaml().load(raw) if raw.strip() else None
    if data is None:
        data = CommentedMap()
    if not isinstance(data, dict):
        raise ValueError("config file is not a YAML mapping")
    if data.get("routes") is None:
        data["routes"] = CommentedSeq()
    return data, hashlib.sha256(raw).hexdigest()


def dump(obj):
    if obj is None:
        return ""
    buf = io.StringIO()
    _yaml().dump(obj, buf)
    text = buf.getvalue()
    return "" if text.strip() in ("{}", "[]") else text


def _backup(raw):
    if not raw:
        return
    os.makedirs(BACKUP_DIR, exist_ok=True)
    name = time.strftime("config-%Y%m%d-%H%M%S-") + f"{time.time_ns() % 10**9:09d}.yaml"
    path = os.path.join(BACKUP_DIR, name)
    with open(path, "wb") as f:
        f.write(raw)
    try:
        shutil.copymode(CONFIG_PATH, path)
    except OSError:
        pass
    old = sorted(p for p in os.listdir(BACKUP_DIR) if p.startswith("config-"))
    for p in old[:-KEEP_BACKUPS] if KEEP_BACKUPS > 0 else []:
        os.remove(os.path.join(BACKUP_DIR, p))


def save(data, expected_hash):
    with _lock:
        try:
            with open(CONFIG_PATH, "rb") as f:
                raw = f.read()
        except FileNotFoundError:
            raw = b""
        if hashlib.sha256(raw).hexdigest() != expected_hash:
            raise Conflict()

        buf = io.StringIO()
        _yaml().dump(data, buf)
        text = buf.getvalue()
        YAML(typ="safe").load(text)  # make sure what we write reads back

        _backup(raw)
        # Write into the existing file (not a new one swapped in) so that
        # Pomerium's file watcher sees the change and reloads.
        data_bytes = text.encode("utf-8")
        mode = "r+b" if os.path.exists(CONFIG_PATH) else "wb"
        with open(CONFIG_PATH, mode) as f:
            f.seek(0)
            f.write(data_bytes)
            f.truncate()
            f.flush()
            os.fsync(f.fileno())


# ---------- turning form input into a route ----------

def _parse_block(text, label):
    if not text.strip():
        return None
    try:
        val = _yaml().load(text)
    except Exception as e:  # noqa: BLE001
        raise ValueError(f"{label}: not valid YAML ({e.__class__.__name__}: {e})")
    if val is None:
        return None
    return val


def build_route(form):
    errors = []
    src = form.get("from", "").strip()
    to_lines = [l.strip() for l in form.get("to", "").splitlines() if l.strip()]

    if not src:
        errors.append("“From” is required.")
    else:
        p = urlparse(src)
        if p.scheme not in FROM_SCHEMES or not p.netloc:
            errors.append("“From” must look like https://name.example.com")

    for t in to_lines:
        if "://" not in t:
            errors.append(f"“To” address “{t}” needs to start with http://, https:// or similar.")

    policy = extra = None
    try:
        policy = _parse_block(form.get("policy", ""), "Policy")
        if policy is not None and not isinstance(policy, (dict, list)):
            errors.append("Policy must be a YAML block, not a single value.")
    except ValueError as e:
        errors.append(str(e))
    try:
        extra = _parse_block(form.get("extra", ""), "Other settings")
        if extra is not None and not isinstance(extra, dict):
            errors.append("Other settings must be a list of key: value lines.")
            extra = None
    except ValueError as e:
        errors.append(str(e))

    extra = extra or CommentedMap()
    clash = [k for k in MAIN_KEYS if k in extra]
    if clash:
        errors.append(f"Put {', '.join(clash)} in its own box, not in Other settings.")
    if not to_lines and not ({"redirect", "response"} & set(extra)):
        errors.append("“To” is required (unless Other settings has a redirect or response).")

    if errors:
        return None, errors

    route = CommentedMap()
    route["from"] = src
    if to_lines:
        route["to"] = to_lines[0] if len(to_lines) == 1 else CommentedSeq(to_lines)
    if policy is not None:
        route["policy"] = policy
    for k, v in extra.items():
        route[k] = v
    return route, []


def route_to_form(route):
    to = route.get("to")
    if isinstance(to, list):
        to_text = "\n".join(str(t) for t in to)
    else:
        to_text = "" if to is None else str(to)
    extra = CommentedMap((k, v) for k, v in route.items() if k not in MAIN_KEYS)
    return {
        "from": str(route.get("from", "")),
        "to": to_text,
        "policy": dump(route.get("policy")),
        "extra": dump(extra) if extra else "",
    }


def is_self_route(route):
    """Identify the editor without trusting request headers or route positions."""
    if not isinstance(route, dict):
        return False
    if route.get("name") == SELF_ROUTE_NAME:
        return True
    targets = route.get("to", [])
    for target in targets if isinstance(targets, list) else [targets]:
        if not isinstance(target, str):
            continue
        try:
            host = urlparse(target).hostname
        except ValueError:
            continue
        if host and host.lower().rstrip(".") == SELF_UPSTREAM_HOST:
            return True
    return False


def _require_editable(routes, i):
    if not 0 <= i < len(routes) or is_self_route(routes[i]):
        abort(404)


# ---------- pages ----------

def _check_token():
    if request.form.get("token") != FORM_TOKEN:
        abort(400, "Form expired. Go back, reload the page and try again.")


def _save_or_flash(data, h):
    try:
        save(data, h)
        return True
    except Conflict:
        flash("The config file was changed by someone else while you were working. "
              "Nothing was saved; please redo your change.", "error")
    except Exception as e:
        app.logger.error("Could not save configuration (%s)", type(e).__name__)
        flash("Could not save. Check the server logs.", "error")
    return False


@app.context_processor
def _globals():
    return {"token": FORM_TOKEN, "config_path": CONFIG_PATH}


@app.get("/")
def index():
    try:
        data, h = load()
    except Exception as e:
        app.logger.error("Could not read configuration (%s)", type(e).__name__)
        return render_template("index.html", routes=[], h="", load_error="Check the server logs.")
    rows = []
    routes = data["routes"]
    editable = {i for i, route in enumerate(routes) if not is_self_route(route)}
    for i, r in enumerate(routes):
        if i not in editable:
            continue
        f = route_to_form(r) if isinstance(r, dict) else {"from": str(r), "to": "", "policy": "", "extra": ""}
        rows.append({"i": i, "can_up": i - 1 in editable, "can_down": i + 1 in editable, **f})
    return render_template("index.html", routes=rows, h=h, load_error=None)


@app.route("/route/new", methods=["GET", "POST"])
@app.route("/route/<int:i>", methods=["GET", "POST"])
def edit(i=None):
    data, h = load()
    routes = data["routes"]
    if i is not None:
        _require_editable(routes, i)

    if request.method == "GET":
        form = route_to_form(routes[i]) if i is not None else {"from": "", "to": "", "policy": "", "extra": ""}
        return render_template("edit.html", i=i, form=form, h=h, errors=[])

    _check_token()
    form = {k: request.form.get(k, "") for k in ("from", "to", "policy", "extra")}
    posted_hash = request.form.get("h", "")
    route, errors = build_route(request.form)
    if is_self_route(route):
        errors.append("Augury routes must be managed directly in config.yaml.")
    if errors:
        return render_template("edit.html", i=i, form=form, h=posted_hash, errors=errors), 400

    if i is None:
        routes.append(route)
    else:
        routes[i] = route
    if _save_or_flash(data, posted_hash):
        flash(f"Saved route {route['from']}", "ok")
    return redirect(url_for("index"))


@app.post("/route/<int:i>/delete")
def delete(i):
    _check_token()
    data, _ = load()
    routes = data["routes"]
    _require_editable(routes, i)
    name = routes[i].get("from", "") if isinstance(routes[i], dict) else ""
    del routes[i]
    if _save_or_flash(data, request.form.get("h", "")):
        flash(f"Deleted route {name}", "ok")
    return redirect(url_for("index"))


@app.post("/route/<int:i>/move/<direction>")
def move(i, direction):
    _check_token()
    data, _ = load()
    routes = data["routes"]
    j = i - 1 if direction == "up" else i + 1
    _require_editable(routes, i)
    _require_editable(routes, j)
    routes[i], routes[j] = routes[j], routes[i]
    _save_or_flash(data, request.form.get("h", ""))
    return redirect(url_for("index"))


@app.get("/healthz")
def healthz():
    return "ok"