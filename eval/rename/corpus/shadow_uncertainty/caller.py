from arith import add

def use_add():
    return add(1, 2)

def shadow(add):
    return add(0)
