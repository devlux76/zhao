def decoy():
    from shadowpkg.mod import fn
    return fn


def fn(x):
    return x * 99


def caller(x):
    return fn(x)
