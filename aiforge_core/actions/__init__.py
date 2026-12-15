"""Actions inbox: what needs the user across Jira, Confluence and Email.

Sources (``actions/sources/``) scan their system on a schedule and produce
:class:`~aiforge_core.actions.model.ActionItem` rows; the store keeps them with
the user's own state; ``api/routes/actions.py`` serves them to the Actions
page. See ``README.md`` in this package for the source contract and the API.
"""
