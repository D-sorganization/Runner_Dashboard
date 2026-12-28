"""FakeRM must own module discovery even with a competing checkout on PYTHONPATH (#5504)."""

from importlib.machinery import PathFinder
from pathlib import Path

import pytest
from coordination_fake_rm import SCRIPTS, FakeRM


@pytest.mark.parametrize(
    ("package", "module"),
    [*(("scripts", name) for name in SCRIPTS), ("shared_scripts", "agent_identity")],
)
def test_fake_checkout_owns_module(tmp_path: Path, package: str, module: str) -> None:
    fake = FakeRM(tmp_path / "rm")
    inherited = tmp_path / "inherited" / package
    inherited.mkdir(parents=True)
    (inherited / "__init__.py").touch()
    (inherited / f"{module}.py").touch()

    # Model cwd followed by PYTHONPATH without importing either checkout or consulting sys.modules.
    parent = PathFinder.find_spec(package, [str(fake.root), str(inherited.parent)])
    assert parent is not None and parent.submodule_search_locations is not None
    locations = parent.submodule_search_locations
    spec = PathFinder.find_spec(f"{package}.{module}", locations)
    assert spec is not None
    assert spec.origin == str(fake.root / package / f"{module}.py")

    if package == "shared_scripts":
        fake.set_roster(None)
        assert PathFinder.find_spec("shared_scripts.agent_identity", locations) is None
