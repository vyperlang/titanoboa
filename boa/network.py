# an Environment which interacts with a real (prod or test) chain
import contextlib
import time
import warnings
from collections.abc import Callable
from dataclasses import dataclass
from functools import cached_property
from math import ceil

from eth_account import Account
from requests.exceptions import HTTPError

from boa.deployments import Deployment, get_deployments_db
from boa.environment import Env, _AddressType
from boa.rpc import (
    RPC,
    EthereumRPC,
    RPCError,
    fixup_dict,
    to_bytes,
    to_hex,
    to_int,
    trim_dict,
)
from boa.util.abi import Address
from boa.verifiers import get_verification_bundle

# EIP-2935: Serve historical block hashes from state
# This bytecode is deployed at 0x0000F90827F1C53a10cb7A02335B175320002935 in Prague
EIP_2935_BYTECODE = (
    "3373fffffffffffffffffffffffffffffffffffffffe14604657602036036042"
    "575f35600143038111604257611fff81430311604257611fff9006545f526020"
    "5ff35b5f5ffd5b5f35611fff60014303065500"
)
EIP_2935_CONTRACT_ADDRESS = "0x0000F90827F1C53a10cb7A02335B175320002935"


class TraceObject:
    def __init__(self, raw_trace):
        self.raw_trace = raw_trace

    @cached_property
    def returndata(self):
        # per debug_traceTransaction, construct a fake computation.
        # hardhat/anvil only give structLogs, alchemy only gives callTracer.
        if "structLogs" in self.raw_trace:
            return self.raw_trace["returnValue"]
        else:
            return self.raw_trace.get("output", "0x")

    @cached_property
    def returndata_bytes(self):
        return to_bytes(self.returndata)

    @cached_property
    def is_error(self):
        if "structLogs" in self.raw_trace:
            return self.raw_trace["failed"]
        # we can have `"error": null` in the payload
        return self.raw_trace.get("error") is not None


class _EstimateGasFailed(Exception):
    pass


@dataclass(frozen=True)
class PriorityFeeContext:
    base_fee: int
    base_fee_estimate: int
    rpc_priority_fee: int
    chain_id: int


PriorityFeeStrategy = Callable[[PriorityFeeContext], int]


@dataclass
class TransactionSettings:
    # when calculating the base fee, the number of blocks N ahead
    # to compute a cap for the Nth block.
    # defaults to 5 (5 blocks ahead, pending block's baseFee * ~1.8)
    # but can be tweaked. if you get errors like
    # `boa.rpc.RPCError: -32000: err: max fee per gas less than block base fee`
    # try increasing the constant.
    # do not recommend setting below 0.
    base_fee_estimator_constant: int = 5

    # Optional strategy for EIP-1559 maxPriorityFeePerGas. Defaults to the RPC
    # value from eth_maxPriorityFeePerGas. More context fields can be exposed
    # in PriorityFeeContext as needed.
    priority_fee_strategy: PriorityFeeStrategy | None = None

    # amount of time to wait, in seconds before giving up on a transaction
    poll_timeout: float = 240.0

    # The block identifier to use in the call to `eth_estimateGas` for a
    # transaction. Defaults to "pending". Set to `None` to avoid adding
    # the block param at all.
    estimate_gas_block_identifier = "pending"


@dataclass
class ExternalAccount:
    address: Address
    _rpc: EthereumRPC

    def __post_init__(self):
        self.address = Address(self.address)

    def send_transaction(self, tx_data):
        txhash = self._rpc.fetch("eth_sendTransaction", [tx_data])
        # format to be the same as what BrowserSigner returns
        return {"hash": txhash}


