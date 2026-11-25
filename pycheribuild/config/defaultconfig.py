#
# Copyright (c) 2016 Alex Richardson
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
import os
import sys
import typing
from pathlib import Path

from .chericonfig import CheribuildActionEnum, CheriConfig
from .computed_default_value import ComputedDefaultValue
from .config_loader_base import (
    BoolConfigOption,
    ConfigGroup,
    ConfigLoaderBase,
    IntConfigOption,
    ListConfigOption,
    OptionalStringConfigOption,
    PathConfigOption,
)
from .loader import JsonAndCommandLineConfigLoader, argcomplete
from ..utils import default_make_jobs_count


class CheribuildAction(CheribuildActionEnum):
    BUILD = ("--build", "Run (usually build+install) chosen targets (default)")
    TEST = ("--test", "Run tests for the passed targets instead of building them", "--run-tests")
    BENCHMARK = ("--benchmark", "Run tests for the passed targets instead of building them")
    BUILD_AND_TEST = (
        "--build-and-test",
        "Run chosen targets and then run any tests afterwards",
        None,
        # can get the other instances yet -> use strings
        ["build", "test"],
    )
    LIST_TARGETS = ("--list-targets", "List all available targets and exit")
    DUMP_CONFIGURATION = (
        "--dump-configuration",
        "Print the current configuration as JSON. This can be saved to ~/.config/cheribuild.json to make it persistent",
    )

    def __init__(self, option_name, help_message, altname=None, actions=None) -> None:
        self.option_name = option_name
        self.help_message = help_message
        self.altname = altname
        if not actions:
            actions = [self]
        if actions:
            self.actions = actions


class DefaultCheribuildConfigLoader(JsonAndCommandLineConfigLoader):
    def finalize_options(self, available_targets: "list[str]", **kwargs) -> None:
        target_option = self._parser.add_argument(
            "targets", metavar="TARGET", nargs=argparse.ZERO_OR_MORE, help="The targets to build"
        )
        if argcomplete and self.is_completing_arguments:
            # if OSInfo.IS_FREEBSD: # FIXME: for some reason this won't work
            self.completion_excludes = ["-t", "--skip-dependencies"]
            if sys.platform.startswith("freebsd"):
                self.completion_excludes += [
                    "--freebsd-builder-copy-only",
                    "--freebsd-builder-hostname",
                    "--freebsd-builder-output-path",
                ]

            visible_targets = available_targets.copy()
            visible_targets.remove("__run_everything__")
            # Note: the `type: ignore` is needed for argcomplete 3.7.1/3.7.2, which wrongly annotate the
            # ChoicesCompleter() argument as a Mapping (https://github.com/kislyuk/argcomplete/issues/562).
            target_completer = argcomplete.completers.ChoicesCompleter(
                visible_targets,  # type: ignore  # ty: ignore[unused-type-ignore-comment, unused-ignore-comment]
            )
            setattr(target_option, "completer", target_completer)
            # make sure we get target completion for the unparsed args too by adding another zero_or more options
            # not sure why this works but it's a nice hack
            unparsed = self._parser.add_argument(
                "targets",
                metavar="TARGET",
                type=list,
                nargs=argparse.ZERO_OR_MORE,
                help=argparse.SUPPRESS,
                choices=available_targets,
            )
            setattr(unparsed, "completer", target_completer)


