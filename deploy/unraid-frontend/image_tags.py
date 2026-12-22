"""Render the exact GHCR tags for one workflow event."""

import os
import re


def image_tags(event: str, ref: str, sha: str, prerelease: bool) -> list[str]:
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("Invalid commit")
    tags = ["sha-" + sha]
    if event == "workflow_dispatch":
        return tags
    if event not in {"push", "release"} or not ref.startswith("refs/tags/"):
        raise ValueError("Expected a version tag")
    version = ref.removeprefix("refs/tags/")
    match = re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+(-[a-zA-Z0-9][a-zA-Z0-9.-]*)?", version)
    if not match or len(version) > 128:
        raise ValueError("Invalid release version")
    if match.group(1):
        return [*tags, version, "beta"]
    if prerelease:
        return [*tags, "beta"]
    # A tag push alone cannot promote a draft or future pre-release to latest.
    if event == "release":
        return [*tags, version, "latest"]
    return tags


if __name__ == "__main__":
    tags = image_tags(os.environ["GITHUB_EVENT_NAME"], os.environ["GITHUB_REF"],
                      os.environ["GITHUB_SHA"], os.environ.get("PRERELEASE") == "true")
    image = os.environ["REGISTRY"] + "/" + os.environ["IMAGE_NAME"]
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf8") as output:
        print("tags=" + ",".join(f"{image}:{tag}" for tag in tags), file=output)
