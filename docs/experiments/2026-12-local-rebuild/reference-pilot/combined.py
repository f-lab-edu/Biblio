"""Replay the pilot by video, then score and assign fresh outputs in groups of five."""

import json
import sys
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from itertools import batched
from pathlib import Path

from nuggetizer.core.types import Document, Nugget, Query, Request, ScoredNugget
from nuggetizer.models.nuggetizer import Nuggetizer
from nuggetizer.prompts import (
    create_assign_prompt,
    create_nugget_prompt,
    create_score_prompt,
)

from generate import RULE, UUID, ContextBlock, block, build_user_prompt, invoke
from independent import batch_prompt, checked, original, usage, validate
from pilot_paths import artifact_path, component
from prepare import digest, require, save
from review import QIDS, read

JSON_SUFFIX = ".json"
PARSED_SUFFIX = ".parsed.json"


def groups(root):
    videos = defaultdict(dict)
    for q in QIDS:
        item = read(checked(root, Path("inputs") / (q + JSON_SUFFIX)))
        for v in item["videos"]:
            videos[v["v"]][q] = (item["query"], v)
    require(len(videos) == 18 and sum(map(len, videos.values())) == 27, "scope")
    return videos


def render(stage, q, query, v):
    text = block(v)
    if stage == "create":
        request = Request(Query(q, query), [Document(v["v"], text)])
        return create_nugget_prompt(request, 0, 1, [])[1]["content"]
    context = ContextBlock(
        1, UUID(v["video_id"]), v["title"], text, v["rows"][0][1], v["rows"][-1][2]
    )
    return RULE + q + "\n" + build_user_prompt(query=query, contexts=[context])


def video_prompt(stage, items, root):
    prompts = {q: render(stage, q, query, v) for q, (query, v) in items.items()}
    if len(items) == 1:
        (q,) = items
        require(prompts[q] == original(root, q, stage)["prompt"], q)
        return prompts[q]
    shared = None
    for q, (_, v) in items.items():
        body = block(v)
        require(prompts[q].count(body) == 1, q)
        prompts[q] = prompts[q].replace(
            body,
            body.splitlines()[0]
            + " See shared transcript. Overlap indices: "
            + str(v["hits"]),
        )
        require(shared is None or shared == v["rows"], q)
        shared = v["rows"]
    rows = "\n".join(f"{i} {a}-{b} {t}" for i, a, b, t in shared)
    return (
        batch_prompt(root, stage, {q: {"prompt": s} for q, s in prompts.items()}, False)
        + "\nShared transcript (index start_ms-end_ms text):\n"
        + rows
    )


def call(root, out, stage, name, prompt, keys):
    path = out / stage / (name + JSON_SUFFIX)
    path.parent.mkdir(exist_ok=True, parents=True)
    args = list(original(root, "q088", stage)["argv"])
    if stage == "draft":
        args[-1] = "--print=" + prompt
    raw = invoke(path, args, prompt)
    stats, body = usage(raw, stage)
    body = body.strip().removeprefix("\x60\x60\x60json").removesuffix("\x60\x60\x60")
    if len(keys) == 1 and stage == "create":
        result = {keys[0]: Nuggetizer._parse_python_literal(body)}
    else:
        result = json.loads(body)
        if len(keys) == 1 and stage == "draft":
            result = {keys[0]: result}
    require(set(result) == set(keys), name)
    print(stage, name, stats["input_tokens"], flush=True)
    return result


def video_run(root, out, stage, entry, request=call):
    name, items = entry
    path = out / stage / (name + PARSED_SUFFIX)
    if path.exists():
        return
    result = request(root, out, stage, name, video_prompt(stage, items, root), list(items))
    for q, (_, v) in items.items():
        value = result[q]
        if stage == "draft":
            require(value["qid"] == q and value["done"] is True, q)
            (answer,) = value["answers"]
            require(
                answer["v"] == name
                and answer["reference"].strip()
                and answer["claims"],
                q,
            )
            for claim in answer["claims"]:
                require(
                    claim["fact"]
                    and claim["ids"]
                    and set(claim["ids"]) <= {r[0] for r in v["rows"]},
                    q,
                )
        else:
            validate(root, q, stage, value, set())
    save(path, result)


def run_videos(root, out, stage):
    entries = sorted(groups(root).items(), key=lambda x: -len(x[1]))
    if stage == "draft":
        with ThreadPoolExecutor(3) as pool:
            list(pool.map(lambda e: video_run(root, out, stage, e), entries))
    else:
        for entry in entries:
            video_run(root, out, stage, entry)


def label_tasks(root, out, stage, videos=None):
    tasks = {}
    for name, items in (videos if videos is not None else groups(root)).items():
        created = read(out / "create" / (name + PARSED_SUFFIX))
        drafts = read(out / "draft" / (name + PARSED_SUFFIX))
        for q, (query, _) in items.items():
            key = q + "@" + name
            facts = created[q]
            require(len(facts) <= 10, key)
            if stage == "score":
                messages = create_score_prompt(query, [Nugget(text=s) for s in facts])
            else:
                labels = read(out / "score.json")[key]
                nuggets = [
                    ScoredNugget(text=s, importance=t)
                    for s, t in zip(facts, labels, strict=True)
                ]
                answer = drafts[q]["answers"][0]["reference"]
                messages = create_assign_prompt(query, answer, nuggets)
            require(
                messages[0]["content"]
                in json.loads(
                    original(root, "q088", stage)["argv"][-3].split("=", 1)[1]
                ),
                key,
            )
            tasks[key] = {"prompt": messages[1]["content"], "size": len(facts)}
    return tasks


