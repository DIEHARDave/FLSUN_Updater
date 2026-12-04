"""FLSUN_Updater hook for HelixScreen on the FLSun T1 Pro.

HelixScreen replaces FLSun's stock screen app, which /etc/rc.local starts
through /home/pi/qt/out_linux/startboot.sh. The hook swaps that script,
keeps the user's config/ across updates the way HelixScreen's own installer
does, and restarts the screen. It also hands wlan0 to NetworkManager, which
HelixScreen's Wi-Fi settings use, and back to FLSun's /etc/sw on removal.

Like HelixScreen's own installer, the user's settings live in
~/printer_data/config/helixscreen/ (editable from Mainsail and Fluidd), with
links back from the install's config/. The screen runs in
helixscreen.service, listed in moonraker.asvc, so Moonraker can stop and
start it. Together that lets tools such as the HelixScreen Layout Editor
replace settings.json through Moonraker alone.

HelixScreen's releases have no T1 package, so the T1 runs the Centauri
Carbon (cc1) one: a static armv7 build for the same 480x272 panel. That
package's config/settings.json is the CC1's preset, so a fresh install gets
the flsun_t1 preset instead, with the T1's display and touch settings, which
upstream leaves out of the preset. HelixScreen's own updater is turned off:
it runs the bundled install.sh, which doesn't know the T1.
"""

import json
import os
import re
import shutil
import signal
import subprocess
import time

HOOKS_DIR = os.path.dirname(os.path.realpath(__file__))
BOOT_SCRIPT = os.path.join(HOOKS_DIR, "helixscreen_startboot.sh")
WIFI_SCRIPT_SRC = os.path.join(HOOKS_DIR, "helixscreen_wifi.sh")
STOCK_SCRIPT = os.path.join(HOOKS_DIR, "flsun_startboot.sh")
QT_DIR = "/home/pi/qt/out_linux"
STARTBOOT = os.path.join(QT_DIR, "startboot.sh")
WIFI_SCRIPT = os.path.join(QT_DIR, "helixscreen_wifi.sh")
STARTBOOT_FLSUN = STARTBOOT + ".flsun"
STATE_DIR = "/home/pi/helixscreen-state"
CONFIG_BACKUP = "/home/pi/helixscreen-config.bak"
SCREEN_UNIT = "flsun-screen"
HELIX_UNIT = "helixscreen"
UNIT_SRC = os.path.join(HOOKS_DIR, "helixscreen.service")
UNIT_FILE = "/etc/systemd/system/helixscreen.service"
ASVC = "/home/pi/printer_data/moonraker.asvc"
PD_CONFIG = "/home/pi/printer_data/config"
PD_HELIX = os.path.join(PD_CONFIG, "helixscreen")
REMOTE_SCREEN_DIR = "/home/pi/FLSUN_RemoteScreen"
SHARE_MARKER = os.path.join(PD_HELIX, ".flsun_screen_sharing")
RS_UNIT = "flsun_remote_screen"
RS_UNIT_SRC = os.path.join(REMOTE_SCREEN_DIR, "system", RS_UNIT + ".service")
RS_UNIT_FILE = "/etc/systemd/system/%s.service" % RS_UNIT

# From HelixScreen's installer (scripts/lib/installer/platform.sh,
# HELIX_USER_CONFIG_FILES / _DIRS): the user's files, kept in printer_data.
USER_FILES = [
    "settings.json", "helixscreen.env", ".disabled_services", "tool_spools.json",
    "pending_remap.json", "crash_history.json", "user_filaments.json",
    ".webcams_backup.json", ".camera_migrated", ".klipper_includes",
    ".k2cam_webcam_disabled", ".seeded_settings", ".platform_hook",
    ".nginx_webcam_accesslog", ".nginx_remote_screen", ".remote_screen_route",
    ".install_source",
]
USER_DIRS = ["custom_images", "themes", "printer_database.d"]

# From HelixScreen's installer (scripts/lib/installer/release.sh): anything
# else in the old config/ that the new release doesn't ship is carried over.
NEVER_KEEP = {
    "crash.txt", "crash_report.txt", ".crash_restart_count",
    ".helix-fresh-install", "printer_database.json", "printing_tips.json",
    "default_layout.json", "helix_macros.cfg", "presets",
    "print_start_profiles", "sounds", "platform",
}

