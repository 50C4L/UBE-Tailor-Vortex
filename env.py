# UBE Tailor - Copyright (C) 2026 Desertravel. Licensed under the GNU GPL v3 or later (see LICENSE).
"""Where everything is: the modpack the user picked (Mod Organizer 2 or Vortex), and the tool's own folders.

MO2: the user picks the folder of their modpack once (the folder with ModOrganizer.exe / ModOrganizer.ini); the rest
is read from ModOrganizer.ini: game folder, profile, mods, overwrite. Works for portable instances (ini next to the
exe, e.g. Wabbajack lists) and global ones (ini in %LOCALAPPDATA%\\ModOrganizer\\<name>).

Vortex: the user picks the staging folder (the "cache" folder Vortex keeps the unpacked mods in, the one holding
__vortex_staging_folder and vortex.deployment.msgpack). The game folder and the deployed files are read from the
deployment file (each deployed file in the game's Data folder is a hardlink/copy of one staging file, and the
deployment file says which), the profile (plugins.txt / loadorder.txt, same layout as MO2's) from
%APPDATA%\\Vortex\\<gameId>\\profiles\\<profile>. Vortex has no virtual file system and no overwrite folder: every
program sees the real, deployed game folder. The Tailor's output mod therefore lives in the staging folder like any
Vortex mod, and the Tailor mirrors it into the game folder itself (deploy_output()).

Settings: %LOCALAPPDATA%\\UBE Tailor\\settings.json (or the folder in the UBE_TAILOR_HOME environment variable).
The other modules read the paths below at import time; after the modpack changes the program restarts.
"""
import configparser
import ctypes
import hashlib
import json
import os
import re
import struct

TOOL = os.path.dirname(os.path.abspath(__file__))
HOME = os.environ.get("UBE_TAILOR_HOME") or os.path.join(
    os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "UBE Tailor")
SETTINGS = os.path.join(HOME, "settings.json")
OUTPUT_MOD_NAME = "UBE Tailor Output"
AUTHOR = "Desertravel"
VERSION = "0.9.8-beta"
GAMES = ("Skyrim Special Edition",)
GLOBAL_INSTANCES = os.path.join(os.environ.get("LOCALAPPDATA") or "", "ModOrganizer")


# ---------------------------------------------------------------- ModOrganizer.ini
def _unwrap(v):
    v = v.strip()
    m = re.match(r"^@ByteArray\((.*)\)$", v)
    if m:
        v = m.group(1)
    if len(v) >= 2 and v[0] == v[-1] == '"':
        v = v[1:-1]
    return v.replace("\\\\", "\\")


def read_ini(path):
    cp = configparser.RawConfigParser(strict=False, interpolation=None)
    cp.optionxform = str
    with open(path, encoding="utf-8", errors="replace") as f:
        cp.read_file(f)

    def g(sec, key):
        return _unwrap(cp.get(sec, key)) if cp.has_option(sec, key) else ""
    return {"game": g("General", "gameName"), "game_path": g("General", "gamePath"),
            "profile": g("General", "selected_profile"), "base": g("Settings", "base_directory"),
            "mods": g("Settings", "mod_directory"), "profiles": g("Settings", "profiles_directory"),
            "overwrite": g("Settings", "overwrite_directory")}


def layout(ini_path, profile=None):
    """All folders of one modpack, from its ModOrganizer.ini."""
    d = read_ini(ini_path)
    inst = os.path.dirname(os.path.abspath(ini_path))
    base = os.path.normpath(d["base"].replace("%BASE_DIR%", inst)) if d["base"] else inst

    def sub(v, default):
        v = (v or default).replace("%BASE_DIR%", base)
        return os.path.normpath(v if os.path.isabs(v) else os.path.join(base, v))
    L = {"ini": os.path.abspath(ini_path), "instance": inst, "base": base, "game_name": d["game"],
         "game": os.path.normpath(d["game_path"]) if d["game_path"] else "",
         "mods": sub(d["mods"], "%BASE_DIR%/mods"), "profiles": sub(d["profiles"], "%BASE_DIR%/profiles"),
         "overwrite": sub(d["overwrite"], "%BASE_DIR%/overwrite")}
    L["profile_name"] = profile or d["profile"]
    L["profile"] = os.path.join(L["profiles"], L["profile_name"])
    L["data"] = os.path.join(L["game"], "Data") if L["game"] else ""
    L["manager"] = "mo2"
    L["pick_dir"] = inst
    L["label"] = None
    return L


# ---------------------------------------------------------------- Vortex
VORTEX_APPDATA = os.path.join(os.environ.get("APPDATA") or "", "Vortex")