class DefaultCheriConfig(CheriConfig):
    action = ListConfigOption(
        "action",
        element_type=CheribuildAction,
        action="append",
        default=[CheribuildAction.BUILD],
        help_hidden=True,
        help="The action to perform by cheribuild",
        group=ConfigGroup.ACTION,
        cli_only=True,
    )
    # The run mode:
    get_config_option = OptionalStringConfigOption(
        "get-config-option",
        metavar="KEY",
        group=ConfigGroup.ACTION,
        help="Print the value of config option KEY and exit",
    )
    # boolean flags
    quiet = BoolConfigOption("quiet", shortname="q", help="Don't show stdout of the commands that are executed")
    verbose = BoolConfigOption("verbose", shortname="v", help="Print all commmands that are executed")
    clean = BoolConfigOption("clean", shortname="c", help="Remove the build directory before build")
    force = BoolConfigOption("force", shortname="f", help="Don't prompt for user input but use the default action")
    write_logfile = BoolConfigOption("logfile", help="Write a logfile for the build steps", default=False)
    skip_update = BoolConfigOption("skip-update", help="Skip the git pull step")
    skip_clone: bool = False
    confirm_clone = BoolConfigOption("confirm-clone", help="Ask for confirmation before cloning repositories.")
    force_update = BoolConfigOption(
        "force-update", help="Always update (with autostash) even if there are uncommitted changes"
    )
    presume_connectivity = BoolConfigOption(
        "presume-connectivity",
        help="Do not probe for network connectivity and just assume that we are suitably connected",
    )
    # TODO: should replace this group with a tristate value
    skip_configure = BoolConfigOption("skip-configure", help="Skip the configure step", group=ConfigGroup.CONFIGURE)
    force_configure = BoolConfigOption(
        "reconfigure",
        shortname="-force-configure",
        group=ConfigGroup.CONFIGURE,
        help="Always run the configure step, even for CMake projects with a valid cache.",
    )
    include_dependencies = BoolConfigOption(
        "include-dependencies",
        shortname="d",
        cli_only=True,
        group=ConfigGroup.DEPENDENCIES,
        help="Also build the dependencies of targets passed on the command line. Targets passed on the command "
        "line will be reordered and processed in an order that ensures dependencies are built before the "
        "real target. (run --list-targets for more information). By default this does not build toolchain "
        "targets such as LLVM. Pass --include-toolchain-dependencies to also build those.",
    )
    include_toolchain_dependencies = BoolConfigOption(
        "include-toolchain-dependencies",
        default=True,
        group=ConfigGroup.DEPENDENCIES,
        help="Include toolchain targets such as LLVM and QEMU when --include-dependencies is set.",
    )
    enable_hybrid_targets = BoolConfigOption(
        "enable-hybrid-targets",
        default=False,
        help_hidden=True,
        help="Enable building hybrid targets. This is highly discouraged, only enable if you know what you're doing.",
    )
    start_with = OptionalStringConfigOption(
        "start-with",
        metavar="TARGET",
        cli_only=True,
        group=ConfigGroup.START_AFTER,
        help="Start building at TARGET (useful when resuming an interrupted --include-depedencies build)",
    )
    start_after = OptionalStringConfigOption(
        "start-after",
        metavar="TARGET",
        cli_only=True,
        group=ConfigGroup.START_AFTER,
        help="Start building after TARGET (useful when resuming an interrupted --include-depedencies build)",
    )
    copy_compilation_db_to_source_dir = BoolConfigOption(
        "compilation-db-in-source-dir",
        cli_only=True,
        help="Generate a compile_commands.json and also copy it to the source directory",
    )
    generate_cmakelists = BoolConfigOption(
        "generate-cmakelists",
        help="Generate a CMakeLists.txt that just calls cheribuild. Useful for IDEs that only support CMake",
    )
    make_without_nice = BoolConfigOption("make-without-nice", help="Run make/ninja without nice(1)")
    make_jobs = IntConfigOption(
        "make-jobs",
        shortname="j",
        default=ComputedDefaultValue(
            lambda p, cls: default_make_jobs_count(),
            as_string=lambda cls, _: str(default_make_jobs_count()),
            as_readme_string="<system-dependent>",
        ),
        help="Number of jobs to use for compiling",
    )

    # configurable paths
    source_root = PathConfigOption(
        "source-root",
        default=ComputedDefaultValue(
            lambda p, cls: Path(os.path.expanduser("~/cheri")),
            as_string=lambda cls, _: os.path.expanduser("~/cheri"),
            as_readme_string="~/cheri",
        ),
        group=ConfigGroup.PATH,
        help="The directory to store all sources",
    )
    output_root = PathConfigOption(
        "output-root",
        default=lambda p, cls: (
            p.source_root / "output"
            if p.loader.get_config_prefix() != "docker-portable-"
            else Path.home() / "cheri/output-portable"
        ),
        group=ConfigGroup.PATH,
        help="The directory to store all output (default: '<SOURCE_ROOT>/output')",
    )
    build_root = PathConfigOption(
        "build-root",
        default=lambda p, cls: (
            p.source_root / "build"
            if p.loader.get_config_prefix() != "docker-portable-"
            else Path.home() / "cheri/build-portable"
        ),
        group=ConfigGroup.PATH,
        help="The directory for all the builds (default: '<SOURCE_ROOT>/build')",
    )
    tools_root = PathConfigOption(
        "tools-root",
        default=lambda p, cls: p.output_root,
        group=ConfigGroup.PATH,
        help="The directory to find sdk and bootstrap tools (default: '<OUTPUT_ROOT>')",
    )
    morello_sdk_dir = PathConfigOption(
        "morello-sdk-root",
        default=ComputedDefaultValue(
            function=lambda p, cls: p.tools_root / p.default_morello_sdk_directory_name,
            as_string="'<TOOLS_ROOT>/morello-sdk'",
        ),
        group=ConfigGroup.PATH,
        help="The directory to find/install the Morello SDK",
    )
    rvy_sdk_dir = PathConfigOption(
        "rvy-sdk-root",
        default=ComputedDefaultValue(
            function=lambda p, cls: p.tools_root / p.default_rvy_sdk_directory_name,
            as_string="'<TOOLS_ROOT>/rvy-sdk'",
        ),
        group=ConfigGroup.PATH,
        help="The directory to find/install the RVY SDK",
    )
    cheri_alliance_sdk_dir = PathConfigOption(
        "cheri-alliance-sdk-root",
        default=ComputedDefaultValue(
            function=lambda p, cls: p.tools_root / p.default_cheri_alliance_sdk_directory_name,
            as_string="'<TOOLS_ROOT>/cheri-alliance-sdk'",
        ),
        group=ConfigGroup.PATH,
        help="The directory to find/install the CHERI Alliance SDK",
    )
    sysroot_output_root = PathConfigOption(
        "sysroot-install-root",
        shortname="-sysroot-install-dir",
        default=lambda p, cls: p.tools_root,
        group=ConfigGroup.PATH,
        help="Sysroot prefix (default: '<TOOLS_ROOT>')",
    )

    # Hidden option to enable foo-hybrid-for-purecap-rootfs targets for all projects. This option is not actually
    # uses since we have to look at sys.argv[] directly due to depedency cycles. However, we do still need it since
    # we would otherwise get an invalid command line argument error.
    enable_hybrid_for_purecap_rootfs_targets = BoolConfigOption(
        "enable-hybrid-for-purecap-rootfs-targets", default=False, help_hidden=True, cli_only=True, help=""
    )

    def __init__(self, loader: "ConfigLoaderBase[typing.Self]", available_targets: "list[str]") -> None:
        super().__init__(loader, action_class=CheribuildAction)
        loader.finalize_options(available_targets)

    def load(self) -> None:
        super().load()
        # now set some generic derived config options
        self.cheri_sdk_dir = self.tools_root / self.default_cheri_sdk_directory_name
        self.other_tools_dir = self.tools_root / "bootstrap"
        self.cheribsd_image_root = self.output_root  # TODO: allow this to be different?

        assert self._ensure_required_properties_set()
