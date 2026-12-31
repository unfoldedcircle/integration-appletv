# Licenses

[THIRD_PARTY_LICENSES.md](../THIRD_PARTY_LICENSES.md) contains the license texts of all Python packages which are shipped with the integration:
the packages in [requirements.txt](../requirements.txt) with all their dependencies. It is created from the installed
packages with [tools/licenses.py](../tools/licenses.py):

```shell
python3.11 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python tools/licenses.py
```

- The release build creates the file again for the installation archive. Not all versions are pinned, therefore the
  archive might contain newer packages than the file in the repository.
- The file in the repository is updated for each release. The build of a release fails if a package is missing.
- The script fails if a package doesn't contain a license text or identifier.
