def base(x):
    return x


def top(x):
    def mid_a(y):
        return base(y)

    def mid_b(y):
        return mid_a(y)

    return mid_b(x)


def shadow_param(base):
    return base(1)


def shadow_assign():
    base = 1
    return base(2)