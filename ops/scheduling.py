"""Finding classes that clash: same trainer, or same batch, at the same time."""
from collections import defaultdict


def find_clashes(slots):
    """Yield (earlier, later, who) for overlapping slots.

    A slot is a dict with starts_at, ends_at, batch_id and trainer_id.
    """
    for key, who in (("trainer_id", "trainer"), ("batch_id", "batch")):
        groups = defaultdict(list)
        for slot in slots:
            groups[slot[key]].append(slot)
        for group in groups.values():
            group.sort(key=lambda s: s["starts_at"])
            running = []
            for slot in group:
                running = [s for s in running if s["ends_at"] > slot["starts_at"]]
                for other in running:
                    yield other, slot, who
                running.append(slot)