def _unpack_msgpack(buf, i=0):
    """One value of the subset of MessagePack Vortex writes in vortex.deployment.msgpack (maps with string keys,
    arrays, strings, ints - no extension types). No dependency needed for this one file."""
    b = buf[i]
    i += 1
    if b <= 0x7F:
        return b, i
    if b >= 0xE0:
        return b - 256, i
    if 0x80 <= b <= 0x8F or b in (0xDE, 0xDF):
        if b == 0xDE:
            n, i = struct.unpack_from(">H", buf, i)[0], i + 2
        elif b == 0xDF:
            n, i = struct.unpack_from(">I", buf, i)[0], i + 4
        else:
            n = b & 0x0F
        out = {}
        for _ in range(n):
            k, i = _unpack_msgpack(buf, i)
            v, i = _unpack_msgpack(buf, i)
            out[k] = v
        return out, i
    if 0x90 <= b <= 0x9F or b in (0xDC, 0xDD):
        if b == 0xDC:
            n, i = struct.unpack_from(">H", buf, i)[0], i + 2
        elif b == 0xDD:
            n, i = struct.unpack_from(">I", buf, i)[0], i + 4
        else:
            n = b & 0x0F
        out = []
        for _ in range(n):
            v, i = _unpack_msgpack(buf, i)
            out.append(v)
        return out, i
    if 0xA0 <= b <= 0xBF:
        n = b & 0x1F
        return buf[i:i + n].decode("utf-8", "replace"), i + n
    if b == 0xC0:
        return None, i
    if b == 0xC2:
        return False, i
    if b == 0xC3:
        return True, i
    if b in (0xC4, 0xC5, 0xC6):
        n, i = {0xC4: (buf[i], i + 1), 0xC5: (struct.unpack_from(">H", buf, i)[0], i + 2),
                0xC6: (struct.unpack_from(">I", buf, i)[0], i + 4)}[b]
        return buf[i:i + n], i + n
    if b == 0xCA:
        return struct.unpack_from(">f", buf, i)[0], i + 4
    if b == 0xCB:
        return struct.unpack_from(">d", buf, i)[0], i + 8
    if b == 0xCC:
        return buf[i], i + 1
    if b == 0xCD:
        return struct.unpack_from(">H", buf, i)[0], i + 2
    if b == 0xCE:
        return struct.unpack_from(">I", buf, i)[0], i + 4
    if b == 0xCF:
        return struct.unpack_from(">Q", buf, i)[0], i + 8
    if b == 0xD0:
        return struct.unpack_from(">b", buf, i)[0], i + 1
    if b == 0xD1:
        return struct.unpack_from(">h", buf, i)[0], i + 2
    if b == 0xD2:
        return struct.unpack_from(">i", buf, i)[0], i + 4
    if b == 0xD3:
        return struct.unpack_from(">q", buf, i)[0], i + 8
    if b in (0xD9, 0xDA, 0xDB):
        if b == 0xD9:
            n, i = buf[i], i + 1
        elif b == 0xDA:
            n, i = struct.unpack_from(">H", buf, i)[0], i + 2
        else:
            n, i = struct.unpack_from(">I", buf, i)[0], i + 4
        return buf[i:i + n].decode("utf-8", "replace"), i + n
    raise ValueError(f"deployment file: unexpected byte {b:#04x} at {i - 1}")


def read_deployment(path):
    """vortex.deployment.msgpack as a dict: {instance, gameId, stagingPath, targetPath (the game's Data folder),
    files: [{relPath, source (staging folder name), ...}]} - one entry per deployed file, the winning one.
    {} when the file is missing or unreadable."""
    try:
        with open(path, "rb") as f:
            obj, _end = _unpack_msgpack(f.read())
        return obj if isinstance(obj, dict) else {}
    except (OSError, ValueError, struct.error, IndexError):
        return {}


_DEP_CACHE = {}


def deployment_index():
    """Compact index of the deployment, cached per deployment file change: {sources: [staging folder names that ship
    a deployed file], plugins: {plugin file name lower: its winning staging path}}. The files list itself (a few
    hundred thousand entries) is dropped after building this."""
    p = L["deployment"] if L else ""
    if not p or not os.path.isfile(p):
        return {"sources": [], "plugins": {}}
    st = os.stat(p)
    key = (os.path.normcase(p), st.st_mtime_ns, st.st_size)
    if _DEP_CACHE.get("key") != key:
        dep = read_deployment(p)
        sources, seen, plugins = [], set(), {}
        for e in dep.get("files") or []:
            src, rel = e.get("source"), e.get("relPath") or ""
            if not src:
                continue
            if src not in seen:
                seen.add(src)
                sources.append(src)
            if "\\" not in rel and "/" not in rel and rel.lower().endswith((".esp", ".esm", ".esl")):
                plugins[rel.lower()] = os.path.join(L["staging"], src, rel)
        _DEP_CACHE.clear()
        _DEP_CACHE.update(key=key, sources=sources, plugins=plugins)
    return _DEP_CACHE


def _vortex_profiles_root(game_id):
    return os.path.join(VORTEX_APPDATA, game_id or "skyrimse", "profiles")


def vortex_layout(staging, profile=None):
    """All folders of a Vortex setup, from its staging (cache) folder and %APPDATA%\\Vortex profile."""
    staging = os.path.normpath(staging) if staging else ""
    dep_path = os.path.join(staging, "vortex.deployment.msgpack") if staging else ""
    dep = read_deployment(dep_path) if dep_path and os.path.isfile(dep_path) else {}
    data = dep.get("targetPath") or ""
    game = os.path.dirname(data) if data.lower().endswith("\\data") or data.lower().endswith("/data") else data
    if not data:                                   # deployment not read (not deployed yet?): the snapshot knows the game
        try:
            with open(os.path.join(VORTEX_APPDATA, dep.get("gameId") or "skyrimse",
                                   "snapshots", "snapshot.json"), encoding="utf-8") as f:
                snap = json.load(f)
            base = snap[0].get("basePath", "") if snap else ""
            game, data = base, os.path.join(base, "Data") if base else ""
        except (OSError, ValueError, IndexError, TypeError, AttributeError):
            pass
    root = _vortex_profiles_root(dep.get("gameId") or "skyrimse")
    name = profile or ""
    if not name and os.path.isdir(root):
        cands = [p for p in os.listdir(root) if os.path.isfile(os.path.join(root, p, "loadorder.txt"))]
        if cands:                                  # one profile usually; with several, the one Vortex used last
            name = max(cands, key=lambda p: os.path.getmtime(os.path.join(root, p, "loadorder.txt")))
    return {"manager": "vortex", "staging": staging, "deployment": dep_path, "instance": staging,
            "base": staging, "game_name": "Skyrim Special Edition" if (dep.get("gameId") or "skyrimse") == "skyrimse"
            else (dep.get("gameId") or ""),
            "game": os.path.normpath(game) if game else "", "mods": staging, "profiles": root,
            "overwrite": "", "profile_name": name,
            "profile": os.path.join(root, name) if name else root,
            "data": os.path.normpath(data) if data else "", "ini": dep_path, "pick_dir": staging,
            "label": "Vortex"}


