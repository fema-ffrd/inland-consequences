# Releasing

Releases are cut by pushing a version tag from `main`. The package version comes from the tag, so there is nothing to bump in `pyproject.toml`.

## Steps

1. Make sure everything for the release is merged to `main` and CI is green.

1. Tag the commit and push the tag (repository admins only):

   ```bash
   git fetch origin
   git tag -a vX.Y.Z -m "vX.Y.Z" origin/main
   git push origin vX.Y.Z
   ```

   Use `vX.Y.Z-rc.N` for a release candidate. Tags containing `rc`, `alpha`, `beta`, `test` or `dev` are published as pre-releases.

1. The **Release** workflow runs the `verify` job: it checks the tag is on `main`, builds the wheel, checks the wheel version matches the tag, and runs the tests.

1. The `release` job then waits for approval in the `release` environment. Open the workflow run and click **Review deployments** to approve.

1. Once approved, the wheel gets a build provenance attestation and is published as a GitHub release with generated release notes.

## Verifying a release

```bash
gh release download vX.Y.Z -p '*.whl'
gh attestation verify inland_consequences-X.Y.Z-py3-none-any.whl --repo fema-ffrd/inland-consequences
```

## If a release fails

Fix the problem with a normal PR, then tag a new version. Don't move or reuse a tag that has already been pushed.
