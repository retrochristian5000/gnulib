#!/usr/bin/env python3
"""Exercise the Darwin CPU/ABI split and the saved-stack-pointer accessor."""
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
CC = os.environ.get("CC", "cc")


def run(*args, **kwargs):
    return subprocess.check_output(args, text=True, stderr=subprocess.STDOUT,
                                   **kwargs).strip()


def stack_pointer(tmp):
    source = (ROOT / "lib/sigsegv.c").read_text()
    # Exercise the actual Darwin ARM branch, with a state that has no __sp.
    start = source.index("# elif defined __arm64__", source.index(
        "#if (defined __APPLE__ && defined __MACH__) /* macOS */"))
    end = source.index("# elif defined __powerpc__", start)
    branch = source[start:end].replace("# elif", "#if", 1) + "\n#endif\n"
    header = tmp / "mach/arm/thread_status.h"
    header.parent.mkdir(parents=True)
    file = tmp / "sp.c"
    prefix = """#include <stdint.h>
#define __arm64__ 1
typedef struct { struct { uintptr_t slot; } __ss; } context;
typedef struct { context *uc_mcontext; } ucontext_t;
"""
    header.write_text("#define arm_thread_state64_get_sp(s) ((s).slot)\n")
    file.write_text(prefix + branch + """
int main(void) {
    context c = { { 0x12345678 } };
    ucontext_t u = { &c };
    void *ucp = &u;
    return SIGSEGV_FAULT_STACKPOINTER != 0x12345678;
}
""")
    run(CC, "-Werror", "-I", str(tmp), str(file), "-o", str(tmp / "sp"))
    run(str(tmp / "sp"))
    # A legacy SDK without the accessor must still compile and read __sp.
    header.write_text("/* Legacy SDK */\n")
    file.write_text(file.read_text().replace("uintptr_t slot", "uintptr_t __sp"))
    run(CC, "-Werror", "-I", str(tmp), str(file), "-o", str(tmp / "sp"))
    run(str(tmp / "sp"))
    if platform.system() == "Darwin":
        file.write_text("#include <sys/ucontext.h>\n#include <stdint.h>\n"
                        + branch + "\nuintptr_t saved_sp(void *ucp) {\n"
                        "  return (uintptr_t) SIGSEGV_FAULT_STACKPOINTER;\n}\n")
        for arch in ("arm64", "arm64e"):
            run("xcrun", "clang", "-arch", arch, "-Werror", "-c",
                str(file), "-o", str(tmp / "sp.o"))
    print("saved SP: opaque + legacy fixtures; real SDK arm64/arm64e on macOS")


def guess(tmp):
    uname = tmp / "uname"
    uname.write_text("""#!/bin/sh
case "$1" in
  -m) echo "$WHP_TEST_MACHINE";;
  -s) echo Darwin;;
  -r) echo 24.0.0;;
  -v) echo Darwin;;
  *) exit 1;;
esac
""")
    uname.chmod(0o755)
    for machine, expected in (("arm64", "aarch64"), ("arm64e", "arm64e")):
        env = dict(os.environ, PATH=str(tmp) + os.pathsep + os.environ["PATH"],
                   WHP_TEST_MACHINE=machine)
        out = run("sh", str(ROOT / "build-aux/config.guess"), env=env)
        assert out == expected + "-apple-darwin24.0.0", out
        assert run("sh", str(ROOT / "build-aux/config.sub"), out) == out
    print("config.guess/config.sub: both Darwin triplets preserved")


def configure(tmp):
    if not shutil.which("autoconf") or not shutil.which("autoheader"):
        if os.environ.get("CI"):
            raise RuntimeError("Autoconf and autoheader required in CI")
        print("SKIP generated configure tests (Autoconf unavailable)")
        return
    for path in ("config.guess", "config.sub"):
        shutil.copy(ROOT / "build-aux" / path, tmp)
    for path in ("host-cpu-c-abi.m4", "asm-underscore.m4"):
        shutil.copy(ROOT / "m4" / path, tmp)
    (tmp / "configure.ac").write_text("""AC_INIT([whp-abi-test], [1])
AC_CONFIG_HEADERS([config.h])
AC_CONFIG_AUX_DIR([.])
AC_PROG_CC
m4_include([asm-underscore.m4])
m4_include([host-cpu-c-abi.m4])
gl_HOST_CPU_C_ABI
gl_HOST_CPU_C_ABI_32BIT
AC_MSG_NOTICE([WHP CPU=$HOST_CPU ABI=$HOST_CPU_C_ABI 32BIT=$HOST_CPU_C_ABI_32BIT])
AC_OUTPUT
""")
    run("autoconf", cwd=tmp)
    run("autoheader", cwd=tmp)
    for host, flags, abi in (
        ("aarch64-apple-darwin24", "-arch arm64", "arm64"),
        ("aarch64-apple-darwin24", "-arch arm64e", "arm64e"),
        ("arm64e-apple-darwin24", "-arch arm64e", "arm64e"),
        ("arm64e-apple-darwin24", "-arch arm64", "arm64"),
    ):
        case = tmp / ("case-" + host + "-" + flags.split()[-1])
        case.mkdir()
        if platform.system() != "Darwin":
            # Compile the actual macro with synthetic predefined target facts.
            # This validates detection logic, not a Linux ARM64e binary.
            flags = "-D__aarch64__ -D__APPLE__ -D__MACH__" + (
                " -D__arm64e__" if abi == "arm64e" else "")
        env = dict(os.environ, CC=CC, CFLAGS=flags)
        out = run(str(tmp / "configure"), "--build=x86_64-pc-linux-gnu",
                  "--host=" + host, cwd=case, env=env)
        assert "WHP CPU=arm64 ABI=" + abi + " 32BIT=no" in out, out
        # The shared ISA macro must exist even when the ABI differs.
        config = (case / "config.h").read_text()
        assert re.search(r"^#define __arm64__ 1$", config, re.M), config
        assert bool(re.search(r"^#define __arm64e__ 1$", config, re.M)) == (
            abi == "arm64e"), config
    print("generated configure: 4 CPU/ABI combinations")


with tempfile.TemporaryDirectory(prefix="whp-arm64e-") as directory:
    tmp = Path(directory)
    stack_pointer(tmp)
    guess(tmp)
    configure(tmp)
