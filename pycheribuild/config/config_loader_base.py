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
import os
import shlex
import sys
import typing
from abc import ABC, abstractmethod
from enum import Enum
from pathlib import Path
from types import MappingProxyType
from typing import Callable, Optional, Union

from .computed_default_value import ComputedDefaultValue
from ..utils import ConfigBase, fatal_error, warning_message

T = typing.TypeVar("T")
EnumTy = typing.TypeVar("EnumTy", bound=Enum)

if typing.TYPE_CHECKING:  # no-combine
    import argparse  # no-combine

    from .chericonfig import CheriConfig  # no-combine
    from .target_info import CrossCompileTarget  # no-combine
    from ..projects.simple_project import SimpleProject  # no-combine


class _LoadedConfigValue:
    """A simple class to hold the loaded value as well as the source (to handle relative paths correctly)"""

    def __init__(self, value, loaded_from: "Optional[Path]", used_key: "Optional[str]" = None):
        # assert value is not None, used_key + " is None"
        self.value = value
        self.loaded_from = loaded_from
        self.used_key = used_key

    def is_nested_dict(self) -> bool:
        return isinstance(self.value, dict)

    def __repr__(self) -> str:
        return repr(self.value)


_ConfigType = typing.TypeVar("_ConfigType", bound=ConfigBase)


class ConfigGroup(Enum):
    ACTION = "action_group"
    DEPENDENCIES = "dependencies_group"
    PATH = "path_group"
    CROSS_COMPILE = "cross_compile_options_group"
    TESTS = "tests_group"
    BENCHMARK = "benchmark_group"
    RUN = "run_group"
    FREEBSD = "freebsd_group"
    DOCKER = "docker_group"
    CONFIGURE = "configure_group"
    START_AFTER = "start_after_group"


