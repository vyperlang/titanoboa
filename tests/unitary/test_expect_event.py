import pytest

import boa

TOKEN = """
event Transfer:
    sender: indexed(address)
    receiver: indexed(address)
    value: uint256

event Paused:
    pass

@deploy
def __init__(supply: uint256):
    log Transfer(sender=empty(address), receiver=msg.sender, value=supply)

@external
def transfer(receiver: address, amount: uint256):
    log Transfer(sender=msg.sender, receiver=receiver, value=amount)

@external
def pause():
    log Paused()

@external
def transfer_and_revert(receiver: address, amount: uint256):
    log Transfer(sender=msg.sender, receiver=receiver, value=amount)
    raise "nope"

@external
def noop():
    pass
"""

CALLER = """
interface Token:
    def transfer(receiver: address, amount: uint256): nonpayable
    def transfer_and_revert(receiver: address, amount: uint256): nonpayable

@external
def forward(token: address, receiver: address, amount: uint256):
    extcall Token(token).transfer(receiver, amount)

@external
def swallow(token: address, receiver: address, amount: uint256):
    success: bool = raw_call(
        token,
        abi_encode(
            receiver,
            amount,
            method_id=method_id("transfer_and_revert(address,uint256)"),
        ),
        revert_on_failure=False,
    )
    assert not success
"""


@pytest.fixture
def token():
    return boa.loads(TOKEN, 100)


@pytest.fixture
def receiver():
    return boa.env.generate_address()


def test_name_only(token, receiver):
    with boa.env.expect_event("Transfer"):
        token.transfer(receiver, 1)


def test_event_without_fields(token):
    with boa.env.expect_event("Paused"):
        token.pause()


def test_kwargs(token, receiver):
    with boa.env.expect_event("Transfer", receiver=receiver, value=1):
        token.transfer(receiver, 1)


def test_positional_args(token, receiver):
    with boa.env.expect_event("Transfer", boa.env.eoa, receiver, 1):
        token.transfer(receiver, 1)


def test_positional_and_keyword_args(token, receiver):
    with boa.env.expect_event("Transfer", boa.env.eoa, value=1):
        token.transfer(receiver, 1)


def test_field_names_from_the_abi():
    # namedtuple would rename this one
    contract = boa.loads(
        """
event Foo:
    _value: uint256

@external
def foo():
    log Foo(_value=1)
"""
    )
    with boa.env.expect_event("Foo", _value=1):
        contract.foo()


def test_emitting_address(token, receiver):
    other = boa.loads(TOKEN, 100)

    with boa.env.expect_event("Transfer", address=token.address):
        token.transfer(receiver, 1)

    with pytest.raises(ValueError, match="Transfer"):
        with boa.env.expect_event("Transfer", address=token.address):
            other.transfer(receiver, 1)


def test_any_computation_in_the_block(token, receiver):
    # get_logs() on the contract would only see the last call
    with boa.env.expect_event("Transfer", value=1):
        token.noop()
        token.transfer(receiver, 1)
        token.transfer(receiver, 2)
        token.noop()


def test_constructor_event():
    with boa.env.expect_event("Transfer", value=7):
        boa.loads(TOKEN, 7)


def test_event_from_child_call(token, receiver):
    caller = boa.loads(CALLER)
    with boa.env.expect_event("Transfer", sender=caller.address, value=1):
        caller.forward(token, receiver, 1)


def test_not_emitted(token):
    with pytest.raises(ValueError, match="Transfer"):
        with boa.env.expect_event("Transfer"):
            token.noop()


@pytest.mark.parametrize(
    "args,kwargs",
    [
        ((), {"value": 2}),
        ((), {"no_such_field": 1}),
        (("0x0000000000000000000000000000000000000000",), {}),
        ((1, 2, 3, 4), {}),
    ],
)
def test_args_do_not_match(token, receiver, args, kwargs):
    # the message shows what was emitted instead
    with pytest.raises(ValueError, match=r"value=1\)"):
        with boa.env.expect_event("Transfer", *args, **kwargs):
            token.transfer(receiver, 1)


def test_message_lists_events_in_order(token, receiver):
    with pytest.raises(ValueError, match="value=3.*value=1.*value=2"):
        with boa.env.expect_event("Paused"):
            token.transfer(receiver, 3)
            token.transfer(boa.env.eoa, 1)
            token.transfer(receiver, 2)


def test_args_must_match_one_event(token, receiver):
    other = boa.env.generate_address()
    with pytest.raises(ValueError):
        with boa.env.expect_event("Transfer", receiver=receiver, value=2):
            token.transfer(receiver, 1)
            token.transfer(other, 2)


def test_events_outside_the_block_do_not_count(token, receiver):
    token.transfer(receiver, 1)
    with pytest.raises(ValueError):
        with boa.env.expect_event("Transfer"):
            pass
        token.transfer(receiver, 1)


def test_reverted_call_does_not_count(token, receiver):
    with pytest.raises(ValueError, match="Transfer"):
        with boa.env.expect_event("Transfer"):
            with boa.reverts("nope"):
                token.transfer_and_revert(receiver, 1)


def test_reverted_child_call_does_not_count(token, receiver):
    caller = boa.loads(CALLER)
    with pytest.raises(ValueError, match="Transfer"):
        with boa.env.expect_event("Transfer"):
            caller.swallow(token, receiver, 1)


def test_simulated_call_does_not_count(token, receiver):
    with pytest.raises(ValueError, match="Transfer"):
        with boa.env.expect_event("Transfer"):
            token.transfer(receiver, 1, simulate=True)


def test_error_in_the_block_is_not_hidden(token, receiver):
    with boa.reverts("nope"):
        with boa.env.expect_event("Transfer"):
            token.transfer_and_revert(receiver, 1)


def test_nested_blocks(token, receiver):
    with boa.env.expect_event("Paused"):
        with boa.env.expect_event("Transfer"):
            token.transfer(receiver, 1)
            token.pause()

    with pytest.raises(ValueError, match="Paused"):
        with boa.env.expect_event("Transfer"):
            with boa.env.expect_event("Paused"):
                token.transfer(receiver, 1)


def test_unknown_contract_is_skipped(token, receiver):
    unknown, _ = boa.env.deploy_code(bytecode=token.compiler_data.bytecode + bytes(32))
    with boa.env.expect_event("Transfer"):
        boa.env.raw_call(unknown, data=token.pause.prepare_calldata())
        token.transfer(receiver, 1)

    with pytest.raises(ValueError, match="RawLogEntry"):
        with boa.env.expect_event("Paused"):
            boa.env.raw_call(unknown, data=token.pause.prepare_calldata())
