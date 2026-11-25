#
# Copyright (c) 2017 Alex Richardson
# All rights reserved.
#
# This software was developed by SRI International and the University of
# Cambridge Computer Laboratory under DARPA/AFRL contract FA8750-10-C-0237
# ("CTSRD"), as part of the DARPA CRASH research programme.
#
# Redistribution and use in source and binary forms, with or without
# modification, are permitted provided that the following conditions
# are met:
# 1. Redistributions of source code must retain the above copyright
#    notice, this list of conditions and the following disclaimer.
# 2. Redistributions in binary form must reproduce the above copyright
#    notice, this list of conditions and the following disclaimer in the
#    documentation and/or other materials provided with the distribution.
#
# THIS SOFTWARE IS PROVIDED BY THE AUTHOR AND CONTRIBUTORS ``AS IS'' AND
# ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
# IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE
# ARE DISCLAIMED.  IN NO EVENT SHALL THE AUTHOR OR CONTRIBUTORS BE LIABLE
# FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL
# DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS
# OR SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION)
# HOWEVER CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT
# LIABILITY, OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY
# OUT OF THE USE OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF
# SUCH DAMAGE.
#
import argparse
import collections
import getpass
import grp
import inspect
import os
import re
import shutil
import sys
import typing
from abc import ABCMeta
from enum import Enum
from functools import cached_property
from pathlib import Path
from types import MappingProxyType
from typing import Optional

from .computed_default_value import ComputedDefaultValue
from .config_loader_base import (
    BoolConfigOption,
    ConfigGroup,
    ConfigLoaderBase,
    ConfigOptionBase,
    ConfigOptionDescriptor,
    EnumConfigOption,
    IntConfigOption,
    ListConfigOption,
    OptionalIntConfigOption,
    OptionalPathConfigOption,
    OptionalStringConfigOption,
    PathConfigOption,
    StringConfigOption,
    collect_config_options,
)
from ..processutils import get_compiler_info, latest_system_clang_tool, run_command
from ..utils import (
    ConfigBase,
    have_working_internet_connection,
    status_update,
    warning_message,
)


class BuildType(Enum):
    DEFAULT = "Default"
    DEBUG = "Debug"
    RELEASE = "Release"
    RELWITHDEBINFO = "RelWithDebInfo"
    MINSIZEREL = "MinSizeRel"
    MINSIZERELWITHDEBINFO = "MinSizeRelWithDebInfo"

    def should_include_debug_info(self):
        return self in (BuildType.DEBUG, BuildType.RELWITHDEBINFO, BuildType.MINSIZERELWITHDEBINFO)

    def is_release(self):
        return self in (BuildType.RELEASE, BuildType.RELWITHDEBINFO)

    def is_debug(self):
        return self is BuildType.DEBUG

    def to_meson_args(self) -> dict:
        if self is BuildType.DEFAULT:
            return dict()  # Note: Meson default value is debug
        if self is BuildType.DEBUG:
            return {"buildtype": "debug"}  # -O0 -g
        elif self is BuildType.RELEASE:
            return {"buildtype": "release"}  # -O3 no debug
        elif self is BuildType.RELWITHDEBINFO:
            return {"buildtype": "debugoptimized"}  # -O2 -g
        elif self is BuildType.MINSIZEREL:
            return {"buildtype": "debugoptimized"}  # -Os no debug
        elif self is BuildType.MINSIZERELWITHDEBINFO:
            return {"buildtype": "custom", "optimization": "s", "debug": True}  # -Os -g
        else:
            raise NotImplementedError()


supported_build_type_strings: "list[str]" = [str(t.value) for t in BuildType]


class Linkage(Enum):
    DEFAULT = "default"
    STATIC = "static"
    DYNAMIC = "dynamic"


class MipsFloatAbi(Enum):
    SOFT = ("mips64", "-msoft-float")
    HARD = ("mips64hf", "-mhard-float")

    def freebsd_target_arch(self) -> str:
        return self.value[0]

    def clang_float_flag(self) -> str:
        return self.value[1]


class AArch64FloatSimdOptions(Enum):
    DEFAULT = ("", "")
    NOSIMD = ("-nosimd", "+nosimd")
    SOFT = ("-softfp", "+nofp+nosimd")
    SOFT_SIMD = ("-softfp-with-simd", "+nofp")  # TODO: does it make sense to have this?

    def config_suffix(self) -> str:
        return self.value[0]

    def clang_march_flag(self) -> str:
        return self.value[1]


