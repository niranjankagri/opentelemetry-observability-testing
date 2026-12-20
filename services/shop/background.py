"""Work in the background that is repeated until it succeeds."""

from __future__ import annotations

import threading
from abc import ABC, abstractmethod

FIRST_PAUSE, LONGEST_PAUSE = 1.0, 10.0


class Background(ABC):
    """The loop for jobs whose list is in the database. A subclass only says what one round does (template method).

    The first round starts at once, because the database may still hold work from before a restart.
    """

    def __init__(self) -> None:
        self.stopping = False
        self.wake = threading.Event()
        self.thread = threading.Thread(target=self.run, name=type(self).__name__, daemon=True)
        self.thread.start()

    @abstractmethod
    def work(self) -> bool:
        """Does everything that is waiting. False when something failed and must be repeated."""

    def run(self) -> None:
        pause = FIRST_PAUSE
        while True:
            self.wake.clear()
            # Read before the work: what was saved just before the stop is then still done
            stopping = self.stopping
            pause = FIRST_PAUSE if self.work() else min(pause * 2, LONGEST_PAUSE)
            if stopping:
                return
            self.wake.wait(pause)

    def stop(self) -> None:
        """Does what is left, with one attempt, and ends the thread."""
        self.stopping = True
        self.wake.set()
        self.thread.join()
