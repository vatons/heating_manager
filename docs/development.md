# Development

[← Back to the README](../README.md)

## Running the tests

The test suite runs against a real Home Assistant core using
[pytest-homeassistant-custom-component](https://github.com/MatthewFlamm/pytest-homeassistant-custom-component).
TRVs are simulated by a small in-test climate platform, so Home Assistant's own
`climate.set_temperature` validation is exercised as it is in production.

The tests target Home Assistant 2026.10, which requires Python 3.14. With
[uv](https://docs.astral.sh/uv/) (it downloads Python 3.14 if needed):

```bash
uv venv --python 3.14 .venv
uv pip install --python .venv/bin/python -r requirements_test.txt
.venv/bin/pytest
```

To test the oldest supported version (2025.7), use Python 3.13 and
`requirements_test_oldest.txt` instead. When raising the minimum, change that file,
`hacs.json`, `README.md` and `docs/setup.md` together.

GitHub Actions run the tests on both versions (`tests.yml`) and the checks HACS needs for its default store (`validate.yml`): the [HACS Action](https://hacs.xyz/docs/publish/action/) and Home Assistant's [hassfest](https://github.com/home-assistant/actions#hassfest). The integration's brand icon is in `custom_components/heating_manager/brand/`.

Known bugs are captured as `xfail(strict=True)` tests whose `reason` starts with
`BUG:`. List them with `.venv/bin/pytest -rx`. When a fix makes one of these tests
pass, pytest reports it as a failure (`XPASS(strict)`) until the `xfail` marker is
removed, so fixed bugs stay covered as regression tests.