def is_vortex_staging(folder):
    return bool(folder) and (os.path.isfile(os.path.join(folder, "__vortex_staging_folder")) or
                             os.path.isfile(os.path.join(folder, "vortex.deployment.msgpack")))


def find_layouts(folder):
    """Layouts (MO2 and/or Vortex) a picked folder belongs to: the folder itself or a parent can be an MO2 instance
    folder (ModOrganizer.ini) or a Vortex staging folder; a Vortex profile folder itself is accepted too (its
    staging folder then comes from the settings)."""
    if not folder:
        return []
    folder = os.path.abspath(folder)
    out = []
    for up in (folder, os.path.dirname(folder), os.path.dirname(os.path.dirname(folder))):
        if is_vortex_staging(up):
            out.append(vortex_layout(up))
            break
    if os.path.isfile(os.path.join(folder, "loadorder.txt")) and \
            os.path.basename(os.path.dirname(folder)) == "profiles":
        game_id = os.path.basename(os.path.dirname(os.path.dirname(folder)))
        st = (load_settings().get("vortex_staging") or os.environ.get("UBE_TAILOR_VORTEX_CACHE") or "")
        Lv = vortex_layout(st, os.path.basename(folder)) if st else None
        if Lv is None:
            Lv = {"manager": "vortex", "staging": "", "deployment": "", "instance": "", "base": "",
                  "game_name": "Skyrim Special Edition" if game_id == "skyrimse" else game_id, "game": "",
                  "mods": "", "profiles": os.path.dirname(folder), "overwrite": "",
                  "profile_name": os.path.basename(folder), "profile": folder, "data": "", "ini": "",
                  "pick_dir": folder, "label": "Vortex"}
        root = _vortex_profiles_root(game_id)
        Lv["profiles"] = root
        if not any(x.get("manager") == "vortex" and x.get("staging") == Lv["staging"] for x in out):
            out.append(Lv)
    for ini in inis_in(folder):
        out.append(layout(ini))
    return out


def profiles(L):
    d = L["profiles"]
    if not os.path.isdir(d):
        return []
    if L.get("manager") == "vortex":
        return sorted((p for p in os.listdir(d)
                       if os.path.isfile(os.path.join(d, p, "loadorder.txt"))), key=str.lower)
    return sorted((p for p in os.listdir(d) if os.path.isfile(os.path.join(d, p, "modlist.txt"))), key=str.lower)


def problems(L):
    """What is wrong with this modpack for the tool (empty list = fine)."""
    out = []
    if L["game_name"] and L["game_name"] not in GAMES:
        out.append(f"This modpack is for '{L['game_name']}'. UBE Tailor works with Skyrim Special Edition only.")
    if L.get("manager") == "vortex":
        if not L.get("staging") or not os.path.isdir(L["staging"]):
            where = L.get("staging") or "(not set - pick the folder with __vortex_staging_folder)"
            out.append("Vortex staging (cache) folder not found: " + where)
        elif not os.path.isfile(L["deployment"]):
            out.append("No vortex.deployment.msgpack in the staging folder yet. Deploy your mods once in Vortex.")
        if not L["data"] or not os.path.isdir(L["data"]):
            out.append(f"Game folder not found: {L['game'] or '(not set - deploy in Vortex once)'}")
        if not L.get("profile_name") or not os.path.isfile(os.path.join(L["profile"], "loadorder.txt")):
            out.append(f"Vortex profile not found: {L['profile_name'] or '(none)'}")
        elif not os.path.isfile(os.path.join(L["profile"], "plugins.txt")):
            out.append(f"The Vortex profile '{L['profile_name']}' has no plugins.txt yet. "
                       "Start the game from Vortex once.")
        return out
    if not L["data"] or not os.path.isdir(L["data"]):
        out.append(f"Game folder not found: {L['game'] or '(not set in ModOrganizer.ini)'}")
    if not os.path.isdir(L["mods"]):
        out.append(f"Mods folder not found: {L['mods']}")
    if not os.path.isfile(os.path.join(L["profile"], "modlist.txt")):
        out.append(f"Profile not found: {L['profile_name']}")
    elif not os.path.isfile(os.path.join(L["profile"], "plugins.txt")):
        out.append(f"The profile '{L['profile_name']}' has no plugins.txt yet. Start the game from MO2 once.")
    return out


def global_instances():
    d = GLOBAL_INSTANCES
    if not d or not os.path.isdir(d):
        return []
    return [os.path.join(d, n, "ModOrganizer.ini") for n in sorted(os.listdir(d))
            if os.path.isfile(os.path.join(d, n, "ModOrganizer.ini"))]


