"""Two AppWorld train projections, one SQL decision each, no exported task data."""
import argparse
from collections import defaultdict
import json
from pathlib import Path
import re
import subprocess
import sys

from .appworld_follow import sample


MODES = ("T-2PL", "T-OCC", "T-SSI", "T-Repair", "BL-Semantic", "original")


def pages(search, **kwargs):
    for i in range(100):
        page = search(page_index=i, page_limit=20, **kwargs)
        yield from page
        if len(page) < 20:
            return
    raise ValueError("incomplete search")


def project(world, phone):
    text = world.task.instruction
    apis = world.apis
    sup = apis.supervisor
    name = "phone" if phone else "spotify"
    api = getattr(apis, name)
    password = next(x["password"] for x in sup.show_account_passwords() if x["account_name"] == name)
    token = api.login(username=sup.show_profile()["phone_number" if phone else "email"],
                      password=password)["access_token"]
    if not phone:
        genre = re.search(r"all the (\w+) artists", text)[1]
        limit = int(re.search(r"at least (\d+)", text)[1])
        rows = [(x["artist_id"], x["follower_count"]) for x in pages(api.search_artists, genre=genre)]

        def apply(ids):
            for i in ids:
                api.follow_artist(artist_id=i, access_token=token)
    else:
        target = re.search(r"\d{10}", text)[0]
        groups = defaultdict(list)
        for kind in ("text", "voice"):
            for m in pages(getattr(api, f"search_{kind}_messages"), access_token=token):
                groups[kind, m["sender"]["phone_number"]].append(m[f"{kind}_message_id"])
        # Dictionary-encode senders. Only the blocked sender has code zero.
        codes = {target: 0}
        rows = [(i, codes.setdefault(sender, -len(codes))) for i, (_, sender) in enumerate(groups, 1)]
        limit = 0

        def apply(ids):
            for i in ids:
                kind, sender = list(groups)[i-1]
                for mid in groups[kind, sender]:
                    getattr(api, f"delete_{kind}_message")(access_token=token, **{f"{kind}_message_id": mid})
    return rows, limit, apply


def worker():
    rows, limit, phone, delay, repeats = json.load(sys.stdin)
    for trial in range(repeats):
        order = MODES[2*trial:] + MODES[:2*trial]
        for change in (("stable", "crossing") if trial % 2 == 0 else ("crossing", "stable")):
            for mode in order:
                ids, report = sample(rows, limit, "BL-Semantic" if mode == "original" else mode,
                                     change, delay, fast=mode == "BL-Semantic", phone=phone)
                if report["ms"] < report["calls"] * delay:
                    raise ValueError("invalid clock")
                report.update(trial=trial, mode=mode)
                print(json.dumps([ids, report]), flush=True)


def main():
    from appworld import AppWorld, load_task_ids
    parser = argparse.ArgumentParser()
    parser.add_argument("task", choices=("07b42fd_1", "771d8fc_1", "07b42fd_2", "771d8fc_2"))
    parser.add_argument("out", type=Path)
    parser.add_argument("--delay", type=int, default=3000)
    parser.add_argument("--repeats", type=int, default=3, choices=(1, 2, 3))
    args = parser.parse_args()
    if args.task not in load_task_ids("train"):
        raise ValueError("expected training task")
    phone = args.task.startswith("771")
    with AppWorld(task_id=args.task) as world, args.out.open("x") as out:
        rows, limit, apply = project(world, phone)
        reference = None
        with subprocess.Popen([sys.executable, "-m", "benchmarks.task13.appworld_matrix", "--worker"],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as proc:
            json.dump([rows, limit, phone, args.delay, args.repeats], proc.stdin)
            proc.stdin.close()
            for line in proc.stdout:
                ids, r = json.loads(line)
                r.update(task=args.task, official=None, candidates=len(rows))
                if r["change"] == "stable":
                    if reference is None:
                        apply(ids)
                        world.execute("apis.supervisor.complete_task()")
                        if not world.evaluate().success:
                            raise ValueError("official evaluation failed")
                        reference = ids
                        r["official"] = "evaluated"
                    elif reference == ids:
                        r["official"] = "identical"
                    else:
                        raise ValueError("different stable selection")
                print(json.dumps(r), file=out, flush=True)
                print(args.task, r["trial"], r["mode"], r["change"], round(r["ms"]), flush=True)
            if proc.wait() or reference is None:
                raise RuntimeError("SQL worker failed")


if __name__ == "__main__":
    worker() if sys.argv[1:] == ["--worker"] else main()
