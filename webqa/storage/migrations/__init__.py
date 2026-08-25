"""Schema migrations.

There are none yet: the schema is at version 1, created by
``Base.metadata.create_all`` and stamped into the ``schema_version`` table.

When the tables change, bump ``SCHEMA_VERSION`` in
:mod:`webqa.storage.database` and add the upgrade here, keyed by the version it
upgrades from. A database stamped with a *newer* version than the running build
is refused rather than written to.
"""
