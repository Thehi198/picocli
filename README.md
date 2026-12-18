# picocli: command line tool to manage raspberry pi pico toolchain.

picocli is a simple tool to manage creating, building, flashing, monitoring and debugging pico projects. It is a thin wrapper on existing projects including pico-sdk, cmake & ninja, openocd, and picotool. The objective is to help simplify creating and managing pico firmware without configuring a ton of different tools.   

## Install

1. Install [uv](https://docs.astral.sh/uv/getting-started/installation/)
```shell
curl -LsSf https://astral.sh/uv/install.sh | sh
```
2. Install repo as tool with `uv`

```shell
  uv tool install git+https://github.com/thehi198/pico-cli
```
3. Run `picocli doctor` to see what is missing on your device.

## Features

``` shell
  picocli doctor                     Check the toolchain, print a fix for each failure, show attached devices.
  picocli new <name>                 Create a project with the pico-sdk pinned as a submodule, then run doctor.
    --sdk-tag <tag>                  pico-sdk tag to pin (default 2.3.0).
  picocli build                      Configure on first run, then build the current project.
  picocli flash                      Build, then flash using FLASH from pico.env (auto: SWD if a probe is attached, else USB).
    --usb                            Force USB flashing with picotool.
    --swd                            Force SWD flashing with OpenOCD and a Debug Probe.
    --uf2 [PATH]                     Flash a .uf2 over USB without building (no project needed). With a folder
                                     or no PATH, fuzzy-search for .uf2 files (newest first) and pick one.
    --ser <serial>                   Select a board or probe when several are attached.
  picocli debug                      Build, start OpenOCD, and attach gdb stopped at main.
    --ser <serial>                   Select a probe when several are attached.
  picocli monitor                    Open a serial console on the board's USB serial port.
    --uart                           Use the Debug Probe's UART bridge instead.
    --wait                           Wait for the port to appear (e.g. right after flashing).
    --baud <rate>                    Baud rate (default 115200).
  picocli -h, <command> -h           Show help.
```

## `picocli new` defaults

`picocli new <name>` creates a ready-to-build RP2350 project in a new directory `./<name> ` and then runs picocli doctor inside it.

### Steps

1. Checks that <name> is a valid C/CMake identifier (letters, digits and _, not starting with a digit) and that the directory doesn’t exist yet.
2. Creates the directory and runs git init.
3. Adds pico-sdk as a git submodule at lib/pico-sdk, checks out the pinned tag, and initializes the SDK’s own submodules (tinyusb, lwIP, btstack, the CYW43 driver, mbedTLS).
4. Copies pico_sdk_import.cmake from the SDK.
5. Writes the template files.
6. Runs doctor, so the toolchain report reflects the new project.

### Files and their defaults
```text

pico.env            TARGET=<name>, PRESET=pico2-debug, SDK_TAG=PICOTOOL_TAG=2.3.0,
                    GCC_MIN=14, FLASH=auto, SWD_SPEED=5000
CMakePresets.json   one preset "pico2-debug": Ninja, PICO_BOARD=pico2,
                    PICO_PLATFORM=rp2350-arm-s, Debug build, compile_commands.json on,
                    build dir build/pico2-debug
CMakeLists.txt      one executable <name> from src/main.c, linked to pico_stdlib,
                    USB stdio on, UART stdio off, extra outputs (.uf2/.bin/.hex/.map)
src/main.c          blinks PICO_DEFAULT_LED_PIN every 500 ms and prints "tick N" over USB
.gdbinit            connect to :3333, reset, load, break at main, continue
.gitignore          build/
```
`picocli new <name> --sdk-tag <tag> ` pins a different SDK version. It sets both `SDK_TAG` and `PICOTOOL_TAG`.

USB stdio is on by default. The template assumes a plain Pico 2. 



