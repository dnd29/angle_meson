#!/usr/bin/env python3
"""Rebuild ANGLE (Win32 + UWP, D3D11 only) and stage it into this repo (include/ + lib/).

Python 3.10+, stdlib only. Windows only. Run from PowerShell in the repo root, e.g.:
    python tools/angle_build.py env
    python tools/angle_build.py bootstrap
    python tools/angle_build.py fetch                 # ANGLE main HEAD (or --commit <sha>)
    python tools/angle_build.py all --cfgs Win32_Release_x64
    python tools/angle_build.py all                   # the shipped 10 configs (hours)
    python tools/angle_build.py install               # copy staging into include/ + lib/, write BUILD_INFO.txt

Work dir (depot_tools, ANGLE checkout, build outputs, caches): --work <dir> or env ANGLE_WORK,
default <repo>/.work (git-ignored). FOLDER BOUNDARY: every path this script reads/writes/uses as
cwd must be inside the repo root or the work dir. HOME, USERPROFILE, APPDATA, LOCALAPPDATA, TEMP,
TMP, caches etc. are redirected into the work dir.

Config names:  <Win32|UWP>_<Debug|Release>_<x64|x86|ARM|ARM64>
  staging/install layout: lib/<Win32_Lib|UWP_Lib>/<Debug|Release>_<arch>/
Prebuilt set shipped in this repo: Win32 x64/x86, UWP x64/x86/ARM64 (Debug+Release).
"""
import argparse
import datetime
import filecmp
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]          # angle_meson repo root
WORK = DEPOT = SRC = HOME = TMP = LOGS = STAGING = COMMIT_FILE = None
ANGLE_SUB = ROOT                                     # install target (include/, lib/, BUILD_INFO.txt)
DEPOT_URL = "https://storage.googleapis.com/chrome-infra/depot_tools.zip"
ANGLE_URL = "https://chromium.googlesource.com/angle/angle.git"
DEFAULT_CFGS = [f"{p}_{m}_{a}" for p in ("Win32", "UWP") for m in ("Debug", "Release")
                for a in ("x64", "x86", "ARM64") if not (p == "Win32" and a == "ARM64")]


def set_work(path):
    global WORK, DEPOT, SRC, HOME, TMP, LOGS, STAGING, COMMIT_FILE
    WORK = Path(path).resolve()
    DEPOT = WORK / "depot_tools"
    SRC = WORK / "src"
    HOME = WORK / "home"
    TMP = WORK / "tmp"
    LOGS = WORK / "logs"
    STAGING = WORK / "staging"
    COMMIT_FILE = WORK / "ANGLE_COMMIT.txt"


COMMON_ARGS = {
    "is_component_build": "false",
    "angle_enable_vulkan": "false",
    "angle_enable_gl": "false",
    "angle_enable_null": "false",
    "angle_enable_wgpu": "false",
    "angle_build_tests": "false",
    "angle_has_frame_capture": "false",
    "angle_enable_d3d9": "false",
    "angle_enable_d3d11": "true",
    "symbol_level": "1",
}
ARCH_CPU = {"x64": "x64", "x86": "x86", "ARM": "arm", "ARM64": "arm64"}
ARCH_MACHINE = {"x64": "8664", "x86": "14C", "ARM": "1C4", "ARM64": "AA64"}
PLATFORMS = ("Win32", "UWP")
MODES = ("Debug", "Release")
ALL_CFGS = [f"{p}_{m}_{a}" for p in PLATFORMS for m in MODES for a in ARCH_CPU]

# user-supplied extras (see --env / --gn-arg)
EXTRA_ENV = {}
EXTRA_GN = []


# ---------------------------------------------------------------- guards
def _norm(p):
    return os.path.normcase(os.path.abspath(os.path.realpath(str(p))))


def safe(p):
    """Return Path(p) only if it lies inside the repo root or the work dir, else abort."""
    n = _norm(p)
    for base in (ROOT, WORK):
        r = _norm(base)
        if n == r or n.startswith(r + os.sep):
            return Path(p)
    raise SystemExit(f"REFUSING: path outside {ROOT} / {WORK}: {p}")
    return Path(p)


def mk(p):
    safe(p).mkdir(parents=True, exist_ok=True)
    return Path(p)


