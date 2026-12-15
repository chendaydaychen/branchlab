from .traditional import Traditional
from ..workloads import now


class Serializable(Traditional):
    """Direct SQL writes in one PostgreSQL serializable transaction."""
    locked_execution = True

    def lock(self):
        self.db.execute("BEGIN ISOLATION LEVEL SERIALIZABLE READ WRITE")
        self.db.execute("SET LOCAL synchronous_commit=on")
        self.trace["isolation"] = self.db.execute("SHOW transaction_isolation").fetchone()[0]

    def finish(self):
        self.trace["final_attempts"] = 1
        self.acquired = now()
        self.trace["business_check"] = True
        self.task.protect_commit(self.db, self.values)
        return self.commit()
