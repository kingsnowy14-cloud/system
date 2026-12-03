"""Optional dashboard response optimizations.

This module is imported by dashboard.py during startup. Keep it dependency-light:
the dashboard must remain available even when optional response optimizations are
not configured.
"""

# Compatibility module restored so importing dashboard.py cannot prevent the
# Flask/Waitress web server from starting. Response compression can be added here
# without making dashboard startup depend on an optional module.
