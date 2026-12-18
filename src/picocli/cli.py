#!/usr/bin/env python3
"""picocli: build, flash, debug and monitor RP2350 pico-sdk projects."""

from __future__ import annotations

import argparse
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

# Raspberry Pi USB IDs
VID = 0x2E8A
PID_PROBE = 0x000C  # Debug Probe (CMSIS-DAP)
PID_BOOTSEL = 0x000F  # RP2350 in BOOTSEL
PID_STDIO = 0x0009  # running SDK app with USB stdio

DEFAULTS = {
    "SDK_TAG": "2.3.0",
    "PICOTOOL_TAG": "2.3.0",
    "GCC_MIN": "14",
    "FLASH": "auto",
    "SWD_SPEED": "5000",
}
SDK_URL = "https://github.com/raspberrypi/pico-sdk.git"
IS_LINUX = sys.platform.startswith("linux")
IS_WIN = os.name == "nt"


class PicoError(Exception):
    pass


# execute process utilities


def run(cmd: list[str], **kw) -> None:
    """Runs a command with its output shown. raise if it is missing or fails."""
    try:
        r = subprocess.run(cmd, **kw)
    except FileNotFoundError:
        raise PicoError(f"{cmd[0]} not found on PATH (run: picocli doctor)")
    if r.returncode != 0:
        raise PicoError(f"{cmd[0]} exited with status {r.returncode}")


def output(cmd: list[str], **kw) -> str | None:
    """Return a command's stdout, or None if it is missing or fails."""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, **kw)
    except OSError:
        return None
    return r.stdout if r.returncode == 0 else None


def run_foreground(cmd: list[str]) -> int:
    """Run an interactive child (gdb, terminal) that allows for ctrl-c termination"""
    old = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        kw = {}
        if not IS_WIN:
            kw["preexec_fn"] = lambda: signal.signal(signal.SIGINT, signal.SIG_DFL)
        return subprocess.call(cmd, **kw)
    finally:
        signal.signal(signal.SIGINT, old)


# project config


def parse_env(path: Path) -> dict[str, str]:
    cfg = dict(DEFAULTS)
    for n, line in enumerate(path.read_text().splitlines(), 1):
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        key, sep, val = line.partition("=")
        if not sep:
            raise PicoError(f"{path}:{n}: expected KEY=VALUE")
        cfg[key.strip()] = val.strip().strip("'\"")
    return cfg


def find_root(start: Path) -> Path | None:
    for d in (start, *start.parents):
        if (d / "pico.env").is_file():
            return d
    return None


@dataclass
class Project:
    root: Path
    cfg: dict

    @property
    def preset(self) -> str:
        return self.cfg["PRESET"]

    @property
    def build_dir(self) -> Path:
        return self.root / "build" / self.preset

    @property
    def elf(self) -> Path:
        return self.build_dir / f"{self.cfg['TARGET']}.elf"

    @property
    def uf2(self) -> Path:
        return self.build_dir / f"{self.cfg['TARGET']}.uf2"


def load_project() -> Project:
    root = find_root(Path.cwd())
    if root is None:
        raise PicoError("no pico.env in this directory or any parent")
    cfg = parse_env(root / "pico.env")
    for key in ("TARGET", "PRESET"):
        if not cfg.get(key):
            raise PicoError(f"pico.env must set {key}")
    os.chdir(root)
    return Project(root, cfg)


# device detection


@dataclass
class Port:
    device: str
    serial: str | None


def serial_ports(pid: int) -> list[Port]:
    """Get serial ports for raspi devices with assigned ID"""
    try:
        from serial.tools import list_ports
    except ImportError:
        raise PicoError("pyserial is not installed (pip install pyserial)")
    seen, found = set(), []
    for p in list_ports.comports():
        if p.vid == VID and p.pid == pid:
            key = p.serial_number or p.device
            if key not in seen:
                seen.add(key)
                found.append(Port(p.device, p.serial_number))
    return found


def bootsel_count() -> int:
    """Get Boards in BOOTSEL"""
    if IS_LINUX:
        n = 0
        for d in Path("/sys/bus/usb/devices").iterdir():
            try:
                vid = (d / "idVendor").read_text().strip()
                pid = (d / "idProduct").read_text().strip()
            except OSError:
                continue
            if vid == f"{VID:04x}" and pid == f"{PID_BOOTSEL:04x}":
                n += 1
        return n
    return 1 if output(["picotool", "info"]) is not None else 0


