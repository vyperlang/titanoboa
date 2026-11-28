value: uint256
balances: HashMap[address, uint256]


@internal
def set(owner: address, amount: uint256):
    self.value = amount
    self.balances[owner] = amount
