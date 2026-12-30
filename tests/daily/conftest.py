"""Keep opt-in Daily journeys out of ordinary directory discovery."""

# The workflow selects individual modules. Pytest still collects explicit file arguments.
collect_ignore = ['semantic']
collect_ignore_glob = ['test_*.py']
