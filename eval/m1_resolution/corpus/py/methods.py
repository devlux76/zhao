def tick():
    return 1


class Box:
    def lid_open(self):
        return 1

    def lid_close(self):
        return 2

    def toggle(self):
        return lid_open() + lid_close()


class Counter:
    def inc(self):
        return tick()