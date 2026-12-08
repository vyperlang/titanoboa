import pytest

import boa

FOO_CONTRACT = """
@external
def foo() -> uint256:
    return 5
"""

FOO_INTERFACE = """
@external
def foo() -> uint256:
    ...
"""


@pytest.fixture
def foo_contract():
    return boa.loads(FOO_CONTRACT)


@pytest.fixture
def foo_interface(foo_contract):
    return boa.loads_vyi(FOO_INTERFACE).at(foo_contract.address)


# from file
@pytest.fixture
def foo_interface2(foo_contract, tmp_path):
    p = tmp_path / "foo.vyi"
    with p.open("w") as f:
        f.write(FOO_INTERFACE)
    return boa.load_vyi(p).at(foo_contract.address)


def test_foo_interface(foo_interface):
    assert foo_interface.foo() == 5


def test_foo_interface2(foo_interface2):
    assert foo_interface2.foo() == 5


IMPORTED_INTERFACE_CONTRACT = """
import IFoo{alias}

x: public({name})

@deploy
def __init__(a: address):
    self.x = {name}(a)

@internal
@view
def bar() -> {name}:
    return self.x
"""


@pytest.mark.parametrize("alias,name", [("", "IFoo"), (" as Bar", "Bar")])
def test_eval_imported_interface(tmp_path, monkeypatch, alias, name):
    # regression test for GH issue #316
    (tmp_path / "IFoo.vyi").write_text(FOO_INTERFACE)
    p = tmp_path / "main.vy"
    p.write_text(IMPORTED_INTERFACE_CONTRACT.format(alias=alias, name=name))

    monkeypatch.chdir(tmp_path)
    target = boa.env.generate_address()
    c = boa.load(p, target)

    assert c.eval("self.x") == target
    assert c.eval("self.bar()") == target


def test_eval_imported_module_struct(tmp_path, monkeypatch):
    # user types from an imported module must be qualified by the module name
    (tmp_path / "lib.vy").write_text("struct S:\n    a: uint256\n")
    p = tmp_path / "main.vy"
    p.write_text(
        """
import lib

x: lib.S
y: DynArray[lib.S, 2]

@deploy
def __init__():
    self.x.a = 7
    self.y.append(self.x)
"""
    )

    monkeypatch.chdir(tmp_path)
    c = boa.load(p)

    assert c.eval("self.x").a == 7
    assert c.eval("self.y")[0].a == 7
