"""Conditional fitting only after the prespecified raw return screen."""

from . import v8_study as v8, v8_gate as gate
from .v9_replay import FIRST, CAL, SELECT, END, partition, evaluate


def selection(rows, execution, hold, pools):
    mode = f"hold{hold}"
    tr = partition(rows, FIRST, CAL, hold)
    ca = partition(rows, CAL, SELECT, hold)
    selection = partition(rows, SELECT, END, hold)
    models, diag = {}, {}
    for group, styles in pools.items():
        a, b = [v8.independent(part, execution, styles, group, mode) for part in (tr, ca)]
        head, diag[group] = v8.fit_one(a, b, execution, mode)
        if head:
            models[group] = head
    result = dict(diagnostics=diag, selected=False)
    if models:
        import btc_event_bot.v8_policy as p

        model = dict(models=models, pools={g: pools[g] for g in models})
        eligible = [e for e in selection if p.accepted(e.s, model["pools"])]
        m, ts = evaluate(eligible, execution, hold, model)
        m["reference"] = evaluate(eligible, execution, hold)[0]
        result.update(metrics=m, records=ts, selected=gate.selected(m, ts, SELECT, END), model=model)
    return result
