from zipfile import ZipFile

import pytest

from src.modules.extension_management.infra.packages import guarded_install


def wheel(directory, name, module):
    path = directory / f"{name}-1.0-py3-none-any.whl"
    with ZipFile(path, "w") as archive:
        archive.writestr(f"{module}/__init__.py", "")
    return path


def test_different_distribution_cannot_shadow_installed_dask(tmp_path, monkeypatch):
    monkeypatch.setattr(
        guarded_install.metadata, "packages_distributions", lambda: {"dask": ["dask"]}
    )
    with pytest.raises(ValueError, match="import dask"):
        guarded_install._check_wheels([wheel(tmp_path, "dvt_dask", "dask")], {"dask": "1.0"})


def test_rejects_overlap_between_two_new_distributions(tmp_path, monkeypatch):
    monkeypatch.setattr(guarded_install.metadata, "packages_distributions", dict)
    with pytest.raises(ValueError, match="import shared"):
        guarded_install._check_wheels(
            [wheel(tmp_path, name, "shared") for name in ("one", "two")], {}
        )


def test_final_check_rejects_version_drift_and_honors_markers(monkeypatch):
    monkeypatch.setattr(guarded_install, "_inventory", lambda: {"pyarrow": "25.0.1"})
    guarded_install.verify_requirements(["PyArrow>=25", 'unused; python_version < "3"'])
    with pytest.raises(ValueError, match="pyarrow"):
        guarded_install.verify_requirements(["pyarrow==21.0.0"])