class ConfigLoaderBase(typing.Generic[_ConfigType], ABC):
    # will be set later...
    _cheri_config: "Optional[CheriConfig]" = None
    _parsed_args: typing.Any = None
    _config_path: Optional[Path] = None

    options: "dict[str, ConfigOptionBase]"
    _json: "dict[str, _LoadedConfigValue]"
    is_completing_arguments: bool = "_ARGCOMPLETE" in os.environ
    is_generating_readme: bool = "_GENERATING_README" in os.environ
    is_running_unit_tests: bool = False

    @staticmethod
    def get_config_prefix() -> str:
        return ""

    @property
    def config_file_path(self) -> Optional[Path]:
        return None

    # argparse groups used in the command line loader

    def __init__(
        self, *, option_cls: "type[ConfigOptionBase]", command_line_only_options_cls: "type[ConfigOptionBase]"
    ):
        self.__option_cls: type[ConfigOptionBase] = option_cls
        self.__command_line_only_options_cls: type[ConfigOptionBase] = command_line_only_options_cls
        self.options: dict[str, ConfigOptionBase] = {}
        self._descriptor_options: dict[tuple[object, ...], ConfigOptionBase] = {}
        self._json: dict[str, _LoadedConfigValue] = {}
        self._registered_classes: set[tuple[type, typing.Any]] = set()
        self._register_target_options_prefix_callback: Optional[Callable[[str], None]] = None
        self._register_all_target_options_callback: Optional[Callable[[], None]] = None
        self.unknown_config_option_is_error = False
        self.completion_excludes = []
        self._commandline_option_groups: dict[str, Optional[argparse._ArgumentGroup]] = {}
        # Add argparse groups
        self.action_group = self.add_argument_group("Actions to be performed")
        self.dependencies_group = self.add_argument_group("Selecting which dependencies are built")
        self.path_group = self.add_argument_group("Configuration of default paths")
        self.cross_compile_options_group = self.add_argument_group(
            "Adjust flags used when compiling MIPS/CHERI projects"
        )
        self.tests_group = self.add_argument_group("Configuration for running tests")
        self.benchmark_group = self.add_argument_group("Configuration for running benchmarks")
        self.run_group = self.add_argument_group("Configuration for launching QEMU (and other simulators)")
        # put these right at the end since they are is not that useful
        self.freebsd_group = self.add_argument_group("FreeBSD and CheriBSD build configuration")
        self.docker_group = self.add_argument_group("Options controlling the use of docker for building")
        self._configure_group: Optional[argparse._MutuallyExclusiveGroup] = None
        self._start_after_group: Optional[argparse._MutuallyExclusiveGroup] = None

    def get_group(self, group: ConfigGroup) -> "Optional[argparse._ArgumentGroup]":
        if group is ConfigGroup.CONFIGURE:
            if self._configure_group is None:
                self._configure_group = self.add_mutually_exclusive_group()
            return self._configure_group
        if group is ConfigGroup.START_AFTER:
            if self._start_after_group is None and self.dependencies_group is not None:
                self._start_after_group = self.dependencies_group.add_mutually_exclusive_group()
            return self._start_after_group
        return getattr(self, group.value)

    def _register_target_options_for_prefix(self, prefix: str) -> None:
        if self._register_target_options_prefix_callback is not None:
            self._register_target_options_prefix_callback(prefix)

    def _register_all_target_options(self) -> None:
        if self._register_all_target_options_callback is not None:
            self._register_all_target_options_callback()

    @typing.overload
    def add_commandline_only_option(
        self,
        *args,
        type: "type[str]" = str,
        default: "ComputedDefaultValue[typing.Any] | str | Callable[[_ConfigType, typing.Any], str]",
        **kwargs,
    ) -> str: ...

    @typing.overload
    def add_commandline_only_option(
        self,
        *args,
        type: "type[T] | Callable[[str], T]",
        default: "ComputedDefaultValue[typing.Any] | T | Callable[[_ConfigType, typing.Any], T]",
        **kwargs,
    ) -> T: ...

    # noinspection PyShadowingBuiltins
    def add_commandline_only_option(
        self,
        *args,
        type=str,
        default,
        **kwargs,
    ):
        """
        :return: A config option that is always loaded from the command line no matter what the default is
        """
        return self.add_option(
            *args, type=type, default=default, option_cls=self.__command_line_only_options_cls, **kwargs
        )

    @typing.overload
    def add_optional_commandline_only_option(
        self,
        *args,
        type: "type[str]" = str,
        default: "ComputedDefaultValue[typing.Any] | str | Callable[[_ConfigType, typing.Any], str] | None" = None,
        **kwargs,
    ) -> Optional[str]: ...

    @typing.overload
    def add_optional_commandline_only_option(
        self,
        *args,
        type: "type[T] | Callable[[str], T]",
        default: "ComputedDefaultValue[typing.Any] | T | Callable[[_ConfigType, typing.Any], T] | None" = None,
        **kwargs,
    ) -> Optional[T]: ...

    # noinspection PyShadowingBuiltins
    def add_optional_commandline_only_option(
        self,
        *args,
        type=str,
        default=None,
        **kwargs,
    ):
        """
        :return: A config option that is always loaded from the command line no matter what the default is
        """
        return self.add_option(
            *args, type=type, default=default, option_cls=self.__command_line_only_options_cls, **kwargs
        )

    def add_commandline_only_bool_option(self, *args, default=False, **kwargs) -> bool:
        assert default is False or kwargs.get("negatable") is True
        return self.add_commandline_only_option(
            *args,
            default=default,
            negatable=kwargs.pop("negatable", False),
            type=bool,
            **kwargs,
        )

    def add_commandline_only_list_option(
        self,
        *args,
        default: "Optional[list[T]]" = None,
        element_type: "type[T] | Callable[[str], T]",
        **kwargs,
    ) -> "list[T]":
        return typing.cast(
            list[T],
            self.add_commandline_only_option(
                *args,
                default=[] if default is None else default,
                type=element_type,
                is_list=True,
                **kwargs,
            ),
        )

    @typing.overload
    def add_option(
        self,
        name: str,
        shortname=None,
        *,
        type: "type[str]" = str,
        default: "Union[ComputedDefaultValue[str], Optional[str], Callable[[_ConfigType, typing.Any], str]]",
        _owning_class: "Optional[type]" = None,
        _xtarget: typing.Any = None,
        _fallback_names: "Optional[list[str]]" = None,
        option_cls: "Optional[type[ConfigOptionBase[str]]]" = None,
        **kwargs,
    ) -> str: ...

    @typing.overload
    def add_option(
        self,
        name: str,
        shortname=None,
        *,
        type: "Union[type[T], Callable[[str], T]]",
        default: "Union[ComputedDefaultValue[T], Optional[T], Callable[[_ConfigType, typing.Any], T]]",
        _owning_class: "Optional[type]" = None,
        _xtarget: typing.Any = None,
        _fallback_names: "Optional[list[str]]" = None,
        option_cls: "Optional[type[ConfigOptionBase[T]]]" = None,
        **kwargs,
    ) -> T: ...

    # noinspection PyShadowingBuiltins
    def add_option(
        self,
        name: str,
        shortname=None,
        *,
        type=str,
        default,
        _owning_class: "Optional[type]" = None,
        _xtarget: typing.Any = None,
        _fallback_names: "Optional[list[str]]" = None,
        option_cls=None,
        cli_only: bool = False,
        **kwargs,
    ) -> typing.Any:
        if option_cls is None:
            option_cls = self.__command_line_only_options_cls if cli_only else self.__option_cls
        # If there is an option this one inherits the value from (e.g. cheribsd-riscv64-purecap/foo -> cheribsd/foo),
        # we register the fallback option when we first encounter a usage.
        if _fallback_names:
            for fallback_name in _fallback_names:
                if fallback_name not in self.options:
                    # Do not assign an owning class or a default value to this implicitly added fallback option.
                    self.add_option(
                        fallback_name,
                        type=type,
                        default=None,
                        option_cls=option_cls,
                        is_fallback=True,
                        **kwargs,
                    )
        option = option_cls(
            name,
            shortname,
            default,
            type,
            _owning_class,
            _xtarget=_xtarget,
            _loader=self,
            _fallback_names=_fallback_names,
            **kwargs,
        )
        assert name not in self.options, f"Duplicate option {name}"
        self.options[name] = option
        return option

    @typing.overload
    def add_optional_option(
        self, name: str, shortname=None, *, type: "type[str]" = str, default=None, **kwargs
    ) -> Optional[str]: ...

    @typing.overload
    def add_optional_option(
        self, name: str, shortname=None, *, type: "Union[type[T], Callable[[str], T]]", default=None, **kwargs
    ) -> Optional[T]: ...

    def add_optional_option(self, name: str, shortname=None, *, type=str, default=None, **kwargs) -> typing.Any:
        return self.add_option(name, shortname, type=type, default=default, **kwargs)

    def add_bool_option(self, name: str, shortname=None, default=False, **kwargs) -> bool:
        return self.add_option(name, shortname, default=default, type=bool, **kwargs)

    def add_path_option(
        self,
        name: str,
        *,
        default: "Union[ComputedDefaultValue[Path], Path, Callable[[_ConfigType, typing.Any], Path]]",
        shortname=None,
        **kwargs,
    ) -> Path:
        # we have to make sure we resolve this to an absolute path because otherwise steps where CWD is different fail!
        return self.add_option(name, shortname, type=Path, default=default, **kwargs)

    def add_optional_path_option(
        self, name: str, *, default: "Optional[Path]" = None, shortname=None, **kwargs
    ) -> Path:
        # we have to make sure we resolve this to an absolute path because otherwise steps where CWD is different fail!
        return self.add_option(name, shortname, type=Path, default=default, **kwargs)

    @abstractmethod
    def load(self) -> None: ...

    def finalize_options(self, available_targets, **kwargs) -> None:
        pass

    def reload(self) -> None:
        """
        Clear all loaded values and force reloading them (useful for tests)
        """
        self.reset()
        self.load()

    def reset(self) -> None:
        for option in self.options.values():
            option._cached = None
            option._is_default_value = False
        if self._cheri_config is not None:
            for attr_name in self._cheri_config._local_config_options:
                self._cheri_config.__dict__.pop(attr_name, None)

    def debug_msg(self, *args, sep=" ", **kwargs) -> None:
        pass

    def is_needed_for_completion(self, name: str, shortname: "Optional[str]", option_type) -> bool:
        return True

    def get_target_option_group(self, target_name: str) -> "Optional[argparse._ArgumentGroup]":
        if target_name not in self._commandline_option_groups:
            self._commandline_option_groups[target_name] = self.add_argument_group(
                "Options for target '" + target_name + "'"
            )
        return self._commandline_option_groups[target_name]

    # noinspection PyUnresolvedReferences,PyProtectedMember
    @abstractmethod
    def add_argument_group(self, description: str) -> "Optional[argparse._ArgumentGroup]": ...

    # noinspection PyUnresolvedReferences,PyProtectedMember
    @abstractmethod
    def add_mutually_exclusive_group(self) -> "Optional[argparse._MutuallyExclusiveGroup]": ...

    @abstractmethod
    def targets(self) -> "list[str]": ...