# The tlsc6x digitizer is mounted portrait (272x480) but declares the
# display's 480x272 range, and lv_evdev clamps to the declared range before
# any calibration matrix runs. A swapped, inverted stored range maps it.
T1_DISPLAY = {"rotate": 0, "rotation_probed": True}
T1_INPUT = {
    "touch_device": "/dev/input/event1",
    "calibration": {"a": 1.0, "b": 0.0, "c": 0.0, "d": 0.0, "e": 1.0,
                    "f": 0.0, "valid": False},
    "touch_range": {"valid": True, "swap_axes": True, "min_x": -19,
                    "max_x": 486, "min_y": 267, "max_y": -3, "rotation": 0},
}
ENV_UPDATES = "HELIX_DISABLE_AUTO_UPDATES"


def _copy(src, dst):
    if os.path.isdir(src) and not os.path.islink(src):
        shutil.copytree(src, dst, symlinks=True)
    else:
        shutil.copy2(src, dst, follow_symlinks=False)


def _keep_config(old_cfg, new_cfg):
    for name in os.listdir(old_cfg):
        if name in NEVER_KEEP or re.match(r"crash_.*\.txt$", name):
            continue
        src, dst = os.path.join(old_cfg, name), os.path.join(new_cfg, name)
        if not os.path.lexists(dst):
            _copy(src, dst)
        elif os.path.isdir(src) and os.path.isdir(dst):
            for sub in os.listdir(src):
                if name == "themes" and sub == "defaults":
                    continue
                if not os.path.lexists(os.path.join(dst, sub)):
                    _copy(os.path.join(src, sub), os.path.join(dst, sub))


def _t1_settings(new_root, log):
    """Replaces the CC1 package's settings.json with the T1's. Settings kept
    from an earlier install are left alone."""
    path = os.path.join(new_root, "config", "settings.json")
    try:
        with open(path) as f:
            settings = json.load(f)
    except (OSError, ValueError):
        settings = None
    if settings is not None and settings.get("preset") != "cc1":
        return
    preset = os.path.join(new_root, "assets", "config", "presets",
                          "flsun_t1.json")
    try:
        with open(preset) as f:
            settings = json.load(f)
    except (OSError, ValueError) as e:
        log("WARNING: can't read %s (%s); detection will pick the preset"
            % (preset, e))
        settings = {"wizard_completed": False}
    settings.setdefault("display", {}).update(T1_DISPLAY)
    settings.setdefault("input", {}).update(T1_INPUT)
    log("Setting up HelixScreen for the T1 Pro's screen")
    path = os.path.realpath(path)  # write through a link into printer_data
    with open(path + ".tmp", "w") as f:
        json.dump(settings, f, indent=2)
    os.replace(path + ".tmp", path)


def _disable_self_update(new_root, log):
    path = os.path.join(new_root, "config", "helixscreen.env")
    try:
        with open(path) as f:
            env = f.read()
    except FileNotFoundError:
        env = ""
    if re.search(r"^\s*%s=" % ENV_UPDATES, env, re.M):
        return
    log("Turning off HelixScreen's own updater; updates come from here")
    if env and not env.endswith("\n"):
        env += "\n"
    env += ("\n# Set by FLSUN_Updater: HelixScreen's own updater can't install"
            " on the T1 Pro.\n%s=1\n" % ENV_UPDATES)
    with open(path, "w") as f:
        f.write(env)


def _own_pd():
    """printer_data belongs to pi (Moonraker). apply_release's chown -R of a
    root-owned install follows the config/ links, so set it back. FLSun
    ships printer_data/config as 777; HelixScreen's launcher (root) skips
    helixscreen.env when its folder is group- or world-writable, so those
    write bits come off here."""
    if not os.path.isdir(PD_HELIX):
        return
    st = os.stat(PD_CONFIG)
    for dirpath, dirnames, filenames in os.walk(PD_HELIX):
        for name in [dirpath] + [os.path.join(dirpath, n) for n in dirnames + filenames]:
            try:
                os.lchown(name, st.st_uid, st.st_gid)
                if not os.path.islink(name):
                    mode = os.stat(name).st_mode & 0o7777
                    if mode & 0o022:
                        os.chmod(name, mode & ~0o022)
            except OSError:
                pass