def inis_in(folder):
    """ModOrganizer.ini files that belong to a folder the user picked (MO2 folder, instance folder, a subfolder)."""
    folder = os.path.abspath(folder)
    for up in (folder, os.path.dirname(folder), os.path.dirname(os.path.dirname(folder))):
        ini = os.path.join(up, "ModOrganizer.ini")
        if os.path.isfile(ini):
            return [ini]
    if os.path.isfile(os.path.join(folder, "ModOrganizer.exe")):
        return global_instances()                 # MO2 installed without a portable instance
    return []


def _running_exe_dirs(exe_name):
    out = []
    try:
        psapi, k = ctypes.windll.psapi, ctypes.windll.kernel32
        arr, needed = (ctypes.c_ulong * 8192)(), ctypes.c_ulong()
        psapi.EnumProcesses(arr, ctypes.sizeof(arr), ctypes.byref(needed))
        for pid in arr[:needed.value // 4]:
            h = k.OpenProcess(0x1000, False, pid)            # query limited information
            if not h:
                continue
            buf, n = ctypes.create_unicode_buffer(1024), ctypes.c_ulong(1024)
            if k.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)) and \
                    buf.value.lower().endswith("\\" + exe_name.lower()):
                out.append(os.path.dirname(buf.value))
            k.CloseHandle(h)
    except Exception:
        pass
    return out


def _running_mo2_dirs():
    return _running_exe_dirs("ModOrganizer.exe")


def guesses():
    """Likely MO2 modpacks, best first: an MO2 that is running, a modpack around the tool's folder, global instances."""
    seen, out = set(), []
    for ini in [i for d in _running_mo2_dirs() for i in inis_in(d)] + inis_in(TOOL) + global_instances():
        key = os.path.normcase(os.path.abspath(ini))
        if key not in seen:
            seen.add(key)
            out.append(ini)
    return out


def guess_layouts():
    """Likely modpacks of either manager, best first: the Vortex staging folder from the settings / the
    UBE_TAILOR_VORTEX_CACHE environment variable, then the MO2 guesses."""
    out, seen = [], set()

    def add(Lx):
        key = (Lx.get("manager"), os.path.normcase(os.path.abspath(Lx.get("pick_dir") or "")),
               os.path.normcase(Lx.get("profile") or ""))
        if key not in seen:
            seen.add(key)
            out.append(Lx)

    for st in (os.environ.get("UBE_TAILOR_VORTEX_CACHE"), (S or {}).get("vortex_staging")):
        if st and is_vortex_staging(st):
            add(vortex_layout(st))
    for ini in guesses():
        add(layout(ini))
    return out


