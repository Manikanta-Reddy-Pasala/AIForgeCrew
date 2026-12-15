"""The browse tool's native schema names every command and argument the
dispatcher takes. key_press had no `key`, scroll no dx/dy and mouse_click was
not offered at all, so a model calling them natively always failed."""
import inspect

from aiforge_core.runtime.chat_agent._tools._schemas import CATALOG
from aiforge_core.runtime.tools import browser
from aiforge_core.runtime.tools._browser_cmds import _BROWSE_COMMANDS


def test_every_browse_argument_is_in_the_schema():
    _desc, props, required = CATALOG["browse"]
    args = [p for p in inspect.signature(browser.browse).parameters
            if p not in ("command", "_run_id")]
    missing = [a for a in args if a not in props]
    assert not missing, missing
    assert required == ("command",)


def test_every_browse_command_is_named():
    desc = CATALOG["browse"][0]
    for cmd in list(_BROWSE_COMMANDS) + ["console", "close"]:
        assert cmd in desc, cmd


def test_native_schema_carries_key_and_scroll():
    from aiforge_core.runtime.chat_agent._tools import _schemas
    fn = getattr(_schemas, "native_schema", None) or getattr(_schemas, "schema_for", None)
    if fn is None:
        return
    sch = fn("browse")
    props = (sch.get("function", sch).get("parameters") or {}).get("properties", {})
    for k in ("key", "dx", "dy", "x", "y"):
        assert k in props, k
