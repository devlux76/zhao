def alpha(x):
    return x + 1


def beta(x):
    return alpha(x) * 2


def gamma(x):
    return x + 3


def delta(x):
    return x + 4


def epsilon(x):
    return x + 5


class Engine:
    def start(self):
        return 1

    def stop(self):
        return 2

    def run(self):
        return start() + stop()


def outer(x):
    def inner(y):
        return alpha(y)
    return inner(x)