# ---------------------------------------------------------------- settings
def load_settings():
    try:
        with open(SETTINGS, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_settings(s):
    os.makedirs(HOME, exist_ok=True)
    tmp = SETTINGS + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(s, f, indent=1)
    os.replace(tmp, SETTINGS)


S = load_settings()
L = None
BACKEND = S.get("manager") or ("mo2" if S.get("ini") else None)
try:
    if BACKEND == "vortex" and S.get("vortex_staging"):
        L = vortex_layout(S["vortex_staging"], S.get("profile"))
    elif S.get("ini") and os.path.isfile(S["ini"]):
        L = layout(S["ini"], S.get("profile"))
        BACKEND = "mo2"
except (OSError, configparser.Error):
    L = None
READY = L is not None and not problems(L)
MANAGER = "Vortex" if BACKEND == "vortex" else "Mod Organizer 2"

if READY:
    BACKEND = L.get("manager", BACKEND)
    MANAGER = "Vortex" if BACKEND == "vortex" else "Mod Organizer 2"
    INSTANCE, MODS, OVERWRITE, PROFILE, DATA = L["instance"], L["mods"], L["overwrite"], L["profile"], L["data"]
    OUT_MOD = os.path.normpath(S.get("output_dir") or os.path.join(MODS, OUTPUT_MOD_NAME))
    _key = hashlib.sha1(os.path.normcase((L.get("ini") or L.get("staging") or "") + "|" +
                                          L["profile_name"]).encode("utf-8")).hexdigest()[:10]
    WORK = os.path.join(HOME, "work", re.sub(r"[^A-Za-z0-9_\-]", "_", L["profile_name"])[:30] + "_" + _key)
    os.makedirs(WORK, exist_ok=True)
else:
    INSTANCE = MODS = OVERWRITE = PROFILE = DATA = OUT_MOD = WORK = None


def need_ready():
    if not READY:
        raise RuntimeError("No modpack chosen yet. Start UBE Tailor and pick your Mod Organizer 2 or Vortex folder.")


def mods_key_path():
    """The file whose change means the mod list changed: MO2's modlist.txt, Vortex's deployment file."""
    if BACKEND == "vortex" and L:
        return L["deployment"]
    return os.path.join(PROFILE, "modlist.txt") if PROFILE else ""


# ---------------------------------------------------------------- the modpack's folders, highest priority first
_ML = {}


def _modlist():
    """Enabled mods and their folders, read again only when the source file changes (the patch build asks for the
    mod folders per mesh). MO2: modlist.txt. Vortex: the deployment file - the staging folders that ship a deployed
    file, then the deployed game folder itself, which holds the winning file of every conflict."""
    p = mods_key_path()
    st = os.stat(p)
    key = (os.path.normcase(p), st.st_mtime_ns, st.st_size)
    if _ML.get("key") != key:
        if BACKEND == "vortex":
            mods = [m for m in deployment_index()["sources"] if m.lower() != OUTPUT_MOD_NAME.lower()]
            dirs = ([OUT_MOD] if OUT_MOD else []) + [DATA] + [os.path.join(MODS, m) for m in mods]
        else:
            with open(p, encoding="utf-8", errors="replace") as f:
                mods = [ln[1:].rstrip("\r\n") for ln in f
                        if ln.startswith("+") and not ln.rstrip().endswith("_separator")]
            dirs = [OVERWRITE] + [os.path.join(MODS, m) for m in mods] + [DATA]
        _ML.clear()
        _ML.update(key=key, mods=mods, dirs=dirs, has={})
    return _ML


def enabled_mods():
    """Enabled mods. MO2: highest priority first (modlist.txt lists the highest priority first). Vortex: the staging
    folders that ship a deployed file (their order in the deployment file is not Vortex's priority order - the
    deployed game folder, second in loose_dirs(), holds the winning file of every conflict)."""
    return list(_modlist()["mods"])


def _hidden(name):
    """Tests only: UBE_TAILOR_HIDE_PLUGINS="a*.esp;b.esp" makes the tool act as if those plugins were not
    enabled (to try a modpack as if it had no UBE patches yet)."""
    import fnmatch
    pats = [p.strip().lower() for p in os.environ.get("UBE_TAILOR_HIDE_PLUGINS", "").split(";") if p.strip()]
    return any(fnmatch.fnmatch(name.lower(), p) for p in pats)


def enabled_plugins():
    out = []
    with open(os.path.join(PROFILE, "plugins.txt"), encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if line.startswith("*") and not _hidden(line[1:]):
                out.append(line[1:])
    return out


def load_order():
    """Plugin names (lower case) in load order."""
    p = os.path.join(PROFILE, "loadorder.txt")
    if not os.path.isfile(p):
        p = os.path.join(PROFILE, "plugins.txt")
    with open(p, encoding="utf-8", errors="replace") as f:
        return [ln.strip().lstrip("*").lower() for ln in f if ln.strip() and not ln.startswith("#")]


def loose_dirs():
    """Folders whose files the game sees, highest priority first (overwrite, mods, then the game's Data)."""
    return list(_modlist()["dirs"])


def dirs_with(sub):
    """loose_dirs() that have the folder sub (e.g. "meshes"): only they can hold a file under it, so lookups skip
    the rest (a modpack has 2000+ mods, a few hundred with meshes, about ten with meshes/!UBE). Looked at again
    at most every 20 s, so a folder BodySlide or MO2 makes meanwhile is found."""
    import time
    ml = _modlist()
    hit = ml["has"].get(sub.lower())
    if hit is None or time.time() - hit[0] > 20:
        hit = ml["has"][sub.lower()] = (time.time(), [d for d in ml["dirs"] if os.path.isdir(os.path.join(d, sub))])
    return list(hit[1])


def find(rel, dirs=None):
    """Winning loose file for a Data-relative path, or None."""
    for d in dirs or loose_dirs():
        p = os.path.join(d, rel)
        if os.path.isfile(p):
            return p
    return None


def bodyslide_dirs(sub):
    """Existing CalienteTools\\BodySlide\\<sub> folders of the modpack, highest priority first."""
    out = []
    for d in loose_dirs():
        p = os.path.join(d, "CalienteTools", "BodySlide", sub)
        if os.path.isdir(p):
            out.append(p)
    return out


def find_shapedata(filename, folder=None):
    """A BodySlide ShapeData file by name, in any mod (whatever the mod is called). folder = its ShapeData folder
    if known (faster). Returns the path or None."""
    for d in bodyslide_dirs("ShapeData"):
        names = [folder] if folder else os.listdir(d)
        for n in names:
            p = os.path.join(d, n, filename)
            if os.path.isfile(p):
                return p
    if folder:
        return find_shapedata(filename)
    return None


def output_mod_enabled():
    """MO2: the output mod is ticked in modlist.txt (or lives outside the mods folder). Vortex: the output mod's
    plugin is mirrored into the deployed game folder (deploy_output), where BodySlide and the game see it."""
    if BACKEND == "vortex":
        if not OUT_MOD or not DATA or not os.path.isdir(DATA):
            return False
        return any(f.lower().startswith("ube tailor") and f.lower().endswith(".esp")
                   for f in os.listdir(DATA))
    return os.path.normcase(os.path.dirname(OUT_MOD)) != os.path.normcase(MODS) or \
        os.path.basename(OUT_MOD).lower() in (m.lower() for m in enabled_mods())


def manager_running():
    """True when the mod manager (MO2 or Vortex) is running."""
    if BACKEND == "vortex":
        return bool(_running_exe_dirs("Vortex.exe"))
    return bool(_running_mo2_dirs())


def mo2_running():
    return manager_running()


def inside_mo2():
    """True when MO2 started this process (its virtual file system DLL is loaded in us). Vortex injects nothing:
    every program sees the real deployed folder, so a Vortex-started Tailor needs no check."""
    try:
        k = ctypes.windll.kernel32
        return bool(k.GetModuleHandleW("usvfs_x64.dll") or k.GetModuleHandleW("usvfs_x86.dll"))
    except Exception:
        return False


def inside_manager():
    """True when a child program started from here sees all mods: under Vortex always (real folder), under MO2
    only when MO2 started the Tailor itself."""
    return BACKEND == "vortex" or inside_mo2()


def can_edit_profile():
    """MO2/Vortex keep the profile's mod and plugin lists in memory and write them back, so they may only be changed
    while the manager is closed. Not even when MO2 started us: it writes its own lists again as soon as the user starts
    another program from it (BodySlide), and our change is lost. While the manager is open the Tailor asks the user to
    tick instead. UBE_TAILOR_READONLY_PROFILE=1 (tests) never allows it."""
    if os.environ.get("UBE_TAILOR_READONLY_PROFILE"):
        return False
    return not manager_running()


def deploy_output(log=None):
    """Vortex only: mirror the output mod (in the staging folder) into the deployed game folder, so BodySlide and
    the game see its projects and plugin. Files go in as hardlinks where possible (copies across volumes). A file
    changed by hand in the game folder (Outfit Studio saving a project it opened from there) is copied back into
    the staging folder instead of being overwritten when the staging copy did not change. Mirrored files that no
    longer exist in the output mod are removed from the game folder. Tracked in work\\mirror.json. True when
    everything is in place (always true under MO2, where the virtual file system needs no mirroring)."""
    if BACKEND != "vortex" or not OUT_MOD or not DATA or not WORK:
        return True
    import shutil
    say = log or (lambda s: None)
    manifest_path = os.path.join(WORK, "mirror.json")

    def load_manifest():
        try:
            with open(manifest_path, encoding="utf-8") as f:
                return json.load(f).get("files") or {}
        except (OSError, ValueError):
            return {}

    old = load_manifest()
    synced, errors, n, current = {}, [], 0, set()
    for dp, _dn, fns in os.walk(OUT_MOD):
        for fn in fns:
            src = os.path.join(dp, fn)
            rel = os.path.relpath(src, OUT_MOD)
            key = os.path.normcase(rel)
            current.add(key)
            try:
                st = os.stat(src)
                meta = [st.st_size, st.st_mtime_ns]
                dst = os.path.join(DATA, rel)
                prev = old.get(key)
                done = False
                if os.path.isfile(dst):
                    try:
                        done = os.path.samefile(src, dst)
                    except OSError:
                        pass
                    if not done and prev == meta:      # staging unchanged: a different game copy is a hand edit there
                        dst_st = os.stat(dst)
                        if [dst_st.st_size, dst_st.st_mtime_ns] == prev:
                            done = True
                        else:
                            shutil.copy2(dst, src)
                            st = os.stat(src)
                            meta = [st.st_size, st.st_mtime_ns]
                            done = True
                            say(f"   mirrored back from the game folder: {rel}")
                if not done:
                    os.makedirs(os.path.dirname(dst), exist_ok=True)
                    if os.path.exists(dst):
                        os.remove(dst)
                    try:
                        os.link(src, dst)
                    except OSError:
                        shutil.copy2(src, dst)
                    n += 1
                synced[key] = meta
            except OSError as e:
                errors.append(f"{rel}: {e}")
    for key, meta in old.items():                    # mirrored before, gone from the output mod now
        if key not in current:
            dst = os.path.join(DATA, key.replace("/", "\\"))
            try:
                if os.path.isfile(dst) and os.stat(dst).st_size == meta[0]:
                    os.remove(dst)
                    say(f"   removed from the game folder: {key}")
            except OSError as e:
                errors.append(f"{key}: {e}")
    try:
        os.makedirs(WORK, exist_ok=True)
        tmp = manifest_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"files": synced}, f)
        os.replace(tmp, manifest_path)
    except OSError:
        pass
    for e in errors[:10]:
        say(f"   could not mirror into the game folder: {e}")
    return not errors


