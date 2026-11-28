# pre-cancun, so the nonreentrant lock is allocated in storage_layout
#pragma evm-version shanghai

import module_storage_mid as mid
import module_storage_stateless as stateless

initializes: mid
initializes: stateless

value: uint256


@external
def poke(amount: uint256):
    self.value = stateless.double(amount)
    mid.go(msg.sender, amount)


@external
def poke_and_fail(amount: uint256):
    self.value = stateless.double(amount)
    mid.go(msg.sender, amount)
    raise "boom"
