from util import u4 as quattro, u6


def use_alias():
    return quattro(1)


def use_plain():
    return u6(2)


def use_original():
    return u4(3)