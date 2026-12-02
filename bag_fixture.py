import json
from pathlib import Path
from tempfile import TemporaryDirectory

from demo import at_desk
from fulfilment.service import build_service, running_service


OUTPUT_ORDER = (("C1", "art"), ("C2", "card"), ("C2", "art"), ("C1", "card"))


def seed_pair(url):
    sample = json.loads(Path(__file__).with_name("sample.json").read_text(encoding="utf-8"))
    entry = sample["sheets"][0]
    release_id = entry["release_id"]
    job_id = entry["job_id"]
    release = at_desk(url, "/releases", {
        "release_id": release_id,
        "paper": sample["paper"],
        "cut": sample["cut"],
        "pieces": {"art": sample["art"], "card": {"text": entry["card"], "rect": sample["card_rect"]}},
    })
    at_desk(url, "/jobs", {"job_id": job_id, "release_id": release_id, "sheets": ["S1", "S2"]})
    for sheet_id, action_id in (("S1", "C1"), ("S2", "C2")):
        at_desk(url, "/fixture/clamps", {
            "job_id": job_id, "sheet_id": sheet_id, "slot": "L1", "cut": release["cut"],
        })
        at_desk(url, "/cuts", {"job_id": job_id, "sheet_id": sheet_id, "action_id": action_id})

    outputs = [at_desk(url, "/fixture/advance", {"action_id": action, "kind": kind})
               for action, kind in OUTPUT_ORDER]
    actual = [(piece["sheet_id"], piece["occurrence_id"]) for piece in outputs]
    expected = [("S1", "art-1"), ("S2", "card-1"), ("S2", "art-2"), ("S1", "card-2")]
    if actual != expected or any(piece["job_id"] != job_id for piece in outputs):
        raise RuntimeError(f"unexpected outlet evidence: {outputs}")

    for sheet_id in ("S1", "S2"):
        view = at_desk(url, f"/sheets/{sheet_id}/pending")
        states = {piece["kind"]: piece["state"] for piece in view["pending"]}
        if states != {"art": "awaiting_intake", "card": "awaiting_intake"}:
            raise RuntimeError(f"unexpected intake at {sheet_id}: {view}")
    return {"job_id": job_id, "release_id": release_id, "outputs": outputs}


def main():
    with TemporaryDirectory(prefix="print-desk-bags-") as directory:
        with running_service(build_service(directory)) as url:
            result = seed_pair(url)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