def label(root, out, stage, videos=None):
    if (out / (stage + JSON_SUFFIX)).exists():
        return
    tasks = label_tasks(root, out, stage, videos)
    labels = {}
    for index, keys in enumerate(batched(sorted(tasks), 5)):
        prompt = batch_prompt(root, stage, {k: tasks[k] for k in keys}, False)
        result = call(root, out, stage, str(index), prompt, keys)
        for key, value in result.items():
            validate(root, key, stage, value, set())
            require(len(value) == tasks[key]["size"], key)
        labels.update(result)
    require(labels.keys() == tasks.keys(), stage)
    save(out / (stage + JSON_SUFFIX), labels)


def evidence_audit(root, out):
    review = root / "adjudication/reference_review.json"
    require(
        digest(review)
        == read(root / "manifest.json")["output_hashes"][
            "adjudication/reference_review.json"
        ],
        review,
    )
    rows = []
    for item in read(review)["items"]:
        if item["status"] not in ("keep", "revise"):
            continue
        q = component(item["qid"])
        require(q in QIDS, q)
        first = read(checked(root, Path("generated") / q / "answer.json"))
        for v in item["variants"]:
            name = component(v["v"])
            second = read(out / "draft" / (name + PARSED_SUFFIX))[q]
            required = {
                e["index"] for f in v["facts"] if f["required"] for e in f["evidence"]
            }
            row = {"qid": q, "video": name, "required": sorted(required)}
            for k, source in [("pilot", first), ("combined", second)]:
                (answer,) = [a for a in source["answers"] if a["v"] == name]
                cited = {i for c in answer["claims"] for i in c["ids"]}
                row[k + "_missing"] = sorted(required - cited)
            rows.append(row)
    return rows


def predictions(root, out, videos=None):
    scores = read(out / "score.json")
    assigned = read(out / "assign.json")
    rows = {}
    for name, items in (videos if videos is not None else groups(root)).items():
        created = read(out / "create" / (name + PARSED_SUFFIX))
        for q in items:
            key = q + "@" + name
            rows[key] = [
                {"text": s, "importance": i, "assignment": a}
                for s, i, a in zip(created[q], scores[key], assigned[key], strict=True)
            ]
    require(rows.keys() == scores.keys() == assigned.keys(), "mismatched pairs")
    return rows


def matched_labels(root, facts):
    matches = []
    for key, rows in facts.items():
        q, video = key.split("@")
        pilot = read(checked(root, Path("generated") / q / "facts.json"))
        assigned = read(checked(root, Path("generated") / q / "assigned.json"))
        (labels,) = [a["labels"] for a in assigned if a["v"] == video]
        for fact, label in zip(pilot, labels, strict=True):
            for row in rows:
                if fact["text"] == row["text"]:
                    matches.append(
                        {
                            "key": key,
                            "text": row["text"],
                            "same_importance": fact["importance"] == row["importance"],
                            "same_assignment": label == row["assignment"],
                        }
                    )
    return matches


def stage_totals(records):
    return {
        "calls": len(records),
        **{
            key: sum(record.get(key, 0) for record in records)
            for key in (
                "input_tokens",
                "cached_input_tokens",
                "cache_read_tokens",
                "output_tokens",
            )
        },
    }


def report(root, out):
    baseline = read(root / "generation.json")
    summary = {}
    for stage in ["draft", "create", "score", "assign"]:
        records = [
            read(p)
            for p in (out / stage).glob("*.json")
            if not p.name.endswith(PARSED_SUFFIX)
        ]
        if not records:
            continue
        before = stage_totals(
            [
                c["usage"]
                for c in baseline["calls"]
                if c["stage"] == stage and c["qid"] != "smoke"
            ]
        )
        after = stage_totals([usage(r["stdout"], stage)[0] for r in records])
        print(stage, before, after)
        summary[stage] = {"pilot": before, "combined": after}
    if (out / "assign.json").exists():
        facts = predictions(root, out)
        counts = {
            field: Counter(f[field] for pair in facts.values() for f in pair)
            for field in ("importance", "assignment")
        }
        print(counts)
        result = {
            "usage": summary,
            "counts": counts,
            "evidence": evidence_audit(root, out),
            "facts": facts,
        }
        result["matched_labels"] = matched_labels(root, facts)
        target = out / "comparison.json"
        if target.exists():
            require(read(target) == result, "report changed")
        else:
            save(target, result)


def main(root, out, mode):
    if mode == "codex":
        run_videos(root, out, "create")
        for stage in ("score", "assign"):
            label(root, out, stage)
    elif mode == "report":
        report(root, out)
    elif mode in ("draft", "create"):
        run_videos(root, out, mode)
    else:
        raise ValueError(mode)


if __name__ == "__main__":
    main(artifact_path(sys.argv[1]), artifact_path(sys.argv[2]), sys.argv[3])