class ConfigOptionBase(typing.Generic[T], ABC):
    def __init__(
        self,
        name: str,
        shortname: Optional[str],
        default,
        value_type: "Union[type[T], Callable[[typing.Any], T]]",
        _owning_class=None,
        *,
        _xtarget: typing.Any = None,
        _loader: "ConfigLoaderBase",
        _fallback_names: "Optional[list[str]]" = None,
        _legacy_alias_names: "Optional[list[str]]" = None,
        is_fallback: bool = False,
        is_list: "Optional[bool]" = None,
    ):
        self.name = name
        self.shortname = shortname
        self.default = default
        self.value_type = value_type
        self._cached: Optional[T] = None
        self._loader = _loader
        # if none it means the global CheriConfig is the class containing this option
        self._owning_class = _owning_class
        if _fallback_names:
            assert _loader is not None
            for name in _fallback_names:
                assert _loader.options.get(name) is not None or _loader.is_completing_arguments
        self._fallback_names = _fallback_names  # for targets such as gdb-mips, etc
        self.alias_names = _legacy_alias_names  # for targets such as gdb-mips, etc
        self._is_default_value = False
        self.is_fallback_only = is_fallback
        if is_list is None:
            if isinstance(value_type, type):
                assert value_type is not list
            is_list = False
        self.is_list = is_list

    def load_option(self, config: "ConfigBase", instance: "Optional[object]", raise_err_if_default=False) -> T:
        result: Optional[_LoadedConfigValue] = self._load_option_impl(config, self.full_option_name)
        # fall back from --qtbase-mips/foo to --qtbase/foo
        # Try aliases first:
        if result is None and self.alias_names is not None:
            for alias_name in self.alias_names:
                result = self._load_option_impl(config, alias_name)
                if result is not None:
                    self.debug_msg("Using alias config option value", alias_name, "for", self.name, "->", result)
                    assert isinstance(result, _LoadedConfigValue)
                    break
        if result is None and self._fallback_names is not None:
            for fallback_name in self._fallback_names:
                fallback_option = self._loader.options.get(fallback_name)
                assert fallback_option is not None
                result = fallback_option._load_option_impl(config, fallback_name)
                if result is not None:
                    self.debug_msg("Using fallback config option value", fallback_name, "for", self.name, "->", result)
                    assert isinstance(result, _LoadedConfigValue)
                    break

        if result is None:  # If no option is set fall back to the default
            if raise_err_if_default:
                # Used in jenkins to avoid updating install directory for explicit options on commandline
                raise ValueError("Default")
            default = self._get_default_value(config, instance)
            if default is not None:
                result = _LoadedConfigValue(default, None)
            self._is_default_value = True
        # Now convert it to the right type
        try:
            if result is not None:
                return typing.cast(T, self._convert_type(result))
            return typing.cast(T, result)  # T must be Optional[...]
        except ValueError as e:
            fatal_error(
                "Invalid value for option '",
                self.full_option_name,
                "': could not convert '",
                result,
                "': ",
                str(e),
                sep="",
                pretend=config.pretend,
            )
            sys.exit()

    @abstractmethod
    def _load_option_impl(self, config: "ConfigBase", target_option_name) -> "Optional[_LoadedConfigValue]":
        # target_option_name may not be the same as self.full_option_name if we are loading the fallback value
        raise NotImplementedError()

    def debug_msg(self, *args, **kwargs) -> None:
        self._loader.debug_msg(*args, **kwargs)

    @property
    def full_option_name(self) -> str:
        return self.name

    @property
    def is_default_value(self) -> bool:
        assert self._cached is not None, "Must load value before calling is_default_value()"
        return self._is_default_value

    def __get__(self, instance, owner) -> T:
        # If instance is None, we can pass the class (owner) as a fallback for instance
        # so that ComputedDefaultValue can query class attributes/methods if it handles it.
        lookup_instance = instance if instance is not None else owner
        assert lookup_instance is not None or not callable(self.default), (
            f"Tried to access read config option {self.full_option_name} without an object instance. "
            f"Config options using computed defaults can only be used with an object instance. Owner = {owner}"
        )

        assert not self._owning_class or issubclass(owner, self._owning_class)
        if self._cached is None:
            assert self._loader._cheri_config is not None
            # noinspection PyProtectedMember
            self._cached = self.load_option(self._loader._cheri_config, lookup_instance)
        return self._cached

    def _get_default_value(self, config: "ConfigBase", instance: "Optional[object]" = None) -> Optional[T]:
        val = self.default
        if callable(val):
            val = val(config, instance)
            assert not callable(val)
        return typing.cast(Optional[T], val)

    def _convert_type(self, loaded_result: _LoadedConfigValue) -> "Optional[T]":
        # check for None to make sure we don't call str(None) which would result in "None"
        if loaded_result is None:
            return None
        result = loaded_result.value
        # self.debug_msg("Converting", result, "to", self.value_type)
        # if the requested type is list, tuple, etc. use shlex.split() to convert strings to lists
        # TODO: Should handle this explicitly in the callers, we don't want it if there is a custom converter func.
        if self.is_list and isinstance(result, str) and isinstance(self.value_type, type):
            string_value = result
            result = shlex.split(string_value)
            warning_message(
                "Config option ",
                self.full_option_name,
                " (",
                string_value,
                ") should be a list, ",
                "got a string instead -> assuming the correct value is ",
                result,
                sep="",
            )
        if isinstance(self.value_type, type) and issubclass(self.value_type, Path):
            expanded = os.path.expanduser(os.path.expandvars(str(result)))
            while expanded.startswith("//"):
                expanded = expanded[1:]  # normpath doesn't remove multiple '/' characters at the start
            # self.debug_msg("Expanding env vars in", result, "->", expanded, os.environ)
            if loaded_result.loaded_from is not None:
                assert loaded_result.loaded_from.is_absolute()
                # Make paths relative to the config file
                result = Path(os.path.normpath(str(loaded_result.loaded_from.parent / expanded)))
            else:
                # Note: os.path.abspath also performs the normpath changes
                result = Path(os.path.abspath(expanded))  # relative to CWD if it was not loaded from the config file
            assert result.is_absolute(), result
            assert not str(result).startswith("//"), result
        else:
            if self.is_list:
                assert isinstance(result, list), "Should have converted to a list already"
                result = [self.value_type(x) for x in result]  # pyrefly: ignore[bad-argument-count]
            else:
                # make sure it has the right type (e.g. Path, int, bool, str)
                result = self.value_type(result)  # pyrefly: ignore[bad-argument-count]
        return typing.cast(T, result)

    def __repr__(self) -> str:
        return f"<{self.__class__.__name__}({self.name}) type={self.value_type} cached={self._cached}>"


