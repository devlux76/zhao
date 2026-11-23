from pkgsrc.mod import fn, helper
from pkgsrc.sub.leaf import leaf


def caller(x):
    return fn(leaf(x))


def caller2(x):
    return helper(x)
