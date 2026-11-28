from pathlib import Path

import pytest

import boa
from boa import BoaError

FIXTURES = Path(__file__).parent / "fixtures"


def _deploy(filename):
    # HashMap writes are traced per address and the traces outlive test
    # isolation, so deploy away from the default address other tests reuse
    return boa.load(FIXTURES / filename, override_address=boa.env.generate_address())


@pytest.fixture
def contract():
    return _deploy("module_storage_main.vy")


@pytest.fixture
def sender():
    return boa.env.generate_address()


def test_modules_exposed_under_alias(contract):
    # attribute names are the import aliases, not the module file names
    assert set(vars(contract._storage)) == {"value", "mid"}
    assert set(vars(contract._storage.mid)) == {"value", "leaf", "user"}


def test_stateless_module_is_skipped(contract):
    # `initializes: stateless` is in the module tree, but it has no storage
    assert not hasattr(contract._storage, "stateless")


def test_nonreentrant_key_is_not_exposed(contract):
    layout = contract.compiler_data.storage_layout["storage_layout"]
    assert "$.nonreentrant_key" in layout  # sanity check on the fixture
    assert not any(k.startswith("$") for k in vars(contract._storage))


def test_used_module_is_not_duplicated(contract):
    # `user` only `uses:` leaf; leaf's storage lives where it is initialized
    assert set(vars(contract._storage.mid.user)) == {"value"}


def test_module_without_own_storage(sender):
    # `wrapper` declares no variables, but initializes `leaf`, which does
    contract = _deploy("module_storage_wrapper_main.vy")
    with boa.env.prank(sender):
        contract.poke(5)

    assert set(vars(contract._storage)) == {"wrapper"}
    assert set(vars(contract._storage.wrapper)) == {"leaf"}
    assert contract._storage.wrapper.leaf.value.get() == 5
    assert contract._storage.wrapper.leaf.balances.get() == {sender: 5}


def test_unset_module_storage(contract):
    assert contract._storage.mid.value.get() == 0
    assert contract._storage.mid.leaf.value.get() == 0
    assert contract._storage.mid.leaf.balances.get() == {}


def test_module_storage_values(contract, sender):
    with boa.env.prank(sender):
        contract.poke(3)

    # `value` is declared in four places and each one is kept separate
    assert contract._storage.value.get() == 6
    assert contract._storage.mid.value.get() == 30
    assert contract._storage.mid.leaf.value.get() == 3
    assert contract._storage.mid.user.value.get() == 4

    assert contract._storage.mid.leaf.balances.get() == {sender: 3}


def test_module_storage_slots(contract):
    layout = contract.compiler_data.storage_layout["storage_layout"]
    mid = contract._storage.mid

    assert mid.value.slot == layout["mid"]["value"]["slot"]
    assert mid.leaf.value.slot == layout["mid"]["leaf"]["value"]["slot"]
    assert mid.leaf.balances.slot == layout["mid"]["leaf"]["balances"]["slot"]
    assert mid.user.value.slot == layout["mid"]["user"]["value"]["slot"]


def test_module_storage_dump(contract, sender):
    with boa.env.prank(sender):
        contract.poke(3)

    dump = contract._storage.dump()

    assert dump["value"] == 6
    assert dump["mid"].fn_name == "mid"
    assert dump["mid"]["leaf"]["balances"] == {sender: 3}
    assert "mid=<mid: value=30, leaf=<leaf: value=3," in repr(dump)


def test_module_storage_in_revert_message(contract):
    with pytest.raises(BoaError) as context:
        contract.poke_and_fail(3)

    assert "<leaf: value=3," in str(context.value)
    assert "<user: value=4>" in str(context.value)
