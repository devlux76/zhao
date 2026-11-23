from arith import add

def use_add():
    return add(1, 2)

def dyn(obj):
    return getattr(obj, "add")
