#!/usr/bin/env python3
"""
Git tag release script to simplify creating git tags with changelog since last release.
Copyright (c) 2026 Unfolded Circle.
"""

import os
import subprocess
import sys
import tempfile
import re
import json
import argparse


def run_command(command, check=True):
    """Run a command, given as a list of arguments, and return the output."""
    try:
        result = subprocess.run(command, check=check, capture_output=True, text=True)
        return result.stdout.strip()
    except subprocess.CalledProcessError as e:
        print(f"Error running command: {' '.join(command)}")
        print(f"Stdout: {e.stdout}")
        print(f"Stderr: {e.stderr}")
        if check:
            sys.exit(1)
        return None


def get_latest_tag(commit):
    """Get the latest release tag before the commit."""
    return run_command(["git", "describe", "--tags", "--abbrev=0", "--match", "v[0-9]*", commit], check=False)


def get_commits_since(tag, commit):
    """Get the commit subjects since the specified tag up to the commit."""
    return run_command(["git", "log", "--pretty=format:%s", f"{tag}..{commit}" if tag else commit])


def is_valid_semver(tag):
    """Check if the version is a valid semver format (X.Y.Z)."""
    return re.match(r"^\d+\.\d+\.\d+$", tag) is not None


def check_commit_is_merged(commit, remote):
    """Check if the commit is in the main branch of the remote. Local commits must not be released."""
    # Not all tags: "latest" is moved for each development build, which is rejected if the tag exists locally
    run_command(["git", "fetch", remote, "refs/tags/v*:refs/tags/v*"])
    run_command(["git", "fetch", "--no-tags", remote, "main"])
    result = subprocess.run(["git", "merge-base", "--is-ancestor", commit, "FETCH_HEAD"])
    if result.returncode != 0:
        print(f"Error: Commit {commit} is not in the main branch of {remote}.")
        sys.exit(1)


def check_version_match(version, commit):
    """Check if the version matches driver.json in the commit."""
    for filename in ["driver.json"]:
        try:
            file_version = json.loads(run_command(["git", "show", f"{commit}:{filename}"])).get("version")
        except json.JSONDecodeError:
            print(f"Error: Could not parse {filename}")
            sys.exit(1)

        if file_version != version:
            print(f"Error: Provided version '{version}' does not match {filename} version '{file_version}'.")
            sys.exit(1)


def create_message(new_tag, commits):
    """Create the default tag message with all changes."""
    pr_commits = []
    other_commits = []
    for message in commits.split("\n"):
        # Extract PR number if present
        pr_match = re.search(r"\(#(\d+)\)", message)
        if pr_match:
            # Remove the (#num) part from message
            clean_message = re.sub(r"\s*\(#\d+\)", "", message).strip()
            pr_commits.append(f"- {clean_message} in #{pr_match.group(1)}\n")
        elif message:
            other_commits.append(f"- {message}\n")

    text = f"Release {new_tag}\n\n"
    if pr_commits:
        text += "Pull Requests:\n" + "".join(pr_commits) + "\n"
    if other_commits:
        text += "Other Changes:\n" + "".join(other_commits)
    return text


def edit_message(message):
    """Let the user edit the tag message."""
    with tempfile.NamedTemporaryFile(suffix=".txt", delete=False) as tmp:
        tmp.write(message.encode("utf-8"))
        tmp_path = tmp.name

    editor = os.environ.get("EDITOR", "nano")
    subprocess.call([editor, tmp_path])

    with open(tmp_path, "r", encoding="utf-8") as f:
        edited = f.read().strip()

    os.unlink(tmp_path)
    return edited


def main():
    parser = argparse.ArgumentParser(description="Git tag script to simplify creating git tags.")
    parser.add_argument("version", help="The new version in semver format (e.g., 0.21.0)")
    parser.add_argument("--dry-run", action="store_true", help="Do not create or push the tag")
    parser.add_argument("--commit", default="HEAD", help="The commit to tag (default: HEAD)")
    parser.add_argument("--remote", default="origin", help="The remote to push the tag to (default: origin)")
    parser.add_argument("--message-file", help="Read the tag message from this file instead of opening an editor")
    parser.add_argument("--yes", action="store_true", help="Create and push the tag without confirmation")
    args = parser.parse_args()

    version = args.version
    remote = args.remote
    if not is_valid_semver(version):
        print(f"Error: Version '{version}' is not in valid semver format (X.Y.Z)")
        sys.exit(1)

    commit = run_command(["git", "rev-parse", "--verify", f"{args.commit}^{{commit}}"])
    check_commit_is_merged(commit, remote)
    check_version_match(version, commit)

    new_tag = f"v{version}"

    # Check if tag already exists
    if new_tag in run_command(["git", "tag"]).split("\n"):
        print(f"Error: Tag '{new_tag}' already exists.")
        sys.exit(1)

    latest_tag = get_latest_tag(commit)
    print(f"Latest tag: {latest_tag}")

    commits = get_commits_since(latest_tag, commit)
    if not commits:
        print("No commits since last tag.")
        sys.exit(0)

    if args.message_file:
        with open(args.message_file, "r", encoding="utf-8") as f:
            tag_message = f.read().strip()
    else:
        tag_message = edit_message(create_message(new_tag, commits))

    if not tag_message:
        print("Tag message is empty. Aborting.")
        sys.exit(1)

    print("\n--- Tag Message ---")
    print(tag_message)
    print("-------------------\n")

    if not args.yes:
        confirm = input(f"Create tag {new_tag} for commit {commit[:8]} and push it to {remote}? (y/n): ")
        if confirm.lower() != "y":
            print("Aborted.")
            return

    if args.dry_run:
        print(f"[DRY-RUN] Would create annotated tag {new_tag} for commit {commit}")
        print(f"[DRY-RUN] Would push tag {new_tag} to {remote}.")
        return

    # Create annotated tag. The default cleanup mode removes lines starting with #, e.g. Markdown headings.
    run_command(["git", "tag", "-a", new_tag, "--cleanup=whitespace", "-m", tag_message, commit])
    print(f"Tag {new_tag} created locally.")

    # Push tag
    run_command(["git", "push", remote, f"refs/tags/{new_tag}"])
    print(f"Tag {new_tag} pushed to {remote}.")


if __name__ == "__main__":
    main()