class DefaultValueOnlyConfigOption(ConfigOptionBase[T]):
    # noinspection PyUnusedLocal
    def __init__(self, *args, _loader, is_list: Optional[bool] = None, **kwargs) -> None:
        super().__init__(*args, _loader=_loader, is_list=is_list)

    def _load_option_impl(self, config: "ConfigBase", target_option_name):
        return None  # always use the default value


_NO_DISABLED_DEFAULT = object()


class ConfigOptionDescriptor(typing.Generic[T]):
    def __init__(
        self,
        name: str,
        help: str,
        default: "typing.Any",
        *,
        kind: "Union[type, Callable[[str], typing.Any]]",
        shortname: Optional[str] = None,
        cli_only: bool = False,
        disabled_default: "typing.Any" = _NO_DISABLED_DEFAULT,
        **kwargs,
    ) -> None:
        self._name = name
        self._default = default
        self._disabled_default = disabled_default
        self._help = help
        self._kind = kind
        self._shortname = shortname
        self._cli_only = cli_only
        self.extra_condition: Optional[Callable[[type[SimpleProject], CrossCompileTarget], bool]] = kwargs.pop(
            "extra_condition", None
        )
        self.only_add_for_targets: Optional[tuple[CrossCompileTarget, ...]] = kwargs.pop("only_add_for_targets", None)
        self._allow_unknown_targets: bool = kwargs.pop("_allow_unknown_targets", False)
        self._kwargs = kwargs

    def _check_extra_condition(self, owner: "type[SimpleProject]", xtarget: "CrossCompileTarget") -> bool:
        if self.extra_condition is not None and not self.extra_condition(owner, xtarget):
            return False
        if self.only_add_for_targets is not None:
            # Some config options only apply to certain targets -> only register them for those targets.
            if not self._allow_unknown_targets:
                supported = owner.supported_architectures()
                for t in self.only_add_for_targets:
                    assert t in supported, f"{owner.__name__}: some of {self.only_add_for_targets} not in {supported}"
            if xtarget not in self.only_add_for_targets:
                return False
        return True

    def _get_option(
        self, owner: "type[SimpleProject]", xtarget: "CrossCompileTarget", loader: ConfigLoaderBase
    ) -> "Optional[ConfigOptionBase[T]]":
        if (owner, xtarget) not in loader._registered_classes:
            owner.setup_config_options(xtarget, loader)
        return loader._descriptor_options.get((self, owner, xtarget))

    def _get_cheri_config_option(self, loader: ConfigLoaderBase) -> "Optional[ConfigOptionBase[T]]":
        return loader._descriptor_options.get((self,))

    def _default_for_registration(self, kwargs: dict[str, typing.Any]) -> typing.Any:
        if kwargs.get("is_list") and self._default is None:
            return []
        if isinstance(self._default, list):
            return list(self._default)
        return self._default

    def register_cheri_config_option(self, loader: ConfigLoaderBase) -> "Optional[ConfigOptionBase[T]]":
        assert self.extra_condition is None and self.only_add_for_targets is None
        kwargs = self._kwargs.copy()
        group = kwargs.get("group")
        if isinstance(group, ConfigGroup):
            kwargs["group"] = loader.get_group(group)
        option = typing.cast(
            Optional[ConfigOptionBase[T]],
            loader.add_option(
                self._name,
                self._shortname,
                default=self._default_for_registration(kwargs),
                type=self._kind,
                help=self._help,
                cli_only=self._cli_only,
                **kwargs,
            ),
        )
        if option is not None:
            loader._descriptor_options[(self,)] = option
        else:
            loader._descriptor_options.pop((self,), None)
        return option

    def register_config_option(
        self, owner: "type[SimpleProject]", xtarget: "CrossCompileTarget", loader: ConfigLoaderBase, **kwargs
    ) -> "Optional[ConfigOptionBase[T]]":
        assert self._shortname is None, f"SimpleProject option {self._name!r} should use altname instead of shortname"
        if not self._check_extra_condition(owner, xtarget):
            loader._descriptor_options.pop((self, owner, xtarget), None)
            return None
        reg_kwargs = {**self._kwargs, **kwargs}
        show_help = reg_kwargs.get("show_help", False)
        if callable(show_help):
            reg_kwargs["show_help"] = show_help(owner)
        option = owner._add_config_option(
            self._name,
            default=self._default_for_registration(reg_kwargs),
            help=self._help,
            kind=self._kind,
            xtarget=xtarget,
            config_loader=loader,
            cli_only=self._cli_only,
            **reg_kwargs,
        )
        if option is not None:
            loader._descriptor_options[(self, owner, xtarget)] = option
        else:
            loader._descriptor_options.pop((self, owner, xtarget), None)
        return option

    def _eval_unregistered_default(self, val: typing.Any, config: ConfigBase, instance: typing.Any) -> T:
        if val is None and self._kwargs.get("is_list"):
            return typing.cast(T, [])
        if callable(val):
            val = val(config, instance)
        if isinstance(val, list):
            val = list(val)
        return typing.cast(T, val)

    @typing.overload
    def __get__(self, instance: None, owner: "type[typing.Any]") -> "typing.Self": ...

    @typing.overload
    def __get__(self, instance: typing.Any, owner: "type[typing.Any]") -> T: ...

    def __get__(self, instance: "Optional[typing.Any]", owner: "type[typing.Any]") -> "Union[T, typing.Self]":
        if instance is None:
            return self
        if isinstance(instance, ConfigBase):
            loader = typing.cast("CheriConfig", instance).loader
            option = self._get_cheri_config_option(loader)
            if option is not None:
                return option.__get__(instance, owner)
            if loader.is_completing_arguments:
                return self._eval_unregistered_default(self._default, instance, instance)
            raise ValueError(f"Option {self._name} on {owner} was not registered!")
        xtarget = instance.crosscompile_target
        loader = instance.config.loader
        option = self._get_option(owner, xtarget, loader)
        if option is not None:
            return option.__get__(instance, owner)
        is_disabled = not self._check_extra_condition(owner, xtarget)
        if is_disabled or loader.is_completing_arguments:
            val = (
                self._disabled_default
                if is_disabled and self._disabled_default is not _NO_DISABLED_DEFAULT
                else self._default
            )
            return self._eval_unregistered_default(val, instance.config, instance)
        raise ValueError(f"Option {self._name} on {owner} was not registered!")

    if typing.TYPE_CHECKING:
        # Type checkers require __set__ on descriptors to allow `self.foo = value` assignments.
        def __set__(self, instance: typing.Any, value: T) -> None: ...


