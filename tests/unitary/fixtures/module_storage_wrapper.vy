# no storage variables of its own; all of its state lives in `leaf`
import module_storage_leaf as leaf

initializes: leaf


@internal
def set(owner: address, amount: uint256):
    leaf.set(owner, amount)
