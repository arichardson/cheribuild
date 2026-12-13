import inspect
import re
from pathlib import Path

import pytest

from .setup_mock_chericonfig import setup_mock_chericonfig
from pycheribuild.config.chericonfig import CheriConfig
from pycheribuild.config.compilation_targets import CompilationTargets
from pycheribuild.config.computed_default_value import ComputedDefaultValue
from pycheribuild.config.config_loader_base import ConfigOptionBase
from pycheribuild.config.target_info import BasicCompilationTargets, DefaultInstallDir
from pycheribuild.processutils import CompilerInfo
from pycheribuild.projects.cmake_project import CMakeProject
from pycheribuild.projects.cross.busybox import BuildBusyBox
from pycheribuild.projects.repository import ExternallyManagedSourceRepository
from pycheribuild.projects.simple_project import (
    BoolConfigOption,
    ConfigOptionDescriptor,
    IntConfigOption,
    SimpleProject,
)
from pycheribuild.targets import target_manager


def test_add_cmake_option():
    class TestCMakeProject(CMakeProject):
        target = "fake-cmake-project"
        repository = ExternallyManagedSourceRepository()
        default_install_dir = DefaultInstallDir.DO_NOT_INSTALL

    def add_options_test(expected, **kwargs):
        test_project.add_cmake_options(**kwargs)
        assert test_project.configure_args == expected
        test_project.configure_args.clear()  # reset for next test

    config: CheriConfig = setup_mock_chericonfig()
    target_manager.reset()
    test_project = TestCMakeProject(config, crosscompile_target=BasicCompilationTargets.NATIVE_NON_PURECAP)
    assert test_project.configure_args == ["-GNinja"]
    test_project.configure_args.clear()  # reset for next test

    # Test adding various types of options:
    add_options_test(["-DSTR_OPTION=abc"], STR_OPTION="abc")
    add_options_test(["-DINT_OPTION=2"], INT_OPTION=2)
    add_options_test(["-DBOOL_OPTION1=TRUE", "-DBOOL_OPTION2=FALSE"], BOOL_OPTION1=True, BOOL_OPTION2=False)
    add_options_test(["-DPATH_OPTION=/some/path"], PATH_OPTION=Path("/some/path"))
    # Lists need to be converted manually
    with pytest.raises(TypeError, match=re.escape("Unsupported type <class 'list'>: ['a', 'b', 'c']")):
        add_options_test(
            ["-DLIST_OPTION_1=a;b;c", "-DLIST_OPTION_2=a", "-DLIST_OPTION_3="],
            LIST_OPTION_1=["a", "b", "c"],
            LIST_OPTION_2=["a"],
            LIST_OPTION_3=[],
        )
    # Floats need to be converted manually
    with pytest.raises(TypeError, match=re.escape("Unsupported type <class 'float'>: 0.1")):
        add_options_test([], FLOAT_OPTION=0.1)
    # Check that tuples and bytes are rejected
    with pytest.raises(TypeError, match=re.escape("Unsupported type <class 'bytes'>: b'abc'")):
        add_options_test([], BYTE_OPTION=b"abc")
    with pytest.raises(TypeError, match=re.escape("Unsupported type <class 'tuple'>: ('abc',)")):
        add_options_test([], TUPLE_OPTION=("abc",))


def test_get_matching_binutil_homebrew(monkeypatch):
    # Check that get_matching_binutil() handles the new homebrew split installation.
    config = setup_mock_chericonfig()

    info = CompilerInfo(
        path=Path("/opt/homebrew/Cellar/llvm/22.1.6/bin/clang-22"),
        compiler="clang",
        version=(22, 1, 6),
        version_str="clang version 22.1.6",
        default_target="arm64-apple-darwin",
        config=config,
    )

    def mock_exists(self):
        if str(self) == "/opt/homebrew/Cellar/lld/22.1.6/bin/ld.lld":
            return True
        return False

    monkeypatch.setattr(Path, "exists", mock_exists)

    res = info.get_matching_binutil("ld.lld")
    assert res == Path("/opt/homebrew/Cellar/lld/22.1.6/bin/ld.lld")


