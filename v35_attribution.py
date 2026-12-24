"""Leave-one-component-out diagnostics. Never used for model choice or release."""

from .v35_study import AdaptivePosition, MODE, DIR, END, DAY, generate, split, evaluate, ratios, read, store


class FixedTarget(AdaptivePosition):
    @classmethod
    def open(cls, s, entry, qty, spec, mode):
        p = super().open(s, entry, qty, spec, mode)
        p.target = entry + 2 * s.side * s.distance
        return p

    def observe(self, *args):
        old = self.target
        super().observe(*args)
        self.target = old


class OriginalStop(AdaptivePosition):
    def observe(self, *args):
        old = self.stop
        super().observe(*args)
        self.stop = old


class OriginalTrail(AdaptivePosition):
    def cover(self, multiplier):
        # Disable the additional fee-aware trail, retain V3.4's existing 1R trail.
        return self.entry + self.signal.side * 10 * self.signal.distance


def run():
    data, _, _ = generate()
    test = split(data, END - 9 * DAY, END)
    rows = {}
    for name, cls in (
        ("fixed_target", FixedTarget),
        ("original_stop", OriginalStop),
        ("original_trail", OriginalTrail),
        ("full", AdaptivePosition),
    ):
        stats, trades = evaluate(test, position=cls, mode=MODE)
        stats.update(ratios(trades))
        rows[name] = stats
        print(name, stats, flush=True)
    reference = read(DIR, "report")["diagnostic"]["after"]
    if any(v != reference[k] for k, v in rows["full"].items()):
        raise ValueError("Adaptive replay drift")
    store(DIR / "attribution.json", rows)


if __name__ == "__main__":
    run()