def parse_cfg(cfg):
    m = re.fullmatch(r"(Win32|UWP)_(Debug|Release)_(x64|x86|ARM|ARM64)", cfg)
    if not m:
        raise SystemExit(f"bad config '{cfg}'; expected one of e.g. {ALL_CFGS[0]}")
    return m.groups()


def layout_dir(cfg):
    plat, mode, arch = parse_cfg(cfg)
    return Path(f"{plat}_Lib") / f"{mode}_{arch}"


def out_dir(cfg):
    return SRC / "out" / cfg


# ---------------------------------------------------------------- environment
def vswhere(*args):
    pf = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    exe = Path(pf) / "Microsoft Visual Studio" / "Installer" / "vswhere.exe"
    if not exe.exists():
        return ""
    try:
        sel = [] if "-all" in args else ["-latest"]
        r = subprocess.run([str(exe), *sel, "-products", "*", "-utf8", *args],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
        return r.stdout.strip()
    except Exception:
        return ""


def find_dumpbin():
    out = vswhere("-find", r"VC\Tools\MSVC\**\bin\Hostx64\x64\dumpbin.exe")
    for line in out.splitlines():
        if line.strip():
            return line.strip()
    return None


def sandbox_env():
    for d in (HOME, HOME / "AppData" / "Roaming", HOME / "AppData" / "Local",
              TMP, WORK / "vpython", WORK / "cipd_cache", LOGS):
        mk(d)
    gc = HOME / ".gitconfig"   # long paths: some ANGLE deps (perfetto test data) exceed MAX_PATH
    if not gc.exists():
        gc.write_text("[core]\n\tlongpaths = true\n", encoding="utf-8")
    env = dict(os.environ)
    h = str(HOME)
    env.update({
        "USERPROFILE": h, "HOME": h,
        "HOMEDRIVE": os.path.splitdrive(h)[0], "HOMEPATH": h[len(os.path.splitdrive(h)[0]):],
        "APPDATA": str(HOME / "AppData" / "Roaming"),
        "LOCALAPPDATA": str(HOME / "AppData" / "Local"),
        "XDG_CONFIG_HOME": str(HOME / ".config"),
        "XDG_CACHE_HOME": str(HOME / ".cache"),
        "TEMP": str(TMP), "TMP": str(TMP), "TMPDIR": str(TMP),
        "VPYTHON_VIRTUALENV_ROOT": str(WORK / "vpython"),
        "CIPD_CACHE_DIR": str(WORK / "cipd_cache"),
        "GIT_CONFIG_GLOBAL": str(HOME / ".gitconfig"),
        "GIT_CONFIG_NOSYSTEM": "1",
        "DEPOT_TOOLS_WIN_TOOLCHAIN": "0",
        "DEPOT_TOOLS_METRICS": "0",
        "DEPOT_TOOLS_UPDATE": "0",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
    })
    # No VS / SDK overrides: with DEPOT_TOOLS_WIN_TOOLCHAIN=0 Chromium's build/vs_toolchain.py picks the
    # newest installed Visual Studio it supports (vs2026, vs2022, ... under %ProgramFiles%, or the
    # vs<year>_install env var) and uses the Windows SDK it pins (SDK_VERSION). preflight() checks that.
    env["PATH"] = str(DEPOT) + os.pathsep + env.get("PATH", "")
    env.update(EXTRA_ENV)
    # every path-like var must be inside the work dir
    for k in ("USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP",
              "VPYTHON_VIRTUALENV_ROOT", "CIPD_CACHE_DIR", "GIT_CONFIG_GLOBAL"):
        safe(env[k])
    return env


# ---------------------------------------------------------------- toolchain preflight
# The ANGLE/Chromium checkout is never modified. It pins a Windows SDK (SDK_VERSION in build/vs_toolchain.py)
# and supports certain Visual Studio versions; if the machine lacks them we stop and say what to install.
TOOLCHAIN_PROBE = (
    "import sys, json; sys.dont_write_bytecode = True; sys.path.insert(0, sys.argv[1]); "
    "import vs_toolchain as v; "
    "print(json.dumps({'sdk': v.SDK_VERSION, 'vs_year': v.GetVisualStudioVersion(), "
    "'vs_path': v.DetectVisualStudioPath(), 'supported': list(v.MSVS_VERSIONS)}))")


def toolchain_info():
    """Ask the checkout's own build/vs_toolchain.py which VS / SDK it will use (read-only), plus MSVC toolset."""
    bdir = SRC / "build"
    if not (bdir / "vs_toolchain.py").exists():
        raise SystemExit(f"no ANGLE checkout at {SRC}; run 'fetch' first")
    rc, out = run("toolchain_probe", [sys.executable, "-B", "-I", "-c", TOOLCHAIN_PROBE, bdir],
                  cwd=WORK, capture=True, check=False)
    try:
        info = json.loads(out.strip().splitlines()[-1])
    except Exception:
        info = None
    sdk_pin = re.search(r"^SDK_VERSION\s*=\s*'([\d.]+)'", (bdir / "vs_toolchain.py").read_text(encoding="utf-8"), re.M)
    sdk_pin = sdk_pin.group(1) if sdk_pin else "?"
    if info is None:
        info = {"sdk": sdk_pin, "vs_year": None, "vs_path": None, "supported": []}
        info["error"] = out.strip()[-400:]
        return info
    vs = Path(os.path.normpath(info["vs_path"]))
    info["vs_path"] = str(vs)
    msvc = sorted((d for d in (vs / "VC" / "Tools" / "MSVC").glob("*") if d.is_dir()),
                  key=lambda d: [int(x) if x.isdigit() else 0 for x in d.name.split(".")])
    info["msvc_toolset"] = msvc[-1].name if msvc else None
    info["msvc_dir"] = str(msvc[-1]) if msvc else None
    info["vs_version"], info["vs_name"] = "unknown", str(vs)
    try:   # vswhere's -path query is unreliable on some installer versions; list all installs and match
        for inst in json.loads(vswhere("-all", "-format", "json") or "[]"):
            if os.path.normcase(os.path.normpath(inst.get("installationPath", ""))) == os.path.normcase(str(vs)):
                info["vs_version"] = inst.get("catalog", {}).get("productDisplayVersion") or inst.get("installationVersion", "unknown")
                info["vs_name"] = inst.get("displayName", str(vs))
    except ValueError:
        pass
    kits = Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Windows Kits" / "10"
    info["sdk_dir"] = str(kits)
    return info


def preflight():
    """Verify the toolchain the checkout asks for is installed. Never works around a missing piece."""
    info = toolchain_info()
    sdk = info["sdk"]
    problems = []
    if info.get("vs_year") is None:
        problems.append("No supported Visual Studio found by build/vs_toolchain.py: " + info.get("error", ""))
        problems.append("  Install Visual Studio (the checkout supports: see MSVS_VERSIONS in build/vs_toolchain.py, "
                        "newest first, e.g. Visual Studio 2026 / 2022).")
    else:
        msvc = Path(info["msvc_dir"]) if info.get("msvc_dir") else None
        need = []
        if not msvc:
            need.append("MSVC C++ x64/x86 build tools")
        else:
            for arch in ("x64", "x86", "arm64"):
                if not (msvc / "lib" / arch).is_dir():
                    need.append(f"MSVC C++ build tools for {arch}" + (" (ARM64)" if arch == "arm64" else ""))
                if not (msvc / "lib" / arch / "store").is_dir():
                    need.append(f"UWP/store libs for {arch} (Universal Windows Platform C++ tools)")
        if need:
            problems.append(f"{info['vs_name']} at {info['vs_path']} lacks components:")
            problems += [f"  - {n}" for n in dict.fromkeys(need)]
            problems.append("  Add them in the Visual Studio Installer: 'Desktop development with C++', "
                            "'Universal Windows Platform development' (+ 'C++ Universal Windows Platform tools'), "
                            "and the 'MSVC ... ARM64/ARM64EC build tools' individual component.")
    kits = Path(info.get("sdk_dir") or r"C:\Program Files (x86)\Windows Kits\10")
    if not ((kits / "Include" / sdk / "um" / "windows.h").exists() and (kits / "Lib" / sdk / "um").is_dir()):
        problems.append(f"Windows SDK {sdk} (pinned by build/vs_toolchain.py SDK_VERSION) is not installed under {kits}.")
        problems.append(f"  Install 'Windows 10/11 SDK ({sdk})' with the Visual Studio Installer or from "
                        "https://developer.microsoft.com/windows/downloads/windows-sdk/ .")
    if problems:
        print("TOOLCHAIN PREFLIGHT FAILED (the ANGLE checkout is not modified; install what is missing and retry):")
        for p in problems:
            print(p)
        raise SystemExit(2)
    print(f"toolchain ok: {info['vs_name']} {info['vs_version']} ({info['vs_path']}), "
          f"MSVC toolset {info['msvc_toolset']}, Windows SDK {sdk}")
    return info


# ---------------------------------------------------------------- process runner
def run(step, cmd, cwd=None, env=None, check=True, capture=False):
    """Run cmd inside sandbox, tee output to logs/<step>.log. Fail fast."""
    cwd = safe(cwd or WORK)
    mk(LOGS)
    log = LOGS / f"{step}.log"
    env = env or sandbox_env()
    cmd = [str(c) for c in cmd]
    if cmd[0].lower().endswith((".bat", ".cmd")):
        cmd = ["cmd", "/c", *cmd]
    print(f"[{step}] $ {' '.join(cmd)}  (cwd={cwd})", flush=True)
    lines = []
    with open(log, "a", encoding="utf-8", errors="replace") as lf:
        lf.write(f"\n===== {datetime.datetime.now().isoformat()} :: {' '.join(cmd)}\n")
        p = subprocess.Popen(cmd, cwd=str(cwd), env=env, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True, errors="replace")
        for line in p.stdout:
            lf.write(line)
            lf.flush()
            if capture:
                lines.append(line)
            else:
                sys.stdout.write(line)
        rc = p.wait()
        lf.write(f"===== exit code {rc}\n")
    out = "".join(lines)
    if check and rc != 0:
        raise SystemExit(f"[{step}] FAILED exit code {rc}; see {log}")
    return rc, out


def depot_bin(name):
    return DEPOT / name


def sha256(p):
    h = hashlib.sha256()
    with open(safe(p), "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# ---------------------------------------------------------------- steps
def cmd_env(a):
    env = sandbox_env()
    keys = ["USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP",
            "VPYTHON_VIRTUALENV_ROOT", "CIPD_CACHE_DIR", "GIT_CONFIG_GLOBAL",
            "DEPOT_TOOLS_WIN_TOOLCHAIN", "DEPOT_TOOLS_METRICS",
            "vs2026_install", "vs2022_install"]
    for k in keys:
        print(f"{k}={env.get(k)}")
    print("PATH[0]=" + env["PATH"].split(os.pathsep)[0])
    print("dumpbin=" + str(find_dumpbin()))
    if (SRC / "build" / "vs_toolchain.py").exists():
        print(json.dumps(toolchain_info(), indent=2))
    print(f"ROOT={ROOT}\nWORK={WORK}")
    print("configs: " + " ".join(ALL_CFGS))
    print("default set: " + " ".join(DEFAULT_CFGS))


def cmd_bootstrap(a):
    mk(WORK)
    zp = WORK / "depot_tools.zip"
    if not (DEPOT / "gclient.bat").exists():
        if not zp.exists():
            print(f"downloading {DEPOT_URL}")
            with urllib.request.urlopen(DEPOT_URL) as r, open(safe(zp), "wb") as f:
                shutil.copyfileobj(r, f)
        mk(DEPOT)
        with zipfile.ZipFile(zp) as z:
            for m in z.infolist():
                safe(DEPOT / m.filename)  # zip-slip guard
            z.extractall(DEPOT)
    env = sandbox_env()
    env["DEPOT_TOOLS_UPDATE"] = "1"  # first-time init downloads python/git/cipd into depot_tools
    run("bootstrap", [depot_bin("gclient.bat"), "--version"], cwd=WORK, env=env)
    print("bootstrap OK")


def cmd_fetch(a):
    mk(WORK)
    url = ANGLE_URL + (f"@{a.commit}" if getattr(a, "commit", None) else "")
    gclient = WORK / ".gclient"
    # .gclient lives in the work dir (parent of the 'src' checkout dir)
    gclient.write_text(
        'solutions = [\n'
        '  {\n'
        '    "name": "src",\n'
        f'    "url": "{url}",\n'
        '    "deps_file": "DEPS",\n'
        '    "managed": False,\n'
        '    "custom_deps": {},\n'
        '    "custom_vars": {\n'
        '      "checkout_angle_dawn_deps": False,\n'
        '      "checkout_angle_cl_deps": False,\n'
        '    },\n'
        '  },\n'
        ']\n'
        'target_os = ["win"]\n', encoding="utf-8")
    if STAGING.exists():  # staged output belongs to the previous commit; never mix it into a new build
        shutil.rmtree(safe(STAGING), ignore_errors=True)
    run("fetch", [depot_bin("gclient.bat"), "sync", "--no-history", "-D", "--force", "--reset", "-j8"], cwd=WORK)
    rc, out = run("fetch_rev", ["git", "-C", SRC, "rev-parse", "HEAD"], cwd=WORK, capture=True)
    commit = out.strip().splitlines()[-1]
    rc, out = run("fetch_date", ["git", "-C", SRC, "log", "-1", "--format=%cI", "HEAD"], cwd=WORK, capture=True)
    date = out.strip().splitlines()[-1]
    COMMIT_FILE.write_text(commit + "\n" + date + "\n")
    print(f"ANGLE commit {commit} ({date})")
    preflight()


def gn_args_for(cfg):
    plat, mode, arch = parse_cfg(cfg)
    args = dict(COMMON_ARGS)
    args["target_cpu"] = f'"{ARCH_CPU[arch]}"'
    args["is_debug"] = "true" if mode == "Debug" else "false"
    if plat == "Win32":
        args["target_os"] = '"win"'
    else:
        args["target_os"] = '"winuwp"'
        args["is_clang"] = "false"
        args["use_custom_libcxx"] = "false"
    if mode == "Release":
        args["dcheck_always_on"] = "false"
    return args, plat, mode, arch


def cmd_gen(a, cfg):
    preflight()
    args, plat, mode, arch = gn_args_for(cfg)
    od = mk(out_dir(cfg))
    extra = list(EXTRA_GN)
    lines = [f"{k} = {v}" for k, v in args.items()] + extra
    (od / "args.gn").write_text("\n".join(lines) + "\n", encoding="utf-8")
    run(f"gen_{cfg}", [depot_bin("gn.bat"), "gen", f"out/{cfg}"], cwd=SRC)
    # verify the args are what gn actually applied
    expect = {"target_os": args["target_os"], "target_cpu": args["target_cpu"],
              "is_component_build": "false", "is_debug": args["is_debug"],
              "is_clang": args.get("is_clang", "true")}
    for name, want in expect.items():
        rc, out = run(f"gen_{cfg}", [depot_bin("gn.bat"), "args", f"out/{cfg}",
                                     f"--list={name}", "--short"], cwd=SRC, capture=True)
        m = re.search(rf"^{name}\s*=\s*(.+)$", out, re.M)
        got = m.group(1).strip() if m else None
        if got != want:
            raise SystemExit(f"[gen {cfg}] arg {name}: wanted {want}, gn applied {got}")
        print(f"  ok {name} = {got}")


def cmd_build(a, cfg):
    if not (out_dir(cfg) / "build.ninja").exists() or a.regen:
        cmd_gen(a, cfg)
    targets = ["libEGL", "libGLESv2"]
    rc, out = run(f"build_{cfg}", [depot_bin("gn.bat"), "ls", f"out/{cfg}", "//:*"],
                  cwd=SRC, capture=True)
    d3d = [l.strip() for l in out.splitlines() if "d3dcompiler" in l.lower()]
    if d3d:
        targets += [t.split(":")[-1] for t in d3d[:1]]
    else:
        print("WARNING: no d3dcompiler target found via gn ls //:*; will look for the dll in out dir")
    run(f"build_{cfg}", [depot_bin("autoninja.bat"), "-C", f"out/{cfg}", *targets], cwd=SRC)


def dumpbin_out(db, args, f, env):
    rc, out = run("verify_dumpbin", [db, *args, f], cwd=WORK, env=env, capture=True, check=False)
    return out


def cmd_verify(a, cfg):
    plat, mode, arch = parse_cfg(cfg)
    od = out_dir(cfg)
    db = find_dumpbin()
    if not db:
        raise SystemExit("dumpbin not found via vswhere")
    env = sandbox_env()
    probs = []
    hashes = {}
    for dll in ("libEGL.dll", "libGLESv2.dll"):
        f = od / dll
        if not f.exists():
            raise SystemExit(f"[verify {cfg}] missing {f}")
        hdr = dumpbin_out(db, ["/headers"], f, env)
        dep = dumpbin_out(db, ["/dependents"], f, env)
        m = re.search(r"machine \(([^)]*)\)", hdr)
        mach = re.search(r"([0-9A-Fa-f]+) machine", hdr)
        code = mach.group(1).upper().lstrip("0") if mach else "?"
        if code != ARCH_MACHINE[arch]:
            probs.append(f"{dll}: machine {code} ({m.group(1) if m else '?'}) != expected {ARCH_MACHINE[arch]}")
        deps = re.findall(r"^\s+(\S+\.dll)\s*$", dep, re.M | re.I)
        for d in deps:
            dl = d.lower()
            if dl == "libc++.dll" or dl.startswith("dawn") or dl.startswith("third_party_") \
                    or dl == "vulkan-1.dll":
                probs.append(f"{dll}: forbidden import {d}")
            if mode == "Release" and re.search(
                    r"^(vcruntime|msvcp|concrt|vccorlib)\d*d\.dll$|^ucrtbased\.dll$", dl):
                probs.append(f"{dll}: debug CRT import {d}")
        appc = bool(re.search(r"App\s?Container", hdr, re.I))
        if plat == "UWP" and not appc:
            probs.append(f"{dll}: UWP dll is not AppContainer")
        h = sha256(f)
        hashes[dll] = h
        print(f"  {dll}: machine={code} appcontainer={appc} sha256={h}")
        print(f"    imports: {', '.join(deps)}")
    # libGLESv2 must be unique among staged configs
    mine = hashes["libGLESv2.dll"]
    if STAGING.exists():
        for other in STAGING.rglob("libGLESv2.dll"):
            rel = other.parent.relative_to(STAGING)
            if rel == layout_dir(cfg):
                continue
            if sha256(other) == mine:
                probs.append(f"libGLESv2.dll identical to staged {rel}")
    if probs:
        for p in probs:
            print("  PROBLEM:", p)
        raise SystemExit(f"[verify {cfg}] FAILED")
    print(f"[verify {cfg}] OK")
    return hashes


def stage_angle_util(od, dest):
    """angle_util 은 컴포넌트 빌드에서만 DLL 로 만들어진다 (is_component_build=false 이면 없음).
    angle_util.dll 이 이 config(같은 arch/config 의 out 폴더)에서 실제로 생성된 경우에만
    angle_util.dll(.pdb) 과 import lib(angle_util.dll.lib / angle_util.lib) 을 staging 한다.
    그렇지 않으면 다른 arch/config 의 낡은 lib 가 섞이지 않도록 dest 의 기존 angle_util* 도 지운다."""
    od, dest = Path(od), Path(dest)
    produced = (od / "angle_util.dll").exists()
    staged = []
    for n in ("angle_util.dll", "angle_util.dll.pdb", "angle_util.dll.lib", "angle_util.lib"):
        f = od / n
        target = dest / n if n.endswith((".dll", ".pdb")) else dest / "lib" / n
        if produced and f.exists():
            shutil.copy2(f, safe(target))
            staged.append(n)
        elif target.exists():
            target.unlink()  # stale
    if not produced:
        print("  note: angle_util.dll not produced (non-component build); angle_util*.lib not staged")
    return staged


def cmd_stage(a, cfg):
    cmd_verify(a, cfg)
    od = out_dir(cfg)
    dest = STAGING / layout_dir(cfg)
    mk(dest / "lib")
    for n in ("libEGL.dll", "libGLESv2.dll", "d3dcompiler_47.dll"):
        f = od / n
        if not f.exists():
            raise SystemExit(f"[stage {cfg}] missing {f}")
        shutil.copy2(f, safe(dest / n))
        pdb = od / (n + ".pdb")
        if pdb.exists():
            shutil.copy2(pdb, safe(dest / pdb.name))
    for n in ("libEGL.dll.lib", "libGLESv2.dll.lib"):
        f = od / n
        if not f.exists():
            raise SystemExit(f"[stage {cfg}] missing {f}")
        shutil.copy2(f, safe(dest / "lib" / n))
    stage_angle_util(od, dest)
    shutil.copy2(od / "args.gn", safe(dest / "args.gn"))
    cur = COMMIT_FILE.read_text().split()[0] if COMMIT_FILE.exists() else "unknown"
    safe(dest / "ANGLE_COMMIT.txt").write_text(cur + "\n", encoding="utf-8")
    print(f"[stage {cfg}] -> {dest}")


def cmd_install(a, cfgs):
    staged = [c for c in cfgs if (STAGING / layout_dir(c)).exists()]
    if not staged:
        raise SystemExit("nothing staged")
    cur = COMMIT_FILE.read_text().split()[0] if COMMIT_FILE.exists() else "unknown"
    for c in staged:  # refuse to install output built from a different ANGLE commit than the checkout
        mf = STAGING / layout_dir(c) / "ANGLE_COMMIT.txt"
        got = mf.read_text().strip() if mf.exists() else "unknown"
        if got != cur:
            raise SystemExit(f"[install] {c} was staged from ANGLE {got}, checkout is {cur}; rebuild/stage it first")
    for c in staged:
        s = STAGING / layout_dir(c)
        d = mk(ANGLE_SUB / "lib" / layout_dir(c))
        for old in list(d.rglob("angle_util*")):  # stale angle_util libs not produced by this build
            if old.is_file() and not (s / old.relative_to(d)).exists():
                safe(old).unlink()
                print(f"  removed stale {old.relative_to(ANGLE_SUB)}")
        for item in s.rglob("*"):
            if item.is_file():
                if item.name in ("args.gn", "ANGLE_COMMIT.txt"):
                    continue
                t = safe(d / item.relative_to(s))
                t.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(item, t)
    # headers
    inc_src = SRC / "include"
    inc_dst = mk(ANGLE_SUB / "include")
    new, changed, same = [], [], 0
    srcfiles = []
    for d in ("EGL", "GLES", "GLES2", "GLES3", "KHR"):
        if (inc_src / d).is_dir():
            srcfiles += [p for p in (inc_src / d).rglob("*") if p.is_file()]
    srcfiles += [p for p in inc_src.glob("angle_*.h")]
    srcfiles += [p for p in inc_src.glob("*.h") if p.name not in {x.name for x in srcfiles}]
    seen = set()
    for p in srcfiles:
        rel = p.relative_to(inc_src)
        seen.add(rel)
        t = safe(inc_dst / rel)
        if not t.exists():
            new.append(str(rel))
        elif not filecmp.cmp(p, t, shallow=False):
            changed.append(str(rel))
        else:
            same += 1
        t.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(p, t)
    kept = [str(p.relative_to(inc_dst)) for p in inc_dst.rglob("*")
            if p.is_file() and p.relative_to(inc_dst) not in seen]
    print(f"headers: {len(new)} new, {len(changed)} changed, {same} identical, {len(kept)} pre-existing kept")
    for k, v in (("NEW", new), ("CHANGED", changed), ("KEPT(not in new set)", kept)):
        for x in v[:200]:
            print(f"  {k}: {x}")
    # BUILD_INFO
    cl = COMMIT_FILE.read_text().split() if COMMIT_FILE.exists() else []
    commit = cl[0] if cl else "unknown"
    cdate = cl[1] if len(cl) > 1 else "unknown"
    tc = toolchain_info()
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    staged = [c for c in ALL_CFGS if (STAGING / layout_dir(c)).exists()]
    others = [c for c in ALL_CFGS if c not in staged and (ANGLE_SUB / "lib" / layout_dir(c)).is_dir()]
    out = [f"ANGLE commit: {commit}",
           f"ANGLE commit date: {cdate}",
           f"Built (UTC): {now}",
           f"Visual Studio: {tc['vs_name']} {tc['vs_version']} ({tc['vs_path']})",
           f"MSVC toolset: {tc['msvc_toolset']} (cl for UWP / MSVC STL; clang from the ANGLE checkout for Win32)",
           f"Windows SDK: {tc['sdk']} (pinned by build/vs_toolchain.py SDK_VERSION)",
           "Local source modifications: none (ANGLE/Chromium checkout built as fetched; "
           "gclient sync --reset; DEPOT_TOOLS_WIN_TOOLCHAIN=0)",
           ("NOTE: configs below were NOT rebuilt from this commit; lib/ still holds an earlier build: "
            + ", ".join(others)) if others else "All configs in lib/ were built from the commit above.",
           "Generated by tools/angle_build.py (see README: How to rebuild)", ""]
    for c in staged:
        s = STAGING / layout_dir(c)
        out.append(f"[{c}]  lib/{layout_dir(c).as_posix()}")
        out.append("  args.gn:")
        ag = s / "args.gn"
        if ag.exists():
            out += ["    " + l for l in ag.read_text().splitlines()]
        for n in ("libEGL.dll", "libGLESv2.dll", "d3dcompiler_47.dll"):
            if (s / n).exists():
                out.append(f"  sha256 {n}: {sha256(s / n)}")
        out.append("")
    safe(ANGLE_SUB / "BUILD_INFO.txt").write_text("\n".join(out), encoding="utf-8")
    print(f"installed {len(staged)} config(s); wrote BUILD_INFO.txt")


def summary(rows):
    print("\n=== summary ===")
    steps = ["gen", "build", "verify", "stage"]
    print(f"{'config':<22}" + "".join(f"{s:<9}" for s in steps))
    for cfg, st in rows.items():
        print(f"{cfg:<22}" + "".join(f"{st.get(s, '-'):<9}" for s in steps))
    print("install:", rows.get("_install", "-") if isinstance(rows.get("_install"), str) else "-")


def per_cfg(a, steps):
    cfgs = a.cfgs or ([a.cfg] if getattr(a, "cfg", None) else DEFAULT_CFGS)
    rows = {}
    for c in cfgs:
        parse_cfg(c)
    fn = {"gen": cmd_gen, "build": cmd_build, "verify": cmd_verify, "stage": cmd_stage}
    for c in cfgs:
        rows[c] = {}
        for s in steps:
            try:
                fn[s](a, c)
                rows[c][s] = "ok"
                if s == "stage":
                    rows[c].setdefault("verify", "ok")
            except SystemExit as e:
                rows[c][s] = "FAIL"
                summary(rows)
                raise
    summary(rows)
    return cfgs


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--work", default=os.environ.get("ANGLE_WORK"),
                    help="work dir (default: env ANGLE_WORK or <repo>/.work)")
    ap.add_argument("--env", action="append", default=[], metavar="K=V",
                    help="extra sandbox env var (e.g. vs2022_install=<path>)")
    ap.add_argument("--gn-arg", action="append", default=[], metavar="K=V",
                    help="extra gn arg appended to args.gn")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("env", help="dump sandbox environment")
    sub.add_parser("bootstrap", help="download depot_tools and run first-time init")
    sub.add_parser("fetch", help="gclient sync angle into <work>/src")
    sub.choices["fetch"].add_argument("--commit", help="ANGLE commit to check out (default: main HEAD)")
    for n in ("gen", "build", "verify", "stage", "all"):
        p = sub.add_parser(n)
        if n != "all":
            p.add_argument("cfg", nargs="?")
        p.add_argument("--cfgs", nargs="+", help="configs (default: single cfg arg, or the shipped set of 10)")
        if n == "all":
            p.add_argument("--commit", help="ANGLE commit to fetch; default main HEAD")
        p.add_argument("--regen", action="store_true", help="force gn gen before build")
    p = sub.add_parser("install", help="copy staging into include/ + lib/ of this repo and write BUILD_INFO.txt")
    p.add_argument("--cfgs", nargs="+")
    a = ap.parse_args()

    set_work(a.work or ROOT / ".work")
    for kv in a.env:
        k, _, v = kv.partition("=")
        EXTRA_ENV[k] = v
    for kv in a.gn_arg:
        k, _, v = kv.partition("=")
        EXTRA_GN.append(f"{k} = {v}")
    mk(WORK)
    if a.cmd == "env":
        cmd_env(a)
    elif a.cmd == "bootstrap":
        cmd_bootstrap(a)
    elif a.cmd == "fetch":
        cmd_fetch(a)
    elif a.cmd in ("gen", "build", "verify", "stage"):
        steps = {"gen": ["gen"], "build": ["build"], "verify": ["verify"], "stage": ["stage"]}[a.cmd]
        per_cfg(a, steps)
    elif a.cmd == "all":
        cmd_bootstrap(a)
        cmd_fetch(a)
        cfgs = per_cfg(a, ["gen", "build", "stage"])  # stage runs verify itself
        cmd_install(a, cfgs)
    elif a.cmd == "install":
        cmd_install(a, a.cfgs or DEFAULT_CFGS)


if __name__ == "__main__":
    main()