def enable_output_mod():
    """MO2: put the output mod at the top priority of modlist.txt, enabled. Vortex: mirror it into the game folder.
    True if written (or already there)."""
    if BACKEND == "vortex":
        return deploy_output()
    if output_mod_enabled():
        return True
    if not can_edit_profile():
        return False
    name = os.path.basename(OUT_MOD)
    p = os.path.join(PROFILE, "modlist.txt")
    with open(p, "rb") as f:
        raw = f.read()
    nl = "\r\n" if b"\r\n" in raw else "\n"
    lines = [ln for ln in raw.decode("utf-8", "replace").splitlines() if ln[1:].lower() != name.lower()]
    head = [i for i, ln in enumerate(lines) if ln.startswith("#")]
    lines.insert(head[-1] + 1 if head else 0, "+" + name)      # modlist.txt: first line = highest priority
    backup(p)
    with open(p, "w", encoding="utf-8", newline="") as f:
        f.write(nl.join(lines) + nl)
    return True


def backup_dir():
    import datetime
    d = os.path.join(HOME, "backups", datetime.date.today().isoformat())
    os.makedirs(d, exist_ok=True)
    return d


def backup(path):
    """Copy a file into today's backup folder once (the first copy of the day is kept)."""
    import shutil
    bk = os.path.join(backup_dir(), os.path.basename(path))
    if os.path.isfile(path) and not os.path.exists(bk):
        shutil.copy2(path, bk)
    return bk


# ---------------------------------------------------------------- what the tool needs from other mods / programs
# Found by their file names wherever they are installed (any mod name, overwrite or the game's Data folder).
UBE_PLUGIN = "UBE_AllRace.esp"
UBE_PARTS = (("body", 32, "UBE SE 2.0 Release Body"), ("feet", 37, "UBE SE 2.0 Release Feet"),
             ("hands", 33, "UBE SE 2.0 Release Hands"))
