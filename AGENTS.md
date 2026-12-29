# MagpieX open-source releases

When completing an important public upgrade, prepare the release in the same change. Follow [CONTRIBUTING.md](CONTRIBUTING.md#releases) for the version, links and important patch marker. Routine maintenance can keep the current version.

Write both English and Simplified Chinese notes in `CHANGELOG.md` using the actual changes since the previous release. Explain what users can now do, any changes to defaults or permissions, and how to upgrade or recover. Keep examples and limitations consistent across languages. Use only public information.

Preview with `python3.12 -I tools/release.py` and run the project checks. Leave tagging and publication to the upstream GitHub Actions workflow. After pushing a release, verify the workflow and the published tag against the tested commit.
