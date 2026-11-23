def u1(x):
    return x + 1


def u2(x):
    return u1(x) + 2


def u3(x):
    return u1(x) + 3


def u4(x):
    return u2(x) + u3(x)


def u5(x):
    return u4(x) + 5


def u6(x):
    return u5(x) + u1(x)