def test_mixin_and_overridden_config_options():
    """
    Verify that config option descriptors declared in mixin classes are correctly
    registered on target subclasses, and that any options overridden as static
    fixed values in concrete classes are successfully skipped and pruned.
    """

    class TestOptionMixin:
        mixin_option = BoolConfigOption("mixin-option", help="Mixin Option", default=True)

    class TestBaseProject(SimpleProject):
        target = "test-base-project"
        repository = ExternallyManagedSourceRepository()
        default_install_dir = DefaultInstallDir.DO_NOT_INSTALL

        base_option = BoolConfigOption("base-option", help="Base Option", default=False)

        def process(self):
            pass

    class TestConcreteProject(TestOptionMixin, TestBaseProject):
        target = "test-concrete-project"
        base_option = True

    class TestOverrideMixinProject(TestOptionMixin, TestBaseProject):
        target = "test-override-mixin-project"
        mixin_option = False

    config: CheriConfig = setup_mock_chericonfig()
    target_manager.reset()

    assert isinstance(inspect.getattr_static(TestConcreteProject, "mixin_option"), ConfigOptionDescriptor)
    assert isinstance(inspect.getattr_static(TestConcreteProject, "base_option"), bool)
    assert inspect.getattr_static(TestConcreteProject, "base_option") is True

    assert isinstance(inspect.getattr_static(TestOverrideMixinProject, "mixin_option"), bool)
    assert inspect.getattr_static(TestOverrideMixinProject, "mixin_option") is False

    assert "mixin_option" in TestConcreteProject._local_config_options
    assert isinstance(TestConcreteProject._local_config_options["mixin_option"], ConfigOptionDescriptor)

    assert "mixin_option" not in TestOverrideMixinProject._local_config_options
    assert "base_option" not in TestConcreteProject._local_config_options

    instance = TestConcreteProject(config, crosscompile_target=BasicCompilationTargets.NATIVE_NON_PURECAP)
    assert isinstance(instance._get_config_option("mixin_option"), ConfigOptionBase)
    assert instance.mixin_option is True
    assert instance.base_option is True

    instance_override = TestOverrideMixinProject(config, crosscompile_target=BasicCompilationTargets.NATIVE_NON_PURECAP)
    assert instance_override.mixin_option is False


def test_conditional_config_options():
    """
    Verify that options defined with an extra_condition are correctly skipped
    during options registration on targets where the condition is not met.
    """
    target_manager.reset()
    config: CheriConfig = setup_mock_chericonfig()

    class TestMultiArchProject(SimpleProject):
        target = "test-multiarch-project"
        repository = ExternallyManagedSourceRepository()
        default_install_dir = DefaultInstallDir.DO_NOT_INSTALL
        _supported_architectures = (CompilationTargets.NATIVE, CompilationTargets.CHERIBSD_RISCV_XCHERI_PURECAP)

        cond_option = IntConfigOption(
            "cond-option",
            default=1234,
            help="Condition Option",
            extra_condition=lambda cls, xtarget: xtarget.is_native(),
        )

        computed_option = IntConfigOption(
            "computed-option",
            default=ComputedDefaultValue(
                lambda config, proj: 9999 if "native" in proj.target else 1111,
                "description",
            ),
            help="Computed Option",
            extra_condition=lambda cls, xtarget: xtarget.is_native(),
        )

        def process(self):
            pass

    for target in target_manager.targets(config):
        if issubclass(target.project_class, TestMultiArchProject):
            target.setup_config_options(config.loader)

    assert "cond_option" in TestMultiArchProject._local_config_options

    # Verify that the options are registered in the config loader for native, but not for cross
    native_target_name = TestMultiArchProject.get_target_name(CompilationTargets.NATIVE)
    cross_target_name = TestMultiArchProject.get_target_name(CompilationTargets.CHERIBSD_RISCV_XCHERI_PURECAP)
    assert native_target_name + "/cond-option" in config.loader.options
    assert cross_target_name + "/cond-option" not in config.loader.options
    assert native_target_name + "/computed-option" in config.loader.options
    assert cross_target_name + "/computed-option" not in config.loader.options

    # Verify type of the field (should remain ConfigOptionDescriptor, with an option only for native)
    opt = inspect.getattr_static(TestMultiArchProject, "cond_option")
    assert isinstance(opt, ConfigOptionDescriptor)
    assert isinstance(opt._get_option(TestMultiArchProject, CompilationTargets.NATIVE, config.loader), ConfigOptionBase)
    assert (
        opt._get_option(TestMultiArchProject, CompilationTargets.CHERIBSD_RISCV_XCHERI_PURECAP, config.loader) is None
    )

    computed_opt = inspect.getattr_static(TestMultiArchProject, "computed_option")
    assert isinstance(computed_opt, ConfigOptionDescriptor)
    assert isinstance(
        computed_opt._get_option(TestMultiArchProject, CompilationTargets.NATIVE, config.loader), ConfigOptionBase
    )
    assert (
        computed_opt._get_option(TestMultiArchProject, CompilationTargets.CHERIBSD_RISCV_XCHERI_PURECAP, config.loader)
        is None
    )

    instance_cond = TestMultiArchProject(config, crosscompile_target=CompilationTargets.NATIVE)
    assert isinstance(instance_cond.cond_option, int)
    assert instance_cond.cond_option == 1234  # default value
    assert instance_cond.computed_option == 9999

    instance_cross = TestMultiArchProject(config, crosscompile_target=CompilationTargets.CHERIBSD_RISCV_XCHERI_PURECAP)
    assert isinstance(instance_cross.cond_option, int)
    assert instance_cross.cond_option == 1234  # default value evaluated via descriptor
    # computed default evaluated dynamically via descriptor and different per-instance
    assert instance_cross.computed_option == 1111


