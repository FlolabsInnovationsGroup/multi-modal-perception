"""Turn a plain-text answer file into the JSONL that `flobench import` reads.

Answerers write blocks like:

    ### ID 3fa9c1
    ...their answer, any text, any number of lines...
    ### ID 77b0de
    ...

    python flobench/tools/answers_to_jsonl.py answers.txt [more.txt ...] --out answers.jsonl

A plain-text format avoids asking a model to escape quotes and newlines by hand.
"""
import argparse, json, re, sys
from pathlib import Path

HEADER = re.compile(r"^### ID ([0-9a-zA-Z_-]+)\s*$")

def parse(text: str) -> dict[str, str]:
    answers: dict[str, list[str]] = {}
    current = None
    for line in text.splitlines():
        m = HEADER.match(line)
        if m:
            current = m.group(1)
            answers[current] = []
        elif current is not None:
            answers[current].append(line)
    return {k: "\n".join(v).strip("\n") for k, v in answers.items()}

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("files", nargs="+", type=Path)
    ap.add_argument("--out", type=Path, required=True)
    a = ap.parse_args()
    merged: dict[str, str] = {}
    for f in a.files:
        for k, v in parse(f.read_text(encoding="utf-8")).items():
            if k in merged:
                print(f"duplicate id {k} in {f}", file=sys.stderr)
            merged[k] = v
    a.out.write_text("".join(json.dumps({"id": k, "answer": v}, ensure_ascii=False) + "\n" for k, v in merged.items()), encoding="utf-8")
    print(f"wrote {len(merged)} answers to {a.out}")
