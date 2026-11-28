import module_storage_wrapper as wrapper

initializes: wrapper


@external
def poke(amount: uint256):
    wrapper.set(msg.sender, amount)
