"""FLSUN_Updater hook for Fluidd on the FLSun T1 Pro.

Fluidd gets its own nginx site, written from fluidd_nginx.conf, beside
FLSun's Mainsail site. Moonraker serves both, and both read the same
cameras from Moonraker. flsun_plugins.cfg's [web] port_80 picks which one
is on port 80 (Mainsail by default); the other is on port 81. The WEB macro
sets it. Only the listen lines of FLSun's Mainsail site change, so other
plugins' changes to that site stay.

Every Fluidd update replaces its config.json, which drops FLSUN_theme's
FLSUN preset, so this hook puts it back while that plugin is installed.
"""

import configparser
import os
import re
import shutil
import subprocess

HOOKS_DIR = os.path.dirname(os.path.realpath(__file__))
TEMPLATE = os.path.join(HOOKS_DIR, "fluidd_nginx.conf")
PORTS = (80, 81)
SITE = "/etc/nginx/sites-available/fluidd"
ENABLED = "/etc/nginx/sites-enabled/fluidd"
MAINSAIL_SITE = "/etc/nginx/sites-available/mainsail"
SELECTION = os.path.expanduser("~pi/printer_data/config/flsun_plugins.cfg")
LISTEN_RE = re.compile(r"^(\s*listen\s+(?:\[::\]:)?)(80|81)\b", re.M)
MARKER = "Written by FLSUN_Updater's fluidd hook"
THEME_REPO = os.path.expanduser("~pi/FLSUN_theme")
THEME_LINK = os.path.expanduser("~pi/printer_data/config/.fluidd-theme")


def _fluidd_first():
    """True if flsun_plugins.cfg puts Fluidd on port 80."""
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read(SELECTION)
    except configparser.Error:
        return False
    return parser.get("web", "port_80", fallback="").strip().lower() == "fluidd"


def _ports():
    """(Fluidd's port, Mainsail's port)."""
    return PORTS if _fluidd_first() else PORTS[::-1]


def _render(spec, port):
    with open(TEMPLATE) as f:
        text = f.read()
    return text.replace("@PORT@", str(port)).replace("@ROOT@", spec["abspath"])


def _read(path):
    try:
        with open(path) as f:
            return f.read()
    except FileNotFoundError:
        return None


def _write(path, text):
    with open(path, "w") as f:
        f.write(text)


def _set_mainsail_port(port, log):
    """Moves FLSun's Mainsail site to the port; returns its old text if
    it changed, else None."""
    text = _read(MAINSAIL_SITE)
    if text is None:
        return None
    new = LISTEN_RE.sub(lambda m: m.group(1) + str(port), text)
    if new == text:
        return None
    _write(MAINSAIL_SITE, new)
    log("Mainsail moves to port %d" % port)
    return text


def _nginx(log, *args):
    res = subprocess.run(["nginx"] + list(args), stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, universal_newlines=True)
    if res.returncode != 0:
        for line in res.stdout.strip().splitlines():
            log("  | " + line)
    return res.returncode == 0


def _reload(log):
    if subprocess.call(["systemctl", "reload", "nginx"]) != 0:
        log("WARNING: nginx didn't reload; Fluidd's site applies at the next "
            "boot")


def _ensure_site(spec, log):
    """Writes and enables the site; reloads nginx if anything changed."""
    if not os.path.isdir(os.path.dirname(SITE)):
        log("WARNING: nginx's sites folder not found; Fluidd isn't served")
        return
    port, mainsail_port = _ports()
    text = _render(spec, port)
    current = _read(SITE)
    changed = False
    if current != text:
        if current is not None and MARKER not in current:
            log("Keeping the existing Fluidd site as %s.bak" % SITE)
            shutil.copy2(SITE, SITE + ".bak")
        _write(SITE, text)
        changed = True
    if os.path.realpath(ENABLED) != SITE:
        if os.path.lexists(ENABLED):
            os.remove(ENABLED)
        os.symlink(SITE, ENABLED)
        changed = True
    old_mainsail = _set_mainsail_port(mainsail_port, log)
    if not changed and old_mainsail is None:
        return
    if not _nginx(log, "-t"):
        # A broken site would take Mainsail down with it at the next reload.
        os.remove(ENABLED)
        if old_mainsail is not None:
            _write(MAINSAIL_SITE, old_mainsail)
        log("WARNING: nginx rejected Fluidd's site, so it's turned off")
        return
    log("Serving Fluidd on port %d, Mainsail on port %d"
        % (port, mainsail_port))
    _reload(log)


def _ensure_theme_preset(spec, log):
    """Adds FLSUN_theme's preset if that plugin is installed."""
    if os.path.realpath(THEME_LINK) != os.path.join(THEME_REPO, "fluidd"):
        return
    res = subprocess.run(
        ["python3", os.path.join(THEME_REPO, "fluidd_preset.py"), "add",
         spec["abspath"]],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        universal_newlines=True)
    for line in res.stdout.strip().splitlines():
        log("  | " + line)
    if res.returncode != 0:
        log("WARNING: couldn't add FLSUN_theme's preset to Fluidd")


# ------------------------------------------------------------ entry points

def after_install(spec, log):
    """After a new install, an update or a rollback."""
    _ensure_site(spec, log)
    _ensure_theme_preset(spec, log)


def at_boot(spec, log):
    """On every FLSUN_Updater run while installed."""
    _ensure_site(spec, log)
    _ensure_theme_preset(spec, log)


def before_remove(spec, log):
    removed = False
    if os.path.lexists(ENABLED) and os.path.realpath(ENABLED) == SITE:
        os.remove(ENABLED)
        removed = True
    try:
        with open(SITE) as f:
            ours = MARKER in f.read()
    except FileNotFoundError:
        ours = False
    if ours:
        os.remove(SITE)
    # Mainsail gets port 80 back.
    if _set_mainsail_port(PORTS[0], log) is not None:
        removed = True
    if removed:
        log("Fluidd's site removed")
        _reload(log)