def pick_probe(ser: str | None) -> None:
    probes = serial_ports(PID_PROBE)
    if not probes:
        raise PicoError("no Debug Probe found; plug it in or use --usb")
    if ser is None and len(probes) > 1:
        sers = ", ".join(p.serial or "?" for p in probes)
        raise PicoError(f"more than one probe ({sers}); pass --ser")


#  build


def build(p: Project) -> None:
    if not (p.build_dir / "CMakeCache.txt").is_file():
        run(["cmake", "--preset", p.preset])
    run(["cmake", "--build", "--preset", p.preset])
    if not p.elf.is_file():
        raise PicoError(
            f"build finished but {p.elf} not found; check TARGET in pico.env"
        )


def cmd_build(args) -> None:
    build(load_project())


# flash


def openocd_cmd(p: Project, ser: str | None) -> list[str]:
    cmd = ["openocd", "-f", "interface/cmsis-dap.cfg"]
    if ser:
        cmd += ["-c", f"adapter serial {ser}"]
    return cmd + [
        "-f",
        "target/rp2350.cfg",
        "-c",
        f"adapter speed {p.cfg['SWD_SPEED']}",
    ]


def flash_swd(p: Project, ser: str | None) -> None:
    pick_probe(ser)
    elf = p.elf.as_posix()  # Tcl treats backslashes as escapes, braces protect spaces
    run(openocd_cmd(p, ser) + ["-c", f"program {{{elf}}} verify reset exit"])


def flash_usb(uf2: Path, ser: str | None) -> None:
    n_boot = bootsel_count()
    n_run = len(serial_ports(PID_STDIO))
    if n_boot + n_run == 0:
        raise PicoError("no board on USB. Hold BOOTSEL and plug in, or use --swd")
    if ser is None and n_boot + n_run > 1:
        raise PicoError(
            "more than one board on USB; pass --ser (list them: picotool info -a)"
        )
    print(f"flashing {uf2}", file=sys.stderr)
    cmd = ["picotool", "load", "-x", str(uf2)]
    if n_boot == 0:
        cmd.append("-f")
    if ser:
        cmd += ["--ser", ser]
    run(cmd)


def find_uf2(root: Path) -> list[Path]:
    """.uf2 files under root, newest first, skipping lib/ (pico-sdk) and hidden dirs."""
    found = []
    for d, dirs, names in root.walk():
        dirs[:] = [x for x in dirs if x != "lib" and not x.startswith(".")]
        found += [d / n for n in names if n.endswith(".uf2")]
    return sorted(found, key=lambda f: f.stat().st_mtime, reverse=True)


def resolve_uf2(arg: str) -> Path:
    """A file is used as is; a folder (default: project root, else cwd) is searched with fzf."""
    path = Path(arg) if arg else (find_root(Path.cwd()) or Path.cwd())
    if path.is_file():
        return path
    if not path.is_dir():
        raise PicoError(f"{path} not found")
    files = find_uf2(path)
    if not files:
        raise PicoError(f"no .uf2 files under {path}")
    from iterfzf import iterfzf

    pick = iterfzf(
        (str(f.relative_to(path)) for f in files),
        prompt="uf2> ",
        __extra__=["--height=40%", "--reverse", "--select-1"],
    )
    if pick is None:
        raise PicoError("no .uf2 selected")
    return path / pick


def cmd_flash(args) -> None:
    if args.uf2 is not None:
        return flash_usb(resolve_uf2(args.uf2), args.ser)
    p = load_project()
    mode = args.mode or p.cfg["FLASH"]
    build(p)
    if mode == "auto":
        mode = "swd" if serial_ports(PID_PROBE) else "usb"
    if mode == "swd":
        flash_swd(p, args.ser)
    elif mode == "usb":
        flash_usb(p.uf2, args.ser)
    else:
        raise PicoError(f"FLASH must be usb, swd or auto (got {mode!r})")


# debug


def find_gdb() -> str:
    for name in ("gdb-multiarch", "arm-none-eabi-gdb", "gdb"):
        if shutil.which(name):
            return name
    raise PicoError("no gdb found (install gdb-multiarch or arm-none-eabi-gdb)")


