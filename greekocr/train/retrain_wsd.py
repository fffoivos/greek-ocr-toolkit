"""Fork fixed-update steady-finish runs at complete width-window boundaries."""

from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3

from .longrun import atomic_json
from .retrain_identity import digest, experiment_identity, file_sha
from .retrain_scripts import index_requirements, member_name, window_quotas

EXECUTION_FIELDS = {"name", "length", "line_draws", "schedule", "finish_line_draws", "script_index"}


def differences(before, after):
    return {k for k in before.keys() | after.keys() if before.get(k) != after.get(k)}


def prefix_members(index, requirements):
    result = {}
    with closing(sqlite3.connect(index.resolve().as_uri()+"?mode=ro",uri=True)) as db:
        for req in sorted(requirements,key=str):
            key = member_name(*req)
            h = sha256()
            n = 0
            for ordinal,rowid in db.execute("SELECT ordinal,rowid FROM members WHERE pool=? ORDER BY ordinal",(key,)):
                if ordinal != n:
                    raise ValueError(f"noncontiguous draw membership: {key}")
                h.update(f"{ordinal}:{rowid}\n".encode())
                n += 1
            if not n:
                raise ValueError(f"missing draw membership: {key}")
            result[key] = dict(lines=n,sha256=h.hexdigest())
    return result


def paired_prefix(parent, child, prefix, store_path):
    """Prove all ordered rows and slot choices through the aligned draw prefix."""
    if differences(parent,child) - EXECUTION_FIELDS or list(parent["pools"]) != list(child["pools"]):
        raise ValueError("draw-paired configurations differ outside the schedule and horizon")
    if parent.get("length_mix"):
        from .retrain_length import mix_prefix
        return mix_prefix(parent,child,prefix)
    unit = parent["batch_size"]*parent["width_window_batches"]
    if (prefix<=0 or prefix%unit or prefix>min(parent["line_draws"],child["line_draws"])
            or parent.get("max_padded_pixels") or child.get("max_padded_pixels")):
        raise ValueError("WSD prefix must end on a fixed-width planning boundary")
    a,b = (dict(c,line_draws=prefix) for c in (parent,child))
    quotas=window_quotas(unit,a)
    if list(quotas.items()) != list(window_quotas(unit,b).items()):
        raise ValueError("source slots changed")
    req=set(index_requirements([a]))
    if req!=set(index_requirements([b])):
        raise ValueError("required source cohorts changed")
    ai,bi = (Path(store_path).parent/c["script_index"] for c in (a,b))
    left=prefix_members(ai,req)
    if ai.resolve()!=bi.resolve() and prefix_members(bi,req)!=left:
        raise ValueError("ordered prefix membership changed")
    return dict(draws=prefix,windows=prefix//unit,
                slots={f"{s}/{p}":n for (s,p),n in quotas.items()},membership=left)


def window_end(cfg):
    unit=cfg["batch_size"]*cfg["width_window_batches"]
    return -(-cfg["line_draws"]//unit)*unit


def branch_draw_config(cfg):
    """Plan a whole terminal window, then train only through the declared endpoint."""
    horizon=window_end(cfg)
    return dict(cfg,line_draws=horizon) if horizon!=cfg["line_draws"] else cfg


def copy_coverage(source, target, parent):
    """Create a private branch ledger containing only rows known at the fork."""
    with closing(sqlite3.connect(target.resolve().as_uri()+"?mode=rwc",uri=True,timeout=120)) as db, db:
        db.execute("PRAGMA busy_timeout=120000")
        db.execute("ATTACH DATABASE ? AS parent",(source.resolve().as_uri()+"?mode=ro",))
        for table,key,field in (("seen_lines","line_id","distinct_lines"),("seen_groups","group_id","distinct_groups")):
            db.execute(f"CREATE TABLE {table}(pool TEXT,{key} TEXT,first_step INTEGER,PRIMARY KEY(pool,{key})) WITHOUT ROWID")
            db.execute(f"INSERT INTO main.{table} SELECT * FROM parent.{table} WHERE first_step<=?",(parent["step"],))
            got=dict(db.execute(f"SELECT pool,count(*) FROM main.{table} GROUP BY pool"))
            want={p:c[field] for p,c in parent["coverage"].items() if c[field]}
            if got!=want:
                raise ValueError(f"trunk coverage differs at fork: {table}")


def load_fork(checkpoint, expected, binding, store_path, out):
    import torch

    path=Path(checkpoint)
    receipt=json.loads(path.with_suffix(".json").read_text())
    if receipt["experiment_id"]!=expected or file_sha(path)!=receipt["checkpoint_sha256"]:
        raise ValueError("fork custody changed")
    state=torch.load(path,map_location="cpu",weights_only=False)
    saved=state["binding"]
    a,b=saved["config"],binding["config"]
    step=state["step"]
    if (digest(experiment_identity(saved))!=expected or step!=receipt["step"]
            or state["draws"]!=step*b["batch_size"] or receipt["draws"]!=state["draws"]
            or state["sched"]["completed"]!=step
            or a["schedule"]!="steady_finish" or a["finish_line_draws"]!=0
            or b["schedule"]!="steady_finish" or b["finish_line_draws"]!=b["line_draws"]-state["draws"]
            or not b["finish_line_draws"] or step<=b["warmup_updates"]):
        raise ValueError("fork does not bind the planned start of steady-finish decay")
    fixed= saved.keys() - {"config",a["script_index"]}
    if fixed != binding.keys()-{"config",b["script_index"]} or any(saved[k]!=binding[k] for k in fixed):
        raise ValueError("fork runtime, code or immutable dataset binding differs")
    proof=paired_prefix(a,b,state["draws"],store_path)
    copy_coverage(path.parent/"draw-ledger.sqlite",out/"draw-ledger.sqlite",state)
    lineage=dict(checkpoint=str(path),**receipt,paired_prefix_sha256=digest(proof))
    atomic_json(out/"fork-parent.json",lineage)
    return state,lineage


def publish_fork(out, binding, step, draws):
    path=out/f"fork-{step:07d}.pt"
    atomic_json(path.with_suffix(".json"),dict(experiment_id=digest(experiment_identity(binding)),
                checkpoint_sha256=file_sha(path),step=step,draws=draws))
