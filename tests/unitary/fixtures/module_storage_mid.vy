import module_storage_leaf as leaf
import module_storage_user as user

initializes: leaf
initializes: user[module_storage_leaf := leaf]

value: uint256


@internal
@nonreentrant
def go(owner: address, amount: uint256):
    self.value = amount * 10
    leaf.set(owner, amount)
    user.touch()