CONVERSION_REF = "3BA to UBE 2.0"                   # optional file "Conversion references" of UBE 2.0
T3_REF = ("CBBE 3BA Reference", "CBBE 3BA Ref.nif")  # part of CBBE 3BA (3BBB)


def find_sliderset(folder):
    """The BodySlide project (.osp) whose SliderSet uses ShapeData folder `folder`, or None."""
    import xml.etree.ElementTree as ET
    dirs = bodyslide_dirs("SliderSets")
    for d in dirs:                                  # usual name first: "<folder>.osp"
        p = os.path.join(d, folder + ".osp")
        if os.path.isfile(p):
            return p
    for d in dirs:
        for fn in os.listdir(d):
            if not fn.lower().endswith(".osp"):
                continue
            try:
                root = ET.parse(os.path.join(d, fn)).getroot()
            except (ET.ParseError, OSError):
                continue
            if any((ss.findtext("DataFolder") or "").strip() == folder for ss in root.iter("SliderSet")):
                return os.path.join(d, fn)
    return None


def ube_part(folder):
    """(nif, osd, osp) of a UBE base part (body / feet / hands); missing files are None."""
    nif = find_shapedata(folder + ".nif", folder)
    osd = os.path.join(os.path.dirname(nif), folder + ".osd") if nif else None
    return nif, osd if osd and os.path.isfile(osd) else None, find_sliderset(folder)


def conversion_ref():
    """(nif, osd) of UBE's official '3BA to UBE 2.0' conversion reference, or (None, None)."""
    nif = find_shapedata(CONVERSION_REF + ".nif", CONVERSION_REF)
    if not nif:
        for d in (S.get("refs_dir") or "", os.path.join(HOME, "refs", CONVERSION_REF)):
            p = os.path.join(d, CONVERSION_REF + ".nif") if d else ""
            if p and os.path.isfile(p):
                nif = p
                break
    osd = nif[:-4] + ".osd" if nif else None
    return (nif, osd) if osd and os.path.isfile(osd) else (None, None)


def t3_ref():
    return find_shapedata(T3_REF[1], T3_REF[0])


def bodyslide_exe():
    """The modpack's BodySlide program. BodySlide 5 ships "BodySlide x64.exe" (and a 32-bit "BodySlide.exe"),
    BodySlide 6 only a 64-bit "BodySlide.exe": when 6 was installed over 5 both are there, so the newer file wins."""
    for d in loose_dirs():
        found = [p for p in (os.path.join(d, "CalienteTools", "BodySlide", n) for n in ("BodySlide x64.exe",
                                                                                      "BodySlide.exe"))
                 if os.path.isfile(p)]
        if found:
            return max(found, key=os.path.getmtime)
    return None


_ADDONS_OK = []


def bodyslide_reads_addons():
    """True when the modpack's BodySlide builds add-on projects (SliderSetAddOn, BodySlide 6): older ones ignore
    them, so the body would lack an add-on's sliders and outfits must not get them either. Unknown counts as no."""
    if not _ADDONS_OK:
        p, ok = bodyslide_exe(), False
        if p:
            try:
                with open(p, "rb") as f:
                    ok = b"SliderSetAddOn" in f.read()
            except OSError:
                pass
        _ADDONS_OK.append(ok)
    return _ADDONS_OK[0]


def mo2_executable(binary_names):
    """Title of the MO2 executable (ModOrganizer.ini [customExecutables]) whose binary is one of binary_names."""
    want = {b.lower() for b in binary_names}
    try:
        cp = configparser.RawConfigParser(strict=False, interpolation=None)
        cp.optionxform = str
        with open(L["ini"], encoding="utf-8", errors="replace") as f:
            cp.read_file(f)
        sec = dict(cp.items("customExecutables")) if cp.has_section("customExecutables") else {}
    except (OSError, configparser.Error, TypeError, KeyError):
        return None
    for k, v in sec.items():
        if k.endswith("\\binary") and os.path.basename(_unwrap(v).replace("/", "\\")).lower() in want:
            return _unwrap(sec.get(k[:-len("binary")] + "title", "")) or None
    return None


def launch_bodyslide():
    """Start BodySlide so that it sees the modpack. Vortex: start it directly - it reads the deployed game folder,
    which the Tailor mirrors its output mod into. MO2 started us: start it directly (it then runs in MO2's virtual
    file system as well). Otherwise ask MO2 to start its own BodySlide entry (moshortcut). Returns
    (started, message)."""
    import subprocess
    exe = bodyslide_exe()
    if not exe:
        return False, "BodySlide was not found in the modpack."
    if BACKEND == "vortex":
        subprocess.Popen([exe], cwd=os.path.dirname(exe))
        return True, "BodySlide started (it reads the deployed game folder; the Tailor's projects are mirrored there)."
    if inside_mo2():
        subprocess.Popen([exe], cwd=os.path.dirname(exe))
        return True, "BodySlide started."
    title = mo2_executable(["BodySlide x64.exe", "BodySlide.exe"])
    mo = next((os.path.join(d, "ModOrganizer.exe") for d in _running_mo2_dirs() + [L["instance"]]
               if os.path.isfile(os.path.join(d, "ModOrganizer.exe"))), None)
    if not (title and mo):
        return False, ("Start BodySlide from MO2 (add it to MO2's executables if it is not there: Binary = "
                       + exe + "). Started on its own it would not see your mods.")
    subprocess.Popen([mo, f"moshortcut://:{title}"], cwd=os.path.dirname(mo))
    return True, f"BodySlide started through MO2 ('{title}')."


