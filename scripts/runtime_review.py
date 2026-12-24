"""Download a successful runtime build and validate it before a local lock update."""
import argparse
import json
from pathlib import Path
import subprocess
import tempfile

from scripts.release_candidate import REPO, gh_json, output
from scripts.runtime_images import LOCK, validate


def verify(run, lock, commit):
    if (run.get("head_sha") != commit or run.get("head_branch") != "main"
        or run.get("path") != ".github/workflows/runtime.yml"
        or run.get("event") not in ("schedule", "workflow_dispatch")
        or run.get("head_repository", {}).get("full_name") != REPO
        or run.get("conclusion") != "success" or lock.get("source_sha") != commit):
        raise ValueError("Unexpected runtime build provenance")
    return validate(lock)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=int)
    parser.add_argument("--apply", action="store_true")
    args=parser.parse_args()
    run=gh_json("api",f"repos/{REPO}/actions/runs/{args.run}")
    commit=run["head_sha"]
    if run["id"]!=args.run:
        raise ValueError("Unexpected run ID")
    subprocess.run(["git","merge-base","--is-ancestor",commit,"HEAD"],check=True)
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run(["gh","run","download",str(args.run),"-R",REPO,"-n","runtime-images-lock","-D",tmp],check=True)
        value=verify(run,json.loads((Path(tmp)/"runtime-images.json").read_text()),commit)
    current=json.loads(LOCK.read_text())
    print(json.dumps({name:current[name]["image"]!=value[name]["image"] for name in ("web","browser")}))
    if args.apply and current!=value:
        if output(["git","status","--porcelain","--","deploy/runtime-images.json"]).strip():
            raise RuntimeError("Runtime lock has uncommitted changes")
        temp=LOCK.with_suffix(".review.tmp")
        temp.write_text(json.dumps(value,indent=2)+"\n",encoding="utf-8")
        temp.replace(LOCK)


if __name__=="__main__":
    main()