def wait_for_gdb_server(
    proc: subprocess.Popen, log: Path, timeout: float = 5.0
) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if "Listening on port 3333" in log.read_text(errors="replace"):
            return True
        if proc.poll() is not None:
            return False
        time.sleep(0.1)
    return False


def cmd_debug(args) -> int:
    p = load_project()
    build(p)
    pick_probe(args.ser)
    gdb = find_gdb()

    fd, log_name = tempfile.mkstemp(prefix="pico-openocd-", suffix=".log")
    os.close(fd)
    log = Path(log_name)
    # Own process group, so Ctrl-C in gdb does not kill openocd.
    kw = (
        {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
        if IS_WIN
        else {"start_new_session": True}
    )
    try:
        with log.open("wb") as w:
            oc = subprocess.Popen(
                openocd_cmd(p, args.ser), stdout=w, stderr=subprocess.STDOUT, **kw
            )
    except FileNotFoundError:
        log.unlink(missing_ok=True)
        raise PicoError("openocd not found on PATH (run: picocli doctor)")
    try:
        if not wait_for_gdb_server(oc, log):
            sys.stderr.write(log.read_text(errors="replace"))
            raise PicoError("openocd did not start a gdb server")
        return run_foreground([gdb, "-q", "-x", ".gdbinit", str(p.elf)])
    finally:
        oc.terminate()
        try:
            oc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            oc.kill()
        log.unlink(missing_ok=True)


# monitor


def cmd_monitor(args) -> int:
    pid = PID_PROBE if args.uart else PID_STDIO
    what = "Debug Probe UART" if args.uart else "board USB serial"
    while True:
        ports = serial_ports(pid)
        if ports or not args.wait:
            break
        time.sleep(0.2)
    if not ports:
        raise PicoError(f"no {what} port found (use --wait to wait for it)")
    if len(ports) > 1:
        raise PicoError(f"several {what} ports: " + ", ".join(p.device for p in ports))
        print(f"{what} on {ports[0].device}; Ctrl-X to quit", file=sys.stderr)

    return run_foreground(
        [
            sys.executable,
            "-m",
            "serial.tools.miniterm",
            "--exit-char",
            "24",
            ports[0].device,
            args.baud,
        ]
    )


# doctor


def pkg_hint(apt: str, dnf: str, pacman: str, brew: str, other: str) -> str:
    for tool, hint in (
        ("apt-get", f"sudo apt install {apt}"),
        ("dnf", f"sudo dnf install {dnf}"),
        ("pacman", f"sudo pacman -S {pacman}"),
        ("brew", f"brew install {brew}"),
    ):
        if shutil.which(tool):
            return hint
    return other


def gcc_ok(cfg) -> bool:
    v = output(["arm-none-eabi-gcc", "-dumpversion"])
    try:
        return v is not None and int(v.strip().split(".")[0]) >= int(cfg["GCC_MIN"])
    except ValueError:
        return False


def _ver(s: str) -> tuple[int, ...] | None:
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", s)
    return tuple(int(x) for x in m.groups()) if m else None


def picotool_ok(cfg) -> bool:
    have = _ver(output(["picotool", "version"]) or "")
    want = _ver(cfg["PICOTOOL_TAG"])
    return have is not None and want is not None and have >= want


def udev_ok(cfg) -> bool:
    return any(
        Path(d, "60-picotool.rules").is_file()
        for d in ("/etc/udev/rules.d", "/lib/udev/rules.d", "/usr/lib/udev/rules.d")
    )


def openocd_ok(cfg) -> bool:
    return (
        output(["openocd", "-c", "find target/rp2350.cfg", "-c", "shutdown"])
        is not None
    )


def sdk_tag_ok(cfg) -> bool:
    v = output(["git", "-C", "lib/pico-sdk", "describe", "--tags", "--exact-match"])
    return v is not None and v.strip() == cfg["SDK_TAG"]


def sdk_subs_ok(cfg) -> bool:
    v = output(["git", "-C", "lib/pico-sdk", "submodule", "status"])
    return v is not None and not any(line.startswith("-") for line in v.splitlines())


def pyserial_ok(cfg) -> bool:
    try:
        import serial.tools.list_ports  # noqa: F401

        return True
    except ImportError:
        return False


def cmd_doctor(args) -> int:
    root = find_root(Path.cwd())
    cfg = parse_env(root / "pico.env") if root else dict(DEFAULTS)
    if root:
        os.chdir(root)

    checks = [
        (
            f"arm-none-eabi-gcc >= {cfg['GCC_MIN']}",
            gcc_ok,
            pkg_hint(
                "gcc-arm-none-eabi libnewlib-arm-none-eabi",
                "arm-none-eabi-gcc-cs arm-none-eabi-newlib",
                "arm-none-eabi-gcc arm-none-eabi-newlib",
                "--cask gcc-arm-embedded",
                "install Arm GNU Toolchain from developer.arm.com",
            )
            + f"  (or Arm GNU Toolchain {cfg['GCC_MIN']}.x if the package is older)",
        ),
        (
            "cmake",
            lambda c: bool(shutil.which("cmake")),
            pkg_hint("cmake", "cmake", "cmake", "cmake", "install CMake >= 3.25"),
        ),
        (
            "ninja",
            lambda c: bool(shutil.which("ninja")),
            pkg_hint("ninja-build", "ninja-build", "ninja", "ninja", "install Ninja"),
        ),
        (
            f"picotool >= {cfg['PICOTOOL_TAG']}",
            picotool_ok,
            f"build github.com/raspberrypi/picotool at {cfg['PICOTOOL_TAG']}, install it, "
            "and set picotool_DIR if not installed to a default prefix",
        ),
        (
            "openocd with RP2350 support",
            openocd_ok,
            "build github.com/raspberrypi/openocd",
        ),
        ("pyserial", pyserial_ok, f"{sys.executable} -m pip install pyserial"),
    ]
    if IS_LINUX:
        checks.append(
            (
                "picotool udev rule",
                udev_ok,
                "sudo cp <picotool>/udev/60-picotool.rules /etc/udev/rules.d/ "
                "&& sudo udevadm control --reload",
            )
        )
    if root:
        checks += [
            (
                f"pico-sdk at {cfg['SDK_TAG']}",
                sdk_tag_ok,
                f"git -C lib/pico-sdk checkout {cfg['SDK_TAG']}",
            ),
            (
                "pico-sdk submodules",
                sdk_subs_ok,
                "git -C lib/pico-sdk submodule update --init",
            ),
        ]

    fails = 0
    for label, fn, fix in checks:
        if fn(cfg):
            print(f"ok    {label}")
        else:
            print(f"FAIL  {label}\n      fix: {fix}")
            fails += 1

    if not os.environ.get("picotool_DIR"):
        print(
            "note  picotool_DIR unset; the SDK will search default prefixes, "
            "then download its own picotool"
        )
    if pyserial_ok(cfg):
        print(
            f"usb   probe={len(serial_ports(PID_PROBE))} "
            f"bootsel={bootsel_count()} running={len(serial_ports(PID_STDIO))}"
        )
    return 1 if fails else 0


#  new

TEMPLATES = {
    "pico.env": """\
TARGET=@NAME@
PRESET=pico2-debug
SDK_TAG=@SDK_TAG@
PICOTOOL_TAG=@SDK_TAG@
GCC_MIN=14
FLASH=auto        # usb | swd | auto
SWD_SPEED=5000    # kHz
""",
    "CMakePresets.json": """\
{
  "version": 6,
  "configurePresets": [{
    "name": "pico2-debug",
    "generator": "Ninja",
    "binaryDir": "${sourceDir}/build/${presetName}",
    "cacheVariables": { "CMAKE_BUILD_TYPE": "Debug" }
  }],
  "buildPresets": [{ "name": "pico2-debug", "configurePreset": "pico2-debug" }]
}
""",
    "CMakeLists.txt": """\
cmake_minimum_required(VERSION 3.13)
set(CMAKE_EXPORT_COMPILE_COMMANDS ON)

# == DO NOT EDIT THE FOLLOWING LINES for the Raspberry Pi Pico VS Code Extension to work ==
if(WIN32)
    set(USERHOME $ENV{USERPROFILE})
else()
    set(USERHOME $ENV{HOME})
endif()
set(sdkVersion @SDK_TAG@)
set(toolchainVersion 15_2_Rel1)
set(picotoolVersion @SDK_TAG@)
set(picoVscode ${USERHOME}/.pico-sdk/cmake/pico-vscode.cmake)
if (EXISTS ${picoVscode})
    include(${picoVscode})
endif()
# ====================================================================================
# build against the pinned submodule, not the extension's copy of the SDK
set(PICO_SDK_PATH ${CMAKE_CURRENT_LIST_DIR}/lib/pico-sdk)
set(PICO_BOARD pico2 CACHE STRING "Board type")

include(pico_sdk_import.cmake)
project(@NAME@ C CXX ASM)
set(CMAKE_C_STANDARD 11)
pico_sdk_init()

add_executable(@NAME@ src/main.c)
target_link_libraries(@NAME@ pico_stdlib)
pico_enable_stdio_usb(@NAME@ 1)
pico_enable_stdio_uart(@NAME@ 0)
pico_add_extra_outputs(@NAME@)
""",
    "src/main.c": """\
#include <stdio.h>
#include "pico/stdlib.h"

int main(void) {
    stdio_init_all();
    gpio_init(PICO_DEFAULT_LED_PIN);
    gpio_set_dir(PICO_DEFAULT_LED_PIN, GPIO_OUT);
    for (int i = 0;; i++) {
        gpio_put(PICO_DEFAULT_LED_PIN, i & 1);
        printf("tick %d\\n", i);
        sleep_ms(500);
    }
}
""",
    ".gdbinit": """\
target extended-remote :3333
monitor reset init
load
break main
continue
""",
    ".clangd": "CompileFlags:\n  CompilationDatabase: build/pico2-debug\n",
    ".ignore": "lib/\n",
    # Raspberry Pi Pico VS Code extension: builds into build/, tools come from ~/.pico-sdk
    ".vscode/extensions.json": '{ "recommendations": ["raspberry-pi.raspberry-pi-pico"] }\n',
    ".vscode/settings.json": """\
{
  "raspberry-pi-pico.cmakePath": "${HOME}/.pico-sdk/cmake/v4.3.4/bin/cmake",
  "raspberry-pi-pico.ninjaPath": "${HOME}/.pico-sdk/ninja/v1.13.2/ninja",
  "C_Cpp.default.compileCommands": "${workspaceFolder}/build/compile_commands.json"
}
""",
    ".vscode/tasks.json": """\
{
  "version": "2.0.0",
  "tasks": [
    {
      "label": "Compile Project",
      "type": "process",
      "command": "${userHome}/.pico-sdk/ninja/v1.13.2/ninja",
      "windows": { "command": "${userHome}/.pico-sdk/ninja/v1.13.2/ninja.exe" },
      "args": ["-C", "${workspaceFolder}/build"],
      "group": "build",
      "problemMatcher": "$gcc"
    },
    {
      "label": "Run Project",
      "type": "process",
      "command": "${command:raspberry-pi-pico.getPicotoolPath}",
      "args": ["load", "${command:raspberry-pi-pico.launchTargetPath}", "-fx"],
      "problemMatcher": []
    }
  ]
}
""",
    ".vscode/launch.json": """\
{
  "version": "0.2.0",
  "configurations": [{
    "name": "Pico Debug (Cortex-Debug)",
    "type": "cortex-debug",
    "request": "launch",
    "servertype": "openocd",
    "serverpath": "${command:raspberry-pi-pico.getOpenOCDRoot}/openocd",
    "windows": { "serverpath": "${command:raspberry-pi-pico.getOpenOCDRoot}/openocd.exe" },
    "searchDir": ["${command:raspberry-pi-pico.getOpenOCDRoot}/scripts"],
    "configFiles": ["interface/cmsis-dap.cfg", "target/${command:raspberry-pi-pico.getTarget}.cfg"],
    "openOCDLaunchCommands": ["adapter speed 5000"],
    "executable": "${command:raspberry-pi-pico.launchTargetPath}",
    "gdbPath": "${command:raspberry-pi-pico.getGDBPath}",
    "device": "${command:raspberry-pi-pico.getChipUppercase}",
    "svdFile": "${workspaceFolder}/lib/pico-sdk/src/${command:raspberry-pi-pico.getChip}/hardware_regs/${command:raspberry-pi-pico.getChipUppercase}.svd",
    "runToEntryPoint": "main"
  }]
}
""",
    ".gitignore": "build/\n",
}


def step(i: int, n: int, msg: str) -> None:
    print(f"[{i}/{n}] {msg}", file=sys.stderr, flush=True)


def cmd_new(args) -> int:
    name = args.name
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
        raise PicoError("name must be a valid CMake/C identifier (letters, digits, _)")
    dest = Path(name)
    if dest.exists():
        raise PicoError(f"{dest} already exists")
    tag = args.sdk_tag or DEFAULTS["SDK_TAG"]
    n = 6

    step(1, n, f"creating {dest}/")
    (dest / "src").mkdir(parents=True)
    run(["git", "init", "-q"], cwd=dest)

    step(2, n, "cloning pico-sdk")
    run(["git", "submodule", "add", "--progress", SDK_URL, "lib/pico-sdk"], cwd=dest)

    step(3, n, f"checking out pico-sdk {tag}")
    run(["git", "-C", "lib/pico-sdk", "checkout", "-q", tag], cwd=dest)

    step(
        4,
        n,
        "fetching SDK submodules (tinyusb, lwip, btstack, cyw43-driver, mbedtls); this is the slow part",
    )
    run(
        ["git", "-C", "lib/pico-sdk", "submodule", "update", "--init", "--progress"],
        cwd=dest,
    )

    step(5, n, "writing template files")
    shutil.copy(dest / "lib/pico-sdk/external/pico_sdk_import.cmake", dest)
    for rel, body in TEMPLATES.items():
        (dest / rel).parent.mkdir(exist_ok=True)
        (dest / rel).write_text(body.replace("@NAME@", name).replace("@SDK_TAG@", tag))

    step(6, n, "checking toolchain")
    os.chdir(dest)
    cmd_doctor(args)
    print(f"\ndone: cd {dest} && picocli build", file=sys.stderr)
    return 0


# CLI


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="picocli",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""\
examples:
  picocli new blink              create a project with a pinned SDK
  picocli flash                  build, then flash over SWD if a probe is attached, else USB
  picocli flash --usb            force USB (picotool)
  picocli flash --uf2 fw.uf2     flash a .uf2 over USB without building
  picocli flash --uf2            search for a .uf2 and pick one
  picocli flash && picocli monitor --wait
  picocli doctor                 check the toolchain

run 'picocli <command> -h' for command options""",
    )
    sub = ap.add_subparsers(dest="cmd", metavar="command")

    sub.add_parser(
        "doctor", help="check the toolchain and show attached devices"
    ).set_defaults(fn=cmd_doctor)

    n = sub.add_parser("new", help="create a project with a pinned SDK")
    n.add_argument("name", help="project and CMake target name")
    n.add_argument(
        "--sdk-tag", help=f"pico-sdk tag to pin (default {DEFAULTS['SDK_TAG']})"
    )
    n.set_defaults(fn=cmd_new)

    sub.add_parser("build", help="configure if needed, then build").set_defaults(
        fn=cmd_build
    )

    f = sub.add_parser("flash", help="build and flash (method from FLASH in pico.env)")
    g = f.add_mutually_exclusive_group()
    g.add_argument(
        "--usb",
        dest="mode",
        action="store_const",
        const="usb",
        help="flash over USB with picotool",
    )
    g.add_argument(
        "--swd",
        dest="mode",
        action="store_const",
        const="swd",
        help="flash over SWD with openocd and a Debug Probe",
    )
    g.add_argument(
        "--uf2",
        nargs="?",
        const="",
        metavar="PATH",
        help="flash a .uf2 over USB without building; a folder or no PATH opens a search",
    )
    f.add_argument(
        "--ser", help="serial number of the board or probe, if several are attached"
    )
    f.set_defaults(fn=cmd_flash)

    d = sub.add_parser("debug", help="build, start openocd, attach gdb")
    d.add_argument("--ser", help="serial number of the probe, if several are attached")
    d.set_defaults(fn=cmd_debug)

    m = sub.add_parser("monitor", help="serial console")
    m.add_argument("--uart", action="store_true", help="use the probe's UART bridge")
    m.add_argument("--wait", action="store_true", help="wait for the port to appear")
    m.add_argument("--baud", default="115200", help="baud rate (default 115200)")
    m.set_defaults(fn=cmd_monitor)

    args = ap.parse_args(argv)
    if args.cmd is None:
        ap.print_help()
        return 0
    try:
        return args.fn(args) or 0
    except PicoError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
