"""Drop-in hardware plugins for the yuandianome.

Each module in this package may expose a class named ``PLUGIN``.  The registry
finds those modules at startup; enabling one only requires a config entry in
``plugins``.  New hardware should be added here without editing core files.
"""
