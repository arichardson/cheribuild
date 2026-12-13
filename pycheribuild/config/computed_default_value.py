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
import typing
from typing import Callable, Union

T = typing.TypeVar("T")
if typing.TYPE_CHECKING:  # no-combine
    from typing import Optional  # no-combine

    from ..config.target_info import CrossCompileTarget  # no-combine
    from ..projects.simple_project import SimpleProject  # no-combine
    from ..utils import ConfigBase  # no-combine

    ConfigTy = typing.TypeVar("ConfigTy", bound=ConfigBase)  # no-combine
    ProjectTy = typing.TypeVar("ProjectTy", bound=SimpleProject)  # no-combine


class ComputedDefaultValue(typing.Generic[T]):
    def __init__(
        self,
        function: "Callable[[ConfigTy, ProjectTy], T]",
        as_string: "Union[str, Callable[[type[ProjectTy], Optional[CrossCompileTarget]], str]]",
        as_readme_string: "Union[str, Callable[[type[ProjectTy], Optional[CrossCompileTarget]], str], None]" = None,
    ):
        self.function: Callable[[typing.Any, typing.Any], T] = function
        self.as_string: Union[str, Callable[[typing.Any, typing.Any], str]] = as_string
        self.as_readme_string: Union[str, Callable[[typing.Any, typing.Any], str], None] = as_readme_string

    def get_as_string(self, owner_cls: typing.Any, xtarget: typing.Any = None) -> str:
        return self.as_string if isinstance(self.as_string, str) else self.as_string(owner_cls, xtarget)

    def get_as_readme_string(self, owner_cls: typing.Any, xtarget: typing.Any = None) -> str:
        if self.as_readme_string is None:
            return self.get_as_string(owner_cls, xtarget)
        return (
            self.as_readme_string
            if isinstance(self.as_readme_string, str)
            else self.as_readme_string(owner_cls, xtarget)
        )

    @classmethod
    def from_class_attr(cls, attr_name: str) -> "ComputedDefaultValue[T]":
        def _get(obj: typing.Any) -> "ComputedDefaultValue[T]":
            val = getattr(obj, attr_name)
            assert isinstance(val, ComputedDefaultValue), f"{obj}.{attr_name} is not a ComputedDefaultValue: {val!r}"
            return val

        return cls(
            function=lambda config, proj: _get(proj)(config, proj),
            as_string=lambda owner_cls, xtarget: _get(owner_cls).get_as_string(owner_cls, xtarget),
            as_readme_string=lambda owner_cls, xtarget: _get(owner_cls).get_as_readme_string(owner_cls, xtarget),
        )

    def __call__(self, config, obj) -> T:
        return self.function(config, obj)

    def __repr__(self) -> str:
        return "{ComputedDefault:" + str(self.as_string) + "}"