def collect_config_options(cls: type) -> "typing.Mapping[str, ConfigOptionDescriptor]":
    local_opts: dict[str, ConfigOptionDescriptor] = {}
    for base in reversed(cls.__mro__):
        for k, v in base.__dict__.items():
            if isinstance(v, ConfigOptionDescriptor):
                local_opts[k] = v
            elif k in local_opts:
                del local_opts[k]
    return MappingProxyType(local_opts)


class BoolConfigOption(ConfigOptionDescriptor[bool]):
    def __init__(
        self,
        name: str,
        help: str,
        default: Union[bool, ComputedDefaultValue[bool], Callable[[typing.Any, typing.Any], bool]] = False,
        *,
        cli_only: bool = False,
        negatable: Optional[bool] = None,
        **kwargs,
    ):
        if cli_only and negatable is None:
            negatable = False
        if negatable is not None:
            assert default is False or negatable is True
            kwargs["negatable"] = negatable
        super().__init__(name, help, default, kind=bool, cli_only=cli_only, **kwargs)


class OptionalBoolConfigOption(ConfigOptionDescriptor[Optional[bool]]):
    def __init__(
        self,
        name: str,
        help: str,
        default: Union[
            Optional[bool], ComputedDefaultValue[Optional[bool]], Callable[[typing.Any, typing.Any], Optional[bool]]
        ] = None,
        **kwargs,
    ):
        super().__init__(name, help, default, kind=bool, **kwargs)


