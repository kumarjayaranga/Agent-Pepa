# Runs inside Blender (started by pepa-blend-live): a view-only window that follows a .blend file while a
# script or a headless Blender keeps rebuilding it. Each time the file is saved again, the window reloads it.
#
# The window never works on the real file: after loading, it moves itself onto a private copy
# (~/.cache/pepa-live/), so a Ctrl+S or a click in this window can't overwrite the build.
import os
import sys
import time

import bpy

ARGS = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
SRC = os.path.abspath(os.path.expanduser(ARGS[0])) if ARGS else ""
CACHE = os.path.expanduser("~/.cache/pepa-live")
COPY = os.path.join(CACHE, os.path.basename(SRC).rsplit(".", 1)[0] + ".view.blend")
S = {"loaded": None, "last": None, "setup": False, "first": True, "when": "", "error": ""}


def log(*a):
    print("[pepa-blend-live]", *a, flush=True)


def view3d():
    for win in bpy.context.window_manager.windows:
        for area in win.screen.areas:
            if area.type == "VIEW_3D":
                region = next((r for r in area.regions if r.type == "WINDOW"), None)
                if region:
                    return win, area, region
    return None, None, None


def status():
    text = (f"LIVE VIEW of {os.path.basename(SRC)}   |   last reload {S['when'] or 'none yet'}   |   "
            "view only: nothing you do here changes the build" + (f"   |   {S['error']}" if S["error"] else ""))
    try:
        bpy.context.workspace.status_text_set(text)
    except Exception:
        pass


def character_objects():
    """The rig and what hangs on it, so the first view frames the model and not the studio floor around it."""
    rigs = [o for o in bpy.data.objects if o.type == "ARMATURE"]
    if not rigs:
        return []
    out = set(rigs)
    for o in bpy.data.objects:
        if o.parent in rigs or any(m.type == "ARMATURE" and m.object in rigs for m in getattr(o, "modifiers", [])):
            out.add(o)
    return [o for o in out if o.name in bpy.context.view_layer.objects]


def setup():
    win, area, region = view3d()
    if not area:
        return
    if S["first"]:
        try:  # give the model the whole window
            with bpy.context.temp_override(window=win, area=area, region=region):
                bpy.ops.screen.screen_full_area()
        except Exception as e:
            log("could not enlarge the 3D view:", e)
        win, area, region = view3d()
        if not area:
            return
    sp = area.spaces.active
    try:  # plain solid view in the materials' own colours: light enough for a screen with no GPU
        sp.shading.type = "SOLID"
        sp.shading.light = "STUDIO"
        sp.shading.color_type = "MATERIAL"
        sp.shading.show_shadows = False
        sp.overlay.show_relationship_lines = False
    except Exception as e:
        log("shading:", e)
    if S["first"]:
        try:
            objs = character_objects()
            with bpy.context.temp_override(window=win, area=area, region=region):
                if objs:
                    bpy.ops.object.select_all(action="DESELECT")
                    for o in objs:
                        o.select_set(True)
                    bpy.ops.view3d.view_selected()
                    bpy.ops.object.select_all(action="DESELECT")
                else:
                    bpy.ops.view3d.view_all()
        except Exception as e:
            log("framing:", e)
        S["first"] = False
    status()


def tick():
    try:
        if S["setup"]:  # one tick after a load, when Blender's windows are valid again
            S["setup"] = False
            setup()
            return 2.0
        try:
            st = os.stat(SRC)
        except OSError:
            return 2.0  # being replaced right now, or not built yet
        stamp = (st.st_mtime_ns, st.st_size)
        if stamp == S["loaded"]:
            return 2.0
        if stamp != S["last"]:  # wait until it stops changing
            S["last"] = stamp
            return 1.5
        try:
            bpy.ops.wm.open_mainfile(filepath=SRC, load_ui=False)
            os.makedirs(CACHE, exist_ok=True)
            bpy.ops.wm.save_as_mainfile(filepath=COPY, check_existing=False)  # from here on this window is on its copy
            S["when"] = time.strftime("%H:%M:%S")
            S["error"] = ""
            log("reloaded", SRC, "at", S["when"])
        except Exception as e:
            S["error"] = "last reload failed, showing the one before"
            log("reload failed:", e)
        S["loaded"] = stamp
        S["setup"] = True
        return 0.5
    except Exception as e:  # never let the timer die
        log("tick:", e)
        return 3.0


if not SRC:
    log("no .blend given")
else:
    log("watching", SRC)
    bpy.app.timers.register(tick, first_interval=0.5, persistent=True)
