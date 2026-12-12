from .traditional import Traditional


class TwoPL(Traditional):
    """Conservative rigorous relation-level 2PL. Even model execution stays locked."""
    locked_execution = True

    def finish(self):
        self.trace["final_attempts"] = 1
        return self.commit()
