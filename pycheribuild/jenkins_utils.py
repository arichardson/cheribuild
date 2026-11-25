#
# Copyright (c) 2023 Alex Richardson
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
import contextlib
import inspect
from pathlib import Path
from typing import Optional

from .config.chericonfig import CheriConfig
from .config.jenkinsconfig import JenkinsConfig
from .config.loader import CommandLineConfigOption
from .config.target_info import CrossCompileTarget
from .projects.project import Project
from .projects.simple_project import SimpleProject
from .targets import Target, target_manager
from .utils import fatal_error, status_update


def default_install_prefix(xtarget: CrossCompileTarget, cheri_config: CheriConfig) -> Path:
    # noinspection PyProtectedMember
    dirname = xtarget.target_info_cls._install_prefix_dirname(xtarget, cheri_config)
    return Path("/opt", dirname)


@contextlib.contextmanager
def jenkins_override_install_dirs_hack(cheri_config: CheriConfig, install_prefix_arg: Optional[Path]):
    # Override install dirs lazily right after storing Target.__project (post-__init__ so subclass invariants
    # such as BuildNewlib still see normal defaults and self-referential lookups do not re-enter create_project).
    sysroot_target_names: set[str] = set()
    if isinstance(cheri_config, JenkinsConfig):
        for target_name in cheri_config.sysroot_install_dir_targets:
            target = target_manager.get_chosen_target(cheri_config, target_name)
            if target.xtarget.is_native():
                fatal_error("Cannot use non-existent sysroot for native target", target.name, pretend=False)
            sysroot_target_names.add(target.get_real_target(None, cheri_config).name)

    def _override_project_install_dir(project: SimpleProject) -> None:
        if not isinstance(project, Project):
            return
        # noinspection PyProtectedMember
        opt = project._get_config_option("_install_dir")
        assert isinstance(opt, CommandLineConfigOption)
        # Don't change it if it was specified on the command line (including inherited fallbacks such as
        # --cheribsd/install-dir affecting cheribsd-riscv64-purecap).
        try:
            from_cmdline: Optional[Path] = opt.load_option(cheri_config, project, raise_err_if_default=True)
        except ValueError:
            from_cmdline = None
        if from_cmdline is not None:
            status_update("Install directory for", project.target, "was specified on commandline:", from_cmdline)
            project._install_dir = from_cmdline
            assert isinstance(inspect.getattr_static(project, "_install_dir"), Path)
            return

        install_root = (
            project.target_info.sysroot_dir if project.target in sysroot_target_names else cheri_config.output_root
        )
        if install_prefix_arg is not None:
            install_prefix = install_prefix_arg
        elif project.is_rootfs_target:
            install_prefix = Path("/")
        else:
            install_prefix = default_install_prefix(project.crosscompile_target, cheri_config)
        install_path = Path(f"{install_root}{install_prefix}")

        project._install_dir = install_root
        project._check_install_dir_conflict = False
        # Using "/" as the install prefix results in inconsistently prefixing some paths with '/usr/'.
        # To avoid this, just use the full install path as the prefix.
        if install_prefix == Path("/"):
            project._install_prefix = install_path
            project.destdir = Path("/")
        else:
            project._install_prefix = install_prefix
            project.destdir = install_root
        assert project.real_install_root_dir == install_path
        assert isinstance(inspect.getattr_static(project, "_install_dir"), Path)

    prev_override = cheri_config._install_dir_override
    cheri_config._install_dir_override = _override_project_install_dir
    Target.instantiating_targets_should_warn = False
    try:
        yield
    finally:
        cheri_config._install_dir_override = prev_override
