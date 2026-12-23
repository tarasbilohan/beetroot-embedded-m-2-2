# PlatformIO extra script: `pio run -t tidy` runs clang-tidy (Homebrew LLVM) on the project's own code.
# PlatformIO's bundled clang-tidy 15 cannot parse the GCC 14 libstdc++ of current frameworks,
# so this drives a modern clang-tidy with the cross toolchain's headers and the real target.
# Rules come from the nearest .clang-tidy above each source file.
# It also rewrites compile_commands.json with these clang flags, so clangd in the editor
# parses the code exactly as this check does.
import json
import os
import re
import shlex
import subprocess

Import("env")  # noqa: F821 - injected by PlatformIO (SCons)

CLANG_TIDY = os.environ.get("CLANG_TIDY", "/opt/homebrew/opt/llvm/bin/clang-tidy")
CLANG = os.path.join(os.path.dirname(CLANG_TIDY), "clang++")

# GCC compiler name prefix -> clang target triple; ARM CPU/FPU come from -mcpu/-mfloat-abi flags
TARGETS = {
    "xtensa-": "xtensa-esp-elf",
    "riscv32-": "riscv32-unknown-elf",
    "arm-none-eabi-": "arm-none-eabi",
}

# GCC-only flags clang rejects; warning flags are dropped too, clang-tidy reports its own checks
GCC_ONLY_FLAG = re.compile(
    r"^(-mlongcalls|-mdisable-hardware-atomics|-mtext-section-literals|-mfix-esp32-psram-cache.*"
    r"|-fstrict-volatile-bitfields|-fno-tree-switch-conversion|-fno-jump-tables|-freorder-blocks"
    r"|-fuse-cxa-atexit|-fno-shrink-wrap|-fno-malloc-dce|-W.*)$"
)


def find_target(compiler):
    name = os.path.basename(compiler)

    for prefix, triple in TARGETS.items():
        if name.startswith(prefix):
            return triple

    raise RuntimeError("tidy: unknown toolchain %s, add it to TARGETS in tools/tidy.py" % name)


def gcc_system_includes(compiler, std_flag):
    # Cross GCC knows its libstdc++/newlib paths implicitly; clang has to be told
    probe = subprocess.run(
        [compiler, "-xc++", std_flag, "-E", "-v", "-"], input="", capture_output=True, text=True
    )

    includes = []
    inside = False

    for line in probe.stderr.splitlines():
        if line.startswith("#include <...>"):
            inside = True
            continue

        if line.startswith("End of search"):
            break

        if inside:
            include_dir = os.path.normpath(line.strip())

            # GCC's own builtin headers (stddef.h, arm_acle.h) must come from clang instead
            if "/lib/gcc/" not in include_dir:
                includes.append(include_dir)

    return includes


def clang_args(gcc_args, source_file, include_cache):
    compiler = gcc_args[0]
    std_flags = [arg for arg in gcc_args if arg.startswith("-std=")]
    std_flag = std_flags[-1] if std_flags else "-std=gnu++17"

    if (compiler, std_flag) not in include_cache:
        include_cache[(compiler, std_flag)] = gcc_system_includes(compiler, std_flag)

    args = []
    skip_next = False

    for arg in gcc_args[1:]:
        if skip_next:
            skip_next = False
            continue

        if arg == "-o":
            skip_next = True
            continue

        if arg in ("-c", source_file) or GCC_ONLY_FLAG.match(arg):
            continue

        args.append(arg)

    # libstdc++ before clang's builtin headers, the C library after them (#include_next order)
    for include_dir in include_cache[(compiler, std_flag)]:
        args += ["-isystem" if "/c++/" in include_dir else "-idirafter", include_dir]

    # -fgnuc-version: framework headers refuse compilers that do not look like a recent GCC
    return args + ["--target=" + find_target(compiler), "-nostdlibinc", "-fgnuc-version=14.2.0"]


def run_tidy(target, source, env):
    if not os.path.isfile(CLANG_TIDY):
        print("tidy: %s not found, run `brew install llvm` or set CLANG_TIDY" % CLANG_TIDY)
        return 1

    project_dir = env.subst("$PROJECT_DIR")
    own_dirs = tuple(os.path.join(project_dir, folder) + os.sep for folder in ("src", "lib"))

    db_path = env.subst("$COMPILATIONDB_PATH")

    with open(db_path, encoding="utf-8") as db_file:
        entries = json.load(db_file)

    include_cache = {}
    clang_entries = []
    warnings_count = 0
    parse_errors_count = 0

    for entry in entries:
        source_file = entry["file"]
        source_path = os.path.normpath(os.path.join(entry["directory"], source_file))

        if not source_path.startswith(own_dirs):
            continue

        gcc_args = entry["arguments"] if "arguments" in entry else shlex.split(entry["command"])
        args = clang_args(gcc_args, source_file, include_cache)
        command = [CLANG_TIDY, "--quiet", source_path, "--"] + args

        clang_entries.append(
            {
                "directory": entry["directory"],
                "file": source_path,
                "arguments": [CLANG] + args + ["-c", source_path],
            }
        )

        result = subprocess.run(command, cwd=entry["directory"], capture_output=True, text=True)
        output = result.stdout + result.stderr

        report = [line for line in output.splitlines() if not line.endswith("generated.")]
        if report:
            print("\n".join(report))

        warnings_count += output.count(" warning: ")
        parse_errors_count += output.count("[clang-diagnostic-error]")

    # Only own files: clangd infers headers from them, framework sources are never edited
    with open(db_path, "w", encoding="utf-8") as db_file:
        json.dump(clang_entries, db_file, indent=2)

    print("tidy: %d warning(s), %d parse error(s)" % (warnings_count, parse_errors_count))

    # Parse errors mean the code was not fully analyzed: fail loudly instead of a silent pass
    return 1 if parse_errors_count else 0


env.AddCustomTarget(  # noqa: F821
    name="tidy",
    dependencies=None,
    actions=[
        '"$PYTHONEXE" -m platformio run -t compiledb -d "$PROJECT_DIR" -e $PIOENV -s',
        run_tidy,
    ],
    title="clang-tidy",
    description="Run Homebrew clang-tidy on src/ and lib/",
)