class EnumConfigOption(ConfigOptionDescriptor[EnumTy], typing.Generic[EnumTy]):
    def __init__(
        self,
        name: str,
        help: str,
        default: Union[EnumTy, ComputedDefaultValue[EnumTy], Callable[[typing.Any, typing.Any], EnumTy]],
        *,
        kind: type[EnumTy],
        **kwargs,
    ):
        super().__init__(name, help, default, kind=kind, **kwargs)


class OptionalEnumConfigOption(ConfigOptionDescriptor[Optional[EnumTy]], typing.Generic[EnumTy]):
    def __init__(
        self,
        name: str,
        help: str,
        default: Union[
            Optional[EnumTy],
            ComputedDefaultValue[Optional[EnumTy]],
            Callable[[typing.Any, typing.Any], Optional[EnumTy]],
        ] = None,
        *,
        kind: type[EnumTy],
        **kwargs,
    ):
        super().__init__(name, help, default, kind=kind, **kwargs)


class IntConfigOption(ConfigOptionDescriptor[int]):
    def __init__(
        self,
        name: str,
        help: str,
        default: Union[int, ComputedDefaultValue[int], Callable[[typing.Any, typing.Any], int]],
        **kwargs,
    ):
        super().__init__(name, help, default, kind=int, **kwargs)


