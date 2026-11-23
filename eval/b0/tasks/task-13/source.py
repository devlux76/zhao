def outer():
    def helper():
        return 1
    return helper()

def helper():
    return 2