def outfit_studio_exe():
    b = bodyslide_exe()
    if not b:
        return None
    found = [p for p in (os.path.join(os.path.dirname(b), n) for n in ("OutfitStudio x64.exe", "OutfitStudio.exe"))
             if os.path.isfile(p)]
    return max(found, key=os.path.getmtime) if found else None    # the newer one, as for BodySlide


def launch_outfit_studio(project, osp):
    """Open a BodySlide project in Outfit Studio (--project <slider set name> <.osp file>), to touch a piece up by
    hand. Vortex: start it directly with the mirrored project in the game folder, so it sees every mod's
    ShapeData there. MO2: only from inside MO2, so Outfit Studio sees the mods. Returns (started, message)."""
    import subprocess
    exe = outfit_studio_exe()
    if not exe:
        return False, "Outfit Studio was not found next to BodySlide in the modpack."
    if BACKEND == "vortex":
        mirrored = os.path.join(DATA, os.path.relpath(osp, OUT_MOD)) if OUT_MOD and DATA else osp
        subprocess.Popen([exe, "--project", project, mirrored if os.path.isfile(mirrored) else osp],
                         cwd=os.path.dirname(exe))
        return True, f"Outfit Studio started with '{project}'. Save the project there, then Batch Build in BodySlide."
    if not inside_mo2():
        return False, ("Start the Tailor from MO2 to open Outfit Studio from here (started on its own it would not "
                       f"see your mods). Or start Outfit Studio from MO2: File > Load Project > '{project}'.")
    subprocess.Popen([exe, "--project", project, osp], cwd=os.path.dirname(exe))
    return True, f"Outfit Studio started with '{project}'. Save the project there, then Batch Build in BodySlide."


def plugin_path(name):
    """Winning file of a plugin (mods by priority, overwrite, game Data), or None."""
    return find(name)


def _pynifly_ok(d):
    # Normal layout: <d>\io_scene_nifly\pyn\pynifly.py. Flattened layout: <d>\pyn\pynifly.py.
    # Installed through Vortex, the bundled io_scene_nifly folder gets taken for a game Data root and
    # flattened to the mod root (staging folder / game Data), leaving only LICENSE+README in pynifly\.
    return bool(d) and (os.path.isfile(os.path.join(d, "io_scene_nifly", "pyn", "pynifly.py"))
                        or os.path.isfile(os.path.join(d, "pyn", "pynifly.py")))


def pynifly_candidates():
    import glob
    import sys
    parent = os.path.dirname(TOOL)
    out = [S.get("pynifly") or "", os.path.join(TOOL, "pynifly"), os.path.join(TOOL, "lib", "pynifly"),
           TOOL, os.path.join(parent, "pynifly"), parent,
           os.path.dirname(sys.executable), os.path.dirname(os.path.dirname(sys.executable))]
    appdata = os.environ.get("APPDATA") or ""
    if appdata:                                     # PyNifly installed in Blender (add-on or 4.2+ extension)
        for pat in (r"Blender Foundation\Blender\*\scripts\addons",
                    r"Blender Foundation\Blender\*\extensions\*"):
            out += sorted(glob.glob(os.path.join(appdata, pat)), reverse=True)
    return out


def find_pynifly():
    """Folder that holds PyNifly's io_scene_nifly package (or, when Vortex flattened it on install, the
    package contents themselves), or None."""
    return next((os.path.normpath(d) for d in pynifly_candidates() if _pynifly_ok(d)), None)


def preset():
    return S.get("preset") or ""


def set_preset(name):
    S["preset"] = name
    save_settings(S)


# ---------------------------------------------------------------- the game: SE (1.5.97) or AE (1.6.x)
NEW_ESL_RUNTIME = (1, 6, 1130)      # first runtime that loads plugins with header 1.71 without BEES
BEES_DLL = os.path.join("SKSE", "Plugins", "BackportedESLSupport.dll")


def game_version():
    """(major, minor, build) of the modpack's SkyrimSE.exe (MO2 may point at a 'Stock Game' copy), or None."""
    exe = os.path.join(L["game"], "SkyrimSE.exe") if L and L.get("game") else ""
    if not os.path.isfile(exe):
        return None
    try:
        from ctypes import wintypes
        ver = ctypes.windll.version
        n = ver.GetFileVersionInfoSizeW(exe, None)
        if not n:
            return None
        buf = ctypes.create_string_buffer(n)
        p, ln = ctypes.c_void_p(), wintypes.UINT()
        ok = ver.GetFileVersionInfoW(exe, 0, n, buf) and ver.VerQueryValueW(buf, "\\", ctypes.byref(p), ctypes.byref(ln))
        if not ok or ln.value < 16:
            return None
        ms, ls = struct.unpack_from("<II", ctypes.string_at(p.value, 16), 8)
        return ms >> 16, ms & 0xFFFF, ls >> 16
    except (OSError, AttributeError, ValueError):
        return None


def game_edition():
    """('SE' | 'AE' | None, version text). Read from SkyrimSE.exe; when that cannot be read, the answer the user gave
    the Tailor (settings 'game_edition'). None = unknown: the Tailor asks the user."""
    v = game_version()
    if v:
        return ("AE" if v >= (1, 6, 0) else "SE"), ".".join(map(str, v))
    e = S.get("game_edition")
    return (e, "") if e in ("SE", "AE") else (None, "")


def set_game_edition(e):
    S["game_edition"] = e
    save_settings(S)
