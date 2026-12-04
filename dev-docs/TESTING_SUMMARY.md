# Pipeline unit test notes

For the test layout and tool commands, see [LangBot quality tools](../tools/README.md).
For workflow selection and required integration evidence, see
[Cross-component acceptance](CROSS_COMPONENT_TESTING.md#ci-tiers-and-evidence).

The initial pipeline suite added a mock Application factory and reusable
Session, Conversation, Model, Adapter and Query fixtures. Current pipeline unit
tests and fixtures live in [tests/unit_tests/pipeline](../tests/unit_tests/pipeline/).

## Coverage in the initial suite

The suite covered session access rules, rate limit acquire and release,
preprocessing and variable setup, reply quoting, group response rules, and
pipeline manager CRUD.

## Fixture design

The shared fixtures preload PipelineManager to avoid the circular import
through Application when pytest collects a stage test in isolation. Use real
Query objects when the stage passes them to Pydantic for validation.
[Pipeline fixtures](../tests/unit_tests/pipeline/conftest.py)

## Run the pipeline tests

```sh
uv run pytest tests/unit_tests/pipeline -q
uv run pytest tests/unit_tests/pipeline --cov=langbot.pkg.pipeline --cov-report=html
```
