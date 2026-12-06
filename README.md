create subproject/angle.wrap
```
[wrap-git]
url = https://github.com/dnd29/angle_meson
revision = head
```

## How to rebuild

The prebuilt binaries in `include/` and `lib/` are produced by `tools/angle_build.py`, which fetches ANGLE
(depot_tools + gclient) into a throw-away work directory and builds all shipped configurations
(Win32 x64/x86 and UWP x64/x86/ARM64, each Debug and Release). `BUILD_INFO.txt` records the exact ANGLE
commit, gn args, the Visual Studio / MSVC toolset / Windows SDK versions used, and SHA-256 of every DLL.

Prerequisites: Windows, Python 3, Git, **Visual Studio 2026 (18.x)** with the C++ x64/x86 and ARM64 build tools and
the Universal Windows Platform C++ tools, and **Windows SDK 10.0.28000.0** (the version pinned by the ANGLE/Chromium
checkout in `build/vs_toolchain.py`). No Google toolchain download is used (`DEPOT_TOOLS_WIN_TOOLCHAIN=0`);
Chromium's own `vs_toolchain.py` selects the newest installed Visual Studio it supports. Expect several hours
and tens of GB in the work directory.

```
python tools/angle_build.py env         # show the detected VS / SDK / work directory
python tools/angle_build.py bootstrap   # download depot_tools
python tools/angle_build.py fetch       # gclient sync ANGLE main (or: fetch --commit <SHA>)
python tools/angle_build.py all         # fetch + gen + build + verify + stage + install every config
python tools/angle_build.py install     # copy staging into include/ + lib/ and rewrite BUILD_INFO.txt
```

`all --cfgs Win32_Release_x64 ...` limits the build to some configs; configs not rebuilt are listed in
`BUILD_INFO.txt` as still coming from an earlier build. Individual steps (`gen`, `build`, `verify`, `stage`)
take one config name. `fetch` clears the staging directory, so stale output is never mixed into a new build.

The work directory is `--work <dir>`, else the `ANGLE_WORK` environment variable, else `<repo>/.work/`
(git-ignored).

No patching: the ANGLE/Chromium checkout is built exactly as fetched (`gclient sync --reset`), and
`BUILD_INFO.txt` states "Local source modifications: none". Before generating build files the script runs a
toolchain preflight: it reads `SDK_VERSION` from the checkout's `build/vs_toolchain.py` and, if that Windows SDK or
a suitable Visual Studio (with the x64/x86/ARM64 and UWP libraries) is missing, it prints what to install and exits
with a non-zero status instead of working around it. `git config core.longpaths true` is recommended for deep work
directories.