def _link_state(install_dir):
    """(config dir, names that aren't linked into printer_data yet)."""
    cfg = os.path.join(install_dir, "config")
    if not os.path.isdir(cfg) or not os.path.isdir(PD_CONFIG):
        return cfg, []
    todo = []
    for name in USER_FILES + USER_DIRS:
        inst, pd = os.path.join(cfg, name), os.path.join(PD_HELIX, name)
        if os.path.islink(inst):
            if os.path.realpath(inst) != os.path.realpath(pd) or not os.path.lexists(pd):
                todo.append(name)
        elif os.path.lexists(inst) or os.path.lexists(pd):
            todo.append(name)
    return cfg, todo


def _link_user_config(install_dir, log):
    """Moves the user's files into printer_data and links them back, as
    HelixScreen's installer does. A copy already in printer_data wins.
    Returns True if anything changed."""
    cfg, todo = _link_state(install_dir)
    if not todo:
        return False
    os.makedirs(PD_HELIX, exist_ok=True)
    for name in todo:
        inst, pd = os.path.join(cfg, name), os.path.join(PD_HELIX, name)
        if os.path.islink(inst):
            os.remove(inst)
        elif os.path.isdir(inst):
            if not os.path.lexists(pd):
                shutil.move(inst, pd)
            else:
                for sub in os.listdir(inst):
                    if not os.path.lexists(os.path.join(pd, sub)):
                        shutil.move(os.path.join(inst, sub), os.path.join(pd, sub))
                shutil.rmtree(inst)
        elif os.path.lexists(inst):
            if not os.path.lexists(pd):
                shutil.move(inst, pd)
            else:
                os.remove(inst)
        if os.path.lexists(pd):
            os.symlink(pd, inst)
    _own_pd()
    log("HelixScreen's settings are in %s (editable from Mainsail/Fluidd)"
        % PD_HELIX)
    return True


def _share_state():
    """(settings path, settings, printer entry) when HelixScreen's screen
    sharing should be turned on for FLSUN_RemoteScreen, else None.

    FLSUN_RemoteScreen stands down while HelixScreen serves the screen
    itself, so with both installed the sharing is turned on once. The marker
    keeps a later choice made on the screen (sharing off) from being undone;
    FLSUN_RemoteScreen then serves the screen again."""
    if not os.path.isdir(REMOTE_SCREEN_DIR) or os.path.exists(SHARE_MARKER):
        return None
    path = os.path.realpath(os.path.join(PD_HELIX, "settings.json"))
    try:
        with open(path) as f:
            settings = json.load(f)
    except (OSError, ValueError):
        return None
    printers = settings.get("printers")
    if not isinstance(printers, dict):
        return None  # not set up yet; HelixScreen's first run makes it
    printer = printers.get(settings.get("active_printer_id") or "default")
    if not isinstance(printer, dict):
        return None
    share = printer.get("remote_screen")
    if isinstance(share, dict) and share.get("enabled") and share.get("control"):
        _mark_shared()  # already on: nothing to change, no restart
        return None
    return path, settings, printer


def _mark_shared():
    with open(SHARE_MARKER, "w") as f:
        f.write("HelixScreen screen sharing was turned on for"
                " FLSUN_RemoteScreen. Delete this file to have FLSUN_Updater"
                " turn it on again.\n")


def _share_screen(log):
    """Turns on HelixScreen's screen sharing, with control. Call with the
    screen stopped, so HelixScreen doesn't save over it."""
    state = _share_state()
    if state is None:
        return
    path, settings, printer = state
    share = printer.get("remote_screen")
    if not isinstance(share, dict):
        share = printer["remote_screen"] = {}
    log("Turning on HelixScreen's screen sharing; FLSUN_RemoteScreen"
        " hands /screen/ over to it")
    share["enabled"] = share["control"] = True
    shutil.copy2(path, path + ".pre-screen-sharing")
    with open(path + ".tmp", "w") as f:
        json.dump(settings, f, indent=2)
    os.replace(path + ".tmp", path)
    _mark_shared()


