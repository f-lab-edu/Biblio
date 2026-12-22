"""Run the grouped comparison pipeline on the complement, with separate draft providers."""

import json
import sys
from collections import defaultdict

from combined import call, label, video_run
from generate import invoke
from pilot_paths import artifact_path, component
from prepare import digest, require
from review import read

OPUS = "claude-opus-5-5"


def opus_request(root, out, stage, name, prompt, keys):
    require(stage == "draft", stage)
    path = out / stage / (name + ".json")
    path.parent.mkdir(parents=True, exist_ok=True)
    argv = [
        "claude",
        "-p",
        "--safe-mode",
        "--no-session-persistence",
        "--model",
        OPUS,
        "--effort",
        "medium",
        "--tools",
        "",
        "--output-format",
        "json",
    ]
    raw = json.loads(invoke(path, argv, prompt))
    require(
        raw["subtype"] == "success" and not raw["is_error"] and raw["num_turns"] == 1,
        name,
    )
    require(raw["stop_reason"] == "end_turn" and set(raw["modelUsage"]) == {OPUS}, name)
    result = json.loads(
        raw["result"].strip().removeprefix("```json").removesuffix("```")
    )
    require(set(result) == set(keys), name)
    print("opus", name, raw["usage"]["input_tokens"], flush=True)
    return result


def groups(root, manifest):
    videos = defaultdict(dict)
    for q, checksum in manifest["inputs"].items():
        path = root / "inputs" / (component(q) + ".json")
        require(digest(path) == checksum, q)
        item = read(path)
        for v in item["videos"]:
            videos[component(v["v"])][q] = (item["query"], v)
    require(
        {k: len(g) for k, g in videos.items()}
        == {k: p["pairs"] for k, p in manifest["plan"].items()},
        "plan",
    )
    return videos


def run(pilot, root, mode):
    manifest = read(root / "manifest.json")
    videos = groups(root, manifest)
    out = root / "generated"
    if mode == "labels":
        for stage in ("score", "assign"):
            label(pilot, out, stage, videos)
        return
    require(mode in ("opus", "gemini", "create"), mode)
    for name, info in manifest["plan"].items():
        if mode == "create" or mode == info["draft"]:
            stage = "create" if mode == "create" else "draft"
            video_run(
                pilot,
                out,
                stage,
                (name, videos[name]),
                opus_request if mode == "opus" else call,
            )


if __name__ == "__main__":
    run(artifact_path(sys.argv[1]), artifact_path(sys.argv[2]), sys.argv[3])
