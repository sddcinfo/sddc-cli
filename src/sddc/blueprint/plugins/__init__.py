"""Blueprint plugin entrypoints.

Plugins import sddc.tools.* only. The contract test under
sddc-cli/tests/contract/test_plugin_layering.py rejects any module
under this package that imports sddc.commands.*.
"""
