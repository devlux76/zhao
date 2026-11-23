from core import alpha, beta as b2, gamma, delta, epsilon
from util import u1, u2, u3, u4, u5
from pkg import packaged
from pkg.sub import leaf


def use_alpha():
    return alpha(1)


def use_beta():
    return b2(2)


def use_gamma():
    return gamma(3)


def use_delta():
    return delta(4)


def use_epsilon():
    return epsilon(5)


def use_u1():
    return u1(1)


def use_u2():
    return u2(2)


def use_u3():
    return u3(3)


def use_u4():
    return u4(4)


def use_u5():
    return u5(5)


def use_pkg():
    return packaged(6)


def use_leaf():
    return leaf(7)