def test_subclass_option_inheritance_from_concrete_parent(tmp_path):
    config = setup_mock_chericonfig(tmp_path)

    class ParentConcreteProject(CMakeProject):
        target = "parent-concrete"
        repository = ExternallyManagedSourceRepository()
        default_install_dir = DefaultInstallDir.DO_NOT_INSTALL
        _supported_architectures = (CompilationTargets.NATIVE,)

        parent_option = IntConfigOption(
            "parent-option",
            default=100,
            help="Parent Option",
        )

        def process(self):
            pass

    class ChildConcreteProject(ParentConcreteProject):
        target = "child-concrete"
        _supported_architectures = (CompilationTargets.NATIVE,)

        def process(self):
            pass

    # Options are registered lazily on demand when accessed
    assert "parent-concrete/parent-option" not in config.loader.options
    assert "child-concrete/parent-option" not in config.loader.options

    parent_instance = ParentConcreteProject(config, crosscompile_target=CompilationTargets.NATIVE)
    child_instance = ChildConcreteProject(config, crosscompile_target=CompilationTargets.NATIVE)
    assert parent_instance.parent_option == 100
    assert child_instance.parent_option == 100

    # Both parent and child target classes should now have their respective option registered in the config loader
    assert "parent-concrete/parent-option" in config.loader.options
    assert "child-concrete/parent-option" in config.loader.options


def test_subclass_reenables_conditional_option_and_disabled_default(tmp_path):
    target_manager.reset()
    config = setup_mock_chericonfig(tmp_path)

    class DisabledParentProject(SimpleProject):
        target = "disabled-parent"
        _supported_architectures = (CompilationTargets.NATIVE,)
        enable_feature: bool = False

        feature_flag = BoolConfigOption(
            "feature-flag",
            default=True,
            disabled_default=False,
            extra_condition=lambda cls, _: cls.enable_feature,
            help="Conditional bool option",
        )

        def process(self):
            pass

    class EnabledChildProject(DisabledParentProject):
        target = "enabled-child"
        _supported_architectures = (CompilationTargets.NATIVE,)
        enable_feature = True

    DisabledParentProject.setup_config_options(CompilationTargets.NATIVE, config.loader)
    EnabledChildProject.setup_config_options(CompilationTargets.NATIVE, config.loader)

    assert "disabled-parent/feature-flag" not in config.loader.options
    assert "enabled-child/feature-flag" in config.loader.options
    opt = inspect.getattr_static(DisabledParentProject, "feature_flag")
    assert isinstance(opt, ConfigOptionDescriptor)
    assert opt._get_option(DisabledParentProject, CompilationTargets.NATIVE, config.loader) is None
    assert isinstance(opt._get_option(EnabledChildProject, CompilationTargets.NATIVE, config.loader), ConfigOptionBase)

    parent_inst = DisabledParentProject(config, crosscompile_target=CompilationTargets.NATIVE)
    child_inst = EnabledChildProject(config, crosscompile_target=CompilationTargets.NATIVE)
    assert parent_inst.feature_flag is False
    assert child_inst.feature_flag is True


def test_busybox_collect_initramfs_paths(tmp_path: Path):
    # (relative_path, should_include_in_initramfs)
    files = (
        ("boot/Image", False),
        ("include/stdio.h", False),
        ("usr/include/linux/types.h", False),
        ("opt/cheri-os-test/include/cheriostest.h", False),
        ("lib/pkgconfig/libxo.pc", False),
        ("usr/local/lib/cmake/foo/foo-config.cmake", False),
        ("usr/local/share/man/man1/foo.1", False),
        ("lib/libc.a", False),
        ("lib/libc.so", True),
        ("bin/busybox", True),
        ("opt/cheri-os-test/bin/cheri_os_test", True),
        ("init", True),
    )
    for rel_file, _ in files:
        p = tmp_path / rel_file
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("test")

    collected = set(BuildBusyBox.collect_initramfs_paths(tmp_path))
    for rel_file, should_include in files:
        assert (rel_file in collected) == should_include, rel_file


def test_cheribsd_spawn_expect_does_not_forward_pretend_result(monkeypatch):
    root = Path(__file__).resolve().parent.parent
    monkeypatch.syspath_prepend(str(root / "3rdparty/ptyprocess"))
    monkeypatch.syspath_prepend(str(root / "3rdparty/pexpect"))

    from pycheribuild.boot_cheribsd import CheriBSDInstance, CheriBSDSpawnMixin, PretendSpawn
    from pycheribuild.utils import ConfigBase

    cfg = ConfigBase(pretend=False, verbose=False, quiet=True, force=False)
    child = CheriBSDInstance(
        CompilationTargets.CHERIBSD_RISCV_XCHERI_PURECAP,
        "/bin/sh",
        ["-c", "printf 'hello\\nworld\\n'"],
        config=cfg,
        encoding="utf-8",
        timeout=5,
    )
    try:
        assert child.expect(["hello"], pretend_result=0, log_patterns=False) == 0
        assert child.expect_exact(["world"], pretend_result=0, log_patterns=False) == 0
    finally:
        child.close()

    class _PretendMixinSpawn(CheriBSDSpawnMixin, PretendSpawn):
        pass

    pretend_child = _PretendMixinSpawn("echo", ["unused"])
    try:
        assert pretend_child.expect(["a", "b"], pretend_result=1, log_patterns=False) == 1
        assert pretend_child.expect_exact(["a", "b"], pretend_result=1, log_patterns=False) == 1
    finally:
        pretend_child.close()
