"""Verify the wheel contains the application's modules and declared console scripts."""

import configparser
import tomllib
from pathlib import Path
from zipfile import ZipFile


def main():
    config = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))
    modules = config["tool"]["setuptools"]["py-modules"]
    expected = {f"{name}.py" for name in modules}
    expected.update(path.as_posix() for path in Path("telegram_mcp").rglob("*.py"))
    (wheel,) = Path("dist").glob("*.whl")
    with ZipFile(wheel) as archive:
        missing = expected.difference(archive.namelist())
        if missing:
            raise SystemExit(f"Missing wheel modules: {sorted(missing)}")
        (metadata,) = (
            name for name in archive.namelist() if name.endswith(".dist-info/entry_points.txt")
        )
        entry_points = configparser.ConfigParser()
        entry_points.read_string(archive.read(metadata).decode())
        if dict(entry_points["console_scripts"]) != config["project"]["scripts"]:
            raise SystemExit("Wheel console scripts differ from pyproject.toml")
    print(
        f"Verified {len(expected)} modules and {len(entry_points['console_scripts'])} console scripts in {wheel.name}"
    )


if __name__ == "__main__":
    main()