class OptionalIntConfigOption(ConfigOptionDescriptor[Optional[int]]):
    def __init__(
        self,
        name: str,
        help: str,
        default: Union[
            Optional[int], ComputedDefaultValue[Optional[int]], Callable[[typing.Any, typing.Any], Optional[int]]
        ] = None,
        **kwargs,
    ):
        super().__init__(name, help, default, kind=int, **kwargs)


class FloatConfigOption(ConfigOptionDescriptor[float]):
    def __init__(
        self,
        name: str,
        help: str,
        default: Union[float, ComputedDefaultValue[float], Callable[[typing.Any, typing.Any], float]],
        **kwargs,
    ):
        super().__init__(name, help, default, kind=float, **kwargs)


class OptionalFloatConfigOption(ConfigOptionDescriptor[Optional[float]]):
    def __init__(
        self,
        name: str,
        help: str,
        default: Union[
            Optional[float], ComputedDefaultValue[Optional[float]], Callable[[typing.Any, typing.Any], Optional[float]]
        ] = None,
        **kwargs,
    ):
        super().__init__(name, help, default, kind=float, **kwargs)


class PathConfigOption(ConfigOptionDescriptor[Path]):
    def __init__(
        self,
        name: str,
        help: str,
        default: Union[Path, ComputedDefaultValue[Path], Callable[[typing.Any, typing.Any], Path]],
        **kwargs,
    ):
        super().__init__(name, help, default, kind=Path, **kwargs)


