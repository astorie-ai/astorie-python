# Contributing

This repository is published from Astorie's internal source tree. Every change on `main` arrives through an automated "Sync from the Astorie monorepo" pull request, so a change merged here directly would be overwritten by the next sync.

Issues and pull requests are welcome. An Astorie engineer ports an accepted pull request to the internal tree, and the next sync brings it back here with credit in the changelog.

Releases are tagged `vX.Y.Z` on `main`. The publish workflow builds the package, waits for a maintainer to approve the release environment, then publishes it with trusted publishing.
