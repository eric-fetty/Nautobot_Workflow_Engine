"""Fail if a built wheel or sdist does not contain the bundled docs.

The in-app docs link redirects to /static/nautobot_workflow_engine/docs/index.html, which is
served from the package's static files. The built docs are gitignored, so they only reach the
package when mkdocs has built them before `poetry build` and pyproject's `include` lists them.

Usage: python development/check_bundled_docs.py dist/*.whl dist/*.tar.gz
"""

import sys
import tarfile
import zipfile

DOCS_INDEX = "nautobot_workflow_engine/static/nautobot_workflow_engine/docs/index.html"


def members(path):
    """File names inside a wheel or sdist, with the sdist's top-level folder removed."""
    if path.endswith(".whl"):
        with zipfile.ZipFile(path) as archive:
            return set(archive.namelist())
    with tarfile.open(path) as archive:
        names = set()
        for name in archive.getnames():
            _, _, rest = name.partition("/")
            names.add(rest)
        return names


def main(paths):
    """Check each package file and return a process exit code."""
    if not paths:
        print("No package files given.")
        return 1
    failed = False
    for path in paths:
        names = members(path)
        docs = [n for n in names if n.startswith("nautobot_workflow_engine/static/nautobot_workflow_engine/docs/")]
        if DOCS_INDEX in names:
            print(f"OK   {path}: bundled docs present ({len(docs)} files)")
        else:
            print(
                f"FAIL {path}: {DOCS_INDEX} is missing. Build the docs with `mkdocs build --no-directory-urls` before `poetry build`."
            )
            failed = True
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
