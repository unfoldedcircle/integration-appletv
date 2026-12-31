---
name: release
description: Prepare a release of this integration as a pull request, or create the release tag after the pull request is merged.
argument-hint: "<x.y.z> | tag <x.y.z>"
disable-model-invocation: true
---

# Release

Arguments: `$ARGUMENTS`

- `x.y.z`: [prepare the release pull request](#prepare). Stop after creating it, the user reviews and merges it.
- `tag x.y.z`: [create the tag](#tag) of a merged release pull request.
- No version: run `python tools/release.py prs`, propose a version and ask the user. Before 1.0.0: minor version for new
  features or changed behaviour, patch version if there are only fixes and dependency updates.

The repository is `unfoldedcircle/integration-appletv`. Pass `-R unfoldedcircle/integration-appletv` to `gh`, there can be
several remotes. The commands use the remote `origin`: check with `git remote -v` that it is this repository.

`<main checkout>` is the first entry of `git worktree list`. Worktrees are always created from there: the paths are
relative, and the current directory might be another worktree from an earlier step.

Never merge the pull request, and never move or delete an existing release tag.

## Prepare

1. Create a worktree, to not touch local changes of the user. Run all following commands in it:

   ```shell
   cd <main checkout>
   git fetch origin main 'refs/tags/v*:refs/tags/v*'
   git worktree add --no-track -b release/vX.Y.Z .claude/worktrees/release-vX.Y.Z origin/main
   cd .claude/worktrees/release-vX.Y.Z
   python3.11 -m venv .venv
   source .venv/bin/activate
   pip install -r requirements.txt
   ```

   Use the Python version of the build, see `PYTHON_VER` in `.github/workflows/build.yml`. A new environment is required:
   the licenses are read from the installed packages. Activate it again for each new shell.

   The branch must be named `release/vX.Y.Z`: CI verifies the version, changelog and licenses of these branches.

2. List the changes since the last release, and the changelog entries without a pull request link:

   ```shell
   python tools/release.py prs
   ```

   Edit the section `Unreleased` in `CHANGELOG.md` according to the [changelog rules](#changelog). Repeat until each
   listed pull request is either linked, or left out on purpose. The section must not be empty: dependency updates are an
   entry as well.

3. Update the version, release date, changelog and licenses:

   ```shell
   python tools/release.py prepare X.Y.Z
   ```

   It fails if a package doesn't contain its license. Tell the user, never write or guess a license text.

4. Verify:

   ```shell
   python tools/release.py check X.Y.Z
   python -m unittest tests/test_release_tools.py
   git diff --stat
   ```

   Only `CHANGELOG.md`, `driver.json` and `THIRD_PARTY_LICENSES.md` may be changed. The first release with this process
   might also change the whitespace of `driver.json`.

5. Commit with the message `build: release vX.Y.Z`, push with `git push -u origin release/vX.Y.Z`, and create the pull
   request against `main` with the same title. The description contains the changelog section
   (`python tools/release.py notes X.Y.Z`), the pull requests which were left out with the reason, and licenses which are
   new or changed.

6. Give the user the link to the pull request. Mention entries where you are not sure about the text or the pull request.

### Changelog

The readers are users of the Remote, not developers.

- One short entry per change which a user can notice: the effect, not the implementation. One or two sentences.
- Order of the groups: Added, Changed, Fixed.
- Each entry ends with the link to its pull request, after the link to the issue if there is one:
  `([#12](https://github.com/unfoldedcircle/integration-appletv/issues/12), [#34](https://github.com/unfoldedcircle/integration-appletv/pull/34)).`
- Find the pull request of an entry in the changes, don't guess: `git log -S"<text of the entry>" --oneline -- CHANGELOG.md`
  shows the commit which added it, `gh pr view <number>` the description and the closed issues.
- Several pull requests for the same change are one entry with several links. Fixes of a feature which is not released
  yet belong to the entry of the feature.
- Dependency and GitHub Actions updates are a single entry in Changed, without links: `- Update dependencies and GitHub Actions.`
  An update which users notice, e.g. a fix in a library, gets its own entry.
- Leave out tests, refactoring, documentation and CI changes.
- Thank external contributors: `Contributed by @name, thanks!`
- Don't remove entries which other contributors wrote without telling the user. Don't change the sections of older releases.

## Tag

The tag starts the release build, and the published release can't be taken back: installations might already use it.

1. Get the merge commit. Stop if the pull request is not merged:

   ```shell
   gh pr list -R unfoldedcircle/integration-appletv --head release/vX.Y.Z --state all --json number,state,mergeCommit
   git fetch origin main 'refs/tags/v*:refs/tags/v*'
   ```

2. Verify that CI succeeded for the merge commit. Wait if it is still running, stop if it failed:

   ```shell
   gh run list -R unfoldedcircle/integration-appletv --commit <merge commit>
   ```

3. Create the tag message from the changelog of the merge commit, in a temporary directory outside of the repository:

   ```shell
   cd <main checkout>
   git worktree add --detach .claude/worktrees/tag-vX.Y.Z <merge commit>
   cd .claude/worktrees/tag-vX.Y.Z
   (echo "Release vX.Y.Z"; echo; python3 tools/release.py notes X.Y.Z) > <temporary directory>/tag-message.md
   ./tools/git-tag.py X.Y.Z --commit <merge commit> --message-file <temporary directory>/tag-message.md --yes --dry-run
   ```

4. Show the user the commit and the tag message. Ask for confirmation, then repeat the last command without `--dry-run`.

5. Wait for the release build and verify the release. It must contain the archive and the hash file:

   ```shell
   gh run list -R unfoldedcircle/integration-appletv --branch vX.Y.Z
   gh release view vX.Y.Z -R unfoldedcircle/integration-appletv
   ```

6. Go back to `<main checkout>`. Remove the worktrees `release-vX.Y.Z` and `tag-vX.Y.Z` with `git worktree remove`, and
   the local branch `release/vX.Y.Z`. Give the user the link to the release.
