"""Rough Matter Works distribution only. Never unpack or execute a package."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

cfg = json.loads(Path(__file__).with_name("qualified.json").read_text(encoding="utf-8"))
repo = cfg["repository"]
tag = cfg["tag"]
files = cfg["assets"]
bot = "github-actions[bot]"
env = os.environ


def require(condition, message):
    if not condition:
        raise SystemExit(message)


def api(path, method="GET", data=None, upload=None):
    url = f"repos/{repo}/{path}".rstrip("/")
    args = ["gh", "api", "--method", method]
    body = None
    if upload is not None:
        url = "https://uploads.github.com/" + url
        args += ["--input", str(upload), "-H", "Content-Type: application/octet-stream"]
    elif data is not None:
        args += ["--input", "-"]
        body = json.dumps(data).encode()
    return json.loads(subprocess.check_output(args + [url], input=body))


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def check_metadata(release, owned):
    notes = release["body"].replace("\r\n", "\n").strip().encode()
    require(hashlib.sha256(notes).hexdigest() == cfg["notes_sha256"], "Unapproved notes")
    require(release["name"] == cfg["title"] and release["prerelease"] is cfg["prerelease"],
            "Release title or channel changed")
    assets = release["assets"]
    require(len(assets) == len(files) and {a["name"] for a in assets} == set(files),
            "Unexpected, missing or duplicate assets")
    if owned:
        require(release["author"]["login"] == bot, "Unexpected release author")
    for item in assets:
        require(item["state"] == "uploaded" and item["digest"] == "sha256:" + files[item["name"]],
                "Incomplete or unapproved asset")
        if owned:
            require(item["uploader"]["login"] == bot, "Unexpected asset uploader")


def verify(release, directory, owned, public=False):
    check_metadata(release, owned)
    for item in release["assets"]:
        name = item["name"]
        dest = directory / name
        if public:
            url = f"https://github.com/{repo}/releases/download/{tag}/{name}"
            require(item["browser_download_url"] == url, "Unexpected public URL")
            subprocess.run(["curl", "-q", "-fsSL", "--proto", "=https", "--retry", "3",
                            "-o", str(dest), url], check=True, env={"PATH": env["PATH"]})
        else:
            with dest.open("wb") as out:
                subprocess.run(["gh", "api", "-H", "Accept: application/octet-stream",
                                f"repos/{repo}/releases/assets/{item['id']}"], stdout=out, check=True)
        require(dest.stat().st_size == item["size"] and digest(dest) == files[name],
                "Downloaded size or SHA-256 mismatch")
        print(f"Verified {name}  {files[name]}", flush=True)


def check_main():
    require(api("git/ref/heads/main")["object"]["sha"] == env["GITHUB_SHA"], "Stale dispatch")


def stage(source, directory):
    verify(source, directory, False)
    check_main()
    draft = api("releases", "POST", {
        "tag_name": f"rmw-stage-{env['GITHUB_RUN_ID']}", "target_commitish": env["GITHUB_SHA"],
        "name": cfg["title"], "body": source["body"], "draft": True,
        "prerelease": cfg["prerelease"], "generate_release_notes": False,
    })
    require(draft["draft"] and draft["author"]["login"] == bot, "Expected a bot-owned draft")
    key = f"releases/{draft['id']}"
    print(f"Draft ID {draft['id']}", flush=True)
    for name in files:
        api(f"{key}/assets?name={name}", "POST", upload=directory / name)
    staged = api(key)
    require(staged["draft"] and staged["body"] == source["body"], "Draft or notes changed")
    verify(staged, directory, True)
    print(f"Verified bot draft {draft['id']}. No public release created.")


def publish(draft, directory):
    require(draft["draft"] and re.fullmatch(r"rmw-stage-[0-9]+", draft["tag_name"]),
            "Select a staged draft")
    verify(draft, directory, True)
    existing = env.get("EXISTING_TAG_COMMIT", "")
    refs = [r["object"] for r in api(f"git/matching-refs/tags/{tag}") if r["ref"] == f"refs/tags/{tag}"]
    if existing:
        require(re.fullmatch("[0-9a-f]{40}", existing) and len(refs) == 1
                and refs[0]["type"] == "commit" and refs[0]["sha"] == existing, "Unexpected tag")
    else:
        require(not refs, "Tag already exists. No tag was changed.")
    key = f"releases/{draft['id']}"
    fresh = api(key)
    check_metadata(fresh, True)
    require(fresh["draft"] and fresh["tag_name"] == draft["tag_name"]
            and fresh["body"] == draft["body"]
            and {a["id"] for a in fresh["assets"]} == {a["id"] for a in draft["assets"]},
            "Staged release changed during verification")
    check_main()
    released = api(key, "PATCH", {"tag_name": tag, "target_commitish": env["GITHUB_SHA"],
                                 "draft": False, "prerelease": cfg["prerelease"]})
    require(not released["draft"] and released["tag_name"] == tag and released["body"] == draft["body"],
            "Check published metadata")
    require(api(f"git/ref/tags/{tag}")["object"]["sha"] == (existing or env["GITHUB_SHA"]),
            "Unexpected distribution commit")
    verify(released, directory, True, public=True)
    print(f"Verified public release {released['html_url']}")


def main():
    mode = env["OPERATION"]
    source_id = env["RELEASE_ID"]
    require(env["GITHUB_EVENT_NAME"] == "workflow_dispatch" and env["GITHUB_REF"] == "refs/heads/main"
            and env["GITHUB_REPOSITORY"] == repo and repo.startswith("RoughMatterWorks/")
            and env["GITHUB_RUN_ATTEMPT"] == "1", "Manual dispatch from the distribution main branch only")
    require(mode in ("stage", "publish") and re.fullmatch(r"[1-9][0-9]*", source_id)
            and env["CONFIRMATION"] == f"{mode.upper()} {tag}", "Check operation, release ID and confirmation")
    require(re.fullmatch(r"v[0-9][A-Za-z0-9._-]*", tag) and type(cfg["prerelease"]) is bool
            and files and all(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]+", n)
                              and re.fullmatch("[0-9a-f]{64}", h) for n, h in files.items()),
            "Invalid approved manifest")
    metadata = api("")
    require(metadata["visibility"] == "public" and metadata["default_branch"] == "main"
            and not metadata["fork"], "Use the public distribution repository")
    check_main()
    source = api(f"releases/{source_id}")
    with tempfile.TemporaryDirectory() as tmp:
        (stage if mode == "stage" else publish)(source, Path(tmp))


if __name__ == "__main__":
    main()
