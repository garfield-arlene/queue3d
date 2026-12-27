# Working on queue3d

## Branches: always through the version branch

**Never merge anything directly into `main`. Only version branches merge
into `main`.** This covers everything: features, fixes, docs, workflows
and dependency updates.

The current version branch is `9.0`. Update this line when a new one
starts.

1. Branch from the version branch: `git switch -c my-change origin/9.0`
2. Open the pull request into it: `gh pr create --base 9.0`. Always pass
   `--base`: it defaults to `main`.
3. To release, open a second pull request from `9.0` into `main`.

Both branches only accept pull requests; direct pushes are refused. Merge
only when the user asks for it. Being asked to merge a change means into
the version branch, not on into `main`.

If a pull request targets `main` from any other branch, including
Dependabot's, change its base to the version branch before merging it.

## Releases

Merging `9.0` into `main` with a new `app/VERSION` tags and publishes a
release automatically (`.github/workflows/release.yml`), using that pull
request's description as the release notes. Don't tag or release by hand.
Deploying to the Pi is separate: see `deploy/README.md`.

## Settled questions

See "Decisions" in `README.md` before suggesting something new.
