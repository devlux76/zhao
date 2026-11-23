import os
from core import *


def attr_call(obj):
    return obj.method()


def builtin_call(x):
    return getattr(x, "name")


def star_call():
    return alpha(9)


def local_star():
    from core import *
    return beta(1)


def plain_import_call():
    return os.getcwd()