class Capabilities:
    """
    Describes the capabilities of a chain (right now, EVM opcode support)
    """

    def __init__(self, rpc):
        self._rpc = rpc

    def _get_capability(self, hex_bytecode):
        try:
            self._rpc.fetch("eth_call", [{"to": None, "data": hex_bytecode}, "latest"])
            return True
        except RPCError:
            return False

    @cached_property
    def has_push0(self):
        # PUSH0
        return self._get_capability("0x5f")

    @cached_property
    def has_mcopy(self):
        # PUSH1 0 DUP1 DUP1 MCOPY
        return self._get_capability("0x600080805E")

    @cached_property
    def has_transient(self):
        # PUSH1 0 DUP1 TLOAD
        return self._get_capability("0x60005C")

    @cached_property
    def has_cancun(self):
        return self.has_shanghai and self.has_mcopy and self.has_transient

    @cached_property
    def has_shanghai(self):
        return self.has_push0

    @cached_property
    def has_prague(self):
        # Check if the EIP-2935 contract is deployed with the expected codehash
        # eth_getAccount returns account info including codeHash
        bytecode = self._rpc.fetch("eth_getCode", [EIP_2935_CONTRACT_ADDRESS, "latest"])
        # small amount of cleaning
        bytecode = bytecode.lower().removeprefix("0x")
        return bytecode == EIP_2935_BYTECODE

    def describe_capabilities(self):
        if not self.has_shanghai:
            return "pre-shanghai"
        if not self.has_cancun:
            return "shanghai"
        if not self.has_prague:
            return "cancun"
        return "prague"

    def check_evm_version(self, evm_version):
        if evm_version == "prague":
            return self.has_prague
        if evm_version == "cancun":
            return self.has_cancun
        if evm_version == "shanghai":
            return self.has_shanghai
        # don't care about pre-shanghai since there aren't really new
        # opcodes between constantinople and shanghai (and pre-constantinople
        # is no longer even supported by vyper compiler).
        return True


