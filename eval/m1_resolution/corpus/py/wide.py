class Service:
    def boot(self):
        return 1

    def halt(self):
        return 2

    def ping(self):
        return 3

    def run(self):
        return boot() + halt() + ping()


def make():
    return Service()