class OptionalPathConfigOption(ConfigOptionDescriptor[Optional[Path]]):
    def __init__(
        self,
        name: str,
        help: str,
        default: Union[
            Optional[Path], ComputedDefaultValue[Optional[Path]], Callable[[typing.Any, typing.Any], Optional[Path]]
        ] = None,
        *,
        kind: Union[type[Path], Callable[[str], Path]] = Path,
        **kwargs,
    ):
        super().__init__(name, help, default, kind=kind, **kwargs)


class StringConfigOption(ConfigOptionDescriptor[str]):
    def __init__(
        self,
        name: str,
        help: str,
        default: Union[str, ComputedDefaultValue[str], Callable[[typing.Any, typing.Any], str]],
        **kwargs,
    ):
        super().__init__(name, help, default, kind=str, **kwargs)


class OptionalStringConfigOption(ConfigOptionDescriptor[Optional[str]]):
    def __init__(
        self,
        name: str,
        help: str,
        default: Union[
            str, ComputedDefaultValue[Optional[str]], Callable[[typing.Any, typing.Any], Optional[str]], None
        ] = None,
        **kwargs,
    ):
        super().__init__(name, help, default, kind=str, **kwargs)


class ListConfigOption(ConfigOptionDescriptor[list[T]], typing.Generic[T]):
    @typing.overload
    def __init__(
        self: "ListConfigOption[str]",
        name: str,
        help: str,
        default: Union[
            Optional[list[str]], ComputedDefaultValue[list[str]], Callable[[typing.Any, typing.Any], list[str]]
        ] = None,
        *,
        element_type: type[str] = str,
        **kwargs,
    ) -> None: ...

    @typing.overload
    def __init__(
        self,
        name: str,
        help: str,
        default: Union[
            Optional[list[T]], ComputedDefaultValue[list[T]], Callable[[typing.Any, typing.Any], list[T]]
        ] = None,
        *,
        element_type: Union[type[T], Callable[[str], T]],
        **kwargs,
    ) -> None: ...

    def __init__(
        self,
        name: str,
        help: str,
        default: Union[
            Optional[list[T]], ComputedDefaultValue[list[T]], Callable[[typing.Any, typing.Any], list[T]]
        ] = None,
        *,
        element_type=str,
        **kwargs,
    ) -> None:
        super().__init__(
            name,
            help,
            [] if default is None else default,
            kind=element_type,
            is_list=True,
            **kwargs,
        )