class NetworkEnv(Env):
    """
    An Env object which can be swapped in via `boa.set_env()`.
    It runs non-mutable (view or pure) functions via eth_call,
    mutable functions and contract creation via eth_sendRawTransaction.
    """

    # always prefetch state in network mode
    _fork_try_prefetch_state = True

    def __init__(
        self,
        rpc: str | RPC,
        nickname: str = None,
        accounts: dict[str, Account] = None,
        fork_try_prefetch_state=True,
        **kwargs,
    ):
        super().__init__(fork_try_prefetch_state, **kwargs)

        if isinstance(rpc, str):
            warnings.warn(
                "NetworkEnv(url) is deprecated. Use boa.set_network_env(url) instead.",
                stacklevel=2,
            )
            rpc = EthereumRPC(rpc)

        self._rpc: RPC = rpc

        self.nickname = nickname or rpc.name

        self._reset_fork()

        self._accounts = accounts or {}

        self.eoa = None

        self._gas_price = None

        self.tx_settings = TransactionSettings()
        self.capabilities = Capabilities(rpc)
        self._suppress_debug_tt = False

    @cached_property
    def _rpc_has_snapshot(self):
        try:
            snapshot_id = self._rpc.fetch("evm_snapshot", [])
            self._rpc.fetch("evm_revert", [snapshot_id])
            return True
        except (RPCError, HTTPError):
            return False

    # OVERRIDES
    @contextlib.contextmanager
    def anchor(self):
        if not self._rpc_has_snapshot:
            raise RuntimeError("RPC does not have `evm_snapshot` capability!")
        block_number = self.evm.patch.block_number
        snapshot_id = self._rpc.fetch("evm_snapshot", [])
        try:
            yield
            # note we cannot call super.anchor() because vm/accountdb fork
            # state is reset after every txn.
        finally:
            self._rpc.fetch("evm_revert", [snapshot_id])
            # wipe forked state
            self._reset_fork(block_number)

    # add account, or "Account-like" object. MUST expose
    # `sign_transaction` or `send_transaction` method!
    def add_account(self, account: Account, force_eoa=False):
        self._accounts[account.address] = account  # type: ignore
        if self.eoa is None or force_eoa:
            self.eoa = account.address  # type: ignore

    def add_accounts_from_rpc(self, rpc: str | EthereumRPC) -> None:
        if isinstance(rpc, str):
            rpc = EthereumRPC(rpc)

        # address strings, ex. ["0x0e5437b1b3448d22c07caed31e5bcdc4ec5284a9"]
        addresses = rpc.fetch("eth_accounts", [])
        if not addresses:
            # strip out content in the URL which might not want to get into logs
            warnings.warn(f"No accounts fetched from <{rpc.name}>!", stacklevel=2)
        for address in addresses:
            self.add_account(ExternalAccount(_rpc=rpc, address=address))  # type: ignore

    def set_eoa(self, eoa: Account) -> None:
        self.add_account(eoa, force_eoa=True)

    @classmethod
    def from_url(cls, url: str) -> "NetworkEnv":
        return cls(EthereumRPC(url))

    # overrides
    def get_gas_price(self) -> int:
        if self._gas_price is not None:
            return self._gas_price
        return to_int(self._rpc.fetch("eth_gasPrice", []))

    def get_eip1559_fee(self) -> tuple[str, str, str, str]:
        # returns: base_fee, max_priority_fee, max_fee, chain_id
        reqs = [
            ("eth_getBlockByNumber", ["latest", False]),
            ("eth_maxPriorityFeePerGas", []),
            ("eth_chainId", []),
        ]
        block_info, rpc_priority_fee, chain_id = self._rpc.fetch_multi(reqs)
        base_fee = to_int(block_info["baseFeePerGas"])

        # Each block increases the base fee by 1/8 at most.
        # here we have the next block's base fee, compute a cap for the
        # next N blocks here.
        blocks_ahead = self.tx_settings.base_fee_estimator_constant
        base_fee_estimate = ceil(base_fee * (9 / 8) ** blocks_ahead)

        max_priority_fee = self._priority_fee(
            base_fee=base_fee,
            base_fee_estimate=base_fee_estimate,
            rpc_priority_fee=to_int(rpc_priority_fee),
            chain_id=to_int(chain_id),
        )
        max_fee = to_hex(base_fee_estimate + max_priority_fee)
        return to_hex(base_fee_estimate), to_hex(max_priority_fee), max_fee, chain_id

    def _priority_fee(
        self,
        base_fee: int,
        base_fee_estimate: int,
        rpc_priority_fee: int,
        chain_id: int,
    ) -> int:
        strategy = self.tx_settings.priority_fee_strategy
        if strategy is None:
            return rpc_priority_fee

        context = PriorityFeeContext(
            base_fee=base_fee,
            base_fee_estimate=base_fee_estimate,
            rpc_priority_fee=rpc_priority_fee,
            chain_id=chain_id,
        )
        priority_fee = strategy(context)
        if not isinstance(priority_fee, int) or priority_fee < 0:
            raise ValueError("priority_fee_strategy must return a non-negative int")
        return priority_fee

    def get_static_fee(self) -> tuple[str, str]:
        # non eip-1559 transaction
        return tuple(self._rpc.fetch_multi([("eth_gasPrice", []), ("eth_chainId", [])]))

    def _check_sender(self, address: Address):
        if address is None:
            raise ValueError("No sender!")
        return address

    # OVERRIDES
    def execute_code(
        self,
        to_address,
        sender=None,
        gas=None,
        value=0,
        data=b"",
        override_bytecode=None,
        contract=None,
        is_modifying=True,
        simulate=False,
        ir_executor=None,  # maybe just have **kwargs to collect extra kwargs
    ):
        if is_modifying:
            # reset to latest block for code simulation
            self._reset_fork()

        # call execute_code for tracing side effects
        # note: we could get a perf improvement if we ran this in
        # the background while waiting on RPC network calls
        computation = super().execute_code(
            to_address=to_address,
            sender=sender,
            gas=gas,
            value=value,
            data=data,
            is_modifying=is_modifying,
            simulate=simulate,
            contract=contract,
        )

        sender = self._check_sender(self._get_sender(sender))

        hexdata = to_hex(data)

        eth_call = simulate or not is_modifying
        if not eth_call:
            try:
                txdata, receipt, trace = self._send_txn(
                    from_=sender, to=to_address, value=value, gas=gas, data=hexdata
                )
            except _EstimateGasFailed:
                # no need to actually run the txn.
                # caller will decide what to do with the error - probably revert

                # if not computation.is_error, either a bug in boa
                # or out of sync with node.
                assert computation.is_error
                return computation

            output = None
            if trace is not None:
                output = trace.returndata_bytes
                # gas_used = to_int(receipt["gasUsed"])

                # the node reverted but we didn't. consider this an
                # unrecoverable error and bail out
                if trace.is_error and not computation.is_error:
                    raise RuntimeError(
                        f"panic: local computation succeeded but node didnt: {trace}"
                    )

        else:
            args = fixup_dict(
                {
                    "from": sender,
                    "to": to_address,
                    "gas": gas,
                    "value": value,
                    "data": hexdata,
                }
            )
            returnvalue = self._rpc.fetch("eth_call", [args, "latest"])
            output = to_bytes(returnvalue)
            # we don't need to do the check for computation.is_error
            # because if the eth_call failed it would have just raised
            # an actual RPC error

        # returndata not the same. this means either a bug in
        # titanoboa/py-evm or more likely, state got out of sync.
        # not the greatest, but we will just patch the returndata and
        # pretend nothing happened (which is not really a problem unless
        # the caller wants to inspect the trace or memory).
        if output is not None and computation.output != output:
            warnings.warn(
                "local fork did not match node! this indicates state got out "
                "of sync with the network or a bug in titanoboa!",
                stacklevel=2,
            )
            # just return whatever the node had.
            computation.output = output

        return computation

    # OVERRIDES
    def deploy(
        self, sender=None, gas=None, value=0, bytecode=b"", contract=None, **kwargs
    ):
        # reset to latest block for simulation
        self._reset_fork()

        # simulate the deployment
        local_address, computation = super().deploy(
            sender=sender, gas=gas, value=value, bytecode=bytecode, contract=contract
        )
        if computation.is_error:
            return local_address, computation

        if trim_dict(kwargs):
            raise TypeError(f"invalid kwargs to execute_code: {kwargs}")
        bytecode = to_hex(bytecode)
        sender = self._check_sender(self._get_sender(sender))

        broadcast_ts = time.time()

        txdata, receipt, trace = self._send_txn(
            from_=sender, value=value, gas=gas, data=bytecode
        )

        create_address = Address(receipt["contractAddress"])

        if trace is not None and computation.output != trace.returndata_bytes:
            # not sure what to do about this, for now just complain
            warnings.warn(
                "local fork did not match node! this indicates state got out "
                "of sync with the network or a bug in titanoboa!",
                stacklevel=2,
            )
            # return what the node returned anyway
            computation.output = trace.returndata_bytes

        if local_address != create_address:
            raise RuntimeError(f"uh oh! {local_address} != {create_address}")

        print(f"contract deployed at {create_address}")

        if (deployments_db := get_deployments_db()) is not None:
            contract_name = getattr(contract, "contract_name", None)
            if (filename := getattr(contract, "filename", None)) is not None:
                filename = str(filename)

            try:
                source_bundle = get_verification_bundle(contract)
            except Exception as e:
                # there was a problem constructing the verification bundle.
                # assume the user cares more about continuing, than getting
                # the bundle into the db
                msg = "While saving deployment data, couldn't construct"
                msg += f" verification bundle for {contract_name}! Full stack"
                msg += f" trace:\n```\n{e}\n```\nContinuing.\n"
                warnings.warn(msg, stacklevel=2)
                source_bundle = None
            abi = getattr(contract, "abi", None)

            deployment_data = Deployment(
                create_address,
                contract_name,
                filename,
                self._rpc.name,
                sender,
                receipt["transactionHash"],
                broadcast_ts,
                txdata,
                receipt,
                source_bundle,
                abi,
            )
            deployments_db.insert_deployment(deployment_data)

        return create_address, computation

    @cached_property
    def _tracer(self):
        def _warn_no_tracer():
            warnings.warn(
                "debug_traceTransaction not available! "
                "titanoboa will try hard to interact with the network, but "
                "this means that titanoboa is not able to do certain "
                "safety checks at runtime. it is recommended to switch "
                "to a node or provider with debug_traceTransaction.",
                stacklevel=3,
            )

        try:
            txn_hash = "0x" + "00" * 32
            # alchemy only can do callTracer, plus it has lowest
            # overhead.
            call_tracer = {"tracer": "callTracer", "onlyTopCall": True}
            self._rpc.fetch("debug_traceTransaction", [txn_hash, call_tracer])

        except RPCError as e:
            # can't handle callTracer, use default (i.e. structLogs)
            if e.code == -32602:
                return {}
            if e.code in (-32000, 3) and "transaction not found" in str(e).lower():
                return call_tracer

            # catchall - just don't have a tracer
            # note on error codes:
            # -32600 is alchemy unpaid tier error message
            # -32601 is infura error message (if i recall correctly)
            _warn_no_tracer()
            return None

        except HTTPError:
            _warn_no_tracer()
            return None

        return call_tracer

    def suppress_debug_tt(self, new_value=True):
        self._suppress_debug_tt = new_value

    def _debug_tt(self, tx_hash):
        if self._tracer is None:
            return None
        try:
            return self._rpc.fetch_uncached(
                "debug_traceTransaction", [tx_hash, self._tracer]
            )
        except (HTTPError, RPCError) as e:
            if self._suppress_debug_tt:
                warnings.warn(f"Couldn't get a trace for {tx_hash}!", stacklevel=3)
            else:
                warnings.warn(
                    f"Couldn't get a trace for {tx_hash}! If you want to"
                    " suppress this error, call `boa.env.suppress_debug_tt()`"
                    " first.",
                    stacklevel=3,
                )
                raise e

        return None

    def _get_nonce(self, addr):
        return self._rpc.fetch("eth_getTransactionCount", [addr, "latest"])

    def _reset_fork(self, block_identifier="latest"):
        # use "latest" to make sure we are forking with up-to-date state
        # but use reset_traces=False to help with storage dumps
        self.fork_rpc(self._rpc, reset_traces=False, block_identifier=block_identifier)

    def _send_txn(self, from_, to=None, gas=None, value=None, data=None):
        tx_data = fixup_dict(
            {"from": from_, "to": to, "gas": gas, "value": value, "data": data}
        )

        try:
            # eip-1559 txn
            (base_fee, max_priority_fee, max_fee, chain_id) = self.get_eip1559_fee()
            tx_data["maxPriorityFeePerGas"] = max_priority_fee
            tx_data["maxFeePerGas"] = max_fee
            tx_data["chainId"] = chain_id
        except (RPCError, KeyError) as e:
            warnings.warn(
                "No EIP-1559 transaction available, falling back to legacy",
                stacklevel=3,
            )
            warnings.warn(str(e), stacklevel=3)
            gas_price, chain_id = self.get_static_fee()
            tx_data["gasPrice"] = gas_price
            tx_data["chainId"] = chain_id

        tx_data["nonce"] = self._get_nonce(from_)

        if gas is None:
            try:
                if self.tx_settings.estimate_gas_block_identifier is None:
                    params = [tx_data]
                else:
                    params = [tx_data, self.tx_settings.estimate_gas_block_identifier]
                tx_data["gas"] = self._rpc.fetch("eth_estimateGas", params)

            except RPCError as e:
                if e.code == 3:
                    # execution failed at estimateGas, probably the txn reverted
                    raise _EstimateGasFailed() from e
                raise e from e

        if from_ not in self._accounts:
            raise ValueError(f"Account not available: {from_}")
        account = self._accounts[from_]

        if hasattr(account, "sign_transaction"):
            signed = account.sign_transaction(tx_data)

            # note: signed.rawTransaction has type HexBytes
            tx_hash = self._rpc.fetch(
                "eth_sendRawTransaction", [to_hex(bytes(signed.raw_transaction))]
            )
        else:
            # some providers (i.e. metamask) don't have sign_transaction
            # we just have to call send_transaction and pray for the best
            tx_hash = account.send_transaction(tx_data)["hash"]

        # TODO real logging
        print(f"tx broadcasted: {tx_hash}")

        receipt = self._rpc.wait_for_tx_receipt(tx_hash, self.tx_settings.poll_timeout)
        if receipt.get("status") != "0x1":
            raise Exception(f"txn failed: {receipt}")

        trace = self._debug_tt(tx_hash)

        print(f"{tx_hash} mined in block {receipt['blockHash']}!")

        # the block was mined, reset state
        self._reset_fork(block_identifier=receipt["blockNumber"])

        t_obj = TraceObject(trace) if trace is not None else None
        return tx_data, receipt, t_obj

    def get_chain_id(self) -> int:
        """Get the current chain ID of the network as an integer."""
        chain_id = self._rpc.fetch("eth_chainId", [])
        return int(chain_id, 16)

    @contextlib.contextmanager
    def sender(self, address):
        self._rpc.fetch("hardhat_impersonateAccount", [to_hex(addr)])
        tmp = self.eoa
        addr = Address(address)
        self.add_account(ExternalAccount(addr, self._rpc), force_eoa=True)
        try:
            yield
        finally:
            self.eoa = tmp

    def set_balance(self, address, value):
        super().set_balance(address, value)  # set it in the fork

        self._rpc.fetch(
            "hardhat_setBalance", [to_hex(address), to_hex(value, pad_nibbles=64)]
        )

    def set_code(self, address: _AddressType, code: bytes) -> None:
        super().set_code(address, code)  # set it in the fork

        self._rpc.fetch("hardhat_setCode", [to_hex(address), to_hex(code)])

    def set_storage(self, address: _AddressType, slot: int, value: int) -> None:
        super().set_storage(address, slot, value)  # set it in the fork

        # will throw if the provider does not have hardhat_setStorageAt
        # hardhat requires padded hex values
        self._rpc.fetch(
            "hardhat_setStorageAt",
            [to_hex(address), to_hex(slot), to_hex(value, pad_nibbles=64)],
        )