def _remote_screen_unit():
    """Copies FLSUN_RemoteScreen's service unit into place if it changed:
    older installs lack the exit status that keeps it stopped."""
    if not os.path.isfile(RS_UNIT_SRC):
        return False
    try:
        with open(RS_UNIT_SRC, "rb") as f:
            new = f.read()
        with open(RS_UNIT_FILE, "rb") as f:
            same = f.read() == new
    except OSError:
        same = False
    if not same:
        shutil.copyfile(RS_UNIT_SRC, RS_UNIT_FILE)
        os.chmod(RS_UNIT_FILE, 0o644)
        subprocess.call(["systemctl", "daemon-reload"])
    return True


def _remote_screen(helix, log):
    """FLSUN_RemoteScreen is for FLSun's stock screen only: HelixScreen
    shares the screen itself. With HelixScreen installed its service is
    turned off; it starts once, takes its Screen webcam out of the
    dashboard and exits for good. Without, it is turned back on."""
    if not _remote_screen_unit():
        return
    unit = RS_UNIT + ".service"
    enabled = subprocess.call(["systemctl", "is-enabled", "--quiet", unit],
                              stderr=subprocess.DEVNULL) == 0
    if helix and enabled:
        log("Turning off FLSUN_RemoteScreen: HelixScreen shares the screen")
        subprocess.call(["systemctl", "disable", unit],
                        stderr=subprocess.DEVNULL)
        # A release from before this exits only once it knows HelixScreen.
        try:
            with open(os.path.join(REMOTE_SCREEN_DIR, "server",
                                   "remote_screen.py")) as f:
                knows = "EXIT_HELIXSCREEN" in f.read()
        except OSError:
            knows = False
        subprocess.call(["systemctl", "restart" if knows else "stop", unit])
    elif not helix and not enabled:
        log("Turning FLSUN_RemoteScreen back on for FLSun's screen")
        subprocess.call(["systemctl", "enable", unit],
                        stderr=subprocess.DEVNULL)
        subprocess.call(["systemctl", "restart", unit])


def post_extract(spec, old_root, new_root, log):
    """Called with the new release unpacked beside the old install (if
    any), after persistent_files were copied over."""
    old_cfg = os.path.join(old_root, "config")
    new_cfg = os.path.join(new_root, "config")
    if not os.path.isdir(new_cfg):
        return
    if os.path.isdir(old_cfg):
        _keep_config(old_cfg, new_cfg)
    _t1_settings(new_root, log)
    _disable_self_update(new_root, log)
    _link_user_config(new_root, log)


# ------------------------------------------------- service for Moonraker

