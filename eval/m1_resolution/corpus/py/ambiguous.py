def twin():
    return 1


def twin():
    return 2


def caller():
    return twin()


def solo():
    return 1


solo = 5


def uses_solo():
    return solo()