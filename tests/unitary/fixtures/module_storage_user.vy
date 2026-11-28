import module_storage_leaf

uses: module_storage_leaf

value: uint256


@internal
def touch():
    self.value = module_storage_leaf.value + 1