class RiscvCheriISA(Enum):
    V9 = "v9"
    EXPERIMENTAL_STD093 = "experimental-std093"
    RVY = "rvy"


class RiscvFloatAbi(Enum):
    SOFT = "soft"
    HARD = "hard"


def _default_arm_none_eabi_prefix(c: "CheriConfig", _) -> str:
    # see if the local install exists:
    default_path = c.output_root / c.local_arm_none_eabi_toolchain_relpath
    if (default_path / "bin/arm-none-eabi-gcc").exists():
        return str(default_path / "bin/arm-none-eabi-")
    elif Path("/Applications/ARM/bin/arm-none-eabi-gcc").exists():
        return "/Applications/ARM/bin/arm-none-eabi-"
    else:
        in_path = shutil.which("arm-none-eabi-gcc")
        if in_path is not None:
            return str(Path(in_path).parent / "arm-none-eabi-")
        # Otherwise suggest the non-existent local installation
        return str(default_path / "bin/arm-none-eabi-")


class CheribuildActionEnum(Enum):
    option_name: str
    help_message: str
    altname: Optional[str]
    actions: "list[typing.Any]"


class AppendConstListAction(argparse.Action):
    def __init__(self, option_strings, dest: str, *, const: list, **kwargs):
        super().__init__(option_strings, dest, nargs=0, **kwargs)
        self.const = const

    def __call__(self, parser, namespace, values, option_string=None):
        items = getattr(namespace, self.dest, None)
        items = [] if items is None else items[:]  # Make a copy
        items.extend(self.const)
        setattr(namespace, self.dest, items)


def _latest_system_clang_tool_or_invalid(config: ConfigBase, basename: str, fallback_basename: str) -> Path:
    result = latest_system_clang_tool(config, basename, fallback_basename)
    return result if result is not None else Path("/could/not/find/valid", basename)


def _default_lld_path(config: "CheriConfig", _) -> Path:
    # Try to find matching ld.lld for the host compiler:
    is_clang = False
    is_apple_clang = False
    try:
        compiler_info = get_compiler_info(config.clang_path, config=config)
        is_clang = compiler_info.is_clang
        is_apple_clang = compiler_info.is_apple_clang
        if is_clang and not is_apple_clang:
            lld = compiler_info.get_matching_binutil("ld.lld")
            if lld is not None and lld.exists():
                return lld
    except Exception:
        pass
    # Fallback: for non-Apple Clang we still prefer ld.lld, otherwise we default to ld.
    if is_clang and not is_apple_clang:
        in_path = shutil.which("ld.lld") or shutil.which("ld")
        fallback_name = "ld.lld"
    else:
        in_path = shutil.which("ld")
        fallback_name = "ld"
    return Path(in_path) if in_path else Path("/could/not/find/" + fallback_name)