def _install_unit(log):
    """Installs helixscreen.service and lists it in moonraker.asvc.
    Returns True if the unit changed."""
    with open(UNIT_SRC) as f:
        unit = f.read()
    try:
        with open(UNIT_FILE) as f:
            changed = f.read() != unit
    except FileNotFoundError:
        changed = True
    if changed:
        with open(UNIT_FILE + ".tmp", "w") as f:
            f.write(unit)
        os.chmod(UNIT_FILE + ".tmp", 0o644)
        os.replace(UNIT_FILE + ".tmp", UNIT_FILE)
        subprocess.call(["systemctl", "daemon-reload"])
        log("Installed helixscreen.service")
    # Enabled so it is loaded at boot; Moonraker lists only loaded units.
    if subprocess.call(["systemctl", "is-enabled", "--quiet", HELIX_UNIT + ".service"]) != 0:
        subprocess.call(["systemctl", "enable", HELIX_UNIT + ".service"],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        changed = True
    _set_asvc(True, log)
    return changed


def _set_asvc(present, log):
    """Adds or removes helixscreen in moonraker.asvc. Moonraker reads the
    list at startup, so it is restarted shortly after a change."""
    try:
        with open(ASVC) as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        if not present:
            return
        lines = []
    has = HELIX_UNIT in (l.strip() for l in lines)
    if has == present:
        return
    if present:
        lines.append(HELIX_UNIT)
    else:
        lines = [l for l in lines if l.strip() != HELIX_UNIT]
    with open(ASVC + ".tmp", "w") as f:
        f.write("\n".join(lines) + "\n")
    if os.path.exists(ASVC):
        st = os.stat(ASVC)
        os.chown(ASVC + ".tmp", st.st_uid, st.st_gid)
        os.chmod(ASVC + ".tmp", st.st_mode & 0o777)
    os.replace(ASVC + ".tmp", ASVC)
    log("%s helixscreen %s moonraker.asvc; restarting Moonraker shortly"
        % ("Added" if present else "Removed", "to" if present else "from"))
    # Delayed, so a Moonraker-started update isn't cut off mid-run.
    subprocess.call(["systemd-run", "--on-active=15", "--unit=flsun-asvc-moonraker-restart",
                     "systemctl", "try-restart", "moonraker.service"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _remove_unit(log):
    _set_asvc(False, log)
    if os.path.exists(UNIT_FILE):
        subprocess.call(["systemctl", "disable", HELIX_UNIT + ".service"],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        os.remove(UNIT_FILE)
        subprocess.call(["systemctl", "daemon-reload"])
        log("Removed helixscreen.service")


# ------------------------------------------------------------------ screen

def _screen_pids(install_dir):
    helix_bin = install_dir + "/bin/"
    pids = []
    for pid in os.listdir("/proc"):
        if not pid.isdigit() or int(pid) == os.getpid():
            continue
        try:
            with open("/proc/%s/cmdline" % pid, "rb") as f:
                args = [a.decode(errors="replace")
                        for a in f.read().split(b"\0") if a]
        except OSError:
            continue
        if not args:
            continue
        prog = args[1] if (os.path.basename(args[0]) == "sh"
                           and len(args) > 1) else args[0]
        if prog.startswith(helix_bin) or prog == os.path.join(QT_DIR, "TUI"):
            pids.append(int(pid))
    return pids


def _stop_screen(install_dir):
    for unit in (HELIX_UNIT, SCREEN_UNIT):
        for cmd in ("stop", "reset-failed"):
            subprocess.call(["systemctl", cmd, unit + ".service"],
                            stderr=subprocess.DEVNULL)
    for sig in (signal.SIGTERM, signal.SIGKILL):
        pids = _screen_pids(install_dir)
        if not pids:
            return
        for pid in pids:
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                pass
        time.sleep(3)


def _start_screen(log):
    log("Starting the screen")
    if _is_helix_script(STARTBOOT) and os.path.exists(UNIT_FILE):
        subprocess.call(["systemctl", "start", HELIX_UNIT + ".service"])
        return
    # Starts the screen as rc.local does at boot, after sourcing /etc/profile:
    # the stock TUI needs its Qt library paths. RemainAfterExit keeps the
    # stock TUI, which its start script backgrounds, from being killed.
    subprocess.call([
        "systemd-run", "--unit=" + SCREEN_UNIT, "-p", "RemainAfterExit=yes",
        "--description=Touchscreen (restarted by FLSUN_Updater)",
        "/bin/sh", "-c", '. /etc/profile; exec "$0"', STARTBOOT],
        stdout=subprocess.DEVNULL)


def _restart_screen(spec, log):
    _stop_screen(spec["abspath"])
    _start_screen(log)


def _is_helix_script(path):
    try:
        with open(path, "rb") as f:
            return b"helix-launcher" in f.read()
    except OSError:
        return False


def _is_stock_script(path):
    """True if path is a non-empty script that starts FLSun's TUI."""
    # Binary: FLSun's script has Chinese comments, and the service may run
    # with an ASCII locale.
    try:
        with open(path, "rb") as f:
            return b"out_linux/TUI" in f.read()
    except OSError:
        return False


def _repair_stock_script(log):
    """Some printers' startboot.sh was already empty before HelixScreen
    went on, which left an empty startboot.sh.flsun and a screen stuck on
    the boot logo. Puts back FLSun's stock script (hooks/flsun_startboot.sh,
    copied from a T1 Pro) when the kept one is missing or broken."""
    if _is_stock_script(STARTBOOT_FLSUN):
        return
    log("%s is missing or broken; putting back FLSun's stock script"
        % STARTBOOT_FLSUN)
    if os.path.exists(STARTBOOT_FLSUN):
        shutil.copy2(STARTBOOT_FLSUN, STARTBOOT_FLSUN + ".broken")
    tmp = STARTBOOT_FLSUN + ".tmp"
    shutil.copyfile(STOCK_SCRIPT, tmp)
    os.chmod(tmp, 0o755)
    os.replace(tmp, STARTBOOT_FLSUN)


def _write_script(src, dst):
    """Returns True if dst changed."""
    with open(src) as f:
        script = f.read()
    try:
        with open(dst) as f:
            if f.read() == script:
                return False
    except FileNotFoundError:
        pass
    tmp = dst + ".tmp"
    with open(tmp, "w") as f:
        f.write(script)
    os.chmod(tmp, 0o755)
    os.replace(tmp, dst)
    return True


def _install_boot_script(log):
    """Returns True if the boot scripts changed. FLSun firmware updates can
    put the stock script back."""
    if not os.path.isdir(QT_DIR):
        log("WARNING: %s not found; HelixScreen won't start at boot" % QT_DIR)
        return False
    # The boot script runs the Wi-Fi script, so install that first.
    changed = _write_script(WIFI_SCRIPT_SRC, WIFI_SCRIPT)
    if os.path.exists(STARTBOOT) and not _is_helix_script(STARTBOOT):
        if _is_stock_script(STARTBOOT):
            log("Keeping FLSun's screen start script as " + STARTBOOT_FLSUN)
            shutil.copy2(STARTBOOT, STARTBOOT_FLSUN)
        else:
            log("WARNING: %s is empty or doesn't start FLSun's screen; "
                "not keeping it" % STARTBOOT)
    _repair_stock_script(log)
    if _write_script(BOOT_SCRIPT, STARTBOOT):
        log("Setting the screen to start HelixScreen at boot")
        changed = True
    return changed


# ------------------------------------------------------------ entry points

def after_install(spec, log):
    """After a new install, an update or a rollback."""
    _install_boot_script(log)
    _install_unit(log)
    _stop_screen(spec["abspath"])
    _link_user_config(spec["abspath"], log)
    _share_screen(log)
    _own_pd()
    _start_screen(log)
    _remote_screen(True, log)


def at_boot(spec, log):
    """On every FLSUN_Updater run while installed. Moves an older install's
    settings into printer_data with the screen stopped, so HelixScreen
    doesn't save over them halfway."""
    changed = _install_boot_script(log)
    changed = _install_unit(log) or changed
    if _link_state(spec["abspath"])[1] or _share_state():
        _stop_screen(spec["abspath"])
        _link_user_config(spec["abspath"], log)
        _share_screen(log)
        changed = True
    _own_pd()
    if changed:
        _restart_screen(spec, log)
    _remote_screen(True, log)


def before_remove(spec, log):
    _repair_stock_script(log)
    log("Setting the screen to start FLSun's stock screen at boot")
    shutil.copy2(STARTBOOT_FLSUN, STARTBOOT)
    _stop_screen(spec["abspath"])
    _remove_unit(log)
    cfg = os.path.join(spec["abspath"], "config")
    if os.path.isdir(cfg):
        shutil.rmtree(CONFIG_BACKUP, ignore_errors=True)
        # symlinks=False: copy what the links into printer_data point to.
        shutil.copytree(cfg, CONFIG_BACKUP, symlinks=False,
                        ignore_dangling_symlinks=True)
        log("HelixScreen's settings are kept in " + CONFIG_BACKUP)
        if os.path.isdir(PD_HELIX):
            log("They also stay in " + PD_HELIX + "; a reinstall picks them up")
    shutil.rmtree(STATE_DIR, ignore_errors=True)
    if os.path.exists(WIFI_SCRIPT):
        log("Handing Wi-Fi back to FLSun's screen")
        subprocess.call([WIFI_SCRIPT, "flsun"])
        os.remove(WIFI_SCRIPT)
    if not _is_helix_script(STARTBOOT):
        _start_screen(log)
    _remote_screen(False, log)