class CheriConfig(ConfigBase, metaclass=ABCMeta):
    _local_config_options: "typing.ClassVar[typing.Mapping[str, ConfigOptionDescriptor]]" = MappingProxyType({})

    # These properties need to be set in the derived class
    output_root: PathConfigOption
    source_root: PathConfigOption
    build_root: PathConfigOption
    # Path to kernel/disk images (this is the same as output_root by default but different in Jenkins)
    cheribsd_image_root: Path
    cheri_sdk_dir: Path
    morello_sdk_dir: PathConfigOption
    rvy_sdk_dir: PathConfigOption
    cheri_alliance_sdk_dir: PathConfigOption
    other_tools_dir: Path
    sysroot_output_root: PathConfigOption
    quiet: BoolConfigOption
    verbose: BoolConfigOption
    clean: BoolConfigOption
    force: BoolConfigOption
    write_logfile: BoolConfigOption
    skip_update: BoolConfigOption
    skip_clone: bool
    confirm_clone: BoolConfigOption
    skip_configure: BoolConfigOption
    force_configure: BoolConfigOption
    force_update: BoolConfigOption
    presume_connectivity: BoolConfigOption
    include_dependencies: BoolConfigOption
    make_without_nice: BoolConfigOption
    make_jobs: IntConfigOption
    loader: "ConfigLoaderBase[typing.Self]"
    action: "ListConfigOption[typing.Any]"
    # Defaulted here so subclasses without CLI options for these (e.g. JenkinsConfig, MockConfig) inherit them
    if typing.TYPE_CHECKING:
        include_toolchain_dependencies: BoolConfigOption
        enable_hybrid_targets: BoolConfigOption
        copy_compilation_db_to_source_dir: BoolConfigOption
        generate_cmakelists: BoolConfigOption
        start_with: OptionalStringConfigOption
        start_after: OptionalStringConfigOption
        enable_hybrid_for_purecap_rootfs_targets: BoolConfigOption
    else:
        include_toolchain_dependencies = True
        enable_hybrid_targets = False
        copy_compilation_db_to_source_dir = False
        generate_cmakelists = False
        start_with = None
        start_after = None
        enable_hybrid_for_purecap_rootfs_targets = False

    pretend = BoolConfigOption(
        "pretend", shortname="p", cli_only=True, help="Only print the commands instead of running them"
    )
    print_targets_only = BoolConfigOption(
        "print-targets-only",
        help_hidden=False,
        cli_only=True,
        group=ConfigGroup.ACTION,
        help="Don't run the build but instead only print the targets that would be executed",
    )

    clang_path = PathConfigOption(
        "clang-path",
        shortname="-cc-path",
        default=lambda c, _: _latest_system_clang_tool_or_invalid(c, "clang", "cc"),
        group=ConfigGroup.PATH,
        help="The C compiler to use for host binaries (must be compatible with Clang >= 3.7)",
    )
    clang_plusplus_path = PathConfigOption(
        "clang++-path",
        shortname="-c++-path",
        default=lambda c, _: _latest_system_clang_tool_or_invalid(c, "clang++", "c++"),
        group=ConfigGroup.PATH,
        help="The C++ compiler to use for host binaries (must be compatible with Clang >= 3.7)",
    )
    clang_cpp_path = PathConfigOption(
        "clang-cpp-path",
        shortname="-cpp-path",
        default=lambda c, _: _latest_system_clang_tool_or_invalid(c, "clang-cpp", "cpp"),
        group=ConfigGroup.PATH,
        help="The C preprocessor to use for host binaries (must be compatible with Clang >= 3.7)",
    )
    lld_path = PathConfigOption(
        "lld-path",
        shortname="-ld-path",
        default=ComputedDefaultValue(_default_lld_path, as_string="matching lld or ld"),
        group=ConfigGroup.PATH,
        help="The linker to use for host binaries (must be compatible with LLD >= 3.7)",
    )

    pass_dash_k_to_make = BoolConfigOption(
        "pass-k-to-make",
        shortname="k",
        cli_only=True,
        help="Pass the -k flag to make to continue after the first error",
    )
    with_libstatcounters = BoolConfigOption(
        "with-libstatcounters",
        group=ConfigGroup.CROSS_COMPILE,
        help="Link cross compiled CHERI project with libstatcounters.",
    )
    skip_world = BoolConfigOption(
        "skip-world",
        shortname="-skip-buildworld",
        group=ConfigGroup.FREEBSD,
        help="Skip the buildworld-related steps when building FreeBSD or CheriBSD",
    )
    skip_kernel = BoolConfigOption(
        "skip-kernel",
        shortname="-skip-buildkernel",
        group=ConfigGroup.FREEBSD,
        help="Skip the buildkernel step when building FreeBSD or CheriBSD",
    )
    freebsd_kernconf = OptionalStringConfigOption(
        "kernel-config",
        shortname="-kernconf",
        group=ConfigGroup.FREEBSD,
        help_hidden=True,
        cli_only=True,
        help="Override the default FreeBSD/CheriBSD kernel config.",
    )
    freebsd_subdir = ListConfigOption(
        "freebsd-subdir",
        shortname="-subdir",
        group=ConfigGroup.FREEBSD,
        element_type=str,
        metavar="SUBDIRS",
        cli_only=True,
        help="Only build subdirs SUBDIRS of FreeBSD/CheriBSD instead of the full tree. Useful for quickly "
        "rebuilding individual programs/libraries. If more than one dir is passed they will be processed in "
        "order. Note: This will break if not all dependencies have been built.",
    )
    freebsd_host_tools_only = BoolConfigOption(
        "freebsd-host-tools-only",
        help_hidden=True,
        cli_only=True,
        group=ConfigGroup.FREEBSD,
        help="Stop the FreeBSD/CheriBSD build after the host tools have been built",
    )

    buildenv = BoolConfigOption(
        "buildenv",
        cli_only=True,
        group=ConfigGroup.FREEBSD,
        help="Open a shell with the right environment for building the project. Currently only works for "
        "FreeBSD/CheriBSD",
    )
    libcompat_buildenv = BoolConfigOption(
        "libcompat-buildenv",
        shortname="-libcheri-buildenv",
        cli_only=True,
        group=ConfigGroup.FREEBSD,
        help="Open a shell with the right environment for building compat libraries.",
    )

    cheri_cap_table_abi = OptionalStringConfigOption(
        "cap-table-abi",
        help_hidden=True,
        choices=("pcrel", "plt", "fn-desc"),
        help="The ABI to use for cap-table mode",
    )
    cross_target_suffix = StringConfigOption(
        "cross-target-suffix",
        help_hidden=True,
        default="",
        help="Add a suffix to the cross build and install directories.",
    )
    allow_running_as_root = BoolConfigOption(
        "allow-running-as-root",
        help_hidden=True,
        default=False,
        help="Allow running cheribuild as root (not recommended!)",
    )
    # Attributes for code completion:
    debug_output = BoolConfigOption("debug-output", shortname="vv", cli_only=True, help="Extremely verbose output")
    mips_float_abi = EnumConfigOption(
        "mips-float-abi",
        default=MipsFloatAbi.SOFT,
        kind=MipsFloatAbi,
        group=ConfigGroup.CROSS_COMPILE,
        help="Whether to use soft or hard float ABIs when targeting MIPS",
    )
    riscv_float_abi = EnumConfigOption(
        "riscv-float-abi",
        default=RiscvFloatAbi.HARD,
        kind=RiscvFloatAbi,
        group=ConfigGroup.CROSS_COMPILE,
        help="Whether to use soft or hard float ABIs when targeting RISC-V",
    )
    aarch64_fp_and_simd_options = EnumConfigOption(
        "aarch64-fp-and-simd-options",
        default=AArch64FloatSimdOptions.DEFAULT,
        kind=AArch64FloatSimdOptions,
        group=ConfigGroup.CROSS_COMPILE,
        help="The floating point/SIMD mode to use for building AArch64 programs",
    )
    crosscompile_linkage = EnumConfigOption(
        "cross-compile-linkage",
        default=Linkage.DEFAULT,
        kind=Linkage,
        group=ConfigGroup.CROSS_COMPILE,
        enum_choices=(Linkage.DEFAULT, Linkage.DYNAMIC, Linkage.STATIC),
        help="Whether to link cross-compile projects static or dynamic by default",
    )
    csetbounds_stats = BoolConfigOption(
        "collect-csetbounds-stats",
        group=ConfigGroup.CROSS_COMPILE,
        help_hidden=True,
        help="Whether to log CSetBounds statistics in csv format",
    )
    subobject_bounds = OptionalStringConfigOption(
        "subobject-bounds",
        group=ConfigGroup.CROSS_COMPILE,
        choices=("conservative", "subobject-safe", "aggressive", "very-aggressive", "everywhere-unsafe"),
        help="Whether to add additional CSetBounds to subobject references/&-operator",
    )
    use_cheri_ubsan = BoolConfigOption(
        "use-cheri-ubsan",
        group=ConfigGroup.CROSS_COMPILE,
        help="Add compiler flags to detect certain undefined CHERI behaviour at runtime",
    )
    use_cheri_ubsan_runtime = BoolConfigOption(
        "use-cheri-ubsan-runtime",
        group=ConfigGroup.CROSS_COMPILE,
        default=False,
        help="Use the UBSan runtime to provide more detailed information on undefined CHERI behaviour."
        "If false (the default) the compiler will generate a trap instruction instead.",
    )
    subobject_debug = BoolConfigOption(
        "subobject-debug",
        group=ConfigGroup.CROSS_COMPILE,
        default=True,
        help_hidden=False,
        help="Clear software permission bit 2 when subobject bounds "
        "reduced size"
        " (Note: this should be turned off for benchmarks!)",
    )

    clang_colour_diags = BoolConfigOption(
        "clang-colour-diags",
        shortname="-clang-color-diags",
        default=True,
        help="Force CHERI clang to emit coloured diagnostics",
    )
    use_sdk_clang_for_native_xbuild = BoolConfigOption(
        "use-sdk-clang-for-native-xbuild",
        group=ConfigGroup.CROSS_COMPILE,
        help="Compile cross-compile project with CHERI clang from the SDK instead of host compiler",
    )

    configure_only = BoolConfigOption("configure-only", help="Only run the configure step (skip build and install)")
    skip_install = BoolConfigOption("skip-install", help="Skip the install step (only do the build)")
    skip_build = BoolConfigOption("skip-build", help="Skip the build step (only do the install)")
    skip_sdk = BoolConfigOption(
        "skip-sdk",
        group=ConfigGroup.DEPENDENCIES,
        help="When building with --include-dependencies ignore the SDK dependencies. Saves a lot of time "
        "when building libc++, etc. with dependencies but the sdk is already up-to-date. "
        "This is like --no-include-toolchain-depedencies but also skips the target that builds the sysroot.",
    )
    skip_dependency_filters = ListConfigOption(
        "skip-dependency-filter",
        group=ConfigGroup.DEPENDENCIES,
        element_type=re.compile,
        action="append",
        metavar="REGEX",
        cli_only=True,
        help="A regular expression to match against to target names that should be skipped when using"
        "--include-dependency. Can be passed multiple times to add more patterns.",
    )
    trap_on_unrepresentable = BoolConfigOption(
        "trap-on-unrepresentable",
        default=False,
        group=ConfigGroup.RUN,
        help="Raise a CHERI exception when capabilities become unreprestable instead of detagging. Useful for "
        "debugging, but deviates from the spec, and therefore off by default.",
    )
    debugger_on_cheri_trap = BoolConfigOption(
        "qemu-gdb-break-on-cheri-trap",
        default=False,
        group=ConfigGroup.RUN,
        help="Drop into GDB attached to QEMU when a CHERI exception is triggered (QEMU only).",
    )
    qemu_debug_program = OptionalStringConfigOption(
        "qemu-gdb-debug-userspace-program",
        group=ConfigGroup.RUN,
        help="Print the command to debug the following userspace program in GDB attaced to QEMU",
    )
    only_dependencies = BoolConfigOption(
        "only-dependencies", help="Only build dependencies of targets, not the targets themselves"
    )

    docker = BoolConfigOption("docker", help="Run the build inside a docker container", group=ConfigGroup.DOCKER)
    docker_container = StringConfigOption(
        "docker-container",
        help="Name of the docker container to use",
        default=ComputedDefaultValue(
            lambda p, cls: (
                "cheri-portable-build-container"
                if p.loader.get_config_prefix() == "docker-portable-"
                else "ctsrd/cheribuild-docker"
            ),
            as_string="ctsrd/cheribuild-docker",
        ),
        group=ConfigGroup.DOCKER,
    )
    docker_reuse_container = BoolConfigOption(
        "docker-reuse-container",
        group=ConfigGroup.DOCKER,
        help="Attach to the same container again (note: "
        "docker-container option must be an id rather than "
        "a container name",
    )
    portable_build = BoolConfigOption(
        "portable-build",
        default=False,
        help="Configure dependencies to be linked statically where possible to build portable host binaries",
    )

    # compilation db options:
    create_compilation_db = BoolConfigOption(
        "compilation-db",
        shortname="-cdb",
        help="Create a compile_commands.json file in the build dir (requires Bear for non-CMake projects)",
    )

    # Run QEMU options
    wait_for_debugger = BoolConfigOption(
        "wait-for-debugger",
        group=ConfigGroup.RUN,
        help="Start QEMU in the 'wait for a debugger' state whenlaunching CheriBSD,FreeBSD, etc.",
    )

    debugger_in_tmux_pane = BoolConfigOption(
        "debugger-in-tmux-pane", group=ConfigGroup.RUN, help="Start Qemu and gdb in another tmux split"
    )

    gdb_random_port = BoolConfigOption(
        "gdb-random-port", default=True, group=ConfigGroup.RUN, help="Wait for gdb using a random port"
    )

    run_under_gdb = BoolConfigOption(
        "run-under-gdb",
        group=ConfigGroup.RUN,
        help="Run tests/benchmarks under GDB. Note: currently most targets ignore this flag.",
    )

    # Test options:
    _test_ssh_key = OptionalPathConfigOption(
        "test-ssh-key",
        group=ConfigGroup.TESTS,
        help="The SSH key to used to connect to the QEMU instance when running tests on CheriBSD. If not specified"
        " a key will be generated in the build-root directory on-demand.",
    )
    use_minimal_benchmark_kernel = BoolConfigOption(
        "use-minimal-benchmark-kernel",
        help="Use a CHERI BENCHMARK version of the "
        "cheribsd-mfs-root-kernel (without "
        "INVARIATES) for the "
        "run-minimal target and for tests. This can "
        "speed up longer running tests. This is the "
        "default for "
        "PostgreSQL and libc++ tests (passing "
        "use-minimal-benchmark-kernel can force these "
        "tests to use "
        "an INVARIANTS kernel).",
        group=ConfigGroup.TESTS,
        default=False,
    )

    test_extra_args = ListConfigOption(
        "test-extra-args",
        group=ConfigGroup.TESTS,
        element_type=str,
        metavar="ARGS",
        cli_only=True,
        help="Additional flags to pass to the test script in --test",
    )
    tests_interact = BoolConfigOption(
        "interact-after-tests",
        cli_only=True,
        group=ConfigGroup.TESTS,
        help="Interact with the CheriBSD instance after running the tests on QEMU (only for --test)",
    )
    tests_env_only = BoolConfigOption(
        "test-environment-only",
        cli_only=True,
        group=ConfigGroup.TESTS,
        help="Don't actually run the tests. Instead setup a QEMU instance with the right paths set up.",
    )
    test_ld_preload = OptionalPathConfigOption(
        "test-ld-preload", group=ConfigGroup.TESTS, help="Preload the given library before running tests"
    )

    benchmark_fpga_extra_args = ListConfigOption(
        "benchmark-fpga-extra-args",
        group=ConfigGroup.BENCHMARK,
        element_type=str,
        metavar="ARGS",
        cli_only=True,
        help="Extra options for the FPGA management script",
    )
    benchmark_clean_boot = BoolConfigOption(
        "benchmark-clean-boot",
        group=ConfigGroup.BENCHMARK,
        help="Reboot the FPGA with a new bitfile and kernel before "
        "running benchmarks. "
        "If not set, assume the FPGA is running.",
    )
    benchmark_extra_args = ListConfigOption(
        "benchmark-extra-args",
        group=ConfigGroup.BENCHMARK,
        element_type=str,
        metavar="ARGS",
        cli_only=True,
        help="Additional flags to pass to the program executed in --benchmark",
    )
    benchmark_ssh_host = StringConfigOption(
        "benchmark-ssh-host",
        group=ConfigGroup.BENCHMARK,
        default="cheri-fpga",
        help="The SSH hostname/IP for the benchmark FPGA",
    )
    benchmark_statcounters_suffix = OptionalStringConfigOption(
        "benchmark-csv-suffix",
        group=ConfigGroup.BENCHMARK,
        help="Add a custom suffix for the statcounters CSV.",
    )
    benchmark_ld_preload = OptionalPathConfigOption(
        "benchmark-ld-preload",
        group=ConfigGroup.BENCHMARK,
        help="Preload the given library before running benchmarks",
    )
    benchmark_with_debug_kernel = BoolConfigOption(
        "benchmark-with-debug-kernel",
        group=ConfigGroup.BENCHMARK,
        help="Run the benchmark with a kernel that has assertions enabled.",
    )
    benchmark_lazy_binding = BoolConfigOption(
        "benchmark-lazy-binding",
        group=ConfigGroup.BENCHMARK,
        help="Run the benchmark without setting LD_BIND_NOW.",
    )
    benchmark_iterations = OptionalIntConfigOption(
        "benchmark-iterations",
        group=ConfigGroup.BENCHMARK,
        help="Override the number of iterations for the benchmark. Note: not all benchmarks support this option",
    )
    benchmark_with_qemu = BoolConfigOption(
        "benchmark-with-qemu",
        group=ConfigGroup.BENCHMARK,
        help="Run the benchmarks on QEMU instead of the FPGA (only useful to collect instruction counts or test "
        "the benchmarks)",
    )
    shallow_clone = BoolConfigOption(
        "shallow-clone",
        default=True,
        help="Perform a shallow `git clone` when cloning new projects. This can save a lot of time for large"
        "repositories such as FreeBSD or LLVM. Use `git fetch --unshallow` to convert to a non-shallow clone",
    )

    fpga_custom_env_setup_script = OptionalPathConfigOption(
        "beri-fpga-env-setup-script",
        group=ConfigGroup.PATH,
        help="Custom script to source to setup PATH and quartus, default to using cheri-cpu/cheri/setup.sh",
    )

    arm_none_eabi_toolchain_prefix = StringConfigOption(
        "arm-none-eabi-prefix",
        default=ComputedDefaultValue(_default_arm_none_eabi_prefix, ""),
        group=ConfigGroup.PATH,
        help="Prefix for arm-none-eabi-gcc binaries (e.g. /usr/bin/arm-none-eabi-). Available at"
        "https://developer.arm.com/tools-and-software/open-source-software/"
        "developer-tools/gnu-toolchain/gnu-rm/downloads",
    )

    build_morello_firmware_from_source = BoolConfigOption(
        "build-morello-firmware-from-source",
        help_hidden=False,
        help="Build the firmware from source instead of downloading the latest release.",
    )

    list_kernels = BoolConfigOption(
        "list-kernels", group=ConfigGroup.ACTION, help="List available kernel configs to run and exit"
    )

    remote_morello_board = OptionalStringConfigOption(
        "remote-morello-board",
        help="SSH hostname of a Morello board. When set, some projects will run their "
        "test suites on the remote board instead of QEMU.",
    )

    def __init_subclass__(cls, **kwargs) -> None:
        super().__init_subclass__(**kwargs)
        cls._local_config_options = collect_config_options(cls)

    def _get_config_option(self, option: str) -> ConfigOptionBase:
        attr = self._local_config_options.get(option)
        assert isinstance(attr, ConfigOptionDescriptor), f"Expected ConfigOptionDescriptor for {option}, got {attr}"
        opt = attr._get_cheri_config_option(self.loader)
        assert opt is not None, f"Option {option} was not registered on {self.__class__}"
        return opt

    def __init__(
        self,
        loader: "ConfigLoaderBase[typing.Self]",
        action_class: "type[CheribuildActionEnum]",
    ) -> None:
        super().__init__()
        self._cached_deps = collections.defaultdict(dict)

        loader._cheri_config = self
        self.loader = loader
        self._action_class = action_class

        # Register --pretend and --action (+ action aliases) first to keep --help order stable.
        self._local_config_options["pretend"].register_cheri_config_option(loader)
        self._local_config_options["action"].register_cheri_config_option(loader)
        # Add aliases (e.g. --test = --action=test):
        if loader.action_group is not None:
            for action in action_class:
                if action.altname:
                    loader.action_group.add_argument(
                        action.option_name,
                        action.altname,
                        help=action.help_message,
                        dest="action",
                        action=AppendConstListAction,
                        const=action.actions,
                    )
                else:
                    loader.action_group.add_argument(
                        action.option_name,
                        help=action.help_message,
                        dest="action",
                        action=AppendConstListAction,
                        const=action.actions,
                    )
        for name, v in self._local_config_options.items():
            if name not in ("pretend", "action"):
                v.register_cheri_config_option(loader)

        self.mips_cheri_bits = 128  # Backwards compat
        self.local_arm_none_eabi_toolchain_relpath = Path("arm-none-eabi-sdk")
        self.targets: list[str] = []

    def load(self) -> None:
        self.loader.load()
        if self.print_targets_only:
            self.pretend = True
        if self.debug_output:
            self.verbose = True
        self.targets = self.loader.targets()
        assert self.clang_path is not None, "clang_path was None!"
        if not self.clang_path.exists():
            self.clang_path = Path("/c/compiler/is/missing")
        if not self.clang_plusplus_path.exists():
            self.clang_plusplus_path = Path("/c++/compiler/is/missing")
        if not self.clang_cpp_path.exists():
            self.clang_cpp_path = Path("/cpp/is/missing")
        if not self.lld_path.exists():
            self.lld_path = Path("/lld/is/missing")

        # if we are creating a compilation db in the source that implies creating one in the first place:
        if self.copy_compilation_db_to_source_dir:
            self.create_compilation_db = True

        # turn on skip-update if we don't have a working internet connection to avoid errors in git pull
        if not self.skip_update and not have_working_internet_connection(self):
            warning_message("No internet connection detected, will skip git updates!")
            self.skip_update = True

        # CLICOLOR environment variable can confuse ./configure scripts:
        os.unsetenv("CLICOLOR")
        if "CLICOLOR" in os.environ:
            del os.environ["CLICOLOR"]

        # Check that the skip_dependency_filters arguments are all valid regular expressions. We do it now since
        # otherwise the validation is delayed until the first time the object is used.
        assert self.skip_dependency_filters is not None

    @cached_property
    def _other_tools_path_prefix(self) -> str:
        return str(self.other_tools_dir / "bin") + ":"

    @property
    def dollar_path_with_other_tools(self) -> str:
        old_path = os.getenv("PATH", "")
        new_prefix = self._other_tools_path_prefix
        if old_path.startswith(new_prefix):
            return old_path  # $PATH already starts with other_tools, don't add it again
        return new_prefix + old_path

    @property
    def make_j_flag(self):
        return "-j" + str(self.make_jobs)

    @property
    def mips_cheri_bits_str(self):
        return str(self.mips_cheri_bits)

    @property
    def default_cheri_sdk_directory_name(self) -> str:
        return "sdk"

    @property
    def default_morello_sdk_directory_name(self) -> str:
        return "morello-sdk"

    @property
    def default_rvy_sdk_directory_name(self) -> str:
        return "rvy-sdk"

    @property
    def default_cheri_alliance_sdk_directory_name(self) -> str:
        return "cheri-alliance-sdk"

    @property
    def cheri_sdk_bindir(self):
        return self.cheri_sdk_dir / "bin"

    @property
    def morello_sdk_bindir(self):
        return self.morello_sdk_dir / "bin"

    @property
    def rvy_sdk_bindir(self):
        return self.rvy_sdk_dir / "bin"

    @property
    def cheri_alliance_sdk_bindir(self):
        return self.cheri_alliance_sdk_dir / "bin"

    @property
    def rvy_qemu_bindir(self):
        return self.rvy_sdk_bindir

    @property
    def cheri_alliance_qemu_bindir(self):
        return self.cheri_alliance_sdk_bindir

    @property
    def qemu_bindir(self):
        return self.cheri_sdk_bindir

    @property
    def test_ssh_key(self) -> Path:
        if self._test_ssh_key is not None:
            return self._test_ssh_key
        default_test_ssh_key_path = self.build_root / "insecure_test_ssh_key.pub"
        if not default_test_ssh_key_path.exists():
            status_update("Generating SSH key for testing:", default_test_ssh_key_path)
            run_command(
                [
                    "ssh-keygen",
                    "-t",
                    "ed25519",
                    "-N",
                    "",
                    "-f",
                    default_test_ssh_key_path.with_suffix(""),
                    "-C",
                    "Test SSH key for cheribuild",
                ],
                config=self,
            )
        return default_test_ssh_key_path

    def _ensure_required_properties_set(self) -> bool:
        all_annotations: dict[str, typing.Any] = {}
        for cls in reversed(type(self).__mro__):
            if sys.version_info >= (3, 10):
                all_annotations.update(inspect.get_annotations(cls))
            else:
                # For older Python versions, use __annotations__. Note: this field was removed in 3.14
                all_annotations.update(getattr(cls, "__annotations__", {}))
        for key in all_annotations:
            if key in ("start_after", "start_with"):
                continue
            try:
                # don't do the descriptor stuff:
                value = inspect.getattr_static(self, key)
                if value is None:
                    raise RuntimeError("Required property " + key + " is not set!")
            except AttributeError:
                raise RuntimeError("Required property " + key + " is not set!")
        assert self.cheri_sdk_dir.is_absolute(), self.cheri_sdk_dir
        assert self.other_tools_dir.is_absolute(), self.other_tools_dir
        assert self.output_root.is_absolute(), self.output_root
        assert self.source_root.is_absolute(), self.source_root
        assert self.build_root.is_absolute(), self.build_root
        return True

    def should_skip_dependency(self, target_name: str, requested_by: str) -> bool:
        filters = self.skip_dependency_filters
        for regex in filters:
            if regex.fullmatch(target_name):
                if self.debug_output:
                    print("Not adding", target_name, "dependency for", requested_by, "due to filter", regex)
                return True
        return False

    @classmethod
    def get_user_name(cls) -> str:
        try:
            return getpass.getuser()
        except KeyError:
            # Jenkins runs docker slaves with the jenkins UID which will not have a mapping:
            if os.getenv("JENKINS_NODE_COOKIE"):
                return "jenkins"
            else:
                result = str(os.getgid())
                warning_message("Could not get group name for GID", result)
                return result

    @classmethod
    def get_group_name(cls) -> str:
        try:
            return grp.getgrgid(os.getgid()).gr_name
        except KeyError:
            # Jenkins runs docker slaves with the jenkins UID which will not have a mapping:
            if os.getenv("JENKINS_NODE_COOKIE"):
                return "jenkins"
            else:
                result = str(os.getgid())
                warning_message("Could not get group name for GID", result)
                return result

    def debug_message(self, *args, **kwargs) -> None:
        if self.debug_output:
            status_update(*args, **kwargs)
